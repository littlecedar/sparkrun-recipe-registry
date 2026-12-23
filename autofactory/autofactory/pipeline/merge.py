"""Deterministic PR-merge executor for the operator's Merge button.

The board queues a ``merge_pr`` support item (``FactoryDB.request_pr_merge``);
the support dispatcher routes that item here and this module is the only code
path ever allowed to merge a pull request.

Hard rules, enforced here and nowhere else:
  * No unverified merge. The local gate always runs here on the exact tree that
    will land. When the base branch's rules make GitHub require the ``gate``
    check, GitHub itself enforces the rest of the gate — auto-merge only when
    every required check is green, or the merge queue's own gate run on the
    combined tree — so the wait is handed to it from the pushed head. With no
    such rule the checks are polled here and the merge runs only green on the
    exact head sha this run verified.
  * No arm without a required ``gate`` check: with no required checks GitHub
    could merge immediately, so a missing or renamed rule — or a probe error —
    means "do not arm" and today's rebase-and-wait path runs.
  * An arm is never adopted and never duplicated: a PR already armed by someone
    else blocks instead of being taken over, one auto-mode arm is held at a
    time, and a refused arm is recorded and falls back (no block, no card).
  * The queue lock is never held unprotected: a live recorded holder process is
    never displaced, a dead one is taken over, and a merge that cannot start its
    one-minute renewal aborts rather than run on a lease nobody renews.
  * The queue lock spans PREPARE (resolve, clone, rebase, gate, push) and
    ADMIT (re-view, base check, merge call) separately, never the CI wait: two
    jobs can wait for checks together while one prepare and one merge call stay
    in flight at a time. A merge lands only on the exact base the local gate
    tested, with its head pinned by ``--match-head-commit``.
  * No operator conflict resolution: a conflicted rebase aborts, the item is
    blocked with the conflicted paths and the failed rebase output, and exactly
    one maintenance item owns the fix.
  * Never touch the shared worktree: every git operation runs in a throwaway
    clone under ``<state_dir>/workspaces``.
  * Never a blind force-push: a rebased branch is only updated with
    ``--force-with-lease`` pinned to the head sha GitHub reported.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Mapping

from autofactory.config import FactoryConfig, MergeBatchConfig, RepairBatchConfig
from autofactory.db import FactoryDB
from autofactory.models import (
    ConflictError,
    Item,
    ItemKind,
    ItemStatus,
    Stage,
    pr_slug,
    utc_now_iso,
)
from autofactory.pipeline import merge_blockers as mb
from autofactory.pipeline.merge_queue import (
    PullRequestListError,
    adaptive_wait_budget,
    dequeue_pull_request,
    emit_queue_event,
    measure_merge_group_seconds,
    probe_ejection_evidence,
    probe_pr_queue,
    queue_config_from_rules,
)


# Bounded waits: a PR whose checks never settle must block, not hang the daemon.
CI_TIMEOUT_S = 30 * 60.0
CI_POLL_INTERVAL_S = 30.0
# GitHub's PR record can lag a force-push by seconds; poll the reported head
# until it matches the sha we pushed before trusting any check verdict.
HEAD_CONVERGE_S = 120.0
HEAD_POLL_INTERVAL_S = 5.0
# A merge job waiting on an in-flight repair card is requeued with backoff.
REPAIR_WAIT_S = 300.0
GATE_TIMEOUT_S = 30 * 60
# An armed merge is polled once a minute; past half an hour GitHub is not
# making progress, so the arm is stopped and the job blocks as tooling.
ARMING_POLL_S = 60.0
ARMING_WAIT_TIMEOUT_S = 30 * 60.0
# An ejected/lost queue arm retries with a backoff instead of spinning.
QUEUE_RETRY_BACKOFF_S = 300.0
# A batch member waits for its leader; past this the lease is expired.
BATCH_WAIT_POLL_S = 60.0
BATCH_LEASE_S = 10 * 60.0
# A live merge hold renews its queue lock once a minute; the ten-minute TTL in
# db.py only bounds a row nobody renews.
MERGE_LOCK_HEARTBEAT_S = 60.0
# Split merge scopes. A busy prepare defers at once (the holder's own scope is
# long); an admit polls the lock briefly, because the competing scope is bounded
# by a prepare's gate timeout or an admit's 300 s merge call.
MERGE_LOCK_RETRY_S = 10.0
MERGE_ADMIT_LOCK_WAIT_S = 120.0
MERGE_LOCK_POLL_S = 2.0
# A base that moved after the gate re-prepares in the same round (bounded); a
# base that moved before admission starts the next round. Past these, the job
# defers with a backoff instead of spinning on a hot main.
MERGE_MAX_ROUNDS = 3
MERGE_PREPARE_ATTEMPTS = 2
MERGE_ROUND_BACKOFF_S = 60.0
OUTPUT_EXCERPT = 4000

# The repo's own local gate, in the order it is cheap-to-expensive (root
# AGENTS.md §Development Commands).
GATE_COMMANDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("push-gate", ("uv", "run", "python", "-B", "tools/push-gate.py")),
    (
        "autofactory suite",
        (
            "uv", "run", "--project", "autofactory", "--frozen", "--extra", "web",
            "python", "-B", "-m", "unittest", "discover", "-s", "autofactory/tests",
            "-t", "autofactory",
        ),
    ),
)

# A local-gate pass is cached keyed by the exact tree the gate saw, the base
# commit it was gated against, and this version string. The digest covers edits
# to the command list automatically; bump GATE_EPOCH when the gate's toolchain
# or environment changes. A future gate step that reads git history, remotes or
# other ambient state must bump the epoch too: the cache assumes only the
# checked-out tree, the commands and the toolchain matter.
GATE_EPOCH = 1
GATE_VERSION = (
    f"epoch{GATE_EPOCH}:"
    + hashlib.sha256(json.dumps(GATE_COMMANDS).encode("utf-8")).hexdigest()[:16]
)

# Every field here must exist in the installed `gh pr view --json` schema:
# `baseRepository`/`baseRepositoryOwner` do not (gh 2.106.1 rejects them with
# "Unknown JSON field"), so the base repo is parsed from the PR url instead.
# Verify additions against the real binary before shipping one.
_GH_VIEW_FIELDS = (
    "state,url,baseRefName,headRefName,headRefOid,isCrossRepository,mergeCommit,"
    "headRepository,headRepositoryOwner,statusCheckRollup,autoMergeRequest"
)
# The clean fast path reads mergeability in a separate view so the captured
# `_GH_VIEW_FIELDS` schema pin above stays untouched.
_FAST_VIEW_FIELDS = (
    "state,baseRefName,headRefOid,mergeable,mergeStateStatus,statusCheckRollup,"
    "autoMergeRequest"
)
# The arming probe and the armed poll: state, head, the auto-merge request and
# mergeability. Every field is in the installed gh schema (see above).
_ARM_VIEW_FIELDS = (
    "state,url,isDraft,baseRefName,headRefOid,mergeCommit,autoMergeRequest,"
    "mergeStateStatus,statusCheckRollup"
)
# Coupled paths: a change on either side can invalidate the other side's green
# checks or the gate's own inputs, so the fast path refuses whenever either
# side touches them (root-level files count as coupled).
COUPLED_PREFIXES = ("mods/", "tools/", "tests/", "autofactory/", ".github/")
# GitHub computes mergeability lazily; a bounded retry covers UNKNOWN.
FAST_MERGEABLE_ATTEMPTS = 3
FAST_MERGEABLE_RETRY_S = 2.0
_GITHUB_REMOTE_RE = re.compile(
    r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$", re.IGNORECASE
)
_PR_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/\d+", re.IGNORECASE)
_FAILED_CONCLUSIONS = frozenset(
    {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STALE", "STARTUP_FAILURE"}
)
_PASSED_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_FAILED_STATES = frozenset({"FAILURE", "ERROR"})
_PASSED_STATES = frozenset({"SUCCESS"})
_URL_KEYS = ("detailsUrl", "targetUrl", "url", "link")
# A repair card in one of these stages, or queued/running anywhere, still owns
# the PR: the merge waits for it instead of rebasing underneath it.
_ACTIVE_REPAIR_STAGES = frozenset(
    {Stage.BACKLOG, Stage.RESEARCHING, Stage.AUTHORING, Stage.VERIFYING}
)
_ACTIVE_REPAIR_STATUSES = frozenset({ItemStatus.QUEUED, ItemStatus.RUNNING})


class MergeError(Exception):
    """A merge run cannot continue; the caller blocks the item with the message."""


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    item: Item
    error: str = ""
    error_class: str = ""
    detail: str = ""
    exec_status: str = ""
    deferred: bool = False


@dataclass(frozen=True)
class _ArmedPoll:
    """The armed poll result: a terminal outcome, or fall through to this run."""

    outcome: MergeOutcome | None = None
    arm_allowed: bool = False


def _merge_batch_policy(cfg: FactoryConfig | None) -> MergeBatchConfig | None:
    scheduler = getattr(getattr(cfg, "app", None), "scheduler", None) if cfg else None
    policy = getattr(scheduler, "merge_batch", None)
    return policy if isinstance(policy, MergeBatchConfig) else None


def _queue_wait_fields(
    cfg: FactoryConfig | None,
    gh_bin: str,
    slug: str,
    repo_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Measured merge-group drain fields and the batch policy for queue waits."""
    policy = _merge_batch_policy(cfg) or MergeBatchConfig()
    scheduler = getattr(getattr(cfg, "app", None), "scheduler", None) if cfg else None
    depth = max(1, int(getattr(scheduler, "merge_queue_depth", 20) or 20))
    group_seconds, _samples = measure_merge_group_seconds(
        gh_bin, slug, cwd=repo_dir, sample=policy.drain_sample
    )
    budget, _rebased = adaptive_wait_budget(
        depth, group_seconds, drift_ratio=policy.drain_drift_ratio
    )
    return {
        "queue_group_seconds": group_seconds,
        "queue_wait_budget_s": budget,
        "queue_depth": depth,
    }, {"policy": policy, "depth": depth, "group_seconds": group_seconds, "budget": budget}


class _MergeLockHeartbeat:
    """Renew the merge lock once a minute for as long as one scope holds it.

    Each locked scope (prepare, admit) runs under its own heartbeat: the CI wait
    in between holds no lock and needs no renewal. ``start`` raising aborts the
    scope (a hold nobody renews would let the ten-minute TTL lapse under a slow
    gate or merge call). The thread owns its DB connection and closes it on
    exit; a failed renewal stops the heartbeats and records the fact.
    """

    def __init__(
        self,
        db: FactoryDB,
        holder: str,
        *,
        actor: str,
        interval_s: float | None = None,
        ttl_s: float | None = None,
    ) -> None:
        self._db = db
        self._holder = holder
        self._actor = actor
        self._interval = max(
            0.01, float(MERGE_LOCK_HEARTBEAT_S if interval_s is None else interval_s)
        )
        self._ttl = ttl_s
        self._stop = threading.Event()
        self.lost = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Begin renewing; raises when no thread can run (the merge must abort)."""
        thread = threading.Thread(
            target=self._run, name=f"merge-lock-{self._holder}", daemon=True
        )
        thread.start()
        self._thread = thread

    def _run(self) -> None:
        try:
            while not self._stop.wait(self._interval):
                if not self._db.acquire_merge_lock(
                    self._holder, ttl_s=self._ttl, actor=self._actor
                ):
                    self.lost.set()
                    self._db.append_event(
                        "merge_queue",
                        "lock",
                        "merge.lock_renewal_failed",
                        self._actor,
                        {"holder": self._holder},
                    )
                    return
        finally:
            self._db.close_thread_connection()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)


def run_merge_stage(
    db: FactoryDB, cfg: FactoryConfig, item: Item, *, actor: str = "runtime"
) -> MergeOutcome:
    """Execute one queued ``merge_pr`` item: merge, block, or hand the wait to GitHub."""
    merge = _merge_state(item)
    if str(merge.get("state") or "") == "merged":
        return MergeOutcome(ok=True, item=db.get_item(item.id) or item, exec_status="merged")
    if str(merge.get("state") or "") == "blocked" and item.status is ItemStatus.BLOCKED:
        # Still blocked: nothing to do. A job re-queued by the retry button runs.
        return MergeOutcome(ok=True, item=db.get_item(item.id) or item, exec_status="blocked")
    pr_number = int(merge.get("pr_number") or 0)
    if pr_number <= 0:
        return _block(
            db, item, merge, "the merge job carries no pr_number", actor=actor, step="resolve"
        )
    arm_allowed = True
    foreign_check = True
    if str(merge.get("state") or "") == "armed":
        polled = _poll_armed(db, cfg, item, merge, actor=actor)
        if polled.outcome is not None:
            return polled.outcome
        item = db.get_item(item.id) or item
        merge = _merge_state(item)
        arm_allowed = bool(polled.arm_allowed)
        foreign_check = False
    repair = _active_repair_item(db, item, merge, pr_number)
    if repair is not None:
        # The repair may push to the same branch; rebasing under it would race.
        # Requeue with backoff and let the repair land first.
        db.update_item(
            item.id,
            expected_version=item.version,
            next_retry_at=time.time() + REPAIR_WAIT_S,
            actor=actor,
        )
        return MergeOutcome(
            ok=True,
            item=item,
            error=f"repair {repair.id} is active ({repair.stage.value}/{repair.status.value})",
            detail=(
                f"repair {repair.id} is still active "
                f"({repair.stage.value}/{repair.status.value}); the merge waits for it"
            ),
            exec_status="deferred",
            deferred=True,
        )
    if str(merge.get("queue_rearm_head") or ""):
        rearmed = _try_queue_rearm(
            db, cfg, item, merge, pr_number=pr_number, actor=actor
        )
        if rearmed is not None:
            return rearmed
        item = db.get_item(item.id) or item
        merge = _merge_state(item)
    policy = _merge_batch_policy(cfg)
    if policy is not None and policy.enabled:
        from autofactory.pipeline import merge_batch

        batch_outcome = merge_batch.handle_merge_job(
            db, cfg, item, merge, pr_number=pr_number, actor=actor
        )
        if batch_outcome is not None:
            return batch_outcome
        item = db.get_item(item.id) or item
        merge = _merge_state(item)
    # The merge queue's lock is taken twice — for PREPARE and for ADMIT — and
    # the CI wait in between holds nothing, so two jobs can wait together.
    try:
        return _merge(
            db,
            cfg,
            item,
            merge,
            pr_number=pr_number,
            actor=actor,
            arm_allowed=arm_allowed,
            foreign_check=foreign_check,
        )
    except MergeError as exc:
        # A tooling failure (gh schema, clone, git) is not repair work for an
        # agent: block without spawning a technical item, so a code defect can
        # never seed a stream of agent cards.
        fresh = db.get_item(item.id) or item
        detail = str(exc)[:OUTPUT_EXCERPT]
        return _block(
            db,
            fresh,
            _merge_state(fresh),
            f"merge preparation failed: {detail}"[:1000],
            actor=actor,
            step="prepare",
        )


class _PrepareRetry(Exception):
    """The base moved after the gate: the tree was gated against a stale commit."""


def _prepare(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    actor: str,
    arm_allowed: bool = True,
    foreign_check: bool = True,
) -> MergeOutcome | None:
    """PREPARE: resolve, fast path, clone, rebase, gate, push; never the merge call.

    Returns the terminal outcome when the job ends here, or ``None`` once the
    tree is gated and pushed, with ``head_sha``, ``gated_base`` and the state
    persisted for the unlocked CI wait and admission. Raises ``_PrepareRetry``
    when the base moved after the gate: nothing was pushed, and the caller
    re-prepares (bounded) rather than merge an untested combination.
    """
    github = cfg.app.github
    gh_bin = str(getattr(github, "gh_binary", "") or "gh")
    remote = str(getattr(github, "remote", "") or "origin")
    base = str(getattr(github, "base_branch", "") or "main")
    repo_dir = Path(cfg.app.paths.repo_dir)
    batch = _repair_batch_policy(cfg)

    # ---- 1. Resolve the PR: open, this origin, base main; pin the head sha.
    view = _gh_json(gh_bin, ["pr", "view", str(pr_number), "--json", _GH_VIEW_FIELDS], repo_dir)
    state = str(view.get("state") or "")
    if state == "MERGED":
        # A second run on a merged PR reports merged and does nothing else.
        return _merged(
            db, item, merge, merge_commit=_merge_oid(view), actor=actor,
            detail="already merged", repo_dir=repo_dir,
        )
    if state != "OPEN":
        return _block(
            db,
            item,
            merge,
            f"PR #{pr_number} is {state or 'in an unknown state'}, not open",
            actor=actor,
            step="resolve",
        )
    base_ref = str(view.get("baseRefName") or "")
    if base_ref != base:
        return _block(
            db,
            item,
            merge,
            f"PR #{pr_number} targets {base_ref or 'an unknown base'!r}, not {base!r}",
            actor=actor,
            step="resolve",
        )
    refused = _fork_refusal(view, repo_dir, remote)
    if refused:
        return _block(db, item, merge, refused, actor=actor, step="resolve")
    head_branch = str(view.get("headRefName") or merge.get("head_branch") or "")
    head_sha = str(view.get("headRefOid") or "")
    if not head_branch or not head_sha:
        return _block(
            db,
            item,
            merge,
            f"gh returned no head branch/sha for PR #{pr_number}",
            actor=actor,
            step="resolve",
        )
    # A conflict verdict is terminal only after the PR is closed. A fresh run on
    # an open PR must re-evaluate the conflict instead of inheriting the flag
    # that makes wait, retry and auto-retry passes skip the job forever.
    merge.pop("conflict_verdict", None)
    merge = {
        **merge,
        "state": "running",
        "head_branch": head_branch,
        "head_sha": head_sha,
        "gated_base": "",
        "pr_url": str(view.get("url") or merge.get("pr_url") or ""),
    }
    item = db.update_item(
        item.id, expected_version=item.version, spec=_merge_spec(item, merge), actor=actor
    )
    _record_step(db, item, actor=actor, step="resolve", status="ok", detail=f"head {head_sha[:12]}")
    _record_state(db, item, merge, actor=actor)
    if foreign_check and view.get("autoMergeRequest") is not None:
        # A PR someone else armed is the owner's call; this job never adopts it.
        return _block(
            db,
            item,
            merge,
            f"PR #{pr_number} already has auto-merge set by someone else; "
            "this merge job does not adopt another owner's arm",
            actor=actor,
            step="armed",
        )

    fast = _try_fast_merge(
        db,
        item,
        merge,
        cfg,
        pr_number=pr_number,
        gh_bin=gh_bin,
        repo_dir=repo_dir,
        remote=remote,
        base=base,
        head_branch=head_branch,
        head_sha=head_sha,
        slug=_pr_slug(str(merge.get("pr_url") or view.get("url") or "")),
        actor=actor,
    )
    if fast is not None:
        return fast
    # The fast path may have persisted gated_base before falling back; re-read
    # so the rebase path's own persist does not race its stale version.
    item = db.get_item(item.id) or item

    tree = _clone_for_merge(cfg, repo_dir, pr_number, remote, base, head_branch)
    try:
        # ---- 2. Rebase onto current origin/main in the throwaway clone.
        fetched = _git_out(tree, "rev-parse", f"refs/remotes/{remote}/{head_branch}")
        if fetched != head_sha:
            return _block(
                db,
                item,
                merge,
                f"PR head moved while merging: gh reported {head_sha[:12]}, "
                f"fetched {fetched[:12]}",
                actor=actor,
                step="rebase",
            )
        base_ref_name = f"refs/remotes/{remote}/{base}"
        base_sha = _git_out(tree, "rev-parse", base_ref_name)
        already_based = _git_ok(tree, "merge-base", "--is-ancestor", base_ref_name, "HEAD")
        if already_based:
            _record_step(
                db, item, actor=actor, step="rebase", status="skipped",
                detail=f"head already contains {remote}/{base}",
            )
            head_for_checks = head_sha
        else:
            proc = _git(tree, "rebase", base_ref_name)
            if proc.returncode != 0:
                ledger = _ledger_resolve_rebase(
                    tree, repo_dir, base_ref=base_ref_name, head_sha=head_sha, base_sha=base_sha
                )
                if ledger.get("ok"):
                    head_for_checks = str(ledger.get("head") or _git_out(tree, "rev-parse", "HEAD"))
                    _record_step(
                        db, item, actor=actor, step="rebase", status="ok",
                        detail=(
                            f"rebased {head_sha[:12]} onto {remote}/{base} -> "
                            f"{head_for_checks[:12]} (ledger-merged "
                            f"{', '.join(ledger.get('resolved') or []) or 'generated ledgers'})"
                        )[:2000],
                    )
                else:
                    paths = list(ledger.get("paths") or [])
                    output = str(ledger.get("detail") or _excerpt(proc))
                    _git(tree, "rebase", "--abort")
                    if ledger.get("kind") == "gate_policy":
                        reason = (
                            "ledger verification failed during rebase: "
                            + (output.splitlines()[0] if output else "failed")
                        )[:1000]
                        blocker = mb.make_blocker(
                            cls="gate_policy",
                            source="rebase",
                            reason=reason,
                            paths=paths,
                            head_sha=head_sha,
                            base_sha=base_sha,
                            attempts=1,
                        )
                        return _block(
                            db,
                            item,
                            merge,
                            reason,
                            actor=actor,
                            step="rebase",
                            fix_title=(
                                f"Regenerate and verify ledgers for PR #{pr_number}; "
                                "never hand-merge generated ledgers"
                            ),
                            fix_output=output,
                            batch=batch,
                            base_sha=base_sha,
                            blocker=blocker,
                        )
                    if not paths:
                        paths = _conflicted_paths(tree)
                    reason = (
                        "rebase onto the current base conflicted; "
                        f"paths: {', '.join(paths) or 'unknown'}"
                    )
                    blocker = mb.make_blocker(
                        cls="conflict" if paths else "unknown",
                        source="rebase",
                        reason=reason,
                        paths=paths,
                        head_sha=head_sha,
                        base_sha=base_sha,
                        attempts=1,
                    )
                    return _block(
                        db,
                        item,
                        merge,
                        reason,
                        actor=actor,
                        step="rebase",
                        fix_title=(
                            f"Rebase PR #{pr_number}; never hand-merge generated "
                            "ledgers — regenerate and verify"
                        ),
                        fix_paths=paths,
                        fix_output=output,
                        batch=batch,
                        base_sha=base_sha,
                        blocker=blocker,
                    )
            head_for_checks = _git_out(tree, "rev-parse", "HEAD")
            _record_step(
                db, item, actor=actor, step="rebase", status="ok",
                detail=f"rebased {head_sha[:12]} onto {remote}/{base} -> {head_for_checks[:12]}",
            )
        # The sha the gates and CI verdicts belong to is the one that now stands.
        merge = {**merge, "head_sha": head_for_checks}

        # ---- 3. The repo's local gate on the rebased tree: red never merges.
        gate_block = _gate_or_block(
            db, item, merge, tree, pr_number, remote=remote, base=base, actor=actor,
            batch=batch,
        )
        if gate_block is not None:
            return gate_block

        # ---- 3b. The gate tested this head against ``base_sha`` only. If the
        # base moved while the gate ran, that verdict no longer covers the live
        # tip: push nothing and prepare again (bounded by the round loop).
        base_now = _remote_branch_sha(repo_dir, remote, base)
        if base_now != base_sha:
            _record_step(
                db, item, actor=actor, step="rebase", status="retry",
                detail=(
                    f"{remote}/{base} moved from {base_sha[:12]} to "
                    f"{base_now[:12]} during the gate; nothing was pushed"
                ),
            )
            raise _PrepareRetry()

        # ---- 4. Push the rebased head (never for a no-op rebase) under a lease.
        if head_for_checks != head_sha:
            proc = _git(
                tree,
                "push",
                f"--force-with-lease=refs/heads/{head_branch}:{head_sha}",
                remote,
                f"HEAD:refs/heads/{head_branch}",
            )
            if proc.returncode != 0:
                output = _excerpt(proc)
                reason = "pushing the rebased head failed: " + output[:800]
                blocker = mb.classify(
                    reason,
                    source="rebase",
                    head_sha=head_for_checks,
                    base_sha=base_sha,
                    attempts=1,
                )
                return _block(
                    db,
                    item,
                    merge,
                    reason,
                    actor=actor,
                    step="push",
                    fix_title=f"Push the rebased PR #{pr_number}",
                    fix_output=output,
                    batch=batch,
                    blocker=blocker,
                )
            _record_step(db, item, actor=actor, step="push", status="ok",
                         detail=f"pushed {head_for_checks[:12]}")
        else:
            _record_step(db, item, actor=actor, step="push", status="skipped",
                         detail="no-op rebase; the existing head stands")

        # ---- 5. Hand the wait to GitHub when the branch rules arm it; either
        # way the CI wait itself runs in _merge with no lock held.
        merge = {**merge, "gated_base": base_sha, "head_sha": head_for_checks}
        item = db.update_item(
            item.id, expected_version=item.version, spec=_merge_spec(item, merge), actor=actor
        )
        if arm_allowed:
            armed = _arm_github_merge(
                db,
                item,
                merge,
                gh_bin=gh_bin,
                base=base,
                repo_dir=repo_dir,
                pr_number=pr_number,
                head_sha=head_for_checks,
                cfg=cfg,
                actor=actor,
            )
            if armed is not None:
                return armed
        _record_step(
            db, item, actor=actor, step="prepare", status="ok",
            detail=(
                f"gated {head_for_checks[:12]} on {remote}/{base} at "
                f"{base_sha[:12]}; the CI wait holds no lock"
            ),
        )
        _record_state(db, item, merge, actor=actor)
        return None
    finally:
        shutil.rmtree(tree, ignore_errors=True)


@dataclass(frozen=True)
class _Prepared:
    """One PREPARE scope's result: an outcome, a same-round retry, or a gated tree."""

    item: Item
    merge: dict[str, Any]
    outcome: MergeOutcome | None = None
    retry: bool = False


@dataclass(frozen=True)
class _Admitted:
    """One ADMIT scope's result: an outcome, or a base that moved (next round)."""

    outcome: MergeOutcome | None = None
    retry_round: bool = False


def _merge(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    actor: str,
    arm_allowed: bool = True,
    foreign_check: bool = True,
) -> MergeOutcome:
    """Round loop: PREPARE (lock) -> CI wait (no lock) -> ADMIT (lock).

    The invariant: a merge lands only while the PR head is the sha this job
    gated and pushed and origin/<base> is the commit it rebased onto. GitHub's
    checks run per head push, not against a base, so a base that moved after the
    gate invalidates the verification: re-prepare (bounded), never merge an
    untested combination. A busy prepare lock defers at once; past three rounds
    of a moving base the job defers with a backoff, visible in its step events.
    """
    github = cfg.app.github
    gh_bin = str(getattr(github, "gh_binary", "") or "gh")
    remote = str(getattr(github, "remote", "") or "origin")
    base = str(getattr(github, "base_branch", "") or "main")
    repo_dir = Path(cfg.app.paths.repo_dir)
    rounds = 0
    while True:
        rounds += 1
        prepared = _Prepared(item, merge)
        for _attempt in range(MERGE_PREPARE_ATTEMPTS):
            prepared = _prepare_with_lock(
                db,
                cfg,
                item,
                merge,
                pr_number=pr_number,
                arm_allowed=arm_allowed,
                foreign_check=foreign_check,
                actor=actor,
            )
            if prepared.outcome is not None:
                return prepared.outcome
            item, merge = prepared.item, prepared.merge
            if not prepared.retry:
                break
            _record_step(
                db, item, actor=actor, step="prepare", status="retry",
                detail="the base moved after the gate; preparing again in this round",
            )
        if prepared.retry:
            if rounds >= MERGE_MAX_ROUNDS:
                return _defer_merge(
                    db, item, actor=actor, wait_s=MERGE_ROUND_BACKOFF_S, step="prepare",
                    detail=(
                        f"{remote}/{base} moved after the gate in every prepare of "
                        f"{rounds} round(s); deferring instead of merging an "
                        "untested combination"
                    ),
                )
            continue
        head_sha = str(merge.get("head_sha") or "")
        waited, ci_urls = _ci_wait_or_block(
            db,
            item,
            merge,
            gh_bin=gh_bin,
            repo_dir=repo_dir,
            pr_number=pr_number,
            head_sha=head_sha,
            actor=actor,
            batch=_repair_batch_policy(cfg),
        )
        if waited is not None:
            return waited
        admitted = _admit_with_lock(
            db,
            cfg,
            item,
            merge,
            pr_number=pr_number,
            head_sha=head_sha,
            ci_urls=ci_urls,
            actor=actor,
        )
        if admitted.outcome is not None:
            return admitted.outcome
        if rounds >= MERGE_MAX_ROUNDS:
            return _defer_merge(
                db, item, actor=actor, wait_s=MERGE_ROUND_BACKOFF_S, step="admit",
                detail=(
                    f"{remote}/{base} moved before admission in {rounds} round(s); "
                    "deferring instead of merging an untested combination"
                ),
            )


def _prepare_with_lock(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    arm_allowed: bool,
    foreign_check: bool,
    actor: str,
) -> _Prepared:
    """One locked PREPARE scope; a busy queue defers the job with a short backoff."""
    holder = f"merge:{item.id}"
    if not db.acquire_merge_lock(holder, actor=actor):
        return _Prepared(
            item,
            merge,
            outcome=_defer_merge(
                db, item, actor=actor, wait_s=MERGE_LOCK_RETRY_S, step="prepare",
                detail=f"merge queue busy: {db.merge_lock_holder() or 'another merge'} owns it",
            ),
        )
    heartbeat = _MergeLockHeartbeat(db, holder, actor=actor)
    try:
        try:
            heartbeat.start()
        except RuntimeError as exc:
            # Without a renewal the ten-minute TTL would lapse under a slow
            # gate; abort this scope instead of running it unprotected.
            fresh = db.get_item(item.id) or item
            return _Prepared(
                fresh,
                _merge_state(fresh),
                outcome=_block(
                    db,
                    fresh,
                    _merge_state(fresh),
                    f"the merge lock heartbeat could not start ({exc}); "
                    "the merge aborted rather than run unprotected",
                    actor=actor,
                    step="lock",
                ),
            )
        try:
            outcome = _prepare(
                db,
                cfg,
                item,
                merge,
                pr_number=pr_number,
                arm_allowed=arm_allowed,
                foreign_check=foreign_check,
                actor=actor,
            )
        except _PrepareRetry:
            fresh = db.get_item(item.id) or item
            return _Prepared(fresh, _merge_state(fresh), retry=True)
        if outcome is not None:
            return _Prepared(item, merge, outcome=outcome)
        fresh = db.get_item(item.id) or item
        return _Prepared(fresh, _merge_state(fresh))
    finally:
        heartbeat.stop()
        db.release_merge_lock(holder, actor=actor)


def _probe_ci_checks(
    gh_bin: str, pr_number: int, cwd: Path
) -> tuple[list[dict[str, Any]], Mapping[str, Any]]:
    """Best-effort failed-check evidence for the live PR view; empty on failure."""
    try:
        view = _gh_json(
            gh_bin,
            [
                "pr", "view", str(pr_number), "--json",
                "state,mergeable,mergeStateStatus,statusCheckRollup",
            ],
            cwd,
        )
    except MergeError:
        return [], {}
    return mb.failed_checks(view.get("statusCheckRollup")), view


def _rerun_failed_ci_once(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    checks: list[dict[str, Any]],
    gh_bin: str,
    repo_dir: Path,
    pr_number: int,
    head_sha: str,
    actor: str,
    batch: RepairBatchConfig | None,
) -> tuple[dict[str, Any] | None, str]:
    """Trigger one bounded failed-job rerun per head; returns (rerun, new_detail)."""
    if str(merge.get("ci_rerun_head") or "") == head_sha:
        return None, ""
    run_id = next(
        (str(check.get("id") or "") for check in checks if str(check.get("id") or "")),
        "",
    )
    if not run_id:
        return None, ""
    merge["ci_rerun_head"] = head_sha
    try:
        proc = subprocess.run(
            [gh_bin, "run", "rerun", run_id, "--failed"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "api_failure", "detail": f"{type(exc).__name__}: {exc}"}, ""
    if proc.returncode != 0:
        return {
            "status": "api_failure",
            "detail": _excerpt(proc)[:400],
        }, ""
    second_status, second_detail, _urls = _wait_for_checks(
        gh_bin, pr_number, head_sha, repo_dir
    )
    if second_status == "green":
        return {"status": "green", "detail": second_detail}, second_detail
    if mb.is_infra_text(second_detail):
        return {"status": "infra", "detail": second_detail}, second_detail
    if second_status == "red":
        return {"status": "red", "detail": second_detail}, second_detail
    return {
        "status": "api_failure" if second_status == "stale" else "red",
        "detail": second_detail,
    }, second_detail


def _ci_wait_or_block(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    gh_bin: str,
    repo_dir: Path,
    pr_number: int,
    head_sha: str,
    actor: str,
    batch: RepairBatchConfig | None = None,
) -> tuple[MergeOutcome | None, list[str]]:
    """Wait for GitHub's checks on the gated head; no lock is held meanwhile."""
    ci_status, ci_detail, ci_urls = _wait_for_checks(gh_bin, pr_number, head_sha, repo_dir)
    if ci_status == "stale":
        # The PR record never acknowledged our own push: tooling, not a
        # failing check, so this blocks without an agent repair card.
        blocker = mb.make_blocker(
            cls="unknown", source="ci",
            reason=f"PR #{pr_number} did not confirm the pushed head: {ci_detail}",
            head_sha=head_sha, base_sha=str(merge.get("gated_base") or ""),
        )
        _record_step(db, item, actor=actor, step="ci", status="stale",
                     detail=ci_detail[:OUTPUT_EXCERPT])
        return _block(
            db,
            item,
            merge,
            f"PR #{pr_number} did not confirm the pushed head: {ci_detail}"[:1000],
            actor=actor,
            step="ci",
            blocker=blocker,
        ), []
    if ci_status != "green":
        base_sha = str(merge.get("gated_base") or "")
        checks, live_view = _probe_ci_checks(gh_bin, pr_number, repo_dir)
        tests = mb.tests_from_output(ci_detail)
        attempts = 1
        if ci_status == "timeout":
            blocker = mb.make_blocker(
                cls="unknown", source="ci",
                reason=f"CI is not green on {head_sha[:12]}: {ci_detail}",
                head_sha=head_sha, base_sha=base_sha, checks=checks,
            )
            _record_step(db, item, actor=actor, step="ci", status=ci_status,
                         detail=ci_detail[:OUTPUT_EXCERPT])
            return _block(
                db, item, merge,
                f"CI is not green on {head_sha[:12]}: {ci_detail}"[:1000],
                actor=actor, step="ci", blocker=blocker,
            ), []
        rerun = None
        if ci_status == "red":
            rerun, new_detail = _rerun_failed_ci_once(
                db, item, merge, checks=checks, gh_bin=gh_bin, repo_dir=repo_dir,
                pr_number=pr_number, head_sha=head_sha, actor=actor, batch=batch,
            )
            if rerun is not None:
                attempts = 2
                if new_detail:
                    ci_detail = new_detail
        blocker = mb.classify_ci_failure(
            ci_detail,
            checks=checks,
            tests=tests,
            rerun=rerun,
            live_view=live_view,
            head_sha=head_sha,
            base_sha=base_sha,
            attempts=attempts,
        )
        _record_step(db, item, actor=actor, step="ci", status=ci_status,
                     detail=ci_detail[:OUTPUT_EXCERPT])
        if blocker["class"] in {"flake", "infra"}:
            return _block(
                db, item, merge,
                f"CI is not green on {head_sha[:12]}: {ci_detail}"[:1000],
                actor=actor, step="ci", blocker=blocker,
            ), []
        return _block(
            db,
            item,
            merge,
            f"CI is not green on {head_sha[:12]}: {ci_detail}"[:1000],
            actor=actor,
            step="ci",
            fix_title=f"Fix failing CI on PR #{pr_number}",
            fix_output=ci_detail,
            batch=batch,
            blocker=blocker,
        ), []
    _record_step(db, item, actor=actor, step="ci", status="ok", detail="green")
    return None, ci_urls


def _admit_with_lock(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    head_sha: str,
    ci_urls: list[str],
    actor: str,
) -> _Admitted:
    """One locked ADMIT scope; a busy queue is polled briefly, then deferred.

    The competing scope is bounded (a prepare by the gate timeout, an admit by
    its 300 s merge call), so the poll finds the free window a hot queue opens;
    past it the job defers rather than sit on a worker.
    """
    holder = f"merge:{item.id}"
    if not _acquire_lock_with_wait(
        db, holder, wait_s=MERGE_ADMIT_LOCK_WAIT_S, actor=actor
    ):
        return _Admitted(
            outcome=_defer_merge(
                db, item, actor=actor, wait_s=MERGE_LOCK_RETRY_S, step="admit",
                detail=f"merge queue busy: {db.merge_lock_holder() or 'another merge'} owns it",
            )
        )
    heartbeat = _MergeLockHeartbeat(db, holder, actor=actor)
    try:
        try:
            heartbeat.start()
        except RuntimeError as exc:
            fresh = db.get_item(item.id) or item
            return _Admitted(
                outcome=_block(
                    db,
                    fresh,
                    _merge_state(fresh),
                    f"the merge lock heartbeat could not start ({exc}); "
                    "the merge aborted rather than run unprotected",
                    actor=actor,
                    step="lock",
                )
            )
        return _admit(
            db,
            cfg,
            item,
            merge,
            pr_number=pr_number,
            head_sha=head_sha,
            ci_urls=ci_urls,
            actor=actor,
        )
    finally:
        heartbeat.stop()
        db.release_merge_lock(holder, actor=actor)


def _acquire_lock_with_wait(
    db: FactoryDB, holder: str, *, wait_s: float, actor: str
) -> bool:
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        if db.acquire_merge_lock(holder, actor=actor):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        time.sleep(min(MERGE_LOCK_POLL_S, remaining))


def _admit(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    head_sha: str,
    ci_urls: list[str],
    actor: str,
) -> _Admitted:
    """ADMIT: re-read the PR, prove the gated base is still the tip, merge pinned.

    Checks run per head push, so only ``head_sha`` checked against the gated
    base was tested. A moved head blocks; a moved base starts the next round.
    """
    github = cfg.app.github
    gh_bin = str(getattr(github, "gh_binary", "") or "gh")
    remote = str(getattr(github, "remote", "") or "origin")
    base = str(getattr(github, "base_branch", "") or "main")
    repo_dir = Path(cfg.app.paths.repo_dir)
    batch = _repair_batch_policy(cfg)

    again = _gh_json(
        gh_bin,
        ["pr", "view", str(pr_number), "--json", "state,mergeCommit,headRefOid"],
        repo_dir,
    )
    again_state = str(again.get("state") or "")
    if again_state == "MERGED":
        oid = _merge_oid(again)
        if not oid:
            return _Admitted(
                outcome=_block(
                    db,
                    item,
                    merge,
                    f"PR #{pr_number} is MERGED but its merge commit is unreadable",
                    actor=actor,
                    step="merge",
                )
            )
        return _Admitted(
            outcome=_merged(
                db, item, merge, merge_commit=oid, actor=actor,
                detail="PR merged before this run completed its own merge call",
                checks=ci_urls, repo_dir=repo_dir,
            )
        )
    if again_state != "OPEN":
        return _Admitted(
            outcome=_block(
                db,
                item,
                merge,
                f"PR #{pr_number} became {again_state or 'unknown'} before the merge",
                actor=actor,
                step="merge",
            )
        )
    moved = str(again.get("headRefOid") or "")
    if moved and moved != head_sha:
        return _Admitted(
            outcome=_block(
                db,
                item,
                merge,
                f"head moved from {head_sha[:12]} to {moved[:12]} after checks",
                actor=actor,
                step="merge",
            )
        )
    gated_base = str(merge.get("gated_base") or "")
    base_now = _remote_branch_sha(repo_dir, remote, base)
    if not gated_base or base_now != gated_base:
        _record_step(
            db, item, actor=actor, step="admit", status="retry",
            detail=(
                f"{remote}/{base} moved from {gated_base[:12] or 'unknown'} to "
                f"{base_now[:12] or 'unknown'} after the gate; re-preparing"
            ),
        )
        return _Admitted(retry_round=True)
    slug = _pr_slug(str(merge.get("pr_url") or ""))
    queue_mode = False
    if slug:
        try:
            queue_mode = _arm_mode(_gh_rules(gh_bin, slug, base, repo_dir)) == "queue"
        except MergeError:
            queue_mode = False
    # No hard-coded shortcut around this call: green local gate AND green CI
    # on this sha are the only entry conditions, and a conflict never reaches it.
    proc = _gh_merge(gh_bin, repo_dir, pr_number, match_sha=head_sha, auto=queue_mode)
    if proc.returncode != 0:
        return _Admitted(
            outcome=_block(
                db,
                item,
                merge,
                f"gh pr merge failed (rc={proc.returncode}): {_excerpt(proc)[:800]}",
                actor=actor,
                step="merge",
                fix_title=f"Finish the merge of PR #{pr_number}",
                fix_output=_excerpt(proc),
                batch=batch,
            )
        )
    final = _gh_json(
        gh_bin,
        ["pr", "view", str(pr_number), "--json", "state,mergeCommit,headRefOid,autoMergeRequest"],
        repo_dir,
    )
    final_state = str(final.get("state") or "").upper()
    final_oid = _merge_oid(final)
    if final_state == "MERGED" or final_oid:
        if not final_oid:
            return _Admitted(
                outcome=_block(
                    db,
                    item,
                    merge,
                    f"PR #{pr_number} reports MERGED but its merge commit is unreadable",
                    actor=actor,
                    step="merge",
                )
            )
        return _Admitted(
            outcome=_merged(
                db,
                item,
                merge,
                merge_commit=final_oid,
                actor=actor,
                detail="merged",
                checks=ci_urls,
                repo_dir=repo_dir,
            )
        )
    probe: dict[str, Any] = {}
    if slug:
        try:
            probe = probe_pr_queue(gh_bin, slug, pr_number, cwd=repo_dir, base=base)
        except PullRequestListError:
            probe = {}
    in_queue = bool(probe.get("in_queue")) or final.get("autoMergeRequest") is not None
    if final_state == "OPEN" and (queue_mode or in_queue):
        now = time.time()
        wait_fields, wait_info = _queue_wait_fields(cfg, gh_bin, slug, repo_dir)
        armed = {
            **merge,
            "state": "armed",
            "mode": "queue" if queue_mode else "auto",
            "owner": "github",
            "armed_head": head_sha,
            "armed_at": now,
            "queue_state": "armed",
            "queue_entered_head": "",
            "queue_pr_id": str(probe.get("pr_id") or ""),
            **wait_fields,
            "queue_deadline_at": now + float(wait_info["budget"]),
        }
        item = db.update_item(
            item.id, expected_version=item.version, spec=_merge_spec(item, armed), actor=actor
        )
        emit_queue_event(
            db,
            pr_number,
            "pr.merge_queue_rearmed"
            if int(armed.get("queue_ejections") or 0) > 0
            else "pr.merge_queue_enqueued",
            {
                "pr_number": pr_number,
                "head_sha": head_sha,
                "mode": armed["mode"],
                "source": "merge_job",
            },
            actor=actor,
        )
        detail = f"merge queue owns the merge at {head_sha[:12]}"
        _record_step(db, item, actor=actor, step="armed", status="ok", detail=detail)
        _record_state(db, item, armed, actor=actor)
        return _Admitted(
            outcome=_defer_armed_poll(db, item, actor=actor, detail=detail)
        )
    return _Admitted(
        outcome=_block(
            db,
            item,
            merge,
            f"PR #{pr_number} is still {final_state or 'unknown'} after the merge call",
            actor=actor,
            step="merge",
        )
    )


def _defer_merge(
    db: FactoryDB,
    item: Item,
    *,
    actor: str,
    wait_s: float,
    step: str,
    detail: str,
) -> MergeOutcome:
    """Requeue the job with a backoff and record why; the runtime settles queued."""
    item = db.update_item(
        item.id,
        expected_version=item.version,
        next_retry_at=time.time() + wait_s,
        actor=actor,
    )
    _record_step(db, item, actor=actor, step=step, status="deferred", detail=detail)
    return MergeOutcome(
        ok=True, item=item, detail=detail, exec_status="deferred", deferred=True
    )


def _remote_branch_sha(repo_dir: Path, remote: str, base: str) -> str:
    """The branch tip the remote reports right now ('' when the branch is gone)."""
    proc = _git(repo_dir, "ls-remote", remote, f"refs/heads/{base}")
    if proc.returncode != 0:
        raise MergeError(
            f"git ls-remote {remote} refs/heads/{base} failed: {_excerpt(proc)[:400]}"
        )
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{base}":
            return parts[0]
    return ""


def _defer_armed_poll(
    db: FactoryDB, item: Item, *, actor: str, detail: str
) -> MergeOutcome:
    """Set the next poll; the runtime settles the deferred outcome back to queued."""
    item = db.update_item(
        item.id,
        expected_version=item.version,
        next_retry_at=time.time() + ARMING_POLL_S,
        actor=actor,
    )
    return MergeOutcome(
        ok=True, item=item, detail=detail, exec_status="deferred", deferred=True
    )


def _arm_github_merge(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    gh_bin: str,
    base: str,
    repo_dir: Path,
    pr_number: int,
    head_sha: str,
    cfg: FactoryConfig | None = None,
    actor: str,
) -> MergeOutcome | None:
    """Arm GitHub to own the merge wait when the base branch's rules require it.

    Both modes pass ``--auto``: with pending checks GitHub enables auto-merge and
    queues the PR once checks pass; with green checks it adds the PR to the
    queue immediately. Returns deferred when armed, blocked when another owner
    already armed the PR, and ``None`` when this run must poll checks itself.
    """
    slug = _pr_slug(str(merge.get("pr_url") or ""))
    if not slug:
        _record_step(
            db, item, actor=actor, step="armed", status="skipped",
            detail="no repository slug on the merge job; checks are polled here",
        )
        return None
    try:
        rules = _gh_rules(gh_bin, slug, base, repo_dir)
    except MergeError as exc:
        _record_step(
            db, item, actor=actor, step="armed", status="skipped",
            detail=f"the base rules probe failed, so nothing is armed: {exc}"[:800],
        )
        return None
    mode = _arm_mode(rules)
    if not mode:
        _record_step(
            db, item, actor=actor, step="armed", status="skipped",
            detail=(
                "the base branch does not require the gate check; checks are polled here"
            ),
        )
        return None
    try:
        view = _gh_json(
            gh_bin, ["pr", "view", str(pr_number), "--json", _ARM_VIEW_FIELDS], repo_dir
        )
    except MergeError as exc:
        _record_step(
            db, item, actor=actor, step="armed", status="skipped",
            detail=f"the arm view failed, so nothing is armed: {exc}"[:800],
        )
        return None
    if view.get("autoMergeRequest") is not None:
        own_arm = str(merge.get("owner") or "") == "github" and (
            str(merge.get("armed_head") or "") == head_sha
            or int(merge.get("queue_retries") or 0) > 0
            or int(merge.get("queue_ejections") or 0) > 0
        )
        if own_arm:
            _stop_arm(merge, gh_bin=gh_bin, repo_dir=repo_dir, dequeue=True)
        else:
            return _block(
                db,
                item,
                merge,
                f"PR #{pr_number} already has auto-merge set by someone else; "
                "this merge job does not adopt another owner's arm",
                actor=actor,
                step="armed",
            )
    rollup = view.get("statusCheckRollup") if isinstance(view.get("statusCheckRollup"), list) else []
    if _rollup_verdict(rollup)[0] == "red":
        _record_step(
            db, item, actor=actor, step="armed", status="skipped",
            detail="the checks are already red; the polled path blocks them",
        )
        return None
    if mode == "auto":
        other = _armed_auto_item(db, item.id)
        if other:
            _record_step(
                db, item, actor=actor, step="armed", status="skipped",
                detail=f"auto-merge is already armed on {other}; one arm at a time",
            )
            return None
    args = [
        "pr", "merge", str(pr_number), "--merge", "--auto",
        "--match-head-commit", head_sha,
    ]
    proc = subprocess.run(
        [gh_bin, *args], cwd=str(repo_dir), capture_output=True, text=True,
        timeout=300, check=False,
    )
    if proc.returncode != 0:
        _record_step(
            db, item, actor=actor, step="armed", status="refused",
            detail=f"{mode} arm refused (rc={proc.returncode}): {_excerpt(proc)}"[:800],
        )
        return None
    now = time.time()
    merge = {
        **merge,
        "state": "armed",
        "mode": mode,
        "owner": "github",
        "armed_head": head_sha,
        "armed_at": now,
        "blocked_reason": "",
    }
    if mode == "queue":
        wait_fields, wait_info = _queue_wait_fields(cfg, gh_bin, slug, repo_dir)
        merge.update(
            wait_fields,
            queue_state="armed",
            queue_entered_head="",
            queue_deadline_at=now + float(wait_info["budget"]),
        )
    item = db.update_item(
        item.id, expected_version=item.version, spec=_merge_spec(item, merge), actor=actor
    )
    if mode == "queue":
        emit_queue_event(
            db,
            pr_number,
            "pr.merge_queue_rearmed"
            if int(merge.get("queue_ejections") or 0) > 0
            else "pr.merge_queue_enqueued",
            {
                "pr_number": pr_number,
                "head_sha": head_sha,
                "mode": mode,
                "source": "merge_job",
            },
            actor=actor,
        )
    detail = (
        f"merge queue owns the merge at {head_sha[:12]}"
        if mode == "queue"
        else f"auto-merge armed at {head_sha[:12]}"
    )
    _record_step(db, item, actor=actor, step="armed", status="ok", detail=detail)
    _record_state(db, item, merge, actor=actor)
    return _defer_armed_poll(db, item, actor=actor, detail=detail)


def arm_mode(rules: list[dict[str, Any]] | None) -> str:
    """Public: 'queue', 'auto', or '' when the base does not require the gate check."""
    return _arm_mode(rules)


def _arm_mode(rules: list[dict[str, Any]] | None) -> str:
    """'queue', 'auto', or '': never an arm without a required ``gate`` check."""
    required_gate = False
    queue = False
    for rule in rules or []:
        kind = str(rule.get("type") or "")
        if kind == "required_status_checks":
            params = rule.get("parameters") if isinstance(rule.get("parameters"), dict) else {}
            for check in params.get("required_status_checks") or []:
                if isinstance(check, dict) and str(check.get("context") or "") == "gate":
                    required_gate = True
        elif kind == "merge_queue":
            queue = True
    if not required_gate:
        return ""
    return "queue" if queue else "auto"


def _gh_rules(gh_bin: str, slug: str, base: str, cwd: Path) -> list[dict[str, Any]] | None:
    """The base branch's rules; None when the endpoint returns no rule list."""
    value = _gh_json_value(
        gh_bin, ["api", f"repos/{slug}/rules/branches/{base}"], cwd
    )
    if not isinstance(value, list):
        return None
    return [rule for rule in value if isinstance(rule, dict)]


def _persist_merge(
    db: FactoryDB, item: Item, merge: dict[str, Any], *, actor: str
) -> Item:
    """CAS the merge spec, tolerating a racing spec write by re-reading once."""
    try:
        return db.update_item(
            item.id, expected_version=item.version, spec=_merge_spec(item, merge), actor=actor
        )
    except ConflictError:
        fresh = db.get_item(item.id) or item
        combined = {**_merge_state(fresh), **merge}
        return db.update_item(
            fresh.id,
            expected_version=fresh.version,
            spec=_merge_spec(fresh, combined),
            actor=actor,
        )


def _open_queue_resolver_case(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    evidence: dict[str, Any],
    *,
    actor: str,
) -> str:
    """Hand an exhausted merge-queue ejection to the resolver; '' on failure."""
    from autofactory import resolver

    pr_number = int(merge.get("pr_number") or 0)
    cls = str(evidence.get("class") or "unknown")
    reason = str(evidence.get("reason") or "")
    digest = hashlib.sha1(f"{cls}:{reason}".encode("utf-8")).hexdigest()[:10]
    key = f"merge_queue:{pr_slug(str(merge.get('pr_url') or ''))}:{pr_number}:{digest}"
    candidate = {
        "key": key,
        "family": "merge_queue_ejection",
        "kind": "merge_queue",
        "item_id": item.id,
        "evidence": {
            "pr_number": pr_number,
            "merge_item_id": item.id,
            "class": cls,
            "reason": reason,
            "detail": evidence.get("evidence") or {},
        },
    }
    try:
        case = resolver.ensure_case(
            db,
            candidate,
            repo_dir=Path(cfg.app.paths.repo_dir),
            actor=actor,
            cfg=cfg,
        )
    except Exception:  # noqa: BLE001 - a resolver failure must not hide the block
        return ""
    return case.id if case is not None else ""


def _handle_queue_ejection(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    evidence: dict[str, Any],
    *,
    gh_bin: str,
    repo_dir: Path,
    actor: str,
) -> _ArmedPoll:
    """Record an ejection/lost arm/timeout and apply its bounded recovery."""
    policy = _merge_batch_policy(cfg) or MergeBatchConfig()
    pr_number = int(merge.get("pr_number") or 0)
    armed_head = str(merge.get("armed_head") or "")
    cls = str(evidence.get("class") or "unknown")
    reason = str(evidence.get("reason") or "unknown")
    live_state = str(evidence.get("merge_state") or "").upper()
    blocker = mb.map_ejection_evidence(
        evidence,
        live_view={
            "state": "OPEN",
            "mergeStateStatus": live_state,
            "mergeable": "CONFLICTING" if live_state == "DIRTY" else "",
        },
        head_sha=armed_head,
        base_sha=str(merge.get("gated_base") or ""),
    )
    now = time.time()
    failure = _stop_arm(merge, gh_bin=gh_bin, repo_dir=repo_dir, dequeue=True)
    ejections = int(merge.get("queue_ejections") or 0) + 1
    emit_queue_event(
        db,
        pr_number,
        "pr.merge_queue_ejected",
        {
            "pr_number": pr_number,
            "head_sha": armed_head,
            "group_head": str(merge.get("queue_group_head") or ""),
            "class": cls,
            "reason": reason,
            "at": now,
        },
        actor=actor,
    )
    batch_id = str(merge.get("batch_id") or "")
    if batch_id:
        try:
            from autofactory.pipeline import merge_batch

            merge_batch.note_member_ejection(
                db, cfg, item, merge, evidence=evidence, actor=actor
            )
        except Exception:  # noqa: BLE001 - batch bookkeeping must not stop recovery
            pass
        merge = {
            key: value
            for key, value in merge.items()
            if not key.startswith("batch_")
        }
    merge = {
        **_disarm_spec(merge, state="queued"),
        "queue_state": "ejected",
        "queue_ejections": ejections,
        "queue_entered_head": "",
        "queue_group_head": "",
        "queue_pr_id": "",
        "queue_deadline_at": 0.0,
        "queue_ejection_class": cls,
        "queue_ejection_reason": reason,
        "queue_last_transition_at": now,
    }
    suffix = f" ({failure})" if failure else ""
    if cls in {"conflict", "behind", "head_moved"}:
        item = _persist_merge(db, item, merge, actor=actor)
        _record_step(
            db, item, actor=actor, step="armed", status="ejected",
            detail=(
                f"ejected from the merge queue ({cls}): {reason}; "
                f"re-preparing and re-arming{suffix}"
            )[:2000],
        )
        return _ArmedPoll(None, arm_allowed=True)
    if cls == "red":
        # Keep the ejected head as the baseline: disarming cleared armed_head,
        # and the repair card must move past the pre-repair PR head.
        detail_evidence = evidence.get("evidence")
        ejected_head = str(
            (
                detail_evidence.get("pr_head")
                if isinstance(detail_evidence, dict)
                else ""
            )
            or armed_head
            or ""
        )
        merge = {**merge, "head_sha": ejected_head}
        item = _persist_merge(db, item, merge, actor=actor)
        _record_step(
            db, item, actor=actor, step="armed", status="ejected",
            detail=f"ejected from the merge queue (red): {reason}{suffix}"[:2000],
        )
        red_blocker = {**blocker, "class": "code_red"} if blocker.get("class") in {
            "unknown", "conflict"
        } else blocker
        return _ArmedPoll(
            outcome=_block(
                db,
                item,
                merge,
                f"PR #{pr_number} was ejected from the merge queue: {reason}"[:1000],
                actor=actor,
                step="armed",
                fix_title=f"Fix failing merge queue check on PR #{pr_number}",
                fix_output=str(evidence.get("evidence") or reason)[:OUTPUT_EXCERPT],
                batch=_repair_batch_policy(cfg),
                blocker=red_blocker,
            )
        )
    retries = int(merge.get("queue_retries") or 0)
    limit = int(getattr(policy, "queue_retries", 2))
    if retries < limit:
        merge["queue_retries"] = retries + 1
        if cls != "timeout" and armed_head and not batch_id:
            # Retry the same gated head without re-running the local gate; a
            # moved base or head falls back to PREPARE. Batch members instead
            # re-enter the batch planner.
            merge["queue_rearm_head"] = armed_head
        item = _persist_merge(db, item, merge, actor=actor)
        detail = (
            f"ejected from the merge queue ({cls}): {reason}; "
            f"retry {retries + 1}/{limit}{suffix}"
        )
        _record_step(db, item, actor=actor, step="armed", status="retrying", detail=detail[:2000])
        outcome = _defer_merge(
            db, item, actor=actor, wait_s=QUEUE_RETRY_BACKOFF_S, step="armed", detail=detail
        )
        return _ArmedPoll(outcome=outcome, arm_allowed=True)
    case_id = _open_queue_resolver_case(db, cfg, item, merge, evidence, actor=actor)
    merge["queue_resolver_case"] = case_id or "unavailable"
    merge["queue_state"] = "exhausted"
    item = _persist_merge(db, item, merge, actor=actor)
    handoff = f"resolver case {case_id}" if case_id else "resolver case unavailable"
    text = (
        f"PR #{pr_number} left the merge queue ({cls}: {reason}) after "
        f"{retries} retries; {handoff}; PR stays open{suffix}"
    )
    return _ArmedPoll(
        outcome=_block(
            db, item, merge, text[:1000], actor=actor, step="armed",
            blocker=blocker,
        )
    )


def _try_queue_rearm(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    actor: str,
) -> MergeOutcome | None:
    """Re-arm an unchanged gated head after a flaky ejection without regating."""
    wanted = str(merge.get("queue_rearm_head") or "")
    if not wanted:
        return None
    github = cfg.app.github
    gh_bin = str(getattr(github, "gh_binary", "") or "gh")
    remote = str(getattr(github, "remote", "") or "origin")
    base = str(getattr(github, "base_branch", "") or "main")
    repo_dir = Path(cfg.app.paths.repo_dir)
    merge.pop("queue_rearm_head", None)
    try:
        view = _gh_json(
            gh_bin, ["pr", "view", str(pr_number), "--json", _ARM_VIEW_FIELDS], repo_dir
        )
    except MergeError:
        return None
    head = str(view.get("headRefOid") or "")
    if str(view.get("state") or "").upper() != "OPEN" or head != wanted:
        return None
    gated_base = str(merge.get("gated_base") or "")
    try:
        base_now = _remote_branch_sha(repo_dir, remote, base)
    except MergeError:
        base_now = ""
    if not gated_base or base_now != gated_base:
        return None
    item = _persist_merge(db, item, merge, actor=actor)
    return _arm_github_merge(
        db,
        item,
        merge,
        gh_bin=gh_bin,
        base=base,
        repo_dir=repo_dir,
        pr_number=pr_number,
        head_sha=head,
        cfg=cfg,
        actor=actor,
    )


def _poll_armed(
    db: FactoryDB, cfg: FactoryConfig, item: Item, merge: dict[str, Any], *, actor: str
) -> _ArmedPoll:
    """Watch a merge GitHub owns: settle it, or disarm and hand back to this run."""
    pr_number = int(merge.get("pr_number") or 0)
    armed_head = str(merge.get("armed_head") or "")
    mode = str(merge.get("mode") or "auto")
    github = cfg.app.github
    gh_bin = str(getattr(github, "gh_binary", "") or "gh")
    repo_dir = Path(cfg.app.paths.repo_dir)
    try:
        view = _gh_json(
            gh_bin, ["pr", "view", str(pr_number), "--json", _ARM_VIEW_FIELDS], repo_dir
        )
    except MergeError as exc:
        return _ArmedPoll(
            outcome=_defer_armed_poll(
                db, item, actor=actor,
                detail=f"armed; the poll failed and will be retried: {exc}"[:800],
            )
        )
    state = str(view.get("state") or "").upper()
    if state == "MERGED":
        return _ArmedPoll(
            outcome=_merged(
                db, item, merge, merge_commit=_merge_oid(view), actor=actor,
                detail=f"merged by GitHub ({mode})", repo_dir=repo_dir,
            )
        )
    if state != "OPEN":
        return _ArmedPoll(
            outcome=_block(
                db, item, merge,
                f"PR #{pr_number} is {state or 'in an unknown state'} while {mode}-armed",
                actor=actor, step="armed",
            )
        )
    head = str(view.get("headRefOid") or "")
    merge_state = str(view.get("mergeStateStatus") or "").upper()
    stale = bool(armed_head and head and head != armed_head)
    blocked_state = merge_state in {"DIRTY", "DRAFT"} or (
        mode == "auto" and merge_state == "BEHIND"
    )
    if mode == "auto" and (stale or blocked_state):
        why = (
            f"the head moved from {armed_head[:12]} to {head[:12]}"
            if stale
            else f"merge state is {merge_state or 'unknown'}"
        )
        failure = _stop_arm(merge, gh_bin=gh_bin, repo_dir=repo_dir)
        merge = _disarm_spec(merge)
        item = _persist_merge(db, item, merge, actor=actor)
        _record_step(
            db, item, actor=actor, step="armed", status="disarmed",
            detail=f"{why}; falling back to the polled path" + (f" ({failure})" if failure else ""),
        )
        return _ArmedPoll(None, arm_allowed=False)
    if mode == "auto":
        if view.get("autoMergeRequest") is None:
            failure = _stop_arm(merge, gh_bin=gh_bin, repo_dir=repo_dir)
            merge = _disarm_spec(merge)
            item = _persist_merge(db, item, merge, actor=actor)
            _record_step(
                db, item, actor=actor, step="armed", status="disarmed",
                detail="GitHub no longer holds the auto-merge request; falling back to the "
                "polled path" + (f" ({failure})" if failure else ""),
            )
            return _ArmedPoll(None, arm_allowed=False)
        elapsed = time.time() - float(merge.get("armed_at") or 0.0)
        if elapsed >= ARMING_WAIT_TIMEOUT_S:
            failure = _stop_arm(merge, gh_bin=gh_bin, repo_dir=repo_dir)
            merge = _disarm_spec(merge, state="blocked")
            return _ArmedPoll(
                outcome=_block(
                    db,
                    item,
                    merge,
                    f"PR #{pr_number} was not merged within "
                    f"{int(ARMING_WAIT_TIMEOUT_S // 60)} minutes of {mode}-arming; "
                    "the arm was stopped" + (f" ({failure})" if failure else ""),
                    actor=actor,
                    step="armed",
                )
            )
        return _ArmedPoll(
            outcome=_defer_armed_poll(
                db, item, actor=actor,
                detail=f"armed ({mode}) at {armed_head[:12]}; GitHub owns the merge",
            )
        )
    # Queue mode: GitHub's own membership/entry is authoritative.
    slug = _pr_slug(str(merge.get("pr_url") or view.get("url") or ""))
    if not slug:
        return _ArmedPoll(
            outcome=_defer_armed_poll(
                db, item, actor=actor,
                detail="armed (queue); the merge job carries no repository slug for the probe",
            )
        )
    try:
        queue = probe_pr_queue(
            gh_bin, slug, pr_number, cwd=repo_dir,
            base=str(view.get("baseRefName") or getattr(github, "base_branch", "main") or "main"),
        )
    except PullRequestListError as exc:
        return _ArmedPoll(
            outcome=_defer_armed_poll(
                db, item, actor=actor,
                detail=f"armed (queue); queue probe failed and will be retried: {exc}"[:800],
            )
        )
    policy = _merge_batch_policy(cfg) or MergeBatchConfig()
    scheduler = getattr(getattr(cfg, "app", None), "scheduler", None)
    depth = max(1, int(getattr(scheduler, "merge_queue_depth", 20) or 20))
    group_seconds, _samples = measure_merge_group_seconds(
        gh_bin, slug, cwd=repo_dir, sample=policy.drain_sample
    )
    previous_budget = float(merge.get("queue_wait_budget_s") or 0.0) or None
    previous_depth_raw = merge.get("queue_depth")
    previous_depth = int(previous_depth_raw) if previous_depth_raw is not None else None
    budget, rebased = adaptive_wait_budget(
        depth,
        group_seconds,
        drift_ratio=policy.drain_drift_ratio,
        previous_budget=previous_budget,
        previous_depth=previous_depth,
        current_depth=depth,
    )
    armed_at = float(merge.get("armed_at") or time.time())
    spec_dirty = previous_budget != float(budget) or previous_depth != depth
    merge = {
        **merge,
        "queue_group_seconds": group_seconds,
        "queue_wait_budget_s": budget,
        "queue_depth": depth,
    }
    if rebased:
        merge["queue_deadline_at"] = armed_at + float(budget)
        emit_queue_event(
            db,
            pr_number,
            "pr.merge_queue_wait_rebased",
            {
                "pr_number": pr_number,
                "head_sha": armed_head,
                "old_budget_s": previous_budget or 0,
                "new_budget_s": budget,
                "group_seconds": group_seconds,
                "depth": depth,
            },
            actor=actor,
        )
        _record_step(
            db, item, actor=actor, step="armed", status="rebased",
            detail=(
                f"queue wait budget rebased {int(previous_budget or 0)}s -> {budget}s "
                f"(depth {depth}, merge group {group_seconds or 'unknown'}s)"
            ),
        )
        spec_dirty = True
    elif not merge.get("queue_deadline_at"):
        merge["queue_deadline_at"] = armed_at + float(budget)
        spec_dirty = True
    deadline = float(merge.get("queue_deadline_at") or 0.0)
    now = time.time()
    if queue.get("in_queue"):
        changed = spec_dirty
        if str(merge.get("queue_entered_head") or "") != armed_head:
            merge.update(
                queue_state="queued",
                queue_entered_head=armed_head,
                queue_group_head=str(queue.get("group_head") or ""),
                queue_position=queue.get("position"),
                queue_pr_id=str(queue.get("pr_id") or ""),
            )
            emit_queue_event(
                db,
                pr_number,
                "pr.merge_queue_entered",
                {
                    "pr_number": pr_number,
                    "head_sha": armed_head,
                    "group_head": str(queue.get("group_head") or ""),
                    "position": queue.get("position"),
                    "batch_id": str(merge.get("batch_id") or ""),
                },
                actor=actor,
            )
            _record_step(
                db, item, actor=actor, step="armed", status="queued",
                detail=(
                    f"in merge queue at {armed_head[:12]}"
                    + (f" position {queue.get('position')}" if queue.get("position") else "")
                ),
            )
            changed = True
        else:
            if queue.get("group_head") and merge.get("queue_group_head") != queue.get("group_head"):
                merge["queue_group_head"] = str(queue.get("group_head") or "")
                changed = True
            if queue.get("position") != merge.get("queue_position"):
                merge["queue_position"] = queue.get("position")
                changed = True
            if queue.get("pr_id") and merge.get("queue_pr_id") != queue.get("pr_id"):
                merge["queue_pr_id"] = str(queue.get("pr_id") or "")
                changed = True
        if changed:
            item = _persist_merge(db, item, merge, actor=actor)
        if deadline and now >= deadline:
            evidence = {
                "class": "timeout",
                "reason": (
                    f"merge queue wait exceeded {int(budget)}s "
                    f"(~{int(budget // 60)}m) while queued"
                ),
                "evidence": {
                    "position": queue.get("position"),
                    "group_head": queue.get("group_head"),
                    "group_seconds": group_seconds,
                    "depth": depth,
                },
            }
            return _handle_queue_ejection(
                db, cfg, item, merge, evidence,
                gh_bin=gh_bin, repo_dir=repo_dir, actor=actor,
            )
        entry_state = str(queue.get("entry_state") or "")
        return _ArmedPoll(
            outcome=_defer_armed_poll(
                db, item, actor=actor,
                detail=(
                    f"merge queue owns the merge at {armed_head[:12]}"
                    + (f" ({entry_state})" if entry_state else "")
                ),
            )
        )
    entered_head = str(merge.get("queue_entered_head") or "")
    was_entered = bool(entered_head and entered_head == armed_head)
    auto_present = bool(
        view.get("autoMergeRequest") is not None or queue.get("auto_merge")
    )
    if was_entered:
        evidence = probe_ejection_evidence(
            gh_bin,
            slug,
            pr_number,
            group_head=str(merge.get("queue_group_head") or ""),
            pr_head=head,
            rollup=view.get("statusCheckRollup"),
            merge_state=merge_state,
            cwd=repo_dir,
        )
        return _handle_queue_ejection(
            db, cfg, item, merge, evidence,
            gh_bin=gh_bin, repo_dir=repo_dir, actor=actor,
        )
    if not auto_present:
        # A queue arm whose required checks already passed is admitted straight
        # to the merge queue, which does not leave an auto-merge request behind;
        # queue membership can also lag admission. Absence of both signals is
        # only an ejection when live evidence shows a removal — otherwise wait
        # rather than disarm and force-restore a live queue entry.
        evidence = probe_ejection_evidence(
            gh_bin,
            slug,
            pr_number,
            group_head=str(merge.get("queue_group_head") or ""),
            pr_head=head,
            rollup=view.get("statusCheckRollup"),
            merge_state=merge_state,
            cwd=repo_dir,
        )
        detail = evidence.get("evidence")
        detail = detail if isinstance(detail, dict) else {}
        klass = str(evidence.get("class") or "unknown")
        removed = bool(str(detail.get("timeline_reason") or "")) or (
            bool(detail.get("check_runs")) and klass in {"red", "flake"}
        )
        if removed or merge_state == "DIRTY":
            return _handle_queue_ejection(
                db, cfg, item, merge, evidence,
                gh_bin=gh_bin, repo_dir=repo_dir, actor=actor,
            )
        if not (deadline and now >= deadline):
            if spec_dirty:
                item = _persist_merge(db, item, merge, actor=actor)
            return _ArmedPoll(
                outcome=_defer_armed_poll(
                    db, item, actor=actor,
                    detail=(
                        f"merge-queue armed at {armed_head[:12]}; awaiting "
                        "queue admission"
                    ),
                )
            )
    if deadline and now >= deadline:
        evidence = {
            "class": "timeout",
            "reason": (
                f"merge queue wait exceeded {int(budget)}s (~{int(budget // 60)}m) "
                "without entering the queue"
            ),
            "evidence": {"group_seconds": group_seconds, "depth": depth},
        }
        return _handle_queue_ejection(
            db, cfg, item, merge, evidence,
            gh_bin=gh_bin, repo_dir=repo_dir, actor=actor,
        )
    if spec_dirty:
        item = _persist_merge(db, item, merge, actor=actor)
    return _ArmedPoll(
        outcome=_defer_armed_poll(
            db, item, actor=actor,
            detail=(
                f"merge-queue armed at {armed_head[:12]}; auto-merge set, "
                "awaiting queue admission"
            ),
        )
    )


def _stop_arm(
    merge: dict[str, Any],
    *,
    gh_bin: str,
    repo_dir: Path,
    dequeue: bool = False,
) -> str:
    """Best-effort ``--disable-auto`` (and queue dequeue); '' on success."""
    pr_number = int(merge.get("pr_number") or 0)
    failure = ""
    proc = subprocess.run(
        [gh_bin, "pr", "merge", str(pr_number), "--disable-auto"],
        cwd=str(repo_dir), capture_output=True, text=True, timeout=120, check=False,
    )
    if proc.returncode != 0:
        failure = f"gh pr merge --disable-auto failed (rc={proc.returncode}): {_excerpt(proc)[:300]}"
    if dequeue:
        pr_id = str(merge.get("queue_pr_id") or "")
        if not pr_id:
            slug = _pr_slug(str(merge.get("pr_url") or ""))
            if slug:
                try:
                    probe = probe_pr_queue(gh_bin, slug, pr_number, cwd=repo_dir)
                    if probe.get("in_queue"):
                        pr_id = str(probe.get("pr_id") or "")
                except PullRequestListError:
                    pr_id = ""
        if pr_id:
            dq_failure = dequeue_pull_request(gh_bin, pr_id, cwd=repo_dir)
            if dq_failure and not failure:
                failure = dq_failure
    return failure


def _disarm_spec(merge: dict[str, Any], *, state: str = "running") -> dict[str, Any]:
    """Clear the arm fields; the step event carries the reason."""
    return {**merge, "state": state, "armed_head": "", "armed_at": 0.0}


def _armed_auto_item(db: FactoryDB, item_id: str) -> str:
    """The id of another merge job holding an auto-mode arm; '' when none."""
    for other in db.list_items():
        if other.id == item_id or other.kind is not ItemKind.MERGE_PR:
            continue
        state = _merge_state(other)
        if str(state.get("state") or "") == "armed" and str(state.get("mode") or "") == "auto":
            return other.id
    return ""


def retire_armed_item(
    db: FactoryDB,
    item: Item,
    *,
    gh_bin: str = "gh",
    repo_dir: Path | None = None,
    actor: str = "operator",
) -> str:
    """Operator retire: stop GitHub's arm for an armed merge job; '' when not armed."""
    merge = _merge_state(item)
    if str(merge.get("state") or "") != "armed":
        return ""
    pr_number = int(merge.get("pr_number") or 0)
    if repo_dir is None or pr_number <= 0:
        failure = "no repository path; GitHub auto-merge was not stopped"
    else:
        slug = _pr_slug(str(merge.get("pr_url") or item.pr_url or ""))
        if slug:
            try:
                probe = probe_pr_queue(gh_bin, slug, pr_number, cwd=repo_dir)
                if probe.get("pr_id"):
                    merge = {**merge, "queue_pr_id": str(probe.get("pr_id") or "")}
            except PullRequestListError:
                pass
        failure = _stop_arm(merge, gh_bin=gh_bin, repo_dir=repo_dir, dequeue=True)
    merge = _disarm_spec(merge, state="cancelled")
    item = db.update_item(item.id, actor=actor, spec=_merge_spec(item, merge))
    _record_step(
        db, item, actor=actor, step="disarmed",
        status="failed" if failure else "ok",
        detail=failure or "GitHub auto-merge stopped for the retired merge job",
    )
    return failure or "GitHub auto-merge stopped"


def _pr_slug(url: str) -> str:
    found = _PR_URL_RE.match(str(url or "").strip())
    return f"{found.group(1)}/{found.group(2)}" if found else ""


def _fork_refusal(view: dict[str, Any], repo_dir: Path, remote: str) -> str:
    """Refuse a PR whose head repository is not this origin."""
    if view.get("isCrossRepository"):
        return "refusing to merge a cross-repository (fork) pull request"
    head_slug = _repo_slug(view, "headRepository", "headRepositoryOwner")
    base_slug = _pr_base_slug(view)
    if not head_slug:
        return "refusing to merge: the PR head repository is unknown"
    if base_slug and head_slug.lower() != base_slug.lower():
        return f"refusing to merge a fork: head {head_slug!r} is not base {base_slug!r}"
    origin_slug = _origin_slug(repo_dir, remote)
    if origin_slug and base_slug and base_slug.lower() != origin_slug.lower():
        return f"refusing to merge: base repository {base_slug!r} is not this origin {origin_slug!r}"
    return ""


def _pr_base_slug(view: dict[str, Any]) -> str:
    """The repo the PR lives in, from its url (gh has no baseRepository field)."""
    return _pr_slug(str(view.get("url") or ""))


def _repo_slug(view: dict[str, Any], key: str, owner_key: str) -> str:
    repo = view.get(key) if isinstance(view.get(key), dict) else {}
    slug = str(repo.get("nameWithOwner") or "")
    if slug:
        return slug
    owner = view.get(owner_key) if isinstance(view.get(owner_key), dict) else {}
    owner_login = str(owner.get("login") or "")
    name = str(repo.get("name") or "")
    return f"{owner_login}/{name}" if owner_login and name else ""


def _origin_slug(repo_dir: Path, remote: str) -> str:
    try:
        url = _git_out(repo_dir, "config", "--get", f"remote.{remote}.url")
    except MergeError:
        return ""
    found = _GITHUB_REMOTE_RE.search(url.strip())
    return f"{found.group(1)}/{found.group(2)}" if found else ""


def _fast_view(gh_bin: str, pr_number: int, cwd: Path) -> dict[str, Any]:
    """The mergeability view; GitHub's lazy UNKNOWN is retried a bounded time."""
    view = _gh_json(gh_bin, ["pr", "view", str(pr_number), "--json", _FAST_VIEW_FIELDS], cwd)
    for _ in range(FAST_MERGEABLE_ATTEMPTS - 1):
        if str(view.get("mergeable") or "").upper() != "UNKNOWN":
            break
        time.sleep(FAST_MERGEABLE_RETRY_S)
        view = _gh_json(gh_bin, ["pr", "view", str(pr_number), "--json", _FAST_VIEW_FIELDS], cwd)
    return view


def _fast_refusal(view: dict[str, Any], base: str, head_sha: str) -> str:
    """Reason the PR is not eligible for the no-rebase path; '' means eligible."""
    state = str(view.get("state") or "")
    if state != "OPEN":
        return f"PR state is {state or 'unknown'}"
    if str(view.get("baseRefName") or "") != base:
        return f"PR targets {str(view.get('baseRefName') or 'an unknown base')!r}"
    mergeable = str(view.get("mergeable") or "")
    if mergeable != "MERGEABLE":
        return f"mergeable is {mergeable or 'unknown'}"
    merge_state = str(view.get("mergeStateStatus") or "")
    if merge_state not in {"CLEAN", "BEHIND"}:
        return f"merge state is {merge_state or 'unknown'}"
    oid = str(view.get("headRefOid") or "")
    if head_sha and oid and oid != head_sha:
        return f"gh reports head {oid[:12]}, not {head_sha[:12]}"
    rollup = view.get("statusCheckRollup") if isinstance(view.get("statusCheckRollup"), list) else []
    verdict, detail = _rollup_verdict(rollup)
    if verdict != "green":
        return f"checks are {verdict}: {detail}"
    return ""


def _changed_paths(repo_dir: Path, base_rev: str, tip_rev: str) -> set[str]:
    proc = _git(repo_dir, "diff", "--no-renames", "--name-only", f"{base_rev}..{tip_rev}")
    if proc.returncode != 0:
        raise MergeError(f"git diff {base_rev[:12]}..{tip_rev[:12]} failed: {_excerpt(proc)[:400]}")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _coupled_path(path: str) -> bool:
    return "/" not in path or path.startswith(COUPLED_PREFIXES)


def _fast_file_refusal(repo_dir: Path, remote: str, base: str, head_sha: str) -> str:
    """Reason the changed-file sets forbid the no-rebase path; '' means disjoint."""
    base_ref = f"refs/remotes/{remote}/{base}"
    proc = _git(repo_dir, "merge-base", base_ref, head_sha)
    if proc.returncode != 0 or not proc.stdout.strip():
        return f"no merge base with {remote}/{base}"
    merge_base = proc.stdout.strip()
    main_files = _changed_paths(repo_dir, merge_base, base_ref)
    pr_files = _changed_paths(repo_dir, merge_base, head_sha)
    shared = main_files & pr_files
    if shared:
        return f"the PR and {remote}/{base} both changed {', '.join(sorted(shared)[:5])}"
    coupled = sorted(path for path in (main_files | pr_files) if _coupled_path(path))
    if coupled:
        return f"a coupled path moved: {', '.join(coupled[:5])}"
    return ""


def _gate_cache_key(tree: Path, remote: str, base: str) -> tuple[str, str, str]:
    """The exact (tree, base, gate version) the gate would see in ``tree``.

    ``tree`` must be the post-rebase checkout: ``HEAD^{tree}`` is that content
    regardless of commit identity, and the base ref is the commit it was gated
    against.
    """
    tree_sha = _git_out(tree, "rev-parse", "HEAD^{tree}")
    base_sha = _git_out(tree, "rev-parse", f"refs/remotes/{remote}/{base}")
    return tree_sha, base_sha, GATE_VERSION


def gate_tree(
    db: FactoryDB,
    tree: Path,
    remote: str,
    base: str,
    *,
    pr_number: int = 0,
) -> tuple[bool | None, str, bool]:
    """Run/cache the local gate on ``tree``: ``(ok, detail, cached)``.

    ``ok`` is True (pass), False (red) or None (interrupted, not a verdict).
    Only passes are cached, keyed by (tree, base, gate version).
    """
    tree_sha, base_sha, gate_version = _gate_cache_key(tree, remote, base)
    if db.gate_pass_cached(tree_sha, base_sha, gate_version):
        return (
            True,
            (
                f"cached pass: tree {tree_sha[:12]} on base {base_sha[:12]} "
                f"({gate_version}); the gate was not re-run"
            ),
            True,
        )
    gate_ok, gate_detail = _run_local_gate(tree)
    if gate_ok is True:
        db.record_gate_pass(tree_sha, base_sha, gate_version, pr_number=pr_number)
    return gate_ok, gate_detail, False


def _gate_rerun_allowed(gate_detail: str) -> bool:
    """Only test-suite failures are rerunnable; policy tools are never retried."""
    first = (gate_detail or "").splitlines()[0].lower() if gate_detail else ""
    if "push-gate" in first or mb.is_policy_text(gate_detail):
        return False
    return any(
        token in first
        for token in ("autofactory suite", "unittest", "pytest", "tests")
    )


def _gate_tree_sha(tree: Path) -> str:
    try:
        return _git_out(tree, "rev-parse", "HEAD^{tree}")
    except MergeError:
        return ""


def _gate_or_block(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    tree: Path,
    pr_number: int,
    *,
    remote: str,
    base: str,
    actor: str,
    detail: str = "green",
    batch: RepairBatchConfig | None = None,
) -> MergeOutcome | None:
    """Pass the local gate on ``tree``; red blocks exactly like the rebase path.

    A pass is cached by (tree, base, gate version), so a retried job over the
    same inputs records a cached-pass step and skips the 77-89 s run. A red gate
    is never cached and always re-runs; a test-suite failure gets one bounded
    rerun per (tree, base) so a flake is classified as such instead of spawning
    a deterministic code-red repair. An interrupted run is not a verdict: it
    defers the job instead of blocking the PR and spawning a repair card.
    """
    gate_ok, gate_detail, cached = gate_tree(
        db, tree, remote, base, pr_number=pr_number
    )
    if cached:
        _record_step(
            db, item, actor=actor, step="local_gate", status="ok",
            detail=gate_detail[:OUTPUT_EXCERPT],
        )
        return None
    if gate_ok is None:
        return _defer_merge(
            db, item, actor=actor, wait_s=MERGE_ROUND_BACKOFF_S, step="local_gate",
            detail=gate_detail[:OUTPUT_EXCERPT] or "local gate interrupted",
        )
    if gate_ok:
        _record_step(db, item, actor=actor, step="local_gate", status="ok", detail=detail)
        return None
    rerun: dict[str, Any] | None = None
    attempts = 1
    if _gate_rerun_allowed(gate_detail) and not mb.is_infra_text(gate_detail):
        tree_sha = _gate_tree_sha(tree)
        base_sha = str(merge.get("gated_base") or "")
        key = hashlib.sha1(f"{tree_sha}:{base_sha}".encode("utf-8")).hexdigest()[:16]
        seen = merge.get("gate_reruns") if isinstance(merge.get("gate_reruns"), dict) else {}
        if key and key not in seen:
            seen = {**seen, key: "started"}
            merge["gate_reruns"] = seen
            second_ok, second_detail = _run_local_gate(tree)
            attempts = 2
            if second_ok is True:
                rerun = {"status": "green", "detail": second_detail}
            elif mb.is_infra_text(second_detail):
                rerun = {"status": "infra", "detail": second_detail}
            else:
                rerun = {"status": "red", "detail": second_detail}
                gate_detail = second_detail or gate_detail
            merge["gate_reruns"] = {**seen, key: str(rerun.get("status") or "")}
    blocker = mb.classify_local_gate(
        gate_detail,
        rerun=rerun,
        head_sha=_merge_head(merge),
        base_sha=str(merge.get("gated_base") or ""),
        attempts=attempts,
    )
    _record_step(db, item, actor=actor, step="local_gate", status="failed",
                 detail=gate_detail[:OUTPUT_EXCERPT])
    reason = f"local gate is red: {gate_detail.splitlines()[0] if gate_detail else 'failed'}"[:1000]
    if blocker["class"] in {"flake", "infra"}:
        return _block(
            db, item, merge, reason, actor=actor, step="local_gate", blocker=blocker
        )
    fix_title = f"Fix the local gate on PR #{pr_number}"
    if blocker["class"] == "gate_policy" and "conservation" in gate_detail.lower():
        fix_title = (
            f"Resolve recipe conservation on PR #{pr_number}: "
            "a new recipe needs a ranked retirement"
        )
    return _block(
        db,
        item,
        merge,
        reason,
        actor=actor,
        step="local_gate",
        fix_title=fix_title,
        fix_output=gate_detail,
        batch=batch,
        blocker=blocker,
    )


def _try_fast_merge(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    cfg: FactoryConfig,
    *,
    pr_number: int,
    gh_bin: str,
    repo_dir: Path,
    remote: str,
    base: str,
    head_branch: str,
    head_sha: str,
    slug: str = "",
    actor: str,
) -> MergeOutcome | None:
    """Merge a mergeable, disjoint PR as-is; ``None`` means use the rebase path.

    Every guard failure falls back to the existing rebase path, which stays the
    only writer of branch state. A branch whose rules require the merge queue
    always takes the rebase-and-arm path: the queue retests combined trees and
    a direct merge call there only enqueues.
    """
    batch = _repair_batch_policy(cfg)
    if slug:
        try:
            rules = _gh_rules(gh_bin, slug, base, repo_dir)
        except MergeError:
            rules = None
        if _arm_mode(rules) == "queue":
            _record_step(
                db, item, actor=actor, step="fast_path", status="skipped",
                detail="the base branch requires the merge queue; using the rebase path",
            )
            return None
    try:
        view = _fast_view(gh_bin, pr_number, repo_dir)
    except MergeError as exc:
        _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                     detail=f"mergeability view failed: {exc}"[:800])
        return None
    refused = _fast_refusal(view, base, head_sha)
    if refused:
        _record_step(db, item, actor=actor, step="fast_path", status="skipped", detail=refused)
        return None
    if view.get("autoMergeRequest") is not None:
        # A fast merge beside someone's arm would land unowned; the slow path
        # refuses or settles it with the full gate.
        _record_step(
            db, item, actor=actor, step="fast_path", status="skipped",
            detail="auto-merge is set on the PR; the slow path settles the arm",
        )
        return None
    try:
        _fetch_pr_refs(repo_dir, remote, base, head_branch)
        fetched = _git_out(repo_dir, "rev-parse", f"refs/remotes/{remote}/{head_branch}")
        if fetched != head_sha:
            _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                         detail=f"fetched head {fetched[:12]} != gh head {head_sha[:12]}")
            return None
        file_refusal = _fast_file_refusal(repo_dir, remote, base, head_sha)
    except MergeError as exc:
        _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                     detail=f"file-set guard failed: {exc}"[:800])
        return None
    if file_refusal:
        _record_step(db, item, actor=actor, step="fast_path", status="skipped", detail=file_refusal)
        return None

    try:
        tree = _clone_for_merge(cfg, repo_dir, pr_number, remote, base, head_branch)
    except MergeError as exc:
        _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                     detail=f"throwaway clone failed: {exc}"[:800])
        return None
    try:
        base_ref_name = f"refs/remotes/{remote}/{base}"
        base_sha = _git_out(tree, "rev-parse", base_ref_name)
        proc = _git(tree, "merge", "--no-ff", base_ref_name)
        if proc.returncode != 0:
            _git(tree, "merge", "--abort")
            _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                         detail="local no-ff merge conflicted; using the rebase path")
            return None
        gated_tree = _git_out(tree, "rev-parse", "HEAD^{tree}")
        # A red gate creates the PR's repair card from this dict; it must carry
        # the pre-repair head so repair_effectiveness can prove the fix moved it.
        merge = {**merge, "head_sha": head_sha}
        gate_block = _gate_or_block(
            db, item, merge, tree, pr_number,
            remote=remote, base=base, actor=actor,
            detail=f"green on the no-ff merge tree {gated_tree[:12]}",
            batch=batch,
        )
        if gate_block is not None:
            return gate_block
        merge = {**merge, "gated_base": base_sha}
        item = db.update_item(
            item.id, expected_version=item.version, spec=_merge_spec(item, merge), actor=actor
        )

        # ---- Re-read the PR immediately before merging: never merge a tree
        # that is not the one just gated.
        again = _fast_view(gh_bin, pr_number, repo_dir)
        again_state = str(again.get("state") or "")
        if again_state == "MERGED":
            return _merged(
                db, item, merge, merge_commit="", actor=actor,
                detail="PR merged before this run completed its own merge call",
                repo_dir=repo_dir,
            )
        if again_state != "OPEN":
            return _block(
                db, item, merge,
                f"PR #{pr_number} became {again_state or 'unknown'} before the merge",
                actor=actor, step="merge",
            )
        if str(again.get("baseRefName") or "") != base:
            return _block(
                db, item, merge,
                f"PR #{pr_number} was retargeted to "
                f"{str(again.get('baseRefName') or 'an unknown base')!r} after the gate",
                actor=actor, step="merge",
            )
        moved = str(again.get("headRefOid") or "")
        if moved and moved != head_sha:
            # Tooling world-change, not repair work: our gated tree is stale.
            return _block(
                db, item, merge,
                f"head moved from {head_sha[:12]} to {moved[:12]} after the fast-path "
                "gate; nothing was merged",
                actor=actor, step="merge",
            )
        rollup = again.get("statusCheckRollup") if isinstance(again.get("statusCheckRollup"), list) else []
        verdict, verdict_detail = _rollup_verdict(rollup)
        if verdict == "red":
            _record_step(db, item, actor=actor, step="ci", status="red",
                         detail=verdict_detail[:OUTPUT_EXCERPT])
            return _block(
                db, item, merge,
                f"CI turned red after the fast-path gate on {head_sha[:12]}: {verdict_detail}"[:1000],
                actor=actor, step="ci",
                fix_title=f"Fix failing CI on PR #{pr_number}",
                fix_output=verdict_detail,
                batch=batch,
            )
        if verdict != "green":
            _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                         detail=f"checks are {verdict} at the merge re-read")
            return None
        lost = _fast_refusal(again, base, head_sha)
        if lost:
            _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                         detail=f"mergeability lost at the re-read: {lost}")
            return None

        # ---- The gate tested this head against base_sha only. Checks run per
        # head push, so a base that moved since invalidates the verdict: fall
        # through to the rebase path, which re-gates against the new tip.
        base_now = _remote_branch_sha(repo_dir, remote, base)
        if base_now != base_sha:
            _record_step(
                db, item, actor=actor, step="fast_path", status="skipped",
                detail=(
                    f"{remote}/{base} moved from {base_sha[:12]} to "
                    f"{base_now[:12]} after the fast-path gate; using the rebase path"
                ),
            )
            return None

        _record_step(
            db, item, actor=actor, step="rebase", status="skipped",
            detail=f"fast path: mergeable and disjoint from {remote}/{base}; no rebase",
        )
        _record_step(
            db, item, actor=actor, step="push", status="skipped",
            detail="fast path: the branch stands as pushed",
        )
        _record_step(db, item, actor=actor, step="ci", status="ok",
                     detail=f"green at {head_sha[:12]}")

        proc = _gh_merge(gh_bin, repo_dir, pr_number, match_sha=head_sha)
        if proc.returncode != 0:
            # A refusal is a tooling verdict: no repair card for it.
            return _block(
                db, item, merge,
                f"gh pr merge refused on a mergeable PR (rc={proc.returncode}): "
                f"{_excerpt(proc)[:800]}",
                actor=actor, step="merge",
            )
        final = _gh_json(gh_bin, ["pr", "view", str(pr_number), "--json", "state,mergeCommit"], repo_dir)
        return _merged(
            db, item, merge,
            merge_commit=_merge_oid(final),
            actor=actor,
            detail="merged without a rebase",
            repo_dir=repo_dir,
        )
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def _fetch_pr_refs(repo_dir: Path, remote: str, base: str, head: str) -> None:
    _run(
        repo_dir,
        "fetch",
        "--no-tags",
        remote,
        f"+refs/heads/{base}:refs/remotes/{remote}/{base}",
        f"+refs/heads/{head}:refs/remotes/{remote}/{head}",
    )


def _gh_merge(
    gh_bin: str, repo_dir: Path, pr_number: int, *, match_sha: str = "", auto: bool = False
) -> subprocess.CompletedProcess[str]:
    args = [gh_bin, "pr", "merge", str(pr_number), "--merge"]
    if auto:
        args.append("--auto")
    if match_sha:
        args += ["--match-head-commit", match_sha]
    return subprocess.run(
        args, cwd=str(repo_dir), capture_output=True, text=True, timeout=300, check=False
    )


def _clone_for_merge(
    cfg: FactoryConfig, repo_dir: Path, pr_number: int, remote: str, base: str, head: str
) -> Path:
    """Throwaway clone of origin at the PR head; the shared worktree is never read."""
    workspaces = Path(cfg.app.paths.workspaces_dir)
    workspaces.mkdir(parents=True, exist_ok=True)
    tree = workspaces / f"merge-pr-{pr_number}"
    if tree.exists():
        shutil.rmtree(tree)
    _run(tree.parent, "clone", "--no-hardlinks", str(repo_dir), str(tree))
    upstream = _git_out(repo_dir, "config", "--get", f"remote.{remote}.url")
    if upstream:
        _run(tree, "remote", "set-url", remote, upstream)
    _run(
        tree,
        "fetch",
        "--no-tags",
        remote,
        f"+refs/heads/{base}:refs/remotes/{remote}/{base}",
        f"+refs/heads/{head}:refs/remotes/{remote}/{head}",
    )
    _run(tree, "checkout", "-B", f"merge/pr-{pr_number}", f"refs/remotes/{remote}/{head}")
    # Rebase rewrites commits and needs a committer; a bare CI clone has none.
    _run(tree, "config", "user.name", "autofactory")
    _run(tree, "config", "user.email", "autofactory@local")
    return tree


def _conflicted_paths(tree: Path) -> list[str]:
    proc = _git(tree, "diff", "--name-only", "--diff-filter=U")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _ledger_tool_root(repo_dir: Path) -> Path | None:
    candidates = [Path(__file__).resolve().parents[3], Path(repo_dir)]
    for root in candidates:
        if (root / "tools" / "ledger-merge.py").is_file() and (
            root / "tools" / "ledger-policy.json"
        ).is_file():
            return root
    return None


def _load_ledger_module(root: Path) -> Any:
    path = root / "tools" / "ledger-merge.py"
    spec = importlib.util.spec_from_file_location("_autofactory_ledger_merge", path)
    if spec is None or spec.loader is None:
        raise MergeError(f"could not load ledger resolver from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ledger_resolve_rebase(
    tree: Path,
    repo_dir: Path,
    *,
    base_ref: str,
    head_sha: str,
    base_sha: str,
) -> dict[str, Any]:
    """Resolve allowlisted ledger conflicts and continue the rebase.

    Returns ``{"ok": True, ...}`` after rebase completion + final regenerated
    ledger verification, or ``{"ok": False, "kind": "conflict"|"gate_policy"}``.
    When no ledger policy is present the caller keeps the original conflict.
    """
    root = _ledger_tool_root(repo_dir)
    if root is None:
        return {"ok": False, "kind": "conflict", "paths": _conflicted_paths(tree)}
    try:
        module = _load_ledger_module(root)
        policy = module.load_policy(root)
    except Exception as exc:  # noqa: BLE001 - unusable policy fails closed
        return {
            "ok": False,
            "kind": "gate_policy",
            "paths": [],
            "detail": f"ledger policy unavailable: {exc}",
        }
    resolved: list[str] = []
    generated: list[str] = []
    for _attempt in range(20):
        report = module.resolve_tree_conflicts(tree, policy, limit=200)
        unresolved = list(report.get("unresolved") or [])
        if unresolved:
            return {
                "ok": False,
                "kind": "conflict",
                "paths": sorted(unresolved),
                "resolved": resolved,
                "detail": "; ".join(
                    f"{path}: {report.get('details', {}).get(path, 'conflict')}"
                    for path in unresolved[:12]
                ),
            }
        for path in report.get("resolved") or []:
            if path not in resolved:
                resolved.append(path)
        for path in report.get("generated") or []:
            if path not in generated:
                generated.append(path)
        cont = _git(tree, "-c", "core.editor=true", "rebase", "--continue")
        if cont.returncode == 0:
            break
        if _conflicted_paths(tree):
            continue
        output = _excerpt(cont)
        if "No changes" in output or "nothing to commit" in output:
            skip = _git(tree, "rebase", "--skip")
            if skip.returncode == 0:
                continue
        return {
            "ok": False,
            "kind": "gate_policy",
            "paths": [],
            "detail": f"rebase --continue failed after ledger resolution: {output[:800]}",
        }
    else:
        return {
            "ok": False,
            "kind": "gate_policy",
            "paths": [],
            "detail": "ledger rebase resolution exceeded its bounded stops",
        }
    verify = module.regenerate_and_verify(tree, policy, paths=None, stage=True)
    if verify.get("failed"):
        return {
            "ok": False,
            "kind": "gate_policy",
            "paths": [],
            "detail": "; ".join(
                f"{entry.get('path')} {entry.get('step')}: {entry.get('detail')}"
                for entry in verify["failed"]
            )[:1200],
        }
    staged = _git(tree, "diff", "--cached", "--quiet")
    if staged.returncode != 0:
        amend = _git(tree, "commit", "--amend", "--no-edit")
        if amend.returncode != 0:
            return {
                "ok": False,
                "kind": "gate_policy",
                "paths": [],
                "detail": f"amend with regenerated ledgers failed: {_excerpt(amend)[:800]}",
            }
    return {
        "ok": True,
        "head": _git_out(tree, "rev-parse", "HEAD"),
        "resolved": resolved,
        "generated": generated,
    }


def _run_local_gate(tree: Path) -> tuple[bool | None, str]:
    """Run the repo's local gate on the rebased tree; 'green' is the only pass.

    ``None`` marks an interrupted run (SIGTERM/SIGKILL from a daemon restart or
    the gate timeout), which is not a verdict on the tree.
    """
    for name, argv in GATE_COMMANDS:
        try:
            proc = subprocess.run(
                list(argv), cwd=str(tree), capture_output=True, text=True,
                timeout=GATE_TIMEOUT_S, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return None, f"{name} interrupted (timeout): {type(exc).__name__}: {exc}"[:OUTPUT_EXCERPT]
        except OSError as exc:
            return False, f"{name}: {type(exc).__name__}: {exc}"[:OUTPUT_EXCERPT]
        if proc.returncode < 0 or proc.returncode in (137, 143):
            return None, f"{name} interrupted (rc={proc.returncode}):\n{_excerpt(proc)}"
        if proc.returncode != 0:
            return False, f"{name} failed (rc={proc.returncode}):\n{_excerpt(proc)}"
    return True, ""


def _wait_for_checks(
    gh_bin: str,
    pr_number: int,
    expected_sha: str,
    cwd: Path,
    *,
    timeout_s: float | None = None,
    poll_s: float | None = None,
    head_timeout_s: float | None = None,
    head_poll_s: float | None = None,
    clock: Any = time.monotonic,
    sleep: Any = time.sleep,
) -> tuple[str, str, list[str]]:
    """Poll GitHub checks for ``expected_sha``; (green|red|timeout|stale, detail, urls).

    A force-push lands before GitHub's PR record catches up, so the reported
    head is polled (bounded) until it equals ``expected_sha`` before any check
    verdict is trusted. ``stale`` means the record never confirmed the push:
    that is a tooling verdict, never repair work. Defaults are resolved here so
    tests can patch the module constants.
    """
    timeout = CI_TIMEOUT_S if timeout_s is None else float(timeout_s)
    interval = CI_POLL_INTERVAL_S if poll_s is None else float(poll_s)
    head_timeout = HEAD_CONVERGE_S if head_timeout_s is None else float(head_timeout_s)
    head_interval = HEAD_POLL_INTERVAL_S if head_poll_s is None else float(head_poll_s)
    deadline = clock() + timeout
    head_deadline = clock() + head_timeout
    last = "checks have not registered yet"
    while True:
        try:
            view = _gh_json(
                gh_bin,
                ["pr", "view", str(pr_number), "--json", "state,headRefOid,statusCheckRollup"],
                cwd,
            )
        except MergeError as exc:
            last = str(exc)
        else:
            state = str(view.get("state") or "")
            if state in {"MERGED", "CLOSED"}:
                return "red", f"PR #{pr_number} became {state} while waiting for checks", []
            oid = str(view.get("headRefOid") or "")
            rollup = (
                view.get("statusCheckRollup")
                if isinstance(view.get("statusCheckRollup"), list)
                else []
            )
            if expected_sha and oid and oid != expected_sha:
                if clock() >= head_deadline:
                    return (
                        "stale",
                        f"PR #{pr_number} never reported the pushed head "
                        f"{expected_sha[:12]} (GitHub still reports {oid[:12]}) "
                        f"within {int(head_timeout)}s",
                        _check_urls(rollup),
                    )
                last = (
                    f"PR record reports {oid[:12]}; waiting for the pushed "
                    f"{expected_sha[:12]}"
                )
                if clock() >= deadline:
                    return "timeout", f"checks not green within {int(timeout)}s: {last}"[:OUTPUT_EXCERPT], []
                sleep(head_interval)
                continue
            verdict, detail = _rollup_verdict(rollup)
            if verdict == "red":
                return "red", detail, _check_urls(rollup)
            if verdict == "green":
                return "green", detail, _check_urls(rollup)
            last = detail
        if clock() >= deadline:
            return "timeout", f"checks not green within {int(timeout)}s: {last}"[:OUTPUT_EXCERPT], []
        sleep(interval)


def _rollup_verdict(rollup: list[Any]) -> tuple[str, str]:
    """Classify a ``statusCheckRollup``: red if any failed, pending until all pass."""
    if not rollup:
        return "pending", "checks have not registered yet"
    failed: list[str] = []
    pending: list[str] = []
    for check in rollup:
        if not isinstance(check, dict):
            pending.append("unknown check")
            continue
        name = str(check.get("name") or check.get("context") or "check")
        if str(check.get("__typename") or "") == "StatusContext":
            state = str(check.get("state") or "").upper()
            if state in _FAILED_STATES:
                failed.append(name)
            elif state not in _PASSED_STATES:
                pending.append(name)
            continue
        status = str(check.get("status") or "").upper()
        conclusion = str(check.get("conclusion") or "").upper()
        if status and status != "COMPLETED":
            pending.append(name)
        elif not conclusion:
            pending.append(name)
        elif conclusion in _FAILED_CONCLUSIONS:
            failed.append(name)
        elif conclusion not in _PASSED_CONCLUSIONS:
            pending.append(name)
    if failed:
        return "red", f"{len(rollup)} checks; failed: {', '.join(failed[:8])}"
    if pending:
        return "pending", f"{len(rollup)} checks; {len(pending)} still pending"
    return "green", f"{len(rollup)} checks green"


def check_rollup_verdict(rollup: Any) -> tuple[str, str]:
    """Public classifier for a PR's ``statusCheckRollup`` of any JSON shape."""
    return _rollup_verdict(rollup if isinstance(rollup, list) else [])


# A repair card is only effective when GitHub shows it moved the PR head.
REPAIR_VIEW_FIELDS = "state,headRefOid,statusCheckRollup"
# The verifying input's PR record: state, head, merged, check verdict.
PR_STATE_FIELDS = "state,url,headRefOid,mergedAt,statusCheckRollup"

_UNSET = object()


def _pr_number_from_url(url: str) -> int:
    tail = str(url or "").rstrip("/").rsplit("/", 1)[-1]
    try:
        number = int(tail)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def linked_pr_number(item: Item) -> int:
    """The PR a support item is linked to: its repair card, top-level URL, or artifact."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    fix = spec.get("merge_fix") if isinstance(spec.get("merge_fix"), dict) else {}
    number = int(fix.get("pr_number") or 0)
    if number > 0:
        return number
    number = _pr_number_from_url(item.pr_url)
    if number > 0:
        return number
    support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
    artifacts = support.get("artifacts") if isinstance(support.get("artifacts"), dict) else {}
    return _pr_number_from_url(str(artifacts.get("pr_url") or ""))


def probe_pr_merge_view(
    gh_bin: str,
    number: int,
    cwd: Path,
    *,
    attempts: int = 3,
    delay_s: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Live PR state + mergeability, bounded retry while GitHub says UNKNOWN."""
    binary = str(gh_bin or "gh")
    if not shutil.which(binary):
        return None

    def probe() -> dict[str, Any] | None:
        try:
            return _gh_json(
                binary,
                [
                    "pr", "view", str(number), "--json",
                    "state,url,headRefOid,baseRefName,mergeable,"
                    "mergeStateStatus,statusCheckRollup,mergeCommit",
                ],
                cwd,
            )
        except (MergeError, OSError, subprocess.TimeoutExpired):
            return None

    view = mb.probe_pr_mergeability(
        probe, attempts=attempts, delay_s=delay_s, sleep=sleep
    )
    return dict(view) if isinstance(view, Mapping) else None


def probe_pr_state(cfg: FactoryConfig, number: int) -> dict[str, Any] | None:
    """Read one linked PR's live state, or ``None`` when GitHub cannot be read."""
    try:
        return _gh_json(
            str(getattr(cfg.app.github, "gh_binary", "") or "gh"),
            ["pr", "view", str(number), "--json", PR_STATE_FIELDS],
            Path(cfg.app.paths.repo_dir),
        )
    except (MergeError, OSError, subprocess.TimeoutExpired):
        return None


def pr_input_state(view: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ``pr`` object carried by the verifying input, or ``None`` without a view."""
    if not isinstance(view, dict) or not view:
        return None
    state = str(view.get("state") or "")
    verdict, _detail = check_rollup_verdict(view.get("statusCheckRollup"))
    return {
        "state": state,
        "head_sha": str(view.get("headRefOid") or ""),
        "merged": state.upper() == "MERGED" or bool(view.get("mergedAt")),
        "check_verdict": verdict,
    }


# A repair whose fix is mechanical shares one card with the same failure class;
# a failing test or a code conflict always gets its own turn.
REPAIR_BATCH_CLASSES = ("pr_body", "stated_counts", "lint", "hygiene", "rebase_clean")
_MARKDOWN_SUFFIXES = (".md", ".mdx", ".rst")
_REPAIR_CLASS_PATTERNS = (
    ("pr_body", re.compile(r"pr[-_ ]?body|pull request template|six[- ]section", re.I)),
    ("stated_counts", re.compile(r"stated|suite total|test_doc_hygiene|test count", re.I)),
    ("hygiene", re.compile(r"hygiene|rfc1918|tracked address", re.I)),
    ("lint", re.compile(r"\blint\b|ruff|bash-ism|biome|eslint", re.I)),
)


def classify_repair(reason: str, output: str = "", paths: tuple[str, ...] = ()) -> str:
    """The mechanical failure class the blocking check names, or ``"other"``."""
    text = f"{reason}\n{output}"
    for klass, pattern in _REPAIR_CLASS_PATTERNS:
        if pattern.search(text):
            return klass
    # A conflict in prose-only files carries counts and index rows, not code.
    markdown = [str(path).lower().endswith(_MARKDOWN_SUFFIXES) for path in paths]
    if "conflict" in text.lower() and markdown and all(markdown):
        return "rebase_clean"
    return "other"


def merge_fix(item: Item) -> dict[str, Any]:
    """The card's single-PR repair record, copied."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    fix = spec.get("merge_fix")
    return dict(fix) if isinstance(fix, dict) else {}


_PR_HEAD_RE = re.compile(r"'pr_head'\s*:\s*'([0-9a-f]{40})'")


def repair_baseline_head(fix: dict[str, Any]) -> str:
    """The pre-repair head a card must move past.

    Cards created before queue ejections recorded the baseline still carry the
    ejection evidence (a dict repr with ``pr_head``) in ``output``; recover it
    so an existing card can prove effectiveness.
    """
    head = str(fix.get("head_sha") or "").strip()
    if head:
        return head
    match = _PR_HEAD_RE.search(str(fix.get("output") or ""))
    return match.group(1) if match else ""


def repair_batch(item: Item) -> dict[str, Any]:
    """The card's batch record (``{}`` for a single-PR repair), copied."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    batch = spec.get("merge_fix_batch")
    return dict(batch) if isinstance(batch, dict) else {}


def is_batch_repair(item: Item) -> bool:
    """Whether one repair card carries several PRs."""
    return bool(repair_batch(item))


def repair_batch_members(item: Item) -> list[dict[str, Any]]:
    members = repair_batch(item).get("members")
    return [dict(m) for m in members if isinstance(m, dict)] if isinstance(members, list) else []


def repair_class(item: Item) -> str:
    """The card's failure class; a pre-batch card still records it."""
    return str(repair_batch(item).get("class") or merge_fix(item).get("repair_class") or "other")


def repair_member(item: Item, number: int) -> dict[str, Any]:
    """The repair record for one PR: a batch member, else the single-PR record."""
    for member in repair_batch_members(item):
        if int(member.get("pr_number") or 0) == number:
            return member
    fix = merge_fix(item)
    if int(fix.get("pr_number") or 0) == number:
        return {
            "pr_number": number,
            "pr_url": str(fix.get("pr_url") or item.pr_url or ""),
            "head_branch": str(fix.get("head_branch") or item.pr_branch or ""),
            "head_sha": str(fix.get("head_sha") or ""),
            "outcome": "",
        }
    return {}


def repair_member_numbers(item: Item) -> list[int]:
    """Every PR one repair card targets."""
    numbers = [int(m.get("pr_number") or 0) for m in repair_batch_members(item)]
    if not numbers:
        numbers = [int(merge_fix(item).get("pr_number") or 0)]
    if not any(numbers) and item.pr_url:
        numbers = [_pr_number_from_url(item.pr_url)]
    return [number for number in numbers if number > 0]


def set_repair_member_outcome(
    spec: dict[str, Any],
    number: int,
    outcome: str,
    *,
    reason: str = "",
    evidence: str = "",
    commit_sha: str = "",
    card_id: str = "",
) -> dict[str, Any]:
    """A copy of ``spec`` with one batch member's per-PR outcome recorded."""
    out = dict(spec) if isinstance(spec, dict) else {}
    batch = dict(out.get("merge_fix_batch") or {})
    members = [dict(m) for m in batch.get("members") or [] if isinstance(m, dict)]
    for member in members:
        if int(member.get("pr_number") or 0) != number:
            continue
        member.update(
            {
                "outcome": outcome,
                "reason": reason[:500],
                "evidence": evidence[:2000],
                "commit_sha": commit_sha[:40],
                "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        )
        if card_id:
            member["card_id"] = card_id
    batch["members"] = members
    out["merge_fix_batch"] = batch
    return out


def repair_effectiveness(
    item: Item,
    cfg: FactoryConfig | None,
    *,
    prober: Callable[[int], dict[str, Any]] | None = None,
    pr_state: Any = _UNSET,
) -> tuple[bool, str, dict[str, Any]]:
    """Prove that a merge-repair card actually landed a fix.

    A repair may complete only when the live PR head differs from the head
    recorded on the card when the repair started and every check on that new
    head passes. The verifying input's ``pr`` record is authoritative when the
    caller supplies one (``pr_state``); a missing record fails closed rather
    than passing on a guess. Callers that pass no ``pr_state`` keep the direct
    probe path.
    """
    spec = item.spec if isinstance(item.spec, dict) else {}
    fix = spec.get("merge_fix") if isinstance(spec.get("merge_fix"), dict) else {}
    number = int(fix.get("pr_number") or 0)
    old_head = repair_baseline_head(fix)
    evidence: dict[str, Any] = {
        "pr_number": number,
        "old_head": old_head,
        "new_head": "",
        "state": "",
        "check_verdict": "",
        "check_detail": "",
    }
    if number <= 0:
        return False, "repair_pr_unknown", evidence
    if pr_state is not _UNSET:
        recorded = pr_state if isinstance(pr_state, dict) else {}
        if not recorded:
            return False, "repair_pr_state_missing", evidence
        state = str(recorded.get("state") or "")
        new_head = str(recorded.get("head_sha") or "")
        verdict = str(recorded.get("check_verdict") or "")
        evidence.update(
            {
                "new_head": new_head,
                "state": state,
                "check_verdict": verdict,
                "check_detail": "recorded in the verifying input",
            }
        )
    else:
        try:
            if prober is not None:
                view = prober(number)
            elif cfg is None:
                raise MergeError("no factory config is available to probe GitHub with")
            else:
                view = _gh_json(
                    str(getattr(cfg.app.github, "gh_binary", "") or "gh"),
                    ["pr", "view", str(number), "--json", REPAIR_VIEW_FIELDS],
                    Path(cfg.app.paths.repo_dir),
                )
        except (MergeError, OSError, subprocess.TimeoutExpired) as exc:
            evidence["error"] = str(exc)[:300]
            return False, "repair_probe_failed", evidence
        state = str((view or {}).get("state") or "")
        new_head = str((view or {}).get("headRefOid") or "")
        verdict, detail = check_rollup_verdict((view or {}).get("statusCheckRollup"))
        evidence.update(
            {
                "new_head": new_head,
                "state": state,
                "check_verdict": verdict,
                "check_detail": detail,
            }
        )
    if state.upper() != "OPEN":
        return False, "repair_pr_not_open", evidence
    if not old_head:
        return False, "repair_head_unknown", evidence
    if not new_head or new_head == old_head:
        return False, "repair_head_unchanged", evidence
    if verdict != "green":
        return False, f"repair_check_{verdict or 'unknown'}", evidence
    return True, "repair_effective", evidence


def repair_batch_effectiveness(
    item: Item,
    cfg: FactoryConfig | None,
    *,
    db: FactoryDB | None = None,
    prober: Callable[[int], dict[str, Any] | None] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Prove every batch member is fixed-and-pushed, dropped or already merged.

    A fixed member must be merged, or open with a head past the one recorded at
    card creation and every check green. A dropped member must have its own
    repair card. A skipped member must be merged or closed. Anything else fails
    the card with the member named, so a partial batch is never a silent pass.
    """
    members = repair_batch_members(item)
    if not members:
        return False, "repair_batch_empty", {"members": []}

    def probe(number: int) -> dict[str, Any] | None:
        if prober is not None:
            return prober(number)
        if cfg is None:
            return None
        try:
            return _gh_json(
                str(getattr(cfg.app.github, "gh_binary", "") or "gh"),
                ["pr", "view", str(number), "--json", REPAIR_VIEW_FIELDS],
                Path(cfg.app.paths.repo_dir),
            )
        except (MergeError, OSError, subprocess.TimeoutExpired):
            return None

    evidence: list[dict[str, Any]] = []
    for member in members:
        number = int(member.get("pr_number") or 0)
        outcome = str(member.get("outcome") or "")
        entry: dict[str, Any] = {"pr_number": number, "outcome": outcome}
        evidence.append(entry)
        if not outcome:
            return False, "repair_batch_member_unrecorded", {"members": evidence}
        if outcome == "dropped":
            card = db.get_item(str(member.get("card_id") or "")) if db is not None else None
            if card is None or card.stage is Stage.RETIRED:
                return False, "repair_batch_drop_card_missing", {"members": evidence}
            continue
        if outcome not in {"fixed", "skipped"}:
            return False, "repair_batch_member_outcome_unknown", {"members": evidence}
        view = probe(number)
        if view is None:
            return False, "repair_batch_probe_failed", {"members": evidence}
        state = str(view.get("state") or "").upper()
        new_head = str(view.get("headRefOid") or "")
        verdict, detail = check_rollup_verdict(view.get("statusCheckRollup"))
        entry.update({"state": state, "new_head": new_head, "check_verdict": verdict})
        if outcome == "skipped":
            if state in {"MERGED", "CLOSED"}:
                continue
            return False, "repair_batch_member_not_skipped", {"members": evidence}
        old_head = str(member.get("head_sha") or "").strip()
        entry["old_head"] = old_head
        if state == "MERGED":
            continue
        if state != "OPEN":
            return False, "repair_batch_member_not_open", {"members": evidence}
        if not old_head:
            return False, "repair_batch_member_head_unknown", {"members": evidence}
        if not new_head or new_head == old_head:
            return False, "repair_batch_member_head_unchanged", {"members": evidence}
        if verdict != "green":
            entry["check_detail"] = detail
            return False, "repair_batch_member_check_not_green", {"members": evidence}
    return True, "repair_batch_effective", {"members": evidence}


def repair_supersession(
    item: Item,
    cfg: FactoryConfig | None,
    *,
    prober: Callable[[int], dict[str, Any]] | None = None,
    superseder: Callable[[int, str, str], list[Any]] | None = None,
) -> dict[str, Any] | None:
    """Evidence that a repair card's target PR is closed or merged, else ``None``.

    A repair card exists to push a fix onto an open PR; once the PR closes or
    merges the card is moot, and probing repair effectiveness against it would
    only spend a turn to fail ``repair_pr_not_open``. A probe error reads as
    "state unknown" so the normal fail-closed effectiveness check still runs.
    """
    spec = item.spec if isinstance(item.spec, dict) else {}
    fix = spec.get("merge_fix") if isinstance(spec.get("merge_fix"), dict) else {}
    number = int(fix.get("pr_number") or 0)
    if number <= 0:
        return None
    try:
        if prober is not None:
            view = prober(number)
        elif cfg is None:
            raise MergeError("no factory config is available to probe GitHub with")
        else:
            view = _gh_json(
                str(getattr(cfg.app.github, "gh_binary", "") or "gh"),
                ["pr", "view", str(number), "--json", PR_STATE_FIELDS],
                Path(cfg.app.paths.repo_dir),
            )
    except (MergeError, OSError, subprocess.TimeoutExpired):
        return None
    state = str((view or {}).get("state") or "").upper()
    if not state or state == "OPEN":
        return None
    head = str((view or {}).get("headRefOid") or "")
    evidence: dict[str, Any] = {
        "pr_number": number,
        "state": state,
        "head_sha": head,
        "superseded_by_pr": "",
        "merged_pr_numbers": [],
    }
    if state == "MERGED" or str((view or {}).get("mergedAt") or ""):
        evidence["superseded_by_pr"] = str(number)
        evidence["merged_pr_numbers"] = [number]
        return evidence
    # Closed unmerged: name the merged PR that carries the same head commit.
    slug = _pr_slug(str((view or {}).get("url") or ""))
    if head and (slug or superseder is not None):
        try:
            if superseder is not None:
                pulls = superseder(number, slug, head)
            elif cfg is None:
                pulls = []
            else:
                pulls = _gh_json_value(
                    str(getattr(cfg.app.github, "gh_binary", "") or "gh"),
                    ["api", f"repos/{slug}/commits/{head}/pulls"],
                    Path(cfg.app.paths.repo_dir),
                )
        except (MergeError, OSError, subprocess.TimeoutExpired):
            pulls = []
        numbers = sorted(
            {
                int(pull.get("number") or 0)
                for pull in pulls
                if isinstance(pull, dict) and pull.get("merged_at")
            }
            - {0}
        )
        evidence["merged_pr_numbers"] = numbers
        if numbers:
            evidence["superseded_by_pr"] = str(numbers[-1])
    return evidence


def _check_urls(rollup: list[Any]) -> list[str]:
    urls: list[str] = []
    for check in rollup if isinstance(rollup, list) else []:
        if not isinstance(check, dict):
            continue
        for key in _URL_KEYS:
            url = str(check.get(key) or "").strip()
            if url and url not in urls:
                urls.append(url)
                break
    return urls[:20]


def _pr_number_of(item: Item) -> int:
    return int(
        _pr_number_from_url(item.pr_url)
        or _pr_number_from_url(
            str(
                (
                    ((item.spec or {}).get("support") or {}).get("artifacts") or {}
                ).get("pr_url")
                or ""
            )
        )
        or ((item.spec or {}).get("landing") or {}).get("pr_number")
        or 0
    )


def finalize_landing(
    db: FactoryDB,
    pr_number: int,
    merge_commit: str,
    *,
    actor: str = "policy",
    repo: str = "",
    merge_job_id: str = "",
) -> dict[str, Any]:
    """Transition awaiting-merge owners to DONE once their PR actually merged.

    Owner precedence is the merge job's recorded ``source_item_id`` first, then
    any item whose landing record or PR URL names this PR. Only ``awaiting_merge``
    items transition; an already-done card just has its landing state refreshed.
    """
    number = int(pr_number or 0)
    report: dict[str, Any] = {"pr_number": number, "finalized": [], "skipped": []}
    if number <= 0:
        return report
    job = db.get_item(merge_job_id or f"item-merge-pr-{number}")
    job_merge = _merge_state(job) if job is not None else {}
    source_id = str(job_merge.get("source_item_id") or "")
    items = db.list_items(include_dismissed=True)
    matching: list[Item] = []
    for item in items:
        if item.kind is ItemKind.MERGE_PR:
            continue
        landing = (item.spec or {}).get("landing") if isinstance(item.spec, dict) else None
        landing_n = int((landing or {}).get("pr_number") or 0) if isinstance(landing, dict) else 0
        if landing_n == number or _pr_number_of(item) == number:
            matching.append(item)
    matching.sort(key=lambda item: (0 if item.id == source_id else 1, item.id))
    if not repo:
        record = next(
            (
                row
                for row in db.list_pull_requests()
                if int(row.get("number") or 0) == number
            ),
            None,
        )
        repo = str((record or {}).get("repo") or "")
        if not repo:
            repo = pr_slug(str(job_merge.get("pr_url") or (job.pr_url if job else "") or ""))
    now = utc_now_iso()
    for item in matching:
        spec = dict(item.spec) if isinstance(item.spec, dict) else {}
        landing = dict(spec.get("landing") or {}) if isinstance(spec.get("landing"), dict) else {}
        landing.update(
            {
                "state": "merged",
                "merged_at": now,
                "merge_commit": str(merge_commit or ""),
                "pr_number": number,
            }
        )
        if item.status is ItemStatus.AWAITING_MERGE:
            try:
                updated = db.transition_item(
                    item.id,
                    to_stage=Stage.DONE,
                    to_status=ItemStatus.DONE,
                    expected_stage=item.stage,
                    expected_status=ItemStatus.AWAITING_MERGE,
                    expected_version=item.version,
                    updates={"spec": {**spec, "landing": landing}},
                    actor=actor,
                    reason=f"PR #{number} merged as {str(merge_commit or '')[:12]}",
                    allow_pending_gates=True,
                )
            except (ConflictError, ValueError, Exception) as exc:  # noqa: BLE001
                report["skipped"].append(
                    {"item_id": item.id, "reason": f"{type(exc).__name__}: {exc}"[:200]}
                )
                continue
            db.append_event(
                "item",
                item.id,
                "item.landed",
                actor=actor,
                payload={
                    "pr_number": number,
                    "merge_commit": str(merge_commit or ""),
                    "stage": updated.stage.value,
                },
            )
            report["finalized"].append({"item_id": item.id, "pr_number": number})
        elif item.stage is Stage.DONE and item.status is ItemStatus.DONE:
            if landing.get("state") != "merged":
                try:
                    db.update_item(
                        item.id,
                        expected_version=item.version,
                        actor=actor,
                        spec={**spec, "landing": landing},
                    )
                except ConflictError:
                    continue
        else:
            report["skipped"].append(
                {"item_id": item.id, "reason": f"status {item.status.value}"}
            )
    if repo:
        try:
            record = db.pull_request(repo, number)
            if record is not None and str(record.get("state") or "") != "merged":
                db.upsert_pull_request_state(
                    repo,
                    number,
                    state="merged",
                    head_branch=str(record.get("head_branch") or ""),
                    base_branch=str(record.get("base_branch") or "main"),
                    head_sha=str(record.get("head_sha") or ""),
                    item_id=str((matching[0].id if matching else "") or record.get("item_id") or ""),
                    merge_item_id=str(record.get("merge_item_id") or ""),
                )
        except Exception:  # noqa: BLE001
            pass
    db.append_event(
        "pr",
        str(number),
        "pr.landed",
        actor=actor,
        payload={
            "pr_number": number,
            "merge_commit": str(merge_commit or ""),
            "finalized": [entry["item_id"] for entry in report["finalized"]],
        },
    )
    return report


def note_repair_completed(
    db: FactoryDB,
    repair: Item,
    *,
    actor: str = "policy",
    effective: bool = True,
    evidence: Mapping[str, Any] | None = None,
    completed_at: str = "",
) -> Item:
    """Record a repair card's completion/effectiveness and reset its wait clock."""
    now = completed_at or utc_now_iso()
    spec = dict(repair.spec) if isinstance(repair.spec, dict) else {}
    fix = dict(spec.get("merge_fix") or {}) if isinstance(spec.get("merge_fix"), dict) else {}
    if not fix:
        return repair
    fix.update(
        {
            "effective": bool(effective),
            "completed_at": now,
            "completed_block_seq": int(fix.get("block_seq") or 0),
        }
    )
    if evidence is not None:
        fix["evidence"] = dict(evidence)
    spec["merge_fix"] = fix
    try:
        updated = db.update_item(
            repair.id,
            expected_version=repair.version,
            actor=actor,
            spec=spec,
        )
    except ConflictError:
        updated = db.get_item(repair.id) or repair
    pr_number = int(fix.get("pr_number") or 0)
    merge_item_id = str(fix.get("merge_item_id") or "")
    job = db.get_item(merge_item_id) if merge_item_id else None
    if job is None and pr_number > 0:
        job = db.get_item(f"item-merge-pr-{pr_number}")
    if job is not None and job.kind is ItemKind.MERGE_PR:
        job_spec = dict(job.spec) if isinstance(job.spec, dict) else {}
        job_merge = dict(job_spec.get("merge") or {}) if isinstance(job_spec.get("merge"), dict) else {}
        job_merge.update(
            {
                "last_repair_done_at": now,
                "wait_started_at": now,
                "repair_active": False,
                "last_repair_effective": bool(effective),
            }
        )
        try:
            db.update_item(
                job.id,
                expected_version=job.version,
                actor=actor,
                spec={**job_spec, "merge": job_merge},
            )
        except ConflictError:
            pass
    if pr_number > 0:
        db.append_event(
            "pr",
            str(pr_number),
            "pr.repair_completed",
            actor=actor,
            payload={
                "pr_number": pr_number,
                "repair_item_id": repair.id,
                "merge_item_id": job.id if job is not None else merge_item_id,
                "block_seq": int(fix.get("block_seq") or 0),
                "effective": bool(effective),
                "completed_at": now,
            },
        )
    return updated


def _merged(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    merge_commit: str,
    actor: str,
    detail: str = "",
    checks: list[str] | None = None,
    repo_dir: Path | None = None,
) -> MergeOutcome:
    merge = {
        **merge,
        "state": "merged",
        "merge_commit": merge_commit,
        "blocked_reason": "",
        "fix_item_id": str(merge.get("fix_item_id") or ""),
        "checks": list(checks or merge.get("checks") or []),
    }
    spec = _merge_spec(item, merge)
    _record_step(
        db, item, actor=actor, step="merge", status="merged",
        detail=f"{detail} {merge_commit[:12]}".strip(),
    )
    # The support track reaches DONE through VERIFYING; the job was dispatched
    # from BACKLOG, so record the verification hop first.
    item = db.transition_item(
        item.id,
        to_stage=Stage.VERIFYING,
        to_status=ItemStatus.RUNNING,
        expected_status=ItemStatus.RUNNING,
        updates={"spec": spec},
        actor=actor,
        reason="merge verified; recording the result",
    )
    item = db.transition_item(
        item.id,
        to_stage=Stage.DONE,
        to_status=ItemStatus.DONE,
        expected_status=ItemStatus.RUNNING,
        updates={"spec": spec},
        actor=actor,
        reason=f"merged PR #{int(merge.get('pr_number') or 0)} as {merge_commit[:12]}",
    )
    _record_state(db, item, merge, actor=actor)
    try:
        finalize_landing(
            db,
            int(merge.get("pr_number") or 0),
            merge_commit,
            actor=actor,
            repo=pr_slug(str(merge.get("pr_url") or item.pr_url or "")),
            merge_job_id=item.id,
        )
    except Exception:  # noqa: BLE001 - landing reconciliation must not fail a merge
        pass
    if merge.get("batch_id"):
        try:
            from autofactory.pipeline import merge_batch

            merge_batch.note_member_merged(
                db, item, merge, actor=actor, repo_dir=repo_dir
            )
        except Exception:  # noqa: BLE001 - batch bookkeeping must not fail a merge
            pass
    return MergeOutcome(ok=True, item=item, exec_status="merged")


def _active_repair_item(
    db: FactoryDB, item: Item, merge: dict[str, Any], pr_number: int
) -> Item | None:
    """The repair card that currently owns this PR, if any.

    A queued/running repair, or one parked in a working stage, may push to the
    same branch; a merge must wait for it instead of rebasing under it. A done
    or retired card is not active.
    """
    for fix in _repair_cards_for_pr(db, pr_number, merge):
        if fix.id == item.id or fix.stage is Stage.RETIRED:
            continue
        if fix.stage in _ACTIVE_REPAIR_STAGES or fix.status in _ACTIVE_REPAIR_STATUSES:
            return fix
    return None


def _repair_batch_policy(cfg: FactoryConfig | None) -> RepairBatchConfig | None:
    scheduler = getattr(getattr(cfg, "app", None), "scheduler", None) if cfg else None
    return getattr(scheduler, "repair_batch", None)


def _batch_title(klass: str, members: list[dict[str, Any]]) -> str:
    numbers = ", ".join(f"#{int(m.get('pr_number') or 0)}" for m in members)
    return f"Repair {len(members)} PRs ({klass}): {numbers}"[:300]


def _merge_head(merge: dict[str, Any]) -> str:
    """The PR head a merge record is bound to, whatever its state named it."""
    return str(
        merge.get("head_sha") or merge.get("batch_head") or merge.get("armed_head") or ""
    ).strip()


def _repair_member_record(item: Item, merge: dict[str, Any], paths: list[str] | tuple[str, ...], output: str) -> dict[str, Any]:
    blocker = merge.get("blocker") if isinstance(merge.get("blocker"), dict) else {}
    return {
        "pr_number": int(merge.get("pr_number") or 0),
        "pr_url": str(merge.get("pr_url") or item.pr_url or ""),
        "merge_item_id": item.id,
        "head_branch": str(merge.get("head_branch") or item.pr_branch or ""),
        "head_sha": _merge_head(merge),
        "paths": [str(path) for path in paths],
        "output": str(output)[:OUTPUT_EXCERPT],
        "block_seq": int(merge.get("block_seq") or 0),
        "blocked_at": str(merge.get("blocked_at") or ""),
        "blocker_class": str(blocker.get("class") or "unknown"),
        "outcome": "",
        "reason": "",
        "evidence": "",
    }


def _adopt_into_batch(
    db: FactoryDB,
    klass: str,
    member: dict[str, Any],
    batch_size: int,
    *,
    item: Item,
    actor: str,
) -> str:
    """Join an unstarted backlog repair card of ``klass`` from the same block."""
    number = int(member.get("pr_number") or 0)
    block_seq = int(member.get("block_seq") or 0)
    for host in db.list_items():
        if (
            host.id == item.id
            or host.stage is not Stage.BACKLOG
            or host.status is not ItemStatus.QUEUED
            or not merge_fix(host)
            or repair_class(host) != klass
        ):
            continue
        host_fix = merge_fix(host)
        if block_seq > 0 and int(host_fix.get("block_seq") or 0) != block_seq:
            continue
        if db.list_stage_runs(item_id=host.id):
            continue
        members = repair_batch_members(host)
        if not members:
            fix = host_fix
            members = [
                {
                    "pr_number": int(fix.get("pr_number") or 0),
                    "pr_url": str(fix.get("pr_url") or host.pr_url or ""),
                    "merge_item_id": str(fix.get("merge_item_id") or ""),
                    "head_branch": str(fix.get("head_branch") or host.pr_branch or ""),
                    "head_sha": str(fix.get("head_sha") or ""),
                    "paths": list(fix.get("paths") or []),
                    "output": str(fix.get("output") or ""),
                    "block_seq": int(fix.get("block_seq") or 0),
                    "blocked_at": str(fix.get("blocked_at") or ""),
                    "blocker_class": str(fix.get("blocker_class") or ""),
                    "outcome": "",
                    "reason": "",
                    "evidence": "",
                }
            ]
        if any(int(m.get("pr_number") or 0) == number for m in members):
            return host.id
        if len(members) >= batch_size:
            continue
        members.append(member)
        spec = dict(host.spec if isinstance(host.spec, dict) else {})
        spec["merge_fix_batch"] = {"class": klass, "members": members}
        try:
            updated = db.update_item(
                host.id,
                expected_version=host.version,
                spec=spec,
                title=_batch_title(klass, members),
                actor=actor,
            )
        except ConflictError:
            continue
        db.append_event(
            "item",
            host.id,
            "item.repair_batch_joined",
            actor=actor,
            payload={
                "class": klass,
                "pr_number": number,
                "members": [int(m.get("pr_number") or 0) for m in members],
            },
        )
        return updated.id
    return ""


def _conflict_signature(paths: list[str] | tuple[str, ...]) -> str:
    """A stable digest of the conflicted paths, so a recurrence is recognisable."""
    clean = sorted({str(path).strip() for path in paths if str(path).strip()})
    return hashlib.sha1("\n".join(clean).encode("utf-8")).hexdigest() if clean else ""


def _block(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    reason: str,
    *,
    actor: str,
    step: str,
    fix_title: str = "",
    fix_paths: list[str] | tuple[str, ...] = (),
    fix_output: str = "",
    batch: RepairBatchConfig | None = None,
    base_sha: str = "",
    blocker: dict[str, Any] | None = None,
) -> MergeOutcome:
    """Block the item with structured blocker evidence and a block sequence.

    Every new head/reason/block gets a fresh sequence and wait clock. Repair
    cards are only created for deterministic code/policy/conflict failures;
    ``flake`` and ``infra`` stay blocked with evidence for retry/deferral.
    """
    now = utc_now_iso()
    head = _merge_head(merge)
    base = base_sha or str(merge.get("base_sha") or "")
    if blocker is None:
        blocker = mb.blocker_from_reason(
            reason,
            step=step,
            paths=fix_paths,
            head_sha=head,
            base_sha=base,
        )
    else:
        if not str(blocker.get("head_sha") or "") and head:
            blocker = {**blocker, "head_sha": head}
        if not str(blocker.get("base_sha") or "") and base:
            blocker = {**blocker, "base_sha": base}
        if not str(blocker.get("reason") or ""):
            blocker = {**blocker, "reason": reason[:2000]}
    blocker_class = str(blocker.get("class") or "unknown")
    previous = str(merge.get("conflict_signature") or "")
    signature = str(blocker.get("signature") or _conflict_signature(fix_paths) or "")
    previous_state = str(merge.get("state") or "")
    previous_blocker = (
        merge.get("blocker") if isinstance(merge.get("blocker"), dict) else {}
    )
    previous_seq = int(merge.get("block_seq") or 0)
    prior_head = str(previous_blocker.get("head_sha") or merge.get("head_sha") or "")
    same_block = (
        previous_state == "blocked"
        and previous_seq > 0
        and (not head or head == prior_head)
        and str(merge.get("blocked_reason") or "") == reason[:1000]
        and str(previous_blocker.get("class") or "") == blocker_class
        and (not signature or signature == previous)
    )
    if same_block:
        block_seq = previous_seq
        blocked_at = str(merge.get("blocked_at") or merge.get("wait_started_at") or now)
        wait_started_at = str(merge.get("wait_started_at") or blocked_at)
        auto_retries = int(merge.get("auto_retries") or 0)
        escalated = bool(merge.get("escalated"))
        escalation_gate_id = str(merge.get("escalation_gate_id") or "")
        wait_alerted_at = str(merge.get("wait_alerted_at") or "")
    else:
        block_seq = previous_seq + 1
        blocked_at = now
        wait_started_at = now
        auto_retries = 0
        escalated = False
        escalation_gate_id = ""
        wait_alerted_at = ""
    lifetime = max(
        int(merge.get("auto_retries_lifetime") or 0),
        int(merge.get("auto_retries") or 0),
    )
    merge = {
        **merge,
        "block_seq": block_seq,
        "blocked_at": blocked_at,
        "wait_started_at": wait_started_at,
        "wait_alerted_at": wait_alerted_at,
        "escalated": escalated,
        "escalation_gate_id": escalation_gate_id,
        "auto_retries": auto_retries,
        "auto_retries_lifetime": lifetime,
        "blocker": blocker,
    }
    fix_item_id = ""
    allow_fix = blocker_class not in {"flake", "infra"}
    if fix_title and allow_fix:
        fix_item_id = _ensure_fix_item(
            db,
            item,
            merge,
            title=fix_title,
            paths=fix_paths,
            output=fix_output,
            actor=actor,
            reason=reason,
            batch=batch,
        )
    merge = {
        **merge,
        "state": "blocked",
        "conflict_verdict": False,
        "blocked_reason": reason[:1000],
        "fix_item_id": fix_item_id,
        "base_sha": base,
        "previous_conflict_signature": previous if not same_block else str(
            merge.get("previous_conflict_signature") or ""
        ),
        "conflict_signature": signature or previous,
        "first_blocked_at": (
            str(merge.get("first_blocked_at") or blocked_at)
            if same_block
            else blocked_at
        ),
    }
    spec = _merge_spec(item, merge)
    _record_step(db, item, actor=actor, step=step, status="blocked", detail=reason[:2000])
    item = db.transition_item(
        item.id,
        to_status=ItemStatus.BLOCKED,
        expected_status=ItemStatus.RUNNING,
        updates={"spec": spec},
        actor=actor,
        reason=reason[:300],
    )
    _record_state(db, item, merge, actor=actor)
    if signature and blocker_class == "conflict":
        db.note_pr_conflict(str(merge.get("pr_url") or ""), signature)
    return MergeOutcome(
        ok=True, item=item, detail=reason[:2000],
        error_class="merge_blocked", exec_status="blocked",
    )


def ensure_merge_fix_item(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    title: str,
    paths: list[str] | tuple[str, ...] = (),
    output: str = "",
    actor: str = "policy",
    reason: str = "",
    batch: RepairBatchConfig | None = None,
    force_new: bool = False,
) -> str:
    """Create (or reuse) the PR's repair card — the merge worker's own helper.

    The merge-queue policy re-uses this seam when a blocked job is red without a
    repair card, so the card is identical to the one a merge run creates. With a
    batch policy a mechanical repair joins an unstarted card of its class.
    """
    return _ensure_fix_item(
        db,
        item,
        merge,
        title=title,
        paths=paths,
        output=output,
        actor=actor,
        reason=reason,
        batch=batch,
        force_new=force_new,
    )


def _repair_links_merge(db: FactoryDB, merge: Mapping[str, Any], item: Item, number: int) -> None:
    """Attach the merge item to an existing PR record without moving its owner."""
    try:
        repo, pr = _pr_key(str(merge.get("pr_url") or item.pr_url or ""))
        if not repo or not pr:
            return
        record = db.pull_request(repo, pr)
        if record is None:
            return
        db.upsert_pull_request_state(
            repo,
            pr,
            state=str(record.get("state") or "open"),
            head_branch=str(record.get("head_branch") or merge.get("head_branch") or item.pr_branch or ""),
            base_branch=str(record.get("base_branch") or "main"),
            head_sha=str(record.get("head_sha") or _merge_head(merge)),
            gate_verdict=str(record.get("gate_verdict") or ""),
            factory=int(record.get("factory") or 1),
            item_id=None,
            owner_basis=str(record.get("owner_basis") or ""),
            merge_item_id=item.id,
        )
    except Exception:  # noqa: BLE001 - evidence bookkeeping must not sink a block
        pass


def _repair_cards_for_pr(db: FactoryDB, pr_number: int, merge: Mapping[str, Any]) -> list[Item]:
    """Every non-retired repair card that targets ``pr_number``, stable order."""
    seen: set[str] = set()
    cards: list[Item] = []
    candidates = [
        str(merge.get("fix_item_id") or ""),
        f"item-merge-fix-pr-{pr_number}",
    ]
    block_seq = int(merge.get("block_seq") or 0)
    if block_seq > 0:
        candidates.append(f"item-merge-fix-pr-{pr_number}-b{block_seq}")
    for fix_id in candidates:
        if not fix_id or fix_id in seen:
            continue
        seen.add(fix_id)
        card = db.get_item(fix_id)
        if card is not None and card.stage is not Stage.RETIRED:
            cards.append(card)
    for card in db.list_items():
        if card.id in seen or card.stage is Stage.RETIRED:
            continue
        fix = merge_fix(card)
        if int(fix.get("pr_number") or 0) != pr_number:
            continue
        seen.add(card.id)
        cards.append(card)
    cards.sort(key=lambda card: card.id)
    return cards


def _ensure_fix_item(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    title: str,
    paths: list[str] | tuple[str, ...],
    output: str,
    actor: str,
    reason: str = "",
    batch: RepairBatchConfig | None = None,
    force_new: bool = False,
) -> str:
    """Create (once per block) the maintenance item that owns the technical fix.

    A repair card belongs to one merge block and one baseline head: only an
    unstarted or working card of the current block is reused, and a started
    card's baseline is never rewritten. A terminal/done card from an older
    block is never reused; a fresh ``-b{seq}`` card is allocated instead. A
    done card from the current block with the same head is not duplicated.
    """
    pr_number = int(merge.get("pr_number") or 0)
    block_seq = int(merge.get("block_seq") or 0)
    blocker = merge.get("blocker") if isinstance(merge.get("blocker"), dict) else {}
    if str(blocker.get("class") or "") in {"flake", "infra"}:
        return ""
    klass = classify_repair(reason, output, tuple(str(p) for p in paths))
    member = _repair_member_record(item, merge, paths, output)
    head = _merge_head(merge)
    canonical = f"item-merge-fix-pr-{pr_number}"
    block_base = f"{canonical}-b{block_seq}" if block_seq > 0 else canonical
    if not force_new:
        if (
            batch is not None
            and batch.enabled
            and klass in REPAIR_BATCH_CLASSES
        ):
            adopted = _adopt_into_batch(
                db,
                klass,
                member,
                max(1, int(batch.batch_size)),
                item=item,
                actor=actor,
            )
            if adopted:
                return adopted
        for card in _repair_cards_for_pr(db, pr_number, merge):
            fix = merge_fix(card)
            card_seq = int(fix.get("block_seq") or 0)
            if block_seq > 0 and card_seq != block_seq:
                continue
            active = (
                card.stage in _ACTIVE_REPAIR_STAGES
                or card.status in _ACTIVE_REPAIR_STATUSES
            )
            if active:
                if not db.list_stage_runs(item_id=card.id):
                    _refresh_fix_head(db, card, merge, actor=actor)
                return card.id
            done = card.stage is Stage.DONE or card.status is ItemStatus.DONE
            same_head = (
                bool(head)
                and str(fix.get("head_sha") or "").strip() == head
            )
            if done and (block_seq <= 0 or card_seq == block_seq) and same_head:
                return card.id
    # No reusable card: allocate a fresh block-scoped id (a retired/old id is
    # occupied, so add the per-item version suffix as before).
    fix_id = block_base
    held = db.get_item(fix_id)
    if force_new and held is not None:
        fix_id = f"{block_base}-f{int(item.version or 1)}"
        held = db.get_item(fix_id)
    if held is not None:
        base = f"{block_base}-r{int(item.version or 1)}"
        fix_id = base
        bump = 0
        while True:
            held = db.get_item(fix_id)
            if held is None or held.stage is Stage.RETIRED:
                break
            bump += 1
            fix_id = f"{base}.{bump}"
        if held is not None and block_seq <= 0:
            return held.id
    head_branch = str(merge.get("head_branch") or item.pr_branch or "")
    blocker_class = str(blocker.get("class") or "unknown")
    fix = db.create_item(
        kind=ItemKind.MAINTENANCE,
        title=title,
        item_id=fix_id,
        track="support",
        source="maintenance",
        stage="backlog",
        status="queued",
        pr_url=str(merge.get("pr_url") or item.pr_url or ""),
        pr_branch=head_branch,
        spec={
            "merge_fix": {
                "pr_number": pr_number,
                "pr_url": str(merge.get("pr_url") or item.pr_url or ""),
                "merge_item_id": item.id,
                "head_branch": head_branch,
                "head_sha": head,
                "paths": [str(path) for path in paths],
                "output": str(output)[:OUTPUT_EXCERPT],
                "repair_class": klass,
                "block_seq": block_seq,
                "blocked_at": str(merge.get("blocked_at") or ""),
                "blocker_class": blocker_class,
                "created_at": utc_now_iso(),
                "effective": None,
                "completed_at": "",
            },
            # The repair pushes onto the PR's own branch: no second PR to merge.
            "support": {"repair_branch": head_branch} if head_branch else {},
        },
        actor=actor,
    )
    repo, number = _pr_key(str(merge.get("pr_url") or item.pr_url or ""))
    if repo and number:
        db.bump_pr_repair(repo, number)
    _repair_links_merge(db, merge, item, pr_number)
    return fix.id


def _pr_key(pr_url: str) -> tuple[str, int]:
    """``(repo, number)`` for the record key; ``("", 0)`` when the URL is unusable."""
    return (pr_slug(pr_url), _pr_number_from_url(pr_url))


def seed_repair_head(db: FactoryDB, fix: Item, *, actor: str) -> Item:
    """Backfill a repair card's pre-repair head from its linked merge card.

    Cards created while the PR was armed in the merge queue snapshot
    ``merge.armed_head`` rather than ``merge.head_sha``. Recover that baseline
    and persist it so ``repair_effectiveness`` can prove the head moved.
    """
    spec = fix.spec if isinstance(fix.spec, dict) else {}
    current = spec.get("merge_fix") if isinstance(spec.get("merge_fix"), dict) else {}
    if not current or str(current.get("head_sha") or "").strip():
        return fix
    merge_item_id = str(current.get("merge_item_id") or "").strip()
    if not merge_item_id:
        return fix
    merge_item = db.get_item(merge_item_id)
    if merge_item is None:
        return fix
    head = _merge_head(_merge_state(merge_item))
    if not head:
        return fix
    try:
        return db.update_item(
            fix.id,
            expected_version=fix.version,
            actor=actor,
            spec={**spec, "merge_fix": {**current, "head_sha": head}},
        )
    except ConflictError:
        return db.get_item(fix.id) or fix


def _refresh_fix_head(
    db: FactoryDB, fix: Item, merge: dict[str, Any], *, actor: str
) -> None:
    """Point an unstarted reused repair card at the latest block head.

    A card that already has a stage run keeps its recorded baseline: moving the
    baseline under a running repair would make effectiveness unprovable.
    """
    if db.list_stage_runs(item_id=fix.id):
        return
    head = _merge_head(merge)
    spec = dict(fix.spec) if isinstance(fix.spec, dict) else {}
    current = spec.get("merge_fix") if isinstance(spec.get("merge_fix"), dict) else {}
    updates: dict[str, Any] = {}
    if head and str(current.get("head_sha") or "") != head:
        updates["head_sha"] = head
    block_seq = int(merge.get("block_seq") or 0)
    if block_seq and int(current.get("block_seq") or 0) == 0:
        updates["block_seq"] = block_seq
    if not updates:
        return
    try:
        db.update_item(
            fix.id,
            expected_version=fix.version,
            actor=actor,
            spec={**spec, "merge_fix": {**current, **updates}},
        )
    except ConflictError:
        pass


def _merge_state(item: Item) -> dict[str, Any]:
    spec = item.spec if isinstance(item.spec, dict) else {}
    merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
    return dict(merge)


def _merge_spec(item: Item, merge: dict[str, Any]) -> dict[str, Any]:
    return {**(item.spec if isinstance(item.spec, dict) else {}), "merge": merge}


def _record_step(
    db: FactoryDB,
    item: Item,
    *,
    actor: str,
    step: str,
    status: str,
    detail: str = "",
) -> None:
    db.append_event(
        "item",
        item.id,
        "item.merge_step",
        actor=actor,
        payload={"step": step, "status": status, "detail": str(detail)[:2000]},
    )


def _record_state(db: FactoryDB, item: Item, merge: dict[str, Any], *, actor: str) -> None:
    db.append_event(
        "item",
        item.id,
        "item.merge_state",
        actor=actor,
        payload={
            "pr_number": int(merge.get("pr_number") or 0),
            "state": str(merge.get("state") or ""),
            "head_sha": str(merge.get("head_sha") or ""),
            "gated_base": str(merge.get("gated_base") or ""),
            "merge_commit": str(merge.get("merge_commit") or ""),
            "blocked_reason": str(merge.get("blocked_reason") or ""),
            "fix_item_id": str(merge.get("fix_item_id") or ""),
            "checks": list(merge.get("checks") or []),
            "block_seq": int(merge.get("block_seq") or 0),
            "blocker": merge.get("blocker") if isinstance(merge.get("blocker"), dict) else {},
            "wait_started_at": str(merge.get("wait_started_at") or ""),
        },
    )


def _merge_oid(view: dict[str, Any]) -> str:
    commit = view.get("mergeCommit") if isinstance(view.get("mergeCommit"), dict) else {}
    return str(commit.get("oid") or "")


def _gh_json(gh_bin: str, args: list[str], cwd: Path) -> dict[str, Any]:
    data = _gh_json_value(gh_bin, args, cwd)
    return data if isinstance(data, dict) else {}


def _gh_json_value(gh_bin: str, args: list[str], cwd: Path) -> Any:
    """Parsed JSON of any shape (the rules endpoint returns a list)."""
    proc = subprocess.run(
        [gh_bin, *args], cwd=str(cwd), capture_output=True, text=True,
        timeout=120, check=False,
    )
    if proc.returncode != 0:
        raise MergeError(
            f"gh {' '.join(args)} failed (rc={proc.returncode}): {_excerpt(proc)[:800]}"
        )
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise MergeError(f"gh {' '.join(args)} returned non-JSON output: {exc}") from exc


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in a throwaway tree, ignoring any caller GIT_* environment leak."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        return subprocess.run(
            ["git", *args], cwd=str(cwd), capture_output=True, text=True,
            env=env, timeout=600, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MergeError(f"git {' '.join(args)} could not run: {type(exc).__name__}: {exc}") from exc


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = _git(cwd, *args)
    if proc.returncode != 0:
        raise MergeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {_excerpt(proc)[:800]}"
        )
    return proc


def _git_ok(cwd: Path, *args: str) -> bool:
    return _git(cwd, *args).returncode == 0


def _git_out(cwd: Path, *args: str) -> str:
    return _run(cwd, *args).stdout.strip()


def _excerpt(proc: subprocess.CompletedProcess[str]) -> str:
    text = f"{proc.stdout or ''}{proc.stderr or ''}".strip()
    return text[-OUTPUT_EXCERPT:]

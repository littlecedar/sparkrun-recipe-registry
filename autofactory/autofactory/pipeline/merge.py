"""Deterministic PR-merge executor for the operator's Merge button.

The board queues a ``merge_pr`` support item (``FactoryDB.request_pr_merge``);
the support dispatcher routes that item here and this module is the only code
path ever allowed to merge a pull request.

Hard rules, enforced here and nowhere else:
  * No merge without a green local gate AND green GitHub checks on the exact
    head sha this run verified.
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
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

from autofactory.config import FactoryConfig
from autofactory.db import FactoryDB
from autofactory.models import Item, ItemKind, ItemStatus, Stage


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
    "headRepository,headRepositoryOwner,statusCheckRollup"
)
# The clean fast path reads mergeability in a separate view so the captured
# `_GH_VIEW_FIELDS` schema pin above stays untouched.
_FAST_VIEW_FIELDS = (
    "state,baseRefName,headRefOid,mergeable,mergeStateStatus,statusCheckRollup"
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


def run_merge_stage(
    db: FactoryDB, cfg: FactoryConfig, item: Item, *, actor: str = "runtime"
) -> MergeOutcome:
    """Execute one queued ``merge_pr`` item to a terminal merge or block."""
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
    # One merge at a time: the DB-held queue lock spans the rebase, the gate, the
    # push, the CI wait and the merge call, so two runs cannot interleave rebases
    # or merge onto different bases. A busy queue defers this job back to queued.
    holder = f"merge:{item.id}"
    if not db.acquire_merge_lock(holder, actor=actor):
        return MergeOutcome(
            ok=True,
            item=item,
            detail=f"merge queue busy: {db.merge_lock_holder() or 'another merge'} owns it",
            exec_status="deferred",
            deferred=True,
        )
    try:
        return _merge(db, cfg, item, merge, pr_number=pr_number, actor=actor)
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
    finally:
        db.release_merge_lock(holder, actor=actor)


def _merge(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    actor: str,
) -> MergeOutcome:
    github = cfg.app.github
    gh_bin = str(getattr(github, "gh_binary", "") or "gh")
    remote = str(getattr(github, "remote", "") or "origin")
    base = str(getattr(github, "base_branch", "") or "main")
    repo_dir = Path(cfg.app.paths.repo_dir)

    # ---- 1. Resolve the PR: open, this origin, base main; pin the head sha.
    view = _gh_json(gh_bin, ["pr", "view", str(pr_number), "--json", _GH_VIEW_FIELDS], repo_dir)
    state = str(view.get("state") or "")
    if state == "MERGED":
        # A second run on a merged PR reports merged and does nothing else.
        return _merged(
            db, item, merge, merge_commit=_merge_oid(view), actor=actor, detail="already merged"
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
    merge = {
        **merge,
        "state": "running",
        "head_branch": head_branch,
        "head_sha": head_sha,
        "pr_url": str(view.get("url") or merge.get("pr_url") or ""),
    }
    item = db.update_item(
        item.id, expected_version=item.version, spec=_merge_spec(item, merge), actor=actor
    )
    _record_step(db, item, actor=actor, step="resolve", status="ok", detail=f"head {head_sha[:12]}")
    _record_state(db, item, merge, actor=actor)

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
        actor=actor,
    )
    if fast is not None:
        return fast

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
                paths = _conflicted_paths(tree)
                output = _excerpt(proc)
                _git(tree, "rebase", "--abort")
                return _block(
                    db,
                    item,
                    merge,
                    "rebase onto the current base conflicted; "
                    f"paths: {', '.join(paths) or 'unknown'}",
                    actor=actor,
                    step="rebase",
                    fix_title=f"Rebase PR #{pr_number}",
                    fix_paths=paths,
                    fix_output=output,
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
            db, item, merge, tree, pr_number, remote=remote, base=base, actor=actor
        )
        if gate_block is not None:
            return gate_block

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
                return _block(
                    db,
                    item,
                    merge,
                    "pushing the rebased head failed: " + _excerpt(proc)[:800],
                    actor=actor,
                    step="push",
                    fix_title=f"Push the rebased PR #{pr_number}",
                    fix_output=_excerpt(proc),
                )
            _record_step(db, item, actor=actor, step="push", status="ok",
                         detail=f"pushed {head_for_checks[:12]}")
        else:
            _record_step(db, item, actor=actor, step="push", status="skipped",
                         detail="no-op rebase; the existing head stands")

        # ---- 5. GitHub checks on that exact sha, bounded.
        ci_status, ci_detail, ci_urls = _wait_for_checks(
            gh_bin, pr_number, head_for_checks, repo_dir
        )
        if ci_status == "stale":
            # The PR record never acknowledged our own push: tooling, not a
            # failing check, so this blocks without an agent repair card.
            _record_step(db, item, actor=actor, step="ci", status="stale",
                         detail=ci_detail[:OUTPUT_EXCERPT])
            return _block(
                db,
                item,
                merge,
                f"PR #{pr_number} did not confirm the pushed head: {ci_detail}"[:1000],
                actor=actor,
                step="ci",
            )
        if ci_status != "green":
            _record_step(db, item, actor=actor, step="ci", status=ci_status,
                         detail=ci_detail[:OUTPUT_EXCERPT])
            return _block(
                db,
                item,
                merge,
                f"CI is not green on {head_for_checks[:12]}: {ci_detail}"[:1000],
                actor=actor,
                step="ci",
                fix_title=f"Fix failing CI on PR #{pr_number}",
                fix_output=ci_detail,
            )
        _record_step(db, item, actor=actor, step="ci", status="ok", detail="green")

        # ---- 6. Merge: only after BOTH gates are green on the verified sha.
        again = _gh_json(gh_bin, ["pr", "view", str(pr_number), "--json", "state,headRefOid"], repo_dir)
        again_state = str(again.get("state") or "")
        if again_state == "MERGED":
            return _merged(
                db, item, merge, merge_commit="", actor=actor,
                detail="PR merged before this run completed its own merge call",
                checks=ci_urls,
            )
        if again_state != "OPEN":
            return _block(
                db,
                item,
                merge,
                f"PR #{pr_number} became {again_state or 'unknown'} before the merge",
                actor=actor,
                step="merge",
            )
        moved = str(again.get("headRefOid") or "")
        if moved and moved != head_for_checks:
            return _block(
                db,
                item,
                merge,
                f"head moved from {head_for_checks[:12]} to {moved[:12]} after checks",
                actor=actor,
                step="merge",
            )
        # No hard-coded shortcut around this call: green local gate AND green CI
        # on this sha are the only entry conditions, and a conflict never reaches it.
        proc = _gh_merge(gh_bin, repo_dir, pr_number)
        if proc.returncode != 0:
            return _block(
                db,
                item,
                merge,
                f"gh pr merge failed (rc={proc.returncode}): {_excerpt(proc)[:800]}",
                actor=actor,
                step="merge",
                fix_title=f"Finish the merge of PR #{pr_number}",
                fix_output=_excerpt(proc),
            )
        final = _gh_json(gh_bin, ["pr", "view", str(pr_number), "--json", "state,mergeCommit"], repo_dir)
        return _merged(
            db,
            item,
            merge,
            merge_commit=_merge_oid(final),
            actor=actor,
            detail="merged",
            checks=ci_urls,
        )
    finally:
        shutil.rmtree(tree, ignore_errors=True)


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
    found = _PR_URL_RE.match(str(view.get("url") or "").strip())
    return f"{found.group(1)}/{found.group(2)}" if found else ""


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
) -> MergeOutcome | None:
    """Pass the local gate on ``tree``; red blocks exactly like the rebase path.

    A pass is cached by (tree, base, gate version), so a retried job over the
    same inputs records a cached-pass step and skips the 77-89 s run. A red gate
    is never cached and always re-runs.
    """
    tree_sha, base_sha, gate_version = _gate_cache_key(tree, remote, base)
    if db.gate_pass_cached(tree_sha, base_sha, gate_version):
        _record_step(
            db, item, actor=actor, step="local_gate", status="ok",
            detail=(
                f"cached pass: tree {tree_sha[:12]} on base {base_sha[:12]} "
                f"({gate_version}); the gate was not re-run"
            ),
        )
        return None
    gate_ok, gate_detail = _run_local_gate(tree)
    if gate_ok:
        db.record_gate_pass(tree_sha, base_sha, gate_version, pr_number=pr_number)
        _record_step(db, item, actor=actor, step="local_gate", status="ok", detail=detail)
        return None
    _record_step(db, item, actor=actor, step="local_gate", status="failed",
                 detail=gate_detail[:OUTPUT_EXCERPT])
    return _block(
        db,
        item,
        merge,
        f"local gate is red: {gate_detail.splitlines()[0] if gate_detail else 'failed'}"[:1000],
        actor=actor,
        step="local_gate",
        fix_title=f"Fix the local gate on PR #{pr_number}",
        fix_output=gate_detail,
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
    actor: str,
) -> MergeOutcome | None:
    """Merge a mergeable, disjoint PR as-is; ``None`` means use the rebase path.

    Every guard failure falls back to the existing rebase path, which stays the
    only writer of branch state. The gate runs on the tree that will actually
    land (a local no-ff merge of the head with the current base), and the merge
    pins the gated head with ``--match-head-commit``.
    """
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
        proc = _git(tree, "merge", "--no-ff", base_ref_name)
        if proc.returncode != 0:
            _git(tree, "merge", "--abort")
            _record_step(db, item, actor=actor, step="fast_path", status="skipped",
                         detail="local no-ff merge conflicted; using the rebase path")
            return None
        gated_tree = _git_out(tree, "rev-parse", "HEAD^{tree}")
        gate_block = _gate_or_block(
            db, item, merge, tree, pr_number,
            remote=remote, base=base, actor=actor,
            detail=f"green on the no-ff merge tree {gated_tree[:12]}",
        )
        if gate_block is not None:
            return gate_block

        # ---- Re-read the PR immediately before merging: never merge a tree
        # that is not the one just gated.
        again = _fast_view(gh_bin, pr_number, repo_dir)
        again_state = str(again.get("state") or "")
        if again_state == "MERGED":
            return _merged(
                db, item, merge, merge_commit="", actor=actor,
                detail="PR merged before this run completed its own merge call",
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
    gh_bin: str, repo_dir: Path, pr_number: int, *, match_sha: str = ""
) -> subprocess.CompletedProcess[str]:
    args = [gh_bin, "pr", "merge", str(pr_number), "--merge"]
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


def _run_local_gate(tree: Path) -> tuple[bool, str]:
    """Run the repo's local gate on the rebased tree; 'green' is the only pass."""
    for name, argv in GATE_COMMANDS:
        try:
            proc = subprocess.run(
                list(argv), cwd=str(tree), capture_output=True, text=True,
                timeout=GATE_TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{name}: {type(exc).__name__}: {exc}"[:OUTPUT_EXCERPT]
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


def _merged(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    merge_commit: str,
    actor: str,
    detail: str = "",
    checks: list[str] | None = None,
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
    return MergeOutcome(ok=True, item=item, exec_status="merged")


def _active_repair_item(
    db: FactoryDB, item: Item, merge: dict[str, Any], pr_number: int
) -> Item | None:
    """The repair card that currently owns this PR, if any.

    A queued/running repair, or one parked in a working stage, may push to the
    same branch; a merge must wait for it instead of rebasing under it. A done
    or retired card is not active.
    """
    candidates = (
        str(merge.get("fix_item_id") or ""),
        f"item-merge-fix-pr-{pr_number}",
    )
    seen: set[str] = set()
    for fix_id in candidates:
        if not fix_id or fix_id in seen:
            continue
        seen.add(fix_id)
        fix = db.get_item(fix_id)
        if fix is None or fix.id == item.id or fix.stage is Stage.RETIRED:
            continue
        if fix.stage in _ACTIVE_REPAIR_STAGES or fix.status in _ACTIVE_REPAIR_STATUSES:
            return fix
    return None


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
) -> MergeOutcome:
    """Block the item with the exact reason; one maintenance item owns a technical fix."""
    fix_item_id = ""
    if fix_title:
        fix_item_id = _ensure_fix_item(
            db, item, merge, title=fix_title, paths=fix_paths, output=fix_output, actor=actor
        )
    merge = {
        **merge,
        "state": "blocked",
        "blocked_reason": reason[:1000],
        "fix_item_id": fix_item_id,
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
    return MergeOutcome(
        ok=True, item=item, detail=reason[:2000],
        error_class="merge_blocked", exec_status="blocked",
    )


def _ensure_fix_item(
    db: FactoryDB,
    item: Item,
    merge: dict[str, Any],
    *,
    title: str,
    paths: list[str] | tuple[str, ...],
    output: str,
    actor: str,
) -> str:
    """Create (once per PR) the maintenance item that owns the technical fix."""
    pr_number = int(merge.get("pr_number") or 0)
    fix_id = f"item-merge-fix-pr-{pr_number}"
    held = db.get_item(fix_id)
    if held is not None and held.stage is not Stage.RETIRED:
        return held.id
    if held is not None:
        # An operator retired the old repair card: a later genuine repair needs
        # a fresh card, because retired is terminal. The new id keeps the per-PR
        # identity and adds the merge attempt's version.
        base = f"{fix_id}-r{int(item.version or 1)}"
        fix_id = base
        bump = 0
        while True:
            held = db.get_item(fix_id)
            if held is None or held.stage is not Stage.RETIRED:
                break
            bump += 1
            fix_id = f"{base}.{bump}"
        if held is not None:
            return held.id
    head_branch = str(merge.get("head_branch") or item.pr_branch or "")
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
                "head_sha": str(merge.get("head_sha") or ""),
                "paths": [str(path) for path in paths],
                "output": str(output)[:OUTPUT_EXCERPT],
            },
            # The repair pushes onto the PR's own branch: no second PR to merge.
            "support": {"repair_branch": head_branch} if head_branch else {},
        },
        actor=actor,
    )
    return fix.id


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
            "merge_commit": str(merge.get("merge_commit") or ""),
            "blocked_reason": str(merge.get("blocked_reason") or ""),
            "fix_item_id": str(merge.get("fix_item_id") or ""),
            "checks": list(merge.get("checks") or []),
        },
    )


def _merge_oid(view: dict[str, Any]) -> str:
    commit = view.get("mergeCommit") if isinstance(view.get("mergeCommit"), dict) else {}
    return str(commit.get("oid") or "")


def _gh_json(gh_bin: str, args: list[str], cwd: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [gh_bin, *args], cwd=str(cwd), capture_output=True, text=True,
        timeout=120, check=False,
    )
    if proc.returncode != 0:
        raise MergeError(
            f"gh {' '.join(args)} failed (rc={proc.returncode}): {_excerpt(proc)[:800]}"
        )
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise MergeError(f"gh {' '.join(args)} returned non-JSON output: {exc}") from exc
    return data if isinstance(data, dict) else {}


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

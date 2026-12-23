"""Intelligent merge-queue batching: predict, rebase, gate, then enqueue.

GitHub's merge queue forms merge groups from enqueued PRs; this module removes
the roulette by simulating the combined post-batch main tree first.  A batch
leader selects compatible queued merge jobs (factory or operator Merge-button
PRs, same-origin only), rebases each onto the predicted predecessor tip, gates
the combined tree, retains every original branch head under a private local
ref, pushes the chain with force-with-lease, waits for the combined required
checks, and only then enqueues the members in order.  An abort, ejection or
lease expiry restores affected non-merged branches to their original heads
with force-with-lease so stacked peer commits cannot leak into a later
single-PR merge.  Batch state is append-only ``merge_batch.*`` events;
membership lives in each member's merge spec (no new table).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Mapping, Sequence

from autofactory.config import FactoryConfig, MergeBatchConfig
from autofactory.db import FactoryDB
from autofactory.models import Item, ItemKind, ItemStatus
from autofactory.pipeline import merge as merge_mod
from autofactory.pipeline import merge_queue as mq

BATCH_FIELDS = (
    "batch_id",
    "batch_position",
    "batch_base",
    "batch_tip",
    "batch_head",
    "batch_orig_head",
    "batch_branch",
    "batch_leader",
    "batch_role",
    "batch_created_at",
)
BATCH_EVENT_PREFIX = "merge_batch."


@dataclass
class _Candidate:
    pr_number: int
    item_id: str
    item: Item
    merge: dict[str, Any]
    view: dict[str, Any]
    branch: str
    orig_head: str
    paths: list[str] = field(default_factory=list)
    rebased_head: str = ""
    tree_sha: str = ""
    rejected: str = ""


@dataclass
class _BatchPlan:
    batch_id: str
    leader_item_id: str
    members: list[_Candidate]
    base_sha: str
    tree_sha: str
    tree: Path
    repo_dir: Path
    gh_bin: str
    remote: str
    base: str
    slug: str
    max_batch: int
    free_slots: int
    rejected: list[dict[str, Any]]
    gate_detail: str
    holder: str
    actor: str


def _policy(cfg: FactoryConfig | None) -> MergeBatchConfig:
    return merge_mod._merge_batch_policy(cfg) or MergeBatchConfig()


def _scheduler_depth(cfg: FactoryConfig | None) -> int:
    scheduler = getattr(getattr(cfg, "app", None), "scheduler", None) if cfg else None
    return max(1, int(getattr(scheduler, "merge_queue_depth", 20) or 20))


def _gh_settings(cfg: FactoryConfig) -> tuple[str, str, str, Path]:
    github = cfg.app.github
    gh_bin = str(getattr(github, "gh_binary", "") or "gh")
    remote = str(getattr(github, "remote", "") or "origin")
    base = str(getattr(github, "base_branch", "") or "main")
    return gh_bin, remote, base, Path(cfg.app.paths.repo_dir)


def _batch_event_state(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "batch_id": str(payload.get("batch_id") or ""),
        "state": str(payload.get("state") or ""),
        "at": float(payload.get("at") or 0.0),
        "leader_item_id": str(payload.get("leader_item_id") or ""),
        "members": list(payload.get("members") or [])
        if isinstance(payload.get("members"), list)
        else [],
        "base_sha": str(payload.get("base_sha") or ""),
        "tree_sha": str(payload.get("tree_sha") or ""),
        "max_batch": int(payload.get("max_batch") or 0),
    }


def merge_batch_states(
    db: FactoryDB, batch_id: str | None = None
) -> dict[str, dict[str, Any]]:
    """Fold append-only ``merge_batch.*`` events into current batch snapshots."""
    states: dict[str, dict[str, Any]] = {}
    for event in db.list_recent_events(
        entity_type="merge_batch", limit=1000
    ):
        if not str(event.event_type).startswith(BATCH_EVENT_PREFIX):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        bid = str(payload.get("batch_id") or event.entity_id)
        if batch_id and bid != batch_id:
            continue
        record = states.setdefault(
            bid,
            {
                "batch_id": bid,
                "state": "",
                "at": 0.0,
                "leader_item_id": "",
                "members": [],
                "base_sha": "",
                "tree_sha": "",
                "max_batch": 0,
            },
        )
        update = _batch_event_state({**payload, "batch_id": bid})
        if not update["members"]:
            update.pop("members")
        if not update["leader_item_id"]:
            update.pop("leader_item_id")
        if not update["base_sha"]:
            update.pop("base_sha")
        if not update["tree_sha"]:
            update.pop("tree_sha")
        if not update["max_batch"]:
            update.pop("max_batch")
        record.update(update)
        record["event"] = str(event.event_type)
        record["detail"] = str(payload.get("detail") or payload.get("reason") or "")
    return states


def _emit_batch_event(
    db: FactoryDB,
    batch_id: str,
    state: str,
    payload: Mapping[str, Any],
    *,
    actor: str,
) -> None:
    body = {
        "batch_id": batch_id,
        "state": state,
        "at": time.time(),
        **dict(payload),
    }
    db.append_event(
        "merge_batch", batch_id, f"{BATCH_EVENT_PREFIX}{state}", actor=actor, payload=body
    )


def _deferred(item: Item, detail: str) -> merge_mod.MergeOutcome:
    return merge_mod.MergeOutcome(
        ok=True, item=item, detail=detail, exec_status="deferred", deferred=True
    )


def _live_view(gh_bin: str, number: int, repo_dir: Path) -> dict[str, Any] | None:
    try:
        return merge_mod._gh_json(
            gh_bin,
            ["pr", "view", str(number), "--json", merge_mod._GH_VIEW_FIELDS],
            repo_dir,
        )
    except merge_mod.MergeError:
        return None


def _acquire_lock(
    db: FactoryDB, holder: str, *, actor: str, wait_s: float = 0.0
) -> Any | None:
    if wait_s > 0:
        ok = merge_mod._acquire_lock_with_wait(
            db, holder, wait_s=wait_s, actor=actor
        )
    else:
        ok = db.acquire_merge_lock(holder, actor=actor)
    if not ok:
        return None
    heartbeat = merge_mod._MergeLockHeartbeat(db, holder, actor=actor)
    try:
        heartbeat.start()
    except RuntimeError as exc:
        db.release_merge_lock(holder, actor=actor)
        raise merge_mod.MergeError(
            f"the merge lock heartbeat could not start ({exc})"
        ) from exc
    return heartbeat


def _release_lock(db: FactoryDB, heartbeat: Any, holder: str, *, actor: str) -> None:
    try:
        heartbeat.stop()
    finally:
        db.release_merge_lock(holder, actor=actor)


def _clear_batch_spec(merge: Mapping[str, Any]) -> dict[str, Any]:
    cleared = {k: v for k, v in dict(merge).items() if k not in BATCH_FIELDS}
    cleared["state"] = "queued"
    return cleared


def _clear_member_specs(
    db: FactoryDB,
    plan: _BatchPlan,
    *,
    actor: str,
    only_unarmed: bool = False,
) -> None:
    for member in plan.members:
        job = db.get_item(member.item_id) or member.item
        current = merge_mod._merge_state(job)
        state = str(current.get("state") or "")
        if state not in {"batched", "armed"}:
            continue
        if only_unarmed and state != "batched":
            continue
        merge_mod._persist_merge(
            db, job, _clear_batch_spec(current), actor=actor
        )


def _member_payload(member: _Candidate, position: int) -> dict[str, Any]:
    return {
        "pr_number": member.pr_number,
        "item_id": member.item_id,
        "branch": member.branch,
        "orig_head": member.orig_head,
        "rebased_head": member.rebased_head,
        "position": position,
    }


def _retention_ref(batch_id: str, pr_number: int) -> str:
    return f"refs/autofactory/merge-batch/{batch_id}/{int(pr_number)}"


def _drop_retention_refs(
    repo_dir: Path, batch_id: str, pr_numbers: Sequence[int]
) -> None:
    for number in pr_numbers:
        if int(number or 0) <= 0:
            continue
        merge_mod._git(
            repo_dir,
            "update-ref",
            "-d",
            _retention_ref(batch_id, int(number)),
        )


def _retain_original_heads(
    tree: Path,
    repo_dir: Path,
    batch_id: str,
    members: Sequence[_Candidate],
) -> tuple[bool, str]:
    """Keep every original branch commit locally before rewriting the remote branch."""
    retained: list[int] = []
    for member in members:
        ref = _retention_ref(batch_id, member.pr_number)
        proc = merge_mod._git(
            tree,
            "push",
            "--quiet",
            "--no-verify",
            str(repo_dir),
            f"{member.orig_head}:{ref}",
        )
        if proc.returncode != 0:
            _drop_retention_refs(repo_dir, batch_id, retained)
            return False, (
                f"retaining original head for PR #{member.pr_number} failed: "
                f"{merge_mod._excerpt(proc)[:300]}"
            )
        retained.append(member.pr_number)
    return True, ""


def _remote_branch_head(
    repo_dir: Path, remote: str, branch: str
) -> tuple[str | None, str]:
    proc = merge_mod._git(repo_dir, "ls-remote", remote, f"refs/heads/{branch}")
    if proc.returncode != 0:
        return None, f"ls-remote {branch} failed: {merge_mod._excerpt(proc)[:300]}"
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{branch}":
            return parts[0], ""
    return "", ""


def _restore_member_branch(
    repo_dir: Path,
    remote: str,
    batch_id: str,
    entry: Mapping[str, Any],
) -> tuple[bool, str]:
    pr_number = int(entry.get("pr_number") or 0)
    branch = str(entry.get("branch") or "")
    orig_head = str(entry.get("orig_head") or "")
    rebased_head = str(entry.get("rebased_head") or "")
    if not branch and not orig_head and not rebased_head:
        return True, ""
    if not branch or not orig_head or not rebased_head:
        return False, "missing branch, original head or rewritten head"
    current, error = _remote_branch_head(repo_dir, remote, branch)
    if current is None:
        return False, error
    if not current:
        _drop_retention_refs(repo_dir, batch_id, [pr_number])
        return True, ""
    if current == orig_head:
        _drop_retention_refs(repo_dir, batch_id, [pr_number])
        return True, ""
    if current != rebased_head:
        return False, (
            f"branch moved to {current[:12]} (expected {rebased_head[:12]}); "
            "leaving it untouched"
        )
    ref = _retention_ref(batch_id, pr_number)
    check = merge_mod._git(repo_dir, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if check.returncode == 0:
        source = ref
    else:
        exists = merge_mod._git(
            repo_dir, "cat-file", "-e", f"{orig_head}^{{commit}}"
        )
        if exists.returncode != 0:
            return False, f"original head {orig_head[:12]} is not retained locally"
        source = orig_head
    proc = merge_mod._git(
        repo_dir,
        "push",
        "--quiet",
        f"--force-with-lease=refs/heads/{branch}:{rebased_head}",
        remote,
        f"{source}:refs/heads/{branch}",
    )
    if proc.returncode != 0:
        return False, f"restore push failed: {merge_mod._excerpt(proc)[:300]}"
    _drop_retention_refs(repo_dir, batch_id, [pr_number])
    return True, ""


def _restore_branch_heads(
    repo_dir: Path,
    remote: str,
    batch_id: str,
    entries: Sequence[Mapping[str, Any]],
) -> tuple[list[int], list[str]]:
    restored: list[int] = []
    errors: list[str] = []
    for entry in entries:
        pr_number = int(entry.get("pr_number") or 0)
        try:
            ok, why = _restore_member_branch(repo_dir, remote, batch_id, entry)
        except merge_mod.MergeError as exc:
            ok, why = False, str(exc)
        if ok:
            if pr_number > 0:
                restored.append(pr_number)
        else:
            errors.append(f"PR #{pr_number or '?'}: {why}")
    return restored, errors


def _abort_batch(
    db: FactoryDB,
    plan: _BatchPlan,
    reason: str,
    *,
    actor: str,
    detail: str = "",
) -> merge_mod.MergeOutcome:
    entries = [
        _member_payload(member, pos + 1)
        for pos, member in enumerate(plan.members)
    ]
    restored, restore_errors = _restore_branch_heads(
        plan.repo_dir, plan.remote, plan.batch_id, entries
    )
    _clear_member_specs(db, plan, actor=actor)
    error_note = (
        "; branch restore failed: " + "; ".join(restore_errors)
        if restore_errors
        else ""
    )
    _emit_batch_event(
        db,
        plan.batch_id,
        "aborted",
        {
            "batch_id": plan.batch_id,
            "leader_item_id": plan.leader_item_id,
            "base_sha": plan.base_sha,
            "tree_sha": plan.tree_sha,
            "reason": reason[:500],
            "detail": f"{detail}{error_note}"[:2000],
            "restored_branches": restored,
            "branch_restore_errors": restore_errors,
            "members": entries,
        },
        actor=actor,
    )
    leader = db.get_item(plan.leader_item_id) or plan.members[0].item
    detail_text = f"{reason}{error_note}"
    merge_mod._record_step(
        db, leader, actor=actor, step="batch", status="aborted",
        detail=detail_text[:2000],
    )
    return merge_mod._defer_merge(
        db,
        leader,
        actor=actor,
        wait_s=merge_mod.BATCH_WAIT_POLL_S,
        step="batch",
        detail=detail_text[:2000],
    )


def _open_interaction_case(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    *,
    batch_id: str,
    members: Sequence[_Candidate],
    detail: str,
    actor: str,
) -> str:
    """Open a resolver case for a combined-tree failure with no single culprit."""
    from autofactory import resolver

    digest = hashlib.sha1(detail.encode("utf-8")).hexdigest()[:10]
    key = f"merge_batch_interaction:{batch_id}:{digest}"
    candidate = {
        "key": key,
        "family": "merge_batch_interaction",
        "kind": "merge_batch",
        "item_id": item.id,
        "evidence": {
            "batch_id": batch_id,
            "merge_item_id": item.id,
            "members": [member.pr_number for member in members],
            "detail": detail[:2000],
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
    except Exception:  # noqa: BLE001 - a resolver failure must not hide the abort
        return ""
    return case.id if case is not None else ""


def _block_peer(
    db: FactoryDB,
    job: Item,
    merge: Mapping[str, Any],
    reason: str,
    *,
    fix_item_id: str = "",
    actor: str,
) -> Item:
    now = merge_mod.utc_now_iso()
    all_items = db.list_items()
    culprit_paths: list[str] = []
    for card in all_items:
        fix = merge_mod.merge_fix(card)
        if int(fix.get("pr_number") or 0) == int(merge.get("pr_number") or 0):
            culprit_paths = [str(path) for path in (fix.get("paths") or []) if str(path).strip()]
            if culprit_paths:
                break
    blocker = merge_mod.mb.classify(
        reason,
        source="local_gate",
        paths=culprit_paths or merge_mod.mb.paths_from_reason(reason),
        head_sha=merge_mod._merge_head(dict(merge)),
        base_sha=str(merge.get("base_sha") or ""),
        attempts=1,
    )
    previous_seq = int(merge.get("block_seq") or 0)
    previous_state = str(merge.get("state") or "")
    same_block = previous_state == "blocked" and str(merge.get("blocked_reason") or "") == reason[:1000]
    block_seq = previous_seq if same_block else previous_seq + 1
    lifetime = max(int(merge.get("auto_retries_lifetime") or 0), int(merge.get("auto_retries") or 0))
    blocked = {
        **dict(merge),
        "state": "blocked",
        "conflict_verdict": False,
        "blocked_reason": reason[:1000],
        "fix_item_id": fix_item_id,
        "block_seq": block_seq,
        "blocker": blocker,
        "blocked_at": str(merge.get("blocked_at") or now) if same_block else now,
        "wait_started_at": str(merge.get("wait_started_at") or now) if same_block else now,
        "wait_alerted_at": str(merge.get("wait_alerted_at") or "") if same_block else "",
        "auto_retries": int(merge.get("auto_retries") or 0) if same_block else 0,
        "auto_retries_lifetime": lifetime,
        "first_blocked_at": str(merge.get("first_blocked_at") or now) if same_block else now,
    }
    spec = merge_mod._merge_spec(job, blocked)
    try:
        updated = db.transition_item(
            job.id,
            to_status=ItemStatus.BLOCKED,
            expected_status=job.status,
            updates={"spec": spec},
            actor=actor,
            reason=reason[:300],
        )
    except (ConflictError, InvalidTransitionError, ValueError):
        fresh = db.get_item(job.id) or job
        updated = merge_mod._persist_merge(
            db, fresh, {**merge_mod._merge_state(fresh), **blocked}, actor=actor
        )
    merge_mod._record_step(
        db, updated, actor=actor, step="local_gate", status="blocked", detail=reason[:2000]
    )
    return updated



def _assemble_candidates(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    pr_number: int,
    *,
    gh_bin: str,
    remote: str,
    base: str,
    repo_dir: Path,
) -> tuple[_Candidate | None, list[_Candidate], list[Item]]:
    """Leader candidate plus eligible peer merge jobs with live PR views."""
    policy = _policy(cfg)
    all_items = db.list_items()
    items_by_id = {row.id: row for row in all_items}
    try:
        from autofactory.scheduler import (
            _linked_items,
            _owner_decision,
            _pr_item_index,
        )
    except Exception:  # pragma: no cover - scheduler is the only caller environment
        _linked_items = None  # type: ignore[assignment]
        _owner_decision = None  # type: ignore[assignment]
        _pr_item_index = None  # type: ignore[assignment]
    items_by_pr: dict[int, list[Item]] = {}
    items_by_branch: dict[str, list[Item]] = {}
    if _pr_item_index is not None:
        items_by_pr, items_by_branch = _pr_item_index(all_items)

    def candidate(number: int, job: Item, job_merge: dict[str, Any]) -> _Candidate | None:
        if merge_mod._active_repair_item(db, job, job_merge, number) is not None:
            return None
        view = _live_view(gh_bin, number, repo_dir)
        if view is None:
            return None
        branch = str(view.get("headRefName") or "")
        head = str(view.get("headRefOid") or "")
        state = str(view.get("state") or "").upper()
        draft = view.get("isDraft")
        if state != "OPEN" or draft is True:
            return None
        if str(view.get("baseRefName") or "") != base:
            return None
        if merge_mod._fork_refusal(view, repo_dir, remote):
            return None
        # A DIRTY/CONFLICTING view is not disqualifying here: the batch rebase
        # runs the ledger resolver first and drops the member only if a real
        # (non-ledger) conflict remains.
        if str(view.get("mergeStateStatus") or "").upper() == "DRAFT":
            return None
        if view.get("autoMergeRequest") is not None:
            return None
        if merge_mod.check_rollup_verdict(view.get("statusCheckRollup"))[0] == "red":
            return None
        # Auto-queued jobs keep the owner-eligibility gate; operator Merge-button
        # jobs are eligible on their own same-origin/same-base safety rules.
        requester = str(job_merge.get("requester") or "policy")
        if requester == "policy" and _owner_decision is not None and _linked_items is not None:
            linked = _linked_items(
                items_by_pr,
                items_by_branch,
                items_by_id,
                number,
                branch,
                str(view.get("body") or ""),
            )
            owner_id, _basis, _detail = _owner_decision(
                linked,
                branch,
                head_sha=head,
                pool=all_items,
                allow_retired_repair=True,
            )
            if not owner_id:
                return None
        if not branch or not head:
            return None
        return _Candidate(
            pr_number=number,
            item_id=job.id,
            item=job,
            merge=dict(job_merge),
            view=view,
            branch=branch,
            orig_head=head,
        )

    leader = candidate(pr_number, item, merge)
    if leader is None:
        return None, [], []
    peers: list[_Candidate] = []
    for other in sorted(all_items, key=lambda row: row.id):
        if other.id == item.id or other.kind is not ItemKind.MERGE_PR:
            continue
        if other.status is not ItemStatus.QUEUED:
            continue
        other_merge = merge_mod._merge_state(other)
        if str(other_merge.get("state") or "queued") != "queued":
            continue
        if (
            other_merge.get("escalated")
            or other_merge.get("conflict_verdict")
            or str(other_merge.get("batch_id") or "")
        ):
            continue
        try:
            number = int(other_merge.get("pr_number") or 0)
        except (TypeError, ValueError):
            number = 0
        if number <= 0:
            continue
        built = candidate(number, other, other_merge)
        if built is not None:
            peers.append(built)
    return leader, peers, all_items


def _clone_batch_tree(
    cfg: FactoryConfig, repo_dir: Path, remote: str, base: str, name: str
) -> Path:
    workspaces = Path(cfg.app.paths.workspaces_dir)
    workspaces.mkdir(parents=True, exist_ok=True)
    tree = workspaces / f"merge-batch-{name}"
    if tree.exists():
        shutil.rmtree(tree)
    merge_mod._run(tree.parent, "clone", "--no-hardlinks", str(repo_dir), str(tree))
    upstream = merge_mod._git_out(repo_dir, "config", "--get", f"remote.{remote}.url")
    if upstream:
        merge_mod._run(tree, "remote", "set-url", remote, upstream)
    merge_mod._run(
        tree,
        "fetch",
        "--no-tags",
        remote,
        f"+refs/heads/{base}:refs/remotes/{remote}/{base}",
    )
    merge_mod._run(tree, "config", "user.name", "autofactory")
    merge_mod._run(tree, "config", "user.email", "autofactory@local")
    return tree


def _fetch_candidate(
    tree: Path, remote: str, candidate: _Candidate
) -> tuple[bool, str]:
    proc = merge_mod._git(
        tree,
        "fetch",
        "--no-tags",
        remote,
        f"+refs/heads/{candidate.branch}:refs/remotes/{remote}/{candidate.branch}",
    )
    if proc.returncode != 0:
        return False, "fetch failed"
    fetched = merge_mod._git_out(
        tree, "rev-parse", f"refs/remotes/{remote}/{candidate.branch}"
    )
    if fetched != candidate.orig_head:
        return False, f"head moved ({candidate.orig_head[:12]} != {fetched[:12]})"
    return True, ""


def _candidate_paths(tree: Path, base_sha: str, candidate: _Candidate) -> list[str]:
    proc = merge_mod._git(tree, "merge-base", base_sha, candidate.orig_head)
    base_commit = proc.stdout.strip() if proc.returncode == 0 else base_sha
    diff = merge_mod._git(
        tree, "diff", "--name-only", base_commit or base_sha, candidate.orig_head
    )
    if diff.returncode != 0:
        return []
    return [line.strip() for line in diff.stdout.splitlines() if line.strip()]


def _rebase_candidate(
    tree: Path,
    remote: str,
    candidate: _Candidate,
    predicted_tip: str,
    repo_dir: Path | None = None,
) -> tuple[bool, str]:
    checkout = merge_mod._git(
        tree,
        "checkout",
        "-B",
        f"batch-{candidate.pr_number}",
        f"refs/remotes/{remote}/{candidate.branch}",
    )
    if checkout.returncode != 0:
        return False, "checkout failed"
    proc = merge_mod._git(tree, "rebase", predicted_tip)
    if proc.returncode != 0:
        ledger = merge_mod._ledger_resolve_rebase(
            tree,
            repo_dir or tree,
            base_ref=predicted_tip,
            head_sha=candidate.orig_head,
            base_sha=predicted_tip,
        )
        if not ledger.get("ok"):
            if ledger.get("kind") == "gate_policy":
                merge_mod._git(tree, "rebase", "--abort")
                return False, (
                    "ledger verification failed: "
                    + str(ledger.get("detail") or "verification failed")[:400]
                )
            paths = list(ledger.get("paths") or []) or merge_mod._conflicted_paths(tree)
            detail = f"conflict: {', '.join(paths) or 'unknown'}"
            merge_mod._git(tree, "rebase", "--abort")
            return False, detail
        rebased = str(ledger.get("head") or "")
    else:
        rebased = merge_mod._git_out(tree, "rev-parse", "HEAD")
    if not rebased or rebased == predicted_tip:
        return False, "no-op rebase"
    candidate.rebased_head = rebased
    candidate.tree_sha = merge_mod._git_out(tree, "rev-parse", "HEAD^{tree}")
    return True, ""


def _bisect_red_prefix(
    db: FactoryDB,
    tree: Path,
    remote: str,
    base: str,
    members: Sequence[_Candidate],
    max_gate_runs: int,
    *,
    pr_number: int,
) -> tuple[int | None, str, int, bool]:
    """Find the first red prefix; ``(culprit_index, detail, runs, interaction)``.

    ``culprit_index`` is None when the budget ran out or the gate was interrupted.
    """
    runs = 1
    if len(members) == 1:
        return 0, "", runs, False

    def test_prefix(index: int) -> tuple[bool | None, str]:
        nonlocal runs
        merge_mod._git(tree, "checkout", "--detach", members[index].rebased_head)
        runs += 1
        ok, detail, _cached = merge_mod.gate_tree(
            db, tree, remote, base, pr_number=pr_number
        )
        return ok, detail

    last_detail = ""
    if runs >= max_gate_runs:
        return None, "gate-run budget exhausted", runs, False
    ok, detail = test_prefix(0)
    if ok is None:
        return None, detail, runs, False
    if ok is False:
        return 0, detail, runs, False
    low, high = 0, len(members) - 1
    while high - low > 1:
        if runs >= max_gate_runs:
            return None, "gate-run budget exhausted", runs, False
        mid = (low + high) // 2
        ok, detail = test_prefix(mid)
        if ok is None:
            return None, detail, runs, False
        if ok:
            low = mid
        else:
            high = mid
            last_detail = detail
    culprit = high
    interaction = False
    if culprit > 0 and runs < max_gate_runs:
        # Distinguish one red PR from a green-PR interaction on the combined tree.
        solo = members[culprit]
        checkout = merge_mod._git(
            tree,
            "checkout",
            "-B",
            f"solo-{solo.pr_number}",
            f"refs/remotes/{remote}/{solo.branch}",
        )
        if checkout.returncode == 0:
            base_tip = merge_mod._git_out(
                tree, "rev-parse", f"refs/remotes/{remote}/{base}"
            )
            proc = merge_mod._git(tree, "rebase", base_tip or members[0].rebased_head)
            if proc.returncode != 0:
                merge_mod._git(tree, "rebase", "--abort")
            else:
                runs += 1
                ok_solo, _solo_detail, _cached = merge_mod.gate_tree(
                    db, tree, remote, base, pr_number=solo.pr_number
                )
                if ok_solo is True:
                    interaction = True
    return culprit, last_detail, runs, interaction


def _prepare_plan(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    pr_number: int,
    *,
    rules: list[dict[str, Any]] | None,
    slug: str,
    gh_bin: str,
    remote: str,
    base: str,
    repo_dir: Path,
    actor: str,
) -> _BatchPlan | merge_mod.MergeOutcome | None:
    policy = _policy(cfg)
    leader, peers, _all_items = _assemble_candidates(
        db, cfg, item, merge, pr_number,
        gh_bin=gh_bin, remote=remote, base=base, repo_dir=repo_dir,
    )
    if leader is None:
        return None
    try:
        snapshot = mq.queue_snapshot(gh_bin, slug, base=base, cwd=repo_dir)
    except mq.PullRequestListError as exc:
        merge_mod._record_step(
            db, item, actor=actor, step="batch", status="skipped",
            detail=f"queue snapshot failed; single-PR path: {exc}"[:800],
        )
        return None
    queued_numbers = set(snapshot.get("queued") or set())
    armed_pending = set(snapshot.get("armed_pending") or set())
    queue_config = merge_mod.queue_config_from_rules(rules)
    for key, value in (snapshot.get("configuration") or {}).items():
        queue_config.setdefault(key, value)
    qmax = int(queue_config.get("maximum_entries_to_merge") or 0)
    if qmax <= 0:
        merge_mod._record_step(
            db, item, actor=actor, step="batch", status="skipped",
            detail="GitHub queue maximumEntriesToMerge unreadable; using single-PR path",
        )
        return None
    if int(policy.batch_size or 0) > 0:
        qmax = min(qmax, int(policy.batch_size))
    depth = _scheduler_depth(cfg)
    free = max(0, depth - len(queued_numbers) - len(armed_pending))
    max_batch = min(qmax, free)
    if max_batch <= 0:
        return merge_mod._defer_merge(
            db, item, actor=actor, wait_s=merge_mod.BATCH_WAIT_POLL_S,
            step="batch", detail="merge queue has no free slots for a batch",
        )
    if pr_number in queued_numbers or leader.view.get("autoMergeRequest") is not None:
        return None
    peers = [
        peer for peer in peers
        if peer.pr_number not in queued_numbers
        and peer.pr_number not in armed_pending
        and peer.view.get("autoMergeRequest") is None
    ]
    if not peers and max_batch <= 1:
        return None

    tree = _clone_batch_tree(cfg, repo_dir, remote, base, str(pr_number))
    rejected: list[dict[str, Any]] = []
    try:
        base_sha = merge_mod._git_out(tree, "rev-parse", f"refs/remotes/{remote}/{base}")
        # The leader must apply cleanly; a conflict is the single-PR path's job
        # (it blocks with the conflicted paths and owns the repair card).
        ok_fetch, why = _fetch_candidate(tree, remote, leader)
        if not ok_fetch:
            merge_mod._record_step(
                db, item, actor=actor, step="batch", status="skipped",
                detail=f"batch leader fetch/head guard: {why}; single-PR path",
            )
            return None
        leader.paths = _candidate_paths(tree, base_sha, leader)
        ok_rebase, why = _rebase_candidate(tree, remote, leader, base_sha, repo_dir)
        if not ok_rebase:
            merge_mod._record_step(
                db, item, actor=actor, step="batch", status="skipped",
                detail=f"leader rebase onto main failed ({why}); single-PR path",
            )
            return None
        members: list[_Candidate] = [leader]
        chosen_paths = set(leader.paths)
        predicted_tip = leader.rebased_head
        remaining = list(peers)
        while remaining and len(members) < max_batch:
            remaining.sort(
                key=lambda cand: (
                    len(set(_candidate_paths(tree, base_sha, cand)) & chosen_paths),
                    cand.pr_number,
                )
            )
            cand = remaining.pop(0)
            ok_fetch, why = _fetch_candidate(tree, remote, cand)
            if not ok_fetch:
                rejected.append({"pr_number": cand.pr_number, "reason": why})
                continue
            cand.paths = _candidate_paths(tree, base_sha, cand)
            ok_rebase, why = _rebase_candidate(tree, remote, cand, predicted_tip, repo_dir)
            if not ok_rebase:
                rejected.append({"pr_number": cand.pr_number, "reason": why})
                continue
            members.append(cand)
            chosen_paths.update(cand.paths)
            predicted_tip = cand.rebased_head
        # The leader was added first; sorting remaining by overlap can prefer a
        # disjoint peer before another; members order remains deterministic.
        final_tip = members[-1].rebased_head
        merge_mod._git(tree, "checkout", "--detach", final_tip)
        tree_sha = merge_mod._git_out(tree, "rev-parse", "HEAD^{tree}")
        gate_ok, gate_detail, _cached = merge_mod.gate_tree(
            db, tree, remote, base, pr_number=pr_number
        )
        if gate_ok is None:
            return merge_mod._defer_merge(
                db, item, actor=actor, wait_s=merge_mod.MERGE_ROUND_BACKOFF_S,
                step="batch", detail=gate_detail[:merge_mod.OUTPUT_EXCERPT] or "local gate interrupted",
            )
        if gate_ok is False:
            culprit_idx, culprit_detail, _runs, interaction = _bisect_red_prefix(
                db,
                tree,
                remote,
                base,
                members,
                int(policy.max_gate_runs or 4),
                pr_number=pr_number,
            )
            if culprit_idx is None:
                return merge_mod._defer_merge(
                    db, item, actor=actor, wait_s=merge_mod.MERGE_ROUND_BACKOFF_S,
                    step="batch",
                    detail=f"combined gate red; bisect incomplete: {culprit_detail or gate_detail}"[:1000],
                )
            culprit = members[culprit_idx]
            if interaction:
                interaction_id = (
                    "batch-int-"
                    + hashlib.sha1(
                        f"{base_sha}:{','.join(str(m.pr_number) for m in members)}".encode(
                            "utf-8"
                        )
                    ).hexdigest()[:12]
                )
                case_id = _open_interaction_case(
                    db,
                    cfg,
                    item,
                    batch_id=interaction_id,
                    members=members,
                    detail=culprit_detail or gate_detail,
                    actor=actor,
                )
                _emit_batch_event(
                    db,
                    interaction_id,
                    "aborted",
                    {
                        "batch_id": interaction_id,
                        "leader_item_id": item.id,
                        "base_sha": base_sha,
                        "tree_sha": tree_sha,
                        "state": "aborted",
                        "reason": "combined gate red with no single red PR",
                        "detail": (culprit_detail or gate_detail)[:2000],
                        "resolver_case": case_id,
                        "members": [
                            {"pr_number": member.pr_number, "position": pos + 1}
                            for pos, member in enumerate(members)
                        ],
                    },
                    actor=actor,
                )
                refreshed = merge_mod._persist_merge(
                    db,
                    item,
                    {
                        **merge,
                        "state": "queued",
                        "batch_cooldown_until": time.time() + 3600.0,
                    },
                    actor=actor,
                )
                return merge_mod._defer_merge(
                    db,
                    refreshed,
                    actor=actor,
                    wait_s=merge_mod.QUEUE_RETRY_BACKOFF_S,
                    step="batch",
                    detail=(
                        f"combined gate red while PR #{culprit.pr_number} is green alone; "
                        f"interaction failure aborted the batch"
                        + (f"; resolver case {case_id}" if case_id else "")
                    )[:1000],
                )
            reason = (
                f"local gate is red: "
                f"{(culprit_detail or gate_detail).splitlines()[0] if (culprit_detail or gate_detail) else 'failed'}"
            )[:1000]
            repair_batch = merge_mod._repair_batch_policy(cfg)
            if culprit.item_id == item.id:
                return merge_mod._block(
                    db,
                    item,
                    merge,
                    reason,
                    actor=actor,
                    step="local_gate",
                    fix_title=f"Fix the local gate on PR #{culprit.pr_number}",
                    fix_output=culprit_detail or gate_detail,
                    batch=repair_batch,
                )
            fix_id = merge_mod.ensure_merge_fix_item(
                db,
                culprit.item,
                culprit.merge,
                title=f"Fix the local gate on PR #{culprit.pr_number}",
                paths=culprit.paths,
                output=culprit_detail or gate_detail,
                actor=actor,
                reason=reason,
                batch=repair_batch,
            )
            culprit_job = db.get_item(culprit.item_id) or culprit.item
            _block_peer(
                db, culprit_job, culprit.merge, reason,
                fix_item_id=fix_id, actor=actor,
            )
            members = members[:culprit_idx]
            if not members:
                return merge_mod._defer_merge(
                    db, item, actor=actor, wait_s=merge_mod.BATCH_WAIT_POLL_S,
                    step="batch", detail=reason,
                )
            # The prefix was proven green by the bisect; re-check the kept tip.
            merge_mod._git(tree, "checkout", "--detach", members[-1].rebased_head)
            keep_ok, keep_detail, _cached = merge_mod.gate_tree(
                db, tree, remote, base, pr_number=members[0].pr_number
            )
            if keep_ok is not True:
                return merge_mod._defer_merge(
                    db, item, actor=actor, wait_s=merge_mod.MERGE_ROUND_BACKOFF_S,
                    step="batch", detail=f"kept prefix gate not green: {keep_detail}"[:1000],
                )
            gate_detail = keep_detail
            final_tip = members[-1].rebased_head
            tree_sha = merge_mod._git_out(tree, "rev-parse", "HEAD^{tree}")
        batch_id = (
            "batch-"
            + hashlib.sha1(
                f"{base_sha}:{','.join(str(member.pr_number) for member in members)}".encode(
                    "utf-8"
                )
            ).hexdigest()[:12]
        )
        # Predict once more before pushing: main must still be M0.
        if merge_mod._remote_branch_sha(repo_dir, remote, base) != base_sha:
            return merge_mod._defer_merge(
                db, item, actor=actor, wait_s=merge_mod.BATCH_WAIT_POLL_S,
                step="batch", detail="base moved during batch gate; not pushing",
            )
        retained, retain_detail = _retain_original_heads(
            tree, repo_dir, batch_id, members
        )
        if not retained:
            return merge_mod._defer_merge(
                db,
                item,
                actor=actor,
                wait_s=merge_mod.BATCH_WAIT_POLL_S,
                step="batch",
                detail=f"batch {batch_id}: {retain_detail}; not pushing"[:1000],
            )

        def _fail_pushes(
            failure: str, pushed: list[_Candidate]
        ) -> merge_mod.MergeOutcome:
            restored, restore_errors = _restore_branch_heads(
                repo_dir,
                remote,
                batch_id,
                [
                    _member_payload(member, pos)
                    for pos, member in enumerate(pushed, start=1)
                ],
            )
            _drop_retention_refs(
                repo_dir,
                batch_id,
                [member.pr_number for member in members[len(pushed):]],
            )
            if restore_errors:
                failure += "; branch restore failed: " + "; ".join(restore_errors)
            return merge_mod._defer_merge(
                db,
                item,
                actor=actor,
                wait_s=merge_mod.BATCH_WAIT_POLL_S,
                step="batch",
                detail=failure[:1000],
            )

        pushed: list[_Candidate] = []
        for member in members:
            try:
                proc = merge_mod._git(
                    tree,
                    "push",
                    f"--force-with-lease=refs/heads/{member.branch}:{member.orig_head}",
                    remote,
                    f"{member.rebased_head}:refs/heads/{member.branch}",
                )
            except merge_mod.MergeError as exc:
                return _fail_pushes(
                    f"batch push failed for PR #{member.pr_number}: {exc}",
                    pushed,
                )
            if proc.returncode != 0:
                return _fail_pushes(
                    f"batch push failed for PR #{member.pr_number}: "
                    f"{merge_mod._excerpt(proc)[:500]}",
                    pushed,
                )
            pushed.append(member)
        plan = _BatchPlan(
            batch_id=batch_id,
            leader_item_id=item.id,
            members=members,
            base_sha=base_sha,
            tree_sha=tree_sha,
            tree=tree,
            repo_dir=repo_dir,
            gh_bin=gh_bin,
            remote=remote,
            base=base,
            slug=slug,
            max_batch=max_batch,
            free_slots=free,
            rejected=rejected,
            gate_detail=gate_detail,
            holder=f"merge:{item.id}",
            actor=actor,
        )
        for position, member in enumerate(members, start=1):
            job = db.get_item(member.item_id) or member.item
            current = merge_mod._merge_state(job)
            batched = {
                **current,
                "state": "batched",
                "batch_id": batch_id,
                "batch_position": position,
                "batch_base": base_sha,
                "batch_tip": members[-1].rebased_head,
                "batch_head": member.rebased_head,
                "batch_orig_head": member.orig_head,
                "batch_branch": member.branch,
                "batch_leader": item.id,
                "batch_role": "leader" if position == 1 else "member",
                "batch_created_at": time.time(),
            }
            updated = merge_mod._persist_merge(db, job, batched, actor=actor)
            member.item = updated
            member.merge = batched
        payload = {
            "batch_id": batch_id,
            "leader_item_id": item.id,
            "base_sha": base_sha,
            "tree_sha": tree_sha,
            "max_batch": max_batch,
            "free_slots": free,
            "members": [
                {
                    **_member_payload(member, pos),
                    "tree_sha": member.tree_sha,
                }
                for pos, member in enumerate(members, start=1)
            ],
            "rejected": rejected,
            "gate": gate_detail[:2000],
        }
        _emit_batch_event(db, batch_id, "planned", payload, actor=actor)
        _emit_batch_event(
            db,
            batch_id,
            "prepared",
            {**payload, "state": "prepared"},
            actor=actor,
        )
        merge_mod._record_step(
            db, db.get_item(item.id) or item, actor=actor, step="batch",
            status="prepared",
            detail=(
                f"batch {batch_id}: {len(members)} PR(s) rebased onto predicted "
                f"main {base_sha[:12]}, combined gate green"
            ),
        )
        return plan
    finally:
        # The throwaway clone is removed after enqueue/abort; callers own cleanup.
        pass


def _wait_batch_checks(
    db: FactoryDB, plan: _BatchPlan, *, actor: str
) -> merge_mod.MergeOutcome | None:
    for member in plan.members:
        status, detail, _urls = merge_mod._wait_for_checks(
            plan.gh_bin,
            member.pr_number,
            member.rebased_head,
            plan.repo_dir,
        )
        if status != "green":
            reason = (
                f"batch {plan.batch_id} checks {status} on PR #{member.pr_number}: "
                f"{detail}"
            )[:1000]
            return _abort_batch(
                db, plan, reason, actor=actor, detail=str(detail)
            )
    return None


def _enqueue_batch(
    db: FactoryDB, cfg: FactoryConfig, plan: _BatchPlan, *, actor: str
) -> merge_mod.MergeOutcome:
    base_now = merge_mod._remote_branch_sha(plan.repo_dir, plan.remote, plan.base)
    if base_now != plan.base_sha:
        return _abort_batch(
            db, plan, "base moved after checks; batch not enqueued", actor=actor
        )
    try:
        rules_now = merge_mod._gh_rules(
            plan.gh_bin, plan.slug, plan.base, plan.repo_dir
        )
    except merge_mod.MergeError as exc:
        return _abort_batch(
            db, plan, f"base rules unreadable before enqueue: {exc}", actor=actor
        )
    if merge_mod._arm_mode(rules_now) != "queue":
        return _abort_batch(
            db, plan, "base no longer requires the merge queue; batch not enqueued", actor=actor
        )
    for member in plan.members:
        view = _live_view(plan.gh_bin, member.pr_number, plan.repo_dir)
        if (
            view is None
            or str(view.get("state") or "").upper() != "OPEN"
            or str(view.get("headRefOid") or "") != member.rebased_head
        ):
            return _abort_batch(
                db,
                plan,
                f"PR #{member.pr_number} moved or closed before enqueue",
                actor=actor,
            )
    try:
        snapshot = mq.queue_snapshot(
            plan.gh_bin, plan.slug, base=plan.base, cwd=plan.repo_dir
        )
    except mq.PullRequestListError as exc:
        return _abort_batch(
            db, plan, f"queue snapshot failed before enqueue: {exc}", actor=actor
        )
    free = max(
        0,
        _scheduler_depth(cfg)
        - len(snapshot.get("queued") or set())
        - len(snapshot.get("armed_pending") or set()),
    )
    if free < len(plan.members):
        return _abort_batch(
            db,
            plan,
            f"merge queue has only {free} free slot(s) for {len(plan.members)} batch member(s)",
            actor=actor,
        )
    wait_fields, wait_info = merge_mod._queue_wait_fields(
        cfg, plan.gh_bin, plan.slug, plan.repo_dir
    )
    now = time.time()
    enqueued: list[_Candidate] = []
    failure = ""
    for position, member in enumerate(plan.members, start=1):
        proc = subprocess.run(
            [
                plan.gh_bin,
                "pr",
                "merge",
                str(member.pr_number),
                "--merge",
                "--auto",
                "--match-head-commit",
                member.rebased_head,
            ],
            cwd=str(plan.repo_dir),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if proc.returncode != 0:
            failure = (
                f"PR #{member.pr_number} enqueue refused (rc={proc.returncode}): "
                f"{merge_mod._excerpt(proc)[:400]}"
            )
            break
        job = db.get_item(member.item_id) or member.item
        current = merge_mod._merge_state(job)
        armed = {
            **current,
            "state": "armed",
            "mode": "queue",
            "owner": "github",
            "armed_head": member.rebased_head,
            "armed_at": now,
            "queue_state": "armed",
            "queue_entered_head": "",
            "batch_id": plan.batch_id,
            "batch_position": position,
            "batch_role": "leader" if position == 1 else "member",
            **wait_fields,
            "queue_deadline_at": now + float(wait_info["budget"]),
        }
        updated = merge_mod._persist_merge(db, job, armed, actor=actor)
        member.item = updated
        member.merge = armed
        mq.emit_queue_event(
            db,
            member.pr_number,
            "pr.merge_queue_enqueued",
            {
                "pr_number": member.pr_number,
                "head_sha": member.rebased_head,
                "mode": "queue",
                "batch_id": plan.batch_id,
                "position": position,
                "source": "merge_batch",
            },
            actor=actor,
        )
        merge_mod._record_step(
            db, updated, actor=actor, step="armed", status="ok",
            detail=(
                f"batch {plan.batch_id} position {position}: merge queue owns "
                f"{member.rebased_head[:12]}"
            ),
        )
        enqueued.append(member)
    suffix = plan.members[len(enqueued):]
    restored_suffix: list[int] = []
    suffix_errors: list[str] = []
    if suffix:
        restored_suffix, suffix_errors = _restore_branch_heads(
            plan.repo_dir,
            plan.remote,
            plan.batch_id,
            [
                _member_payload(member, len(enqueued) + offset)
                for offset, member in enumerate(suffix, start=1)
            ],
        )
    for member in suffix:
        job = db.get_item(member.item_id) or member.item
        current = merge_mod._merge_state(job)
        merge_mod._persist_merge(db, job, _clear_batch_spec(current), actor=actor)
    failure_text = failure
    if suffix_errors:
        failure_text += "; branch restore failed: " + "; ".join(suffix_errors)
    enqueued_numbers = [member.pr_number for member in enqueued]
    _emit_batch_event(
        db,
        plan.batch_id,
        "enqueued" if not failure else "aborted",
        {
            "batch_id": plan.batch_id,
            "leader_item_id": plan.leader_item_id,
            "base_sha": plan.base_sha,
            "tree_sha": plan.tree_sha,
            "state": "enqueued" if not failure else "aborted",
            "enqueued": enqueued_numbers,
            "failed_pr": plan.members[len(enqueued)].pr_number if failure and len(enqueued) < len(plan.members) else 0,
            "reason": failure,
            "restored_branches": restored_suffix,
            "branch_restore_errors": suffix_errors,
            "members": [
                _member_payload(member, pos)
                for pos, member in enumerate(plan.members, start=1)
            ],
        },
        actor=actor,
    )
    leader = db.get_item(plan.leader_item_id) or plan.members[0].item
    leader_merge = merge_mod._merge_state(leader)
    if str(leader_merge.get("state") or "") == "armed":
        detail = (
            f"batch {plan.batch_id} enqueued {len(enqueued)} PR(s)"
            + (f"; {failure_text}" if failure_text else "")
        )
        return merge_mod._defer_armed_poll(db, leader, actor=actor, detail=detail[:1000])
    if failure:
        merge_mod._record_step(
            db, leader, actor=actor, step="batch", status="aborted", detail=failure_text[:2000]
        )
    return merge_mod._defer_merge(
        db,
        leader,
        actor=actor,
        wait_s=merge_mod.BATCH_WAIT_POLL_S,
        step="batch",
        detail=(failure_text or f"batch {plan.batch_id} enqueue deferred")[:2000],
    )


def _plan_and_run(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    pr_number: int,
    *,
    rules: list[dict[str, Any]] | None,
    slug: str,
    actor: str,
) -> merge_mod.MergeOutcome | None:
    gh_bin, remote, base, repo_dir = _gh_settings(cfg)
    holder = f"merge:{item.id}"
    heartbeat = _acquire_lock(db, holder, actor=actor)
    if heartbeat is None:
        # A batch leader already holds the lock; defer without touching the spec.
        return _deferred(
            item, f"merge queue busy: {db.merge_lock_holder() or 'another merge'} owns it"
        )
    plan: _BatchPlan | merge_mod.MergeOutcome | None
    try:
        plan = _prepare_plan(
            db,
            cfg,
            item,
            merge,
            pr_number,
            rules=rules,
            slug=slug,
            gh_bin=gh_bin,
            remote=remote,
            base=base,
            repo_dir=repo_dir,
            actor=actor,
        )
    except merge_mod.MergeError as exc:
        plan = merge_mod._defer_merge(
            db, item, actor=actor, wait_s=merge_mod.MERGE_LOCK_RETRY_S,
            step="batch", detail=f"batch preparation failed: {exc}"[:1000],
        )
    finally:
        _release_lock(db, heartbeat, holder, actor=actor)
    if plan is None or isinstance(plan, merge_mod.MergeOutcome):
        # Cleanup an abandoned clone only when no plan was returned.
        try:
            shutil.rmtree(
                Path(cfg.app.paths.workspaces_dir) / f"merge-batch-{pr_number}",
                ignore_errors=True,
            )
        except Exception:  # noqa: BLE001
            pass
        return plan
    try:
        # Combined required checks run without the merge lock held.
        checks_failed = _wait_batch_checks(db, plan, actor=actor)
        if checks_failed is not None:
            return checks_failed
        heartbeat = _acquire_lock(
            db, holder, actor=actor, wait_s=merge_mod.MERGE_ADMIT_LOCK_WAIT_S
        )
        if heartbeat is None:
            return _abort_batch(
                db, plan, "merge lock busy before batch enqueue", actor=actor
            )
        try:
            return _enqueue_batch(db, cfg, plan, actor=actor)
        finally:
            _release_lock(db, heartbeat, holder, actor=actor)
    finally:
        shutil.rmtree(plan.tree, ignore_errors=True)


def handle_merge_job(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    pr_number: int,
    actor: str,
) -> merge_mod.MergeOutcome | None:
    """Entry point from ``run_merge_stage``: batch, wait on a batch, or None."""
    policy = merge_mod._merge_batch_policy(cfg)
    if policy is None or not policy.enabled:
        return None
    state = str(merge.get("state") or "")
    if state == "batched":
        return _wait_batched(db, cfg, item, merge, actor=actor)
    if state != "queued":
        return None
    cooldown = float(merge.get("batch_cooldown_until") or 0.0)
    if cooldown and time.time() < cooldown:
        return None
    gh_bin, remote, base, repo_dir = _gh_settings(cfg)
    slug = merge_mod._pr_slug(str(merge.get("pr_url") or item.pr_url or ""))
    if not slug:
        return None
    try:
        rules = merge_mod._gh_rules(gh_bin, slug, base, repo_dir)
    except merge_mod.MergeError as exc:
        merge_mod._record_step(
            db, item, actor=actor, step="batch", status="skipped",
            detail=f"base rules probe failed; single-PR path: {exc}"[:800],
        )
        return None
    if merge_mod._arm_mode(rules) != "queue":
        return None
    return _plan_and_run(
        db, cfg, item, merge, pr_number,
        rules=rules, slug=slug, actor=actor,
    )


def _wait_batched(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: dict[str, Any],
    *,
    actor: str,
) -> merge_mod.MergeOutcome:
    batch_id = str(merge.get("batch_id") or "")
    states = merge_batch_states(db, batch_id)
    record = states.get(batch_id) or {}
    state = str(record.get("state") or "")
    last_at = float(record.get("at") or 0.0)
    now = time.time()
    if state in {"aborted", "completed", "ejected"} or not record or (
        last_at and now - last_at > merge_mod.BATCH_LEASE_S
    ):
        restore_note = ""
        if state != "completed":
            entries = (
                record.get("members")
                if isinstance(record.get("members"), list)
                else []
            )
            entry = next(
                (
                    member
                    for member in entries
                    if isinstance(member, dict)
                    and str(member.get("item_id") or "") == item.id
                ),
                None,
            )
            if entry is None:
                entry = {
                    "pr_number": int(merge.get("pr_number") or 0),
                    "branch": str(
                        getattr(item, "pr_branch", "")
                        or merge.get("batch_branch")
                        or ""
                    ),
                    "orig_head": str(merge.get("batch_orig_head") or ""),
                    "rebased_head": str(
                        merge.get("batch_head") or merge.get("armed_head") or ""
                    ),
                }
            _gh_bin, remote, _base, repo_dir = _gh_settings(cfg)
            _restored, restore_errors = _restore_branch_heads(
                repo_dir, remote, batch_id, [entry]
            )
            if restore_errors:
                restore_note = "; branch restore failed: " + "; ".join(restore_errors)
        cleaned = _clear_batch_spec(merge)
        fresh = merge_mod._persist_merge(db, item, cleaned, actor=actor)
        merge_mod._record_step(
            db, fresh, actor=actor, step="batch", status="replanned",
            detail=(
                f"batch {batch_id} {state or 'expired'}; clearing membership "
                f"and re-planning{restore_note}"
            )[:2000],
        )
        return merge_mod._defer_merge(
            db,
            fresh,
            actor=actor,
            wait_s=merge_mod.BATCH_WAIT_POLL_S,
            step="batch",
            detail=f"batch {batch_id} {state or 'expired'}; re-planning{restore_note}"[:2000],
        )
    return _deferred(
        item,
        f"batch {batch_id} {state or 'planned'}; waiting for the batch leader",
    )


def note_member_ejection(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    merge: Mapping[str, Any],
    *,
    evidence: Mapping[str, Any],
    actor: str,
) -> None:
    """Cancel queued later batch members, restore branches, record ejection."""
    batch_id = str(merge.get("batch_id") or "")
    if not batch_id:
        return
    states = merge_batch_states(db, batch_id)
    record = states.get(batch_id) or {}
    members = record.get("members") if isinstance(record.get("members"), list) else []
    position = int(merge.get("batch_position") or 0)
    current_pr = int(merge.get("pr_number") or 0)
    gh_bin, remote, base, repo_dir = _gh_settings(cfg)
    slug = merge_mod._pr_slug(str(merge.get("pr_url") or item.pr_url or ""))
    current_raw = next(
        (
            member
            for member in members
            if isinstance(member, dict)
            and (
                (position and int(member.get("position") or 0) == position)
                or (current_pr and int(member.get("pr_number") or 0) == current_pr)
                or str(member.get("item_id") or "") == item.id
            )
        ),
        {},
    )
    restore_entries: list[dict[str, Any]] = [
        {
            "pr_number": int(current_raw.get("pr_number") or current_pr or 0),
            "branch": str(
                current_raw.get("branch")
                or getattr(item, "pr_branch", "")
                or merge.get("batch_branch")
                or ""
            ),
            "orig_head": str(
                current_raw.get("orig_head") or merge.get("batch_orig_head") or ""
            ),
            "rebased_head": str(
                current_raw.get("rebased_head")
                or merge.get("batch_head")
                or merge.get("armed_head")
                or ""
            ),
        }
    ]
    for member in members:
        try:
            member_pos = int(member.get("position") or 0)
            number = int(member.get("pr_number") or 0)
        except (TypeError, ValueError):
            continue
        if member_pos <= position or number <= 0:
            continue
        job = db.get_item(str(member.get("item_id") or ""))
        if job is None:
            continue
        current = merge_mod._merge_state(job)
        state = str(current.get("state") or "")
        if state not in {"armed", "batched"} or job.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }:
            continue
        restore_entries.append(
            {
                "pr_number": number,
                "branch": str(
                    member.get("branch")
                    or getattr(job, "pr_branch", "")
                    or current.get("batch_branch")
                    or ""
                ),
                "orig_head": str(
                    member.get("orig_head") or current.get("batch_orig_head") or ""
                ),
                "rebased_head": str(
                    member.get("rebased_head")
                    or current.get("batch_head")
                    or current.get("armed_head")
                    or ""
                ),
            }
        )
        if state == "armed" and slug:
            try:
                probe = mq.probe_pr_queue(
                    gh_bin, slug, number, cwd=repo_dir, base=base
                )
            except mq.PullRequestListError:
                probe = {}
            if probe.get("in_queue") or probe.get("auto_merge"):
                merge_mod._stop_arm(
                    {**current, "queue_pr_id": str(probe.get("pr_id") or "")},
                    gh_bin=gh_bin,
                    repo_dir=repo_dir,
                    dequeue=True,
                )
        merge_mod._persist_merge(db, job, _clear_batch_spec(current), actor=actor)
        merge_mod._record_step(
            db, job, actor=actor, step="batch", status="suffix_cancelled",
            detail=(
                f"batch {batch_id} member PR #{current_pr} ejected; "
                "clearing this member for re-planning"
            ),
        )
    restored, restore_errors = _restore_branch_heads(
        repo_dir, remote, batch_id, restore_entries
    )
    if restore_errors:
        merge_mod._record_step(
            db,
            item,
            actor=actor,
            step="batch",
            status="restore_failed",
            detail=("; ".join(restore_errors))[:2000],
        )
    _emit_batch_event(
        db,
        batch_id,
        "ejected",
        {
            "batch_id": batch_id,
            "state": "ejected",
            "ejected_pr": current_pr,
            "position": position,
            "class": str(evidence.get("class") or ""),
            "reason": str(evidence.get("reason") or ""),
            "restored_branches": restored,
            "branch_restore_errors": restore_errors,
        },
        actor=actor,
    )


def note_member_merged(
    db: FactoryDB,
    item: Item,
    merge: Mapping[str, Any],
    *,
    actor: str,
    repo_dir: Path | None = None,
) -> None:
    """Append ``completed`` once every batch member is merged."""
    batch_id = str(merge.get("batch_id") or "")
    if not batch_id:
        return
    if repo_dir is not None:
        _drop_retention_refs(
            Path(repo_dir), batch_id, [int(merge.get("pr_number") or 0)]
        )
    states = merge_batch_states(db, batch_id)
    record = states.get(batch_id) or {}
    if str(record.get("state") or "") == "completed":
        return
    members = record.get("members") if isinstance(record.get("members"), list) else []
    if not members:
        return
    for member in members:
        job = db.get_item(str(member.get("item_id") or ""))
        if job is None:
            return
        if str(merge_mod._merge_state(job).get("state") or "") != "merged":
            return
    _emit_batch_event(
        db,
        batch_id,
        "completed",
        {
            "batch_id": batch_id,
            "state": "completed",
            "leader_item_id": record.get("leader_item_id") or "",
            "members": members,
        },
        actor=actor,
    )

"""Pull-based priority-weighted scheduler and deterministic gate enforcer.

Implements the owner's scheduling policy:
1. Priority-model tier ascending (lower ``priority_tier`` runs first).
2. Unblocking weight ascending: ``weight = estimate_h - sum(estimate_h of
   transitively blocked non-terminal items)``.
3. Dynamic pull-based placement from one unified queue — a free slot pulls the
   next eligible item whose ``node_cost`` fits available unfenced/unleased nodes,
   eliminating static-slice node stranding.
4. Fair queue order: within a tier and weight, the item that entered ``queued``
   earliest runs first (``updated_at``), so an item that loops through stages and
   re-queues cannot keep jumping ahead of an item that has waited longer.
5. Support turns run under the single track-level support cap (a flat pool),
   with no overflow reservation to reason about: one support lever only.
6. Merge jobs and their repair cards are mechanical lanes of their own: the
   merge job is a serialized slot exempt from every cap; a merge-repair card
   (the merge code's maintenance item carrying ``spec.merge_fix``) runs under
   ``merge_repair`` (default 1), exempt from the support track and stage caps
   but subject to the overall cap, ordered after merges and before production.
7. Strict gate enforcement: items with any ``pending`` or ``deferred`` gate are
   never scheduled.
8. Unhandled exception catch-all: any unexpected exception pauses the item cleanly
   and opens an ``unknown_exception`` gate with full diagnostic context.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import subprocess
import time
import traceback
from typing import Any, Callable, Mapping, Sequence

from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.autonomy import (
    PR_MERGE_SWITCH,
    AutonomyStore,
    resolve_owner_gates,
)
from autofactory.leases import LeaseManager
from autofactory.limits import MAX_LIMIT, LimitsStore, SchedulerLimits
from autofactory.pipeline.merge import check_rollup_verdict, ensure_merge_fix_item
from autofactory.models import (
    SUPPORT_DISPATCH_STAGES,
    ConflictError,
    GateStatus,
    GateType,
    Item,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
    utc_now_iso,
)

LOGGER = logging.getLogger(__name__)

# The merge lane is its own slot: it never consumes the support track or a
# support stage cap, because a mechanical merge is not agent work. The cap is
# ``scheduler.merge_lane_cap`` (default 1, today's serial queue); the merge's CI
# wait holds no lock, so a cap of 2 overlaps the waits, while prepare and admit
# stay serialized by the DB merge lock.
MERGE_LANE_CAP_DEFAULT = 1
# An auto-queued merge job only exists while the operator has pr_merge on. The
# same fail-closed rules the merge worker applies to a repair card decide
# whether a repair still owns the PR's branch (pipeline/merge.py
# ``_active_repair_item``): a card parked in a working stage, or queued/running
# anywhere, may still push to that branch.
_REPAIR_ACTIVE_STAGES = frozenset(
    {Stage.BACKLOG, Stage.RESEARCHING, Stage.AUTHORING, Stage.VERIFYING}
)
_REPAIR_ACTIVE_STATUSES = frozenset({ItemStatus.QUEUED, ItemStatus.RUNNING})
# Merge jobs that will dispatch: the lane slots an auto-queue may fill. A
# blocked/parked job holds no slot, but its PR is never queued again either.
_LANE_STATUSES = frozenset(
    {ItemStatus.QUEUED, ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING}
)
_MERGE_JOB_WAITING_STATUSES = frozenset(
    {
        ItemStatus.BLOCKED,
        ItemStatus.AWAITING_APPROVAL,
        ItemStatus.PARKED,
    }
)
# Fields the auto-queue reads from ``gh pr list``; ``gh pr list --json`` always
# emits all of them, so a missing one means the tool changed shape (skip).
_PR_LIST_FIELDS = "number,state,isDraft,headRefName,url,headRefOid,baseRefName,mergeable,statusCheckRollup"


class PullRequestListError(RuntimeError):
    """The live open-PR listing could not be read; the pass skips, never guesses."""


def list_open_pull_requests(
    *, gh_bin: str = "", repo_dir: Path | None = None
) -> list[dict[str, Any]]:
    """Every open PR the repo reports, via one bounded ``gh pr list`` call."""
    gh = gh_bin or os.environ.get("AUTOFACTORY_GH_BIN", "gh")
    argv = [
        gh,
        "pr",
        "list",
        "--state",
        "open",
        "--json",
        _PR_LIST_FIELDS,
        "--limit",
        "200",
    ]
    try:
        proc = subprocess.run(
            argv,
            cwd=str(repo_dir) if repo_dir is not None else None,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PullRequestListError(f"gh pr list could not run: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:300]
        raise PullRequestListError(f"gh pr list failed (rc={proc.returncode}): {detail}")
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        raise PullRequestListError(f"gh pr list returned non-JSON output: {exc}") from exc
    if not isinstance(data, list):
        raise PullRequestListError("gh pr list returned a non-list document")
    return [row for row in data if isinstance(row, dict)]


def _pull_number(url: str) -> int | None:
    tail = str(url or "").rstrip("/").rsplit("/", 1)[-1]
    try:
        number = int(tail)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _repair_owns_branch(item: Item) -> bool:
    """A repair card that may still push to the PR's branch."""
    if not is_merge_repair(item):
        return False
    if item.stage in _REPAIR_ACTIVE_STAGES or item.status in _REPAIR_ACTIVE_STATUSES:
        return True
    return False


def _owner_decision(
    candidates: list[Item], branch: str
) -> tuple[str, str, dict[str, Any]]:
    """The merge owner for one PR: ``(owner_id, basis, detail)`` or a skip reason.

    Fail-closed: an active repair card, an active/retired-for-other-reasons
    owning item, or no recorded owner all return ``""`` plus the skip reason.
    Shared by the queue pass and the blocked-job retry pass so the two can never
    disagree about who owns a PR.
    """
    repairs = [item for item in candidates if is_merge_repair(item)]
    active = next((item for item in repairs if _repair_owns_branch(item)), None)
    if active is not None:
        return "", "repair_active", {
            "fix_item_id": active.id,
            "stage": active.stage.value,
            "status": active.status.value,
        }
    owner = next((item for item in candidates if not is_merge_repair(item)), None)
    if owner is None:
        done_fix = next(
            (
                item
                for item in repairs
                if item.status is ItemStatus.DONE and item.pr_branch == branch
            ),
            None,
        )
        if done_fix is None:
            return "", "owning_item_unknown", {}
        return done_fix.id, "merge_fix", {}
    if owner.status is ItemStatus.DONE:
        return owner.id, "item_done", {}
    if owner.status is ItemStatus.RETIRED:
        # Only the inclusion stage's own retirement PR lands a retirement;
        # an item retired for any other reason (an abandoned turn, a spend
        # escalation) must not auto-merge what its branch still carries.
        owner_spec = owner.spec if isinstance(owner.spec, dict) else {}
        pr_title = str(owner_spec.get("pr_title") or "")
        if owner.pr_branch == branch and pr_title.startswith("Retire "):
            return owner.id, "item_retired", {}
        return "", "owning_item_retired", {"item_id": owner.id}
    return "", "owning_item_active", {
        "item_id": owner.id,
        "stage": owner.stage.value,
        "status": owner.status.value,
    }


def _item_status_event_ts(db: FactoryDB, item_id: str, status: str) -> str:
    """The newest ``item.transitioned`` timestamp into ``status``, or ``""``."""
    stamp = ""
    for event in db.list_recent_events(
        entity_type="item",
        entity_id=item_id,
        event_type="item.transitioned",
        limit=200,
    ):
        if str(event.payload.get("to_status") or "") == status:
            stamp = event.ts
    return stamp


def _repair_worthy(reason: str) -> bool:
    """A red gate/CI/conflict block can be repaired by an agent; tooling cannot."""
    text = reason.lower()
    return any(word in text for word in ("ci", "check", "gate", "conflict"))


def _skip_event(
    db: FactoryDB, number: int, reason: str, *, actor: str, detail: dict[str, Any]
) -> None:
    """Record one deduplicated skip per PR and reason; a waiting PR must not flood."""
    existing = db.list_recent_events(
        entity_type="pr",
        entity_id=str(number),
        event_type="pr.auto_merge_skipped",
        limit=200,
    )
    if any(str(event.payload.get("reason") or "") == reason for event in existing):
        return
    db.append_event(
        "pr",
        str(number),
        "pr.auto_merge_skipped",
        actor=actor,
        payload={"pr_number": number, "reason": reason, **detail},
    )


def auto_queue_merge_jobs(
    db: FactoryDB,
    *,
    views: Sequence[Mapping[str, Any]],
    lane_cap: int,
    actor: str = "policy",
) -> dict[str, Any]:
    """Queue merge jobs for eligible factory PRs through ``request_pr_merge``.

    The board's Merge button is the same call; this pass only decides whose
    button to press. Fail-closed: a PR whose branch, draft state, live state,
    owner or repair state cannot be established is skipped with one
    deduplicated ``pr.auto_merge_skipped`` event, never guessed. At most the
    lane's free slots are queued; a PR that already has a merge job (any
    non-terminal state) is never queued twice.
    """
    report: dict[str, Any] = {"queued": [], "skipped": [], "raced": []}
    all_items = db.list_items()
    items_by_pr: dict[int, list[Item]] = {}
    merge_jobs: dict[int, Item] = {}
    for item in all_items:
        number = _pull_number(item.pr_url)
        if number is None:
            continue
        if item.kind is ItemKind.MERGE_PR:
            merge_jobs[number] = item
        else:
            items_by_pr.setdefault(number, []).append(item)
    used = sum(1 for job in merge_jobs.values() if job.status in _LANE_STATUSES)
    free = max(0, int(lane_cap) - used)

    def skip(number: int, reason: str, **detail: Any) -> None:
        _skip_event(db, number, reason, actor=actor, detail=detail)
        report["skipped"].append({"pr_number": number, "reason": reason, **detail})

    ordered: list[tuple[int, Mapping[str, Any]]] = []
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            ordered.append((number, view))
    for number, view in sorted(ordered, key=lambda pair: pair[0]):
        branch = str(view.get("headRefName") or "")
        detail = {"branch": branch}
        if not branch.startswith("autofactory/"):
            skip(number, "branch_not_factory", **detail)
            continue
        state = str(view.get("state") or "").upper()
        draft = view.get("isDraft")
        if state not in {"OPEN", "CLOSED", "MERGED"} or not isinstance(draft, bool):
            skip(number, "pr_state_unknown", **detail)
            continue
        if state != "OPEN":
            skip(number, "pr_not_open", **detail)
            continue
        if draft:
            skip(number, "pr_draft", **detail)
            continue
        job = merge_jobs.get(number)
        if job is not None:
            if job.status in _LANE_STATUSES:
                skip(
                    number,
                    "merge_job_active",
                    merge_item_id=job.id,
                    status=job.status.value,
                    **detail,
                )
            elif job.status in _MERGE_JOB_WAITING_STATUSES:
                skip(
                    number,
                    "merge_job_waiting",
                    merge_item_id=job.id,
                    status=job.status.value,
                    **detail,
                )
            else:
                skip(
                    number,
                    "merge_job_terminal",
                    merge_item_id=job.id,
                    status=job.status.value,
                    **detail,
                )
            continue
        owner_id, basis, owner_detail = _owner_decision(
            items_by_pr.get(number, []), branch
        )
        if not owner_id:
            skip(number, basis, **{**owner_detail, **detail})
            continue
        if free <= 0:
            skip(number, "at_merge_lane_limit", item_id=owner_id, **detail)
            continue
        try:
            job_state = db.request_pr_merge(number, requester=actor)
        except ConflictError:
            report["raced"].append({"pr_number": number, "branch": branch})
            continue
        except Exception as exc:  # noqa: BLE001 - one bad PR must not stop the pass
            LOGGER.exception("auto-merge could not queue PR #%s", number)
            skip(number, "merge_request_failed", error=str(exc)[:200], **detail)
            continue
        free -= 1
        merge_item_id = str(job_state.get("item_id") or f"item-merge-pr-{number}")
        db.append_event(
            "pr",
            str(number),
            "pr.auto_merge_queued",
            actor=actor,
            payload={
                "pr_number": number,
                "branch": branch,
                "item_id": owner_id,
                "basis": basis,
                "merge_item_id": merge_item_id,
            },
        )
        report["queued"].append(
            {
                "pr_number": number,
                "branch": branch,
                "item_id": owner_id,
                "basis": basis,
                "merge_item_id": merge_item_id,
            }
        )
    return report


def auto_retry_blocked_merges(
    db: FactoryDB,
    *,
    views: Sequence[Mapping[str, Any]],
    actor: str = "policy",
    max_auto_retries: int = 2,
) -> dict[str, Any]:
    """Re-arm a blocked merge job only when its repair demonstrably landed.

    The board's Retry button calls ``request_pr_merge``; this pass presses it
    for a blocked job whose PR has since been repaired, and only then: the
    owning item must still be eligible (``_owner_decision``), the job's repair
    card must have reached its terminal state after the job blocked (a repair
    that finished earlier did not address this block), the live PR must be open
    and GitHub-mergeable, the live PR head must differ from the head recorded
    on the repair card with every check on it green, and at most
    ``max_auto_retries`` auto-retries per job
    are spent. A red gate/CI/conflict block without a repair card creates the
    card through the merge worker's own seam and stays blocked. Every decision
    is audited; skips deduplicate per PR and reason, so a repeated tick is a
    no-op.
    """
    report: dict[str, Any] = {"retried": [], "skipped": [], "raced": []}
    view_by_number: dict[int, Mapping[str, Any]] = {}
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            view_by_number[number] = view
    items_by_pr: dict[int, list[Item]] = {}
    blocked_jobs: list[Item] = []
    for item in db.list_items():
        number = _pull_number(item.pr_url)
        if number is None:
            continue
        if item.kind is ItemKind.MERGE_PR:
            if item.status is ItemStatus.BLOCKED:
                blocked_jobs.append(item)
        else:
            items_by_pr.setdefault(number, []).append(item)

    def skip(number: int, reason: str, **detail: Any) -> None:
        _skip_event(db, number, reason, actor=actor, detail=detail)
        report["skipped"].append({"pr_number": number, "reason": reason, **detail})

    for job in sorted(blocked_jobs, key=lambda row: row.updated_at):
        spec = job.spec if isinstance(job.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
        if number <= 0:
            continue
        reason = str(merge.get("blocked_reason") or "")
        view = view_by_number.get(number)
        if view is None:
            skip(number, "retry_pr_not_open", merge_item_id=job.id)
            continue
        branch = str(view.get("headRefName") or "")
        state = str(view.get("state") or "").upper()
        draft = view.get("isDraft")
        mergeable = str(view.get("mergeable") or "").upper()
        if state not in {"OPEN", "CLOSED", "MERGED"} or not isinstance(draft, bool):
            skip(number, "retry_pr_state_unknown", merge_item_id=job.id, branch=branch)
            continue
        if state != "OPEN":
            skip(number, "retry_pr_not_open", merge_item_id=job.id, branch=branch)
            continue
        if draft:
            skip(number, "retry_pr_draft", merge_item_id=job.id, branch=branch)
            continue
        if mergeable != "MERGEABLE":
            skip(
                number,
                "retry_pr_not_mergeable",
                merge_item_id=job.id,
                branch=branch,
                mergeable=mergeable or "unknown",
            )
            continue
        repair_id = str(merge.get("fix_item_id") or f"item-merge-fix-pr-{number}")
        repair = db.get_item(repair_id)
        if repair is None:
            if _repair_worthy(reason):
                title = (
                    f"Rebase PR #{number}"
                    if "conflict" in reason.lower()
                    else f"Fix failing CI on PR #{number}"
                )
                created = ensure_merge_fix_item(
                    db, job, merge, title=title, output=reason, actor=actor
                )
                skip(
                    number,
                    "retry_repair_created",
                    merge_item_id=job.id,
                    fix_item_id=created,
                )
            else:
                skip(number, "retry_repair_missing", merge_item_id=job.id)
            continue
        repair_terminal = repair.stage in {Stage.DONE, Stage.RETIRED} or (
            repair.status in {ItemStatus.DONE, ItemStatus.RETIRED}
        )
        if not repair_terminal:
            skip(
                number,
                "retry_repair_active",
                merge_item_id=job.id,
                fix_item_id=repair.id,
                stage=repair.stage.value,
                status=repair.status.value,
            )
            continue
        blocked_at = _item_status_event_ts(db, job.id, "blocked")
        repair_at = _item_status_event_ts(db, repair.id, repair.status.value)
        if not blocked_at or not repair_at:
            skip(
                number,
                "retry_repair_unknown",
                merge_item_id=job.id,
                fix_item_id=repair.id,
            )
            continue
        if repair_at <= blocked_at:
            skip(
                number,
                "retry_repair_before_block",
                merge_item_id=job.id,
                fix_item_id=repair.id,
                blocked_at=blocked_at,
                repair_at=repair_at,
            )
            continue
        owner_id, basis, owner_detail = _owner_decision(
            items_by_pr.get(number, []), branch
        )
        if not owner_id:
            skip(number, basis, merge_item_id=job.id, **owner_detail)
            continue
        fix_spec = repair.spec if isinstance(repair.spec, dict) else {}
        fix = fix_spec.get("merge_fix") if isinstance(fix_spec.get("merge_fix"), dict) else {}
        recorded_head = str(fix.get("head_sha") or "").strip()
        live_head = str(view.get("headRefOid") or "")
        check_verdict, check_detail = check_rollup_verdict(view.get("statusCheckRollup"))
        if not recorded_head:
            skip(
                number,
                "retry_repair_head_unknown",
                merge_item_id=job.id,
                fix_item_id=repair.id,
            )
            continue
        if not live_head or live_head == recorded_head:
            skip(
                number,
                "retry_repair_head_unchanged",
                merge_item_id=job.id,
                fix_item_id=repair.id,
                old_head=recorded_head,
                new_head=live_head,
            )
            continue
        if check_verdict != "green":
            skip(
                number,
                "retry_repair_check_not_green",
                merge_item_id=job.id,
                fix_item_id=repair.id,
                new_head=live_head,
                checks=check_detail,
            )
            continue
        retries = int(merge.get("auto_retries") or 0)
        if retries >= max_auto_retries:
            skip(
                number,
                "retry_limit",
                merge_item_id=job.id,
                retries=retries,
                limit=max_auto_retries,
            )
            continue
        try:
            # Spend the retry before re-arming: a crash between the two leaves a
            # consumed count, never an unbounded retry loop.
            db.update_item(
                job.id,
                actor=actor,
                spec={**spec, "merge": {**merge, "auto_retries": retries + 1}},
            )
            db.request_pr_merge(number, requester=actor)
        except ConflictError:
            report["raced"].append({"pr_number": number, "merge_item_id": job.id})
            continue
        except Exception as exc:  # noqa: BLE001 - one bad job must not stop the pass
            LOGGER.exception("auto-retry could not re-arm PR #%s", number)
            skip(
                number,
                "retry_failed",
                merge_item_id=job.id,
                error=str(exc)[:200],
            )
            continue
        payload = {
            "pr_number": number,
            "merge_item_id": job.id,
            "repair_item_id": repair.id,
            "basis": basis,
            "retry": retries + 1,
            "blocked_at": blocked_at,
            "repair_at": repair_at,
        }
        db.append_event("pr", str(number), "pr.auto_merge_retried", actor=actor, payload=payload)
        report["retried"].append(payload)
    return report


REQUIRED_PIPELINE_STAGES: tuple[Stage, ...] = (
    Stage.FIT_ASSESSMENT,
    Stage.PRE_PRODUCTION,
    Stage.PERFORMANCE_ASSESSMENT,
    Stage.INCLUSION_ASSESSMENT,
)

PRODUCTION_DISPATCH_STAGES: tuple[Stage, ...] = REQUIRED_PIPELINE_STAGES


class SchedulerNotReadyError(ValueError):
    """Raised when scheduling is resumed without every lifecycle handler."""


@dataclass(frozen=True)
class RankedItem:
    item: Item
    weight: float
    transitively_blocked_ids: tuple[str, ...]
    transitively_blocked_hours: float


@dataclass(frozen=True)
class SchedulerTickReport:
    paused: bool
    dispatched: tuple[str, ...] = ()
    support_dispatched: tuple[str, ...] = ()
    skipped_reasons: dict[str, str] = field(default_factory=dict)
    errors: tuple[str, ...] = ()


def compute_item_weight(db: FactoryDB, item: Item, *, items_by_id: dict[str, Item] | None = None) -> RankedItem:
    """Compute owner priority weight: ``estimate_h - sum(transitively blocked estimate_h)``."""
    blocked_ids = db.get_transitively_blocked(item.id)
    blocked_hours = 0.0
    active_blocked: list[str] = []
    for bid in blocked_ids:
        b_item = items_by_id.get(bid) if items_by_id is not None else db.get_item(bid)
        if b_item is None or b_item.stage in (Stage.DONE, Stage.RETIRED):
            continue
        active_blocked.append(bid)
        blocked_hours += float(b_item.estimate_h)
    weight = float(item.estimate_h) - blocked_hours
    return RankedItem(
        item=item,
        weight=weight,
        transitively_blocked_ids=tuple(active_blocked),
        transitively_blocked_hours=blocked_hours,
    )


def is_merge_repair(item: Item) -> bool:
    """A merge-repair card: the merge code's maintenance item carrying ``spec.merge_fix``."""
    if item.kind is not ItemKind.MAINTENANCE or item.track is not Track.SUPPORT:
        return False
    spec = item.spec if isinstance(item.spec, dict) else {}
    return isinstance(spec.get("merge_fix"), dict)


def _rank_track(
    db: FactoryDB,
    track: Track,
    stages: tuple[Stage, ...],
    *,
    now: float | None = None,
    max_attempts: int | None = None,
) -> tuple[list[RankedItem], dict[str, str]]:
    """Return eligible queued items for one track, sorted by owner priority, plus skip reasons."""
    ts = time.time() if now is None else float(now)
    all_items = db.list_items()
    by_id = {it.id: it for it in all_items}

    # Pre-fetch unresolved gates per item.
    unresolved_gate_items: set[str] = set()
    for g in db.list_gates(status=GateStatus.PENDING):
        unresolved_gate_items.add(g.item_id)
    for g in db.list_gates(status=GateStatus.DEFERRED):
        unresolved_gate_items.add(g.item_id)

    # An item that already holds fleet capacity is a scarce, time-sensitive slot:
    # it goes to the front of its track so the reserved nodes are used.
    reserved_items = {
        lease.item_id
        for lease in db.list_active_leases(now=ts)
        if lease.item_id and not lease.permanent
    }

    eligible: list[RankedItem] = []
    skipped: dict[str, str] = {}

    for item in all_items:
        if item.track is not track:
            continue
        if item.status is not ItemStatus.QUEUED:
            continue
        if item.stage not in stages:
            continue
        if item.id in unresolved_gate_items:
            skipped[item.id] = "unresolved_gate"
            continue
        blockers = db.get_unresolved_blockers(item.id)
        if blockers:
            skipped[item.id] = f"blocked_by:{','.join(b.id for b in blockers)}"
            continue
        if item.next_retry_at and item.next_retry_at > ts:
            skipped[item.id] = f"retry_backoff:{item.next_retry_at - ts:.0f}s"
            continue
        # A held lease is the fleet capacity already committed to this item, so
        # it also lifts the automatic retry bound.
        if (
            max_attempts is not None
            and item.retry_count >= max_attempts
            and item.id not in reserved_items
        ):
            skipped[item.id] = f"attempts_exhausted:{item.retry_count}/{max_attempts}"
            continue
        eligible.append(compute_item_weight(db, item, items_by_id=by_id))

    eligible.sort(
        key=lambda r: (
            0 if r.item.id in reserved_items else 1,
            # A merge is the operator's direct request and costs no LLM turn;
            # its repair cards come next, ahead of ordinary agent work.
            0
            if r.item.kind is ItemKind.MERGE_PR
            else (1 if is_merge_repair(r.item) else 2),
            r.item.priority_tier,
            r.weight,
            _queue_entry_epoch(r.item),
            r.item.id,
        )
    )
    return eligible, skipped


def _queue_entry_epoch(item: Item) -> float:
    """Epoch the item last became ``queued``; an item that re-queues goes to the back."""
    try:
        return datetime.fromisoformat(item.updated_at.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def active_run_counts(
    db: FactoryDB,
) -> tuple[dict[str, int], dict[str, int], int, int, int, int]:
    """Count active work by stage and track: (stages, tracks, total, troubleshooting, merge, repair).

    Triage turns run on the same pool as stage turns, so ``troubleshooting``
    status counts as active work under its stage and track. ``merge_pr`` jobs
    run in their own lane: they are counted only in ``merge``, never
    against a support cap or the global total. Merge-repair cards are counted
    in ``total`` and ``repair`` only: like a merge they consume no track or
    stage cap, but the overall cap still bounds them.
    """
    stage_counts: dict[str, int] = {}
    track_counts = {track.value: 0 for track in Track}
    total = 0
    troubleshooting = 0
    merge = 0
    repair = 0
    for status in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
        for item in db.list_items(status=status):
            if item.kind is ItemKind.MERGE_PR:
                merge += 1
                continue
            total += 1
            if is_merge_repair(item):
                repair += 1
                continue
            stage_counts[item.stage.value] = stage_counts.get(item.stage.value, 0) + 1
            track_counts[item.track.value] = track_counts.get(item.track.value, 0) + 1
            if status is ItemStatus.TROUBLESHOOTING:
                troubleshooting += 1
    return stage_counts, track_counts, total, troubleshooting, merge, repair


def rank_queued_items(db: FactoryDB, *, now: float | None = None) -> tuple[list[RankedItem], dict[str, str]]:
    """Return eligible queued production items sorted by ``(priority_tier, weight, created_at, id)``."""
    return _rank_track(db, Track.PRODUCTION, PRODUCTION_DISPATCH_STAGES, now=now)


def rank_support_items(
    db: FactoryDB, *, now: float | None = None, max_attempts: int | None = None
) -> tuple[list[RankedItem], dict[str, str]]:
    """Return eligible queued support items; the support dispatcher owns their handlers."""
    return _rank_track(
        db, Track.SUPPORT, SUPPORT_DISPATCH_STAGES, now=now, max_attempts=max_attempts
    )


class FactoryScheduler:
    """Deterministic pull-based scheduler coordinating production and support work."""

    def __init__(
        self,
        db: FactoryDB,
        *,
        stage_handlers: dict[Stage, Callable[[Item], Any]] | None = None,
        available_nodes_fn: Callable[[], int] | None = None,
        dispatch_slots_fn: Callable[[], int] | None = None,
        clock: Callable[[], float] = time.time,
        initially_paused: bool = False,
        support_handlers: dict[Stage, Callable[[Item], Any]] | None = None,
        support_dispatch: bool = False,
        support_max_runs: int = 1,
        support_overflow_runs: int = 1,
        support_max_attempts: int = 3,
        merge_lane_cap: int = MERGE_LANE_CAP_DEFAULT,
        state_path: Path | None = None,
        lease_manager: LeaseManager | None = None,
        limits_store: LimitsStore | None = None,
        autonomy_store: AutonomyStore | None = None,
        pr_list_fn: Callable[[], list[dict[str, Any]]] | None = None,
        pr_list_ttl_s: float = 60.0,
    ) -> None:
        self._db = db
        self._handlers: dict[Stage, Callable[[Item], Any]] = dict(stage_handlers or {})
        self._support_handlers: dict[Stage, Callable[[Item], Any]] = dict(
            support_handlers or {}
        )
        self._leases = lease_manager
        self._available_nodes_fn = available_nodes_fn
        self._dispatch_slots_fn = dispatch_slots_fn
        self._clock = clock
        self._paused = initially_paused
        self._support_dispatch = bool(support_dispatch)
        self._support_max_attempts = max(1, int(support_max_attempts))
        self._merge_lane_cap = max(1, int(merge_lane_cap))
        self._state_path = state_path
        # Legacy pair: seeds the default support track cap once; never enforced again.
        self._limits = limits_store or LimitsStore(
            None,
            default_global_total=MAX_LIMIT,
            default_support_cap=max(1, int(support_max_runs))
            + max(0, int(support_overflow_runs)),
        )
        self._autonomy = autonomy_store
        self._pr_list_fn = pr_list_fn
        self._pr_list_ttl_s = max(0.0, float(pr_list_ttl_s))
        # (monotonic stamp, views or None after a failed listing)
        self._pr_list_cache: tuple[float, list[dict[str, Any]] | None] | None = None
        self._last_skipped: dict[str, str] = {}

    @property
    def state_path(self) -> Path | None:
        return self._state_path

    def limits_report(self) -> dict[str, Any]:
        """The single resolved cap set, live counts, and the one binding limit."""
        limits = self._limits.resolve()
        stage_counts, track_counts, total, troubleshooting, merge, repair = (
            active_run_counts(self._db)
        )
        queued = len(self._db.list_items(status=ItemStatus.QUEUED))
        cap_skips: dict[str, int] = {}
        for reason in self._last_skipped.values():
            if reason.startswith(
                ("at_stage_limit:", "at_track_limit:", "at_merge_lane_limit", "at_repair_limit")
            ):
                cap_skips[reason] = cap_skips.get(reason, 0) + 1
        binding = ""
        if cap_skips:
            binding = max(cap_skips, key=lambda reason: (cap_skips[reason], reason))
        elif queued and total >= limits.global_total:
            binding = "global"
        elif queued and track_counts.get(Track.SUPPORT.value, 0) >= limits.track_cap(
            Track.SUPPORT
        ):
            binding = "at_track_limit:support"
        zero_caps: list[str] = []
        if limits.global_total == 0:
            zero_caps.append("max_parallel_runs")
        if limits.merge_repair == 0:
            zero_caps.append("merge_repair")
        zero_caps += [
            f"stage.{key}" for key, cap in sorted(limits.stages.items()) if cap == 0
        ]
        zero_caps += [
            f"track.{key}" for key, cap in sorted(limits.tracks.items()) if cap == 0
        ]
        return {
            "source": self._limits.source(),
            "file": str(self._limits.path) if self._limits.path is not None else None,
            "file_error": self._limits.file_error(),
            "file_limits": self._limits.file_overrides(),
            "max_parallel_runs": limits.global_total,
            "merge_repair": limits.merge_repair,
            "pool_ceiling": self._limits.max_cap,
            "tracks": dict(limits.tracks),
            "stages": dict(limits.stages),
            "counts": {
                "stages": stage_counts,
                "tracks": track_counts,
                "total": total,
                "queued": queued,
                "troubleshooting": troubleshooting,
                "merge": merge,
                "repair": repair,
            },
            "binding": binding,
            "at_limit": cap_skips,
            "zero_caps": zero_caps,
        }

    def update_limits(self, payload: Any, *, actor: str = "operator") -> dict[str, Any]:
        """Validate and persist a limits document, then report the new effective set."""
        overrides = self._limits.write(payload)
        self._db.append_event(
            "scheduler",
            "scheduler",
            "scheduler.limits_updated",
            actor=actor,
            payload={
                "file": str(self._limits.path) if self._limits.path is not None else None,
                "limits": overrides,
            },
        )
        return self.limits_report()

    @property
    def autonomy(self) -> AutonomyStore | None:
        return self._autonomy

    def autonomy_report(self) -> dict[str, Any] | None:
        """The live per-gate-type switch map, or ``None`` without a policy store."""
        return None if self._autonomy is None else self._autonomy.report()

    def update_autonomy(
        self, gate_type: str, auto_approve: bool, *, actor: str = "operator"
    ) -> dict[str, Any]:
        """Flip one gate type's switch, persist it, and audit the change."""
        if self._autonomy is None:
            raise ValueError("gate autonomy is not configured")
        if gate_type == PR_MERGE_SWITCH:
            report = self._autonomy.update_pr_merge(auto_approve)
            effective = report["auto_approve"]
        else:
            effective = self._autonomy.update(gate_type, auto_approve)
            report = self._autonomy.report()
        self._db.append_event(
            "gate",
            "autonomy",
            "gate.autonomy_updated",
            actor=actor,
            payload={
                "gate_type": gate_type,
                "auto_approve": auto_approve,
                "file": (
                    str(self._autonomy.path) if self._autonomy.path is not None else None
                ),
                "auto_approve_map": effective,
                PR_MERGE_SWITCH: report[PR_MERGE_SWITCH],
            },
        )
        return report

    def _autonomy_pass(self) -> None:
        """Resolve switched-on owner gates and auto-queue eligible merges; never fatal."""
        if self._autonomy is None:
            return
        try:
            report = resolve_owner_gates(self._db, self._autonomy.resolve())
        except Exception:  # noqa: BLE001 - a policy read must not stop dispatch
            LOGGER.exception("gate autonomy pass failed")
            return
        if report["resolved"] or report["skipped"]:
            LOGGER.info(
                "gate autonomy: resolved=%d skipped=%d raced=%d",
                len(report["resolved"]),
                len(report["skipped"]),
                len(report["raced"]),
            )
        self._merge_queue_pass()

    def _merge_queue_pass(self) -> None:
        """Queue merge jobs for eligible factory PRs through the board's own path."""
        if self._autonomy is None or self._pr_list_fn is None:
            return
        try:
            if not self._autonomy.pr_merge():
                return
            views = self._live_pr_list()
            if views is None:
                return
            report = auto_queue_merge_jobs(
                self._db,
                views=views,
                lane_cap=self._merge_lane_cap,
            )
            retry_report = auto_retry_blocked_merges(self._db, views=views)
        except Exception:  # noqa: BLE001 - policy work must not stop dispatch
            LOGGER.exception("merge auto-queue pass failed")
            return
        if report["queued"] or report["skipped"]:
            LOGGER.info(
                "merge auto-queue: queued=%d skipped=%d raced=%d",
                len(report["queued"]),
                len(report["skipped"]),
                len(report["raced"]),
            )
        if retry_report["retried"] or retry_report["skipped"]:
            LOGGER.info(
                "merge auto-retry: retried=%d skipped=%d raced=%d",
                len(retry_report["retried"]),
                len(retry_report["skipped"]),
                len(retry_report["raced"]),
            )

    def _live_pr_list(self) -> list[dict[str, Any]] | None:
        """The open-PR listing, cached for a minute; ``None`` while gh cannot answer."""
        now = self._clock()
        cached = self._pr_list_cache
        if cached is not None and now - cached[0] < self._pr_list_ttl_s:
            return cached[1]
        try:
            views = list(self._pr_list_fn() if self._pr_list_fn is not None else [])
        except Exception:  # noqa: BLE001 - gh auth/network: skip this window, retry later
            LOGGER.exception("cannot list open pull requests; auto-merge skipped")
            self._pr_list_cache = (now, None)
            return None
        self._pr_list_cache = (now, views)
        return views

    def persisted_state(self) -> dict[str, Any] | None:
        """Return the last persisted intentional state, or ``None`` on a first run."""
        if self._state_path is None:
            return None
        try:
            raw = self._state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _persist_state(self, *, actor: str, reason: str) -> None:
        """Write the intentional state atomically; persistence failure never blocks dispatch."""
        if self._state_path is None:
            return
        record = {
            "paused": self._paused,
            "actor": actor,
            "at": utc_now_iso(),
            "reason": reason,
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
            tmp.replace(self._state_path)
        except OSError:
            LOGGER.exception("could not persist scheduler state to %s", self._state_path)

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def missing_stage_handlers(self) -> tuple[str, ...]:
        return tuple(stage.value for stage in REQUIRED_PIPELINE_STAGES if stage not in self._handlers)

    @property
    def missing_support_handlers(self) -> tuple[str, ...]:
        """Backlog is always required (merge jobs route through it); the rest only when on."""
        required = (
            SUPPORT_DISPATCH_STAGES if self._support_dispatch else (Stage.BACKLOG,)
        )
        return tuple(
            stage.value for stage in required if stage not in self._support_handlers
        )

    @property
    def pipeline_ready(self) -> bool:
        return not self.missing_stage_handlers

    @property
    def support_dispatch(self) -> bool:
        return self._support_dispatch

    def pause(self, *, actor: str = "operator", reason: str = "") -> None:
        self._paused = True
        self._db.append_event("scheduler", "scheduler", "scheduler.paused", actor=actor, payload={})
        self._persist_state(actor=actor, reason=reason)

    def resume(self, *, actor: str = "operator", reason: str = "") -> None:
        missing = self.missing_stage_handlers
        if missing:
            raise SchedulerNotReadyError(
                "cannot resume scheduling; missing stage handlers: " + ", ".join(missing)
            )
        self._paused = False
        self._db.append_event("scheduler", "scheduler", "scheduler.resumed", actor=actor, payload={})
        self._persist_state(actor=actor, reason=reason)

    def register_handler(self, stage: Stage, handler: Callable[[Item], Any]) -> None:
        self._handlers[stage] = handler

    def register_support_handler(self, stage: Stage, handler: Callable[[Item], Any]) -> None:
        self._support_handlers[stage] = handler

    @staticmethod
    def _support_boot_pending(item: Item) -> bool:
        if item.stage is not Stage.VERIFYING:
            return False
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        boot = support.get("verification_boot") if isinstance(support, dict) else None
        return isinstance(boot, dict) and bool(str(boot.get("recipe_path") or "").strip())

    def _item_holds_nodes(self, item: Item) -> bool:
        """True when a live lease already holds the item's nodes."""
        try:
            return any(
                lease.item_id == item.id
                and not lease.permanent
                and len(lease.node_ids) >= item.node_cost
                for lease in self._db.list_active_leases()
            )
        except Exception:  # noqa: BLE001 - fall back to the free-node probe
            return False

    def expire_unused_leases(self, now: float | None = None) -> list[str]:
        """Release expired leases that never recorded a launch.

        A lease with no launch identity never started a workload, so releasing it
        is safe and returns the nodes to the free pool; a launched lease is left
        to ``LeaseManager.reap_and_expire_stale_leases`` for verified teardown.
        """
        ts = self._clock() if now is None else now
        released: list[str] = []
        for lease in self._db.list_expired_unreleased_leases(now=ts):
            if lease.permanent or lease.launch_meta:
                continue
            try:
                self._db.release_lease(
                    lease.id, actor="scheduler", reason="unused reservation expired"
                )
            except Exception:  # noqa: BLE001 - the next tick retries
                continue
            released.append(lease.id)
        return released

    def _support_block_reason(self, item: Item) -> str:
        """A deploy wait or an owner question on the source gate holds the item back."""
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        deploy = support.get("deploy_required") if isinstance(support, dict) else None
        if (
            isinstance(deploy, dict)
            and deploy.get("requested_at")
            and not deploy.get("landed_at")
        ):
            return "deploy_pending"
        delegation = item.spec.get("delegation") if isinstance(item.spec, dict) else None
        gate_id = (
            str(delegation.get("source_gate_id") or "")
            if isinstance(delegation, dict)
            else ""
        )
        if gate_id:
            gate = self._db.get_gate(gate_id)
            if gate is not None and gate.status is GateStatus.PENDING:
                return "source_gate_pending"
        return ""

    def _dispatch_one(
        self,
        kind: Track,
        entry: RankedItem,
        *,
        skipped: dict[str, str],
        errors: list[str],
        dispatched: list[str],
        support_dispatched: list[str],
    ) -> bool:
        item = entry.item
        handlers = self._support_handlers if kind is Track.SUPPORT else self._handlers
        handler = handlers.get(item.stage)
        if handler is None:
            prefix = "no_support_handler" if kind is Track.SUPPORT else "no_handler"
            skipped[item.id] = f"{prefix}:{item.stage.value}"
            return False

        if kind is Track.SUPPORT:
            blocked = self._support_block_reason(item)
            if blocked:
                skipped[item.id] = blocked
                return False

        # Performance Assessment and support boot verification are the only stages
        # whose dispatch depends on free fleet capacity. Everything else is CPU work.
        needs_nodes = (
            kind is Track.PRODUCTION and item.stage is Stage.PERFORMANCE_ASSESSMENT
        ) or (kind is Track.SUPPORT and self._support_boot_pending(item))
        if (
            needs_nodes
            and self._available_nodes_fn is not None
            and not self._item_holds_nodes(item)
        ):
            free_nodes = self._available_nodes_fn()
            if item.node_cost > free_nodes:
                skipped[item.id] = f"insufficient_nodes:need={item.node_cost},free={free_nodes}"
                return False

        # Transition queued -> running transactionally (re-verifies no unresolved gates via DB).
        try:
            running_item = self._db.transition_item(
                item.id,
                to_status=ItemStatus.RUNNING,
                expected_stage=item.stage,
                expected_status=ItemStatus.QUEUED,
                expected_version=item.version,
                actor="scheduler",
                reason=f"dispatched {item.stage.value} (weight={entry.weight:.2f})",
            )
        except Exception as exc:
            skipped[item.id] = f"dispatch_refused:{type(exc).__name__}"
            return False

        dispatched.append(item.id)
        if kind is Track.SUPPORT:
            support_dispatched.append(item.id)
        try:
            handler(running_item)
        except Exception as exc:
            tb = traceback.format_exc()
            errors.append(f"{item.id}: {type(exc).__name__}: {exc}")
            try:
                gates.open_technical_gate(
                    self._db,
                    running_item,
                    GateType.UNKNOWN_EXCEPTION,
                    f"Unhandled {type(exc).__name__} in {item.stage.value}: {exc}",
                    details={
                        "stage": item.stage.value,
                        "exception": type(exc).__name__,
                        "message": str(exc),
                        "traceback": tb[-2000:],
                    },
                    actor="scheduler",
                )
            except Exception:
                pass
        return True

    def _limit_skip(
        self,
        kind: Track,
        item: Item,
        limits: SchedulerLimits,
        *,
        stage_active: dict[str, int],
        track_active: dict[str, int],
        trouble_active: int,
        merge_active: int = 0,
        repair_active: int = 0,
    ) -> str:
        """The one recorded skip reason when a live cap blocks this item, else ``""``."""
        if item.kind is ItemKind.MERGE_PR:
            # The merge lane: its own slot, exempt from the support track,
            # stage caps and the global total (a merge is not a stage turn).
            if merge_active >= self._merge_lane_cap:
                return "at_merge_lane_limit"
            return ""
        if is_merge_repair(item):
            # Repairs have their own live lever; they consume no support track or
            # stage cap, and the overall cap is checked by the caller.
            if repair_active >= limits.merge_repair:
                return "at_repair_limit"
            return ""
        track_cap = limits.track_cap(kind)
        if track_active.get(kind.value, 0) >= track_cap:
            return f"at_track_limit:{kind.value}"
        stage = item.stage.value
        stage_cap = limits.stage_cap(stage)
        if stage_cap is not None and stage_active.get(stage, 0) >= stage_cap:
            return f"at_stage_limit:{stage}"
        triage_cap = limits.stage_cap("troubleshooting")
        if triage_cap is not None and trouble_active >= triage_cap:
            return "at_stage_limit:troubleshooting"
        return ""

    def tick(self, *, max_dispatches: int = 4) -> SchedulerTickReport:
        """Pull eligible production/support items in priority-weight order and dispatch them."""
        self._autonomy_pass()
        if self._paused:
            self._last_skipped = {}
            return SchedulerTickReport(paused=True)

        now = self._clock()
        # The single resolution point for this tick; every check below reads it.
        limits = self._limits.resolve()
        stage_active, track_active, total_active, trouble_active, merge_active, repair_active = (
            active_run_counts(self._db)
        )
        try:
            self.expire_unused_leases(now)
        except Exception:  # noqa: BLE001 - dispatch must not fail on a lease retry
            LOGGER.exception("unused-lease expiry failed")
        ranked, skipped = rank_queued_items(self._db, now=now)
        # Support always ranks: merge jobs live on this track and their Merge
        # button must not depend on the dormant support switch. With the switch
        # off only merge jobs stay eligible, and ordinary support rows stay
        # unreported exactly as when they were never ranked.
        support_ranked, support_skipped = rank_support_items(
            self._db, now=now, max_attempts=self._support_max_attempts
        )
        if self._support_dispatch:
            skipped.update(support_skipped)
        else:
            support_ranked = [
                entry
                for entry in support_ranked
                if entry.item.kind is ItemKind.MERGE_PR
            ]
            merge_ids = {entry.item.id for entry in support_ranked}
            skipped.update(
                {key: reason for key, reason in support_skipped.items() if key in merge_ids}
            )

        dispatched: list[str] = []
        support_dispatched: list[str] = []
        errors: list[str] = []
        if self._dispatch_slots_fn is not None:
            max_dispatches = min(max_dispatches, max(0, int(self._dispatch_slots_fn())))

        merges: list[tuple[Track, RankedItem]] = [
            (Track.SUPPORT, entry)
            for entry in support_ranked
            if entry.item.kind is ItemKind.MERGE_PR
        ]
        repairs: list[tuple[Track, RankedItem]] = [
            (Track.SUPPORT, entry)
            for entry in support_ranked
            if is_merge_repair(entry.item)
        ]
        agent_support: list[tuple[Track, RankedItem]] = [
            (Track.SUPPORT, entry)
            for entry in support_ranked
            if entry.item.kind is not ItemKind.MERGE_PR
            and not is_merge_repair(entry.item)
        ]
        # Merges run first and outside the global cap: they are short,
        # operator-requested and bounded to one at a time, so a saturated
        # production/support backlog can never hide the Merge button's promise.
        # Repairs follow (their own small cap), then production, then agent
        # support, so a repair slot cannot starve production.
        sequence = (
            merges
            + repairs
            + [(Track.PRODUCTION, entry) for entry in ranked]
            + agent_support
        )
        for kind, entry in sequence:
            if len(dispatched) >= max_dispatches:
                break
            is_merge = entry.item.kind is ItemKind.MERGE_PR
            is_repair = is_merge_repair(entry.item)
            if not is_merge and total_active >= limits.global_total:
                break
            reason = self._limit_skip(
                kind,
                entry.item,
                limits,
                stage_active=stage_active,
                track_active=track_active,
                trouble_active=trouble_active,
                merge_active=merge_active,
                repair_active=repair_active,
            )
            if reason:
                skipped[entry.item.id] = reason
                continue
            if self._dispatch_one(
                kind,
                entry,
                skipped=skipped,
                errors=errors,
                dispatched=dispatched,
                support_dispatched=support_dispatched,
            ):
                if is_merge:
                    merge_active += 1
                elif is_repair:
                    repair_active += 1
                    total_active += 1
                else:
                    stage = entry.item.stage.value
                    stage_active[stage] = stage_active.get(stage, 0) + 1
                    track_active[kind.value] = track_active.get(kind.value, 0) + 1
                    total_active += 1

        self._last_skipped = dict(skipped)
        return SchedulerTickReport(
            paused=False,
            dispatched=tuple(dispatched),
            support_dispatched=tuple(support_dispatched),
            skipped_reasons=skipped,
            errors=tuple(errors),
        )

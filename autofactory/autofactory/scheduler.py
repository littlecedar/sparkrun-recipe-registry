"""Pull-based priority-weighted scheduler and deterministic gate enforcer.

Implements the owner's scheduling policy:
1. Priority-model tier ascending (lower ``priority_tier`` runs first).
2. Unblocking weight ascending: ``weight = estimate_h - sum(estimate_h of
   transitively blocked non-terminal items)``.
3. Dynamic pull-based placement from one unified queue — a free slot pulls the
   next eligible item whose ``node_cost`` fits available unfenced/unleased nodes,
   eliminating static-slice node stranding. At dispatch, the operator's
   ``largest_fit_first`` rule orders fitting candidates by ``node_cost``
   descending before the server rank, so a multi-node reservation is placed
   while its nodes are free; a candidate that does not fit is skipped and
   smaller work proceeds. An item queued past ``queue_starve_s`` is boosted
   ahead of larger work so a stream of large reservations cannot starve it.
4. Fair queue order: within a tier and weight, the item that entered ``queued``
   earliest runs first (``updated_at``), so an item that loops through stages and
   re-queues cannot keep jumping ahead of an item that has waited longer.
5. Support turns run under the single track-level support cap (a flat pool),
   with no overflow reservation to reason about: one support lever only.
6. Merge jobs and their repair cards are mechanical lanes of their own: the
   merge job is a serialized slot exempt from every cap; a merge-repair card
   (the merge code's maintenance item carrying ``spec.merge_fix``) runs under
   ``merge_repair`` (absent or null = unlimited, the shipped default; 0 stops
   starts), exempt from the support track and stage caps except an explicit
   zero stage cap on its own stage (an absolute stop), but subject to the
   overall cap, ordered after merges and before production. A zero stage cap is
   absolute for ordinary and repair dispatch and for forced turns: neither a
   forced turn nor a repair exemption bypasses it, while the mechanical merge
   and asset lanes keep their own exemptions; positive caps keep their existing
   bypasses.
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
from datetime import datetime
from pathlib import Path
import re
import subprocess
import time
import traceback
from typing import Any, Callable, Mapping, Sequence

from autofactory import failure_classes
from autofactory import gates
from autofactory.active_time import ActiveClock, sync_open_runs
from autofactory import repin_ingest
from autofactory.config import MergeBatchConfig, RepairBatchConfig
from autofactory.repin import DEFAULT_REPIN_LIMITS, RepinLimits
from autofactory.db import PR_TERMINAL_STATES, FactoryDB
from autofactory.budgets import BudgetStore
from autofactory.autonomy import (
    PR_MERGE_SWITCH,
    AutonomyStore,
    overview,
    resolve_owner_gates,
)
from autofactory.deploy import DeployFence, read_deploy_pending
from autofactory.leases import LeaseManager
from autofactory.limits import MAX_LIMIT, CapsView, SchedulerLimits
from autofactory.intake import IntakePolicy, IntakeReport, run_intake
from autofactory.trackpolicy import TrackPolicies, resolve_track_policies
from autofactory.pipeline import merge_queue as mq
from autofactory.pipeline.merge_queue import PullRequestListError
from autofactory.pipeline import merge_blockers as mb
from autofactory.pipeline.merge import (
    arm_mode,
    finalize_landing,
    check_rollup_verdict,
    ensure_merge_fix_item,
    is_batch_repair,
    repair_baseline_head,
    repair_class,
    repair_member,
    repair_member_numbers,
    set_repair_member_outcome,
)
from autofactory.spend import budget_state as read_budget_state
from autofactory import waits
from autofactory.models import (
    ORIGIN_AGENT,
    SUPPORT_DISPATCH_STAGES,
    ConflictError,
    GateStatus,
    GateType,
    InvalidTransitionError,
    Item,
    LeasePurpose,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
    pr_slug,
    utc_now_iso,
)

LOGGER = logging.getLogger(__name__)


def _iso_epoch(text: Any) -> float:
    """Seconds for a stored ISO stamp; an absent or malformed stamp is 0."""
    try:
        return datetime.fromisoformat(str(text or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0

# The merge lane is its own slot: it never consumes the support track or a
# support stage cap, because a mechanical merge is not agent work. Dispatch is
# single-flight (one merge_pr job runs at a time; others wait as
# ``merge_in_flight``), and ``merge_lane_cap`` remains an optional upper bound
# live in the budget document's caps section.
MERGE_LANE_CAP_DEFAULT: int | None = None
# GitHub's merge queue serializes the landings itself: it builds and merges one
# merge group at a time, so a deep queue buys a continuously fed queue (no idle
# gap, fewer rebase retries), not parallel merges — with the owner's 20-deep
# queue and a ~2 min merge-group duration, 20 entries drain in ~40 min of queue
# time. The pass counts the entries it can see and only fills the free slots,
# so it never over-fills the queue. The depth tracks the queue's configured
# depth on GitHub (20 today; raise both together). If GitHub's real depth is
# lower than configured, the queue ejects and the ejection path records it.
MERGE_QUEUE_DEPTH_DEFAULT = 20
# The repair bound: auto-retries and repair cards one blocked PR may spend
# before the choice (one more repair, close with the evidence, or leave open)
# goes to the owner.
MAX_AUTO_MERGE_RETRIES = 2
MAX_FLAKE_RETRIES = 2
PR_ESCALATION_OPTIONS = ("retry", "reject-and-close", "reject-and-leave")
# Old gates and tests may still carry the pre-rename option token.
_PR_OPTION_ALIASES = {"approve": "retry"}
_MERGE_QUEUE_EVENT_PREFIX = "pr.merge_queue_"
# mergeStateStatus values an arm may be placed from: CLEAN for a green head and
# BEHIND for a green head GitHub itself will bring up to date (the queue merges
# into the moved base). Anything else is a required review/check/tree conflict,
# and arming it only parks the PR in the queue.
_QUEUE_ARM_STATES = frozenset({"CLEAN", "BEHIND"})
# Operator rule (2026-12-08), "largest_fit_first": at dispatch, among the
# candidates that fit the current free nodes, the largest ``node_cost`` goes
# first so a multi-node reservation is placed while its nodes are still
# together. A candidate that does not fit is never partially placed; smaller
# work proceeds. The existing server rank (lane, tier, weight, queue age, id)
# breaks ties. An item queued past ``scheduler.queue_starve_s`` is boosted
# ahead of larger non-starved work so a stream of large reservations cannot
# pin it forever.
LARGEST_FIT_FIRST_RULE = "largest_fit_first"
# A dispatch that defers for the same reason (and blocker set) is a wait, not
# new item history. The scheduler re-enters at most once per cooldown instead
# of burning a queued->running->queued version pair every tick; the repeat only
# bumps the deferral counter. ``scheduler.deferral_cooldown_s`` overrides it.
DEFERRAL_COOLDOWN_S = 60.0
# An auto-queued merge job only exists while the operator has pr_merge on. A
# repair card owns the PR's branch only while its turn is running
# (``_repair_owns_branch``); the merge worker stays more conservative and also
# waits for a queued/parked card before rebasing under it (pipeline/merge.py
# ``_active_repair_item``).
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
_PR_LIST_FIELDS = (
    "number,state,isDraft,headRefName,url,headRefOid,baseRefName,mergeable,"
    "mergeStateStatus,autoMergeRequest,statusCheckRollup,body"
)
_PR_BODY_ITEM_RE = re.compile(r"Support-track work for `([^`]+)`")
# The merge worker's arm window (``pipeline.merge.ARMING_WAIT_TIMEOUT_S``)
# blocks a job with this text; it says nothing about the PR, so a clean one
# re-queues instead of waiting forever on a block no repair can clear.
_ARM_TIMEOUT_BLOCK_RE = re.compile(
    r"was not merged within \d+ minutes of (?:auto|queue)-arming; the arm was stopped"
)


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
    """A repair card that may push to the PR's branch: only while its turn runs.

    A queued or authoring card has not touched the branch yet; letting it hold
    a clean PR starves the merge queue for as long as the card sits in the lane.
    """
    if not is_merge_repair(item):
        return False
    return item.status is ItemStatus.RUNNING


def _repair_finished_on_branch(item: Item, branch: str, head_sha: str) -> bool:
    """A completed repair card that landed ``head_sha`` on ``branch``.

    A single-PR card records the branch on the item and the validated commit
    under ``support.artifacts``; a batch card records each member's branch,
    outcome and pushed commit. Only the exact head the repair validated clears
    the owner's stale authored commit, so a later unvalidated push still waits.
    """
    if not head_sha:
        return False
    if (
        item.stage is not Stage.DONE
        and item.status not in {ItemStatus.DONE, ItemStatus.AWAITING_MERGE}
    ):
        return False
    if item.pr_branch == branch and _content_final(item, head_sha)[0]:
        return True
    spec = item.spec if isinstance(item.spec, dict) else {}
    batch = spec.get("merge_fix_batch")
    members = batch.get("members") if isinstance(batch, dict) else None
    if not isinstance(members, list):
        return False
    return any(
        isinstance(member, dict)
        and str(member.get("head_branch") or "") == branch
        and str(member.get("outcome") or "") == "fixed"
        and str(member.get("commit_sha") or "") == head_sha
        for member in members
    )


def _support_state(item: Item) -> dict[str, Any]:
    spec = item.spec if isinstance(item.spec, dict) else {}
    support = spec.get("support")
    return support if isinstance(support, dict) else {}


def _support_commit(item: Item) -> str:
    artifacts = _support_state(item).get("artifacts")
    return str(artifacts.get("commit_sha") or "") if isinstance(artifacts, dict) else ""


def _item_pr_number(item: Item) -> int | None:
    """The PR an item claims: its own field, else its support artifact record."""
    number = _pull_number(item.pr_url)
    if number is not None:
        return number
    artifacts = _support_state(item).get("artifacts")
    if isinstance(artifacts, dict):
        return _pull_number(str(artifacts.get("pr_url") or ""))
    return None


def _item_pr_numbers(item: Item) -> list[int]:
    """Every PR an item claims; a repair batch card claims each of its members."""
    if is_merge_repair(item):
        numbers = repair_member_numbers(item)
        if numbers:
            return numbers
    number = _item_pr_number(item)
    return [number] if number is not None else []


def _content_final(item: Item, head_sha: str) -> tuple[bool, str]:
    """The live head is exactly the commit this item authored and validated.

    This is the machine-readable "waiting for merge" state a support item
    reaches when it records ``deploy_required``: the daemon must restart on a
    head containing the PR commit, so only the merge can move the item on.
    """
    if not head_sha:
        return False, "pr_head_unknown"
    commit = _support_commit(item)
    if not commit:
        return False, "no_authored_commit"
    if commit != head_sha:
        return False, "head_moved_since_authored"
    validation = _support_state(item).get("last_validation")
    if not isinstance(validation, dict) or validation.get("ok") is not True:
        return False, "authored_commit_not_validated"
    return True, "content_final"


def _authoring_active(item: Item) -> bool:
    """A support turn that is running (or about to author) may still push."""
    if item.status in {ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING}:
        return True
    return item.status is ItemStatus.QUEUED and item.stage in {
        Stage.BACKLOG,
        Stage.RESEARCHING,
        Stage.AUTHORING,
    }


def _item_identity(item: Item) -> tuple[str, ...]:
    """The work an item belongs to, for spotting a newer attempt of it."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    delegation = spec.get("delegation")
    source = (
        str(delegation.get("source_item_id") or "")
        if isinstance(delegation, dict)
        else ""
    )
    if source:
        return ("source", source)
    if item.model_repo and item.recipe_path:
        return ("path", item.model_repo, item.recipe_path)
    return ()


def _newer_attempt(owner: Item, pool: Sequence[Item]) -> Item | None:
    """A newer live attempt of the same work; an older variant must not land."""
    key = _item_identity(owner)
    if not key:
        return None
    newer = [
        item
        for item in pool
        if item.id != owner.id
        and item.kind is not ItemKind.MERGE_PR
        and not is_merge_repair(item)
        and item.status not in {ItemStatus.DONE, ItemStatus.RETIRED}
        and item.created_at > owner.created_at
        and _item_identity(item) == key
    ]
    return max(newer, key=lambda row: row.created_at) if newer else None


def _pr_item_index(
    items: Sequence[Item],
) -> tuple[dict[int, list[Item]], dict[str, list[Item]]]:
    """Index every non-merge item by the PR it records and by its branch."""
    by_pr: dict[int, list[Item]] = {}
    by_branch: dict[str, list[Item]] = {}
    for item in items:
        if item.kind is ItemKind.MERGE_PR:
            continue
        for number in _item_pr_numbers(item):
            by_pr.setdefault(number, []).append(item)
        if item.pr_branch:
            by_branch.setdefault(item.pr_branch, []).append(item)
    return by_pr, by_branch


def _linked_items(
    by_pr: Mapping[int, Sequence[Item]],
    by_branch: Mapping[str, Sequence[Item]],
    by_id: Mapping[str, Item],
    number: int,
    branch: str,
    body: str,
) -> list[Item]:
    """The items that claim a PR: recorded URL first, then branch, then body.

    Precedence is deliberate: a recorded URL is authoritative, a branch is a
    repair-card convention, and the body's ``Support-track work for `<id>``` is
    the last resort for an item that lost its PR field. No result means the
    caller fails closed as an unknown owner.
    """
    candidates = list(by_pr.get(number, ()))
    if not candidates and branch:
        candidates = [
            item
            for item in by_branch.get(branch, ())
            if _item_pr_number(item) is None
        ]
    if not candidates and body:
        match = _PR_BODY_ITEM_RE.search(body)
        linked = by_id.get(match.group(1)) if match else None
        if (
            linked is not None
            and linked.kind is not ItemKind.MERGE_PR
            and _item_pr_number(linked) in (None, number)
        ):
            candidates = [linked]
    return candidates


def _owner_decision(
    candidates: list[Item],
    branch: str,
    *,
    head_sha: str = "",
    pool: Sequence[Item] = (),
    allow_retired_repair: bool = False,
) -> tuple[str, str, dict[str, Any]]:
    """The merge owner for one PR: ``(owner_id, basis, detail)`` or a skip reason.

    Fail-closed: a repair card whose turn is running, an ambiguous owner set, a newer attempt
    of the same work, an active/retired-for-other-reasons owning item, or no
    recorded owner all return ``""`` plus the skip reason. Content readiness is
    a separate path from ``done``: an item that is not actively authoring and
    whose live head is the commit it authored and validated is final even while
    the item waits on an unrelated gate or a deploy it cannot get without this
    merge. Shared by the queue pass and the blocked-job retry pass so the two
    can never disagree about who owns a PR. A blocked job that already has a
    done repair card on its branch may finish with that card as owner even when
    the original owner retired after queuing the merge.
    """
    repairs = [item for item in candidates if is_merge_repair(item)]
    active = next((item for item in repairs if _repair_owns_branch(item)), None)
    if active is not None:
        return "", "repair_active", {
            "fix_item_id": active.id,
            "stage": active.stage.value,
            "status": active.status.value,
        }
    done_fix = next(
        (
            item
            for item in repairs
            if item.status is ItemStatus.DONE and item.pr_branch == branch
        ),
        None,
    )
    if done_fix is None:
        done_fix = next(
            (
                item
                for item in repairs
                if item.pr_branch == branch
                and _repair_finished_on_branch(item, branch, head_sha)
            ),
            None,
        )
    owners = [item for item in candidates if not is_merge_repair(item)]
    if len(owners) > 1:
        return "", "owning_item_ambiguous", {
            "item_ids": [item.id for item in owners],
        }
    owner = owners[0] if owners else None
    if owner is None:
        if done_fix is None:
            return "", "owning_item_unknown", {}
        return done_fix.id, "merge_fix", {}
    newer = _newer_attempt(owner, pool)
    if newer is not None:
        return "", "superseded_by_newer_attempt", {
            "item_id": owner.id,
            "newer_item_id": newer.id,
        }
    if owner.status is ItemStatus.DONE:
        return owner.id, "item_done", {}
    if owner.status is ItemStatus.RETIRED:
        # Only the inclusion stage's own retirement PR lands a retirement;
        # an item retired for any other reason (an abandoned turn, a spend
        # escalation) must not auto-merge what its branch still carries,
        # unless a blocked merge job's repair card already landed the fix.
        owner_spec = owner.spec if isinstance(owner.spec, dict) else {}
        pr_title = str(owner_spec.get("pr_title") or "")
        if owner.pr_branch == branch and pr_title.startswith("Retire "):
            return owner.id, "item_retired", {}
        if allow_retired_repair and done_fix is not None:
            return done_fix.id, "merge_fix", {}
        return "", "owning_item_retired", {"item_id": owner.id}
    final, why = _content_final(owner, head_sha) if head_sha else (False, "pr_head_unknown")
    authoring = _authoring_active(owner)
    if final and not authoring:
        return owner.id, "content_final", {}
    if (
        why == "head_moved_since_authored"
        and not authoring
        and any(
            _repair_finished_on_branch(item, branch, head_sha)
            for item in repairs
        )
    ):
        # A completed merge-repair card landed a validated head on this PR;
        # the owner's authored commit is stale by design and must not pin the
        # merge job to the pre-repair head forever.
        return owner.id, "merge_fix", {}
    return "", "owning_item_active", {
        "item_id": owner.id,
        "stage": owner.stage.value,
        "status": owner.status.value,
        "content": why,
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
    """Record one deduplicated skip per PR/reason/block; ticks must not flood."""
    block_seq = str(detail.get("block_seq") or "")
    blocked_at = str(detail.get("blocked_at") or "")
    existing = db.list_recent_events(
        entity_type="pr",
        entity_id=str(number),
        event_type="pr.auto_merge_skipped",
        limit=200,
    )
    for event in existing:
        payload = event.payload if isinstance(event.payload, dict) else {}
        if str(payload.get("reason") or "") != reason:
            continue
        if str(payload.get("block_seq") or "") != block_seq:
            continue
        if str(payload.get("blocked_at") or "") != blocked_at:
            continue
        return
    db.append_event(
        "pr",
        str(number),
        "pr.auto_merge_skipped",
        actor=actor,
        payload={
            "pr_number": number,
            "reason": reason,
            "block_seq": block_seq,
            "blocked_at": blocked_at,
            **detail,
        },
    )


def auto_queue_merge_jobs(
    db: FactoryDB,
    *,
    views: Sequence[Mapping[str, Any]],
    lane_cap: int | None,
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
    items_by_pr, items_by_branch = _pr_item_index(all_items)
    items_by_id = {item.id: item for item in all_items}
    merge_jobs = {
        number: item
        for item in all_items
        if item.kind is ItemKind.MERGE_PR
        and (number := _pull_number(item.pr_url)) is not None
    }
    used = sum(1 for job in merge_jobs.values() if job.status in _LANE_STATUSES)
    free = None if lane_cap is None else max(0, int(lane_cap) - used)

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
            _linked_items(
                items_by_pr,
                items_by_branch,
                items_by_id,
                number,
                branch,
                str(view.get("body") or ""),
            ),
            branch,
            head_sha=str(view.get("headRefOid") or ""),
            pool=all_items,
        )
        if not owner_id:
            skip(number, basis, **{**owner_detail, **detail})
            continue
        if free is not None and free <= 0:
            skip(number, "at_merge_lane_limit", item_id=owner_id, **detail)
            continue
        try:
            job_state = db.request_pr_merge(
                number,
                requester=actor,
                source_item_id=owner_id,
                pr_url=str(view.get("url") or ""),
            )
        except ConflictError:
            report["raced"].append({"pr_number": number, "branch": branch})
            continue
        except Exception as exc:  # noqa: BLE001 - one bad PR must not stop the pass
            LOGGER.exception("auto-merge could not queue PR #%s", number)
            skip(number, "merge_request_failed", error=str(exc)[:200], **detail)
            continue
        if free is not None:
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


def _close_conflict_verdict_pr(
    db: FactoryDB,
    job: Item,
    merge: Mapping[str, Any],
    view: Mapping[str, Any],
    *,
    number: int,
    repo_dir: Path | None,
    gh_bin: str,
    actor: str,
) -> str | None:
    """Close an open PR whose job already carries a conflict verdict.

    ``None`` when the record is already terminal; ``""`` when this call closed
    the live PR and recorded it; otherwise the failure detail to retry later.
    """
    pr_url = str(view.get("url") or merge.get("pr_url") or job.pr_url or "")
    repo = pr_slug(pr_url)
    record = db.pull_request(repo, number) if repo else None
    if record is not None and str(record.get("state") or "") in PR_TERMINAL_STATES:
        return None
    blocker = merge.get("blocker") if isinstance(merge.get("blocker"), dict) else {}
    paths = [
        str(path)
        for path in (blocker.get("paths") or merge.get("conflict_paths") or [])
        if str(path).strip()
    ]
    if not mb.live_conflict(view) or str(blocker.get("class") or "") != "conflict" or not paths:
        return None
    signature = str(merge.get("conflict_signature") or merge.get("signature") or "")
    base_sha = str(merge.get("base_sha") or "")
    comment = (
        f"Closed automatically: the repair loop could not clear this verified "
        f"conflict (signature `{signature[:12]}`, base `{base_sha[:12]}`, "
        f"paths: {', '.join(paths[:12])})."
    )
    try:
        _close_pull_request(number, comment, repo_dir=repo_dir, gh_bin=gh_bin)
    except Exception as exc:  # noqa: BLE001 - one PR must not stop the pass
        return f"{type(exc).__name__}: {exc}"[:200]
    if repo:
        try:
            db.close_pull_request(
                repo, number, state="closed", reason="conflict_verdict", actor=actor
            )
        except Exception as exc:  # noqa: BLE001 - one PR must not stop the pass
            return f"{type(exc).__name__}: {exc}"[:200]
    return ""


def _legacy_auto_retry_blocked_merges(
    db: FactoryDB,
    *,
    views: Sequence[Mapping[str, Any]],
    actor: str = "policy",
    max_auto_retries: int = MAX_AUTO_MERGE_RETRIES,
    batch: RepairBatchConfig | None = None,
    repo_dir: Path | None = None,
    gh_bin: str = "",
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
    report: dict[str, Any] = {
        "retried": [],
        "skipped": [],
        "raced": [],
        "escalated": [],
        "closed": [],
    }
    from autofactory import resolver as resolver_mod

    view_by_number: dict[int, Mapping[str, Any]] = {}
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            view_by_number[number] = view
    all_items = db.list_items()
    items_by_pr, items_by_branch = _pr_item_index(all_items)
    items_by_id = {item.id: item for item in all_items}
    blocked_jobs: list[Item] = []
    for item in all_items:
        if item.kind is ItemKind.MERGE_PR and item.status is ItemStatus.BLOCKED:
            blocked_jobs.append(item)

    def skip(number: int, reason: str, **detail: Any) -> None:
        _skip_event(db, number, reason, actor=actor, detail=detail)
        report["skipped"].append({"pr_number": number, "reason": reason, **detail})

    # A conflict verdict written without a checkout (or by an older wait sweep)
    # left the live PR open, which kept the merge job skipped forever. Close any
    # such PR now, including parked jobs an operator already evicted, but only
    # while the job still waits and the live PR is still conflicted: a requeued
    # job carrying a stale verdict must not be closed mid-merge.
    for job in all_items:
        if job.kind is not ItemKind.MERGE_PR:
            continue
        if job.stage in {Stage.DONE, Stage.RETIRED} or job.status not in {
            ItemStatus.BLOCKED,
            ItemStatus.PARKED,
        }:
            continue
        spec = job.spec if isinstance(job.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if not merge.get("conflict_verdict"):
            continue
        number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
        if number <= 0:
            continue
        view = view_by_number.get(number)
        if view is None or str(view.get("state") or "").upper() != "OPEN":
            continue
        if _pr_record_state(view) != "conflicted":
            continue
        error = _close_conflict_verdict_pr(
            db,
            job,
            merge,
            view,
            number=number,
            repo_dir=repo_dir,
            gh_bin=gh_bin,
            actor=actor,
        )
        if error:
            skip(
                number,
                "pr_conflict_verdict_close_failed",
                merge_item_id=job.id,
                error=error,
            )
        elif error == "":
            report["closed"].append(
                {"pr_number": number, "merge_item_id": job.id, "reason": "conflict_verdict"}
            )

    for job in sorted(blocked_jobs, key=lambda row: row.updated_at):
        spec = job.spec if isinstance(job.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
        if number <= 0:
            continue
        if merge.get("conflict_verdict"):
            skip(number, "pr_conflict_verdict", merge_item_id=job.id)
            continue
        if merge.get("escalated"):
            # The owner holds the choice; a decided gate is applied elsewhere.
            skip(number, "retry_escalated", merge_item_id=job.id)
            continue
        if resolver_mod.merge_queue_case_active(db, merge):
            # A live queue-ejection resolver case owns the block.
            skip(number, "queue_resolver_case", merge_item_id=job.id)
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
                    db,
                    job,
                    merge,
                    title=title,
                    output=reason,
                    actor=actor,
                    reason=reason,
                    batch=batch,
                )
                try:
                    # Pin the card to this job: a batch member that is not the
                    # card's first PR has no per-PR id to fall back to.
                    db.update_item(
                        job.id,
                        actor=actor,
                        spec={**spec, "merge": {**merge, "fix_item_id": created}},
                    )
                except ConflictError:
                    pass
                skip(
                    number,
                    "retry_repair_created",
                    merge_item_id=job.id,
                    fix_item_id=created,
                )
            else:
                skip(number, "retry_repair_missing", merge_item_id=job.id)
            continue
        if _merge_requester(merge) == "operator":
            # t11: an operator Merge-button job is eligible on the PR's own
            # safety rules even when the policy owner gate no longer passes.
            owner_id = str(merge.get("source_item_id") or job.id)
            basis = "operator_merge_request"
            owner_detail = {}
        else:
            owner_id, basis, owner_detail = _owner_decision(
                _linked_items(
                    items_by_pr,
                    items_by_branch,
                    items_by_id,
                    number,
                    branch,
                    str(view.get("body") or ""),
                ),
                branch,
                head_sha=str(view.get("headRefOid") or ""),
                pool=all_items,
                allow_retired_repair=True,
            )
        if owner_id:
            record_repo = pr_slug(str(view.get("url") or ""))
            record = db.pull_request(record_repo, number) if record_repo else None
            evidence = _pr_repair_exhausted(db, job, merge, record, view, repair)
            if evidence is not None:
                if not merge.get("escalated"):
                    try:
                        _escalate_exhausted_pr(
                            db,
                            job,
                            merge,
                            record,
                            evidence,
                            owner_id=owner_id,
                            actor=actor,
                            repo_dir=repo_dir,
                            gh_bin=gh_bin,
                        )
                    except Exception as exc:  # noqa: BLE001 - one bad job must not stop the pass
                        skip(
                            number,
                            "retry_escalation_failed",
                            merge_item_id=job.id,
                            error=f"{type(exc).__name__}: {exc}"[:200],
                        )
                        continue
                    report["escalated"].append(
                        {
                            "pr_number": number,
                            "merge_item_id": job.id,
                            "conditions": list(evidence.get("conditions") or []),
                        }
                    )
                skip(number, "retry_escalated", merge_item_id=job.id)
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
        if mergeable != "MERGEABLE":
            skip(
                number,
                "retry_pr_not_mergeable",
                merge_item_id=job.id,
                branch=branch,
                mergeable=mergeable or "unknown",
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
        if not owner_id:
            skip(number, basis, merge_item_id=job.id, **owner_detail)
            continue
        fix_spec = repair.spec if isinstance(repair.spec, dict) else {}
        fix = fix_spec.get("merge_fix") if isinstance(fix_spec.get("merge_fix"), dict) else {}
        recorded_head = (
            str(repair_member(repair, number).get("head_sha") or "").strip()
            or repair_baseline_head(fix)
        )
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
            db.request_pr_merge(
                number,
                requester=actor,
                source_item_id=owner_id,
                pr_url=str(view.get("url") or ""),
            )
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


def auto_retry_blocked_merges(
    db: FactoryDB,
    *,
    views: Sequence[Mapping[str, Any]],
    actor: str = "policy",
    max_auto_retries: int = MAX_AUTO_MERGE_RETRIES,
    batch: RepairBatchConfig | None = None,
    repo_dir: Path | None = None,
    gh_bin: str = "",
) -> dict[str, Any]:
    """Re-arm a blocked merge job only with current-block evidence.

    ``flake``/``infra`` follow a bounded same-head transient path (checks green
    => re-arm without a repair card). Deterministic classes require a ready
    repair card bound to the current block, a moved head and green checks.
    ``UNKNOWN`` mergeability probes are bounded and never consumed or closed.
    Legacy conflict verdicts without live conflict proof are cleared and
    requeued, never closed.
    """
    report: dict[str, Any] = {
        "retried": [],
        "skipped": [],
        "raced": [],
        "escalated": [],
        "closed": [],
        "cleared": [],
    }
    view_by_number: dict[int, Mapping[str, Any]] = {}
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            view_by_number[number] = view
    all_items = db.list_items()
    items_by_pr, items_by_branch = _pr_item_index(all_items)
    items_by_id = {item.id: item for item in all_items}
    blocked_jobs = [
        item
        for item in all_items
        if item.kind is ItemKind.MERGE_PR and item.status is ItemStatus.BLOCKED
    ]
    current_block = {"seq": 0, "blocked_at": ""}

    def skip(number: int, reason: str, **detail: Any) -> None:
        detail.setdefault("block_seq", current_block["seq"])
        detail.setdefault("blocked_at", current_block["blocked_at"])
        _skip_event(db, number, reason, actor=actor, detail=detail)
        report["skipped"].append(
            {
                "pr_number": number,
                "reason": reason,
                "block_seq": current_block["seq"],
                "blocked_at": current_block["blocked_at"],
                **detail,
            }
        )

    def clear_verdict(job: Item, merge: Mapping[str, Any], number: int, why: str) -> None:
        from autofactory import waits as waits_mod

        waits_mod._clear_legacy_verdict(db, job, merge, actor, why=why)
        report["cleared"].append(
            {"pr_number": number, "merge_item_id": job.id, "reason": why}
        )

    # Legacy conflict verdicts are cleared unless they carry live proof. A
    # verified verdict with a live conflict still closes through the strict
    # close helper; a MERGEABLE/unknown PR never closes.
    for job in all_items:
        if job.kind is not ItemKind.MERGE_PR:
            continue
        if job.stage in {Stage.DONE, Stage.RETIRED} or job.status not in {
            ItemStatus.BLOCKED,
            ItemStatus.PARKED,
        }:
            continue
        spec = job.spec if isinstance(job.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if not merge.get("conflict_verdict"):
            continue
        if merge.get("queue_resolver_case"):
            continue
        number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
        if number <= 0:
            continue
        current_block["seq"] = int(merge.get("block_seq") or 0)
        current_block["blocked_at"] = str(merge.get("blocked_at") or "")
        view = view_by_number.get(number)
        if not merge.get("verified_conflict"):
            clear_verdict(job, merge, number, "legacy conflict verdict has no live proof")
            continue
        if view is None or str(view.get("state") or "").upper() != "OPEN":
            continue
        if not mb.live_conflict(view):
            clear_verdict(job, merge, number, "PR is no longer conflicting")
            continue
        error = _close_conflict_verdict_pr(
            db, job, merge, view, number=number, repo_dir=repo_dir, gh_bin=gh_bin,
            actor=actor,
        )
        if error:
            skip(number, "pr_conflict_verdict_close_failed", merge_item_id=job.id, error=error)
        elif error == "":
            report["closed"].append(
                {"pr_number": number, "merge_item_id": job.id, "reason": "conflict_verdict"}
            )

    for job in sorted(blocked_jobs, key=lambda row: row.updated_at):
        spec = job.spec if isinstance(job.spec, dict) else {}
        merge = dict(spec.get("merge") or {}) if isinstance(spec.get("merge"), dict) else {}
        number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
        if number <= 0:
            continue
        block_seq = int(merge.get("block_seq") or 0)
        blocked_at = str(merge.get("blocked_at") or "")
        if merge.get("conflict_verdict"):
            current_block["seq"] = block_seq
            current_block["blocked_at"] = blocked_at
            skip(number, "pr_conflict_verdict", merge_item_id=job.id)
            continue
        current_block["seq"] = block_seq
        current_block["blocked_at"] = blocked_at
        if merge.get("escalated"):
            skip(number, "retry_escalated", merge_item_id=job.id)
            continue
        from autofactory import resolver as resolver_mod

        if resolver_mod.merge_queue_case_active(db, merge):
            skip(number, "queue_resolver_case", merge_item_id=job.id)
            continue
        reason = str(merge.get("blocked_reason") or "")
        view = view_by_number.get(number)
        if view is None:
            skip(number, "retry_pr_not_open", merge_item_id=job.id)
            continue
        branch = str(view.get("headRefName") or "")
        state = str(view.get("state") or "").upper()
        draft = view.get("isDraft")
        if state not in {"OPEN", "CLOSED", "MERGED"} or not isinstance(draft, bool):
            skip(number, "retry_pr_state_unknown", merge_item_id=job.id, branch=branch)
            continue
        if state != "OPEN":
            skip(number, "retry_pr_not_open", merge_item_id=job.id, branch=branch)
            continue
        if draft:
            skip(number, "retry_pr_draft", merge_item_id=job.id, branch=branch)
            continue
        mergeable = str(view.get("mergeable") or "").upper()
        if mergeable == "UNKNOWN" or not mergeable:
            probed: Mapping[str, Any] | None = view
            if repo_dir is not None:
                from autofactory.pipeline import merge as merge_mod

                probed = merge_mod.probe_pr_merge_view(
                    gh_bin or "gh", number, repo_dir, attempts=3, delay_s=0.2
                )
                if probed is not None:
                    view = probed
                    branch = str(view.get("headRefName") or branch)
                    mergeable = str(view.get("mergeable") or "").upper()
            if mergeable == "UNKNOWN" or not mergeable:
                skip(
                    number,
                    "retry_pr_mergeable_unknown",
                    merge_item_id=job.id,
                    branch=branch,
                    defer_s=2.0,
                )
                continue
        blocker = merge.get("blocker") if isinstance(merge.get("blocker"), dict) else {}
        if not blocker:
            step = (
                "rebase"
                if "conflict" in reason.lower() or "rebase" in reason.lower()
                else ("ci" if "check" in reason.lower() or "ci" in reason.lower() else "local_gate")
            )
            blocker = mb.blocker_from_reason(
                reason,
                step=step,
                head_sha=str(view.get("headRefOid") or merge.get("head_sha") or ""),
                base_sha=str(merge.get("base_sha") or ""),
            )
        blocker_class = str(blocker.get("class") or "")
        live_conflict_block = (
            mergeable == "CONFLICTING"
            or str(view.get("mergeStateStatus") or "").upper() == "DIRTY"
        )
        if live_conflict_block:
            paths = [
                str(path)
                for path in (blocker.get("paths") or mb.paths_from_reason(reason))
                if str(path).strip()
            ]
            refreshed = mb.make_blocker(
                cls="conflict",
                source=str(blocker.get("source") or "wait"),
                reason=reason,
                paths=paths,
                head_sha=str(view.get("headRefOid") or merge.get("head_sha") or ""),
                base_sha=str(merge.get("base_sha") or ""),
            )
            if paths:
                try:
                    job = db.update_item(
                        job.id,
                        expected_version=job.version,
                        actor=actor,
                        spec={**spec, "merge": {**merge, "blocker": refreshed}},
                    )
                    merge = {**merge, "blocker": refreshed}
                    blocker = refreshed
                    blocker_class = "conflict"
                except ConflictError:
                    report["raced"].append({"pr_number": number, "merge_item_id": job.id})
                    continue
        elif mergeable != "MERGEABLE":
            skip(
                number,
                "retry_pr_not_mergeable",
                merge_item_id=job.id,
                branch=branch,
                mergeable=mergeable or "unknown",
            )
            continue
        fix_spec = dict(spec)
        merge_side = merge
        repair_id = str(merge.get("fix_item_id") or f"item-merge-fix-pr-{number}")
        repair = db.get_item(repair_id)
        if repair is None:
            # A block-scoped card may exist without fix_item_id after a race.
            for card in db.list_items():
                if card.stage is Stage.RETIRED:
                    continue
                fix = (
                    (card.spec or {}).get("merge_fix")
                    if isinstance(card.spec, dict)
                    else None
                )
                if (
                    isinstance(fix, dict)
                    and int(fix.get("pr_number") or 0) == number
                    and (block_seq <= 0 or int(fix.get("block_seq") or 0) == block_seq)
                ):
                    repair = card
                    repair_id = card.id
                    break
        # flake / infra: same-head green retry, no repair card, own budget.
        if blocker_class in {"flake", "infra"}:
            check_verdict, check_detail = check_rollup_verdict(view.get("statusCheckRollup"))
            if check_verdict != "green":
                skip(
                    number,
                    "retry_transient_check_not_green",
                    merge_item_id=job.id,
                    blocker_class=blocker_class,
                    checks=check_detail,
                )
                continue
            live_head = str(view.get("headRefOid") or merge.get("head_sha") or "")
            budget = merge.get("flake_retries") if isinstance(merge.get("flake_retries"), dict) else {}
            key = f"{block_seq}:{live_head}"
            used = int(budget.get(key) or 0)
            if used >= MAX_FLAKE_RETRIES:
                skip(
                    number,
                    "retry_flake_limit",
                    merge_item_id=job.id,
                    blocker_class=blocker_class,
                    flake_retries=used,
                    limit=MAX_FLAKE_RETRIES,
                )
                continue
            now = utc_now_iso()
            updated_merge = {
                **merge,
                "flake_retries": {**budget, key: used + 1},
                "wait_started_at": now,
                "wait_alerted_at": "",
                "last_retry_at": now,
                "escalated": False,
                "escalation_gate_id": "",
            }
            try:
                db.update_item(
                    job.id,
                    expected_version=job.version,
                    actor=actor,
                    spec={**spec, "merge": updated_merge},
                )
                db.request_pr_merge(
                    number,
                    requester=actor,
                    source_item_id=str(merge.get("source_item_id") or ""),
                    pr_url=str(view.get("url") or merge.get("pr_url") or ""),
                )
            except ConflictError:
                report["raced"].append({"pr_number": number, "merge_item_id": job.id})
                continue
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("transient retry could not re-arm PR #%s", number)
                skip(number, "retry_failed", merge_item_id=job.id, error=str(exc)[:200])
                continue
            payload = {
                "pr_number": number,
                "merge_item_id": job.id,
                "repair_item_id": "",
                "basis": "transient_cleared",
                "blocker_class": blocker_class,
                "retry": used + 1,
                "block_seq": block_seq,
                "blocked_at": blocked_at,
                "head_sha": live_head,
            }
            db.append_event(
                "pr", str(number), "pr.auto_merge_retried", actor=actor, payload=payload
            )
            report["retried"].append(payload)
            continue
        if repair is None:
            if blocker_class in {"conflict", "code_red", "gate_policy"} and _repair_worthy(reason):
                title = (
                    f"Rebase PR #{number}"
                    if blocker_class == "conflict" or "conflict" in reason.lower()
                    else (
                        f"Resolve recipe conservation on PR #{number}: "
                        "a new recipe needs a ranked retirement"
                        if blocker_class == "gate_policy"
                        and "conservation" in reason.lower()
                        else f"Fix failing CI on PR #{number}"
                    )
                )
                created = ensure_merge_fix_item(
                    db,
                    job,
                    merge,
                    title=title,
                    output=reason,
                    actor=actor,
                    reason=reason,
                    batch=batch,
                )
                try:
                    db.update_item(
                        job.id,
                        actor=actor,
                        spec={**spec, "merge": {**merge, "fix_item_id": created}},
                    )
                except ConflictError:
                    pass
                skip(
                    number,
                    "retry_repair_created",
                    merge_item_id=job.id,
                    fix_item_id=created,
                )
            else:
                skip(
                    number,
                    "retry_repair_missing",
                    merge_item_id=job.id,
                    blocker_class=blocker_class or "unknown",
                )
            continue
        if _merge_requester(merge) == "operator":
            # t11: an operator Merge-button job is eligible on the PR's own
            # safety rules even when the policy owner gate no longer passes.
            owner_id = str(merge.get("source_item_id") or job.id)
            basis = "operator_merge_request"
            owner_detail = {}
        else:
            owner_id, basis, owner_detail = _owner_decision(
                _linked_items(
                    items_by_pr,
                    items_by_branch,
                    items_by_id,
                    number,
                    branch,
                    str(view.get("body") or ""),
                ),
                branch,
                head_sha=str(view.get("headRefOid") or ""),
                pool=all_items,
                allow_retired_repair=True,
            )
        if not owner_id:
            if basis == "owning_item_active":
                now = utc_now_iso()
                try:
                    db.update_item(
                        job.id,
                        actor=actor,
                        spec={
                            **spec,
                            "merge": {
                                **merge,
                                "wait_started_at": now,
                                "last_retry_at": str(merge.get("last_retry_at") or ""),
                            },
                        },
                    )
                except ConflictError:
                    pass
            skip(
                number,
                "retry_repair_active" if basis == "repair_active" else basis,
                merge_item_id=job.id,
                **owner_detail,
            )
            continue
        if owner_id:
            record_repo = pr_slug(str(view.get("url") or ""))
            record = db.pull_request(record_repo, number) if record_repo else None
            verified_live = mb.live_conflict(view)
            evidence = _pr_repair_exhausted(
                db,
                job,
                {**merge, "verified_conflict": verified_live},
                record,
                view,
                repair,
                verified_conflict=verified_live,
            )
            if evidence is not None and not merge.get("escalated"):
                try:
                    _escalate_exhausted_pr(
                        db,
                        job,
                        merge,
                        record,
                        evidence,
                        owner_id=owner_id,
                        actor=actor,
                        repo_dir=repo_dir,
                        gh_bin=gh_bin,
                        verified_conflict=True,
                    )
                except Exception as exc:  # noqa: BLE001 - one bad job must not stop the pass
                    skip(
                        number,
                        "retry_escalation_failed",
                        merge_item_id=job.id,
                        error=f"{type(exc).__name__}: {exc}"[:200],
                    )
                    continue
                report["escalated"].append(
                    {
                        "pr_number": number,
                        "merge_item_id": job.id,
                        "conditions": list(evidence.get("conditions") or []),
                    }
                )
                skip(number, "retry_escalated", merge_item_id=job.id)
                continue
        if live_conflict_block:
            skip(
                number,
                "retry_pr_not_mergeable",
                merge_item_id=job.id,
                branch=branch,
                mergeable="CONFLICTING",
                blocker_class=blocker_class,
            )
            continue
        fix = (
            repair.spec.get("merge_fix")
            if isinstance(repair.spec, dict)
            and isinstance(repair.spec.get("merge_fix"), dict)
            else {}
        )
        card_block_seq = int(fix.get("block_seq") or 0)
        if block_seq > 0 and card_block_seq != block_seq:
            # An old-block or legacy card never counts: allocate a fresh
            # block-scoped card instead of silently retrying or tripping on
            # a missing head forever.
            created = ensure_merge_fix_item(
                db,
                job,
                merge,
                title=f"Repair PR #{number} after block {block_seq}",
                paths=[
                    str(path)
                    for path in (blocker.get("paths") or fix.get("paths") or [])
                    if str(path).strip()
                ],
                output=reason,
                actor=actor,
                reason=reason,
                batch=batch,
            )
            try:
                db.update_item(
                    job.id,
                    actor=actor,
                    spec={**spec, "merge": {**merge, "fix_item_id": created}},
                )
            except ConflictError:
                pass
            skip(
                number,
                "retry_repair_created",
                merge_item_id=job.id,
                fix_item_id=created,
                stale_fix_item_id=repair.id,
                stale_block_seq=card_block_seq,
            )
            continue
        active_repair = repair.stage in {
            Stage.BACKLOG, Stage.RESEARCHING, Stage.AUTHORING, Stage.VERIFYING
        } and repair.status in {ItemStatus.QUEUED, ItemStatus.RUNNING}
        if active_repair:
            skip(
                number,
                "retry_repair_active",
                merge_item_id=job.id,
                fix_item_id=repair.id,
                stage=repair.stage.value,
                status=repair.status.value,
            )
            continue
        terminal = repair.stage in {Stage.DONE, Stage.RETIRED} or repair.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }
        effective = fix.get("effective") is True or repair.status is ItemStatus.AWAITING_MERGE
        if not terminal and not effective:
            skip(
                number,
                "retry_repair_not_effective",
                merge_item_id=job.id,
                fix_item_id=repair.id,
                stage=repair.stage.value,
                status=repair.status.value,
            )
            continue
        if fix.get("effective") is False:
            skip(
                number,
                "retry_repair_ineffective",
                merge_item_id=job.id,
                fix_item_id=repair.id,
            )
            continue
        blocked_epoch = _iso_epoch(blocked_at)
        completed_at = str(fix.get("completed_at") or "")
        if block_seq > 0 and blocked_epoch and completed_at:
            if _iso_epoch(completed_at) and _iso_epoch(completed_at) < blocked_epoch:
                skip(
                    number,
                    "retry_repair_before_block",
                    merge_item_id=job.id,
                    fix_item_id=repair.id,
                    blocked_at=blocked_at,
                )
                continue
        blocked_event_at = _item_status_event_ts(db, job.id, "blocked")
        repair_event_at = _item_status_event_ts(db, repair.id, repair.status.value)
        if block_seq <= 0:
            if not blocked_event_at or not repair_event_at:
                skip(
                    number,
                    "retry_repair_unknown",
                    merge_item_id=job.id,
                    fix_item_id=repair.id,
                )
                continue
            if repair_event_at <= blocked_event_at:
                skip(
                    number,
                    "retry_repair_before_block",
                    merge_item_id=job.id,
                    fix_item_id=repair.id,
                    blocked_at=blocked_event_at,
                    repair_at=repair_event_at,
                )
                continue
        recorded_head = (
            str(repair_member(repair, number).get("head_sha") or "").strip()
            or repair_baseline_head(fix)
        )
        live_head = str(view.get("headRefOid") or "")
        check_verdict, check_detail = check_rollup_verdict(view.get("statusCheckRollup"))
        if not recorded_head:
            if block_seq > 0:
                created = ensure_merge_fix_item(
                    db,
                    job,
                    merge,
                    title=f"Repair PR #{number} (baseline missing)",
                    output=reason,
                    actor=actor,
                    reason=reason,
                    batch=batch,
                    force_new=True,
                )
                try:
                    db.update_item(
                        job.id,
                        actor=actor,
                        spec={**spec, "merge": {**merge, "fix_item_id": created}},
                    )
                except ConflictError:
                    pass
                report["skipped"].append(
                    {
                        "pr_number": number,
                        "reason": "retry_repair_recreated",
                        "fix_item_id": created,
                        "legacy_fix_item_id": repair.id,
                        "block_seq": block_seq,
                        "blocked_at": blocked_at,
                    }
                )
            else:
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
        now = utc_now_iso()
        lifetime = max(
            int(merge.get("auto_retries_lifetime") or 0), retries
        ) + 1
        try:
            # Spend the retry before re-arming: a crash between the two leaves a
            # consumed count, never an unbounded retry loop.
            db.update_item(
                job.id,
                actor=actor,
                spec={
                    **spec,
                    "merge": {
                        **merge,
                        "auto_retries": retries + 1,
                        "auto_retries_lifetime": lifetime,
                        "last_retry_at": now,
                        "wait_started_at": now,
                        "wait_alerted_at": "",
                    },
                },
            )
            db.request_pr_merge(
                number,
                requester=actor,
                source_item_id=owner_id,
                pr_url=str(view.get("url") or ""),
            )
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
            "auto_retries_lifetime": lifetime,
            "block_seq": block_seq,
            "blocked_at": blocked_at,
            "repair_at": repair_event_at,
        }
        db.append_event("pr", str(number), "pr.auto_merge_retried", actor=actor, payload=payload)
        report["retried"].append(payload)
    return report


def _repair_pr_number(item: Item) -> int | None:
    """The PR a merge-repair card targets."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    fix = spec.get("merge_fix") if isinstance(spec.get("merge_fix"), dict) else {}
    try:
        number = int(fix.get("pr_number") or 0)
    except (TypeError, ValueError):
        number = 0
    return number or _pull_number(item.pr_url)


def _repair_closed_state(item: Item, closed: Mapping[int, str]) -> str:
    """The closed state only when every PR a repair card targets is gone.

    A batch card keeps working its open members after one lands; only a card
    whose whole batch closed or merged is refused dispatch.
    """
    numbers = repair_member_numbers(item)
    if not numbers:
        number = _repair_pr_number(item)
        numbers = [number] if number else []
    states = [str(closed.get(number) or "").upper() for number in numbers]
    if not numbers or not all(state in {"CLOSED", "MERGED"} for state in states):
        return ""
    return "CLOSED" if "CLOSED" in states else "MERGED"


def _merge_job_repair(db: FactoryDB, merge: Mapping[str, Any], number: int) -> Item | None:
    for fix_id in (str(merge.get("fix_item_id") or ""), f"item-merge-fix-pr-{number}"):
        if not fix_id:
            continue
        item = db.get_item(fix_id)
        if item is not None and is_merge_repair(item):
            return item
    return None


def _queue_ready(view: Mapping[str, Any]) -> bool:
    """The live PR admits a merge-queue arm: mergeable, armable state, all green."""
    return (
        str(view.get("mergeable") or "").upper() == "MERGEABLE"
        and str(view.get("mergeStateStatus") or "").upper() in _QUEUE_ARM_STATES
        and check_rollup_verdict(view.get("statusCheckRollup"))[0] == "green"
    )


def _merge_requester(merge: Mapping[str, Any]) -> str:
    """Who requested this merge job: ``policy`` auto-queue or an operator click."""
    return str(merge.get("requester") or "policy")


def _retry_block_reason(
    db: FactoryDB,
    job: Item,
    merge: Mapping[str, Any],
    repair: Item | None,
    view: Mapping[str, Any],
    owner_id: str,
) -> tuple[str, str]:
    """``(action, reason)`` for an open PR whose merge job is blocked."""
    if merge.get("conflict_verdict"):
        return "wait", "conflict_verdict"
    if merge.get("escalated"):
        # The owner holds the choice: never re-arm, never open another card.
        return "wait", "escalated_to_owner"
    from autofactory import resolver as resolver_mod

    if resolver_mod.merge_queue_case_active(db, merge):
        # The live resolver case owns an exhausted queue ejection; reconcile
        # must neither spawn a repair card nor re-queue the PR.
        return "wait", "queue_resolver_case"
    if repair is not None and _repair_owns_branch(repair):
        return "repair", "repair_active"
    reason = str(merge.get("blocked_reason") or "")
    if repair is None:
        if _repair_worthy(reason):
            return "repair", "repair_pending"
        if owner_id and _ARM_TIMEOUT_BLOCK_RE.search(reason) and _queue_ready(view):
            return "queue", "stale_merge_block"
        return "wait", "merge_blocked"
    terminal = repair.stage in {Stage.DONE, Stage.RETIRED} or repair.status in {
        ItemStatus.DONE,
        ItemStatus.RETIRED,
    }
    if not terminal:
        if owner_id and _queue_ready(view):
            return "queue", "repair_not_running"
        return "wait", "repair_inactive"
    if str(view.get("mergeable") or "").upper() != "MERGEABLE":
        return "wait", "retry_pr_not_mergeable"
    if not owner_id:
        return "wait", "retry_owner_ineligible"
    blocked_at = _item_status_event_ts(db, job.id, "blocked")
    repair_at = _item_status_event_ts(db, repair.id, repair.status.value)
    if not blocked_at or not repair_at:
        return "wait", "retry_repair_unknown"
    if repair_at <= blocked_at:
        return "wait", "retry_repair_before_block"
    fix_spec = repair.spec if isinstance(repair.spec, dict) else {}
    fix = fix_spec.get("merge_fix") if isinstance(fix_spec.get("merge_fix"), dict) else {}
    number = int(view.get("number") or merge.get("pr_number") or 0)
    recorded_head = (
        str(repair_member(repair, number).get("head_sha") or "").strip()
        or repair_baseline_head(fix)
    )
    live_head = str(view.get("headRefOid") or "")
    if not recorded_head:
        return "wait", "retry_repair_head_unknown"
    if not live_head or live_head == recorded_head:
        return "wait", "retry_repair_head_unchanged"
    verdict, _detail = check_rollup_verdict(view.get("statusCheckRollup"))
    if verdict != "green":
        return "wait", "retry_repair_check_not_green"
    if int(merge.get("auto_retries") or 0) >= MAX_AUTO_MERGE_RETRIES:
        return "wait", "retry_limit"
    return "repair", "retry_pending"


def _pr_repair_exhausted(
    db: FactoryDB,
    job: Item,
    merge: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    view: Mapping[str, Any],
    repair: Item | None,
    *,
    verified_conflict: bool = False,
) -> dict[str, Any] | None:
    """The conflict evidence when a blocked PR's repair loop cannot progress.

    Requires a structured ``conflict`` blocker and explicit live-conflict
    verification; a bare clock or an unverified legacy reason never closes.
    Four independent conditions prove the loop is stuck: C1 the same paths came
    back after a repair ran; C2 the repair card's own gate failed twice; C3 the
    retry bound is spent with the live head still the recorded one; C4 the card
    is terminal and the head never moved.
    """
    if job.status not in _MERGE_JOB_WAITING_STATUSES:
        return None
    if repair is not None and repair.status in _LANE_STATUSES:
        return None
    blocker = merge.get("blocker") if isinstance(merge.get("blocker"), Mapping) else {}
    if str(blocker.get("class") or "") != "conflict":
        return None
    verified = bool(
        verified_conflict
        or merge.get("verified_conflict")
        or blocker.get("verified_conflict")
    )
    if not verified:
        return None
    paths = [
        str(path).strip()
        for path in (blocker.get("paths") or [])
        if str(path).strip()
    ]
    if not paths:
        return None
    reason = str(merge.get("blocked_reason") or blocker.get("reason") or "")
    number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
    live_head = str(view.get("headRefOid") or "")
    signature = str(merge.get("conflict_signature") or blocker.get("signature") or "")
    previous = str(merge.get("previous_conflict_signature") or "")
    first_blocked_at = str(merge.get("first_blocked_at") or merge.get("blocked_at") or "")
    runs = db.list_stage_runs(item_id=repair.id) if repair is not None else []
    ran_since_block = bool(first_blocked_at) and any(
        str(run.started_at) >= first_blocked_at for run in runs
    )
    failed_runs = [
        run
        for run in runs
        if str(run.error_class or "") in {"validation_failed", "hygiene_error"}
    ]
    fix_spec = repair.spec if repair is not None and isinstance(repair.spec, dict) else {}
    fix = fix_spec.get("merge_fix") if isinstance(fix_spec.get("merge_fix"), dict) else {}
    recorded_head = ""
    if repair is not None:
        recorded_head = str(
            repair_member(repair, number).get("head_sha") or ""
        ).strip() or repair_baseline_head(fix)
    job_head = str(merge.get("head_sha") or "")
    if not recorded_head:
        recorded_head = job_head
    terminal = repair is not None and (
        repair.stage in {Stage.DONE, Stage.RETIRED}
        or repair.status
        in {ItemStatus.DONE, ItemStatus.RETIRED, ItemStatus.PARKED}
    )
    retries = int(merge.get("auto_retries") or 0)
    conditions = {
        "C1_recurrence": bool(signature) and signature == previous and ran_since_block,
        "C2_fix_gate_failed_twice": len(failed_runs) >= 2,
        "C3_retry_bound_head_unchanged": (
            retries >= MAX_AUTO_MERGE_RETRIES
            and bool(recorded_head)
            and live_head == recorded_head
        ),
        "C4_terminal_card_head_frozen": (
            terminal and bool(live_head) and bool(job_head) and live_head == job_head
        ),
    }
    hit = sorted(name for name, fired in conditions.items() if fired)
    if not hit:
        return None
    return {
        "pr_number": number,
        "paths": paths,
        "excerpt": reason[:800],
        "head_sha": live_head,
        "base_sha": str(merge.get("base_sha") or blocker.get("base_sha") or ""),
        "blocked_reason": reason[:1000],
        "signature": signature,
        "previous_signature": previous,
        "auto_retries": retries,
        "repair_attempts": int((record or {}).get("repair_attempts") or 0),
        "failed_fix_runs": {
            "count": len(failed_runs),
            "classes": sorted({str(run.error_class or "") for run in failed_runs}),
        },
        "fix_item_id": repair.id if repair is not None else str(merge.get("fix_item_id") or ""),
        "first_blocked_at": first_blocked_at,
        "conditions": hit,
        "verified_conflict": True,
        "live_view": {
            "state": str(view.get("state") or ""),
            "mergeable": str(view.get("mergeable") or ""),
            "mergeStateStatus": str(view.get("mergeStateStatus") or ""),
            "head_sha": live_head,
        },
        "blocker": dict(blocker),
    }


def _escalate_exhausted_pr(
    db: FactoryDB,
    job: Item,
    merge: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    evidence: Mapping[str, Any],
    *,
    owner_id: str,
    actor: str,
    repo_dir: Path | None = None,
    gh_bin: str = "",
    verified_conflict: bool = False,
) -> dict[str, Any]:
    """Close a PR whose verified conflict repair loop cannot progress.

    Closing is allowed only with a structured conflict blocker, real paths, a
    live CONFLICTING/DIRTY proof and the C1-C4 exhaustion evidence; every other
    path escalates instead.
    """
    number = int(evidence.get("pr_number") or 0)
    conflict = dict(evidence)
    blocker = (
        conflict.get("blocker")
        if isinstance(conflict.get("blocker"), Mapping)
        else (merge.get("blocker") if isinstance(merge.get("blocker"), Mapping) else {})
    )
    live = conflict.get("live_view") if isinstance(conflict.get("live_view"), Mapping) else {}
    paths = [
        str(path).strip()
        for path in (conflict.get("paths") or blocker.get("paths") or [])
        if str(path).strip()
    ]
    verified = bool(
        verified_conflict
        or conflict.get("verified_conflict")
        or merge.get("verified_conflict")
    )
    live_conflict = (
        str(live.get("mergeable") or "").upper() == "CONFLICTING"
        or str(live.get("mergeStateStatus") or "").upper() == "DIRTY"
    )
    if (
        not verified
        or str(blocker.get("class") or "") != "conflict"
        or not paths
        or not live_conflict
        or not list(conflict.get("conditions") or [])
    ):
        raise ValueError(
            f"refusing to close PR #{number} without verified live conflict evidence"
        )
    signature = str(conflict.get("signature") or "")
    retries = int(conflict.get("auto_retries") or 0)
    failed = int((conflict.get("failed_fix_runs") or {}).get("count") or 0)
    base_sha = str(conflict.get("base_sha") or "")
    comment = (
        f"Closed automatically: the repair loop could not clear this verified "
        f"conflict (signature `{signature[:12]}`, base `{base_sha[:12]}`, "
        f"{retries} auto-retr(ies), {failed} failed repair run(s); "
        f"mergeable `{str(live.get('mergeable') or '')}`, "
        f"state `{str(live.get('mergeStateStatus') or '')}`). "
        f"Paths: {', '.join(paths)}."
    )
    _close_pull_request(number, comment, repo_dir=repo_dir, gh_bin=gh_bin)
    repo = str((record or {}).get("repo") or "")
    if not repo:
        repo = pr_slug(str(merge.get("pr_url") or job.pr_url or ""))
    if repo:
        db.close_pull_request(
            repo, number, state="closed", reason="conflict_verdict", actor=actor
        )
    repair_id = str(
        conflict.get("fix_item_id")
        or merge.get("fix_item_id")
        or f"item-merge-fix-pr-{number}"
    )
    repair = db.get_item(repair_id)
    if (
        repair is not None
        and repair.stage not in {Stage.DONE, Stage.RETIRED}
        and repair.status not in {ItemStatus.DONE, ItemStatus.RETIRED}
    ):
        try:
            db.transition_item(
                repair.id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                expected_version=repair.version,
                actor=actor,
                reason="PR conflict verdict: the repair loop exhausted its bound"[:300],
                allow_pending_gates=True,
            )
        except (ConflictError, InvalidTransitionError):
            pass
    spec = job.spec if isinstance(job.spec, dict) else {}
    db.update_item(
        job.id,
        actor=actor,
        spec={
            **spec,
            "merge": {
                **dict(merge),
                "conflict_verdict": True,
                "verified_conflict": True,
                "conflict_signature": signature,
                "blocker": dict(blocker),
            },
        },
    )
    payload = {
        "verdict": "conflict_verdict",
        "pr_number": number,
        "owner_item_id": owner_id,
        "merge_item_id": job.id,
        "fix_item_id": repair_id,
        "conditions": list(conflict.get("conditions") or []),
        "signature": signature,
        "base_sha": base_sha,
        "paths": paths,
        "blocked_reason": str(conflict.get("blocked_reason") or ""),
        "verified_conflict": True,
        "blocker": dict(blocker),
        "live_mergeable": str(live.get("mergeable") or ""),
        "live_merge_state": str(live.get("mergeStateStatus") or ""),
    }
    db.append_event("pr", str(number), "pr.conflict_verdict", actor=actor, payload=payload)
    return payload


def open_pr_escalation_gate(
    db: FactoryDB,
    job: Item,
    merge: Mapping[str, Any],
    *,
    owner_id: str = "",
    actor: str = "policy",
    blocker: Mapping[str, Any] | None = None,
    live_view: Mapping[str, Any] | None = None,
    repo: str = "",
) -> tuple[Gate | None, bool]:
    """Open or reuse the single owner escalation gate for ``(pr, block_seq)``."""
    number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
    if number <= 0:
        return None, False
    block_seq = int(merge.get("block_seq") or 0)
    gate_id = f"gate-pr-escalation-{number}-b{block_seq}"
    existing = db.get_gate(gate_id)
    if existing is not None:
        return existing, False
    owner = db.get_item(owner_id) if owner_id else None
    if (
        owner is None
        or owner.kind is ItemKind.MERGE_PR
        or owner.stage in TERMINAL_STAGES
    ):
        owner = job
    for gate in db.list_gates(item_id=owner.id, gate_type=GateType.FAILURE_TRIAGE):
        if gate.status not in {GateStatus.PENDING, GateStatus.DEFERRED}:
            continue
        details = gate.details if isinstance(gate.details, dict) else {}
        escalation = (
            details.get("pr_escalation")
            if isinstance(details.get("pr_escalation"), dict)
            else {}
        )
        if int(escalation.get("pr_number") or 0) != number:
            continue
        if int(details.get("block_seq") or escalation.get("block_seq") or 0) != block_seq:
            continue
        return gate, False
    blocker_ev = dict(blocker or merge.get("blocker") or {})
    if not blocker_ev:
        blocker_ev = {
            "class": "unknown",
            "source": "wait",
            "reason": str(merge.get("blocked_reason") or ""),
            "paths": [],
        }
    paths = [
        str(path).strip()
        for path in (blocker_ev.get("paths") or [])
        if str(path).strip()
    ]
    live = live_view if isinstance(live_view, Mapping) else {}
    reason = str(merge.get("blocked_reason") or blocker_ev.get("reason") or "")
    evidence = {
        "pr_number": number,
        "paths": paths,
        "excerpt": reason[:800],
        "head_sha": str(blocker_ev.get("head_sha") or merge.get("head_sha") or ""),
        "base_sha": str(blocker_ev.get("base_sha") or merge.get("base_sha") or ""),
        "blocked_reason": reason[:1000],
        "signature": str(
            merge.get("conflict_signature") or blocker_ev.get("signature") or ""
        ),
        "previous_signature": str(merge.get("previous_conflict_signature") or ""),
        "auto_retries": int(merge.get("auto_retries") or 0),
        "repair_attempts": int(merge.get("repair_attempts") or 0),
        "failed_fix_runs": {"count": 0, "classes": []},
        "fix_item_id": str(merge.get("fix_item_id") or ""),
        "first_blocked_at": str(
            merge.get("first_blocked_at") or merge.get("blocked_at") or ""
        ),
        "conditions": [],
        "verified_conflict": False,
        "blocker": blocker_ev,
        "live_view": {
            "state": str(live.get("state") or ""),
            "mergeable": str(live.get("mergeable") or ""),
            "mergeStateStatus": str(live.get("mergeStateStatus") or ""),
        },
        "block_seq": block_seq,
    }
    if not repo:
        repo = pr_slug(str(merge.get("pr_url") or job.pr_url or ""))
    summary = (
        f"PR #{number} merge wait deadline: {mb.blocker_summary(blocker_ev)}"
    )[:300]
    details = {
        "boundary": "structural_change",
        "decision_kind": "structural_change",
        "support_class": "owner",
        "agent_options": list(PR_ESCALATION_OPTIONS),
        "conflict": evidence,
        "pr_escalation": {
            "pr_number": number,
            "repo": repo,
            "block_seq": block_seq,
        },
        "block_seq": block_seq,
        "question": "Retry the merge, reject and close the PR, or reject and leave it open?",
    }
    created = False
    try:
        gate = db.open_gate(
            owner.id,
            GateType.FAILURE_TRIAGE,
            summary,
            details=details,
            gate_id=gate_id,
            actor=actor,
            pause_item=False,
        )
        created = gate is not None
    except ConflictError:
        gate = db.get_gate(gate_id)
    return gate, created


def escalate_merge_wait(
    db: FactoryDB,
    job: Item,
    merge: Mapping[str, Any],
    *,
    actor: str,
    blocker: Mapping[str, Any] | None = None,
    live_view: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Open/reuse the owner gate, persist escalation state, emit one alert."""
    number = int(merge.get("pr_number") or _pull_number(job.pr_url) or 0)
    if number <= 0:
        return None
    block_seq = int(merge.get("block_seq") or 0)
    gate, _created = open_pr_escalation_gate(
        db,
        job,
        merge,
        owner_id=str(merge.get("source_item_id") or ""),
        actor=actor,
        blocker=blocker,
        live_view=live_view,
    )
    if gate is None:
        return None
    now = utc_now_iso()
    already_alerted = (
        bool(merge.get("wait_alerted_at"))
        and int(merge.get("escalation_block_seq") or block_seq) == block_seq
    )
    updated = {
        **dict(merge),
        "escalated": True,
        "escalation_gate_id": gate.id,
        "escalation_block_seq": block_seq,
        "wait_alerted_at": str(merge.get("wait_alerted_at") or now),
    }
    spec = dict(job.spec) if isinstance(job.spec, dict) else {}
    try:
        db.update_item(
            job.id,
            actor=actor,
            spec={**spec, "merge": updated},
        )
    except Exception:  # noqa: BLE001 - gate exists; alert can retry next tick
        pass
    repo = pr_slug(str(merge.get("pr_url") or job.pr_url or ""))
    if repo:
        try:
            db.update_pull_request(repo, number, escalation_gate_id=gate.id)
        except Exception:  # noqa: BLE001
            pass
    if not already_alerted:
        blocker_ev = blocker if isinstance(blocker, Mapping) else updated.get("blocker")
        db.append_event(
            "pr",
            str(number),
            "pr.wait_deadline_alert",
            actor=actor,
            payload={
                "pr_number": number,
                "merge_item_id": job.id,
                "gate_id": gate.id,
                "block_seq": block_seq,
                "blocker": dict(blocker_ev) if isinstance(blocker_ev, Mapping) else {},
                "summary": gate.summary,
            },
        )
    return updated


def _apply_pr_escalations(
    db: FactoryDB,
    *,
    repo_dir: Path | None,
    gh_bin: str,
    actor: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply exactly one chosen option per decided PR escalation, once.

    Absent an option, APPROVED means ``approve`` and REJECTED means
    ``reject-and-close``. The gate is annotated once applied, so a repeated
    pass is a no-op.
    """
    report: dict[str, Any] = {"applied": [], "errors": []}
    if dry_run:
        return report
    for gate in db.list_gates(gate_type=GateType.FAILURE_TRIAGE):
        if gate.status not in {GateStatus.APPROVED, GateStatus.REJECTED}:
            continue
        details = gate.details if isinstance(gate.details, dict) else {}
        conflict = details.get("conflict") if isinstance(details.get("conflict"), dict) else {}
        number = int(conflict.get("pr_number") or 0)
        if number <= 0 or details.get("pr_escalation_applied"):
            continue
        option = str(details.get("chosen_option") or "").strip()
        option = _PR_OPTION_ALIASES.get(option, option)
        if option not in PR_ESCALATION_OPTIONS:
            option = "retry" if gate.status is GateStatus.APPROVED else "reject-and-close"
        repo = str(
            (details.get("pr_escalation") or {}).get("repo")
            if isinstance(details.get("pr_escalation"), dict)
            else ""
        )
        try:
            entry = _apply_pr_escalation(
                db,
                gate,
                option,
                number,
                repo,
                conflict,
                repo_dir=repo_dir,
                gh_bin=gh_bin,
                actor=actor,
            )
        except Exception as exc:  # noqa: BLE001 - one bad gate must not stop the pass
            report["errors"].append(
                f"gate {gate.id} PR #{number}: {type(exc).__name__}: {exc}"
            )
            continue
        db.annotate_gate(
            gate.id,
            "pr_escalation_applied",
            {"option": option, "pr_number": number, "at": utc_now_iso()},
        )
        report["applied"].append(entry)
    return report


def _apply_pr_escalation(
    db: FactoryDB,
    gate: Gate,
    option: str,
    number: int,
    repo: str,
    conflict: Mapping[str, Any],
    *,
    repo_dir: Path | None,
    gh_bin: str,
    actor: str,
) -> dict[str, Any]:
    """Carry out one owner choice on the PR and its merge job."""
    job = db.get_item(f"item-merge-pr-{number}")
    spec = job.spec if job is not None and isinstance(job.spec, dict) else {}
    merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
    record = db.pull_request(repo, number) if repo else None
    if record is None:
        repo = str(merge.get("pr_url") and pr_slug(str(merge["pr_url"])) or "")
    note = str(gate.decision_note or "")[:1000]
    payload = {"pr_number": number, "option": option, "gate_id": gate.id, "note": note}
    blocker = (
        conflict.get("blocker")
        if isinstance(conflict.get("blocker"), Mapping)
        else (merge.get("blocker") if isinstance(merge.get("blocker"), Mapping) else {})
    )
    if option == "retry":
        if job is None:
            raise ValueError(f"no merge job exists for PR #{number}")
        now = utc_now_iso()
        db.update_item(
            job.id,
            actor=actor,
            spec={
                **spec,
                "merge": {
                    **merge,
                    "conflict_verdict": False,
                    "verified_conflict": False,
                    "escalated": False,
                    "escalation_gate_id": "",
                    "escalation_decision": "retry",
                    "escalation_note": note,
                    # Grant exactly one current-block retry slot and reset the clock.
                    "auto_retries": max(0, MAX_AUTO_MERGE_RETRIES - 1),
                    "wait_started_at": now,
                    "wait_alerted_at": "",
                    "last_retry_at": now,
                },
            },
        )
        db.request_pr_merge(
            number,
            requester=actor,
            source_item_id=str(merge.get("source_item_id") or gate.item_id),
            pr_url=str(merge.get("pr_url") or (job.pr_url if job else "") or ""),
        )
        db.append_event("pr", str(number), "pr.escalation_approved", actor=actor, payload=payload)
        return {**payload, "merge_item_id": job.id}
    if option == "reject-and-close":
        # Comment carries the real blocker evidence; never fabricates a conflict.
        reason = str(conflict.get("blocked_reason") or blocker.get("reason") or "")
        signature = str(
            conflict.get("signature") or blocker.get("signature") or ""
        )
        details_text = (
            f"blocker `{mb.blocker_summary(blocker)}`; reason: {reason[:500]}; "
            f"paths: {', '.join(str(p) for p in conflict.get('paths') or blocker.get('paths') or []) or 'none'}"
        )
        if signature:
            details_text += f"; signature `{signature[:12]}`"
        comment = f"Closed by the owner after the merge wait deadline ({details_text})."
        if note:
            comment += f" Owner note: {note}"
        _close_pull_request(number, comment, repo_dir=repo_dir, gh_bin=gh_bin)
        if repo:
            db.close_pull_request(
                repo, number, state="closed", reason="owner_declined", actor=actor
            )
        if job is not None:
            db.update_item(
                job.id,
                actor=actor,
                spec={
                    **spec,
                    "merge": {
                        **merge,
                        "escalated": True,
                        "escalation_decision": "reject-and-close",
                    },
                },
            )
        db.append_event("pr", str(number), "pr.escalation_closed", actor=actor, payload=payload)
        return payload
    if job is not None:
        db.update_item(
            job.id,
            actor=actor,
            spec={
                **spec,
                "merge": {
                    **merge,
                    "escalated": True,
                    "escalation_decision": "reject-and-leave",
                    "wait_alerted_at": str(merge.get("wait_alerted_at") or utc_now_iso()),
                },
            },
        )
    if repo:
        db.update_pull_request(repo, number, closed_reason="owner_declined_open")
    db.append_event("pr", str(number), "pr.escalation_left_open", actor=actor, payload=payload)
    return payload


_QUEUE_STATE_RANK = {
    "CLEAN": 0,
    "BLOCKED": 1,
    "UNSTABLE": 1,
    "BEHIND": 2,
    "DIRTY": 3,
    "UNKNOWN": 4,
}
_QUEUE_MERGEABLE_RANK = {"MERGEABLE": 0, "UNKNOWN": 1, "CONFLICTING": 2}


def _queue_priority(number: int, view: Mapping[str, Any]) -> tuple[int, int, int]:
    """Clean wins first; a dirty PR is rebased only when no clean one waits."""
    mergeable = str(view.get("mergeable") or "").upper()
    state = str(view.get("mergeStateStatus") or "").upper()
    return (
        _QUEUE_MERGEABLE_RANK.get(mergeable, 3),
        _QUEUE_STATE_RANK.get(state, 5),
        int(number),
    )


def _classify_pr(
    db: FactoryDB,
    number: int,
    view: Mapping[str, Any],
    *,
    items_by_pr: Mapping[int, Sequence[Item]],
    items_by_branch: Mapping[str, Sequence[Item]],
    items_by_id: Mapping[str, Item],
    all_items: Sequence[Item],
    merge_jobs: Mapping[int, Item],
    closable: Mapping[int, Mapping[str, Any]],
) -> dict[str, Any]:
    branch = str(view.get("headRefName") or "")
    row: dict[str, Any] = {
        "pr_number": number,
        "branch": branch,
        "mergeable": str(view.get("mergeable") or ""),
        "merge_state": str(view.get("mergeStateStatus") or ""),
        "action": "wait",
        "reason": "",
    }
    state = str(view.get("state") or "").upper()
    draft = view.get("isDraft")
    if state not in {"OPEN", "CLOSED", "MERGED"} or not isinstance(draft, bool):
        row["reason"] = "pr_state_unknown"
        return row
    if state != "OPEN":
        row["reason"] = "pr_not_open"
        return row
    if draft:
        row["reason"] = "pr_draft"
        return row
    if number in closable:
        row["action"] = "close"
        row["reason"] = str(closable[number].get("reason") or "superseded")
        row["evidence"] = str(closable[number].get("comment") or "")
        return row
    candidates = _linked_items(
        items_by_pr, items_by_branch, items_by_id, number, branch, str(view.get("body") or "")
    )
    job = merge_jobs.get(number)
    job_merge = (
        job.spec.get("merge")
        if job is not None
        and isinstance(job.spec, dict)
        and isinstance(job.spec.get("merge"), dict)
        else {}
    )
    if _merge_requester(job_merge) == "operator" and job is not None:
        # t11: an operator Merge-button job is eligible on the PR's own safety
        # rules; the policy owner-eligibility gate exists for auto-queued jobs.
        owner_id = str(job_merge.get("source_item_id") or job.id)
        basis = "operator_merge_request"
        owner_detail = {}
    else:
        owner_id, basis, owner_detail = _owner_decision(
            candidates,
            branch,
            head_sha=str(view.get("headRefOid") or ""),
            pool=all_items,
            allow_retired_repair=(
                job is not None and job.status in _MERGE_JOB_WAITING_STATUSES
            ),
        )
    if job is not None:
        row["merge_item_id"] = job.id
        row["item_id"] = str(owner_id or _merge_state_source(job))
        if job.status in _LANE_STATUSES:
            row["reason"] = "merge_job_active"
            return row
        if job.status in _MERGE_JOB_WAITING_STATUSES:
            spec = job.spec if isinstance(job.spec, dict) else {}
            merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
            repair = _merge_job_repair(db, merge, number)
            action, reason = _retry_block_reason(db, job, merge, repair, view, owner_id)
            row["action"] = action
            row["reason"] = reason
            if repair is not None:
                row["fix_item_id"] = repair.id
            return row
        row["reason"] = "merge_job_terminal"
        return row
    if not owner_id:
        row["reason"] = basis
        row["detail"] = owner_detail
        return row
    row["action"] = "queue"
    row["reason"] = basis
    row["item_id"] = owner_id
    return row

def _merge_state_source(job: Item) -> str:
    spec = job.spec if isinstance(job.spec, dict) else {}
    merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
    return str(merge.get("source_item_id") or "")


def _gh_run_process(
    argv: Sequence[str], *, cwd: Path | None, timeout: float = 120.0
) -> tuple[int, str, str]:
    """One bounded ``gh`` call for the merge-queue pass; the tests inject this."""
    proc = subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _slug_repo(url: str) -> str:
    slug = pr_slug(url)
    return slug if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug or "") else ""


def _merge_queue_membership(
    gh_bin: str, slug: str, gh_run: Callable[[Sequence[str]], tuple[int, str, str]]
) -> set[int]:
    """PR numbers GitHub reports inside its merge queue; raises when unreadable."""
    return _merge_queue_snapshot(gh_bin, slug, "main", gh_run)["queued"]


def _merge_queue_snapshot(
    gh_bin: str, slug: str, base: str, gh_run: Callable[[Sequence[str]], tuple[int, str, str]]
) -> dict[str, Any]:
    return mq.queue_snapshot(gh_bin, slug, base=base, gh_run=gh_run)


def _queue_arm_mode(
    gh_bin: str, slug: str, base: str, gh_run: Callable[[Sequence[str]], tuple[int, str, str]]
) -> str:
    """'queue', 'auto', or '' when the base rules do not require the ``gate`` check.

    Fail-closed: an unreadable rules probe or a base without a required ``gate``
    check means no enqueue at all — without required checks GitHub would merge
    the moment the request is placed, which is the one thing the merge code
    never does unverified.
    """
    rc, out, _err = gh_run([_gh_cmd(gh_bin), "api", f"repos/{slug}/rules/branches/{base}"])
    if rc != 0:
        return ""
    try:
        rules = json.loads(out or "[]")
    except ValueError:
        return ""
    return arm_mode(rules if isinstance(rules, list) else None)


def _last_merge_group_seconds(
    gh_bin: str, slug: str, gh_run: Callable[[Sequence[str]], tuple[int, str, str]]
) -> int | None:
    """Median duration of recent completed merge-group runs, or None if unreadable."""
    return mq.last_merge_group_seconds(gh_bin, slug, gh_run=gh_run)


def merge_queue_states(
    db: FactoryDB, numbers: Sequence[int] | None = None, *, now: float | None = None
) -> dict[int, dict[str, Any]]:
    """Per-PR merge-queue state folded from the append-only ``pr.merge_queue_*`` events."""
    return mq.merge_queue_states(db, numbers, now=now)


def fill_merge_queue(
    db: FactoryDB,
    *,
    rows: Sequence[Mapping[str, Any]],
    views: Sequence[Mapping[str, Any]],
    depth: int,
    repo_dir: Path | None,
    gh_bin: str = "",
    dry_run: bool = False,
    enqueue_enabled: bool = True,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    actor: str = "policy",
) -> dict[str, Any]:
    """Arm every eligible factory PR on GitHub's merge queue, in one pass.

    The queue serializes the landings itself, so the factory does not: every
    green, mergeable, open, non-draft PR whose owner is done and that nobody has
    armed yet is enqueued with ``gh pr merge --merge --auto``, bounded by the
    free slots the queue shows (``depth`` minus the entries in it and the arms
    already pending). GitHub still builds and merges one merge group at a time,
    so a deep queue is a continuously fed queue, not parallel merges. State per
    PR lives in events and is re-read each pass: an ejection (routine for a
    stale entry once main moves) records its reason and is re-armed once, only
    after the branch moved; a second ejection is left to the merge-job path,
    which repairs and re-gates. Fail-closed at every read: no slug, rules or
    queue view means nothing is enqueued and the error is reported.
    """
    report: dict[str, Any] = {
        "enabled": True,
        "depth": max(1, int(depth)),
        "queued_before": 0,
        "armed_pending": 0,
        "free_slots": 0,
        "enqueued": [],
        "enqueued_count": 0,
        "skipped": [],
        "ejected": [],
        "errors": [],
        "merge_group_seconds": None,
        "drain_minutes": None,
        "queue_entries": [],
        "queue_config": {},
    }
    view_by_number: dict[int, Mapping[str, Any]] = {}
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            view_by_number[number] = view
    if not view_by_number:
        return report

    slug = ""
    for view in views:
        slug = _slug_repo(str(view.get("url") or ""))
        if slug:
            break
    base = str(next(iter(view_by_number.values())).get("baseRefName") or "main")
    run = gh_run or (lambda argv: _gh_run_process(argv, cwd=repo_dir))
    mode = _queue_arm_mode(gh_bin, slug, base, run)
    if not mode:
        report["errors"].append(
            f"the base branch {base!r} does not require the gate check (or its rules "
            "were unreadable); nothing is enqueued"
        )
        return report
    try:
        queued = _merge_queue_membership(gh_bin, slug, run)
    except PullRequestListError as exc:
        report["errors"].append(str(exc)[:300])
        return report
    report["queued_before"] = len(queued)
    try:
        snapshot = _merge_queue_snapshot(gh_bin, slug, base, run)
    except PullRequestListError:
        snapshot = {"entries": [], "configuration": {}}
    report["queue_entries"] = list(snapshot.get("entries") or [])
    report["queue_config"] = dict(snapshot.get("configuration") or {})
    report["merge_group_seconds"] = _last_merge_group_seconds(gh_bin, slug, run)
    report["drain_minutes"] = (
        round(int(depth) * report["merge_group_seconds"] / 60.0, 1)
        if report["merge_group_seconds"]
        else None
    )
    armed_pending = {
        number
        for number, view in view_by_number.items()
        if number not in queued and view.get("autoMergeRequest") is not None
    }
    report["armed_pending"] = len(armed_pending)
    free = max(0, int(depth) - len(queued) - len(armed_pending))
    report["free_slots"] = free
    states = merge_queue_states(db, list(view_by_number))
    active_job_prs: set[int] = set()
    for item in db.list_items():
        if item.kind is not ItemKind.MERGE_PR or item.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        try:
            number = int(merge.get("pr_number") or 0)
        except (TypeError, ValueError):
            number = 0
        if number > 0:
            active_job_prs.add(number)

    # Observe queue entries we armed: the only reliable ejection signal is
    # "was inside the queue at this head, is not any more, and the PR is open".
    # PRs with an active merge job own their events in the merge worker.
    for number, view in sorted(view_by_number.items()):
        record = states.get(number)
        if record is None or number not in queued or number in active_job_prs:
            continue
        head = str(view.get("headRefOid") or record["head_sha"])
        if record["entered_head"] == head:
            continue
        if not dry_run:
            db.append_event(
                "pr",
                str(number),
                "pr.merge_queue_entered",
                actor=actor,
                payload={"pr_number": number, "head_sha": head, "at": time.time()},
            )
        record.update(state="queued", entered_head=head)

    def skip(number: int, reason: str, branch: str, **detail: Any) -> None:
        report["skipped"].append({"pr_number": number, "reason": reason, **detail})
        if not dry_run:
            _skip_event(db, number, reason, actor=actor, detail={"branch": branch, **detail})

    for row in sorted(rows, key=lambda entry: int(entry.get("pr_number") or 0)):
        if row.get("action") != "queue":
            continue
        try:
            number = int(row.get("pr_number") or 0)
        except (TypeError, ValueError):
            continue
        if number in active_job_prs:
            continue
        view = view_by_number.get(number)
        if view is None:
            continue
        branch = str(view.get("headRefName") or "")
        head = str(view.get("headRefOid") or "")
        record = states.get(number)
        # An ejection this pass observed is recorded once; a re-arm needs the
        # branch to have moved since, and only once ever.
        if (
            record is not None
            and record["entered_head"]
            and number not in queued
            and number not in active_job_prs
        ):
            if record["ejection_head"] != record["entered_head"]:
                verdict, detail = check_rollup_verdict(view.get("statusCheckRollup"))
                reason = (
                    detail
                    if verdict == "red"
                    else f"merge state {view.get('mergeStateStatus') or 'unknown'}"
                )
                if not dry_run:
                    db.append_event(
                        "pr",
                        str(number),
                        "pr.merge_queue_ejected",
                        actor=actor,
                        payload={
                            "pr_number": number,
                            "head_sha": record["entered_head"],
                            "reason": reason,
                            "at": time.time(),
                        },
                    )
                record.update(
                    state="ejected",
                    ejections=record["ejections"] + 1,
                    ejection_head=record["entered_head"],
                    ejection_reason=reason,
                )
                report["ejected"].append(
                    {"pr_number": number, "head_sha": record["entered_head"], "reason": reason}
                )
        if number in queued:
            skip(number, "in_merge_queue", branch)
            continue
        if number in armed_pending:
            skip(number, "already_armed", branch)
            continue
        verdict, verdict_detail = check_rollup_verdict(view.get("statusCheckRollup"))
        if verdict != "green":
            skip(number, "checks_not_green", branch, checks=verdict_detail)
            continue
        if str(view.get("mergeable") or "").upper() != "MERGEABLE":
            skip(number, "not_mergeable", branch, mergeable=str(view.get("mergeable") or ""))
            continue
        merge_state = str(view.get("mergeStateStatus") or "").upper()
        if merge_state not in _QUEUE_ARM_STATES:
            skip(number, "merge_state_not_armable", branch, merge_state=merge_state)
            continue
        rearm = False
        if record is not None and record["state"] == "ejected":
            ejections = int(record["ejections"] or 0)
            if ejections > 1 or not head or head == record["ejection_head"]:
                # A second ejection, or the same head again: never a loop. The
                # merge-job path repairs and re-gates this PR instead.
                reason = (
                    "merge_queue_ejected_twice"
                    if ejections > 1
                    else "merge_queue_ejected_awaiting_branch_update"
                )
                skip(
                    number,
                    reason,
                    branch,
                    ejections=ejections,
                    ejection_reason=str(record["ejection_reason"] or ""),
                    ejection_head=str(record["ejection_head"] or ""),
                )
                continue
            rearm = True
        if not enqueue_enabled:
            skip(number, "batching_enabled", branch)
            continue
        if free <= 0:
            skip(number, "merge_queue_full", branch)
            continue
        at = time.time()
        if dry_run:
            report["enqueued"].append(
                {"pr_number": number, "head_sha": head, "rearmed": rearm, "dry_run": True}
            )
        else:
            try:
                rc, out, err = run([_gh_cmd(gh_bin), "pr", "merge", str(number), "--merge", "--auto"])
            except (OSError, subprocess.TimeoutExpired) as exc:
                report["errors"].append(
                    f"PR #{number} enqueue: {type(exc).__name__}: {exc}"
                )
                continue
            if rc != 0:
                detail = (err or out).strip()[:200]
                report["errors"].append(f"PR #{number} enqueue refused (rc={rc}): {detail}")
                _skip_event(
                    db, number, "enqueue_refused", actor=actor,
                    detail={"branch": branch, "error": detail},
                )
                continue
            payload: dict[str, Any] = {
                "pr_number": number,
                "head_sha": head,
                "mode": mode,
                "depth": int(depth),
                "queued_before": len(queued),
                "at": at,
            }
            if rearm:
                payload["after"] = {
                    "head_sha": str(record["ejection_head"] or ""),
                    "reason": str(record["ejection_reason"] or ""),
                }
            db.append_event(
                "pr",
                str(number),
                "pr.merge_queue_rearmed" if rearm else "pr.merge_queue_enqueued",
                actor=actor,
                payload=payload,
            )
            report["enqueued"].append(
                {"pr_number": number, "head_sha": head, "rearmed": rearm, "mode": mode}
            )
        free -= 1
    report["enqueued_count"] = len(report["enqueued"])
    return report


def _apply_merge_lane_cap(
    rows: list[dict[str, Any]],
    view_by_number: Mapping[int, Mapping[str, Any]],
    free: int | None,
) -> list[int]:
    """Downgrade queue rows past ``free`` merge-lane slots; return the queue numbers."""
    queueable = [row for row in rows if row["action"] == "queue"]
    queueable.sort(
        key=lambda row: _queue_priority(row["pr_number"], view_by_number[row["pr_number"]])
    )
    numbers: list[int] = []
    for index, row in enumerate(queueable):
        if free is None or index < free:
            numbers.append(int(row["pr_number"]))
        else:
            row["action"] = "wait"
            row["reason"] = "at_merge_lane_limit"
    return numbers


def classify_open_pull_requests(
    db: FactoryDB,
    *,
    views: Sequence[Mapping[str, Any]],
    lane_cap: int | None,
    closable: Mapping[int, Mapping[str, Any]] | None = None,
    apply_lane_cap: bool = True,
) -> dict[str, Any]:
    """Read-only classification of every open PR: queue, repair, close, wait.

    Slots are assigned in priority order (clean before dirty), so a PR listed
    ``queue`` is one this tick would actually request; the rest report
    ``at_merge_lane_limit``. ``apply_lane_cap=False`` leaves every owner-eligible
    row ``queue`` so the merge-queue fill can consider them all (the cap is a
    merge-job slot, not a queue entry). Nothing here writes the DB or calls
    GitHub.
    """
    all_items = db.list_items()
    items_by_pr, items_by_branch = _pr_item_index(all_items)
    items_by_id = {item.id: item for item in all_items}
    merge_jobs = {
        number: item
        for item in all_items
        if item.kind is ItemKind.MERGE_PR
        and (number := _pull_number(item.pr_url)) is not None
    }
    used = sum(1 for job in merge_jobs.values() if job.status in _LANE_STATUSES)
    free = None if lane_cap is None else max(0, int(lane_cap) - used)
    ordered: list[tuple[int, Mapping[str, Any]]] = []
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            ordered.append((number, view))
    ordered.sort(key=lambda pair: pair[0])
    rows = [
        _classify_pr(
            db,
            number,
            view,
            items_by_pr=items_by_pr,
            items_by_branch=items_by_branch,
            items_by_id=items_by_id,
            all_items=all_items,
            merge_jobs=merge_jobs,
            closable=closable or {},
        )
        for number, view in ordered
    ]
    view_by_number = {number: view for number, view in ordered}
    if apply_lane_cap:
        queue_numbers = _apply_merge_lane_cap(rows, view_by_number, free)
    else:
        queue_numbers = [
            int(row["pr_number"]) for row in rows if row["action"] == "queue"
        ]
    counts = {"queue": 0, "repair": 0, "close": 0, "wait": 0}
    by_reason: dict[str, int] = {}
    by_mergeable: dict[str, int] = {}
    by_merge_state: dict[str, int] = {}
    for row in rows:
        counts[row["action"]] = counts.get(row["action"], 0) + 1
        key = f"{row['action']}:{row['reason']}"
        by_reason[key] = by_reason.get(key, 0) + 1
        mergeable = str(row.get("mergeable") or "UNKNOWN").upper()
        by_mergeable[mergeable] = by_mergeable.get(mergeable, 0) + 1
        state = str(row.get("merge_state") or "UNKNOWN").upper()
        by_merge_state[state] = by_merge_state.get(state, 0) + 1
    return {
        "rows": rows,
        "counts": counts,
        "by_reason": by_reason,
        "by_mergeable": by_mergeable,
        "by_merge_state": by_merge_state,
        "queue": queue_numbers,
        "lane": {"cap": lane_cap, "used": used, "free": free},
    }


def _gh_cmd(gh_bin: str) -> str:
    return gh_bin or os.environ.get("AUTOFACTORY_GH_BIN", "gh")


def _run_gh(
    argv: Sequence[str], *, repo_dir: Path | None, timeout: float = 20.0
) -> str:
    if repo_dir is None:
        raise PullRequestListError("no repository checkout is configured for PR probes")
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PullRequestListError(
            f"{' '.join(argv[1:3])} could not run: {type(exc).__name__}: {exc}"
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:300]
        raise PullRequestListError(
            f"{' '.join(argv[1:3])} failed (rc={proc.returncode}): {detail}"
        )
    return proc.stdout


def _fetch_pr_state(
    number: int, *, repo_dir: Path | None, gh_bin: str
) -> tuple[str, str]:
    """The live state of one PR and its merge commit; raises when unknown."""
    out = _run_gh(
        [_gh_cmd(gh_bin), "pr", "view", str(number), "--json", "state,mergeCommit"],
        repo_dir=repo_dir,
    )
    try:
        data = json.loads(out or "{}")
    except ValueError as exc:
        raise PullRequestListError(f"gh pr view #{number} returned non-JSON: {exc}") from exc
    state = str((data or {}).get("state") or "").upper()
    if state not in {"OPEN", "CLOSED", "MERGED"}:
        raise PullRequestListError(f"gh pr view #{number} returned state {state or 'unknown'!r}")
    commit = data.get("mergeCommit") if isinstance(data, dict) else None
    return state, str(commit.get("oid") or "") if isinstance(commit, dict) else ""


def _merged_pr_for_head(
    pr_url: str, head_sha: str, *, repo_dir: Path | None, gh_bin: str
) -> int:
    """The newest merged PR carrying this exact head commit, or 0."""
    slug = pr_slug(pr_url)
    if not slug or not head_sha or repo_dir is None:
        return 0
    try:
        out = _run_gh(
            [_gh_cmd(gh_bin), "api", f"repos/{slug}/commits/{head_sha}/pulls"],
            repo_dir=repo_dir,
        )
    except PullRequestListError as exc:
        # The force-push that closed a PR can rewrite its recorded head away;
        # GitHub then answers 422 "No commit found for SHA". No commit carries
        # no merged PR, so 0 is the honest answer and never a blocker for
        # retiring an obsolete repair card.
        if "No commit found for SHA" in str(exc) or "(HTTP 404)" in str(exc):
            return 0
        raise
    try:
        rows = json.loads(out or "[]")
    except ValueError as exc:
        raise PullRequestListError(f"commit pulls for {head_sha[:12]} returned non-JSON: {exc}") from exc
    merged = [
        row
        for row in rows
        if isinstance(row, dict) and row.get("merged_at") and int(row.get("number") or 0) > 0
    ]
    if not merged:
        return 0
    newest = max(merged, key=lambda row: str(row.get("merged_at") or ""))
    return int(newest["number"])


def _head_on_base(
    pr_url: str, head_sha: str, base: str, *, repo_dir: Path | None, gh_bin: str
) -> bool:
    """True when every commit of the PR head is already contained in the base."""
    slug = pr_slug(pr_url)
    if not slug or not head_sha or not base or repo_dir is None:
        return False
    out = _run_gh(
        [
            _gh_cmd(gh_bin),
            "api",
            f"repos/{slug}/compare/{head_sha}...{base}",
        ],
        repo_dir=repo_dir,
    )
    try:
        data = json.loads(out or "{}")
    except ValueError as exc:
        raise PullRequestListError(f"compare {head_sha[:12]}...{base} returned non-JSON: {exc}") from exc
    return (
        isinstance(data, dict)
        and int(data.get("behind_by") or 0) == 0
        and str(data.get("status") or "") in {"ahead", "identical"}
    )


def _close_pull_request(
    number: int, comment: str, *, repo_dir: Path | None, gh_bin: str
) -> None:
    _run_gh(
        [_gh_cmd(gh_bin), "pr", "close", str(number), "--comment", comment],
        repo_dir=repo_dir,
    )


def _superseded_open_prs(
    db: FactoryDB,
    views: Sequence[Mapping[str, Any]],
    *,
    repo_dir: Path | None,
    gh_bin: str,
) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """Open PRs whose work already landed: ``(closable, errors)``.

    Only a PR with no merge job and no live owner (unknown, or retired) is a
    candidate; a lane-owned or actively authored PR is never closed. Evidence is
    a merged PR carrying the same head, or the head being contained in the base.
    """
    all_items = db.list_items()
    items_by_pr, items_by_branch = _pr_item_index(all_items)
    items_by_id = {item.id: item for item in all_items}
    jobs = {
        number: item
        for item in all_items
        if item.kind is ItemKind.MERGE_PR
        and (number := _pull_number(item.pr_url)) is not None
    }
    closable: dict[int, dict[str, Any]] = {}
    errors: list[str] = []
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number <= 0 or number in jobs:
            continue
        branch = str(view.get("headRefName") or "")
        if not branch.startswith("autofactory/"):
            continue
        if str(view.get("state") or "").upper() != "OPEN" or view.get("isDraft"):
            continue
        candidates = _linked_items(
            items_by_pr, items_by_branch, items_by_id, number, branch, str(view.get("body") or "")
        )
        owners = [item for item in candidates if not is_merge_repair(item)]
        if any(_repair_owns_branch(item) for item in candidates if is_merge_repair(item)):
            continue
        if owners and any(item.status is not ItemStatus.RETIRED for item in owners):
            continue
        if any(_authoring_active(item) for item in owners):
            continue
        head = str(view.get("headRefOid") or "")
        url = str(view.get("url") or "")
        base = str(view.get("baseRefName") or "main")
        try:
            merged_by = _merged_pr_for_head(url, head, repo_dir=repo_dir, gh_bin=gh_bin)
            on_base = False if merged_by else _head_on_base(
                url, head, base, repo_dir=repo_dir, gh_bin=gh_bin
            )
        except PullRequestListError as exc:
            errors.append(f"PR #{number}: {exc}")
            continue
        if not merged_by and not on_base:
            owner_id, basis, _owner_detail = _owner_decision(
                candidates,
                branch,
                head_sha=head,
                pool=all_items,
            )
            if (
                basis == "owning_item_retired"
                and check_rollup_verdict(view.get("statusCheckRollup"))[0] == "green"
            ):
                closable[number] = {
                    "reason": "owning_item_retired",
                    "comment": (
                        f"Closing: owning item `{owner_id}` retired for a non-inclusion "
                        "reason. The factory never merges a retired owner's PR; this green "
                        "PR is orphaned and stays closed."
                    ),
                    "merged_by": 0,
                    "repo": pr_slug(url),
                }
            continue
        if merged_by:
            reason = f"head already merged by #{merged_by}"
            comment = (
                f"Superseded: head `{head[:12]}` is already merged by #{merged_by}. "
                "The factory reconciliation pass closed this open PR instead of "
                "merging an older variant. Evidence: "
                f"`gh api repos/{pr_slug(url)}/commits/{head}/pulls`."
            )
        else:
            reason = f"head already contained in {base}"
            comment = (
                f"Superseded: head `{head[:12]}` is already contained in `{base}`. "
                "The factory reconciliation pass closed this stale PR instead of "
                "merging an older variant. Evidence: "
                f"`gh api repos/{pr_slug(url)}/compare/{head}...{base}`."
            )
        closable[number] = {
            "reason": reason,
            "comment": comment,
            "merged_by": merged_by,
            "repo": pr_slug(url),
        }
    return closable, errors


def _pr_record_state(view: Mapping[str, Any]) -> str:
    """The record state one view proves: terminal, conflicted, green or open."""
    state = str(view.get("state") or "").upper()
    if state == "MERGED":
        return "merged"
    if state == "CLOSED":
        return "closed"
    if (
        str(view.get("mergeable") or "").upper() == "CONFLICTING"
        or str(view.get("mergeStateStatus") or "").upper() == "DIRTY"
    ):
        return "conflicted"
    if check_rollup_verdict(view.get("statusCheckRollup"))[0] == "green":
        return "green"
    return "open"


def _adopt_orphan_prs(
    db: FactoryDB,
    views: Sequence[Mapping[str, Any]],
    *,
    closable: Mapping[int, Mapping[str, Any]],
    dry_run: bool,
    actor: str,
) -> dict[str, Any]:
    """Give every orphan factory PR an owning item; foreign branches stay recorded.

    ``autofactory/<id>`` naming an existing non-merge item links it; a branch
    with no item creates a done ``item-pr-<N>`` adoption card, which is
    undispatchable (the tick pulls queued rows only) but a valid merge owner.
    A PR already in ``closable`` is skipped: its head landed, so it is closed
    with evidence, never adopted. Idempotent per number.
    """
    report: dict[str, Any] = {
        "adopted": [],
        "adoption_errors": [],
        "item_ids": {},
        "owner_basis": {},
    }
    items = db.list_items()
    items_by_pr, items_by_branch = _pr_item_index(items)
    items_by_id = {item.id: item for item in items}
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number <= 0 or number in closable:
            continue
        if str(view.get("state") or "").upper() != "OPEN" or view.get("isDraft"):
            continue
        branch = str(view.get("headRefName") or "")
        if not branch.startswith("autofactory/"):
            # Another session's branch: recorded by the state upsert, never
            # adopted, because its work belongs to an owner that did not ask.
            continue
        if _linked_items(
            items_by_pr,
            items_by_branch,
            items_by_id,
            number,
            branch,
            str(view.get("body") or ""),
        ):
            continue
        url = str(view.get("url") or "")
        named = items_by_id.get(branch[len("autofactory/"):])
        try:
            if named is not None:
                if named.kind is ItemKind.MERGE_PR or named.pr_url:
                    # A merge job is not an owner, and an item that already
                    # records another PR must not be relabelled onto this one.
                    continue
                if not named.pr_branch and not dry_run:
                    db.update_item(
                        named.id,
                        expected_version=named.version,
                        actor=actor,
                        pr_branch=branch,
                        pr_url=url,
                    )
                entry = {
                    "pr_number": number,
                    "item_id": named.id,
                    "branch": branch,
                    "linked": True,
                }
                basis = "branch_id"
            else:
                adoption_id = f"item-pr-{number}"
                if not dry_run:
                    db.create_item(
                        kind="maintenance",
                        title=f"Adopted PR #{number}: {branch}"[:200],
                        item_id=adoption_id,
                        track="support",
                        source="maintenance",
                        stage="done",
                        status="done",
                        pr_branch=branch,
                        pr_url=url,
                        spec={
                            "adopted_pr": {
                                "number": number,
                                "url": url,
                                "branch": branch,
                                "head_sha": str(view.get("headRefOid") or ""),
                            }
                        },
                        actor=actor,
                    )
                    db.append_event(
                        "pr",
                        str(number),
                        "pr.adopted",
                        actor=actor,
                        payload={"item_id": adoption_id, "branch": branch},
                    )
                entry = {
                    "pr_number": number,
                    "item_id": adoption_id,
                    "branch": branch,
                    "created": True,
                }
                basis = "adopted_branch"
        except Exception as exc:  # noqa: BLE001 - one bad PR must not stop the pass
            report["adoption_errors"].append(
                f"PR #{number} adoption ({branch}): {type(exc).__name__}: {exc}"
            )
            continue
        if dry_run:
            entry["dry_run"] = True
        report["adopted"].append(entry)
        report["item_ids"][number] = str(entry["item_id"])
        report["owner_basis"][number] = basis
    return report


def _record_pull_request_states(
    db: FactoryDB,
    views: Sequence[Mapping[str, Any]],
    *,
    item_ids: Mapping[int, str],
    owner_basis: Mapping[int, str],
    closable: Mapping[int, Mapping[str, Any]],
) -> list[str]:
    """Upsert one record row per view; returns the errors, never raises."""
    errors: list[str] = []
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        repo = pr_slug(str(view.get("url") or ""))
        if number <= 0 or not repo or number in closable:
            continue
        state = _pr_record_state(view)
        try:
            db.upsert_pull_request_state(
                repo,
                number,
                state=state,
                head_branch=str(view.get("headRefName") or ""),
                base_branch=str(view.get("baseRefName") or "main"),
                head_sha=str(view.get("headRefOid") or ""),
                # GitHub builds no PR merge ref for a conflict, so no checks run:
                # the verdict stays empty until the repair rebases and CI lands.
                gate_verdict=(
                    ""
                    if state == "conflicted"
                    else check_rollup_verdict(view.get("statusCheckRollup"))[0]
                ),
                item_id=item_ids.get(number),
                owner_basis=owner_basis.get(number, ""),
            )
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the pass
            errors.append(f"PR #{number} record: {type(exc).__name__}: {exc}")
    return errors


def _resolve_merge_job(
    db: FactoryDB,
    job: Item,
    number: int,
    state: str,
    merge_commit: str,
    *,
    actor: str,
    repo_dir: Path | None = None,
) -> None:
    """Finish a merge job whose PR left the open list outside this lane."""
    spec = dict(job.spec) if isinstance(job.spec, dict) else {}
    merge = dict(spec.get("merge") or {}) if isinstance(spec.get("merge"), dict) else {}
    merge.update(
        {
            "state": "merged" if state == "MERGED" else "superseded",
            "merge_commit": merge_commit,
            "blocked_reason": "",
        }
    )
    spec["merge"] = merge
    expected = job.status
    if expected not in {ItemStatus.BLOCKED, ItemStatus.QUEUED}:
        raise ConflictError(f"merge job {job.id} cannot reconcile from {expected.value}")
    if state == "MERGED":
        item = db.transition_item(
            job.id,
            to_stage=Stage.VERIFYING,
            to_status=ItemStatus.RUNNING,
            expected_status=expected,
            updates={"spec": spec},
            actor=actor,
            reason=f"PR #{number} merged outside the lane as {merge_commit[:12]}",
        )
        item = db.transition_item(
            item.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_status=ItemStatus.RUNNING,
            updates={"spec": spec},
            actor=actor,
            reason=f"PR #{number} merged outside the lane",
        )
        try:
            finalize_landing(
                db,
                number,
                merge_commit,
                actor=actor,
                repo=pr_slug(
                    str(merge.get("pr_url") or job.pr_url or "")
                ),
                merge_job_id=job.id,
            )
        except Exception:  # noqa: BLE001 - landing reconcile must not fail reconcile
            LOGGER.exception("landing finalization failed for PR #%s", number)
        if merge.get("batch_id"):
            try:
                from autofactory.pipeline import merge_batch

                merge_batch.note_member_merged(
                    db, item, merge, actor=actor, repo_dir=repo_dir
                )
            except Exception:  # noqa: BLE001 - batch bookkeeping must not fail reconcile
                LOGGER.exception("batch bookkeeping failed for reconciled PR #%s", number)
    else:
        db.transition_item(
            job.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_status=expected,
            updates={"spec": spec},
            actor=actor,
            reason=f"PR #{number} closed outside the lane; the merge job is obsolete",
        )
    db.append_event(
        "pr",
        str(number),
        "pr.merge_job_reconciled",
        actor=actor,
        payload={
            "pr_number": number,
            "merge_item_id": job.id,
            "state": state.lower(),
            "merge_commit": merge_commit,
        },
    )


def _retire_repair_card(
    db: FactoryDB,
    item: Item,
    number: int,
    state: str,
    merge_commit: str,
    *,
    repo_dir: Path | None,
    gh_bin: str,
    actor: str,
) -> None:
    """Retire a repair card whose target PR closed or merged: never fix it."""
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    fix = dict(spec.get("merge_fix") or {}) if isinstance(spec.get("merge_fix"), dict) else {}
    superseded_by = number if state == "MERGED" else 0
    if state == "CLOSED" and str(fix.get("head_sha") or ""):
        superseded_by = _merged_pr_for_head(
            str(item.pr_url or ""),
            str(fix.get("head_sha") or ""),
            repo_dir=repo_dir,
            gh_bin=gh_bin,
        )
    fix.update(
        {
            "pr_state": state.lower(),
            "superseded_by_pr": str(superseded_by) if superseded_by else "",
        }
    )
    spec["merge_fix"] = fix
    if superseded_by:
        spec["superseded_by_pr"] = str(superseded_by)
    db.transition_item(
        item.id,
        to_stage=Stage.RETIRED,
        to_status=ItemStatus.RETIRED,
        expected_status=item.status,
        updates={"spec": spec},
        actor=actor,
        reason=f"PR #{number} is {state.lower()}; the repair card is obsolete",
    )
    db.append_event(
        "item",
        item.id,
        "item.repair_superseded",
        actor=actor,
        payload={
            "pr_number": number,
            "pr_state": state.lower(),
            "merge_commit": merge_commit,
            "superseded_by_pr": superseded_by,
        },
    )


def _retire_held_item(
    db: FactoryDB,
    item: Item,
    number: int,
    state: str,
    merge_commit: str,
    *,
    actor: str,
) -> None:
    """Retire a held card whose own branch PR merged or closed unobserved.

    A card parked or blocked when its PR landed never leaves that state on its
    own: no stage turn runs, so nothing re-reads GitHub. Retirement voids its
    pending gates, so the connected item is not left waiting on this card.
    """
    if state == "MERGED":
        reason = (
            f"PR #{number} merged"
            + (f" as {merge_commit[:12]}" if merge_commit else "")
            + "; the card's own work shipped and the card never observed it"
        )
    else:
        reason = f"PR #{number} closed without merging; the card's target is gone"
    db.transition_item(
        item.id,
        to_stage=Stage.RETIRED,
        to_status=ItemStatus.RETIRED,
        expected_status=item.status,
        actor=actor,
        reason=reason,
        allow_pending_gates=True,
    )
    db.append_event(
        "item",
        item.id,
        "item.pr_reconciled",
        actor=actor,
        payload={
            "pr_number": number,
            "pr_state": state.lower(),
            "merge_commit": merge_commit,
        },
    )


def _reconcile_batch_repairs(
    db: FactoryDB,
    open_numbers: set[int],
    *,
    repo_dir: Path | None,
    gh_bin: str,
    dry_run: bool,
    actor: str,
) -> dict[str, Any]:
    """Record landed members of a batch repair; retire it only when all are gone."""
    report: dict[str, Any] = {
        "retired": [],
        "updated": [],
        "errors": [],
        "states": {},
    }
    for item in db.list_items():
        if not is_batch_repair(item) or item.status not in {
            ItemStatus.QUEUED,
            ItemStatus.BLOCKED,
            ItemStatus.PARKED,
            ItemStatus.AWAITING_APPROVAL,
        }:
            continue
        missing = [n for n in repair_member_numbers(item) if n not in open_numbers]
        if not missing:
            continue
        spec = dict(item.spec) if isinstance(item.spec, dict) else {}
        landed: dict[int, str] = {}
        for number in missing:
            try:
                state, _commit = _fetch_pr_state(number, repo_dir=repo_dir, gh_bin=gh_bin)
            except PullRequestListError as exc:
                report["errors"].append(
                    f"PR #{number} ({item.id}): {type(exc).__name__}: {exc}"
                )
                continue
            report["states"][str(number)] = state
            if state == "OPEN":
                report["errors"].append(
                    f"PR #{number} ({item.id}): live state OPEN but absent from the listing"
                )
                continue
            landed[number] = state
        if not landed:
            continue
        for number, state in landed.items():
            spec = set_repair_member_outcome(
                spec,
                number,
                "skipped",
                reason=f"PR #{number} is {state.lower()} before the batch ran",
            )
        members = spec.get("merge_fix_batch", {}).get("members") or []
        all_skipped = bool(members) and all(
            str(member.get("outcome") or "") == "skipped" for member in members
        )
        entry = {"item_id": item.id, "pr_numbers": sorted(landed)}
        if dry_run:
            report["retired" if all_skipped else "updated"].append(
                {**entry, "dry_run": True}
            )
            continue
        for number, state in landed.items():
            db.append_event(
                "item",
                item.id,
                "item.repair_batch_member_skipped",
                actor=actor,
                payload={"pr_number": number, "pr_state": state.lower()},
            )
        try:
            if all_skipped:
                db.transition_item(
                    item.id,
                    to_stage=Stage.RETIRED,
                    to_status=ItemStatus.RETIRED,
                    expected_status=item.status,
                    updates={"spec": spec},
                    actor=actor,
                    reason="every PR in the repair batch closed or merged"[:300],
                    allow_pending_gates=True,
                )
                report["retired"].append(entry)
            else:
                db.update_item(
                    item.id, expected_version=item.version, spec=spec, actor=actor
                )
                report["updated"].append(entry)
        except Exception as exc:  # noqa: BLE001 - one card must not stop the pass
            report["errors"].append(f"{item.id}: {type(exc).__name__}: {exc}")
    return report


def _reconcile_missing_prs(
    db: FactoryDB,
    open_numbers: set[int],
    *,
    repo_dir: Path | None,
    gh_bin: str,
    dry_run: bool,
    actor: str,
    refresh_views: Callable[[], Sequence[Mapping[str, Any]] | None] | None = None,
) -> dict[str, Any]:
    """Retire/finish jobs, repair cards and held cards whose PR is no longer open.

    A live record whose PR is absent from the listing is checked too: the
    record is the only owner some PRs have, and a terminal state must be
    recorded or the record rots as ``open`` forever. When a checked PR is still
    OPEN, the listing is refreshed once and that row joins this pass instead of
    failing the pass on a cached listing miss.
    """
    report: dict[str, Any] = {
        "resolved_jobs": [],
        "retired_repairs": [],
        "retired_items": [],
        "batch_repairs": [],
        "errors": [],
        "states": {},
        "refreshed_views": [],
        "listing_refreshed": False,
    }
    refreshed_by_number: dict[int, Mapping[str, Any]] = {}
    refresh_attempted = False
    records = {
        int(row["number"]): row
        for row in db.list_pull_requests()
        if str(row["state"]) not in PR_TERMINAL_STATES
        and int(row["number"]) not in open_numbers
    }
    batch_report = _reconcile_batch_repairs(
        db,
        open_numbers,
        repo_dir=repo_dir,
        gh_bin=gh_bin,
        dry_run=dry_run,
        actor=actor,
    )
    report["retired_repairs"].extend(batch_report["retired"])
    report["batch_repairs"] = batch_report["updated"]
    report["errors"].extend(batch_report["errors"])
    report["states"].update(batch_report["states"])
    jobs_by_number: dict[int, list[Item]] = {}
    repairs_by_number: dict[int, list[Item]] = {}
    held_by_number: dict[int, list[Item]] = {}
    for item in db.list_items():
        if item.kind is ItemKind.MERGE_PR:
            number = _pull_number(item.pr_url)
            if (
                number is not None
                and number not in open_numbers
                and item.status in {ItemStatus.BLOCKED, ItemStatus.QUEUED}
            ):
                jobs_by_number.setdefault(number, []).append(item)
            continue
        if not is_merge_repair(item):
            # A held card whose own PR already merged or closed is dead work: it
            # would otherwise sit blocked/parked forever. The owner's queue is
            # excluded -- a merge never resolves an owner gate.
            number = _pull_number(item.pr_url)
            if (
                number is not None
                and number not in open_numbers
                and item.status in {ItemStatus.BLOCKED, ItemStatus.PARKED}
            ):
                held_by_number.setdefault(number, []).append(item)
            continue
        if is_batch_repair(item):
            # The batch pass above records one landed member and keeps the card
            # working the rest; retiring it here would strand them.
            continue
        number = _repair_pr_number(item)
        if (
            number is not None
            and number not in open_numbers
            and item.status
            in {
                ItemStatus.QUEUED,
                ItemStatus.BLOCKED,
                ItemStatus.PARKED,
                ItemStatus.AWAITING_APPROVAL,
            }
        ):
            repairs_by_number.setdefault(number, []).append(item)
    for number in sorted(
        set(jobs_by_number)
        | set(repairs_by_number)
        | set(held_by_number)
        | set(records)
    ):
        cards = [
            item.id
            for item in (
                *jobs_by_number.get(number, []),
                *repairs_by_number.get(number, []),
                *held_by_number.get(number, []),
            )
        ]
        where = f" ({', '.join(cards)})" if cards else ""
        try:
            state, merge_commit = _fetch_pr_state(number, repo_dir=repo_dir, gh_bin=gh_bin)
        except PullRequestListError as exc:
            report["errors"].append(f"PR #{number}{where}: {type(exc).__name__}: {exc}")
            continue
        report["states"][str(number)] = state
        if state == "OPEN":
            view = refreshed_by_number.get(number)
            if view is None and refresh_views is not None and not refresh_attempted:
                refresh_attempted = True
                try:
                    fresh = refresh_views()
                except Exception as exc:  # noqa: BLE001 - probe failure must not stop the pass
                    fresh = None
                    report["errors"].append(
                        f"PR listing refresh: {type(exc).__name__}: {exc}"
                    )
                if fresh is not None:
                    refreshed_by_number = {
                        int(row.get("number")): row
                        for row in fresh
                        if isinstance(row, Mapping)
                        and str(row.get("number") or "").isdigit()
                        and int(row.get("number") or 0) > 0
                    }
                    report["listing_refreshed"] = True
                    view = refreshed_by_number.get(number)
            if view is not None:
                report["refreshed_views"].append(dict(view))
                continue
            # The listing missed an open PR and a refresh still lacks it; leave
            # its job and repair card alone rather than retire live work.
            report["errors"].append(
                f"PR #{number}{where}: live state OPEN but absent from the listing"
            )
            continue
        record = records.get(number)
        if record is not None and not dry_run:
            try:
                db.close_pull_request(
                    str(record["repo"]),
                    number,
                    state=state.lower(),
                    reason=f"PR #{number} is {state} and no longer open",
                    actor=actor,
                )
            except Exception as exc:  # noqa: BLE001 - one bad record must not stop the pass
                report["errors"].append(
                    f"PR #{number} record: {type(exc).__name__}: {exc}"
                )
        gate_id = str((record or {}).get("escalation_gate_id") or "")
        if gate_id and not dry_run:
            try:
                db.void_gate(
                    gate_id,
                    reason=f"PR #{number} is {state}; the choice no longer applies",
                    actor=actor,
                )
            except Exception as exc:  # noqa: BLE001 - one bad gate must not stop the pass
                report["errors"].append(
                    f"PR #{number} escalation gate {gate_id}: {type(exc).__name__}: {exc}"
                )
        for job in jobs_by_number.get(number, []):
            if dry_run:
                report["resolved_jobs"].append(
                    {
                        "pr_number": number,
                        "merge_item_id": job.id,
                        "state": state.lower(),
                        "dry_run": True,
                    }
                )
                continue
            try:
                _resolve_merge_job(
                    db,
                    job,
                    number,
                    state,
                    merge_commit,
                    actor=actor,
                    repo_dir=repo_dir,
                )
            except Exception as exc:  # noqa: BLE001 - one bad job must not stop the pass
                report["errors"].append(
                    f"PR #{number} job {job.id}: {type(exc).__name__}: {exc}"
                )
                continue
            report["resolved_jobs"].append(
                {"pr_number": number, "merge_item_id": job.id, "state": state.lower()}
            )
        for repair in repairs_by_number.get(number, []):
            if dry_run:
                report["retired_repairs"].append(
                    {
                        "pr_number": number,
                        "fix_item_id": repair.id,
                        "state": state.lower(),
                        "dry_run": True,
                    }
                )
                continue
            try:
                _retire_repair_card(
                    db,
                    repair,
                    number,
                    state,
                    merge_commit,
                    repo_dir=repo_dir,
                    gh_bin=gh_bin,
                    actor=actor,
                )
            except Exception as exc:  # noqa: BLE001 - one bad card must not stop the pass
                report["errors"].append(
                    f"PR #{number} repair {repair.id}: {type(exc).__name__}: {exc}"
                )
                continue
            report["retired_repairs"].append(
                {"pr_number": number, "fix_item_id": repair.id, "state": state.lower()}
            )
        for held in held_by_number.get(number, []):
            if dry_run:
                report["retired_items"].append(
                    {
                        "pr_number": number,
                        "item_id": held.id,
                        "state": state.lower(),
                        "dry_run": True,
                    }
                )
                continue
            try:
                _retire_held_item(
                    db, held, number, state, merge_commit, actor=actor
                )
            except Exception as exc:  # noqa: BLE001 - one bad card must not stop the pass
                report["errors"].append(
                    f"PR #{number} item {held.id}: {type(exc).__name__}: {exc}"
                )
                continue
            report["retired_items"].append(
                {"pr_number": number, "item_id": held.id, "state": state.lower()}
            )
    return report


def reconcile_landing_state(
    db: FactoryDB,
    *,
    dry_run: bool = False,
    actor: str = "policy",
    repo_dir: Path | None = None,
    gh_bin: str = "",
) -> dict[str, Any]:
    """Make landed/shipped truth match the PR record for done/awaiting items.

    A closed-unmerged PR makes the item unlanded: ``shipped_at`` is cleared and
    a legacy done row returns to ``inclusion_assessment``/``verifying`` with
    ``awaiting_merge`` and ``needs_recovery=True``. A merged successor or a
    head already contained in the base finalizes the landing instead.
    """
    report: dict[str, Any] = {
        "checked": 0,
        "landed": [],
        "unlanded": [],
        "skipped": [],
        "errors": [],
    }
    records = db.list_pull_requests()
    by_number: dict[int, dict[str, Any]] = {}
    for row in records:
        number = int(row.get("number") or 0)
        if number > 0:
            by_number.setdefault(number, row)
    for item in db.list_items(include_dismissed=True):
        if item.kind is ItemKind.MERGE_PR:
            continue
        if item.status not in {ItemStatus.DONE, ItemStatus.AWAITING_MERGE}:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        landing = (
            dict(spec.get("landing"))
            if isinstance(spec.get("landing"), dict)
            else {}
        )
        support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
        artifacts = (
            support.get("artifacts") if isinstance(support.get("artifacts"), dict) else {}
        )
        number = int(
            landing.get("pr_number")
            or _pull_number(str(artifacts.get("pr_url") or ""))
            or _pull_number(item.pr_url)
            or 0
        )
        if number <= 0:
            continue
        report["checked"] += 1
        if landing.get("state") in {"merged", "unlanded"}:
            report["skipped"].append(
                {"item_id": item.id, "pr_number": number, "state": landing.get("state")}
            )
            continue
        record = by_number.get(number)
        if record is None:
            report["skipped"].append(
                {"item_id": item.id, "pr_number": number, "reason": "no_pr_record"}
            )
            continue
        record_state = str(record.get("state") or "").lower()
        if record_state == "merged":
            if dry_run:
                report["landed"].append(
                    {"item_id": item.id, "pr_number": number, "dry_run": True}
                )
                continue
            try:
                finalize_landing(
                    db,
                    number,
                    str(landing.get("merge_commit") or ""),
                    actor=actor,
                    repo=str(record.get("repo") or ""),
                )
                report["landed"].append({"item_id": item.id, "pr_number": number})
            except Exception as exc:  # noqa: BLE001 - one item must not stop the pass
                report["errors"].append(
                    f"{item.id} PR #{number}: {type(exc).__name__}: {exc}"
                )
            continue
        if record_state != "closed":
            report["skipped"].append(
                {"item_id": item.id, "pr_number": number, "reason": f"record_{record_state}"}
            )
            continue
        # Closed unmerged: prove a merged successor/head-on-base before unlanded.
        head = str(landing.get("head_sha") or artifacts.get("commit_sha") or "")
        repo = str(record.get("repo") or pr_slug(item.pr_url))
        successor = int(
            landing.get("merged_successor_pr")
            or spec.get("superseded_by_pr")
            or 0
        )
        on_base = False
        if not successor and head and repo_dir is not None:
            try:
                successor = _merged_pr_for_head(
                    item.pr_url or str(record.get("repo") or ""),
                    head,
                    repo_dir=repo_dir,
                    gh_bin=gh_bin,
                )
                if not successor:
                    on_base = _head_on_base(
                        item.pr_url or str(record.get("repo") or ""),
                        head,
                        "main",
                        repo_dir=repo_dir,
                        gh_bin=gh_bin,
                    )
            except Exception as exc:  # noqa: BLE001 - probe failure leaves unlanded
                report["errors"].append(
                    f"PR #{number} landing probe: {type(exc).__name__}: {exc}"
                )
        if successor or on_base:
            evidence = {
                "merged_successor_pr": successor,
                "head_on_base": on_base,
                "head_sha": head,
            }
            if dry_run:
                report["landed"].append(
                    {
                        "item_id": item.id,
                        "pr_number": number,
                        "evidence": evidence,
                        "dry_run": True,
                    }
                )
                continue
            landing.update({"state": "awaiting_merge", **evidence})
            try:
                current = db.update_item(
                    item.id,
                    expected_version=item.version,
                    actor=actor,
                    spec={**spec, "landing": landing},
                )
                finalize_landing(
                    db,
                    number,
                    head if on_base else "",
                    actor=actor,
                    repo=repo,
                )
                report["landed"].append(
                    {
                        "item_id": item.id,
                        "pr_number": number,
                        "evidence": evidence,
                        "dry_run": False,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(
                    f"{item.id} PR #{number}: {type(exc).__name__}: {exc}"
                )
            continue
        landing.update(
            {
                "state": "unlanded",
                "needs_recovery": True,
                "reconciled_at": utc_now_iso(),
                "reason": "closed_unmerged",
                "pr_number": number,
                "pr_url": str(landing.get("pr_url") or record.get("url") or item.pr_url or ""),
            }
        )
        if dry_run:
            report["unlanded"].append(
                {
                    "item_id": item.id,
                    "pr_number": number,
                    "from_status": item.status.value,
                    "dry_run": True,
                }
            )
            continue
        target_stage = (
            Stage.INCLUSION_ASSESSMENT
            if item.track is Track.PRODUCTION
            else Stage.VERIFYING
        )
        try:
            if item.status is ItemStatus.DONE:
                updated = db.transition_item(
                    item.id,
                    to_stage=target_stage,
                    to_status=ItemStatus.AWAITING_MERGE,
                    expected_stage=item.stage,
                    expected_status=item.status,
                    expected_version=item.version,
                    updates={"spec": {**spec, "landing": landing}},
                    actor=actor,
                    reason=f"PR #{number} closed unmerged; landing needs recovery",
                )
            else:
                updated = db.update_item(
                    item.id,
                    expected_version=item.version,
                    actor=actor,
                    spec={**spec, "landing": landing},
                )
            db.append_event(
                "item",
                updated.id,
                "item.landing_reconciled",
                actor=actor,
                payload={
                    "pr_number": number,
                    "state": "unlanded",
                    "prior_status": item.status.value,
                    "needs_recovery": True,
                    "shipped_at_cleared": item.status is ItemStatus.DONE,
                },
            )
            report["unlanded"].append(
                {
                    "item_id": item.id,
                    "pr_number": number,
                    "from_status": item.status.value,
                    "needs_recovery": True,
                }
            )
        except Exception as exc:  # noqa: BLE001 - one item must not stop the pass
            report["errors"].append(
                f"{item.id} PR #{number}: {type(exc).__name__}: {exc}"
            )
    return report


def reconcile_open_pull_requests(
    db: FactoryDB,
    *,
    views: Sequence[Mapping[str, Any]],
    lane_cap: int,
    repo_dir: Path | None = None,
    gh_bin: str = "",
    dry_run: bool = False,
    actor: str = "policy",
    merge_queue_fill: bool = True,
    merge_queue_depth: int = MERGE_QUEUE_DEPTH_DEFAULT,
    merge_batch: MergeBatchConfig | None = None,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    repair_batch: RepairBatchConfig | None = None,
    refresh_views: Callable[[], Sequence[Mapping[str, Any]] | None] | None = None,
) -> dict[str, Any]:
    """One pass that owns every open factory PR's lifecycle.

    Read-only when ``dry_run``: it classifies each PR into ``queue``,
    ``repair``, ``close`` or ``wait`` with the reason, but never writes the DB,
    closes a PR or requests a merge. When applying it first reconciles jobs and
    repair cards and held cards whose PR already closed/merged, closes provably
    superseded open PRs, adopts every orphan factory branch into an owning
    item, records each open PR's state, then fills GitHub's merge queue with
    every ready PR, and queues the remaining ready PRs and re-arms blocked jobs
    whose repair landed — each through the same DB seams the board uses. A
    verified-OPEN PR absent from the cached listing refreshes the listing once
    and joins the same pass; a green PR whose owner retired for a non-inclusion
    reason closes with ``owning_item_retired``.
    """
    report: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "rows": [],
        "counts": {},
        "by_reason": {},
        "by_mergeable": {},
        "by_merge_state": {},
        "lane": {},
        "queued": [],
        "retried": [],
        "closed": [],
        "resolved_jobs": [],
        "retired_repairs": [],
        "retired_items": [],
        "batch_repairs": [],
        "adopted": [],
        "adoption_errors": [],
        "escalated": [],
        "escalations_applied": [],
        "errors": [],
        "closed_pr_states": {},
    }
    ordered: list[tuple[int, Mapping[str, Any]]] = []
    for view in views:
        try:
            number = int(view.get("number"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            ordered.append((number, view))
    ordered.sort(key=lambda pair: pair[0])
    open_numbers = {number for number, _ in ordered}

    missing = _reconcile_missing_prs(
        db,
        open_numbers,
        repo_dir=repo_dir,
        gh_bin=gh_bin,
        dry_run=dry_run,
        actor=actor,
        refresh_views=refresh_views,
    )
    report["resolved_jobs"] = missing["resolved_jobs"]
    report["retired_repairs"] = missing["retired_repairs"]
    report["retired_items"] = missing["retired_items"]
    report["batch_repairs"] = missing.get("batch_repairs") or []
    report["errors"].extend(missing["errors"])
    report["closed_pr_states"] = missing["states"]
    landing_report = reconcile_landing_state(
        db,
        dry_run=dry_run,
        actor=actor,
        repo_dir=repo_dir,
        gh_bin=gh_bin,
    )
    report["landing"] = landing_report
    report["errors"].extend(landing_report["errors"])
    refreshed_views = missing.get("refreshed_views") or []
    if refreshed_views:
        known = {number for number, _ in ordered}
        for view in refreshed_views:
            number = int(view.get("number") or 0)
            if number > 0 and number not in known:
                ordered.append((number, view))
                known.add(number)
        ordered.sort(key=lambda pair: pair[0])
        open_numbers = set(known)
        report["listing_refreshed"] = True

    escalation_report = _apply_pr_escalations(
        db, repo_dir=repo_dir, gh_bin=gh_bin, actor=actor, dry_run=dry_run
    )
    report["escalations_applied"] = escalation_report["applied"]
    report["errors"].extend(escalation_report["errors"])

    closable: dict[int, dict[str, Any]] = {}
    try:
        closable, close_errors = _superseded_open_prs(
            db,
            [view for _, view in ordered],
            repo_dir=repo_dir,
            gh_bin=gh_bin,
        )
        report["errors"].extend(close_errors)
    except Exception as exc:  # noqa: BLE001 - a probe failure must not stop dispatch
        report["errors"].append(f"supersession probe: {type(exc).__name__}: {exc}")
    if not dry_run:
        for number, evidence in sorted(closable.items()):
            try:
                _close_pull_request(
                    number,
                    str(evidence["comment"]),
                    repo_dir=repo_dir,
                    gh_bin=gh_bin,
                )
            except Exception as exc:  # noqa: BLE001 - one PR must not stop the pass
                report["errors"].append(
                    f"PR #{number} close: {type(exc).__name__}: {exc}"
                )
                continue
            db.append_event(
                "pr",
                str(number),
                "pr.superseded_closed",
                actor=actor,
                payload={
                    "pr_number": number,
                    "reason": str(evidence["reason"]),
                    "merged_by": int(evidence.get("merged_by") or 0),
                },
            )
            report["closed"].append(
                {"pr_number": number, "reason": str(evidence["reason"])}
            )
            repo = str(evidence.get("repo") or "")
            if repo:
                try:
                    db.close_pull_request(
                        repo, number, reason=str(evidence["reason"]), actor=actor
                    )
                except Exception as exc:  # noqa: BLE001 - one PR must not stop the pass
                    report["errors"].append(
                        f"PR #{number} record: {type(exc).__name__}: {exc}"
                    )

    adoption = _adopt_orphan_prs(
        db,
        [view for _, view in ordered],
        closable=closable,
        dry_run=dry_run,
        actor=actor,
    )
    report["adopted"] = adoption["adopted"]
    report["adoption_errors"] = adoption["adoption_errors"]
    report["errors"].extend(adoption["adoption_errors"])
    if not dry_run:
        report["errors"].extend(
            _record_pull_request_states(
                db,
                [view for _, view in ordered],
                item_ids=adoption["item_ids"],
                owner_basis=adoption["owner_basis"],
                closable=closable,
            )
        )

    plan = classify_open_pull_requests(
        db,
        views=[view for _, view in ordered],
        lane_cap=lane_cap,
        closable=closable,
        # The merge-lane slot is a merge-job cap, not a queue-entry cap: the
        # fill must see every owner-eligible PR, and the cap is applied below
        # to whatever the queue did not take.
        apply_lane_cap=False,
    )
    report["rows"] = plan["rows"]
    report["counts"] = plan["counts"]
    report["by_reason"] = plan["by_reason"]
    report["by_mergeable"] = plan["by_mergeable"]
    report["by_merge_state"] = plan["by_merge_state"]
    report["lane"] = plan["lane"]

    batch_enabled = bool(merge_batch and merge_batch.enabled)
    report["merge_batch"] = {"enabled": batch_enabled}
    if not merge_queue_fill:
        queue_report: dict[str, Any] = {
            "enabled": False,
            "reason": "disabled by scheduler.merge_queue_fill",
            "enqueued": [],
            "enqueued_count": 0,
            "skipped": [],
            "ejected": [],
            "errors": [],
        }
    elif repo_dir is None:
        queue_report = {
            "enabled": False,
            "reason": "no repository checkout is configured for the GitHub calls",
            "enqueued": [],
            "enqueued_count": 0,
            "skipped": [],
            "ejected": [],
            "errors": [],
        }
    else:
        queue_report = fill_merge_queue(
            db,
            rows=plan["rows"],
            views=[view for _, view in ordered],
            depth=merge_queue_depth,
            repo_dir=repo_dir,
            gh_bin=gh_bin,
            dry_run=dry_run,
            enqueue_enabled=not batch_enabled,
            gh_run=gh_run,
            actor=actor,
        )
    report["merge_queue"] = queue_report
    report["errors"].extend(
        f"merge queue: {error}" for error in queue_report.get("errors") or []
    )
    armed = {int(row["pr_number"]) for row in queue_report["enqueued"]}
    in_queue = {
        int(row["pr_number"])
        for row in queue_report["skipped"]
        if row["reason"] == "in_merge_queue"
    }
    # A PR already enqueued must not also get a merge job: that job would
    # refuse the foreign arm and block for nothing. The queue owns it now.
    for row in plan["rows"]:
        if row["action"] != "queue":
            continue
        number = int(row["pr_number"])
        if number in armed:
            row["action"], row["reason"] = "wait", "merge_queue_armed"
        elif number in in_queue:
            row["action"], row["reason"] = "wait", "in_merge_queue"
    view_by_number = {number: view for number, view in ordered}
    plan["queue"] = _apply_merge_lane_cap(
        plan["rows"], view_by_number, plan["lane"]["free"]
    )
    plan["counts"] = {"queue": 0, "repair": 0, "close": 0, "wait": 0}
    plan["by_reason"] = {}
    for row in plan["rows"]:
        plan["counts"][row["action"]] = plan["counts"].get(row["action"], 0) + 1
        key = f"{row['action']}:{row['reason']}"
        plan["by_reason"][key] = plan["by_reason"].get(key, 0) + 1
    report["counts"] = plan["counts"]
    report["by_reason"] = plan["by_reason"]

    if not dry_run:
        queue_views = [
            view_by_number[number] for number in plan["queue"] if number in view_by_number
        ]
        if queue_views:
            queue_report = auto_queue_merge_jobs(
                db, views=queue_views, lane_cap=lane_cap, actor=actor
            )
            report["queued"] = queue_report["queued"]
        retry_report = auto_retry_blocked_merges(
            db,
            views=[view for _, view in ordered],
            actor=actor,
            batch=repair_batch,
            repo_dir=repo_dir,
            gh_bin=gh_bin,
        )
        report["retried"] = retry_report["retried"]
        report["escalated"] = retry_report.get("escalated") or []
        report["closed"].extend(retry_report.get("closed") or [])
    return report


REQUIRED_PIPELINE_STAGES: tuple[Stage, ...] = (
    Stage.FIT_ASSESSMENT,
    Stage.PRE_PRODUCTION,
    Stage.PERFORMANCE_ASSESSMENT,
    Stage.INCLUSION_ASSESSMENT,
    Stage.ASSET_ACQUISITION,
)

PRODUCTION_DISPATCH_STAGES: tuple[Stage, ...] = REQUIRED_PIPELINE_STAGES


class SchedulerNotReadyError(ValueError):
    """Raised when scheduling is resumed without every lifecycle handler."""


class ResumeRefusedError(RuntimeError):
    """A resume without a human-minted intent, or one that may not lift this pause."""

    def __init__(self, detail: str, *, code: str = "scheduler.resume_refused") -> None:
        super().__init__(detail)
        self.code = code


class DispatchPaused(RuntimeError):
    """A stage dispatch started while the scheduler was paused."""


# The deploy command pauses for its own drain and may lift only that pause; a
# human's pause still needs a human. It is the single non-interactive caller
# allowed to lift an attributed pause.
DEPLOY_ACTOR = "autofactory-deploy"
# Actors that only exist on a human-facing surface: a pause they set may be
# lifted only by a minted intent, never by a self-release claim.
INTERACTIVE_ACTORS = frozenset(
    {"operator", "tui", "web-ui", "cli", "web", "viboard", "board", "human"}
)


def actor_base(actor: Any) -> str:
    """The actor's channel, before a ``:``/``/`` qualifier (``cli:mimo`` -> ``cli``)."""
    return str(actor or "").strip().lower().split(":", 1)[0].split("/", 1)[0]


def request_identity(
    actor: Any, source: Any, *, default_source: str
) -> tuple[str, str]:
    """Never attribute an unattended request to the operator."""
    name = actor.strip() if isinstance(actor, str) else ""
    origin = source.strip() if isinstance(source, str) else ""
    return name or "unknown", origin or default_source


CLIENT_FIELDS = (("remote_addr", 100), ("user_agent", 300), ("user", 150))


def normalize_client(client: Any) -> dict[str, str]:
    """Keep only the audit fields of a client record; never invent identity."""
    if not isinstance(client, dict):
        return {}
    record: dict[str, str] = {}
    for field, limit in CLIENT_FIELDS:
        value = client.get(field)
        text = str(value).strip() if value is not None else ""
        record[field] = text[:limit]
    return record


def record_refused_dispatch(
    db: FactoryDB, item: Item, *, source: str, actor: str = "scheduler"
) -> None:
    """Audit a stage dispatch refused because the scheduler is paused."""
    db.append_event(
        "item",
        item.id,
        "dispatch.refused_paused",
        actor=actor,
        payload={"source": source, "stage": item.stage.value, "reason": "scheduler paused"},
    )


def requeue_refused_dispatch(
    db: FactoryDB, item: Item, *, source: str, actor: str = "scheduler"
) -> Item | None:
    """Put an admitted-but-never-started dispatch back in the queue."""
    try:
        return db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_stage=item.stage,
            expected_status=ItemStatus.RUNNING,
            actor=actor,
            reason=(
                f"scheduler paused before {item.stage.value} started ({source})"
            )[:300],
        )
    except (ConflictError, InvalidTransitionError):
        return db.get_item(item.id)


def refuse_paused_dispatch(
    db: FactoryDB, item: Item, *, source: str, actor: str = "scheduler"
) -> None:
    """Record and requeue a stage dispatch refused by a paused scheduler."""
    record_refused_dispatch(db, item, source=source, actor=actor)
    requeue_refused_dispatch(db, item, source=source, actor=actor)


def read_paused(state_dir: Path | str) -> bool:
    """Whether the persisted scheduler state says paused.

    The scheduler owns ``scheduler-state.json``; a missing or unreadable file is
    not a pause, because the pause that matters is the one it can prove.
    """
    try:
        record = json.loads(
            (Path(state_dir) / "scheduler-state.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and bool(record.get("paused"))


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
    # A pending deploy fence refuses dispatch without pausing the scheduler;
    # health reads the same marker for the heads and any read error.
    fenced: str = ""
    # What the intake pass did this tick (promotions, refusals, budget headroom).
    intake: dict[str, Any] = field(default_factory=dict)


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


def _force_turn_pending(item: Item) -> bool:
    spec = item.spec if isinstance(item.spec, dict) else {}
    return isinstance(spec.get("wait_force_turn"), dict)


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
            else (
                1
                if r.item.kind is ItemKind.ASSET
                else (2 if is_merge_repair(r.item) else 3)
            ),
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


def _support_boot(item: Item) -> dict[str, Any]:
    support = item.spec.get("support") if isinstance(item.spec, dict) else None
    boot = support.get("verification_boot") if isinstance(support, dict) else None
    return boot if isinstance(boot, dict) else {}


def item_node_requirement(kind: Track, item: Item) -> int:
    """Nodes a dispatch must leave free: a support boot's shape beats the card floor."""
    required = int(item.node_cost)
    if kind is Track.SUPPORT and item.stage is Stage.VERIFYING:
        required = max(required, int(_support_boot(item).get("node_cost") or 0))
    return required


def item_needs_nodes(kind: Track, item: Item) -> bool:
    """True when dispatch must hold fleet capacity for this item.

    Only Performance Assessment and support boot verification reserve nodes;
    every other stage is CPU work and its ``node_cost`` is not a live hold.
    """
    if kind is Track.PRODUCTION:
        return item.stage is Stage.PERFORMANCE_ASSESSMENT
    if kind is not Track.SUPPORT or item.stage is not Stage.VERIFYING:
        return False
    boot = _support_boot(item)
    return bool(str(boot.get("recipe_path") or "").strip() or boot.get("legs"))


def order_dispatch_candidates(
    entries: Sequence[tuple[Track, RankedItem]],
    *,
    free_nodes: int | None,
    starve_s: float,
    now: float,
    reserved_ids: set[str],
) -> list[tuple[Track, RankedItem]]:
    """Apply the ``largest_fit_first`` operator rule at dispatch time.

    Mechanical merge lanes keep their prefix: a merge job and its repair card
    reserve no nodes, so fleet capacity must not reorder them behind agent
    work. The remaining candidates sort by, in order:

    1. an item that already holds a lease (the existing reservation rule);
    2. a starved item that fits — queued at least ``starve_s``, so a stream of
       larger reservations cannot pin it;
    3. candidates that fit the current free nodes before those that do not;
    4. ``node_cost`` descending — the largest fitting reservation first;
    5. the original sequence position, which carries the server rank (lane,
       tier, weight, queue age, id) for equal reservations.

    A non-fitting candidate is never partially placed; dispatch skips it and
    smaller work proceeds.
    """
    mechanical = [
        entry
        for entry in entries
        if entry[1].item.kind in (ItemKind.MERGE_PR, ItemKind.ASSET)
        or is_merge_repair(entry[1].item)
    ]
    agent: list[tuple[int, Track, RankedItem]] = [
        (index, kind, entry)
        for index, (kind, entry) in enumerate(entries)
        if entry.item.kind not in (ItemKind.MERGE_PR, ItemKind.ASSET)
        and not is_merge_repair(entry.item)
    ]

    def key(row: tuple[int, Track, RankedItem]) -> tuple[int, int, int, int, int]:
        index, kind, entry = row
        item = entry.item
        required = item_node_requirement(kind, item)
        fits = (
            free_nodes is None
            or not item_needs_nodes(kind, item)
            or required <= int(free_nodes)
        )
        starved = (
            starve_s > 0
            and fits
            and now - _queue_entry_epoch(item) >= float(starve_s)
        )
        return (
            0 if item.id in reserved_ids else 1,
            0 if starved else 1,
            0 if fits else 1,
            -required,
            index,
        )

    agent.sort(key=key)
    return mechanical + [(kind, entry) for _index, kind, entry in agent]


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
            if item.kind is ItemKind.ASSET:
                # Mechanical acquisition cards consume no track or stage cap;
                # they are bounded only by the global max_parallel_runs cap.
                continue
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
        merge_lane_cap: int | None = MERGE_LANE_CAP_DEFAULT,
        merge_queue_fill: bool = True,
        merge_queue_depth: int = MERGE_QUEUE_DEPTH_DEFAULT,
        merge_batch: MergeBatchConfig | None = None,
        state_path: Path | None = None,
        deploy_pending_path: Path | None = None,
        lease_manager: LeaseManager | None = None,
        caps_view: CapsView | None = None,
        autonomy_store: AutonomyStore | None = None,
        spend_store: Any | None = None,
        pr_list_fn: Callable[[], list[dict[str, Any]]] | None = None,
        pr_list_ttl_s: float = 60.0,
        pr_repo_dir: Path | None = None,
        pr_gh_bin: str = "",
        repo_dir: Path | None = None,
        recipe_validator: Callable[[str], Sequence[Any]] | None = None,
        queue_starve_s: float = 900.0,
        deferral_cooldown_s: float = DEFERRAL_COOLDOWN_S,
        intake: IntakePolicy | None = None,
        intake_repo_dir: Path | None = None,
        intake_usable_nodes: int | None = None,
        repin_limits: RepinLimits | None = None,
        track_policies: TrackPolicies | Callable[[], TrackPolicies] | None = None,
        retest_allowance_fn: Callable[[], int] | None = None,
        repair_batch: RepairBatchConfig | None = None,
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
        self._active = ActiveClock(db)
        if lease_manager is not None:
            lease_manager.set_ttl_gate(self._factory_ttl_eligible)
        self._paused = initially_paused
        self._pause_actor = ""
        self._pause_source = ""
        self._pause_reason = ""
        self._paused_at = ""
        self._support_dispatch = bool(support_dispatch)
        self._support_max_attempts = max(1, int(support_max_attempts))
        self._merge_lane_cap_default = (
            None if merge_lane_cap is None else max(1, int(merge_lane_cap))
        )
        self._merge_queue_fill = bool(merge_queue_fill)
        self._merge_queue_depth = max(1, int(merge_queue_depth))
        self._merge_batch = merge_batch
        self._state_path = state_path
        self._deploy_pending_path = (
            Path(deploy_pending_path) if deploy_pending_path is not None else None
        )
        self._last_change: dict[str, Any] | None = None
        # Policy-driven promotion out of ``discovery`` (see intake.py); off by default.
        self._intake = intake or IntakePolicy()
        self._intake_repo_dir = Path(intake_repo_dir) if intake_repo_dir is not None else None
        self._intake_usable_nodes = intake_usable_nodes
        # Re-pin ceilings from [scheduler.repin] / env; the loader already
        # refused an invalid one, so nothing here clamps.
        self._repin_limits = repin_limits or DEFAULT_REPIN_LIMITS
        # Both discovery policies come from one accessor; slice C backs it with
        # the live policy store, and a test may inject a fixed pair.
        self._track_policies_source = track_policies
        # The one budget row bounds how many times a card may be retested; the
        # scheduler reads it through this callable so a live edit applies.
        self._retest_allowance_fn = retest_allowance_fn
        self._repair_batch = repair_batch or RepairBatchConfig()
        self._last_intake: dict[str, Any] = {}
        if state_path is not None:
            persisted = self.persisted_state()
            if persisted is not None:
                last = persisted.get("last_change")
                if isinstance(last, dict):
                    self._last_change = {
                        "action": str(last.get("action") or ""),
                        "actor": str(last.get("actor") or ""),
                        "source": str(last.get("source") or ""),
                        "reason": str(last.get("reason") or ""),
                        "at": str(last.get("at") or ""),
                        "client": normalize_client(last.get("client")),
                    }
                if initially_paused and bool(persisted.get("paused")):
                    self._pause_actor = str(persisted.get("actor") or "")
                    self._pause_source = str(persisted.get("source") or "")
                    self._pause_reason = str(persisted.get("reason") or "")
                    self._paused_at = str(persisted.get("at") or "")
        # Legacy pair: the default support cap until ``scheduler limits reseed``
        # writes it into the budget document; never a second live lever.
        self._limits = caps_view or CapsView(
            BudgetStore(None),
            default_global_total=MAX_LIMIT,
            default_support_cap=max(1, int(support_max_runs))
            + max(0, int(support_overflow_runs)),
            default_merge_lane_cap=self._merge_lane_cap_default,
        )
        self._autonomy = autonomy_store
        self._spend = spend_store
        self._pr_list_fn = pr_list_fn
        self._pr_list_ttl_s = max(0.0, float(pr_list_ttl_s))
        # The same threshold health uses to report a starved queued item; at
        # dispatch it lifts the item above larger reservations.
        self._queue_starve_s = max(0.0, float(queue_starve_s))
        self._deferral_cooldown_s = max(0.0, float(deferral_cooldown_s))
        # (monotonic stamp, views or None after a failed listing)
        self._pr_list_cache: tuple[float, list[dict[str, Any]] | None] | None = None
        self._pr_repo_dir = Path(pr_repo_dir) if pr_repo_dir is not None else None
        self._pr_gh_bin = str(pr_gh_bin or "")
        self._repo_dir = Path(repo_dir) if repo_dir is not None else None
        self._recipe_validator = recipe_validator
        # PR numbers the last reconcile pass proved CLOSED/MERGED; a repair
        # card for one of these is never dispatched.
        self._closed_pr_states: dict[int, str] = {}
        self._last_skipped: dict[str, str] = {}

    @property
    def repin_limits(self) -> RepinLimits:
        """The live re-pin ceilings and each value's source, for the status surface."""
        return self.track_policies().intake_repin.limits

    @property
    def state_path(self) -> Path | None:
        return self._state_path

    @property
    def skip_reasons(self) -> dict[str, str]:
        """The per-item dispatch decision the last tick recorded, by item id."""
        return dict(self._last_skipped)

    def intake_report(self) -> dict[str, Any]:
        """What the last intake pass did; empty until the first tick with the policy on."""
        return dict(self._last_intake)

    def track_policies(self) -> TrackPolicies:
        """The two discovery-track policies in force for this tick."""
        source = self._track_policies_source
        if callable(source):
            return source()
        if source is not None:
            return source
        return resolve_track_policies(intake=self._intake, repin=self._repin_limits)

    def _stage_state(self, stage: Stage) -> dict[str, Any]:
        try:
            return self._db.get_stage_state(stage) or {}
        except Exception:  # noqa: BLE001 - a state read must not stop the pass
            LOGGER.exception("stage state read failed for %s", stage.value)
            return {}

    def _stage_due(self, stage: Stage, min_interval_s: float, now: float) -> bool:
        """False while the stage's last pass is younger than its cadence."""
        if min_interval_s <= 0:
            return True
        last = _iso_epoch(self._stage_state(stage).get("last_started_at"))
        return not last or now - last >= float(min_interval_s)

    def _record_stage_state(
        self,
        stage: Stage,
        *,
        started_at: str,
        outcome: str,
        detail: str,
        actor: str,
    ) -> None:
        """Stamp one pass's cadence and verdict, then audit it."""
        finished_at = utc_now_iso()
        try:
            self._db.upsert_stage_state(
                stage,
                started_at=started_at,
                finished_at=finished_at,
                outcome=outcome,
                detail=detail,
            )
        except Exception:  # noqa: BLE001 - bookkeeping must not stop the pass
            LOGGER.exception("stage state write failed for %s", stage.value)
        try:
            self._db.append_event(
                "scheduler",
                "scheduler",
                f"scheduler.{stage.value}_pass",
                actor=actor,
                payload={
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "outcome": outcome,
                    "detail": detail,
                },
            )
        except Exception:  # noqa: BLE001 - the audit trail is best effort here
            LOGGER.exception("stage pass audit write failed for %s", stage.value)

    def _run_intake(self, budget: Mapping[str, Any] | None) -> dict[str, Any]:
        """Promote intake_new cards under the live policy; never fatal to a tick."""
        policy = self.track_policies().intake_new
        if not policy.enabled:
            self._last_intake = IntakeReport(enabled=False).to_dict()
            return self._last_intake
        stage = Stage.INTAKE_NEW
        now = self._clock()
        if not self._stage_due(stage, policy.min_interval_s, now):
            # Inside the cadence: this tick ran no pass, so it reports none.
            return IntakeReport(enabled=True).to_dict()
        started_at = utc_now_iso()
        outcome = "ok"
        try:
            report: IntakeReport = run_intake(
                self._db,
                policy,
                stage=stage,
                now=now,
                budget=budget,
                usable_nodes=self._intake_usable_nodes,
                repo_dir=self._intake_repo_dir,
            )
        except Exception:  # noqa: BLE001 - intake must never stop dispatch
            LOGGER.exception("intake pass failed")
            report = IntakeReport(enabled=True, error="intake pass failed")
        if report.error:
            outcome = "error"
        self._last_intake = report.to_dict()
        detail = (
            f"promoted {len(report.promoted)}, "
            f"routed {len(report.routed)}, "
            f"retired {len(report.retired)}, "
            f"refused {sum(report.counts.values())}, "
            f"screened out {len(report.screened_out)}"
        )
        if report.error:
            detail = f"{report.error}; {detail}"
        self._record_stage_state(
            stage,
            started_at=started_at,
            outcome=outcome,
            detail=detail,
            actor="scheduler:intake",
        )
        if report.promoted or report.screened_out or report.routed:
            LOGGER.info(
                "intake_new: promoted %d, routed %d, screened out %d: %s",
                len(report.promoted),
                len(report.routed),
                len(report.screened_out),
                ", ".join(report.promoted[:8]),
            )
        return self._last_intake

    def deploy_fence(self) -> DeployFence:
        """Read the pending marker; the deploy command clears it, never a worker."""
        if self._deploy_pending_path is None:
            return DeployFence()
        return read_deploy_pending(self._deploy_pending_path)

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
            "repair_cap": "unlimited" if limits.merge_repair is None else "capped",
            "merge_lane_cap": limits.merge_lane_cap,
            "merge_lane": "unlimited" if limits.merge_lane_cap is None else "capped",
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
            "disabled_caps": self._limits.disabled_caps(limits),
            "cap_provenance": self._limits.provenance(),
            "intake": self.intake_report(),
        }

    def update_limits(self, payload: Any, *, actor: str = "operator") -> dict[str, Any]:
        """Validate and persist the caps section, then report the new effective set."""
        overrides = self._limits.write(payload, actor=actor)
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
        """The live policy report; ``overview`` is the one row set every surface renders."""
        if self._autonomy is None:
            return None
        report = self._autonomy.report()
        report["overview"] = self.autonomy_overview()
        return report

    def autonomy_overview(self) -> dict[str, Any] | None:
        """The autonomy view model, composed once in ``autonomy.overview``."""
        if self._autonomy is None:
            return None
        return overview(self._autonomy, self._db, budget=self.budget_state())

    def update_resolver(self, enabled: bool, *, actor: str = "operator") -> dict[str, Any]:
        """Flip the live resolver kill switch and audit the change."""
        if self._autonomy is None:
            raise ValueError("gate autonomy is not configured")
        self._autonomy.update_resolver(enabled)
        report = self.autonomy_report()
        self._db.append_event(
            "gate",
            "autonomy",
            "gate.autonomy_updated",
            actor=actor,
            payload={"resolver": enabled, "file": str(self._autonomy.path)},
        )
        return report

    def update_autonomy(
        self, gate_type: str, auto_approve: bool, *, actor: str = "operator"
    ) -> dict[str, Any]:
        """Flip one gate type's switch, persist it, and audit the change."""
        if self._autonomy is None:
            raise ValueError("gate autonomy is not configured")
        if gate_type == PR_MERGE_SWITCH:
            self._autonomy.update_pr_merge(auto_approve)
            report = self.autonomy_report()
            effective = report["auto_approve"]
        else:
            effective = self._autonomy.update(gate_type, auto_approve)
            report = self.autonomy_report()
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

    def update_autonomy_class(
        self, decision_class: str, auto_approve: bool, *, actor: str = "operator"
    ) -> dict[str, Any]:
        """Flip one decision-class switch, persist it, and audit the change."""
        if self._autonomy is None:
            raise ValueError("gate autonomy is not configured")
        effective = self._autonomy.update_class(decision_class, auto_approve)
        report = self.autonomy_report()
        self._db.append_event(
            "gate",
            "autonomy",
            "gate.autonomy_updated",
            actor=actor,
            payload={
                "decision_class": decision_class,
                "auto_approve": auto_approve,
                "file": (
                    str(self._autonomy.path) if self._autonomy.path is not None else None
                ),
                "decision_class_map": effective,
                "auto_approve_map": report["auto_approve"],
                PR_MERGE_SWITCH: report[PR_MERGE_SWITCH],
            },
        )
        return report

    @property
    def spend(self) -> Any | None:
        return self._spend

    def budget_state(self) -> dict[str, Any]:
        """The live spend state; empty without a store, never fatal to dispatch."""
        if self._spend is None:
            return {}
        try:
            state = read_budget_state(self._db, self._spend.document(), self._clock())
        except Exception:  # noqa: BLE001 - a broken ledger read must not stop dispatch
            LOGGER.exception("spend budget read failed")
            return {}
        self._emit_budget_tier(state)
        return state

    def _emit_budget_tier(self, state: Mapping[str, Any]) -> None:
        """One ``spend.budget_tier`` event per (window, tier): warn, pause or stop."""
        tier = str(state.get("status") or "")
        if not state.get("configured") or tier not in {"warn", "pause", "stop"}:
            return
        window_start = str(state.get("window_start") or "")
        try:
            existing = self._db.list_recent_events(
                entity_type="spend",
                entity_id="budget",
                event_type="spend.budget_tier",
                limit=100,
            )
        except Exception:  # noqa: BLE001 - dedupe is best-effort; never fatal
            existing = []
        for event in existing:
            payload = event.payload if isinstance(event.payload, dict) else {}
            if (
                str(payload.get("window_start") or "") == window_start
                and str(payload.get("tier") or "") == tier
            ):
                return
        try:
            self._db.append_event(
                "spend",
                "budget",
                "spend.budget_tier",
                actor="policy",
                payload={
                    "window": state.get("window"),
                    "window_start": window_start,
                    "tier": tier,
                    "spent_usd": state.get("spent_usd"),
                    "total_usd": state.get("total_usd"),
                    "pct": state.get("pct"),
                },
            )
        except Exception:  # noqa: BLE001 - an audit write must not stop dispatch
            LOGGER.exception("could not record spend budget tier")

    def resolve_policy_gates(self, budget: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """The one policy resolver call: gate-type switch AND class switch AND budget."""
        if self._autonomy is None:
            return {"resolved": [], "skipped": [], "raced": []}
        live_budget = self.budget_state() if budget is None else budget
        return resolve_owner_gates(
            self._db,
            self._autonomy.resolve(),
            self._autonomy.resolve_classes(),
            budget=live_budget,
        )

    def _repin_ingest_pass(self, budget: Mapping[str, Any] | None = None) -> None:
        """Promote executable re-pin cards while the intake_repin policy is on.

        Promotion is a stage transition, not a launch, so it runs even while
        dispatch is paused: the same card would be promoted by the resuming tick,
        and every refusal is recorded on the card. The tick's one budget read is
        passed through; promotion stops when it cannot cover the next item.
        The switch and the ceilings come from the one track-policy accessor.
        """
        if self._repo_dir is None:
            return
        policy = self.track_policies().intake_repin
        if not policy.enabled:
            return
        stage = Stage.INTAKE_REPIN
        now = self._clock()
        if not self._stage_due(stage, policy.min_interval_s, now):
            return
        started_at = utc_now_iso()
        outcome = "ok"
        detail = "promoted 0, requeued 0"
        try:
            reconciled = repin_ingest.reconcile_untriaged(
                self._db, actor="repin-reconcile", apply=True, now=self._clock()
            )
            if reconciled["dispositions"]:
                LOGGER.info(
                    "repin reconcile: %d disposition(s), %d gate(s)",
                    len(reconciled["dispositions"]),
                    len(reconciled["gates"]),
                )
        except Exception:  # noqa: BLE001 - one bad card must not stop the tick
            LOGGER.exception("repin reconcile pass failed")
        try:
            allowance = (
                int(self._retest_allowance_fn())
                if self._retest_allowance_fn is not None
                else None
            )
            report = repin_ingest.promote_repin_discovery(
                self._db,
                enabled=True,
                repo_dir=self._repo_dir,
                available_nodes=self._available_nodes_fn,
                recipe_validator=self._recipe_validator,
                limits=policy.limits,
                budget=budget,
                retest_allowance=allowance,
                now=now,
                actor="repin-ingest",
            )
        except Exception:  # noqa: BLE001 - one bad card must not stop the tick
            LOGGER.exception("repin ingest pass failed")
            self._record_stage_state(
                stage,
                started_at=started_at,
                outcome="error",
                detail="repin ingest pass failed",
                actor="repin-ingest",
            )
            return
        detail = (
            f"promoted {len(report['promoted'])}, "
            f"requeued {len(report['requeued'])}, "
            f"refused {len(report['refused'])}"
        )
        self._record_stage_state(
            stage, started_at=started_at, outcome=outcome, detail=detail, actor="repin-ingest"
        )
        if report["promoted"] or report["requeued"]:
            LOGGER.info(
                "repin ingest: promoted %d card(s), requeued %d unmeasured card(s)",
                len(report["promoted"]),
                len(report["requeued"]),
            )

    def _resolve_gates_pass(self, budget: Mapping[str, Any] | None = None) -> None:
        """Resolve switched-on owner gates; a decision is not a launch.

        Runs even while dispatch is paused: the same table decides the same
        gates, only earlier, and no queued item is transitioned or dispatched.
        ``budget`` is the tick's one read, so the pass and dispatch agree.
        """
        if self._autonomy is None:
            return
        try:
            report = self.resolve_policy_gates(budget)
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
        if self._autonomy is None:
            return
        try:
            report = self.resolve_policy_gates(budget)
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

    def _merge_queue_pass(self) -> None:
        """Reconcile every open factory PR through the board's own seams."""
        if self._autonomy is None or self._pr_list_fn is None:
            return
        try:
            if not self._autonomy.pr_merge():
                return
            views = self._live_pr_list()
            if views is None:
                return
            report = reconcile_open_pull_requests(
                self._db,
                views=views,
                lane_cap=self._limits.resolve().merge_lane_cap,
                repo_dir=self._pr_repo_dir,
                gh_bin=self._pr_gh_bin,
                merge_queue_fill=self._merge_queue_fill,
                merge_queue_depth=self._merge_queue_depth,
                merge_batch=self._merge_batch,
                repair_batch=self._repair_batch,
                refresh_views=lambda: self._live_pr_list(refresh=True),
            )
            self._closed_pr_states = {
                int(number): str(state)
                for number, state in (report.get("closed_pr_states") or {}).items()
            }
        except Exception:  # noqa: BLE001 - policy work must not stop dispatch
            LOGGER.exception("PR reconcile pass failed")
            return
        counts = report.get("counts") or {}
        # The summary line carries only a count; each failure names its PR,
        # card, exception type and message or the instrument is blind.
        for error in report["errors"]:
            LOGGER.warning("PR reconcile error: %s", error)
        if (
            report["queued"]
            or report["retried"]
            or report["closed"]
            or report["resolved_jobs"]
            or report["retired_repairs"]
            or report["batch_repairs"]
            or report["adopted"]
            or report["escalated"]
            or report["escalations_applied"]
            or report["errors"]
        ):
            LOGGER.info(
                "PR reconcile: rows=%d queue=%d repair=%d close=%d wait=%d "
                "queued=%d retried=%d closed=%d jobs=%d repairs=%d batches=%d "
                "adopted=%d escalated=%d applied=%d errors=%d",
                len(report["rows"]),
                int(counts.get("queue") or 0),
                int(counts.get("repair") or 0),
                int(counts.get("close") or 0),
                int(counts.get("wait") or 0),
                len(report["queued"]),
                len(report["retried"]),
                len(report["closed"]),
                len(report["resolved_jobs"]),
                len(report["retired_repairs"]),
                len(report["batch_repairs"]),
                len(report["adopted"]),
                len(report["escalated"]),
                len(report["escalations_applied"]),
                len(report["errors"]),
            )
        queue = report.get("merge_queue") or {}
        if queue.get("enabled") and (
            queue.get("enqueued_count") or queue.get("ejected") or queue.get("errors")
        ):
            LOGGER.info(
                "merge queue: enqueued=%d queued_before=%s depth=%s free_slots=%s "
                "armed_pending=%s ejected=%d merge_group_seconds=%s drain_minutes=%s",
                int(queue.get("enqueued_count") or 0),
                queue.get("queued_before"),
                queue.get("depth"),
                queue.get("free_slots"),
                queue.get("armed_pending"),
                len(queue.get("ejected") or []),
                queue.get("merge_group_seconds"),
                queue.get("drain_minutes"),
            )

    def _live_pr_list(self, *, refresh: bool = False) -> list[dict[str, Any]] | None:
        """The open-PR listing, cached for a minute; ``None`` while gh cannot answer."""
        now = self._clock()
        cached = self._pr_list_cache
        if not refresh and cached is not None and now - cached[0] < self._pr_list_ttl_s:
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

    def _persist_state(
        self,
        *,
        actor: str,
        reason: str,
        source: str = "unspecified",
        client: Any = None,
    ) -> None:
        """Write the intentional state atomically; persistence failure never blocks dispatch."""
        if self._state_path is None:
            return
        record = {
            "paused": self._paused,
            "actor": actor,
            "source": source,
            "at": utc_now_iso(),
            "reason": reason,
            "client": normalize_client(client),
            "last_change": self.last_change,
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
    def pause_identity(self) -> dict[str, Any]:
        """The persisted pause, as recorded when the pause was set."""
        return {
            "actor": self._pause_actor,
            "reason": self._pause_reason,
            "at": self._paused_at,
            "source": self._pause_source,
        }

    @property
    def paused_at(self) -> str:
        return self._paused_at

    @property
    def last_change(self) -> dict[str, Any] | None:
        """Copy of the last pause/resume transition; ``None`` when unknown."""
        if self._last_change is None:
            return None
        record = dict(self._last_change)
        record["client"] = dict(record.get("client") or {})
        return record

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

    def pause(
        self,
        *,
        actor: str = "",
        reason: str = "",
        source: str = "",
        client: Any = None,
    ) -> bool:
        """Pause scheduling; ``True`` when this call changed the state."""
        actor, source = request_identity(actor, source, default_source="unspecified")
        client_record = normalize_client(client)
        changed = not self._paused
        # The runtime always starts paused, so its first operator pause never
        # flips the bit. Record an unattributed pause even then: the persisted
        # state is what a restart rehydrates, and an ownerless pause cannot be
        # self-released by anyone. An already-attributed pause stays untouched.
        record = changed or not self._pause_actor
        at = utc_now_iso()
        if record:
            now = self._clock()
            self._active.freeze_all(now, reason="scheduler_paused")
            self._paused = True
            self._pause_actor = actor
            self._pause_source = source
            self._pause_reason = reason
            self._paused_at = at
            self._last_change = {
                "action": "pause",
                "actor": actor,
                "source": source,
                "reason": reason,
                "at": at,
                "client": client_record,
            }
        self._db.append_event(
            "scheduler",
            "scheduler",
            "scheduler.paused",
            actor=actor,
            payload={
                "changed": changed,
                "source": source,
                "reason": reason,
                "client": client_record,
            },
        )
        if record:
            self._persist_state(
                actor=actor, reason=reason, source=source, client=client_record
            )
        return changed

    def _may_self_release(self, *, actor: str, reason: str) -> bool:
        """True when ``actor`` may lift the current pause without a minted intent.

        A non-interactive actor may lift only the pause it wrote itself, with the
        same reason. Human-surface actors and unattributed pauses always need an
        intent, and the deploy command keeps its own actor-only path.
        """
        if not self._pause_actor:
            return False
        pause_base = actor_base(self._pause_actor)
        if pause_base in INTERACTIVE_ACTORS or pause_base == "unknown":
            return False
        if pause_base == DEPLOY_ACTOR:
            return actor_base(actor) == DEPLOY_ACTOR
        return (
            actor.strip() == self._pause_actor.strip()
            and reason.strip() == self._pause_reason.strip()
        )

    def mint_resume_intent(
        self,
        *,
        actor: str,
        source: str = "",
        ttl_s: float | None = None,
        instruction: str = "",
    ) -> dict[str, Any]:
        """Mint the one-time token an interactive surface hands to :meth:`resume`.

        Only the terminal CLI, the TUI pause screen and the board's resume button
        call this; no HTTP route mints one, so a worker request cannot obtain it.
        """
        kwargs: dict[str, Any] = {
            "actor": actor,
            "source": source,
            "instruction": instruction,
        }
        if ttl_s is not None:
            kwargs["ttl_s"] = ttl_s
        return self._db.mint_resume_intent(**kwargs)

    def _refuse_resume(
        self,
        *,
        actor: str,
        source: str,
        reason: str,
        client: dict[str, str],
        intent_state: str,
        detail: str,
        code: str = "scheduler.resume_refused_missing_intent",
    ) -> None:
        """Audit a resume that carried no usable human intent, then refuse it."""
        self._db.append_event(
            "scheduler",
            "scheduler",
            "scheduler.resume_refused",
            actor=actor,
            payload={
                "source": source,
                "reason": reason,
                "refused_actor": actor,
                "intent_state": intent_state,
                "error": code,
                "pause_actor": self._pause_actor,
                "pause_source": self._pause_source,
                "pause_reason": self._pause_reason,
                "pause_at": self._paused_at,
                "client": client,
                "override": (
                    "mint a one-time resume intent: the TUI pause screen, the "
                    "board's resume button, or `autofactory scheduler resume` on a terminal"
                ),
            },
        )
        raise ResumeRefusedError(detail, code=code)

    def resume(
        self,
        *,
        intent: str = "",
        actor: str = "",
        reason: str = "",
        source: str = "",
        client: Any = None,
    ) -> bool:
        """Resume scheduling; ``True`` when this call changed the state.

        A non-interactive actor may self-release only the pause it wrote itself
        with the same actor and reason; a human-attributed or unattributed pause
        consumes a one-time intent a human minted in an interactive surface, and
        the intent's record names the actor: the request body can never assert a
        human identity.
        """
        actor, source = request_identity(actor, source, default_source="unspecified")
        consuming_actor = actor
        client_record = normalize_client(client)
        missing = self.missing_stage_handlers
        if missing:
            raise SchedulerNotReadyError(
                "cannot resume scheduling; missing stage handlers: " + ", ".join(missing)
            )
        # The deploy command and a worker may lift only the pause they wrote
        # themselves; a human's or an unattributed pause needs a minted intent.
        self_release = self._paused and self._may_self_release(
            actor=actor, reason=reason
        )
        grant_record: dict[str, Any] | None = None
        token = str(intent or "").strip()
        if token or (self._paused and self._pause_actor and not self_release):
            record, intent_state = self._db.consume_resume_intent(token)
            if record is None:
                refused_code = {
                    "expired": "scheduler.resume_refused_intent_expired",
                    "used": "scheduler.resume_refused_intent_used",
                }.get(intent_state, "scheduler.resume_refused_missing_intent")
                self._refuse_resume(
                    actor=actor,
                    source=source,
                    reason=reason,
                    client=client_record,
                    intent_state=intent_state,
                    detail=(
                        f"refusing to resume scheduling for {actor!r}: a resume needs "
                        "a one-time intent minted in an interactive surface (the TUI "
                        "pause screen, the board's resume button, or `autofactory "
                        f"scheduler resume` in a terminal); the intent is {intent_state}. "
                        f"The pause was set by {self._pause_actor or 'unknown'} from "
                        f"{self._pause_source or 'unknown source'} at "
                        f"{self._paused_at or 'unknown'} with reason "
                        f"{self._pause_reason or 'unknown'}. A non-interactive actor "
                        "may lift only a pause it set itself with the same actor and "
                        "reason; a human-attributed or unattributed pause needs a "
                        "minted intent. A worker may pause the factory but only a "
                        "human may resume a human's pause."
                    ),
                    code=refused_code,
                )
            grant_record = record
            actor = str(record["actor"] or "unknown")
            source = str(record["source"] or source)
        pause_actor = self._pause_actor
        pause_reason = self._pause_reason
        changed = self._paused
        if changed:
            self._active.freeze_all(self._clock(), reason="scheduler_resumed")
        self._paused = False
        self._pause_actor = ""
        self._pause_source = ""
        self._pause_reason = ""
        self._paused_at = ""
        at = utc_now_iso()
        self._last_change = {
            "action": "resume",
            "actor": actor,
            "source": source,
            "reason": reason,
            "at": at,
            "client": client_record,
        }
        self._db.append_event(
            "scheduler",
            "scheduler",
            "scheduler.resumed",
            actor=actor,
            payload={
                "changed": changed,
                "source": source,
                "reason": reason,
                "self_release": bool(self_release),
                "pause_actor": pause_actor,
                "pause_reason": pause_reason,
                "consuming_actor": consuming_actor,
                "grant_id": (grant_record or {}).get("grant_id", ""),
                "grant_actor": (grant_record or {}).get("actor", ""),
                "instruction": (grant_record or {}).get("instruction", ""),
                "client": client_record,
            },
        )
        self._persist_state(actor=actor, reason=reason, source=source, client=client_record)
        if changed:
            try:
                now = self._clock()
                budget = self.budget_state()
                fence = self.deploy_fence()
                self._sync_active_clocks(now, budget=budget, fence=fence)
                self._wait_deadline_pass(
                    now, budget=budget, fence=fence
                )
            except Exception:  # noqa: BLE001 - a clock error must not block resume
                LOGGER.exception("active-time resume observation failed")
        return changed

    def register_handler(self, stage: Stage, handler: Callable[[Item], Any]) -> None:
        self._handlers[stage] = handler

    def register_support_handler(self, stage: Stage, handler: Callable[[Item], Any]) -> None:
        self._support_handlers[stage] = handler

    def _item_holds_nodes(self, item: Item, required_nodes: int | None = None) -> bool:
        """True when a live lease already holds the item's nodes."""
        required = int(item.node_cost) if required_nodes is None else int(required_nodes)
        try:
            return any(
                lease.item_id == item.id
                and not lease.permanent
                and len(lease.node_ids) >= required
                for lease in self._db.list_active_leases()
            )
        except Exception:  # noqa: BLE001 - fall back to the free-node probe
            return False

    def expire_unused_leases(self, now: float | None = None) -> list[str]:
        """Release ended leases that never recorded a launch.

        A lease with no launch identity never started a workload, so releasing it
        is safe and returns the nodes to the free pool; a launched lease is left
        to ``LeaseManager.reap_and_expire_stale_leases`` for verified teardown.
        """
        ts = self._clock() if now is None else now
        if self._leases is not None:
            try:
                self._leases.expire_reservations(now=ts, actor="scheduler")
            except Exception:  # noqa: BLE001 - the next tick retries
                LOGGER.exception("reservation expiry failed")
        released: list[str] = []
        for lease in self._db.list_reapable_leases(now=ts):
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

    def _exclusive_boot_wait(self, item: Item) -> str:
        """Reserve an exclusive boot's window; return a skip reason while it waits.

        The factory owns the whole window: dispatch creates the reservation
        (``holder_item_id`` is this item), and the item stays queued -- with the
        waiting reason recorded on its own spec -- until the reservation holds
        every node.  Nothing else may take those nodes meanwhile.
        """
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        boot = support.get("verification_boot") if isinstance(support, dict) else None
        if (
            not isinstance(boot, dict)
            or not bool(boot.get("exclusive"))
            or item.stage is not Stage.VERIFYING
            or self._leases is None
        ):
            return ""
        reservation = self._exclusive_window(item, boot)
        if reservation is None:
            return "exclusive_reservation_error"
        pending = {row.id for row in self._leases.pending_reservations()}
        if reservation.id in pending:
            waiting = ", ".join(self._leases.waiting_on(reservation))
            self._record_exclusive_wait(item, reservation, waiting)
            return f"exclusive_waiting:{reservation.id}"
        self._record_exclusive_wait(item, reservation, "")
        return ""

    def _exclusive_window(self, item: Item, boot: dict[str, Any] | None = None):
        """Return the item's exclusive reservation, creating it on first sight."""
        if self._leases is None:
            return None
        if boot is None:
            support = item.spec.get("support") if isinstance(item.spec, dict) else None
            boot = support.get("verification_boot") if isinstance(support, dict) else None
        if not isinstance(boot, dict) or not bool(boot.get("exclusive")):
            return None
        active = [
            row for row in self._db.list_reservations() if row.holder_item_id == item.id
        ]
        if active:
            return active[-1]
        pin = tuple(str(n) for n in (boot.get("pin_hosts") or ()))
        shape = int(boot.get("node_cost") or item.node_cost or 1)
        # The window lives for the item's allowed budget, not its short estimate.
        budget = item.spec.get("budget") if isinstance(item.spec, dict) else None
        allowed_h = budget.get("allowed_h") if isinstance(budget, dict) else None
        try:
            hours = float(allowed_h) if allowed_h else float(item.estimate_h or 0.0)
        except (TypeError, ValueError):
            hours = float(item.estimate_h or 0.0)
        ttl_s = max(2 * 3600.0, hours * 3600.0)
        try:
            return self._leases.reserve(
                pin,
                holder=f"item:{item.id}",
                reason=f"exclusive boot for {item.title}"[:300],
                ttl_s=ttl_s,
                purpose=LeasePurpose.BENCHMARK,
                node_cost=None if pin else shape,
                memory_risky=item.memory_risky,
                item_id=item.id,
                holder_item_id=item.id,
                actor="scheduler",
                origin=ORIGIN_AGENT,
            )
        except Exception as exc:  # noqa: BLE001 - the item waits with its own reason
            self._record_exclusive_wait(item, None, str(exc)[:300])
            return None

    def _ensure_exclusive_windows(self) -> None:
        """Create every queued exclusive item's reservation before any dispatch."""
        if self._leases is None:
            return
        for item in self._db.list_items(
            status=ItemStatus.QUEUED, track=Track.SUPPORT
        ):
            if item.stage is not Stage.VERIFYING or self._support_block_reason(item):
                continue
            if is_merge_repair(item) and _repair_closed_state(item, self._closed_pr_states):
                continue
            self._exclusive_window(item)

    def _record_exclusive_wait(
        self, item: Item, reservation: Any, waiting: str
    ) -> None:
        """Record the exclusive window's state on the item so a wait is not a mystery."""
        support = item.spec.get("support") if isinstance(item.spec, dict) else {}
        current = (
            support.get("reservation") if isinstance(support.get("reservation"), dict) else {}
        )
        state = {
            "id": reservation.id if reservation is not None else "",
            "node_ids": list(reservation.node_ids) if reservation is not None else [],
            "waiting_on": waiting,
            "expires_at": reservation.expires_at if reservation is not None else 0.0,
            "at": utc_now_iso(),
        }
        if state["id"] == current.get("id") and state["waiting_on"] == current.get("waiting_on"):
            return
        fresh = self._db.get_item(item.id) or item
        spec = dict(fresh.spec) if isinstance(fresh.spec, dict) else {}
        spec_support = dict(spec.get("support") or {})
        spec_support["reservation"] = state
        spec["support"] = spec_support
        try:
            self._db.update_item(
                fresh.id,
                expected_version=fresh.version,
                spec=spec,
                actor="scheduler",
            )
        except Exception:  # noqa: BLE001 - the next tick records it
            pass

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
        if self._paused:
            # A pause can land between the tick's opening check and this item.
            skipped[item.id] = "scheduler_paused"
            return False
        handlers = self._support_handlers if kind is Track.SUPPORT else self._handlers
        handler = handlers.get(item.stage)
        if handler is None:
            prefix = "no_support_handler" if kind is Track.SUPPORT else "no_handler"
            skipped[item.id] = f"{prefix}:{item.stage.value}"
            return False

        # A repeated deferral is a wait, not item history: hold the run for the
        # cooldown instead of re-dispatching it every tick. The same fingerprint
        # bumps the deferral counter only; the item keeps its version.
        deferral = self._db.get_deferral(item.id)
        if deferral is not None:
            if deferral.stage != item.stage.value:
                self._db.clear_deferral(item.id)
            elif self._deferral_cooldown_s > 0:
                now = self._clock()
                if (
                    deferral.blockers == self._db.active_blocker_nodes(now=now)
                    and now - deferral.last_attempt_at < self._deferral_cooldown_s
                ):
                    self._db.note_deferral(
                        item.id,
                        item.stage.value,
                        deferral.reason,
                        deferral.blockers,
                        now=now,
                        attempt=False,
                    )
                    skipped[item.id] = f"deferred:{deferral.reason}"
                    return False

        if kind is Track.SUPPORT:
            blocked = self._support_block_reason(item)
            if blocked:
                skipped[item.id] = blocked
                return False
            exclusive_wait = self._exclusive_boot_wait(item)
            if exclusive_wait:
                skipped[item.id] = exclusive_wait
                return False
            # Recording the window's state bumps the item's version; dispatch on
            # the fresh row so the queued -> running transition is not refused.
            item = self._db.get_item(item.id) or item
            if is_merge_repair(item):
                state = _repair_closed_state(item, self._closed_pr_states)
                if state:
                    skipped[item.id] = f"repair_target_{state.lower()}"
                    return False

        # Performance Assessment and support boot verification are the only stages
        # whose dispatch depends on free fleet capacity. Everything else is CPU work.
        needs_nodes = item_needs_nodes(kind, item)
        required_nodes = item_node_requirement(kind, item)
        if (
            needs_nodes
            and self._available_nodes_fn is not None
            and not self._item_holds_nodes(item, required_nodes)
        ):
            free_nodes = self._available_nodes_fn()
            if required_nodes > free_nodes:
                skipped[item.id] = f"insufficient_nodes:need={required_nodes},free={free_nodes}"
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
        if _force_turn_pending(item):
            fresh_spec = dict(item.spec) if isinstance(item.spec, dict) else {}
            fresh_spec.pop("wait_force_turn", None)
            try:
                self._db.update_item(
                    running_item.id,
                    expected_version=running_item.version,
                    actor="scheduler",
                    spec=fresh_spec,
                )
            except Exception:  # noqa: BLE001 - the turn is still one turn
                pass
        try:
            handler(running_item)
        except DispatchPaused:
            skipped[item.id] = "dispatch_refused:scheduler_paused"
            requeue_refused_dispatch(self._db, running_item, source="scheduler")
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
        budget: Mapping[str, Any] | None = None,
    ) -> str:
        """The one recorded skip reason when a live cap blocks this item, else ``""``."""
        if item.kind is ItemKind.MERGE_PR:
            # The merge lane: its own slot, exempt from the support track,
            # stage caps and the global total (a merge is not a stage turn).
            # ``merge_lane_cap`` is an optional upper bound, but dispatch is
            # single-flight: a second merge job stays queued while one runs, so
            # it can neither bounce on the merge lock nor abort a prepared batch.
            cap = limits.merge_lane_cap
            if cap is not None and merge_active >= cap:
                return "at_merge_lane_limit"
            if merge_active >= 1:
                return "merge_in_flight"
            return ""
        if item.kind is ItemKind.ASSET:
            # Acquisition cards are mechanical: exempt from the spend hard stop
            # and production track/stage caps, bounded by the global cap only.
            return ""
        stage = item.stage.value
        stage_cap = limits.stage_cap(stage)
        # A zero stage cap is an absolute operator stop: it refuses ordinary
        # dispatch, forced turns and merge-repair cards before their exemptions,
        # which only bypass a saturated positive (or unset) cap. The mechanical
        # merge-job and asset lanes returned above and keep their own exemptions.
        if stage_cap == 0:
            return f"at_stage_limit:{stage}"
        if is_merge_repair(item) and limits.merge_repair == 0:
            return "at_repair_limit"
        if _force_turn_pending(item):
            # A forced turn still obeys zero caps (and never starts a disabled
            # lane), but may bypass a saturated positive cap and spend limits.
            if not is_merge_repair(item) and limits.track_cap(kind) == 0:
                return f"at_track_limit:{kind.value}"
            if limits.stage_cap("troubleshooting") == 0:
                return "at_stage_limit:troubleshooting"
            return ""
        if is_merge_repair(item):
            # Repairs have their own live lever; they consume no support track or
            # stage cap, and the overall cap is checked by the caller. A null cap
            # is unlimited; 0 stops starts (handled above before forced turns).
            cap = limits.merge_repair
            if cap is not None and repair_active >= cap:
                return "at_repair_limit"
            return ""
        if budget:
            # A spend hard stop refuses only new agent work; the two mechanical
            # lanes above stay eligible, and running work is never cancelled.
            if budget.get("status") == "stop":
                return "at_spend_budget"
            scope = (budget.get("scopes") or {}).get(f"track:{kind.value}")
            if scope is not None and scope.get("spent_usd", 0.0) >= scope.get(
                "limit_usd", 0.0
            ):
                return f"at_spend_limit:{kind.value}"
        track_cap = limits.track_cap(kind)
        if track_active.get(kind.value, 0) >= track_cap:
            return f"at_track_limit:{kind.value}"
        if stage_cap is not None and stage_active.get(stage, 0) >= stage_cap:
            return f"at_stage_limit:{stage}"
        triage_cap = limits.stage_cap("troubleshooting")
        if triage_cap is not None and trouble_active >= triage_cap:
            return "at_stage_limit:troubleshooting"
        return ""

    def _factory_ttl_eligible(self) -> tuple[bool, str]:
        """Lease/reservation TTL eligibility: paused, fenced or spend-stopped holds freeze."""
        if self._paused:
            return False, "scheduler_paused"
        fence = self.deploy_fence()
        if fence.pending:
            return False, "deploy_pending"
        if self._spend is not None and hasattr(self._spend, "document"):
            try:
                state = read_budget_state(
                    self._db, self._spend.document(), self._clock()
                )
            except Exception:  # noqa: BLE001 - a broken ledger cannot freeze TTLs
                state = {}
            if state.get("status") == "stop":
                return False, "at_spend_budget"
        return True, ""

    def _build_active_gate(
        self,
        now: float,
        *,
        budget: Mapping[str, Any] | None,
        fence: DeployFence,
        limits: SchedulerLimits | None = None,
    ) -> Callable[[Item, str, float], tuple[bool, str]]:
        """The per-item eligibility predicate for active wait accrual."""
        if self._paused:
            reason = "scheduler_paused"
            return lambda _item, _state, _started: (False, reason)
        if fence.pending:
            reason = "deploy_pending"
            return lambda _item, _state, _started: (False, reason)
        if budget and budget.get("status") == "stop":
            reason = "at_spend_budget"
            return lambda _item, _state, _started: (False, reason)
        if limits is None:
            limits = self._limits.resolve()
        stage_active, track_active, total_active, trouble_active, merge_active, repair_active = (
            active_run_counts(self._db)
        )
        free_nodes: int | None = None
        if self._available_nodes_fn is not None:
            try:
                free_nodes = max(0, int(self._available_nodes_fn()))
            except Exception:  # noqa: BLE001 - capacity probe failure freezes, never expires
                free_nodes = 0
        pending_exclusive = set()
        if self._leases is not None:
            try:
                pending_exclusive = {
                    row.holder_item_id
                    for row in self._leases.pending_reservations(now=now)
                    if row.holder_item_id
                }
            except Exception:  # noqa: BLE001 - fall back to no exclusive block
                pending_exclusive = set()

        def item_eligible(item: Item) -> tuple[bool, str]:
            kind = item.track
            if item.kind is ItemKind.MERGE_PR:
                reason = self._limit_skip(
                    Track.SUPPORT,
                    item,
                    limits,
                    stage_active=stage_active,
                    track_active=track_active,
                    trouble_active=trouble_active,
                    merge_active=merge_active,
                    repair_active=repair_active,
                    budget=budget,
                )
                return (False, reason) if reason else (True, "")
            if limits.global_total == 0:
                return False, "at_global_limit"
            if (
                total_active >= limits.global_total
                and not _force_turn_pending(item)
            ):
                return False, "at_global_limit"
            reason = self._limit_skip(
                kind,
                item,
                limits,
                stage_active=stage_active,
                track_active=track_active,
                trouble_active=trouble_active,
                merge_active=merge_active,
                repair_active=repair_active,
                budget=budget,
            )
            if reason:
                return False, reason
            if kind is Track.SUPPORT:
                blocked = self._support_block_reason(item)
                if blocked:
                    return False, blocked
                support = item.spec.get("support") if isinstance(item.spec, dict) else None
                boot = (
                    support.get("verification_boot")
                    if isinstance(support, dict)
                    else None
                )
                if (
                    isinstance(boot, dict)
                    and bool(boot.get("exclusive"))
                    and item.stage is Stage.VERIFYING
                    and item.id in pending_exclusive
                ):
                    return False, "exclusive_waiting"
            if (
                item_needs_nodes(kind, item)
                and self._available_nodes_fn is not None
                and not self._item_holds_nodes(item, item_node_requirement(kind, item))
            ):
                required = item_node_requirement(kind, item)
                if free_nodes is None or required > free_nodes:
                    return False, f"insufficient_nodes:need={required},free={free_nodes or 0}"
            if item.next_retry_at and item.next_retry_at > now:
                return False, "retry_backoff"
            deferral = self._db.get_deferral(item.id)
            if deferral is not None and deferral.stage == item.stage.value:
                if (
                    self._deferral_cooldown_s > 0
                    and deferral.blockers == self._db.active_blocker_nodes(now=now)
                    and now - deferral.last_attempt_at < self._deferral_cooldown_s
                ):
                    return False, f"deferred:{deferral.reason}"
            return True, ""

        def referenced_items(owner: Item) -> list[Item] | None:
            """Support, blocker and gate work the wait depends on.

            ``None`` means a reference lookup failed: the wait freezes rather
            than letting a bad read expire it.
            """
            pending: list[Item] = []
            try:
                pending.extend(self._db.get_unresolved_blockers(owner.id))
            except Exception:  # noqa: BLE001 - a bad dependency read must not expire
                return None

            def add_gate_support(owner_id: str) -> None:
                for gate in self._db.list_gates(item_id=owner_id):
                    if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
                        continue
                    support_id = gates.support_item_id(gate)
                    work = self._db.get_item(support_id) if support_id else None
                    if work is None:
                        work = self._db.find_delegated_support_item(gate.id)
                    if work is not None:
                        pending.append(work)

            try:
                add_gate_support(owner.id)
                refs: list[Item] = []
                seen = {owner.id}
                while pending:
                    work = pending.pop(0)
                    if work.id in seen:
                        continue
                    seen.add(work.id)
                    if work.stage in (Stage.DONE, Stage.RETIRED) or work.status in (
                        ItemStatus.DONE,
                        ItemStatus.RETIRED,
                    ):
                        continue
                    refs.append(work)
                    pending.extend(self._db.get_unresolved_blockers(work.id))
                    add_gate_support(work.id)
                return refs
            except Exception:  # noqa: BLE001 - any lookup failure freezes the wait
                return None

        def referenced_block(work: Item) -> str:
            """Why referenced work cannot progress right now, or ``""``."""
            if work.status in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
                return ""
            if work.status is not ItemStatus.QUEUED:
                return f"referenced_work:{work.status.value}"
            if work.track is Track.SUPPORT and work.kind is not ItemKind.MERGE_PR:
                if not self._support_dispatch:
                    return "support_dispatch_off"
                if work.stage not in SUPPORT_DISPATCH_STAGES:
                    return f"referenced_stage_not_dispatchable:{work.stage.value}"
            try:
                if self._db.get_unresolved_blockers(work.id):
                    return "referenced_work_blocked"
                for status in (GateStatus.PENDING, GateStatus.DEFERRED):
                    if self._db.list_gates(item_id=work.id, status=status):
                        return "referenced_work_gated"
            except Exception:  # noqa: BLE001 - freeze on unknown state
                return "referenced_work_gated"
            if work.kind is not ItemKind.MERGE_PR:
                if limits.global_total == 0:
                    return "at_global_limit"
                if total_active >= limits.global_total and not _force_turn_pending(work):
                    return "at_global_limit"
            reason = self._limit_skip(
                work.track,
                work,
                limits,
                stage_active=stage_active,
                track_active=track_active,
                trouble_active=trouble_active,
                merge_active=merge_active,
                repair_active=repair_active,
                budget=budget,
            )
            if reason:
                return reason
            if work.track is Track.SUPPORT:
                blocked = self._support_block_reason(work)
                if blocked:
                    return blocked
                support = work.spec.get("support") if isinstance(work.spec, dict) else None
                boot = (
                    support.get("verification_boot")
                    if isinstance(support, dict)
                    else None
                )
                if (
                    isinstance(boot, dict)
                    and bool(boot.get("exclusive"))
                    and work.stage is Stage.VERIFYING
                    and work.id in pending_exclusive
                ):
                    return "exclusive_waiting"
            needs_nodes = item_needs_nodes(work.track, work) or (
                work.track is Track.SUPPORT and work.stage is Stage.VERIFYING
            )
            if (
                needs_nodes
                and self._available_nodes_fn is not None
                and not self._item_holds_nodes(
                    work, item_node_requirement(work.track, work)
                )
            ):
                required = item_node_requirement(work.track, work)
                if free_nodes is None or required > free_nodes:
                    return f"insufficient_nodes:need={required},free={free_nodes or 0}"
            if work.next_retry_at and work.next_retry_at > now:
                return "retry_backoff"
            deferral = self._db.get_deferral(work.id)
            if deferral is not None and deferral.stage == work.stage.value:
                if (
                    self._deferral_cooldown_s > 0
                    and deferral.blockers
                    == self._db.active_blocker_nodes(now=now)
                    and now - deferral.last_attempt_at < self._deferral_cooldown_s
                ):
                    return f"deferred:{deferral.reason}"
            return ""

        def gate(item: Item, state: str, _started: float) -> tuple[bool, str]:
            if state in ("blocked", "technical_wait") and item.kind is not ItemKind.MERGE_PR:
                refs = referenced_items(item)
                if refs is None:
                    return False, "referenced_lookup_error"
                for work in refs:
                    reason = referenced_block(work)
                    if reason:
                        return False, reason
            return item_eligible(item)

        return gate

    def _sync_active_clocks(
        self,
        now: float,
        *,
        budget: Mapping[str, Any] | None,
        fence: DeployFence,
    ) -> None:
        """Advance open-run and lease TTL clocks even when paused or fenced."""
        if self._paused:
            eligible, reason = False, "scheduler_paused"
        elif fence.pending:
            eligible, reason = False, "deploy_pending"
        elif budget and budget.get("status") == "stop":
            eligible, reason = False, "at_spend_budget"
        else:
            eligible, reason = True, ""
        try:
            sync_open_runs(self._db, now=now, eligible=eligible, reason=reason)
        except Exception:  # noqa: BLE001 - an audit clock must not stop a tick
            LOGGER.exception("open-run active clock sync failed")
        if self._leases is not None:
            try:
                self._leases.maintain_ttls(now=now, eligible=eligible, reason=reason)
            except Exception:  # noqa: BLE001 - the next tick retries TTL rebase
                LOGGER.exception("active lease TTL maintenance failed")

    def sync_active_clocks(self, now: float | None = None) -> None:
        """Public active-clock advance for the supervisor and startup paths."""
        ts = self._clock() if now is None else float(now)
        budget = self.budget_state()
        fence = self.deploy_fence()
        self._sync_active_clocks(ts, budget=budget, fence=fence)

    def _wait_deadline_pass(
        self,
        now: float,
        *,
        budget: Mapping[str, Any] | None = None,
        fence: DeployFence | None = None,
        limits: SchedulerLimits | None = None,
    ) -> dict[str, Any]:
        """Resolve expired waits on active time only; ineligible intervals freeze."""
        document = None
        if self._spend is not None and hasattr(self._spend, "document"):
            try:
                document = self._spend.document()
            except Exception:  # noqa: BLE001 - malformed budget keeps defaults
                document = None
        if fence is None:
            fence = self.deploy_fence()
        gate = self._build_active_gate(
            now, budget=budget, fence=fence, limits=limits
        )
        try:
            return waits.sweep(
                self._db,
                now=now,
                actor="scheduler",
                document=document,
                repo_dir=self._pr_repo_dir,
                gh_bin=self._pr_gh_bin,
                active_gate=gate,
            )
        except Exception:  # noqa: BLE001 - a wait sweep must not stop a tick
            LOGGER.exception("wait deadline sweep failed")
            return {"resolved": [], "skipped": [], "rows": []}

    def wait_deadline_pass(self, now: float | None = None) -> dict[str, Any]:
        """Public sweep entry for startup recovery; uses the live pause/fence/caps gate."""
        ts = self._clock() if now is None else float(now)
        budget = self.budget_state()
        fence = self.deploy_fence()
        self._sync_active_clocks(ts, budget=budget, fence=fence)
        return self._wait_deadline_pass(ts, budget=budget, fence=fence)

    def tick(self, *, max_dispatches: int = 4) -> SchedulerTickReport:
        """Pull eligible production/support items in priority-weight order and dispatch them."""
        # The one budget read this tick: the gate pass, the pause check and
        # every dispatch below see the same state (tier events dedupe once).
        budget = self.budget_state()
        fence = self.deploy_fence()
        # Owner-gate decisions resolve even while dispatch is paused; the same
        # table decides the same gates, so nothing is resolved that a resumed
        # tick would refuse. Dispatch and the merge/repair queueing pass stay
        # fenced below.
        self._resolve_gates_pass(budget)
        active_now = self._clock()
        self._sync_active_clocks(active_now, budget=budget, fence=fence)
        tick_limits: SchedulerLimits | None = None
        if not self._paused and not fence.pending:
            tick_limits = self._limits.resolve()
        self._wait_deadline_pass(
            active_now, budget=budget, fence=fence, limits=tick_limits
        )
        # The two discovery admission passes are stage transitions, not launches:
        # a promoted card is admitted by this same tick when dispatch is open, and
        # a paused or fenced factory admits nothing it would not dispatch anyway.
        # So they run ahead of the pause/fence gates, like a gate decision does.
        intake = self._run_intake(budget)
        self._repin_ingest_pass(budget)
        if self._paused:
            self._last_skipped = {}
            return SchedulerTickReport(paused=True, intake=intake)
        if fence.pending:
            # A pending deploy fence refuses stage, support and merge dispatch
            # without pausing the scheduler: in-flight runs continue and the
            # intentional pause state is untouched.
            skipped = {
                item.id: "deploy_pending"
                for item in self._db.list_items(status=ItemStatus.QUEUED)
            }
            self._last_skipped = dict(skipped)
            return SchedulerTickReport(
                paused=False,
                fenced="deploy_pending",
                skipped_reasons=skipped,
                intake=intake,
            )
        self._merge_queue_pass()

        now = self._clock()
        # The single resolution point for this tick; every check below reads it.
        limits = tick_limits if tick_limits is not None else self._limits.resolve()
        stage_active, track_active, total_active, trouble_active, merge_active, repair_active = (
            active_run_counts(self._db)
        )
        try:
            self.expire_unused_leases(now=now)
            if self._leases is not None:
                self._leases.fulfill_reservations(now=now, actor="scheduler")
                self._ensure_exclusive_windows()
        except Exception:  # noqa: BLE001 - dispatch must not fail on a lease retry
            LOGGER.exception("unused-lease expiry or reservation fulfilment failed")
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
        assets: list[tuple[Track, RankedItem]] = [
            (Track.PRODUCTION, entry)
            for entry in ranked
            if entry.item.kind is ItemKind.ASSET
        ]
        production_agent: list[tuple[Track, RankedItem]] = [
            (Track.PRODUCTION, entry)
            for entry in ranked
            if entry.item.kind is not ItemKind.ASSET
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
            + assets
            + repairs
            + production_agent
            + agent_support
        )
        # The operator's largest_fit_first rule is a dispatch concern: free
        # capacity is only known here, not in the per-track rank.
        free_nodes: int | None = None
        if self._available_nodes_fn is not None:
            try:
                free_nodes = max(0, int(self._available_nodes_fn()))
            except Exception:  # noqa: BLE001 - _dispatch_one probes again per item
                LOGGER.exception("free-node probe failed; largest_fit_first skipped")
        reserved_ids = {
            lease.item_id
            for lease in self._db.list_active_leases(now=now)
            if lease.item_id and not lease.permanent
        }
        sequence = order_dispatch_candidates(
            sequence,
            free_nodes=free_nodes,
            starve_s=self._queue_starve_s,
            now=now,
            reserved_ids=reserved_ids,
        )
        for kind, entry in sequence:
            if len(dispatched) >= max_dispatches:
                break
            is_merge = entry.item.kind is ItemKind.MERGE_PR
            is_repair = is_merge_repair(entry.item)
            if (
                not is_merge
                and total_active >= limits.global_total
                and (
                    limits.global_total == 0
                    or not _force_turn_pending(entry.item)
                )
            ):
                continue
            reason = self._limit_skip(
                kind,
                entry.item,
                limits,
                stage_active=stage_active,
                track_active=track_active,
                trouble_active=trouble_active,
                merge_active=merge_active,
                repair_active=repair_active,
                budget=budget,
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
                elif entry.item.kind is ItemKind.ASSET:
                    total_active += 1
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
            intake=intake,
        )

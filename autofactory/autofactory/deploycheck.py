"""The hourly deploy check: is the running code the head of the base branch?

One check, six rules:

0. A live deploy window owns its fence: refuse and touch nothing.
1. ``deployed`` is the code identity pinned when the daemon started.
2. ``origin`` is the remote's tip, read with ``git ls-remote`` (no fetch).
3. ``clean`` is the serving worktree state.
4. Unknown deployed/origin/worktree ⇒ ``unknown``; the fence is untouched.
5. Tracked-dirty worktree or a deploy-relevant change between deployed and
   origin ⇒ raise the pending marker; outcome ``behind``. A docs/recipes-only
   advance clears the comparison without a restart. Untracked files alone are
   reported, never a refusal.
   Raising the same heads twice is quiet (no second event, the marker's
   ``detected_at`` is left alone).
6. Heads equal, clean, marker pending ⇒ clear it only when the evidence changed
   since the raise (a new process signature, or different heads), and name the
   verdict ``deploy_verified`` or ``target_withdrawn``. Same evidence stays
   fenced: a check that ran in the same process cannot prove a restart.

The marker file and its parser live in ``autofactory.deploy``, shared with the
deploy command, so there is exactly one writer/reader contract.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from autofactory.db import process_signature
from autofactory.deploy import (
    DEPLOY_PENDING_FILE_NAME,
    DeployFence,
    clear_deploy_pending,
    deploy_relevant_changes,
    deploy_window_reason,
    read_deploy_pending,
    write_deploy_pending,
    write_remote_main,
)
from autofactory.identity import OriginUnreachable
from autofactory.models import utc_now_iso
from autofactory.scheduled import HandlerResult, ScheduledContext

ACTOR = "scheduled_task"
EVENT_TYPE_RAISED = "deploy.fence_raised"
EVENT_TYPE_CLEARED = "deploy.fence_cleared"


def _epoch(value: Any) -> float | None:
    """Parse a UTC ISO stamp; ``None`` when it is absent or unreadable."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.timestamp()


def _marker_path(ctx: ScheduledContext) -> Path:
    return Path(ctx.state_dir) / DEPLOY_PENDING_FILE_NAME


def _raise(
    ctx: ScheduledContext,
    marker: Path,
    fence: DeployFence,
    deployed: str,
    origin: str,
    reason: str,
) -> HandlerResult:
    same = (
        fence.pending
        and not fence.error
        and fence.deployed_head == deployed
        and fence.main_head == origin
    )
    if same:
        return HandlerResult(
            "behind",
            f"{reason}; fence already pending (raised {fence.detected_at or 'unknown'})",
        )
    transition = not (fence.pending and not fence.error)
    write_deploy_pending(marker, deployed, origin, utc_now_iso())
    if transition:
        ctx.db.append_event(
            "deploy",
            "fence",
            EVENT_TYPE_RAISED,
            actor=ACTOR,
            payload={
                "deployed_head": deployed,
                "origin_head": origin,
                "reason": reason.split(":", 1)[0],
                "proc": process_signature(),
            },
        )
    return HandlerResult("behind", reason)


def _changed_evidence(
    ctx: ScheduledContext, fence: DeployFence, deployed: str, origin: str
) -> str:
    """The clear verdict, or ``""`` when the evidence is the same as at the raise."""
    raised: dict[str, Any] = {}
    history = ctx.db.list_recent_events(
        entity_type="deploy",
        entity_id="fence",
        event_type=EVENT_TYPE_RAISED,
        limit=1,
    )
    if history:
        raised = dict(history[-1].payload)
    raised_proc = str(raised.get("proc") or "")
    current_proc = process_signature()
    if raised_proc:
        if raised_proc != current_proc:
            return "deploy_verified"
    else:
        # A marker written by a path that records no event (the manual command):
        # a process that started after the raise is itself proof of a restart.
        raised_at = _epoch(fence.detected_at or raised.get("detected_at"))
        if raised_at is not None and ctx.started_at and raised_at < ctx.started_at:
            return "deploy_verified"
    raised_heads = (
        str(raised.get("deployed_head") or ""),
        str(raised.get("origin_head") or ""),
    )
    if raised_heads != ("", "") and raised_heads != (deployed, origin):
        return "target_withdrawn"
    return ""


def _in_sync(
    ctx: ScheduledContext,
    marker: Path,
    fence: DeployFence,
    deployed: str,
    origin: str,
    note: str = "",
    *,
    scope_only: bool = False,
) -> HandlerResult:
    short = deployed[:12]
    if not fence.pending:
        # Name both heads: a later deploy must be able to tell which pair this
        # run judged, not read the short head as the present deployment.
        if scope_only:
            return HandlerResult(
                "in_sync",
                f"no deploy-relevant changes: deployed {short}, "
                f"origin/{ctx.base_branch} {origin[:12]}{note}",
            )
        return HandlerResult(
            "in_sync",
            f"deployed {short} matched origin/{ctx.base_branch} {origin[:12]}{note}",
        )
    if scope_only:
        clear_deploy_pending(marker)
        ctx.db.append_event(
            "deploy",
            "fence",
            EVENT_TYPE_CLEARED,
            actor=ACTOR,
            payload={
                "verdict": "no_deploy_change",
                "deployed_head": deployed,
                "origin_head": origin,
                "raised_at": fence.detected_at,
            },
        )
        return HandlerResult(
            "in_sync",
            f"deploy no deploy change: deployed {short}, "
            f"origin/{ctx.base_branch} {origin[:12]}{note}",
        )
    verdict = _changed_evidence(ctx, fence, deployed, origin)
    if not verdict:
        return HandlerResult(
            "unknown",
            "fence pending with no changed evidence since it was raised; "
            "keeping it (restart the daemon or clear the marker by hand)",
        )
    clear_deploy_pending(marker)
    ctx.db.append_event(
        "deploy",
        "fence",
        EVENT_TYPE_CLEARED,
        actor=ACTOR,
        payload={
            "verdict": verdict,
            "deployed_head": deployed,
            "origin_head": origin,
            "raised_at": fence.detected_at,
        },
    )
    return HandlerResult(
        "in_sync",
        f"deploy {verdict.replace('_', ' ')}: deployed {short} matched "
        f"origin/{ctx.base_branch} {origin[:12]}{note}",
    )


def _at_this_run(result: HandlerResult) -> HandlerResult:
    """Anchor a verdict to the run that computed it.

    ``last_detail`` stays on the task row after a later deploy; the phrase keeps
    an operator from reading the run's heads as the present deployment's state.
    """
    return HandlerResult(result.outcome, f"at this run: {result.detail}")


def run_deploy_check(ctx: ScheduledContext) -> HandlerResult:
    """Compare the running code with the remote tip; raise or clear the fence."""
    return _at_this_run(_deploy_verdict(ctx))


def _deploy_verdict(ctx: ScheduledContext) -> HandlerResult:
    """The unscoped raise/clear verdict; ``run_deploy_check`` anchors its detail."""
    window = deploy_window_reason(Path(ctx.state_dir), now=float(ctx.clock()))
    if window:
        # The window owns its fence: neither a raise nor a clear may land while
        # it is live, or the restart it is about to do is judged by stale heads.
        return HandlerResult("refused", f"{window}; fence left untouched")
    deployed = str(ctx.deployed_head or "").strip()
    if not deployed:
        return HandlerResult(
            "unknown", "deployed head unknown: the code identity is empty"
        )
    try:
        origin = str(ctx.origin_tip() or "").strip()
    except OriginUnreachable as exc:
        return HandlerResult("unknown", f"origin unreachable: {exc}")
    if not origin:
        return HandlerResult("unknown", "origin unreachable: the branch tip is empty")
    pending = deployed != origin
    scope_relevant: bool | None = None
    scope_detail = ""
    if pending:
        scope_relevant, scope_detail = deploy_relevant_changes(
            Path(ctx.repo_dir) if ctx.repo_dir is not None else None,
            deployed,
            origin,
            refresh=True,
        )
        if scope_relevant is False:
            pending = False
    write_remote_main(
        ctx.state_dir,
        origin,
        utc_now_iso(),
        deployed_head=deployed,
        pending=pending,
        reason=scope_detail,
    )
    worktree = ctx.worktree()
    state = str((worktree or {}).get("state") or "unknown")
    if state == "unknown":
        return HandlerResult(
            "unknown",
            "worktree state unknown: "
            + str((worktree or {}).get("error") or "git did not answer"),
        )
    marker = _marker_path(ctx)
    fence = read_deploy_pending(marker)
    data = worktree or {}
    tracked_dirty = data.get("tracked_dirty")
    if tracked_dirty is None:
        # Legacy dicts (and older fixtures) carry only the combined state.
        tracked_dirty = state != "clean"
    untracked = int(data.get("untracked_count") or 0)
    note = f"; {untracked} untracked file(s) left in place" if untracked else ""
    if tracked_dirty:
        count = int(data.get("tracked_count") or data.get("count") or 0)
        head = str(data.get("head") or "unknown")
        return _raise(
            ctx,
            marker,
            fence,
            deployed,
            origin,
            f"worktree_dirty: {count} tracked uncommitted file(s) under HEAD {head}",
        )
    if deployed != origin:
        if scope_relevant is False:
            scope_note = f"{note}; {scope_detail}" if scope_detail else note
            return _in_sync(
                ctx,
                marker,
                fence,
                deployed,
                origin,
                scope_note,
                scope_only=True,
            )
        uncertain = (
            f"; could not prove deploy-relevant changes: {scope_detail}"
            if scope_relevant is None and scope_detail
            else ""
        )
        return _raise(
            ctx,
            marker,
            fence,
            deployed,
            origin,
            f"behind: deployed {deployed[:12]} is not "
            f"origin/{ctx.base_branch} {origin[:12]}{note}{uncertain}",
        )
    return _in_sync(ctx, marker, fence, deployed, origin, note)


HANDLERS = {"deploy-check": run_deploy_check}

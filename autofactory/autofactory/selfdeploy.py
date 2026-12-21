"""The self-deploy: the ``self-deploy`` scheduled task.

When ``deploy-pending.json`` says the running code is behind ``origin/main``,
run the deployed checkout's ``autofactory-deploy --apply`` so the factory
updates and restarts itself with no outside intervention. The pause, fence
proof, bounded drain, abort, fast-forward, restart, verification and pause
restore all stay in that script; this task only decides when, how often, and
records the outcome on its row. It never pauses or resumes the scheduler: the
script's own pause restores the state it found.

The child runs as a transient systemd unit when the user manager is available:
the deploy restarts ``autofactory.service``, and a child inside that unit's
cgroup would be killed by the restart it is performing. The unit is started
without waiting for it — the deploy window outlives this daemon — and its
output goes to the journal. With no user manager there is no detached unit to
run, so the task refuses with ``self_deploy_no_user_manager`` rather than
running the script in-process, where the restart would kill it mid-window.

One attempt per head per ``retry_after_s`` and at most
``max_attempts_per_head`` attempts, after which the row records a
``self_deploy_failed`` event and stops. A successful deploy needs no record from
this process — it is killed by the restart — so the next daemon start sees the
target head running and records ``updated`` once ``deploy-state.json`` agrees.
Until it does, the row records a ``self_deploy_record_stale`` event and launches
the script's already-at-main branch, the only writer of that record.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable, Mapping

from autofactory.config import SelfDeployConfig
from autofactory.deploy import (
    DEPLOY_PENDING_FILE_NAME,
    DEPLOY_STATE_FILE_NAME,
    DeployCheckError,
    deploy_window_reason,
    read_deploy_pending,
    read_deploy_state,
    read_remote_main,
    update_pending,
)
from autofactory.scheduled import HandlerResult

LOGGER = logging.getLogger(__name__)

STATE_FILE_NAME = "self-deploy.json"
EVENT_TYPE_FAILED = "self_deploy_failed"
EVENT_TYPE_RECORD_STALE = "self_deploy_record_stale"
ACTOR = "scheduled_task"
# ``bin/autofactory-deploy``'s pause identity: a pause carrying it is the
# script's own drain, not a person's hold (the script's leftover-pause check
# reads the same two strings).
DEPLOY_ACTOR = "autofactory-deploy"
DRAIN_PAUSE_PREFIX = f"{DEPLOY_ACTOR}: drain before restart"
UNIT_PREFIX = "autofactory-selfdeploy-"
NO_MANAGER_REASON = "self_deploy_no_user_manager"
# ``bin/autofactory-deploy`` relative paths resolve here: the project dir of the
# running checkout, so the script is the one the daemon was started from.
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class DeployLaunch:
    """A transient unit started for the deploy child, or the reason none was."""

    unit: str
    started: bool
    reason: str = ""


Launcher = Callable[[list[str], str], DeployLaunch]


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _same_head(left: Any, right: Any) -> bool:
    """Equal shas, or one an abbreviation of the other (at least 7 chars)."""
    a, b = str(left or "").strip(), str(right or "").strip()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


class SelfDeployStore:
    """``<state_dir>/self-deploy.json``: attempts and the last outcome per head."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def read(self) -> dict[str, Any]:
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def write(self, doc: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


def _script(cfg: SelfDeployConfig) -> Path:
    script = Path(cfg.deploy_script).expanduser()
    return script if script.is_absolute() else PROJECT_ROOT / script


def _default_runner(argv: list[str], unit: str) -> DeployLaunch:
    """Start the deploy as a transient unit and return without waiting for it.

    ``systemd-run`` on a transient service returns once the job is enqueued, so
    this daemon dying at the restart the unit performs is harmless: the unit
    keeps running and its output reaches the journal. Without ``systemd-run``
    and a user manager there is no detached unit, and running the script here
    would die with this process, so the caller refuses instead.
    """
    if not shutil.which("systemd-run") or not os.environ.get("XDG_RUNTIME_DIR"):
        return DeployLaunch(unit="", started=False, reason=NO_MANAGER_REASON)
    cmd = [
        "systemd-run",
        "--user",
        f"--unit={unit}",
        "--collect",
        "--quiet",
        "--",
        *argv,
    ]
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return DeployLaunch(unit=unit, started=False, reason=f"systemd-run failed: {exc}")
    return DeployLaunch(unit=unit, started=True)


def _detail(now: float, attempt_at: str, phrase: str, deployed: str) -> str:
    return (
        f"checked {_iso(now)}; last attempt {attempt_at or 'never'}; "
        f"{phrase}; deployed head {deployed[:12] or 'unknown'}"
    )


def stale_record_reason(
    state_dir: Path, *, deployed: str, paused: Mapping[str, Any], now: float
) -> str:
    """Why the running head's deploy record disagrees; ``""`` when it does not.

    ``bin/autofactory-deploy`` is the only writer of ``deploy-state.json`` and
    the only owner of the pause its drain sets, so the daemon never repairs the
    record itself: it names the evidence here and lets one forced deploy run the
    script's already-at-main branch. A missing or unreadable record, a live
    window, or a record that matches the running head is not evidence of
    staleness on its own.
    """
    deployed = str(deployed or "").strip()
    state_dir = Path(state_dir)
    if not deployed:
        return ""
    live = deploy_window_reason(state_dir, now=now)
    if live:
        return ""
    try:
        recorded = read_deploy_state(state_dir / DEPLOY_STATE_FILE_NAME)
    except DeployCheckError:
        return ""
    if _same_head(recorded, deployed):
        return ""
    record = f"deploy-state.json records {recorded[:12] or 'nothing'}"
    target, _checked_at = read_remote_main(state_dir)
    if target and _same_head(target, deployed):
        return f"the cached origin/main {target[:12]} is the running head but {record}"
    if (
        paused.get("paused") is True
        and str(paused.get("actor") or "") == DEPLOY_ACTOR
        and str(paused.get("reason") or "").startswith(DRAIN_PAUSE_PREFIX)
    ):
        return f"the deploy script's own drain pause is still in force and {record}"
    state = SelfDeployStore(state_dir / STATE_FILE_NAME).read()
    if str(state.get("outcome") or "") in {"attempting", "updated"} and _same_head(
        state.get("head"), deployed
    ):
        return (
            f"self-deploy.json says {state.get('outcome')} for the running head "
            f"but {record}"
        )
    return ""


def run_self_deploy(ctx: Any, *, force_reconcile: str = "") -> HandlerResult:
    """One check: update and restart when pending and paused or idle.

    ``force_reconcile`` is a startup-detected stale-record reason: it skips the
    no-pending return, the backoff and the attempt cap for one attempt, because
    the script's already-at-main branch is idempotent and is the record's only
    repair. The enabled, script, live-window and live-run gates still apply.
    """
    cfg = getattr(ctx, "self_deploy", None) or SelfDeployConfig()
    now = float(ctx.clock())
    state_dir = Path(ctx.state_dir)
    store = SelfDeployStore(state_dir / STATE_FILE_NAME)
    state = store.read()
    deployed = str(getattr(ctx, "deployed_head", "") or "").strip()
    fence = read_deploy_pending(state_dir / DEPLOY_PENDING_FILE_NAME)
    # A cleared marker is not proof of in-sync: the recorded head and the cached
    # remote tip can still disagree (the 05:36 window cleared the marker first).
    # The self-deploy path owns the bounded ls-remote refresh, so a stale cache
    # can neither hide a real update nor fence a backwards pair.
    repo_dir = Path(ctx.repo_dir) if getattr(ctx, "repo_dir", None) is not None else None
    revision = update_pending(state_dir, repo_dir, refresh=repo_dir is not None)
    # A marker for a stale head can remain after a restart and still drives the
    # landed/record repair below. A path-aware revision verdict that clears a
    # *different* target head is the one exception: docs/recipes-only advances
    # do not launch a restart even if an older check left its marker behind.
    revision_cleared_other_head = (
        revision.source == "revision"
        and not revision.pending
        and bool(revision.target)
        and not _same_head(deployed, revision.target)
    )
    pending = (
        False
        if revision_cleared_other_head
        else fence.pending or revision.pending
    )
    target = str(
        fence.main_head
        or revision.target
        or state.get("head")
        or deployed
        or ""
    ).strip()
    attempt_at = str(state.get("attempt_at") or "")
    # The running head alone is not proof the deploy landed: deploy-state.json
    # is written by the script after the restart, and a window that died before
    # that leaves the old head recorded with the script's drain pause still on.
    record_agrees = bool(revision.deployed) and _same_head(revision.deployed, deployed)

    def done(outcome: str, phrase: str, *, retry: bool = True) -> HandlerResult:
        return HandlerResult(
            outcome, _detail(now, attempt_at, phrase, deployed), retry=retry
        )

    # The deploy restarts this process, so a landed update is recorded here on
    # the next daemon start rather than by the attempt that performed it. The
    # record must agree: a window that restarted onto the new head and died
    # before the script wrote deploy-state.json leaves the old head recorded and
    # the script's drain pause in force, and reporting ``updated`` then strands
    # both — the script's already-at-main branch is their only repair.
    landed = bool(target) and _same_head(deployed, target)
    claiming = state.get("outcome") == "updated" or (
        state.get("outcome") == "attempting" and _same_head(state.get("head"), target)
    )
    if landed and claiming:
        if record_agrees and not revision.pending:
            if state.get("outcome") == "attempting":
                old = str(state.get("old_head") or "")
                state.update(
                    outcome="updated", detail=f"updated {old[:12]}->{target[:12]}"
                )
                store.write(state)
                LOGGER.info(
                    "self-deploy: updated %s->%s; deployed head %s",
                    old[:12] or "unknown",
                    target[:12],
                    deployed[:12],
                )
        elif not _same_head(state.get("stale_head"), target):
            ctx.db.append_event(
                "scheduled_task",
                "self-deploy",
                EVENT_TYPE_RECORD_STALE,
                actor=ACTOR,
                payload={
                    "running_head": deployed,
                    "recorded_head": str(revision.deployed or ""),
                    "target_head": target,
                    "reason": "the running head has no matching deploy-state record",
                },
            )
            state["stale_head"] = target
            store.write(state)
            LOGGER.warning(
                "self-deploy: the running head %s has no matching deploy-state "
                "record (%s)",
                deployed[:12],
                str(revision.deployed or "missing")[:12],
            )

    if not cfg.enabled:
        return done("refused", "refused: self-deploy is disabled")
    if not pending and not force_reconcile:
        return done("in_sync", "no pending update", retry=False)
    # The deploy script pauses, drains under a fence with a bound and restores
    # the pause it found; live in-flight work is its drain's job, not a refusal
    # here (an unpaused factory with a live run would never deploy otherwise).
    if target and not _same_head(state.get("head"), target):
        state = {"head": target}
    attempts = int(state.get("attempts") or 0)
    if state.get("outcome") == "updated" and _same_head(state.get("head"), target):
        if record_agrees and not revision.pending:
            old = str(state.get("old_head") or "")
            return done("ok", f"updated {old[:12]}->{target[:12]}", retry=False)
    if not force_reconcile and attempts >= int(cfg.max_attempts_per_head):
        if not state.get("failed_notified"):
            ctx.db.append_event(
                "scheduled_task",
                "self-deploy",
                EVENT_TYPE_FAILED,
                actor=ACTOR,
                payload={
                    "head": target,
                    "attempts": attempts,
                    "last_outcome": str(state.get("outcome") or ""),
                    "detail": str(state.get("detail") or "")[:500],
                    "unit": str(state.get("unit") or ""),
                },
            )
            state["failed_notified"] = True
            store.write(state)
            LOGGER.error(
                "self-deploy: giving up on %s after %d attempt(s): %s",
                target[:12],
                attempts,
                state.get("detail") or "",
            )
        return done(
            "refused",
            f"refused: {attempts}/{cfg.max_attempts_per_head} attempts used for "
            f"{target[:12]}; last: {state.get('detail') or 'none'}",
            retry=False,
        )
    # ``attempting`` also backs off: the unit is detached and its outcome is
    # unknown to this process, so a restart that did not land the head must not
    # start a second window on the next tick. A startup reconcile is one forced
    # attempt and skips this gate; the next tick records its outcome normally.
    if not force_reconcile and state.get("outcome") in {
        "failed",
        "refused",
        "attempting",
    }:
        retry_at = float(state.get("attempt_epoch") or 0.0) + float(cfg.retry_after_s)
        if now < retry_at:
            return done(
                "refused",
                f"refused: backing off until {_iso(retry_at)}",
                retry=False,
            )
    in_progress = deploy_window_reason(state_dir, now=now)
    if in_progress:
        return done("refused", f"refused: {in_progress}", retry=False)
    script = _script(cfg)
    if not script.is_file():
        return done("refused", f"refused: deploy script missing at {script}", retry=False)

    old = str(
        fence.deployed_head or revision.deployed or deployed or state.get("old_head") or ""
    )
    attempt = attempts + 1
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    unit = f"{UNIT_PREFIX}{stamp}"
    argv = [str(script), "--apply"]
    launcher: Launcher = getattr(ctx, "deploy_runner", None) or _default_runner
    launch = launcher(argv, unit)
    if not launch.started:
        state.update(outcome="refused", detail=f"refused: {launch.reason}")
        store.write(state)
        LOGGER.warning("self-deploy: refused: %s", launch.reason)
        return done("refused", f"refused: {launch.reason}", retry=False)
    attempt_at = _iso(now)
    phrase = (
        f"attempt {attempt}/{cfg.max_attempts_per_head}: started {launch.unit} "
        f"({old[:12]}->{target[:12]})"
    )
    if force_reconcile:
        phrase += f"; reconcile: {force_reconcile}"
    state.update(
        head=target,
        old_head=old,
        attempts=attempt,
        attempt_at=attempt_at,
        attempt_epoch=now,
        unit=launch.unit,
        outcome="attempting",
        detail=phrase,
    )
    store.write(state)
    # Success is recorded by the next daemon start (the restart kills this
    # process), so a started unit is the whole record this attempt can leave.
    LOGGER.info("self-deploy: %s", phrase)
    return done("ok", phrase)


HANDLERS = {"self-deploy": run_self_deploy}

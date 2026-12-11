"""The paused-queue self-deploy: the ``self-deploy`` scheduled task.

When the scheduler is paused and ``deploy-pending.json`` says the running code is
behind ``origin/main``, run the deployed checkout's ``autofactory-deploy
--apply`` so the factory updates and restarts itself with no outside
intervention. The drain, fast-forward, restart, verification and pause rule all
stay in that script; this task only decides when, how often, and records the
outcome on its row.

The child runs in a transient systemd scope when the user manager is available:
the deploy restarts ``autofactory.service``, and a child inside that unit's
cgroup would be killed by the restart it is performing. Its output goes to
``<state_dir>/logs/self-deploy/`` rather than a pipe, because the daemon reading
a pipe dies at that restart while the script is still finishing.

One attempt per head per ``retry_after_s`` and at most
``max_attempts_per_head`` attempts, after which the row records a
``self_deploy_failed`` event and stops. A successful deploy needs no record from
this process — it is killed by the restart — so the next daemon start sees the
target head running and records ``updated``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable

from autofactory.config import SelfDeployConfig
from autofactory.deploy import (
    DEPLOY_IN_PROGRESS_FILE_NAME,
    DEPLOY_PENDING_FILE_NAME,
    read_deploy_pending,
)
from autofactory.scheduled import HandlerResult

LOGGER = logging.getLogger(__name__)

STATE_FILE_NAME = "self-deploy.json"
LOG_DIR_NAME = "self-deploy"
EVENT_TYPE_FAILED = "self_deploy_failed"
ACTOR = "scheduled_task"
# Above the script's 2700 s drain bound plus restart and verification.
DEPLOY_TIMEOUT_S = 3000.0
# A pending head without its pid or fence time older than this is a dead window.
STALE_MARKER_GRACE_S = 600.0
# ``bin/autofactory-deploy`` relative paths resolve here: the project dir of the
# running checkout, so the script is the one the daemon was started from.
PROJECT_ROOT = Path(__file__).resolve().parents[1]

Runner = Callable[[list[str], Path, float], subprocess.CompletedProcess]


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


def _tail_text(path: Path, limit: int = 64 * 1024) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _last_line(text: str) -> str:
    line = next(
        (ln.strip() for ln in reversed((text or "").splitlines()) if ln.strip()), ""
    )
    return line[:200]


def _last_lines(text: str, limit: int = 15) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()][-limit:]
    return " | ".join(lines)[:800]


def _pid_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    tail = stat.rpartition(")")[2].split()
    return bool(tail) and tail[0] != "Z"


def _in_progress(state_dir: Path, now: float) -> str:
    """The refusal reason while a deploy window is in progress; ``""`` otherwise.

    A window killed hard leaves its marker behind. A dead pid (or, with no
    readable pid, a fence past its drain bound) is not a window in progress:
    blocking on it would strand exactly the paused queue this task recovers.
    """
    path = Path(state_dir) / DEPLOY_IN_PROGRESS_FILE_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as exc:
        return f"deploy-in-progress.json is unreadable ({exc})"
    if not isinstance(payload, dict):
        return "deploy-in-progress.json is not a JSON object"
    pid = payload.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool):
        return f"a deploy window is in progress (pid {pid})" if _pid_alive(pid) else ""
    try:
        fence = datetime.fromisoformat(
            str(payload.get("fence_at") or "").replace("Z", "+00:00")
        )
        bound = float(payload.get("drain_bound_s") or 0.0)
    except (TypeError, ValueError):
        return "deploy-in-progress.json has no readable pid or fence time"
    if fence.timestamp() + bound + STALE_MARKER_GRACE_S > now:
        return "a deploy window is in progress (fence is inside its drain bound)"
    return ""


def _script(cfg: SelfDeployConfig) -> Path:
    script = Path(cfg.deploy_script).expanduser()
    return script if script.is_absolute() else PROJECT_ROOT / script


def _default_runner(
    argv: list[str], log_path: Path, timeout_s: float
) -> subprocess.CompletedProcess:
    """Run the deploy detached from the daemon's cgroup, capture it to a file."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = list(argv)
    if shutil.which("systemd-run") and os.environ.get("XDG_RUNTIME_DIR"):
        cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", *cmd]
    with log_path.open("wb") as out:
        proc = subprocess.run(
            cmd,
            stdout=out,
            stderr=subprocess.STDOUT,
            timeout=timeout_s,
            check=False,
        )
    return subprocess.CompletedProcess(
        args=cmd, returncode=proc.returncode, stdout=_tail_text(log_path), stderr=""
    )


def _detail(now: float, attempt_at: str, phrase: str, deployed: str) -> str:
    return (
        f"checked {_iso(now)}; last attempt {attempt_at or 'never'}; "
        f"{phrase}; deployed head {deployed[:12] or 'unknown'}"
    )


def run_self_deploy(ctx: Any) -> HandlerResult:
    """One check: update and restart only when paused, pending and not exhausted."""
    cfg = getattr(ctx, "self_deploy", None) or SelfDeployConfig()
    now = float(ctx.clock())
    state_dir = Path(ctx.state_dir)
    store = SelfDeployStore(state_dir / STATE_FILE_NAME)
    state = store.read()
    deployed = str(getattr(ctx, "deployed_head", "") or "").strip()
    paused = bool(getattr(ctx, "paused", lambda: False)())
    fence = read_deploy_pending(state_dir / DEPLOY_PENDING_FILE_NAME)
    target = str(fence.main_head or state.get("head") or deployed or "").strip()
    attempt_at = str(state.get("attempt_at") or "")

    def done(outcome: str, phrase: str, *, retry: bool = True) -> HandlerResult:
        return HandlerResult(
            outcome, _detail(now, attempt_at, phrase, deployed), retry=retry
        )

    # The deploy restarts this process, so a landed update is recorded here on
    # the next daemon start rather than by the attempt that performed it.
    if (
        target
        and state.get("outcome") == "attempting"
        and _same_head(state.get("head"), target)
        and _same_head(deployed, target)
    ):
        old = str(state.get("old_head") or "")
        state.update(outcome="updated", detail=f"updated {old[:12]}->{target[:12]}")
        store.write(state)
        LOGGER.info(
            "self-deploy: updated %s->%s; deployed head %s",
            old[:12] or "unknown",
            target[:12],
            deployed[:12],
        )

    if not cfg.enabled:
        return done("refused", "refused: self-deploy is disabled")
    if not paused:
        return done("refused", "refused: the scheduler is not paused", retry=False)
    if not fence.pending:
        return done("in_sync", "no pending update", retry=False)

    if target and not _same_head(state.get("head"), target):
        state = {"head": target}
    attempts = int(state.get("attempts") or 0)
    if state.get("outcome") == "updated" and _same_head(state.get("head"), target):
        old = str(state.get("old_head") or "")
        return done("ok", f"updated {old[:12]}->{target[:12]}", retry=False)
    if attempts >= int(cfg.max_attempts_per_head):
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
                    "last_lines": str(state.get("last_lines") or "")[:800],
                },
            )
            state["failed_notified"] = True
            store.write(state)
            LOGGER.error(
                "self-deploy: giving up on %s after %d attempt(s): %s",
                target[:12],
                attempts,
                state.get("last_lines") or state.get("detail") or "",
            )
        return done(
            "refused",
            f"refused: {attempts}/{cfg.max_attempts_per_head} attempts used for "
            f"{target[:12]}; last: {state.get('detail') or 'none'}",
            retry=False,
        )
    if state.get("outcome") in {"failed", "refused"}:
        retry_at = float(state.get("attempt_epoch") or 0.0) + float(cfg.retry_after_s)
        if now < retry_at:
            return done(
                "refused",
                f"refused: backing off until {_iso(retry_at)}",
                retry=False,
            )
    in_progress = _in_progress(state_dir, now)
    if in_progress:
        return done("refused", f"refused: {in_progress}", retry=False)
    script = _script(cfg)
    if not script.is_file():
        return done("refused", f"refused: deploy script missing at {script}", retry=False)

    old = str(fence.deployed_head or deployed or state.get("old_head") or "")
    attempt = attempts + 1
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = state_dir / "logs" / LOG_DIR_NAME / f"{stamp}-{target[:12]}.log"
    state.update(
        head=target,
        old_head=old,
        attempts=attempt,
        attempt_at=_iso(now),
        attempt_epoch=now,
        outcome="attempting",
        detail=f"attempt {attempt}/{cfg.max_attempts_per_head}: {old[:12]}->{target[:12]}",
    )
    store.write(state)
    attempt_at = _iso(now)
    argv = [str(script), "--apply"]
    LOGGER.info(
        "self-deploy: attempt %d/%d for %s: %s",
        attempt,
        cfg.max_attempts_per_head,
        target[:12],
        " ".join(argv),
    )
    runner: Runner = getattr(ctx, "deploy_runner", None) or _default_runner
    try:
        proc = runner(argv, log_path, DEPLOY_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        output = _tail_text(log_path)
        outcome, phrase = "failed", f"failed: timed out after {int(DEPLOY_TIMEOUT_S)}s"
    except OSError as exc:
        output, outcome, phrase = "", "failed", f"failed: {type(exc).__name__}: {exc}"
    else:
        stdout = getattr(proc, "stdout", "") or ""
        stderr = getattr(proc, "stderr", "") or ""
        output = f"{stdout}\n{stderr}" if stderr else stdout
        if proc.returncode == 0:
            outcome = "updated"
            phrase = f"updated {old[:12]}->{target[:12]}"
        elif proc.returncode == 2:
            outcome = "refused"
            phrase = f"refused: {_last_line(output) or 'deploy precondition'}"
        else:
            outcome = "failed"
            phrase = f"failed: {_last_line(output) or f'rc {proc.returncode}'}"
    state.update(outcome=outcome, detail=phrase, last_lines=_last_lines(output))
    store.write(state)
    if outcome == "updated":
        # The restart normally kills this process before it gets here; the
        # canonical success record is the next daemon start's reconcile line.
        LOGGER.info("self-deploy: %s", phrase)
    else:
        LOGGER.warning("self-deploy: %s (log %s)", phrase, log_path)
    return done(
        "ok" if outcome == "updated" else outcome, phrase, retry=outcome == "failed"
    )


HANDLERS = {"self-deploy": run_self_deploy}

"""Deploy-pending fence: the deploy command's head record and the marker the scheduler reads.

The deploy command writes ``deploy-state.json`` after a proven activation. A
systemd timer runs ``autofactory deploy check`` hourly: it compares that head
with ``git ls-remote origin refs/heads/main`` and writes ``deploy-pending.json``
when they differ, or removes it when the deployed head covers main. The daemon
reads only the marker, so a scheduler tick never shells out to git.

This module is the stable binding point for any scheduled deploy check:

- ``update_pending(state_dir, repo_dir, refresh=...)``: the one answer to "is
  an update pending" -- the recorded deployed head against ``origin/main`` by
  deploy-relevant changed paths, with the marker as a secondary hint. Never
  raises; never runs a network call when ``refresh=False``. An advance that
  touches only docs/recipes/etc. keeps the recorded head as the true code
  identity and clears the pending verdict.
- ``check_deploy_pending(state_dir, repo_dir)``: the whole check; writes or
  clears the marker and returns a :class:`DeployFence`; raises
  :class:`DeployCheckError` when it cannot prove the comparison.
- ``deploy_window_reason(state_dir, now=...)``: whether a live deploy window
  owns the fence right now (a live pid, or a fence inside its drain bound); the
  self-deploy and the deploy check both read it.
- ``read_deploy_pending(path)``: parse for the daemon; never raises, and a
  malformed or unreadable marker returns ``pending=True`` with its error.
- ``clear_deploy_pending(path)``: remove the marker.
- ``write_deploy_pending(path, deployed_head, main_head, detected_at)``: the
  single atomic writer for a pending marker.
- ``read_deploy_state(path)``: the recorded deployed head; raises
  :class:`DeployCheckError`.
- ``read_remote_main(state_dir)``: the cached ``origin/main`` head and when it
  was read; empty when the cache is absent or malformed.

The request path must never shell out to git, so ``update_pending`` caches the
remote tip in ``deploy-remote-main.json``, together with the deployed head it
was compared against and the resulting verdict. That keeps a cached read on the
same ahead/behind answer as the live check instead of guessing from inequality,
and a cache written for another deployed head is stale, never a pending claim.
The CLI commands and the scheduled deploy-check fill the cache with a bounded
``git ls-remote`` (``REMOTE_TIMEOUT_S``); ``/api/status`` reads it with
``refresh=False``.

Marker schema (JSON object, one per file):
  ``deploy-state.json``:    {"deployed_head": "<git sha>", "recorded_at": "<utc iso>"}
  ``deploy-pending.json``:  {"deployed_head": "<git sha>", "main_head": "<git sha>",
                             "detected_at": "<utc iso>"}
  ``deploy-remote-main.json``: {"main_head": "<git sha>", "checked_at": "<utc iso>",
                                "deployed_head": "<git sha>"?, "pending": <bool>?,
                                "reason": "<text>"?}
  ``deploy-in-progress.json``: {"fence_at": "<utc iso>", "from_sha": "<git sha>",
                                "to_sha": "<git sha>", "drain_bound_s": <seconds>,
                                "pid": <deploy script pid>}
  fail-closed form:         {"error": "<sentence>", "detected_at": "<utc iso>"}

``deploy-in-progress.json`` is written by ``bin/autofactory-deploy`` atomically
before it pauses the scheduler and removed on any exit (success, abort or
refusal).  The watch reads it so a deploy's own live drain is quiet, and treats
a matching pause past the bound as critical.

A malformed or unreadable marker fails closed: the scheduler refuses new
dispatch with ``deploy_pending`` and the read error is surfaced in health.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import time
from datetime import datetime
from typing import Any, Callable, Mapping

from autofactory.models import utc_now_iso

DEPLOY_STATE_FILE_NAME = "deploy-state.json"
DEPLOY_PENDING_FILE_NAME = "deploy-pending.json"
DEPLOY_IN_PROGRESS_FILE_NAME = "deploy-in-progress.json"
DEPLOY_REMOTE_FILE_NAME = "deploy-remote-main.json"
REMOTE_TIMEOUT_S = 15.0
# A marker without a readable pid is a live window until this long past its fence.
DEPLOY_WINDOW_GRACE_S = 600.0

_SHA = re.compile(r"^[0-9a-f]{7,64}$")
# Paths whose change requires restarting the daemon. Docs, recipes and tests
# advance origin/main without making the running build stale.
DEPLOY_RELEVANT_PREFIXES = (
    "autofactory/autofactory/",
    "autofactory/bin/",
    "autofactory/systemd/",
)
DEPLOY_RELEVANT_FILES = (
    "autofactory/pyproject.toml",
    "autofactory/uv.lock",
)


class DeployCheckError(RuntimeError):
    """The check cannot prove whether ``origin/main`` is deployed."""


@dataclass(frozen=True)
class DeployFence:
    """The scheduler's view of the pending marker; ``pending`` fences dispatch."""

    pending: bool = False
    deployed_head: str = ""
    main_head: str = ""
    detected_at: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pending": self.pending,
            "deployed_head": self.deployed_head,
            "main_head": self.main_head,
            "detected_at": self.detected_at,
            "error": self.error,
        }


@dataclass(frozen=True)
class UpdatePending:
    """One answer to "is an update pending"; ``source`` names the evidence used."""

    pending: bool = False
    deployed: str = ""
    target: str = ""
    source: str = "none"
    checked_at: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pending": self.pending,
            "deployed": self.deployed,
            "target": self.target,
            "source": self.source,
            "checked_at": self.checked_at,
            "reason": self.reason,
        }


def _sha(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not _SHA.match(text):
        raise ValueError(f"{field} is not a git sha: {value!r}")
    return text


def read_deploy_state(path: Path) -> str:
    """The deployed head recorded by the deploy command; raises ``DeployCheckError``."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DeployCheckError(f"{Path(path).name} missing at {path}") from exc
    except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        raise DeployCheckError(f"{Path(path).name}: {exc}") from exc
    if not isinstance(payload, dict):
        raise DeployCheckError(f"{Path(path).name}: not a JSON object")
    try:
        return _sha(payload.get("deployed_head"), "deployed_head")
    except ValueError as exc:
        raise DeployCheckError(f"{Path(path).name}: {exc}") from exc


def read_deploy_pending(path: Path) -> DeployFence:
    """Read the marker; any malformed or unreadable file fences dispatch."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DeployFence()
    except (OSError, ValueError) as exc:
        return DeployFence(pending=True, error=f"{Path(path).name}: {exc}")
    if not isinstance(payload, dict):
        return DeployFence(pending=True, error=f"{Path(path).name}: not a JSON object")
    error = str(payload.get("error") or "").strip()
    if error:
        return DeployFence(
            pending=True,
            detected_at=str(payload.get("detected_at") or "").strip(),
            error=error,
        )
    try:
        deployed = _sha(payload.get("deployed_head"), "deployed_head")
        main = _sha(payload.get("main_head"), "main_head")
        detected = str(payload.get("detected_at") or "").strip()
        if not detected:
            raise ValueError("detected_at is empty")
    except ValueError as exc:
        return DeployFence(pending=True, error=f"{Path(path).name}: {exc}")
    return DeployFence(
        pending=True,
        deployed_head=deployed,
        main_head=main,
        detected_at=detected,
    )


def _pid_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    tail = stat.rpartition(")")[2].split()
    return bool(tail) and tail[0] != "Z"


def deploy_window_reason(
    state_dir: Path, *, now: float, pid_alive: Callable[[int], bool] = _pid_alive
) -> str:
    """The refusal reason while a deploy window is in progress; ``""`` otherwise.

    A window killed hard leaves its marker behind. A dead pid (or, with no
    readable pid, a fence past its drain bound) is not a window in progress:
    blocking on it would strand exactly the paused queue the self-deploy recovers.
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
        return f"a deploy window is in progress (pid {pid})" if pid_alive(pid) else ""
    try:
        fence = datetime.fromisoformat(
            str(payload.get("fence_at") or "").replace("Z", "+00:00")
        )
        bound = float(payload.get("drain_bound_s") or 0.0)
    except (TypeError, ValueError):
        return "deploy-in-progress.json has no readable pid or fence time"
    if fence.timestamp() + bound + DEPLOY_WINDOW_GRACE_S > now:
        return "a deploy window is in progress (fence is inside its drain bound)"
    return ""


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path = Path(path)
    text = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def clear_deploy_pending(path: Path) -> bool:
    """Remove the marker; ``True`` when a file was actually removed."""
    try:
        Path(path).unlink()
        return True
    except FileNotFoundError:
        return False


def write_deploy_pending(
    path: Path, deployed_head: str, main_head: str, detected_at: str
) -> DeployFence:
    """Write the pending marker atomically; the one writer any checker should call."""
    deployed = _sha(deployed_head, "deployed_head")
    main = _sha(main_head, "main_head")
    _write_json_atomic(
        Path(path),
        {"deployed_head": deployed, "main_head": main, "detected_at": detected_at},
    )
    return DeployFence(
        pending=True,
        deployed_head=deployed,
        main_head=main,
        detected_at=detected_at,
    )


def remote_main_head(
    repo_dir: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout_s: float = REMOTE_TIMEOUT_S,
) -> str:
    """The full sha of ``origin/main`` as the remote reports it, without a fetch."""
    try:
        result = runner(
            ["git", "-C", str(repo_dir), "ls-remote", "origin", "refs/heads/main"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeployCheckError(f"git ls-remote failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        raise DeployCheckError(
            "git ls-remote failed: "
            + (detail[-1][:300] if detail else f"exit {result.returncode}")
        )
    lines = [line for line in (result.stdout or "").strip().splitlines() if line.strip()]
    if not lines:
        raise DeployCheckError("git ls-remote returned no refs/heads/main")
    try:
        return _sha(lines[0].split()[0], "origin/main")
    except (IndexError, ValueError) as exc:
        raise DeployCheckError(f"git ls-remote output malformed: {lines[0][:200]}") from exc


def _joined(reason: str, detail: str) -> str:
    return f"{reason}; {detail}" if reason else detail


def _read_remote_main_record(
    state_dir: Path,
) -> tuple[str, str, str, bool | None, str]:
    """The cached remote tip, its read time, and the relation computed against a head."""
    path = Path(state_dir) / DEPLOY_REMOTE_FILE_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", "", "", None, ""
    if not isinstance(payload, dict):
        return "", "", "", None, ""
    try:
        main = _sha(payload.get("main_head"), "main_head")
    except ValueError:
        return "", "", "", None, ""
    checked = str(payload.get("checked_at") or "").strip()
    deployed = str(payload.get("deployed_head") or "").strip()
    try:
        deployed = _sha(deployed, "deployed_head") if deployed else ""
    except ValueError:
        return main, checked, "", None, ""
    pending = payload.get("pending")
    return (
        main,
        checked,
        deployed,
        pending if isinstance(pending, bool) else None,
        str(payload.get("reason") or "").strip(),
    )


def read_remote_main(state_dir: Path) -> tuple[str, str]:
    """The cached ``origin/main`` head and its read time; empty when absent or malformed."""
    main, checked, _deployed, _pending, _reason = _read_remote_main_record(state_dir)
    return main, checked


def write_remote_main(
    state_dir: Path,
    main_head: str,
    checked_at: str,
    *,
    deployed_head: str = "",
    pending: bool | None = None,
    reason: str = "",
) -> None:
    """Cache the remote tip so a request path can compare without a network call.

    When the caller compared it against a deployed head, store that head and the
    verdict too, so a cached read keeps the live ahead/behind answer instead of
    guessing from inequality alone.
    """
    payload: dict[str, Any] = {
        "main_head": _sha(main_head, "main_head"),
        "checked_at": checked_at,
    }
    if deployed_head:
        payload["deployed_head"] = _sha(deployed_head, "deployed_head")
    if isinstance(pending, bool):
        payload["pending"] = pending
        if reason:
            payload["reason"] = reason
    _write_json_atomic(Path(state_dir) / DEPLOY_REMOTE_FILE_NAME, payload)


def _target_ahead(
    repo_dir: Path,
    deployed: str,
    target: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess],
    timeout_s: float,
) -> bool | None:
    """Whether ``deployed`` is an ancestor of ``target``; None when unknown."""
    try:
        result = runner(
            [
                "git",
                "-C",
                str(repo_dir),
                "merge-base",
                "--is-ancestor",
                deployed,
                target,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    code = getattr(result, "returncode", None)
    if code == 0:
        return True
    if code == 1:
        return False
    return None


def is_deploy_relevant_path(path: str) -> bool:
    """Whether one repository-relative changed path needs a daemon restart."""
    rel = str(path or "").strip()
    return rel in DEPLOY_RELEVANT_FILES or rel.startswith(DEPLOY_RELEVANT_PREFIXES)


def _fetch_origin_main(
    repo_dir: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess],
    timeout_s: float,
) -> str:
    try:
        result = runner(
            [
                "git",
                "-C",
                str(repo_dir),
                "fetch",
                "--quiet",
                "--no-tags",
                "origin",
                "refs/heads/main",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git fetch origin/main failed: {exc}"
    if getattr(result, "returncode", 1) != 0:
        detail = f"{getattr(result, 'stderr', '') or getattr(result, 'stdout', '')}".strip()
        return "git fetch origin/main failed: " + (
            detail.splitlines()[-1][:300] if detail else f"exit {result.returncode}"
        )
    return ""


def _diff_names(
    repo_dir: Path,
    deployed: str,
    target: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess],
    timeout_s: float,
) -> tuple[list[str] | None, str]:
    try:
        result = runner(
            [
                "git",
                "-C",
                str(repo_dir),
                "diff",
                "--name-only",
                "--no-renames",
                deployed,
                target,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git diff failed: {exc}"
    if getattr(result, "returncode", 1) != 0:
        detail = f"{getattr(result, 'stderr', '') or getattr(result, 'stdout', '')}".strip()
        return None, "git diff failed: " + (
            detail.splitlines()[-1][:300] if detail else f"exit {result.returncode}"
        )
    paths = [
        line.strip()
        for line in (getattr(result, "stdout", "") or "").splitlines()
        if line.strip()
    ]
    return paths, ""


def deploy_relevant_changes(
    repo_dir: Path | None,
    deployed: str,
    target: str,
    *,
    refresh: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout_s: float = REMOTE_TIMEOUT_S,
) -> tuple[bool | None, str]:
    """Whether deployed..target changes any deploy-relevant path.

    Returns ``(True, detail)`` for a required deploy, ``(False, detail)`` when
    the target is proven ahead and only non-deploy paths changed, and
    ``(None, reason)`` when the ancestry or changed paths cannot be proven.
    ``refresh=True`` fetches ``origin/main`` once when the target object is
    missing locally; otherwise no network call is made.
    """
    if repo_dir is None:
        return None, "no repository path to compare deploy-relevant changes"
    try:
        left = _sha(deployed, "deployed")
        right = _sha(target, "target")
    except ValueError as exc:
        return None, str(exc)
    if left == right:
        return False, "no revision difference"
    repo = Path(repo_dir)
    fetched = False
    ahead = _target_ahead(repo, left, right, runner=runner, timeout_s=timeout_s)
    if ahead is None and refresh and not fetched:
        error = _fetch_origin_main(repo, runner=runner, timeout_s=timeout_s)
        fetched = True
        if error:
            return None, error
        ahead = _target_ahead(repo, left, right, runner=runner, timeout_s=timeout_s)
    if ahead is False:
        return None, "origin/main is behind or diverged from the deployed head"
    if ahead is not True:
        return None, "deployed head is not proven an ancestor of origin/main"
    paths, error = _diff_names(repo, left, right, runner=runner, timeout_s=timeout_s)
    if paths is None and refresh and not fetched:
        fetch_error = _fetch_origin_main(repo, runner=runner, timeout_s=timeout_s)
        fetched = True
        if fetch_error:
            return None, fetch_error
        ahead = _target_ahead(repo, left, right, runner=runner, timeout_s=timeout_s)
        if ahead is False:
            return None, "origin/main is behind or diverged from the deployed head"
        if ahead is not True:
            return None, "deployed head is not proven an ancestor of origin/main"
        paths, error = _diff_names(repo, left, right, runner=runner, timeout_s=timeout_s)
    if paths is None:
        return None, error or "git diff failed"
    relevant = [path for path in paths if is_deploy_relevant_path(path)]
    if relevant:
        more = f" (+{len(relevant) - 3} more)" if len(relevant) > 3 else ""
        return True, f"deploy-relevant changes: {', '.join(relevant[:3])}{more}"
    if not paths:
        return False, (
            f"no deploy-relevant changes (no file changes between "
            f"{left[:12]} and {right[:12]})"
        )
    return False, (
        f"no deploy-relevant changes ({len(paths)} non-deploy path(s); docs/recipes only)"
    )


def update_pending(
    state_dir: Path,
    repo_dir: Path | None = None,
    *,
    refresh: bool = True,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    clock: Callable[[], str] = utc_now_iso,
    timeout_s: float = REMOTE_TIMEOUT_S,
) -> UpdatePending:
    """Is the recorded deployed head behind ``origin/main``? Never raises.

    ``refresh=True`` reads the remote with a bounded ``git ls-remote``, updates
    the cache, and proves the target is ahead of the deployed head so a rolled
    back remote cannot become a backwards fence; ``refresh=False`` reads only
    the cache, so a request path never stalls on the network. With no revision
    comparison, a readable pending marker is the secondary hint; otherwise
    ``source="none"`` carries the reason.
    """
    state_dir = Path(state_dir)
    checked_at = clock()
    reason = ""
    deployed = ""
    try:
        deployed = read_deploy_state(state_dir / DEPLOY_STATE_FILE_NAME)
    except DeployCheckError as exc:
        reason = str(exc)

    target = ""
    cached_deployed = ""
    cached_pending: bool | None = None
    cached_reason = ""
    if refresh:
        if repo_dir is None:
            reason = _joined(reason, "no repository path to read origin/main from")
        else:
            try:
                target = remote_main_head(
                    Path(repo_dir), runner=runner, timeout_s=timeout_s
                )
            except DeployCheckError as exc:
                reason = _joined(reason, str(exc))
    else:
        target, cached_at, cached_deployed, cached_pending, cached_reason = (
            _read_remote_main_record(state_dir)
        )
        if target:
            checked_at = cached_at or checked_at
        else:
            reason = _joined(
                reason, "no cached origin/main yet: the hourly deploy check fills it"
            )

    if deployed and target:
        if refresh:
            pending = deployed != target
            if pending:
                if repo_dir is not None:
                    ahead = _target_ahead(
                        Path(repo_dir), deployed, target, runner=runner, timeout_s=timeout_s
                    )
                    if ahead is False:
                        pending = False
                        reason = _joined(
                            reason,
                            "origin/main is behind the deployed head",
                        )
                if pending:
                    relevant, detail = deploy_relevant_changes(
                        Path(repo_dir) if repo_dir is not None else None,
                        deployed,
                        target,
                        refresh=True,
                        runner=runner,
                        timeout_s=timeout_s,
                    )
                    if relevant is False:
                        pending = False
                        reason = _joined(reason, detail)
                    elif relevant is None:
                        pending = True
                        reason = _joined(
                            reason,
                            f"could not prove deploy-relevant changes: {detail}",
                        )
            write_remote_main(
                state_dir,
                target,
                checked_at,
                deployed_head=deployed,
                pending=pending,
                reason=reason,
            )
            return UpdatePending(
                pending=pending,
                deployed=deployed,
                target=target,
                source="revision",
                checked_at=checked_at,
                reason=reason,
            )
        if cached_pending is not None and cached_deployed:
            if cached_deployed == deployed:
                return UpdatePending(
                    pending=cached_pending,
                    deployed=deployed,
                    target=target,
                    source="revision",
                    checked_at=checked_at,
                    reason=cached_reason or reason,
                )
            reason = _joined(
                reason,
                "cached origin/main was read against deployed "
                f"{cached_deployed[:12]}, not {deployed[:12]}",
            )
            target = ""
        else:
            return UpdatePending(
                pending=deployed != target,
                deployed=deployed,
                target=target,
                source="revision",
                checked_at=checked_at,
                reason=reason,
            )
    if refresh and target:
        write_remote_main(state_dir, target, checked_at, deployed_head=deployed)

    fence = read_deploy_pending(state_dir / DEPLOY_PENDING_FILE_NAME)
    if fence.deployed_head and fence.main_head:
        return UpdatePending(
            pending=True,
            deployed=fence.deployed_head,
            target=fence.main_head,
            source="marker",
            checked_at=fence.detected_at or checked_at,
            reason=reason or fence.error,
        )
    if fence.error:
        marker = f"deploy marker: {fence.error}"
        reason = f"{reason}; {marker}" if reason else marker
    return UpdatePending(
        deployed=deployed, target=target, source="none", checked_at=checked_at, reason=reason
    )


def check_deploy_pending(
    state_dir: Path,
    repo_dir: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    clock: Callable[[], str] = utc_now_iso,
) -> DeployFence:
    """Compare the recorded deployed head with ``origin/main`` and update the marker.

    Raises ``DeployCheckError`` when the comparison cannot be made. A missing or
    malformed ``deploy-state.json`` writes an error marker first (fail closed); a
    remote-lookup failure leaves any existing marker untouched. A live deploy
    window returns the marker as it stands: the window owns its fence.
    """
    state_dir = Path(state_dir)
    pending_path = state_dir / DEPLOY_PENDING_FILE_NAME
    if deploy_window_reason(state_dir, now=time.time()):
        return read_deploy_pending(pending_path)
    try:
        read_deploy_state(state_dir / DEPLOY_STATE_FILE_NAME)
    except DeployCheckError as exc:
        detected = clock()
        _write_json_atomic(
            pending_path, {"error": str(exc), "detected_at": detected}
        )
        raise

    result = update_pending(
        state_dir, Path(repo_dir), refresh=True, runner=runner, clock=clock
    )
    if result.source != "revision":
        raise DeployCheckError(result.reason or "cannot prove the comparison")
    if result.pending:
        return write_deploy_pending(
            pending_path, result.deployed, result.target, clock()
        )
    clear_deploy_pending(pending_path)
    return DeployFence(
        detected_at=clock(), deployed_head=result.deployed, main_head=result.target
    )

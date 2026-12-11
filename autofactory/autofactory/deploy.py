"""Deploy-pending fence: the deploy command's head record and the marker the scheduler reads.

The deploy command writes ``deploy-state.json`` after a proven activation. A
systemd timer runs ``autofactory deploy check`` hourly: it compares that head
with ``git ls-remote origin refs/heads/main`` and writes ``deploy-pending.json``
when they differ, or removes it when the deployed head covers main. The daemon
reads only the marker, so a scheduler tick never shells out to git.

This module is the stable binding point for any scheduled deploy check:

- ``check_deploy_pending(state_dir, repo_dir)``: the whole check; writes or
  clears the marker and returns a :class:`DeployFence`; raises
  :class:`DeployCheckError` when it cannot prove the comparison.
- ``read_deploy_pending(path)``: parse for the daemon; never raises, and a
  malformed or unreadable marker returns ``pending=True`` with its error.
- ``clear_deploy_pending(path)``: remove the marker.
- ``write_deploy_pending(path, deployed_head, main_head, detected_at)``: the
  single atomic writer for a pending marker.
- ``read_deploy_state(path)``: the recorded deployed head; raises
  :class:`DeployCheckError`.

Marker schema (JSON object, one per file):
  ``deploy-state.json``:    {"deployed_head": "<git sha>", "recorded_at": "<utc iso>"}
  ``deploy-pending.json``:  {"deployed_head": "<git sha>", "main_head": "<git sha>",
                             "detected_at": "<utc iso>"}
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
from typing import Any, Callable, Mapping

from autofactory.models import utc_now_iso

DEPLOY_STATE_FILE_NAME = "deploy-state.json"
DEPLOY_PENDING_FILE_NAME = "deploy-pending.json"
DEPLOY_IN_PROGRESS_FILE_NAME = "deploy-in-progress.json"

_SHA = re.compile(r"^[0-9a-f]{7,64}$")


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
    timeout_s: float = 15.0,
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
    remote-lookup failure leaves any existing marker untouched.
    """
    state_dir = Path(state_dir)
    pending_path = state_dir / DEPLOY_PENDING_FILE_NAME
    try:
        deployed = read_deploy_state(state_dir / DEPLOY_STATE_FILE_NAME)
    except DeployCheckError as exc:
        detected = clock()
        _write_json_atomic(
            pending_path, {"error": str(exc), "detected_at": detected}
        )
        raise

    main = remote_main_head(Path(repo_dir), runner=runner)
    if deployed == main:
        clear_deploy_pending(pending_path)
        return DeployFence(detected_at=clock(), deployed_head=deployed, main_head=main)
    detected = clock()
    return write_deploy_pending(pending_path, deployed, main, detected)

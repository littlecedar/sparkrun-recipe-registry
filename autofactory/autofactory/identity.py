"""The deployed code identity a deploy wait is compared against.

The daemon records this alongside a deploy wait, so a later startup can tell
whether the code the item waited for actually shipped, rather than guessing from
a restart timestamp.
"""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import re
import subprocess

ENV_HEAD = "AUTOFACTORY_CODE_HEAD"
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_SHA = re.compile(r"^[0-9a-f]{7,64}$")


class OriginUnreachable(RuntimeError):
    """``git ls-remote`` could not name the branch, so no deploy comparison exists."""


@lru_cache(maxsize=1)
def code_identity() -> str:
    """The deployed build identity: ``AUTOFACTORY_CODE_HEAD`` else ``git HEAD``.

    Empty when neither is available; callers must treat an empty identity as
    unknown rather than as a different build.
    """
    override = str(os.environ.get(ENV_HEAD) or "").strip()
    if override:
        return override
    try:
        result = subprocess.run(
            ["git", "-C", str(_PROJECT_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    head = result.stdout.strip()
    return head if result.returncode == 0 else ""


def remote_branch_tip(
    repo_dir: Path | str,
    remote: str,
    branch: str,
    *,
    timeout_s: float = 15.0,
) -> str:
    """The remote's full sha for ``refs/heads/<branch>``, read without fetching.

    Raises ``OriginUnreachable`` on any failure, an empty ref list, or a
    malformed sha: a check that cannot see the branch must never compare.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), "ls-remote", str(remote), f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            timeout=float(timeout_s),
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OriginUnreachable(f"git ls-remote could not run: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        raise OriginUnreachable(
            "git ls-remote failed: "
            + (detail[-1][:300] if detail else f"exit {result.returncode}")
        )
    lines = [line for line in (result.stdout or "").strip().splitlines() if line.strip()]
    if not lines:
        raise OriginUnreachable(
            f"git ls-remote returned no refs/heads/{branch} on {remote}"
        )
    sha = lines[0].split()[0] if lines[0].split() else ""
    if not _SHA.match(sha):
        raise OriginUnreachable(f"git ls-remote output malformed: {lines[0][:200]}")
    return sha

"""The deployed code identity a deploy wait is compared against.

The daemon records this alongside a deploy wait, so a later startup can tell
whether the code the item waited for actually shipped, rather than guessing from
a restart timestamp.
"""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import subprocess

ENV_HEAD = "AUTOFACTORY_CODE_HEAD"
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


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

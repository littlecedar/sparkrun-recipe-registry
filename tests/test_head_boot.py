"""tools/head-boot.sh carries no address and decides the local case by address.

Why this file exists. The wrapper forces a sparkrun launch onto the head, and its first scratch
version hardcoded the head's private address -- which the tracked-file address guard refuses --
and decided "already on the head" by comparing `hostname` to that address, a test that can never
match a hostname. So this guard is text plus behaviour: no RFC1918 literal and no fleet hostname
in the script, and against POSIX stubs on a temporary PATH it passes arguments through quoted,
exits 2 when the head variable is unset, prints with `-n` instead of connecting, and runs the
sibling launcher when the head resolves to this host's own address.

Stdlib only, no network: the head fixture is the documentation hostname `head.example`, and the
addresses the stubs hand back are TEST-NET-2 documentation addresses, never a fleet address.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "tools" / "head-boot.sh"

#: The script may not carry an RFC1918 literal: any one of these in its text fails the guard.
RFC1918 = (
    re.compile(r"\b10\."),
    re.compile(r"\b192\.168\."),
    re.compile(r"\b172\.(?:1[6-9]|2\d|3[01])\."),
)
#: ... and it may not name a fleet host either. Built from pieces so this file's own text does
#: not trip the tracked-file host scan.
FLEET_HOST = re.compile(r"\bspark" + r"-(?:head|0[0-9])\b")

HEAD = "head.example"
OWN = "198.51.100.200"     # TEST-NET-2 (RFC 5737): documentation, never a fleet address
ELSEWHERE = "198.51.100.9"

REPLACED = ("SPARKRUN_HEAD_HOST", "WOPR_HEAD_NODE", "SPARKRUN_RUN_FROM_DIR", "WOPR_USERNAME")

SSH_STUB = """#!/bin/sh
for a in "$@"; do printf '%s\\n' "$a"; done >> "$FAKE_SSH_LOG"
exit "${FAKE_SSH_RC:-0}"
"""

GETENT_STUB = """#!/bin/sh
if [ -n "${FAKE_UNRESOLVED:-}" ]; then exit 2; fi
printf '%s STREAM %s\\n' "${FAKE_HEAD_ADDR:-""" + ELSEWHERE + """}" "${2:-}"
"""

HOSTNAME_STUB = """#!/bin/sh
printf '%s\\n' "${FAKE_OWN_ADDR:-""" + OWN + """}"
"""

LOCAL_STUB = """#!/bin/sh
for a in "$@"; do printf '%s\\n' "$a"; done > "$FAKE_LOCAL_LOG"
"""


def address_hits(text: str) -> list[str]:
    """`line: text` for every line carrying an RFC1918 literal, or a fleet host."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if any(p.search(line) for p in RFC1918) or FLEET_HOST.search(line):
            hits.append(f"{n}: {line}")
    return hits


def stubs(bindir: Path) -> None:
    bindir.mkdir()
    for name, body in (("ssh", SSH_STUB), ("getent", GETENT_STUB),
                       ("hostname", HOSTNAME_STUB)):
        path = bindir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)


def run_script(path: Path, *script_args: str, bindir: Path, log: Path,
               env_extra: dict[str, str] | None = None,
               drop: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in set(REPLACED) | set(drop)}
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["FAKE_SSH_LOG"] = str(log)
    env.update(env_extra or {})
    return subprocess.run(["bash", str(path), *script_args], env=env,
                          capture_output=True, text=True)


class ScriptText(unittest.TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text(encoding="utf-8")

    def test_the_script_carries_no_cluster_address_or_hostname(self):
        self.assertEqual(address_hits(self.text), [])

    def test_the_script_is_strict_and_never_evals(self):
        self.assertIn("set -euo pipefail", self.text)
        self.assertIsNone(re.search(r"\beval\b", self.text),
                          "the remote command is built by printf %q, never eval")
        for name in ("SPARKRUN_HEAD_HOST", "WOPR_HEAD_NODE", "SPARKRUN_RUN_FROM_DIR"):
            self.assertIn(name, self.text)


class Behaviour(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bindir = self.root / "bin"
        stubs(self.bindir)
        self.log = self.root / "ssh.log"

    def tearDown(self):
        self.tmp.cleanup()

    def remote_argv(self) -> list[str]:
        """The ssh target and remote command the stub recorded."""
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertIn(HEAD, lines)
        return lines

    def test_ssh_gets_the_remote_launcher_and_quoted_arguments(self):
        result = run_script(SCRIPT, "recipes/x.yaml", "model=two words", bindir=self.bindir,
                            log=self.log, env_extra={"SPARKRUN_HEAD_HOST": HEAD})
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.remote_argv()
        argv = shlex.split(lines[-1])
        self.assertTrue(argv[0].endswith("/tools/run-arm.sh"), argv)
        self.assertTrue(argv[0].startswith("$HOME/"), "the default dir resolves on the head")
        self.assertEqual(argv[1:], ["recipes/x.yaml", "model=two words"])

    def test_run_from_dir_is_used_on_the_head(self):
        result = run_script(SCRIPT, "recipes/x.yaml", bindir=self.bindir, log=self.log,
                            env_extra={"SPARKRUN_HEAD_HOST": HEAD,
                                       "SPARKRUN_RUN_FROM_DIR": "/srv/registry copy"})
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = shlex.split(self.remote_argv()[-1])
        self.assertEqual(argv[0], "/srv/registry copy/tools/run-arm.sh")

    def test_unset_head_exits_2_naming_both_variables(self):
        result = run_script(SCRIPT, "recipes/x.yaml", bindir=self.bindir, log=self.log)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        message = result.stdout + result.stderr
        self.assertIn("SPARKRUN_HEAD_HOST", message)
        self.assertIn("WOPR_HEAD_NODE", message)
        self.assertFalse(self.log.exists(), "no ssh call before the head is known")

    def test_an_unresolvable_head_exits_2(self):
        result = run_script(SCRIPT, "recipes/x.yaml", bindir=self.bindir, log=self.log,
                            env_extra={"SPARKRUN_HEAD_HOST": HEAD, "FAKE_UNRESOLVED": "1"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(HEAD, result.stderr)
        self.assertFalse(self.log.exists())

    def test_already_on_the_head_runs_the_sibling_launcher(self):
        tools = self.root / "tools"
        tools.mkdir()
        script = tools / "head-boot.sh"
        script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
        launcher = tools / "run-arm.sh"
        launcher.write_text(LOCAL_STUB, encoding="utf-8")
        launcher.chmod(0o755)
        local_log = self.root / "local.log"
        result = run_script(script, "recipes/x.yaml", "model=two words", bindir=self.bindir,
                            log=self.log, env_extra={"SPARKRUN_HEAD_HOST": HEAD,
                                                     "FAKE_HEAD_ADDR": OWN,
                                                     "FAKE_OWN_ADDR": OWN,
                                                     "FAKE_LOCAL_LOG": str(local_log)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(local_log.read_text(encoding="utf-8").splitlines(),
                         ["recipes/x.yaml", "model=two words"])
        self.assertFalse(self.log.exists(), "the local branch must not ssh")

    def test_dry_run_prints_and_does_not_connect(self):
        result = run_script(SCRIPT, "-n", "recipes/x.yaml", "model=two words",
                            bindir=self.bindir, log=self.log,
                            env_extra={"SPARKRUN_HEAD_HOST": HEAD})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.log.exists(), "-n must not invoke ssh")
        argv = shlex.split(result.stdout)
        self.assertEqual(argv[:5], ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"])
        self.assertEqual(argv[5], HEAD)
        self.assertEqual(shlex.split(argv[6])[1:], ["recipes/x.yaml", "model=two words"])


class NegativeControls(unittest.TestCase):
    def test_the_address_scan_fires_on_a_mutated_copy(self):
        planted = SCRIPT.read_text(encoding="utf-8") + "\n# drill " + "192." + "168.1.31\n"
        self.assertEqual(address_hits(SCRIPT.read_text(encoding="utf-8")), [])
        self.assertTrue(address_hits(planted), "the scan must catch an RFC1918 literal")

    def test_the_unset_variable_exit_test_fires_on_a_mutated_copy(self):
        original = SCRIPT.read_text(encoding="utf-8")
        mutated = original.replace(
            "head=${SPARKRUN_HEAD_HOST:-${WOPR_HEAD_NODE:-}}",
            "head=${SPARKRUN_HEAD_HOST:-${WOPR_HEAD_NODE:-head.example}}")
        self.assertNotEqual(original, mutated, "the guard line moved: re-anchor this control")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            stubs(bindir)
            log = root / "ssh.log"
            copy = root / "head-boot.sh"
            copy.write_text(mutated, encoding="utf-8")
            result = run_script(copy, "recipes/x.yaml", bindir=bindir, log=log)
        self.assertNotEqual(result.returncode, 2,
                            "with a default head the unset-variable test would pass silently")


if __name__ == "__main__":
    unittest.main()

"""Guards for tools/aneda-serve-guard.py: verdicts, the fatal trigger, the bundle.

Offline only: the tool's node-side legs are ssh, so the test drives the pure
functions the loop is built from — the verdict word, the new-fatal predicate and
the manifest that makes a pulled bundle evidence (or `bundle=empty`).

Run:
    uv run python -B -m unittest tests.test_aneda_serve_guard -v
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "aneda-serve-guard.py"


def load_tool():
    """Import tools/aneda-serve-guard.py (dash-named, so via importlib)."""
    spec = importlib.util.spec_from_file_location("aneda_serve_guard", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["aneda_serve_guard"] = module
    spec.loader.exec_module(module)
    return module


GUARD = load_tool()


class Verdicts(unittest.TestCase):
    def test_a_growing_log_is_progress_whatever_the_endpoint(self):
        for code in (200, 503, None):
            self.assertEqual(GUARD.verdict(True, 300.0, 20.0, code, False, False), "progress")

    def test_a_short_flat_run_is_quiet_not_stalled(self):
        self.assertEqual(GUARD.verdict(False, 5.0, 20.0, None, False, False), "quiet")

    def test_flat_and_endpoint_dead_is_stalled(self):
        self.assertEqual(GUARD.verdict(False, 21.0, 20.0, None, False, False), "stalled")

    def test_flat_and_endpoint_answers_is_engine_wedged(self):
        self.assertEqual(GUARD.verdict(False, 21.0, 20.0, 200, False, False), "engine-wedged")

    def test_a_fatal_record_outranks_every_other_signal(self):
        self.assertEqual(GUARD.verdict(True, 0.0, 20.0, 200, True, False), "fatal")

    def test_no_aneda_container_is_absent_not_stalled(self):
        self.assertEqual(GUARD.verdict(False, 300.0, 20.0, None, False, True), "absent")


class FatalTrigger(unittest.TestCase):
    """The pull (and its cost) fires once per new fatal record, per container start."""

    def _node(self, started, line):
        return {
            "host": "red@node-0",
            "aneda": {"name": "arm", "started": started},
            "log": {"file": "/rt/logs/rank.0.log", "fatal": [line]},
        }

    def test_first_fatal_line_is_new_and_the_second_sample_is_not(self):
        seen = {}
        line = "ts=x level=fatal event=watchdog.abort"
        node = self._node("2026-12-13T18:03:25Z", line)
        self.assertEqual(len(GUARD.fatal_signatures(node, seen)), 1)
        self.assertEqual(GUARD.fatal_signatures(node, seen), [])

    def test_a_restart_rearms_the_same_crash_line(self):
        seen = {}
        line = "ts=y level=fatal event=watchdog.abort"
        self.assertEqual(len(GUARD.fatal_signatures(self._node("a", line), seen)), 1)
        self.assertEqual(len(GUARD.fatal_signatures(self._node("b", line), seen)), 1)

    def test_a_non_fatal_line_arms_nothing(self):
        self.assertEqual(
            GUARD.fatal_signatures(self._node("a", "ts=x level=info event=req.done"), []), []
        )


class Manifest(unittest.TestCase):
    def _bundle(self, root, rank_bytes=b"log line\n"):
        (root / "node-0" / "logs").mkdir(parents=True)
        (root / "node-0" / "logs" / "rank.0.log").write_bytes(rank_bytes)
        (root / "node-0" / "inspect.json").write_text('{"State": {"Status": "running"}}\n')
        return root

    def test_a_leaves_only_bundle_verifies(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._bundle(Path(td) / "b")
            manifest = GUARD.write_manifest(root)
            self.assertEqual(
                set(manifest["files"]), {"node-0/logs/rank.0.log", "node-0/inspect.json"}
            )
            self.assertEqual(GUARD.verify_manifest(root), [])
            ok, problems = GUARD.bundle_complete(root)
            self.assertTrue(ok, problems)

    def test_a_tampered_file_is_a_manifest_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._bundle(Path(td) / "b")
            GUARD.write_manifest(root)
            (root / "node-0" / "logs" / "rank.0.log").write_bytes(b"edited\n")
            self.assertTrue(any("sha256 mismatch" in p for p in GUARD.verify_manifest(root)))

    def test_an_empty_bundle_is_not_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "empty"
            root.mkdir()
            GUARD.write_manifest(root)
            ok, problems = GUARD.bundle_complete(root)
            self.assertFalse(ok)
            self.assertTrue(any("rank log" in p for p in problems))
            self.assertTrue(any("inspect" in p for p in problems))

    def test_a_missing_file_is_named(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._bundle(Path(td) / "b")
            GUARD.write_manifest(root)
            (root / "node-0" / "inspect.json").unlink()
            self.assertTrue(any("missing" in p for p in GUARD.verify_manifest(root)))


class LauncherFatalWiring(unittest.TestCase):
    """The two defects behind the dead-but-Up serve, pinned in the script text."""

    def setUp(self):
        self.launch = (
            REPO_ROOT / "recipes" / "ds4" / "mods" / "aneda-launcher" / "launch.sh"
        ).read_text(encoding="utf-8")
        # Comments explain the old shape on purpose; only code counts here.
        self.code = "\n".join(
            ln for ln in self.launch.splitlines() if not ln.lstrip().startswith("#")
        )

    def test_die_ends_the_container_through_fail_container(self):
        self.assertIn("die() { emit fatal", self.launch)
        self.assertIn("fail_container 2; }", self.launch)

    def test_no_rank_execs_the_engine_over_its_pid_1_shell(self):
        self.assertNotIn("exec dsgb10_rank", self.code)
        self.assertNotIn("& disown", self.code)

    def test_no_bare_wait_that_waits_on_rotators_and_filters(self):
        self.assertNotIn("wait 2>/dev/null || true", self.code)

    def test_staging_is_under_the_runtime_root_never_the_model_cache(self):
        self.assertIn('POSTMORTEM_ROOT="${ROOT}/postmortem/', self.code)
        body = self.code[
            self.code.index("stage_postmortem() {"):self.code.index("fail_container() {")
        ]
        self.assertNotIn("huggingface", body)


if __name__ == "__main__":
    unittest.main()

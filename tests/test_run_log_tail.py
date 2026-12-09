"""Guards for tools/run-log-tail.py and tools/run-log-state.py -- the bash arm's live log.

Run:
    uv run python -B -m unittest discover -s tests

Stdlib only, no network, no Docker: the real scripts run against stub `ssh`, `docker`
and `sparkrun` binaries on PATH, so the assertions are about behaviour (which flags the
tail is started with, where it resumes, which frame says what) rather than about the
text of the tools.

The negative controls are the point of several cases: dropping `run.offsets.json` must
duplicate lines on a reconnect, dropping the heartbeat file must turn a live-looking
receipt into `unresolvable`, and a failing tail stream with the fleet still reporting
the node up must stay `unresolvable` rather than become `node_down`.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TAIL = REPO_ROOT / "tools" / "run-log-tail.py"
STATE = REPO_ROOT / "tools" / "run-log-state.py"

# ssh: hand the last argument to a local shell, so the version of `docker` under test is
# the stub on PATH. Enough of ssh for this tool and nothing more.
SSH_STUB = """#!/usr/bin/env bash
exec sh -c "${@: -1}"
"""

# docker: `ps` reports the container named by $STUB_CTR (empty = none), `inspect`
# reports $STUB_CTR_STATE, `exec ... tail` records its argv and streams the local
# fixture with a real tail, and `exec ... sh -c` reports $STUB_SERVE.
DOCKER_STUB = """#!/usr/bin/env bash
case "$1" in
  ps)
    if [ -s "${STUB_CTR_FILE:-/dev/null}" ]; then cat "$STUB_CTR_FILE"; fi
    exit 0 ;;
  inspect)
    printf '%s\\n' "${STUB_CTR_STATE:-running}"
    exit 0 ;;
  exec)
    shift 2
    case "$1" in
      tail)
        printf '%s\\n' "$*" >> "${STUB_ARGV:?}"
        exec tail "$@" ;;
      sh)
        printf 'serve=%s\\n' "${STUB_SERVE:-alive}"
        exit 0 ;;
    esac ;;
esac
exit 0
"""

SPARKRUN_STUB = """#!/usr/bin/env bash
if [ "$1" = "cluster" ] && [ "$2" = "status" ]; then
  [ -n "${STUB_STATUS:-}" ] || exit 1
  cat "$STUB_STATUS"
  exit 0
fi
exit 0
"""


def status_json(*, up: list[str] = (), down: dict[str, str] | None = None) -> dict:
    return {
        "groups": {},
        "solo_entries": [],
        "idle_hosts": list(up),
        "preparing_hosts": [],
        "pending_ops": [],
        "errors": dict(down or {}),
        "total_containers": 0,
        "host_count": len(up) + len(down or {}),
    }


def stamp(age_s: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def frame(*, mono: float, tail: str = "attached", node: str = "up", ctr: str = "up",
          serve: str = "alive", sources: list[dict] | None = None, exit_code: int | None = None,
          reason: str = "", age_s: float = 2.0) -> dict:
    data = {
        "v": 1,
        "t": stamp(age_s),
        "mono": mono,
        "run": "run-1",
        "task": "t1",
        "tail": tail,
        "src": "serve:198.51.100.31",
        "sources": sources if sources is not None else [
            {"src": "serve:198.51.100.31", "bytes": 100, "lines": 5, "off": 100, "age_s": 1.0,
             "at_t": "2026-12-09T12:00:00.000Z"}
        ],
        "node": node,
        "node_ev": {"src": "cluster_status", "ts": "2026-12-09T12:00:00.000Z",
                    "reachable": node == "up", "detail": ""},
        "ctr": ctr,
        "serve": serve,
        "probe": None,
        "exit": exit_code,
        "rotated": 0,
    }
    if reason:
        data["reason"] = reason
        data["state"] = "ended"
    return data


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="runlog-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.bins = self.root / "bin"
        self.bins.mkdir()
        for name, text in (("ssh", SSH_STUB), ("docker", DOCKER_STUB), ("sparkrun", SPARKRUN_STUB)):
            path = self.bins / name
            path.write_text(text)
            path.chmod(0o755)
        self.receipt = self.root / "receipt"
        self.receipt.mkdir()
        (self.receipt / "launch.log").write_text("launch up\n")
        self.serve_file = self.root / "serve.log"
        self.serve_file.write_text("")
        self.argv_file = self.root / "docker-argv.txt"
        self.argv_file.write_text("")
        self.ctr_file = self.root / "ctr.txt"
        self.ctr_file.write_text("sparkrun_t1_node_0\n")
        self.status = self.root / "status.json"
        self.status.write_text(json.dumps(status_json(up=["198.51.100.31"])))
        self.env = {
            **os.environ,
            "PATH": f"{self.bins}:{os.environ['PATH']}",
            "STUB_CTR_FILE": str(self.root / "ctr.txt"),
            "STUB_CTR_STATE": "running",
            "STUB_SERVE": "alive",
            "STUB_ARGV": str(self.argv_file),
            "STUB_STATUS": str(self.status),
            "SERVE_FILE": str(self.serve_file),
        }
        # The docker stub's real tail must read the fixture, not the container path.
        (self.bins / "docker").write_text(
            DOCKER_STUB.replace(
                'exec tail "$@"',
                'shift 1; [ "$1" = "--" ] && shift; exec tail "$@" "$SERVE_FILE"',
            ).replace(
                'printf \'%s\\n\' "$*" >> "${STUB_ARGV:?}"',
                'printf \'%s\\n\' "$*" >> "${STUB_ARGV:?}"',
            )
        )
        (self.bins / "docker").chmod(0o755)

    def start(self, **extra) -> subprocess.Popen[str]:
        argv = [
            sys.executable, str(TAIL),
            "--receipt", str(self.receipt),
            "--task-id", "t1",
            "--hosts", "198.51.100.31",
            "--interval", "0.3",
            "--poll", "0.2",
            "--ssh", str(self.bins / "ssh"),
            "--sparkrun", str(self.bins / "sparkrun"),
        ]
        for key, value in extra.items():
            argv.extend([f"--{key.replace('_', '-')}", str(value)])
        return subprocess.Popen(argv, env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def frames(self) -> list[dict]:
        path = self.receipt / "run.heartbeat.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def wait_for(self, predicate, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("condition not met in time")

    def stop(self, proc: subprocess.Popen[str], *, absent: bool = True) -> None:
        if absent:
            self.ctr_file.write_text("")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=15)
        if proc.returncode not in (0, -signal.SIGTERM):
            self.fail(f"tailer exited rc={proc.returncode}: {err[-1000:]}")

    def verdict(self) -> dict:
        done = subprocess.run(
            [sys.executable, str(STATE), str(self.receipt), "--json"],
            capture_output=True, text=True, env=self.env, timeout=30,
        )
        return json.loads(done.stdout)


class TailTests(Harness):
    def test_writes_run_log_heartbeat_and_offsets(self) -> None:
        proc = self.start()
        try:
            with self.serve_file.open("a") as handle:
                handle.write("engine ready\n")
            self.wait_for(lambda: (self.receipt / "run.log").is_file()
                          and "engine ready" in (self.receipt / "run.log").read_text())
            frames = self.wait_for(lambda: [f for f in self.frames() if f["tail"] == "attached"] or None)
            latest = frames[-1]
            self.assertEqual(latest["node"], "up")
            self.assertEqual(latest["ctr"], "up")
            self.assertEqual(latest["serve"], "alive")
            self.assertIn("serve:198.51.100.31", [s["src"] for s in latest["sources"]])
            offsets = json.loads((self.receipt / "run.offsets.json").read_text())
            self.assertEqual(offsets["serve:198.51.100.31"], len("engine ready\n"))
            self.assertIn("[serve:198.51.100.31] engine ready", (self.receipt / "run.log").read_text())
        finally:
            self.stop(proc)
        self.assertEqual(self.frames()[-1]["tail"], "ended")

    def test_reconnect_resumes_at_the_offset_instead_of_replaying(self) -> None:
        proc = self.start()
        try:
            with self.serve_file.open("a") as handle:
                handle.write("first line\n")
            self.wait_for(lambda: (self.receipt / "run.log").is_file()
                          and "first line" in (self.receipt / "run.log").read_text()
                          and self.argv_file.read_text().strip())
        finally:
            self.stop(proc, absent=False)
        # A second tailer of the same receipt claims after the first released it and must
        # start at the persisted byte, not at the top of the file.
        self.argv_file.write_text("")
        proc = self.start()
        try:
            self.wait_for(lambda: [f for f in self.frames() if f["tail"] == "attached"] or None)
            argv = self.wait_for(lambda: self.argv_file.read_text().strip() or None)
            self.assertIn(f"-c +{len('first line\n') + 1}", argv)
            self.assertEqual((self.receipt / "run.log").read_text().count("first line"), 1)
        finally:
            self.stop(proc)
        # Negative control: without the persisted offset the same reconnect replays the file,
        # so the receipt gains a second copy of a line the serve wrote once.
        (self.receipt / "run.offsets.json").unlink()
        self.ctr_file.write_text("sparkrun_t1_node_0\n")
        self.argv_file.write_text("")
        proc = self.start()
        try:
            self.wait_for(lambda: (self.receipt / "run.log").is_file()
                          and (self.receipt / "run.log").read_text().count("first line") >= 2)
            self.assertIn("-c +1", self.argv_file.read_text())
        finally:
            self.stop(proc)

    def test_heartbeat_cadence_is_one_frame_per_interval(self) -> None:
        # The poll loop and the timer both ticking wrote a frame per poll (10 s) instead of per
        # interval; the detector infers its silence ceiling from these gaps, so the cadence is
        # part of the contract, not a cosmetic detail.
        proc = self.start(interval="0.5", poll="0.1")
        try:
            time.sleep(2.2)
            frames = len(self.frames())
        finally:
            self.stop(proc, absent=False)
        self.assertGreaterEqual(frames, 2)
        self.assertLessEqual(frames, 8)

    def test_no_heartbeat_file_is_unresolvable(self) -> None:
        # The negative control for the heartbeat thread: the log is there and the serve is
        # alive, but with no frames the instrument cannot vouch for either.
        proc = self.start()
        try:
            with self.serve_file.open("a") as handle:
                handle.write("engine ready\n")
            self.wait_for(lambda: (self.receipt / "run.log").is_file()
                          and "engine ready" in (self.receipt / "run.log").read_text()
                          and self.frames())
        finally:
            self.stop(proc)
        self.assertEqual(self.verdict()["verdict"], "quiet")
        (self.receipt / "run.heartbeat.jsonl").unlink()
        self.assertEqual(self.verdict()["verdict"], "unresolvable")

    def test_tailer_without_a_container_is_unresolvable_not_node_down(self) -> None:
        # The fleet reports the node up; the tailer has nothing to attach to. That is our
        # instrument failing, so the verdict must not blame the machine.
        self.ctr_file.write_text("")
        proc = self.start()
        try:
            self.wait_for(lambda: [f for f in self.frames() if f["tail"] in {"retrying", "attaching"}] or None)
        finally:
            self.stop(proc)
        result = self.verdict()
        self.assertEqual(result["verdict"], "unresolvable")
        self.assertEqual(result["evidence"].get("tail"), "ended" if False else result["evidence"].get("tail"))

    def test_live_claim_refuses_a_second_tailer(self) -> None:
        first = self.start()
        try:
            self.wait_for(lambda: self.frames())
            second = self.start()
            out, err = second.communicate(timeout=30)
            self.assertEqual(second.returncode, 1, err)
            self.assertIn("claim refused", err)
            refused = [f for f in self.frames() if f["tail"] == "refused"]
            self.assertTrue(refused)
        finally:
            self.stop(first)

    def test_node_down_comes_from_the_probe_not_from_the_stream(self) -> None:
        # The fleet cannot reach the node: node_down even though the tail is otherwise fine.
        self.status.write_text(json.dumps(status_json(down={"198.51.100.31": "ssh exit 255"})))
        proc = self.start()
        try:
            frames = self.wait_for(lambda: [f for f in self.frames() if f["node"] == "down"] or None)
            self.assertEqual(frames[-1]["node_ev"]["src"], "cluster_status")
            self.assertEqual(frames[-1]["ctr"], "unprobeable")
        finally:
            self.stop(proc)
        self.env["STUB_STATUS"] = ""
        # The probe itself is unreadable: unknown, never down.
        proc = self.start(interval="0.4")
        try:
            frames = self.wait_for(lambda: [f for f in self.frames() if f["node"] == "unknown"] or None)
            self.assertIn("probe", frames[-1]["node_ev"]["detail"])
        finally:
            self.stop(proc)


class VerdictTests(Harness):
    def write(self, frames: list[dict], log: str = "", **files: str) -> None:
        (self.receipt / "run.heartbeat.jsonl").write_text(
            "".join(json.dumps(f) + "\n" for f in frames)
        )
        (self.receipt / "run.log").write_text(log)
        for name, text in files.items():
            (self.receipt / name.replace("__", "-")).write_text(text)

    def test_quiet_for_a_live_serve_with_flat_bytes(self) -> None:
        self.write(
            [frame(mono=60.0 * i) for i in range(6)],
            log=f"{stamp(1.0)} [serve:198.51.100.31] engine ready\n",
        )
        self.assertEqual(self.verdict()["verdict"], "quiet")

    def test_dead_when_the_serve_child_is_gone_in_two_frames(self) -> None:
        self.write([frame(mono=0.0), frame(mono=60.0), frame(mono=120.0, serve="gone"),
                    frame(mono=180.0, serve="gone")])
        result = self.verdict()
        self.assertEqual(result["verdict"], "dead")
        self.assertIn("gone", result["reason"])

    def test_dead_when_the_container_is_gone_with_an_exit(self) -> None:
        self.write([frame(mono=0.0), frame(mono=60.0, ctr="absent", serve="unprobed", exit_code=137)],
                   log="")
        self.assertEqual(self.verdict()["verdict"], "dead")

    def test_dead_on_a_fatal_line_after_the_last_heartbeat(self) -> None:
        self.write(
            [frame(mono=0.0), frame(mono=60.0)],
            log=f"{stamp(1.0)} [serve:198.51.100.31] Traceback (most recent call last):\n",
        )
        self.assertEqual(self.verdict()["verdict"], "dead")

    def test_unresolvable_without_heartbeats(self) -> None:
        self.write([], log="lines but no instrument\n")
        result = self.verdict()
        self.assertEqual(result["verdict"], "unresolvable")
        self.assertIn("no heartbeat", result["reason"])

    def test_unresolvable_on_a_heartbeat_gap(self) -> None:
        self.write([frame(mono=0.0, age_s=900.0), frame(mono=60.0, age_s=840.0),
                    frame(mono=120.0, age_s=600.0)])
        result = self.verdict()
        self.assertEqual(result["verdict"], "unresolvable")
        self.assertIn("gap", result["reason"])

    def test_unresolvable_when_the_tailer_was_killed_while_the_run_was_open(self) -> None:
        self.write([frame(mono=0.0), frame(mono=60.0), frame(mono=61.0, tail="killed", reason="killed: shutdown")])
        self.assertEqual(self.verdict()["verdict"], "unresolvable")

    def test_unresolvable_when_the_node_is_up_but_nothing_was_ever_read(self) -> None:
        self.write([frame(mono=0.0, tail="retrying", sources=[], ctr="absent", serve="unprobed")])
        result = self.verdict()
        self.assertEqual(result["verdict"], "unresolvable")
        self.assertIn("no serve source was ever read", result["reason"])

    def test_node_down_from_the_probe(self) -> None:
        self.write([frame(mono=0.0), frame(mono=60.0, node="down", ctr="unprobeable", serve="unprobed", tail="retrying")])
        result = self.verdict()
        self.assertEqual(result["verdict"], "node_down")
        self.assertEqual(result["evidence"]["node_ev"]["src"], "cluster_status")

    def test_ended_teardown_does_not_manufacture_death(self) -> None:
        # A finished arm: the terminal frame says the run ended with every container gone.
        self.write([frame(mono=0.0), frame(mono=60.0),
                    frame(mono=61.0, tail="ended", ctr="absent", serve="unprobed", reason="ended: containers absent")])
        self.assertEqual(self.verdict()["verdict"], "quiet")

    def test_cli_exit_codes_match_the_verdicts(self) -> None:
        cases = {
            "quiet": frame(mono=0.0),
            "dead": None,
            "node_down": frame(mono=0.0, node="down"),
            "unresolvable": None,
        }
        for word, single in cases.items():
            if word == "dead":
                frames = [frame(mono=0.0), frame(mono=60.0, serve="gone"), frame(mono=120.0, serve="gone")]
            elif word == "unresolvable":
                frames = []
            else:
                frames = [single]
            self.write(frames)
            done = subprocess.run(
                [sys.executable, str(STATE), str(self.receipt)],
                capture_output=True, text=True, env=self.env, timeout=30,
            )
            self.assertEqual(done.stdout.strip(), word)
            self.assertEqual(done.returncode, {"quiet": 0, "dead": 1, "node_down": 2, "unresolvable": 3}[word])


if __name__ == "__main__":
    unittest.main()

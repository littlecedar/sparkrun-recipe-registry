"""Unit tests and negative controls for ssh.py, guardrails.py, and fleet.py."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

from autofactory.config import NodeConfig
from autofactory.db import FactoryDB
from autofactory.fleet import (
    build_setsid_launch_script,
    build_stop_pgid_script,
    check_beegfs_snapshot,
    check_daemon_status,
    check_model_cache_inspect,
    check_port_conflicts,
    find_recipe_containers,
    parse_launcher_stop_output,
    recipe_ref_matches,
    probe_fleet,
    reap_and_verify,
    reconcile_dead_claims,
)
from autofactory.guardrails import CRITICAL_UNITS, GuardrailError, prove_waiver
from autofactory.ssh import (
    SSHClient,
    SSHError,
    SSHResult,
    build_tar_gz_from_dir,
    build_tar_gz_from_entries,
    extract_tar_gz_safely,
    remote_shell_path,
    validate_remote_stage_path,
)
from tests.support import FakeSSHTransport, make_test_fleet_config, valid_guardrail_handler


class SSHTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()

    def test_ssh_client_separates_no_probe_from_command_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stub = Path(td) / "fake-ssh"
            stub.write_text(
                "#!/bin/sh\n"
                'cmd=""\n'
                'for a in "$@"; do cmd="$a"; done\n'
                'case "$cmd" in\n'
                '  *EXIT0*) echo "ok-out"; exit 0 ;;\n'
                '  *EXIT1*) echo "neg-err" >&2; exit 1 ;;\n'
                '  *EXIT255*) echo "ssh: connect to host failed" >&2; exit 255 ;;\n'
                '  *SLEEP*) exec sleep 5 ;;\n'
                'esac\n'
                'exit 0\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)
            client = SSHClient(self.fleet, ssh_binary=str(stub))
            node = self.fleet.node_by_id("node-31")

            r0 = client.run(node, "echo EXIT0", timeout=5.0)
            self.assertTrue(r0.ok)
            self.assertFalse(r0.no_probe)
            self.assertEqual(r0.stdout.strip(), "ok-out")

            r1 = client.run(node, "echo EXIT1", timeout=5.0)
            self.assertFalse(r1.ok)
            self.assertFalse(r1.no_probe)
            self.assertEqual(r1.returncode, 1)

            r255 = client.run(node, "echo EXIT255", timeout=5.0)
            self.assertFalse(r255.ok)
            self.assertTrue(r255.no_probe)
            self.assertEqual(r255.returncode, 255)
            self.assertIn("connect to host failed", r255.transport_error)

            rt = client.run(node, "echo SLEEP", timeout=0.2)
            self.assertFalse(rt.ok)
            self.assertTrue(rt.no_probe)
            self.assertTrue(rt.timed_out)
            self.assertIsNone(rt.returncode)

    def test_remote_stage_path_and_tar_safety_negative_controls(self) -> None:
        # Valid tilde expansion produces "$HOME"/'...'
        expr = remote_shell_path("~/.local/share/autofactory-stage/run-1")
        self.assertEqual(expr, '"$HOME"/.local/share/autofactory-stage/run-1')

        # Negative controls: repo path, root, home, and traversal refused.
        for bad in (
            "~/src/sparkrun-recipe-registry/recipes",
            "/",
            "~",
            "~/",
            "/tmp/../etc",
            "-rf",
        ):
            with self.assertRaises(SSHError):
                validate_remote_stage_path(bad)

        # Negative control: tar-slip traversal and symlinks rejected on extract.
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "out"
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                data = b"boom"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            with self.assertRaises(SSHError):
                extract_tar_gz_safely(buf.getvalue(), dest)

            # Valid tar round-trip works and preserves files.
            good_tar = build_tar_gz_from_entries({"a/b.txt": b"hello", "run.sh": (b"#!/bin/sh\n", 0o755)})
            extracted = extract_tar_gz_safely(good_tar, dest)
            self.assertEqual(len(extracted), 2)
            self.assertEqual((dest / "a/b.txt").read_bytes(), b"hello")

            # Negative control: symlink escaping local bundle dir refused on pack.
            bundle_dir = Path(td) / "bundle"
            bundle_dir.mkdir()
            outside = Path(td) / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            os.symlink(outside, bundle_dir / "link.txt")
            with self.assertRaises(SSHError):
                build_tar_gz_from_dir(bundle_dir)


class GuardrailsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()
        self.head = self.fleet.head_node

    def test_valid_guardrail_proof_succeeds(self) -> None:
        ssh = FakeSSHTransport(self.fleet)
        ssh.add_handler(valid_guardrail_handler())
        proof = prove_waiver(self.head, window_name="tp4-window-20261203", transport=ssh)
        self.assertEqual(proof.node_id, "node-30")
        self.assertEqual(set(proof.unit_scores.keys()), set(CRITICAL_UNITS))
        self.assertTrue(all(score < 0 for score in proof.unit_scores.values()))
        self.assertEqual(len(proof.to_records()), 1 + len(CRITICAL_UNITS))

    def test_guardrail_negative_controls(self) -> None:
        # 1. Dry-run earlyoom refused even if -m and -s are present.
        ssh = FakeSSHTransport(self.fleet)
        ssh.add_handler(
            valid_guardrail_handler(
                earlyoom_line="412 /usr/bin/earlyoom --dryrun -m 4,1 -s 100,95"
            )
        )
        with self.assertRaises(GuardrailError):
            prove_waiver(self.head, window_name="win-1", transport=ssh)

        # 2. Missing earlyoom refused.
        ssh2 = FakeSSHTransport(self.fleet)
        ssh2.add_handler(valid_guardrail_handler(earlyoom_line=""))
        with self.assertRaises(GuardrailError):
            prove_waiver(self.head, window_name="win-1", transport=ssh2)

        # 3. Non-negative OOMScoreAdjust on any critical unit refused.
        bad_scores = {u: -900 for u in CRITICAL_UNITS}
        bad_scores["beegfs-mgmtd.service"] = 0
        ssh3 = FakeSSHTransport(self.fleet)
        ssh3.add_handler(valid_guardrail_handler(unit_scores=bad_scores))
        with self.assertRaises(GuardrailError):
            prove_waiver(self.head, window_name="win-1", transport=ssh3)

        # 4. SSH no_probe fails closed.
        ssh4 = FakeSSHTransport(self.fleet)
        ssh4.add_handler(
            lambda node, cmd, _s: SSHResult(node.host, cmd, 255, "", "timeout", transport_error="ssh timeout")
        )
        with self.assertRaises(GuardrailError):
            prove_waiver(self.head, window_name="win-1", transport=ssh4)

        # 5. Missing or invalid window name refused before probing.
        ssh5 = FakeSSHTransport(self.fleet)
        with self.assertRaises(GuardrailError):
            prove_waiver(self.head, window_name="", transport=ssh5)
        with self.assertRaises(GuardrailError):
            prove_waiver(self.head, window_name="../bad", transport=ssh5)


class FleetProbeAndClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()

    def test_probe_fleet_updates_db_and_isolates_no_probe(self) -> None:
        ssh = FakeSSHTransport(self.fleet)

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "sh -s" and stdin and "__DOCKER_START__" in stdin:
                if node.node_id == "node-31":
                    return SSHResult(
                        node.host,
                        cmd,
                        0,
                        "__DOCKER_START__\nsparkrun_abc_solo\n__DOCKER_RC__=0\n"
                        "__MEM_START__\nMemTotal: 100000 kB\nMemAvailable: 75000 kB\n"
                        "__BEEGFS_START__\nBEEGFS=ok\n",
                        "",
                    )
                if node.node_id == "node-32":
                    return SSHResult(
                        node.host, cmd, 255, "", "conn refused", transport_error="conn refused"
                    )
                if node.node_id == "node-33":
                    return SSHResult(
                        node.host,
                        cmd,
                        0,
                        "__DOCKER_START__\n__DOCKER_RC__=0\n"
                        "__MEM_START__\nMemTotal: 100000 kB\nMemAvailable: 90000 kB\n"
                        "__BEEGFS_START__\nBEEGFS=bad\n",
                        "",
                    )
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    "__DOCKER_START__\n__DOCKER_RC__=0\n"
                    "__MEM_START__\nMemTotal: 100000 kB\nMemAvailable: 88000 kB\n"
                    "__BEEGFS_START__\nBEEGFS=ok\n",
                    "",
                )
            return None

        ssh.add_handler(_handle)
        db = FactoryDB(":memory:")
        db.initialize()
        db.sync_nodes_from_fleet(self.fleet)
        probes = {p.node_id: p for p in probe_fleet(ssh, db=db)}

        self.assertEqual(probes["node-31"].health, "healthy")
        self.assertEqual(probes["node-31"].running_containers, ("sparkrun_abc_solo",))
        self.assertEqual(probes["node-31"].mem_avail_pct, 75.0)
        self.assertEqual(probes["node-32"].health, "unreachable")
        self.assertIsNone(probes["node-32"].beegfs_ok)
        self.assertEqual(probes["node-33"].health, "degraded")
        self.assertFalse(probes["node-33"].beegfs_ok)

        stored_31 = db.get_node("node-31")
        assert stored_31 is not None
        self.assertEqual(stored_31.running_containers, ("sparkrun_abc_solo",))
        db.close()

    def test_port_conflicts_catch_host_socket_and_no_probe(self) -> None:
        ssh = FakeSSHTransport(self.fleet)

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "sh -s" and stdin and "__PORT_PROBE_DONE__" in stdin:
                if node.node_id == "node-30":
                    return SSHResult(
                        node.host,
                        cmd,
                        0,
                        'SOCKET LISTEN 0 128 *:8010 *:* users:(("beegfs-mgmtd",pid=811,fd=5))\n'
                        "__PORT_PROBE_DONE__\n",
                        "",
                    )
                if node.node_id == "node-31":
                    return SSHResult(node.host, cmd, 255, "", "timeout", transport_error="ssh timeout")
                return SSHResult(node.host, cmd, 0, "__PORT_PROBE_DONE__\n", "")
            return None

        ssh.add_handler(_handle)
        nodes = (self.fleet.node_by_id("node-30"), self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32"))
        conflicts = check_port_conflicts(nodes, 8010, ssh)
        self.assertEqual(len(conflicts), 2)
        self.assertEqual(conflicts[0].holder_kind, "host_socket")
        self.assertIn("beegfs-mgmtd", conflicts[0].detail)
        self.assertEqual(conflicts[1].holder_kind, "no_probe")

    def test_daemon_status_parses_pinned_home_json_and_unreadable(self) -> None:
        fleet = make_test_fleet_config(sparkrun_home="/home/op")
        ssh = FakeSSHTransport(fleet)

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "sh -s" and stdin and "daemon status" in stdin:
                self.assertIn("HOME=/home/op", stdin)
                if node.node_id == "node-31":
                    body = json.dumps({"running": True, "pid": 1234})
                    return SSHResult(node.host, cmd, 0, f"EXE=/home/op/.local/bin/sparkrun\nHOME=/home/op\n__JSON_START__\n{body}\n__JSON_RC__=0\n", "")
                if node.node_id == "node-32":
                    body = json.dumps({"running": False})
                    return SSHResult(node.host, cmd, 0, f"EXE=/home/op/.local/bin/sparkrun\nHOME=/home/op\n__JSON_START__\n{body}\n__JSON_RC__=0\n", "")
                if node.node_id == "node-33":
                    body = json.dumps({"running": True, "responsive": False})
                    return SSHResult(node.host, cmd, 0, f"EXE=/home/op/.local/bin/sparkrun\nHOME=/home/op\n__JSON_START__\n{body}\n__JSON_RC__=0\n", "")
                if node.node_id == "node-34":
                    return SSHResult(node.host, cmd, 255, "", "down", transport_error="ssh down")
            return None

        ssh.add_handler(_handle)
        self.assertEqual(check_daemon_status(fleet.node_by_id("node-31"), ssh).state, "running")
        self.assertEqual(check_daemon_status(fleet.node_by_id("node-32"), ssh).state, "stopped")
        self.assertEqual(check_daemon_status(fleet.node_by_id("node-33"), ssh).state, "unresponsive")
        self.assertEqual(check_daemon_status(fleet.node_by_id("node-34"), ssh).state, "unreadable")

    def test_dead_vs_live_and_unknown_sparkrun_claim_reconciliation_negative_control(self) -> None:
        """Negative control: dead owner is reconciled; live and unreadable claims are NEVER touched."""
        ssh = FakeSSHTransport(self.fleet)
        claims_table: list[dict] = [
            {
                "owner": "dead-owner-1",
                "resource": "*",
                "process": {"pid": 99999, "boot": "boot-uuid-1", "created": "123456"},
                "alive": False,
            },
            {
                "owner": "live-owner-2",
                "resource": "host:198.51.100.31",
                "process": {"pid": 4242, "boot": "boot-uuid-1", "created": "123499"},
                "alive": True,
            },
            {
                "owner": "unreadable-owner-3",
                "resource": "host:198.51.100.32",
                "process": {"pid": 7777},  # missing boot + created -> MUST NOT reconcile!
                "alive": False,
            },
            {
                "owner": "null-alive-owner-4",
                "resource": "host:198.51.100.33",
                "process": {"pid": 8888, "boot": "boot-uuid-1", "created": "123500"},
                "alive": None,  # uncertain -> MUST NOT reconcile!
            },
        ]
        reconciled_calls: list[str] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, json.dumps(claims_table), "")
            if "daemon resources reconcile" in cmd:
                self.assertIn("--acknowledge-effects", cmd)
                # Extract owner token before --acknowledge-effects.
                parts = shlex.split(cmd.split(";", 1)[-1])
                owner = parts[parts.index("reconcile") + 1]
                reconciled_calls.append(owner)
                claims_table[:] = [row for row in claims_table if row["owner"] != owner]
                return SSHResult(node.host, cmd, 0, "Reservation released.\n", "")
            return None

        ssh.add_handler(_handle)

        # Target node-34 (free after dead '*' claim is reconciled).
        res_free = reconcile_dead_claims(ssh, target_hosts=["198.51.100.34"])
        self.assertTrue(res_free.ok)
        self.assertEqual(res_free.reconciled_owners, ("dead-owner-1",))
        self.assertEqual(
            [(c.owner, c.pid, c.resource) for c in res_free.reconciled_claims],
            [("dead-owner-1", 99999, "*")],
            "the release names the pid it removed",
        )
        self.assertEqual(reconciled_calls, ["dead-owner-1"])
        self.assertEqual(
            set(res_free.skipped_unknown_owners),
            {"unreadable-owner-3", "null-alive-owner-4"},
        )

        # Target node-31 (held by live-owner-2) -> blocked, NEVER reconciled.
        res_live = reconcile_dead_claims(ssh, target_hosts=["198.51.100.31"])
        self.assertTrue(res_live.blocked)
        self.assertEqual([c.owner for c in res_live.blocking_claims], ["live-owner-2"])
        self.assertEqual(reconciled_calls, ["dead-owner-1"])

        # Target node-32 (held by unreadable-owner-3) -> blocked fail-closed, NEVER reconciled.
        res_unk = reconcile_dead_claims(ssh, target_hosts=["198.51.100.32"])
        self.assertTrue(res_unk.blocked)
        self.assertEqual([c.owner for c in res_unk.blocking_claims], ["unreadable-owner-3"])
        self.assertEqual(reconciled_calls, ["dead-owner-1"])

    def test_model_cache_inspect_and_beegfs_snapshot_checks(self) -> None:
        ssh = FakeSSHTransport(self.fleet)

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if "model-cache inspect" in cmd:
                # Realistic alpha sparkrun behavior: exits 1 when incomplete while emitting JSON.
                payload = [
                    {
                        "host": "198.51.100.31",
                        "manifest_id": "m1",
                        "level": "size",
                        "status": "complete",
                        "checked_files": 20,
                        "failures": [],
                        "detail": "",
                    },
                    {
                        "host": "198.51.100.32",
                        "manifest_id": "m1",
                        "level": "size",
                        "status": "incomplete",
                        "checked_files": 20,
                        "failures": [{"path": "shard-02.safetensors", "reason": "missing"}],
                        "detail": "1 missing shard",
                    },
                ]
                return SSHResult(node.host, cmd, 1, json.dumps(payload), "")
            if cmd == "sh -s" and stdin and "du -sbL" in stdin:
                if node.node_id == "node-31":
                    return SSHResult(
                        node.host,
                        cmd,
                        0,
                        json.dumps(
                            {
                                "status": "ok",
                                "total_bytes": 10_000_000_000,
                                "has_config_json": True,
                                "index_shards_expected": 4,
                                "index_shards_present": 4,
                                "missing_shards": [],
                                "zero_byte_shards": [],
                                "detail": "",
                            }
                        ),
                        "",
                    )
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    json.dumps(
                        {
                            "status": "corrupt",
                            "total_bytes": 5_000_000,
                            "has_config_json": True,
                            "index_shards_expected": 4,
                            "index_shards_present": 3,
                            "missing_shards": ["model-00004.safetensors"],
                            "zero_byte_shards": [],
                            "detail": "missing=1 zero_byte=0",
                        }
                    ),
                    "",
                )
            return None

        ssh.add_handler(_handle)
        nodes = (self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32"))
        inspect = check_model_cache_inspect("org/model", "abc123", nodes, ssh)
        self.assertEqual(inspect.status, "incomplete")
        self.assertEqual(inspect.failure_count, 1)

        snap31 = check_beegfs_snapshot(nodes[0], "org/model", "abc123", ssh)
        self.assertTrue(snap31.ok)
        self.assertEqual(snap31.index_shards_present, 4)

        snap32 = check_beegfs_snapshot(nodes[1], "org/model", "abc123", ssh)
        self.assertFalse(snap32.ok)
        self.assertEqual(snap32.status, "corrupt")
        self.assertEqual(snap32.missing_shards, ("model-00004.safetensors",))

    def test_beegfs_snapshot_probe_infernix_only_layout(self) -> None:
        """Infernix-only snapshots are valid weights; zero-byte artifacts stay corrupt."""
        weight = "Qwen4-35B-A3B-NVFP4-FastQ-RHT16-Infernix.infernix"
        sidecar = "Qwen4-35B-A3B-NVFP4-Infernix.infernix.ngram"
        cases = [
            ("infernix_only", {weight: b"w" * 4096, sidecar: b"n" * 128, "README.md": b"meta"}, "ok", ()),
            ("zero_byte_weight", {weight: b"", sidecar: b"n" * 128, "README.md": b"meta"}, "corrupt", (weight,)),
            ("zero_byte_sidecar", {weight: b"w" * 4096, sidecar: b"", "README.md": b"meta"}, "corrupt", (sidecar,)),
            ("sidecar_only", {sidecar: b"n" * 128, "README.md": b"meta"}, "corrupt", ()),
            ("gguf_still_ok", {"model.gguf": b"g" * 4096}, "ok", ()),
            ("safetensors_still_ok", {"model.safetensors": b"s" * 4096}, "ok", ()),
        ]
        for name, files, expected_status, expected_zero in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                snap = Path(td) / "snapshot"
                snap.mkdir()
                for fname, data in files.items():
                    (snap / fname).write_bytes(data)
                ssh = FakeSSHTransport(self.fleet)

                def _handle(node, cmd, stdin, _snap=snap):
                    if cmd == "sh -s" and stdin and "du -sbL" in stdin:
                        payload = stdin.split("<<'PY'\n", 1)[1].rsplit("\nPY\n", 1)[0]
                        du = sum(p.stat().st_size for p in _snap.rglob("*") if p.is_file()) or 1
                        proc = subprocess.run(
                            [sys.executable, "-c", payload, str(_snap), str(du)],
                            capture_output=True,
                            text=True,
                        )
                        return SSHResult(node.host, cmd, proc.returncode, proc.stdout, proc.stderr)
                    return None

                ssh.add_handler(_handle)
                result = check_beegfs_snapshot(
                    self.fleet.node_by_id("node-31"), "org/model", "abc123", ssh
                )
                self.assertEqual(result.status, expected_status, result.detail)
                self.assertEqual(result.zero_byte_shards, expected_zero)
                if name == "infernix_only":
                    self.assertFalse(result.has_config_json)
                    self.assertEqual(result.index_shards_expected, 2)
                    self.assertEqual(result.index_shards_present, 2)

    def test_rank0_only_reap_negative_control(self) -> None:
        """Negative control: rank-1 survivor after sparkrun stop MUST be reaped & verified on ALL ranks."""
        ssh = FakeSSHTransport(self.fleet)
        containers: dict[str, list[str]] = {
            "node-31": ["sparkrun_t42_node_0", "peer_unrelated_ctn"],
            "node-32": ["sparkrun_t42_node_1"],
        }
        rm_commands: list[tuple[str, str]] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, "[]", "")
            if "sparkrun stop" in cmd:
                # Simulate 2026-11-04 incident: sparkrun stop clears rank 0 ONLY, leaving rank 1!
                containers["node-31"] = [c for c in containers["node-31"] if c != "sparkrun_t42_node_0"]
                return SSHResult(node.host, cmd, 0, "stopped\n", "")
            if cmd.startswith("docker ps -a "):
                return SSHResult(node.host, cmd, 0, "\n".join(containers.get(node.node_id, [])), "")
            if cmd.startswith("docker rm -f "):
                rm_commands.append((node.node_id, cmd))
                target = shlex.split(cmd)[-1]
                containers[node.node_id] = [c for c in containers.get(node.node_id, []) if c != target]
                return SSHResult(node.host, cmd, 0, target + "\n", "")
            return None

        ssh.add_handler(_handle)
        nodes = (self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32"))
        reap = reap_and_verify(
            nodes,
            ssh,
            recipe_label="/home/op/.local/share/autofactory-stage/run-1/recipes/qwen4/arm.yaml",
            task_id="t42",
        )
        self.assertTrue(reap.clean)
        self.assertEqual(reap.stopped_tasks, ("t42",))
        self.assertEqual(reap.removed, (("node-32", "sparkrun_t42_node_1"),))
        self.assertEqual(reap.survivors, ())
        # Peer container untouched; never ran blanket docker ps -aq removal.
        self.assertIn("peer_unrelated_ctn", containers["node-31"])
        for _, cmd in rm_commands:
            self.assertNotIn("$(docker ps", cmd)
            self.assertNotIn("xargs", cmd)

    def test_reap_fails_closed_when_rank1_unprobeable_or_stubborn_survivor(self) -> None:
        """Negative control: if rank 1 cannot be probed or resists rm, ReapResult.clean is False."""
        ssh = FakeSSHTransport(self.fleet)

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, "[]", "")
            if "sparkrun stop" in cmd:
                return SSHResult(node.host, cmd, 0, "", "")
            if cmd.startswith("docker ps -a "):
                if node.node_id == "node-32":
                    return SSHResult(node.host, cmd, 0, "sparkrun_t99_node_1\n", "")
                return SSHResult(node.host, cmd, 0, "", "")
            if cmd.startswith("docker rm -f "):
                return SSHResult(node.host, cmd, 1, "", "device or resource busy")
            return None

        ssh.add_handler(_handle)
        nodes = (self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32"))
        reap = reap_and_verify(nodes, ssh, task_id="t99")
        self.assertFalse(reap.clean)
        self.assertEqual(reap.survivors, (("node-32", "sparkrun_t99_node_1"),))
        self.assertIsNotNone(reap.claim_reconciliation)
        self.assertEqual(len(reap.stop_results), 1)
        self.assertEqual(reap.stop_results[0].task_id, "t99")

    def test_recipe_ref_matches_only_the_named_recipe_file(self) -> None:
        """The trailing <name>.yaml rule cannot match a neighbouring arm in the same lane."""
        ref = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
        stage = "/home/op/.local/share/autofactory-stage/run-1/recipes/ds4"
        self.assertTrue(recipe_ref_matches(ref, ref))
        self.assertTrue(recipe_ref_matches(ref, f"{stage}/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"))
        self.assertTrue(recipe_ref_matches(ref, "recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"))
        self.assertFalse(
            recipe_ref_matches(ref, f"{stage}/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml")
        )
        self.assertFalse(
            recipe_ref_matches(ref, f"{stage}/deepseek-v4.1-flash-knapcio-tp4-1m-sglang-x.yaml")
        )
        self.assertFalse(
            recipe_ref_matches(ref, "@other/deepseek-v4.1-flash-knapcio-tp4-1m-sglang")
        )

    def test_find_recipe_containers_names_survivors_and_unprobeable_nodes(self) -> None:
        ssh = FakeSSHTransport(self.fleet)
        ref = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
        label = "/home/op/stage/run-1/recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if not cmd.startswith("docker ps -a --format"):
                return None
            if node.node_id == "node-31":
                return SSHResult(node.host, cmd, 0, f"sparkrun_knapcio_node_0 :: {label}\n", "")
            if node.node_id == "node-32":
                return SSHResult(node.host, cmd, 0, "peer_ctn :: other/arm.yaml\n", "")
            return SSHResult(node.host, cmd, None, "", "", transport_error="ssh timeout")

        ssh.add_handler(_handle)
        nodes = (
            self.fleet.node_by_id("node-31"),
            self.fleet.node_by_id("node-32"),
            self.fleet.node_by_id("node-33"),
        )
        matches, unprobeable = find_recipe_containers(nodes, ssh, recipe_ref=ref)
        self.assertEqual(matches, [("node-31", "sparkrun_knapcio_node_0")])
        self.assertEqual(unprobeable, ["node-33"])

    def test_reap_and_verify_refuses_unscoped_call_negative_control(self) -> None:
        """Negative control: calling reap_and_verify without recipe_label or task_id raises ValueError."""
        ssh = FakeSSHTransport(self.fleet)
        nodes = (self.fleet.node_by_id("node-31"),)
        with self.assertRaises(ValueError):
            reap_and_verify(nodes, ssh)

    def test_verified_teardown_clean_probe_records_before_after(self) -> None:
        """A clean probe releases with the task status probe as the instrument, not docker alone."""
        ssh = FakeSSHTransport(self.fleet)
        containers = {"node-31": ["sparkrun_t77_node_0"], "node-32": ["sparkrun_t77_node_1"]}
        status_commands: list[str] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, "[]", "")
            if "sparkrun status --json" in cmd:
                status_commands.append(cmd)
                return SSHResult(node.host, cmd, 0, '{"groups": {}, "solo_entries": []}', "")
            if "sparkrun stop" in cmd:
                containers.clear()
                return SSHResult(node.host, cmd, 0, "stopped\n", "")
            if cmd == "sh -s" and _stdin and "__PORT_PROBE_DONE__" in _stdin:
                return SSHResult(node.host, cmd, 0, "__PORT_PROBE_DONE__\n", "")
            return None

        ssh.add_handler(_handle)
        nodes = (self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32"))
        reap = reap_and_verify(nodes, ssh, task_id="t77", port=8000, sleep_fn=lambda _s: None)
        self.assertTrue(reap.clean)
        self.assertEqual(reap.attempts, 1)
        self.assertTrue(status_commands, "sparkrun status --json must be the task probe")
        self.assertIsNotNone(reap.task_status)
        assert reap.task_status is not None
        self.assertTrue(reap.task_status.ok)
        self.assertFalse(reap.task_status.task_present)
        record = reap.to_dict()
        self.assertTrue(record["clean"])
        self.assertEqual(record["stopped_tasks"], ["t77"])
        self.assertEqual(record["survivors"], [])
        self.assertEqual(record["task_id"], "t77")

    def test_verified_teardown_reasserts_until_the_named_container_is_gone(self) -> None:
        """A survivor that dies on the third removal attempt is reported clean with attempts=3."""
        ssh = FakeSSHTransport(self.fleet)
        remaining = 2
        rm_commands: list[str] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            nonlocal remaining
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, "[]", "")
            if "sparkrun status --json" in cmd:
                return SSHResult(node.host, cmd, 0, '{"groups": {}, "solo_entries": []}', "")
            if "sparkrun stop" in cmd:
                return SSHResult(node.host, cmd, 0, "stopped\n", "")
            if cmd.startswith("docker ps -a "):
                alive = "sparkrun_t78_node_0\n" if remaining > 0 and node.node_id == "node-31" else ""
                return SSHResult(node.host, cmd, 0, alive, "")
            if cmd.startswith("docker rm -f "):
                rm_commands.append(cmd)
                remaining -= 1
                return SSHResult(node.host, cmd, 0, "removed\n", "")
            if cmd == "sh -s" and _stdin and "__PORT_PROBE_DONE__" in _stdin:
                return SSHResult(node.host, cmd, 0, "__PORT_PROBE_DONE__\n", "")
            return None

        ssh.add_handler(_handle)
        nodes = (self.fleet.node_by_id("node-31"),)
        reap = reap_and_verify(
            nodes, ssh, task_id="t78", attempts=3, retry_delay_s=0.0, sleep_fn=lambda _s: None
        )
        self.assertTrue(reap.clean, reap.to_dict())
        self.assertEqual(reap.attempts, 3)
        self.assertEqual(len(rm_commands), 2)
        self.assertEqual(rm_commands[0], "docker rm -f sparkrun_t78_node_0")

    def test_verified_teardown_after_the_bound_names_survivor_and_port_holder(self) -> None:
        """Negative control: a survivor and a port holder past the bound keep the lease and are named."""
        ssh = FakeSSHTransport(self.fleet)

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, "[]", "")
            if "sparkrun status --json" in cmd:
                return SSHResult(
                    node.host, cmd, 0, '{"groups": {"sparkrun_t79": {"meta": {}, "containers": []}}}', ""
                )
            if "sparkrun stop" in cmd:
                return SSHResult(node.host, cmd, 0, "stopped\n", "")
            if cmd.startswith("docker ps -a "):
                alive = "sparkrun_t79_node_1\n" if node.node_id == "node-31" else ""
                return SSHResult(node.host, cmd, 0, alive, "")
            if cmd.startswith("docker rm -f "):
                return SSHResult(node.host, cmd, 1, "", "device or resource busy")
            if cmd == "sh -s" and _stdin and "__PORT_PROBE_DONE__" in _stdin:
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    'SOCKET LISTEN 0 128 *:8010 *:* users:(("leftover",pid=7))\n__PORT_PROBE_DONE__\n',
                    "",
                )
            return None

        ssh.add_handler(_handle)
        nodes = (self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32"))
        reap = reap_and_verify(
            nodes,
            ssh,
            task_id="t79",
            port=8010,
            attempts=2,
            retry_delay_s=0.0,
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(reap.clean)
        self.assertEqual(reap.survivors, (("node-31", "sparkrun_t79_node_1"),))
        self.assertEqual(reap.attempts, 2)
        self.assertEqual(len(reap.port_conflicts), 2)
        self.assertTrue(all(c.holder_kind == "host_socket" for c in reap.port_conflicts))
        self.assertIsNotNone(reap.task_status)
        assert reap.task_status is not None
        self.assertTrue(reap.task_status.task_present)

    def test_setsid_launch_and_pgid_stop_kills_child_process_group(self) -> None:
        """Negative control: setsid launcher + build_stop_pgid_script kills inner child process cleanly."""
        with tempfile.TemporaryDirectory() as td:
            stage_dir = str(Path(td) / "stage-pgid")
            out_dir = str(Path(td) / "stage-pgid" / "outputs")
            child_pid_file = str(Path(td) / "child.pid")
            launch_cmd = f"sleep 60 & echo $! > {shlex.quote(child_pid_file)}; wait"
            start_script = build_setsid_launch_script(launch_cmd, stage_dir, out_dir)
            r_start = subprocess.run(
                ["bash", "-c", start_script],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(r_start.returncode, 0, r_start.stderr)
            # Wait briefly for child.pid to appear.
            deadline = time.monotonic() + 3.0
            child_pid: int | None = None
            while time.monotonic() < deadline:
                p = Path(child_pid_file)
                if p.is_file() and p.read_text(encoding="utf-8").strip().isdigit():
                    child_pid = int(p.read_text(encoding="utf-8").strip())
                    break
                time.sleep(0.05)
            self.assertIsNotNone(child_pid, "inner child process did not start")
            assert child_pid is not None
            # Confirm child is alive before stop.
            os.kill(child_pid, 0)

            stop_script = build_stop_pgid_script(stage_dir, term_wait_steps=20, kill_wait_steps=10)
            r_stop = subprocess.run(
                ["bash", "-c", stop_script],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            parsed = parse_launcher_stop_output(
                SSHResult("localhost", "stop", r_stop.returncode, r_stop.stdout, r_stop.stderr)
            )
            self.assertTrue(parsed.stopped, f"stop failed: {parsed}")
            # Confirm inner child PID is actually gone (no orphan under PID 1).
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)


if __name__ == "__main__":
    unittest.main()

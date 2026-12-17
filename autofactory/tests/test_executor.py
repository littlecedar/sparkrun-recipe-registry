"""Unit tests and negative controls for executor.py (staging, preflight, launch, teardown, crash recovery)."""

from __future__ import annotations

import json
import shlex
import tempfile
import unittest
from pathlib import Path

from autofactory.config import NodeConfig
from autofactory.db import FactoryDB
from autofactory.executor import (
    ArmExecutor,
    ExecutionRequest,
    StagingError,
    _failure_detail_with_launch_tail,
    apply_launch_overrides,
    argv_differences,
    argv_disagreement,
    assert_no_head_repo_reference,
    attribute_oom_verdict,
    parse_recipe_meta,
    rendered_argv,
    rewrite_staged_recipe_shared_mods,
)
from autofactory.leases import LeaseManager
from autofactory.logs import tail_capped
from autofactory.models import LeasePurpose
from autofactory.ssh import SSHError, SSHResult
from tests.support import FakeClock, FakeSSHTransport, make_test_fleet_config, valid_guardrail_handler


def _make_sample_workspace(root: Path, *, parallel: int = 12, mods_yaml: str = "") -> Path:
    recipe_dir = root / "recipes" / "qwen4"
    (recipe_dir / "mods" / "lane-fix").mkdir(parents=True)
    (recipe_dir / "mods" / "lane-fix" / "run.sh").write_text("#!/bin/sh\necho lane-fix\n", encoding="utf-8")
    (recipe_dir / "mods" / "lane-fix" / "run.sh").chmod(0o755)

    (root / "mods" / "my-unmerged-mod").mkdir(parents=True)
    (root / "mods" / "my-unmerged-mod" / "run.sh").write_text("#!/bin/sh\necho unmerged\n", encoding="utf-8")
    (root / "mods" / "my-unmerged-mod" / "run.sh").chmod(0o755)

    (root / "benchmarking").mkdir(parents=True)
    (root / "benchmarking" / "standard-suite.yaml").write_text("name: standard\n", encoding="utf-8")

    recipe_text = (
        "description: Test arm\n"
        "model: org/test-model\n"
        "model_revision: deadbeef1234567890deadbeef1234567890abcd\n"
        "runtime: sglang\n"
        "defaults:\n"
        "  port: 8000\n"
        f"  parallel: {parallel}\n"
        + (mods_yaml or "mods:\n  - mods/lane-fix\n")
    )
    recipe_path = recipe_dir / "test-arm.yaml"
    recipe_path.write_text(recipe_text, encoding="utf-8")
    return recipe_path


class RecipeMetaParseTests(unittest.TestCase):
    def test_defaults_max_num_seqs_is_parsed(self) -> None:
        meta = parse_recipe_meta(
            "model: org/m\n"
            "model_revision: deadbeef1234567890deadbeef1234567890abcd\n"
            "runtime: vllm\n"
            "defaults:\n"
            "  parallel: 10\n"
            "  max_num_seqs: 2\n"
        )
        self.assertEqual(meta.parallel, 10)
        self.assertEqual(meta.max_num_seqs, 2)


class RecipeArgvTests(unittest.TestCase):
    RECIPE = (
        "model: org/test-model\n"
        "model_revision: deadbeef1234567890deadbeef1234567890abcd\n"
        "runtime: aneda\n"
        "env:\n"
        '  ANEDA_OEA: "4,12,9"\n'
        "  ANEDA_ENGINE_ARGS: >-\n"
        "    --slots 16\n"
        "    --big-slots 4\n"
        "defaults:\n"
        "  port: 8000\n"
        "  served_model_name: org/test-model\n"
        "command: >\n"
        "  bash /workspace/run.sh\n"
        "  --model {model}\n"
        "  --port {port}\n"
    )

    def test_the_render_resolves_placeholders_and_folds_blocks(self) -> None:
        argv = rendered_argv(parse_recipe_meta(self.RECIPE))
        self.assertEqual(
            argv["command"], "bash /workspace/run.sh --model org/test-model --port 8000"
        )
        self.assertEqual(argv["env"]["ANEDA_OEA"], "4,12,9")
        self.assertEqual(argv["env"]["ANEDA_ENGINE_ARGS"], "--slots 16 --big-slots 4")

    def test_a_declared_value_override_is_recorded_but_not_refused(self) -> None:
        argv = rendered_argv(parse_recipe_meta(self.RECIPE))
        launched = apply_launch_overrides(argv, ("-o", "env.ANEDA_OEA="))
        self.assertEqual(argv_differences(launched, argv), ["env.ANEDA_OEA"])
        self.assertEqual(argv_disagreement(launched, argv), "")

    def test_an_undeclared_env_key_names_the_flag_and_refuses(self) -> None:
        argv = rendered_argv(parse_recipe_meta(self.RECIPE))
        launched = apply_launch_overrides(argv, ("-o", "env.ANEDA_OEAA=x"))
        self.assertIn("env.ANEDA_OEAA", argv_differences(launched, argv))
        self.assertIn("ANEDA_OEAA", argv_disagreement(launched, argv))

    def test_a_match_has_no_differences(self) -> None:
        argv = rendered_argv(parse_recipe_meta(self.RECIPE))
        self.assertEqual(argv_differences(argv, argv), [])
        self.assertEqual(argv_disagreement(argv, argv), "")


class ExecutorStagingAndSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()

    def test_head_repo_path_and_registry_ref_refusal_negative_control(self) -> None:
        """Negative control: executor refuses synced head repo paths and @littlecedar/ recipe refs."""
        with self.assertRaises(StagingError):
            assert_no_head_repo_reference("~/src/sparkrun-recipe-registry/recipes/qwen4/arm.yaml")
        with self.assertRaises(StagingError):
            assert_no_head_repo_reference("sparkrun run /home/op/src/sparkrun-recipe-registry/a.yaml")

        ssh = FakeSSHTransport(self.fleet)
        ex = ArmExecutor(self.fleet, ssh)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            req = ExecutionRequest(
                run_id="run-safe-1",
                repo_dir=ws,
                recipe_rel_path="recipes/qwen4/test-arm.yaml",
                target_nodes=(self.fleet.node_by_id("node-31"),),
                local_receipt_dir=Path(td) / "receipts",
            )
            bundle = ex.stage_run_bundle(req)
            bad_bundle = type(bundle)(
                **{**bundle.__dict__, "remote_recipe_path": "@littlecedar/test-arm"}
            )
            with self.assertRaises(StagingError):
                ex._build_launch_command(bad_bundle, req.target_nodes, ())

            # Cleanup refuses deleting the stage base itself or an unrelated path.
            with self.assertRaises(StagingError):
                ex._cleanup_remote_stage_dir("/home/op/.local/share/autofactory-stage")
            with self.assertRaises(StagingError):
                ex._cleanup_remote_stage_dir("/tmp/other")

    def test_a_dirty_head_registry_clone_refuses_the_staging(self) -> None:
        """A clone the sync policy will not touch stops the boot, with the reason."""
        ssh = FakeSSHTransport(self.fleet)
        removed: list[str] = []
        clone = "/home/op/.cache/sparkrun/registries/littlecedar"

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if "__REGISTRY_SYNC__" in cmd:
                return SSHResult(
                    node.host, cmd, 0,
                    "__REGISTRY_SYNC__\nstate=present\n"
                    f"path={clone}\nsparkrun=yes\nbranch=main\nhead={'a' * 40}\n"
                    "dirty=2\nfirst= M a.py; M b.py;\n",
                    "",
                )
            if cmd.startswith("rm -rf -- "):
                removed.append(shlex.split(cmd)[-1])
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        ex = ArmExecutor(self.fleet, ssh)

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws, mods_yaml="mods:\n  - @littlecedar/mods/drop-caches\n")
            req = ExecutionRequest(
                run_id="run-dirty-clone",
                repo_dir=ws,
                recipe_rel_path="recipes/qwen4/test-arm.yaml",
                target_nodes=(self.fleet.node_by_id("node-31"),),
                local_receipt_dir=Path(td) / "receipts",
            )

            with self.assertRaises(StagingError) as caught:
                ex.stage_run_bundle(req)

        self.assertIn("dirty:2 paths", str(caught.exception))
        self.assertIn("/home/op/.local/share/autofactory-stage/run-dirty-clone", removed)

    def test_vllm_max_num_seqs_is_a_serving_cap_not_a_slot_grant(self) -> None:
        """vLLM bounds concurrency with max_num_seqs; the launch guard sees only parallel."""
        recipe = (
            "model: org/test-model\n"
            "model_revision: deadbeef1234567890deadbeef1234567890abcd\n"
            "runtime: vllm\n"
            "defaults:\n"
            "  port: 8000\n"
            "  max_num_seqs: {slots}\n"
        )
        meta = parse_recipe_meta(recipe.format(slots=2))
        self.assertIsNone(meta.parallel)
        self.assertEqual(meta.max_num_seqs, 2)
        meta = parse_recipe_meta(recipe.format(slots=10))
        self.assertIsNone(meta.parallel)
        self.assertEqual(meta.max_num_seqs, 10)

    def test_unmerged_shared_mod_override_rewrites_staged_only_and_cleans_up_on_failure(self) -> None:
        """Negative control: unmerged shared mod is staged locally without mutating workstation YAML; merged refreshes the head clone; failure still cleans remote stage dir."""
        ssh = FakeSSHTransport(self.fleet)
        sync_commands: list[str] = []
        removed_stage_dirs: list[str] = []
        tip = "a" * 40
        clone = "/home/op/.cache/sparkrun/registries/littlecedar"

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if "__REGISTRY_SYNC__" in cmd:
                sync_commands.append(cmd)
                return SSHResult(
                    node.host, cmd, 0,
                    "__REGISTRY_SYNC__\nstate=present\n"
                    f"path={clone}\nsparkrun=yes\nbranch=main\nhead={tip}\ndirty=0\nfirst=\n",
                    "",
                )
            if "refs/autofactory/registry-sync/main" in cmd and " fetch " in cmd:
                sync_commands.append(cmd)
                return SSHResult(node.host, cmd, 0, "", "")
            if "rev-parse --verify refs/autofactory/registry-sync/main" in cmd:
                sync_commands.append(cmd)
                return SSHResult(node.host, cmd, 0, tip + "\n", "")
            if "__DIR_PROBE_DONE__" in cmd:
                return SSHResult(node.host, cmd, 0, "__DIR_PROBE_DONE__\n", "")
            if cmd.startswith("rm -rf -- "):
                removed_stage_dirs.append(shlex.split(cmd)[-1])
                return SSHResult(node.host, cmd, 0, "", "")
            if cmd == "sh -s" and stdin and "daemon status" in stdin:
                # Force preflight failure after staging to verify try/finally stage cleanup!
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    'EXE=/usr/bin/sparkrun\nHOME=/home/op\n__JSON_START__\n{"running": false}\n__JSON_RC__=0\n',
                    "",
                )
            return None

        ssh.add_handler(_handle)
        ex = ArmExecutor(self.fleet, ssh)

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            mods_yaml = (
                "mods:\n"
                "  - mods/lane-fix\n"
                "  - @littlecedar/mods/my-unmerged-mod\n"
                "  - @littlecedar/mods/drop-caches\n"
            )
            recipe_path = _make_sample_workspace(ws, mods_yaml=mods_yaml)
            before_disk_yaml = recipe_path.read_text(encoding="utf-8")

            req = ExecutionRequest(
                run_id="run-mod-override",
                repo_dir=ws,
                recipe_rel_path="recipes/qwen4/test-arm.yaml",
                profile_rel_path="benchmarking/standard-suite.yaml",
                unmerged_shared_mods=("my-unmerged-mod",),
                target_nodes=(self.fleet.node_by_id("node-31"),),
                local_receipt_dir=Path(td) / "receipts",
            )
            result = ex.execute(req)

            # Preflight failed as simulated, yet remote stage dir WAS removed in finally!
            self.assertEqual(result.status, "preflight_failed")
            self.assertTrue(result.stage_cleaned)
            self.assertIn("/home/op/.local/share/autofactory-stage/run-mod-override", removed_stage_dirs)

            # Verify staged bundle contents on head:
            staged_files = ssh.uploaded_bundles["/home/op/.local/share/autofactory-stage/run-mod-override"]
            self.assertIn("recipes/qwen4/mods/lane-fix/run.sh", staged_files)
            self.assertIn("recipes/qwen4/mods/my-unmerged-mod/run.sh", staged_files)
            self.assertIn("benchmarking/standard-suite.yaml", staged_files)

            staged_yaml = staged_files["recipes/qwen4/test-arm.yaml"].decode("utf-8")
            self.assertIn("- mods/my-unmerged-mod", staged_yaml)
            self.assertNotIn("@littlecedar/mods/my-unmerged-mod", staged_yaml)
            self.assertIn("@littlecedar/mods/drop-caches", staged_yaml)

            # Workstation clone YAML MUST remain completely untouched!
            self.assertEqual(recipe_path.read_text(encoding="utf-8"), before_disk_yaml)
            # Merged shared mod refreshed the head clone through the sync ladder.
            self.assertTrue(any("__REGISTRY_SYNC__" in c for c in sync_commands))
            fetches = [c for c in sync_commands if " fetch " in c]
            self.assertEqual(len(fetches), 1)
            self.assertIn("refs/autofactory/registry-sync/main", fetches[0])
            self.assertFalse(any("registry update" in c for c in ssh.all_commands()))

            # Zero SSH commands referenced any synced head repo checkout.
            for raw_cmd in ssh.all_commands():
                self.assertNotIn("sparkrun-recipe-registry", raw_cmd)


class ExecutorFullLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()

    def _build_cluster_harness(
        self,
        *,
        claims: list[dict] | None = None,
        port_blocker_node: str = "",
        cache_inspect_status: str = "complete",
        stubborn_rank1: bool = False,
        watchdog_dead: bool = False,
        cgroup_oom: bool = False,
        container_dies_before_arm: bool = False,
    ) -> tuple[FakeSSHTransport, FakeClock, dict]:
        ssh = FakeSSHTransport(self.fleet)
        clock = FakeClock()
        state: dict = {
            "claims": list(claims or []),
            "reconciled": [],
            "containers": {
                # Pre-existing foreign peer container on rank 0 that executor MUST ignore!
                # Tuple: (cid, name, sparkrun.recipe label)
                "node-31": [("peer001", "sparkrun_foreign_solo", "/other/recipe.yaml")],
                "node-32": [],
            },
            "launched": False,
            "launch_cmds": [],
            "stopped_tasks": [],
            "stage_removed": [],
            "watchdog_polls": 0,
            "active_recipe_label": "",
        }

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "sh -s" and stdin and "daemon status" in stdin:
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    'EXE=/home/op/.local/bin/sparkrun\nHOME=/home/op\n__JSON_START__\n{"running": true}\n__JSON_RC__=0\n',
                    "",
                )
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, json.dumps(state["claims"]), "")
            if "daemon resources reconcile" in cmd:
                parts = shlex.split(cmd.split(";", 1)[-1])
                owner = parts[parts.index("reconcile") + 1]
                state["reconciled"].append(owner)
                state["claims"] = [c for c in state["claims"] if c["owner"] != owner]
                return SSHResult(node.host, cmd, 0, "Reservation released.\n", "")
            if cmd == "sh -s" and stdin and "__PORT_PROBE_DONE__" in stdin:
                if node.node_id == port_blocker_node:
                    return SSHResult(
                        node.host,
                        cmd,
                        0,
                        'SOCKET LISTEN 0 128 *:8010 *:* users:(("beegfs-mgmtd",pid=811))\n__PORT_PROBE_DONE__\n',
                        "",
                    )
                return SSHResult(node.host, cmd, 0, "__PORT_PROBE_DONE__\n", "")
            if cmd == "sh -s" and stdin and "du -sbL" in stdin:
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    json.dumps(
                        {
                            "status": "ok",
                            "total_bytes": 42_000_000_000,
                            "has_config_json": True,
                            "index_shards_expected": 8,
                            "index_shards_present": 8,
                            "missing_shards": [],
                            "zero_byte_shards": [],
                            "detail": "",
                        }
                    ),
                    "",
                )
            if "model-cache inspect" in cmd:
                rc = 0 if cache_inspect_status == "complete" else 1
                reports = [
                    {
                        "host": "198.51.100.31",
                        "manifest_id": "m1",
                        "level": "size",
                        "status": cache_inspect_status,
                        "checked_files": 12,
                        "failures": [] if cache_inspect_status == "complete" else [{"path": "x", "reason": "missing"}],
                        "detail": "",
                    }
                ]
                return SSHResult(node.host, cmd, rc, json.dumps(reports), "")
            if cmd == "bash -s" and stdin and "docker events" in stdin:
                # Simulate armed per-rank exit capture creating remote capture files.
                cap_dir = [ln for ln in stdin.splitlines() if ln.startswith("CAP=")][0].split("=", 1)[1].strip("'")
                files = {"sparkrun_boot42_node_0.log": b"# capture: create\n"}
                if cgroup_oom and node.node_id == "node-31":
                    files["sparkrun_boot42_node_0.oom"] = b"# capture: oom cid sparkrun_boot42_node_0\n"
                ssh.set_remote_files(node, cap_dir, files)
                return SSHResult(node.host, cmd, 0, "", "")
            if "setsid" in cmd and "launch.pgid" in cmd:
                state["launched"] = True
                state["launch_cmds"].append(cmd)
                # Extract staged recipe path for container sparkrun.recipe label.
                recipe_label = ""
                for (nid, rdir), fdict in list(ssh.remote_dirs.items()):
                    if nid == "node-30" and "autofactory-stage/" in rdir:
                        for rel in fdict:
                            if rel.endswith(".yaml") and rel.startswith("recipes/"):
                                recipe_label = f"{rdir}/{rel}"
                        launch_log = b"sparkrun run started\n"
                        if container_dies_before_arm:
                            launch_log = (
                                b"sparkrun run started\n"
                                b"Serve process failed to start (rc=1)\n"
                                b"error loading model hyperparameters: "
                                b"unsupported prism.hadamard.sign_mode: explicit-post\n"
                            )
                        fdict["launch.log"] = launch_log
                state["active_recipe_label"] = recipe_label
                # Spawn new TP=2 containers on BOTH ranks!
                state["containers"]["node-31"].append(("new001", "sparkrun_boot42_node_0", recipe_label))
                state["containers"]["node-32"].append(("new002", "sparkrun_boot42_node_1", recipe_label))
                return SSHResult(node.host, cmd, 0, "PGID=4242\n", "")
            if "STATE=no_stage_dir" in cmd or "STATE=already_gone" in cmd:
                return SSHResult(node.host, cmd, 0, "STATE=terminated\nPGID=4242\n", "")
            if "__TAIL__" in cmd:
                return SSHResult(node.host, cmd, 0, "ALIVE=1\n__TAIL__\nloading\n", "")
            if cmd.startswith("docker ps ") and "--filter" in cmd and not cmd.startswith("docker ps -a "):
                tokens = shlex.split(cmd)
                flt = tokens[tokens.index("--filter") + 1]
                want_label = flt[len("label=sparkrun.recipe=") :] if flt.startswith("label=sparkrun.recipe=") else ""
                want_id = "{{.ID}}" in cmd
                rows = []
                for cid, cname, clabel in state["containers"].get(node.node_id, []):
                    if not want_label or clabel == want_label:
                        rows.append(f"{cid} {cname}" if want_id else cname)
                return SSHResult(node.host, cmd, 0, "\n".join(rows) + ("\n" if rows else ""), "")
            if cmd == "docker ps --format '{{.ID}} {{.Names}}'":
                rows = [f"{cid} {cname}" for cid, cname, _ in state["containers"].get(node.node_id, [])]
                return SSHResult(node.host, cmd, 0, "\n".join(rows) + ("\n" if rows else ""), "")
            if cmd == "docker ps --format '{{.Names}}'":
                if (
                    container_dies_before_arm
                    and state["launched"]
                    and node.node_id == "node-31"
                ):
                    state["containers"]["node-31"] = [
                        tup
                        for tup in state["containers"].get("node-31", [])
                        if not tup[1].startswith("sparkrun_boot42_")
                    ]
                    return SSHResult(node.host, cmd, 0, "", "")
                rows = [cname for _, cname, _ in state["containers"].get(node.node_id, [])]
                return SSHResult(node.host, cmd, 0, "\n".join(rows) + ("\n" if rows else ""), "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                if node.node_id == "node-31":
                    state["watchdog_polls"] += 1
                    if watchdog_dead and state["watchdog_polls"] >= 2:
                        return SSHResult(node.host, cmd, 0, "LOGSIZE 512\nMEM 1000\nFATAL CUDA error\n", "")
                return SSHResult(node.host, cmd, 0, "PID 77\nrchar: 2000\nwchar: 100\nLOGSIZE 512\nMEM 1000\nFATAL \n", "")
            if cmd.startswith("docker exec -i ") and stdin and "/tmp/sparkrun_serve.log" in stdin:
                return SSHResult(node.host, cmd, 0, f"META 18 1764000005\nserve log {node.node_id}\n", "")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 600 kB\n", "")
            if cmd == "sh -s" and stdin and "/var/log/syslog" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            if "sparkrun stop" in cmd:
                tid = shlex.split(cmd.split(";", 1)[-1])[-1]
                state["stopped_tasks"].append(tid)
                # Clear rank 0 only; rank 1 left for explicit fallback reap!
                state["containers"]["node-31"] = [
                    tup for tup in state["containers"]["node-31"] if f"sparkrun_{tid}_" not in tup[1]
                ]
                return SSHResult(node.host, cmd, 0, "stopped\n", "")
            if cmd.startswith("docker ps -a "):
                tokens = shlex.split(cmd)
                flt = tokens[tokens.index("--filter") + 1] if "--filter" in tokens else ""
                rows = []
                for _, cname, clabel in state["containers"].get(node.node_id, []):
                    if flt.startswith("label=sparkrun.recipe="):
                        want_label = flt[len("label=sparkrun.recipe=") :]
                        if clabel == want_label:
                            rows.append(cname)
                    elif flt.startswith("name="):
                        want_sub = flt[len("name=") :]
                        if want_sub in cname:
                            rows.append(cname)
                    else:
                        rows.append(cname)
                return SSHResult(node.host, cmd, 0, "\n".join(rows) + ("\n" if rows else ""), "")
            if cmd.startswith("docker rm -f "):
                target = shlex.split(cmd)[-1]
                if stubborn_rank1 and node.node_id == "node-32":
                    return SSHResult(node.host, cmd, 1, "", "busy")
                state["containers"][node.node_id] = [
                    tup for tup in state["containers"].get(node.node_id, []) if tup[1] != target
                ]
                return SSHResult(node.host, cmd, 0, target + "\n", "")
            if "__DIR_PROBE_DONE__" in cmd:
                return SSHResult(node.host, cmd, 0, "__DIR_PROBE_DONE__\n", "")
            if cmd.startswith("rm -rf -- "):
                target = shlex.split(cmd)[-1]
                state["stage_removed"].append(target)
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        return ssh, clock, state

    def test_happy_path_tp2_execution_end_to_end(self) -> None:
        """Full TP=2 staged boot -> watchdog healthy -> callback -> all-rank reap -> stage cleanup."""
        dead_claim = {
            "owner": "stale-launcher-9",
            "resource": "*",
            "process": {"pid": 55555, "boot": "b1", "created": "111"},
            "alive": False,
        }
        ssh, clock, state = self._build_cluster_harness(claims=[dead_claim])
        recorded_events: list[dict] = []
        ready_seen: dict = {}
        teardown_seen: dict = {}

        def _http(url, _payload, _headers, _timeout):
            if url.endswith("/health"):
                return 200, b"ok"
            return None

        ex = ArmExecutor(
            self.fleet,
            ssh,
            http_call=_http,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            receipt_dir = Path(td) / "receipts"
            req = ExecutionRequest(
                run_id="run-tp2-ok",
                repo_dir=ws,
                recipe_rel_path="recipes/qwen4/test-arm.yaml",
                profile_rel_path="benchmarking/standard-suite.yaml",
                target_nodes=(self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32")),
                local_receipt_dir=receipt_dir,
                min_parallel_slots=10,
                on_launch_recorded=recorded_events.append,
                on_teardown=lambda: teardown_seen.update(
                    {"containers": {k: list(v) for k, v in state["containers"].items()}}
                ),
                on_ready=lambda ctx: ready_seen.update(
                    {
                        "endpoint": ctx.endpoint,
                        "task_id": ctx.task_id,
                        "profile": ctx.bundle.remote_profile_path,
                    }
                )
                or {"cells": 5},
            )
            res = ex.execute(req)

            # The teardown hook fires before the reap removes the containers.
            self.assertTrue(teardown_seen["containers"]["node-32"])
            self.assertEqual(res.status, "healthy")
            self.assertEqual(res.task_id, "boot42")  # Ignored foreign peer001!
            self.assertEqual(res.oom_verdict, "clean")
            self.assertTrue(res.teardown_clean)
            self.assertTrue(res.stage_cleaned)
            self.assertEqual(res.callback_result, {"cells": 5})
            self.assertEqual(state["reconciled"], ["stale-launcher-9"])
            self.assertEqual(ready_seen["endpoint"], "http://198.51.100.31:8000")
            self.assertEqual(
                ready_seen["profile"],
                "/home/op/.local/share/autofactory-stage/run-tp2-ok/benchmarking/standard-suite.yaml",
            )
            # Launch recorded both pre-launch and post-task-id.
            self.assertEqual(len(recorded_events), 2)
            self.assertEqual(recorded_events[1]["sparkrun_task_id"], "boot42")
            # Foreign container on node-31 survived untouched; rank-1 container was reaped!
            self.assertEqual(
                state["containers"]["node-31"],
                [("peer001", "sparkrun_foreign_solo", "/other/recipe.yaml")],
            )
            self.assertEqual(state["containers"]["node-32"], [])
            # Remote stage dir deleted & logs harvested locally.
            self.assertIn("/home/op/.local/share/autofactory-stage/run-tp2-ok", state["stage_removed"])
            self.assertTrue((receipt_dir / "remote-stage" / "launch.log").is_file())
            self.assertTrue((receipt_dir / "serve-live-node-31-sparkrun_boot42_node_0.log").is_file())
            self.assertTrue((receipt_dir / "serve-live-node-32-sparkrun_boot42_node_1.log").is_file())
            # Negative control check: NO command referenced synced head repo or @littlecedar recipe ref.
            for raw_cmd in ssh.all_commands():
                self.assertNotIn("sparkrun-recipe-registry", raw_cmd)
                self.assertNotIn("@littlecedar/test-arm", raw_cmd)

    def test_preflight_refusals_live_claim_port_slots_cache_and_unwaived_node30(self) -> None:
        """Preflight fails closed on live claims, host sockets, slot limits, incomplete cache, and unwaived .30."""
        # 1. Live claim defers as claim_busy without reconciling and cleans up stage dir.
        live_claim = {
            "owner": "live-other-session",
            "resource": "host:198.51.100.31",
            "process": {"pid": 1234, "boot": "b1", "created": "222"},
            "alive": True,
        }
        ssh1, clock1, state1 = self._build_cluster_harness(claims=[live_claim])
        ex1 = ArmExecutor(self.fleet, ssh1, clock=clock1.monotonic, wall_clock=clock1.time, sleep_fn=clock1.sleep)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res1 = ex1.execute(
                ExecutionRequest(
                    run_id="run-live-claim",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"),),
                    local_receipt_dir=Path(td) / "r1",
                )
            )
        self.assertEqual(res1.status, "claim_busy")
        self.assertEqual(state1["reconciled"], [])
        self.assertTrue(res1.stage_cleaned)

        # 2. Port conflict (host socket on :8010) refuses before launch.
        ssh2, clock2, _ = self._build_cluster_harness(port_blocker_node="node-31")
        ex2 = ArmExecutor(self.fleet, ssh2, clock=clock2.monotonic, wall_clock=clock2.time, sleep_fn=clock2.sleep)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res2 = ex2.execute(
                ExecutionRequest(
                    run_id="run-port-busy",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"),),
                    local_receipt_dir=Path(td) / "r2",
                    serving_port=8010,
                )
            )
        self.assertEqual(res2.status, "preflight_failed")
        assert res2.preflight is not None
        self.assertEqual(res2.preflight.status, "port_conflict")
        self.assertTrue(res2.stage_cleaned)

        # 3. Slot-limited recipe (parallel=8 < min_parallel_slots=10) refuses before launch.
        ssh3, clock3, _ = self._build_cluster_harness()
        ex3 = ArmExecutor(self.fleet, ssh3, clock=clock3.monotonic, wall_clock=clock3.time, sleep_fn=clock3.sleep)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws, parallel=8)
            res3 = ex3.execute(
                ExecutionRequest(
                    run_id="run-slots-low",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"),),
                    local_receipt_dir=Path(td) / "r3",
                    min_parallel_slots=10,
                )
            )
        self.assertEqual(res3.status, "preflight_failed")
        assert res3.preflight is not None
        self.assertEqual(res3.preflight.status, "slots_insufficient")

        # 4. Incomplete model-cache inspect --json refuses before launch.
        ssh4, clock4, _ = self._build_cluster_harness(cache_inspect_status="incomplete")
        ex4 = ArmExecutor(self.fleet, ssh4, clock=clock4.monotonic, wall_clock=clock4.time, sleep_fn=clock4.sleep)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res4 = ex4.execute(
                ExecutionRequest(
                    run_id="run-cache-bad",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"),),
                    local_receipt_dir=Path(td) / "r4",
                )
            )
        self.assertEqual(res4.status, "preflight_failed")
        assert res4.preflight is not None
        self.assertEqual(res4.preflight.status, "cache_unhealthy")

        # 5. Unwaived 4-rank placement on node-30 refuses in preflight.
        ssh5, clock5, _ = self._build_cluster_harness()
        ssh5.add_handler(valid_guardrail_handler())
        ex5 = ArmExecutor(self.fleet, ssh5, clock=clock5.monotonic, wall_clock=clock5.time, sleep_fn=clock5.sleep)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res5 = ex5.execute(
                ExecutionRequest(
                    run_id="run-unwaived-30",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(
                        self.fleet.node_by_id("node-30"),
                        self.fleet.node_by_id("node-31"),
                        self.fleet.node_by_id("node-32"),
                        self.fleet.node_by_id("node-33"),
                    ),
                    local_receipt_dir=Path(td) / "r5",
                )
            )
        self.assertEqual(res5.status, "preflight_failed")
        assert res5.preflight is not None
        self.assertEqual(res5.preflight.status, "guardrail_failed")

    def test_stubborn_rank1_survivor_and_cgroup_oom_attribution(self) -> None:
        """Watchdog crash + cgroup .oom capture + stubborn rank-1 survivor => teardown_clean=False, oom=cgroup-oom."""
        ssh, clock, _ = self._build_cluster_harness(
            stubborn_rank1=True,
            watchdog_dead=True,
            cgroup_oom=True,
        )
        ex = ArmExecutor(
            self.fleet,
            ssh,
            http_call=lambda *_: None,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res = ex.execute(
                ExecutionRequest(
                    run_id="run-cgroup-oom",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32")),
                    local_receipt_dir=Path(td) / "r-oom",
                )
            )
        self.assertEqual(res.status, "watchdog_failed")
        self.assertEqual(res.oom_verdict, "cgroup-oom")
        self.assertFalse(res.teardown_clean)
        self.assertTrue(res.stage_cleaned)
        assert res.reap_result is not None
        self.assertEqual(res.reap_result.survivors, (("node-32", "sparkrun_boot42_node_1"),))

    def test_startup_reconciliation_claims_expired_leases_and_orphan_stages(self) -> None:
        """Startup recovery reconciles dead claims, reaps expired leases safely, and sweeps orphan stage dirs."""
        claims = [
            {
                "owner": "dead-boot-1",
                "resource": "*",
                "process": {"pid": 33333, "boot": "b1", "created": "100"},
                "alive": False,
            },
            {
                "owner": "live-other-2",
                "resource": "host:198.51.100.34",
                "process": {"pid": 44444, "boot": "b1", "created": "200"},
                "alive": True,
            },
        ]
        ssh, clock, state = self._build_cluster_harness(claims=claims)
        # Clear containers so stale lease reap verifies clean across all ranks.
        state["containers"]["node-31"] = []
        state["containers"]["node-32"] = []
        stage_entries = ["active-run-1", "orphan-run-old", "orphan-run-2"]

        def _stage_ls(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if 'ls -1A "$base"' in cmd:
                return SSHResult(node.host, cmd, 0, "\n".join(stage_entries) + "\n", "")
            return None

        ssh.handlers.insert(0, _stage_ls)

        db = FactoryDB(":memory:")
        db.initialize()
        db.sync_nodes_from_fleet(self.fleet)
        lease_mgr = LeaseManager(db, self.fleet, transport=ssh, clock=clock.time)
        expired_lease = lease_mgr.acquire_nodes(
            ["node-31", "node-32"],
            holder="crashed-worker",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=60.0,
        )
        fence = lease_mgr.fence(["node-35"], workload="production-live", reason="keep", actor="op")
        clock.advance(120.0)
        active_lease = lease_mgr.acquire_nodes(
            ["node-33"],
            holder="live-worker",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
        )

        ex = ArmExecutor(self.fleet, ssh, clock=clock.monotonic, wall_clock=clock.time, sleep_fn=clock.sleep)
        report = ex.reconcile_on_startup(
            lease_manager=lease_mgr,
            active_run_ids={"active-run-1"},
        )

        # Dead claim reconciled; live claim untouched.
        self.assertEqual(report.claims.reconciled_owners, ("dead-boot-1",))
        self.assertEqual([c["owner"] for c in state["claims"]], ["live-other-2"])
        # Expired lease reaped and released; active lease & fence remain untouched.
        assert report.stale_leases is not None
        self.assertTrue(report.stale_leases.all_clean)
        self.assertEqual([l.id for l in report.stale_leases.released], [expired_lease.id])
        self.assertEqual(len(lease_mgr.list_fences()), 1)
        self.assertEqual(lease_mgr.list_fences()[0].id, fence.id)
        still_active = db.get_lease(active_lease.id)
        assert still_active is not None
        self.assertFalse(still_active.is_released)
        # Orphan stage dirs swept; active-run-1 preserved.
        self.assertEqual(report.swept_stage_dirs, ("orphan-run-old", "orphan-run-2"))
        self.assertEqual(report.kept_stage_dirs, ("active-run-1",))
        db.close()

    def test_launcher_placement_refusal_never_arms_watchdog_and_cleans_stage(self) -> None:
        """Negative control: launcher placement refusal exits cleanly without arming watchdog against foreign container."""
        ssh, clock, state = self._build_cluster_harness()

        def _override(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "setsid" in cmd and "launch.pgid" in cmd:
                # Do NOT spawn a new container — launcher fails placement!
                return SSHResult(node.host, cmd, 0, "PGID=4242\n", "")
            if "__TAIL__" in cmd:
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    "ALIVE=0\nRC=1\n__TAIL__\nError: only placed 0 of 2 ranks (GPU has an existing allocation)\n",
                    "",
                )
            return None

        ssh.handlers.insert(0, _override)
        ex = ArmExecutor(self.fleet, ssh, clock=clock.monotonic, wall_clock=clock.time, sleep_fn=clock.sleep)
        teardown_hook: list[bool] = []
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res = ex.execute(
                ExecutionRequest(
                    run_id="run-placement-refused",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32")),
                    local_receipt_dir=Path(td) / "r-refused",
                    on_teardown=lambda: teardown_hook.append(True),
                )
            )
        self.assertEqual(teardown_hook, [True])
        self.assertEqual(res.status, "placement_refused")
        self.assertIsNone(res.watchdog)
        self.assertEqual(res.task_id, "")
        self.assertTrue(res.stage_cleaned)
        # Foreign peer container on node-31 untouched!
        self.assertEqual(
            state["containers"]["node-31"],
            [("peer001", "sparkrun_foreign_solo", "/other/recipe.yaml")],
        )

    def test_foreign_container_during_appear_window_never_adopted_negative_control(self) -> None:
        """Negative control: foreign sparkrun container with different label during appear window is ignored."""
        ssh, clock, state = self._build_cluster_harness()

        def _override(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "setsid" in cmd and "launch.pgid" in cmd:
                # Foreign job starts on node-31 with a different recipe label; our job never appears.
                state["containers"]["node-31"].append(
                    ("foreign999", "sparkrun_otherjob_node_0", "/other/foreign-recipe.yaml")
                )
                return SSHResult(node.host, cmd, 0, "PGID=4242\n", "")
            return None

        ssh.handlers.insert(0, _override)
        ex = ArmExecutor(self.fleet, ssh, clock=clock.monotonic, wall_clock=clock.time, sleep_fn=clock.sleep)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res = ex.execute(
                ExecutionRequest(
                    run_id="run-foreign-appear",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"),),
                    local_receipt_dir=Path(td) / "r-foreign",
                    appear_timeout_s=5.0,
                    appear_poll_s=2.0,
                )
            )
        self.assertEqual(res.status, "appear_timeout")
        self.assertEqual(res.task_id, "")
        self.assertEqual(state["stopped_tasks"], [])
        self.assertTrue(
            any(cname == "sparkrun_otherjob_node_0" for _, cname, _ in state["containers"]["node-31"])
        )

    def test_watchdog_arm_refusal_is_a_boot_failure_with_launch_tail(self) -> None:
        """A container that exits before arm is a boot failure carrying the serve error."""
        ssh, clock, state = self._build_cluster_harness(container_dies_before_arm=True)
        ex = ArmExecutor(
            self.fleet,
            ssh,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res = ex.execute(
                ExecutionRequest(
                    run_id="run-arm-refused",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"),),
                    local_receipt_dir=Path(td) / "r-arm",
                )
            )
        self.assertEqual(res.status, "boot_failed")
        self.assertIsNone(res.watchdog)
        self.assertIn("refusing to arm watchdog", res.detail)
        self.assertIn("sparkrun_boot42_node_0", res.detail)
        self.assertIn("--- launch.log tail ---", res.detail)
        self.assertIn("unsupported prism.hadamard.sign_mode: explicit-post", res.detail)
        self.assertTrue(res.teardown_clean)
        self.assertTrue(res.stage_cleaned)
        self.assertEqual(
            state["containers"]["node-31"],
            [("peer001", "sparkrun_foreign_solo", "/other/recipe.yaml")],
        )

    def test_harvest_exception_still_reaps_all_ranks_and_cleans_stage_negative_control(self) -> None:
        """Negative control: download_dir raising SSHError during harvest never skips reap or stage cleanup."""
        ssh, clock, state = self._build_cluster_harness()

        def _exploding_download(*_args, **_kwargs):
            raise SSHError("corrupt tar stream during harvest")

        ssh.download_dir = _exploding_download  # type: ignore[method-assign]

        ex = ArmExecutor(
            self.fleet,
            ssh,
            http_call=lambda u, *_: (200, b"ok") if u.endswith("/health") else None,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "repo"
            _make_sample_workspace(ws)
            res = ex.execute(
                ExecutionRequest(
                    run_id="run-harvest-boom",
                    repo_dir=ws,
                    recipe_rel_path="recipes/qwen4/test-arm.yaml",
                    target_nodes=(self.fleet.node_by_id("node-31"), self.fleet.node_by_id("node-32")),
                    local_receipt_dir=Path(td) / "r-boom",
                )
            )
        self.assertEqual(res.status, "healthy")
        self.assertTrue(res.harvest_errors)
        self.assertTrue(res.teardown_clean)
        self.assertTrue(res.stage_cleaned)
        self.assertEqual(state["containers"]["node-32"], [])
        self.assertIn("/home/op/.local/share/autofactory-stage/run-harvest-boom", state["stage_removed"])


class FailFastTests(unittest.TestCase):
    """The two-absence rule gates every streamed fatal; loading/no_probe never fails."""

    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()
        self.transport = FakeSSHTransport(self.fleet)
        self.sleeps: list[float] = []
        self.executor = ArmExecutor(
            self.fleet,
            self.transport,
            clock=lambda: 1000.0,
            wall_clock=lambda: 1_700_000_000.0,
            sleep_fn=lambda seconds: self.sleeps.append(seconds),
        )

    def test_two_observed_absences_with_fatal_confirm_dead(self) -> None:
        calls: list[int] = []

        def alive() -> bool:
            calls.append(1)
            return False

        self.assertTrue(
            self.executor._confirm_dead(
                alive_provider=alive,
                endpoint_provider=lambda: False,
                fatal="FATAL received SIGQUIT",
                seen_alive=True,
            )
        )
        self.assertEqual(len(calls), 2)

    def test_loading_boot_never_fails(self) -> None:
        self.assertFalse(
            self.executor._confirm_dead(
                alive_provider=lambda: True,
                endpoint_provider=lambda: False,
                fatal="FATAL killed",
                seen_alive=False,
            )
        )
        self.assertFalse(
            self.executor._confirm_dead(
                alive_provider=lambda: None,
                endpoint_provider=lambda: False,
                fatal="FATAL killed",
                seen_alive=False,
            )
        )

    def test_single_absence_is_not_enough(self) -> None:
        values = iter([False, True])
        self.assertFalse(
            self.executor._confirm_dead(
                alive_provider=lambda: next(values),
                endpoint_provider=lambda: False,
                fatal="FATAL killed",
                seen_alive=True,
            )
        )

    def test_log_subscription_only_confirms_when_callback_returns_true(self) -> None:
        from autofactory.executor import LogSubscription

        unconfirmed = LogSubscription("http://127.0.0.1:1", {"run_id": "run-a"})
        unconfirmed.mark_ready()
        unconfirmed.on_fatal = lambda _line, _src: False
        unconfirmed._note("FATAL x", "job")
        self.assertFalse(unconfirmed.job_failed)
        self.assertTrue(unconfirmed.fatal.is_set())

        confirmed = LogSubscription("http://127.0.0.1:1", {"run_id": "run-b"})
        confirmed.mark_ready()
        confirmed.on_fatal = lambda _line, _src: True
        confirmed._note("FATAL y", "job")
        self.assertTrue(confirmed.job_failed)
        confirmed.stop()

class LogSubscriptionHttpTests(unittest.TestCase):
    def test_http_400_records_the_failure_and_stops_the_subscription(self) -> None:
        import http.server
        import threading
        import time

        from autofactory.executor import LogSubscription

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                body = b'{"error":"bad_request","detail":"invalid run_id"}'
                self.send_response(400)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        subscription = LogSubscription(
            f"http://127.0.0.1:{server.server_address[1]}", {"run_id": "run-log-a1"}
        )
        try:
            subscription.start()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not subscription.failure:
                time.sleep(0.05)
            subscription._thread.join(timeout=4.0)
            self.assertIn("HTTP 400", subscription.failure)
            self.assertIn("invalid run_id", subscription.failure)
            self.assertFalse(subscription._thread.is_alive())
        finally:
            subscription.stop()
            server.shutdown()
            server.server_close()

    def test_http_429_records_the_failure_and_keeps_retrying(self) -> None:
        import http.server
        import threading
        import time

        from autofactory.executor import LogSubscription

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                body = b'{"error":"rate_limited"}'
                self.send_response(429)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        subscription = LogSubscription(
            f"http://127.0.0.1:{server.server_address[1]}", {"run_id": "run-log-a2"}
        )
        try:
            subscription.start()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not subscription.failure:
                time.sleep(0.05)
            self.assertIn("HTTP 429", subscription.failure)
            self.assertTrue(subscription._thread.is_alive())
        finally:
            subscription.stop()
            server.shutdown()
            server.server_close()

    def test_stop_revokes_the_channel_it_created(self) -> None:
        import http.server
        import threading
        import time

        from autofactory.executor import LogSubscription

        deletes: list[tuple[str, str]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.dumps(
                    {"channel": "chan-1", "ws_url": "ws://127.0.0.1:1/ws/chan-1", "key": "k1"}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self) -> None:  # noqa: N802
                deletes.append((self.path, self.headers.get("Authorization", "")))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        subscription = LogSubscription(
            f"http://127.0.0.1:{server.server_address[1]}", {"run_id": "run-revoke"}
        )
        try:
            subscription.start()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not subscription._channel:
                time.sleep(0.02)
            subscription.stop()
            self.assertIn(("/channels/chan-1", "Bearer k1"), deletes)
        finally:
            subscription.stop()
            server.shutdown()
            server.server_close()


class LogChannelCreateBoundTests(unittest.TestCase):
    def test_create_failures_are_bounded_and_recorded_once(self) -> None:
        import io
        import urllib.error

        import autofactory.executor as executor_mod

        posts: list[str] = []
        waits: list[float] = []

        def reject(url: str, _body: dict) -> dict:
            posts.append(url)
            raise urllib.error.HTTPError(
                url,
                500,
                "Internal Server Error",
                {},
                io.BytesIO(b'{"error":"internal","detail":"invalid run_id"}'),
            )

        original = executor_mod._post_json
        executor_mod._post_json = reject
        try:
            subscription = executor_mod.LogSubscription(
                "http://127.0.0.1:1/",
                {"run_id": "run-b254c4b57c33-a1"},
                wait_fn=lambda seconds: waits.append(seconds) or False,
            )
            subscription._follow()
        finally:
            executor_mod._post_json = original

        self.assertEqual(len(posts), 3)
        self.assertEqual(waits, [1.0, 2.0])
        self.assertIn("invalid run_id", subscription.failure)

    def test_a_create_that_recovers_records_no_missing_log(self) -> None:
        import autofactory.executor as executor_mod

        posts: list[str] = []
        waits: list[float] = []

        def scripted(url: str, _body: dict) -> dict:
            posts.append(url)
            if len(posts) <= 2:
                raise RuntimeError("daemon down")
            return {"channel": "c1", "ws_url": "ws://127.0.0.1:1/x", "key": "k"}

        subscription = executor_mod.LogSubscription(
            "http://127.0.0.1:1/",
            {"run_id": "run-late-a1"},
        )

        def stop_after_the_recovery(seconds: float) -> bool:
            waits.append(seconds)
            return len(waits) >= 3

        subscription._wait = stop_after_the_recovery
        original = executor_mod._post_json
        executor_mod._post_json = scripted
        try:
            subscription._follow()
        finally:
            executor_mod._post_json = original

        self.assertEqual(len(posts), 3)
        self.assertEqual(waits, [1.0, 2.0, 4.0])
        self.assertEqual(subscription.failure, "")


class FailureDetailRetentionTests(unittest.TestCase):
    """A recorded failure keeps the final exception even when the log outruns the caps."""

    def _long_traceback(self) -> str:
        frames = [
            f'  File "/pkg/mod.py", line {i}, in step{i}' for i in range(1, 180)
        ]
        return "\n".join(frames + ["RuntimeError: boom at the very end"])

    def test_tail_capped_keeps_final_exception_and_marks_trim(self) -> None:
        out = tail_capped(self._long_traceback())
        self.assertIn("RuntimeError: boom at the very end", out)
        self.assertTrue(out.startswith("…[tail: earlier failure output trimmed]"))
        self.assertLessEqual(len(out), 8000 + len("…[tail: earlier failure output trimmed]\n"))

    def test_old_head_cap_would_drop_final_exception(self) -> None:
        # Mutation proof: the previous `detail[:400]` head cap loses the cause; the tail keeps it.
        text = self._long_traceback()
        self.assertNotIn("RuntimeError: boom", text[:400])
        self.assertIn("RuntimeError: boom at the very end", tail_capped(text))

    def test_failure_detail_splices_launch_log_tail(self) -> None:
        # The watchdog's mid-write tail can miss the final exception; the harvested
        # launch.log tail is spliced in so the recorded detail keeps it.
        detail = (
            'watchdog verdict=launcher_exited: launcher exited rc=1: '
            'File "/pkg/hub.py", line 1, in cached_file'
        )
        log = "\n".join(f"frame {i}" for i in range(200)) + "\nOSError: could not connect"
        merged = _failure_detail_with_launch_tail(detail, log)
        self.assertIn("launcher_exited", merged)
        self.assertIn("--- launch.log tail ---", merged)
        self.assertIn("OSError: could not connect", merged)

    def test_failure_detail_unchanged_when_already_present(self) -> None:
        detail = "preflight_failed: port 8000 bound"
        self.assertEqual(_failure_detail_with_launch_tail(detail, ""), detail)


class OomAttributionNoteTests(unittest.TestCase):
    """``unknown`` carries a reason that separates no-artifact from ambiguous 137/143."""

    def test_no_artifact_unknown_records_unavailable_note(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            verdict, note = attribute_oom_verdict(
                watchdog_result=None,
                capture_root=Path(td) / "exit-capture",
                launch_log_text="",
                produced_artifact=False,
            )
        self.assertEqual(verdict, "unknown")
        self.assertIn("no artifact", note)

    def test_ambiguous_137_with_artifact_records_distinct_note(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            capture = Path(td) / "exit-capture"
            capture.mkdir()
            (capture / "rank0.die").write_text("# capture: die exit=137\n", encoding="utf-8")
            verdict, note = attribute_oom_verdict(
                watchdog_result=None,
                capture_root=capture,
                launch_log_text="",
                produced_artifact=True,
            )
        self.assertEqual(verdict, "unknown")
        self.assertIn("137", note)
        self.assertNotIn("no artifact", note)

    def test_clean_and_killed_verdicts_carry_their_notes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            capture = Path(td) / "exit-capture"
            capture.mkdir()
            clean, clean_note = attribute_oom_verdict(
                watchdog_result=None,
                capture_root=capture,
                launch_log_text="",
                produced_artifact=True,
            )
            (capture / "rank0.oom").write_text("# capture: oom cid rank0\n", encoding="utf-8")
            cgroup, cgroup_note = attribute_oom_verdict(
                watchdog_result=None,
                capture_root=capture,
                launch_log_text="",
                produced_artifact=False,
            )
            early, early_note = attribute_oom_verdict(
                watchdog_result=None,
                capture_root=capture,
                launch_log_text="earlyoom killed llama-server pid 42",
                produced_artifact=True,
                earlyoom_detected=True,
            )
        self.assertEqual(clean, "clean")
        self.assertEqual(clean_note, "")
        self.assertEqual(cgroup, "cgroup-oom")
        self.assertIn("rank0.oom", cgroup_note)
        self.assertEqual(early, "earlyoom-terminated")
        self.assertIn("earlyoom", early_note.lower())


if __name__ == "__main__":
    unittest.main()

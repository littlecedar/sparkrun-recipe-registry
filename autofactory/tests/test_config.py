"""Unit tests and negative controls for autofactory.config."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autofactory.config import (
    default_config_dir,
    load_app_config,
    load_factory_config,
    load_fleet_config,
    remove_config_section,
)
from autofactory.intake import IntakePolicy
from autofactory.models import ConfigError, NodeRole
from autofactory.repin import REPIN_LIMIT_ENV
from autofactory.stagepolicy import StagePolicyError, StagePolicyStore
from autofactory.trackpolicy import (
    RepinPolicy,
    TrackPolicies,
    split_legacy_intake,
)
# RFC 5737 TEST-NET-2 addresses only -- never RFC1918 cluster addresses.
_VALID_FLEET_TOML = """\
[cluster]
name = "WOPR"
ssh_user = "operator"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"

[[nodes]]
node_id = "node-31"
host = "198.51.100.31"
role = "worker"

[[nodes]]
node_id = "node-32"
host = "198.51.100.32"
role = "worker"
"""


def _write_minimal_config(cfg_dir: Path, repo_dir: Path, state_dir: Path) -> Path:
    cfg = cfg_dir / "config.toml"
    cfg.write_text(
        f"""\
[paths]
repo_dir = "{repo_dir.as_posix()}"
state_dir = "{state_dir.as_posix()}"
""",
        encoding="utf-8",
    )
    return cfg


def _write_fleet(cfg_dir: Path, body: str = _VALID_FLEET_TOML) -> Path:
    fleet = cfg_dir / "fleet.toml"
    fleet.write_text(body, encoding="utf-8")
    return fleet


class ConfigLoaderTests(unittest.TestCase):
    def test_load_valid_factory_config_with_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state = root / "state"
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            _write_minimal_config(cfg_dir, repo, state)
            _write_fleet(cfg_dir)

            factory = load_factory_config(cfg_dir)

        self.assertEqual(factory.app.server.host, "127.0.0.1")
        self.assertEqual(factory.app.server.port, 8420)
        self.assertEqual(factory.repo_dir, repo.resolve())
        self.assertEqual(factory.state_dir, state.resolve())
        self.assertEqual(factory.db_path, state.resolve() / "factory.db")
        self.assertEqual(factory.app.paths.workspaces_dir, state.resolve() / "workspaces")
        self.assertEqual(factory.app.paths.receipts_dir, state.resolve() / "receipts")
        self.assertEqual(factory.app.paths.logs_dir, state.resolve() / "logs")
        self.assertEqual(factory.app.paths.sessions_dir, state.resolve() / "sessions")

        self.assertEqual(factory.app.omp.binary, "omp")
        self.assertEqual(factory.app.omp.budget_for("preprod").max_time_s, 1800)
        self.assertEqual(factory.app.omp.budget_for("backlog").max_cost_usd, 0.25)
        self.assertEqual(factory.app.omp.budget_for("researching").max_time_s, 1800)
        self.assertEqual(factory.app.omp.budget_for("authoring").max_cost_usd, 2.0)
        self.assertEqual(factory.app.omp.budget_for("verifying").max_time_s, 1800)
        self.assertEqual(factory.app.omp.budget_for("updates").max_cost_usd, 0.50)
        self.assertEqual(factory.app.omp.budget_for("updates").max_time_s, 600)
        self.assertEqual(factory.app.omp.budget_for("watch").max_time_s, 600)
        self.assertEqual(factory.app.omp.budget_for("watch").max_cost_usd, 0.50)
        self.assertEqual(factory.app.omp.budget_for("discovery_review").max_cost_usd, 0.50)
        self.assertEqual(factory.app.omp.budget_for("discovery_review").max_time_s, 600)
        self.assertEqual(factory.app.omp.budget_for("discovery_review").model, "@task")
        self.assertEqual(
            factory.app.watch.shared_checkout_path,
            Path.home() / "src" / "sparkrun-recipe-registry",
        )
        for stage_name, budget in factory.app.omp.stages.items():
            if stage_name.startswith("resolver") or stage_name in {
                "updates",
                "watch",
                "discovery_review",
                "discovery_screen_review",
            }:
                continue
            self.assertEqual(budget.max_time_s, 1800, stage_name)
        self.assertEqual(factory.app.omp.budget_for("resolver").max_time_s, 2400)
        self.assertEqual(factory.app.omp.budget_for("resolver_review").max_time_s, 2400)
        self.assertNotEqual(
            factory.app.omp.budget_for("resolver_review").model,
            factory.app.omp.budget_for("resolver").model,
        )
        self.assertEqual(factory.app.resolver.turn_cost_usd, 5.0)
        self.assertEqual(factory.app.resolver.turn_time_s, 4 * 3600)
        self.assertEqual(factory.app.scheduler.retry_backoff_s, (60.0, 300.0, 900.0))
        self.assertTrue(factory.app.scheduler.support_dispatch)
        self.assertEqual(factory.app.scheduler.support_max_runs, 1)
        self.assertEqual(factory.app.scheduler.support_max_episode_cost_usd, 10.0)
        self.assertTrue(factory.app.scheduler.support_verification_boot)

        self.assertEqual(factory.fleet.cluster.name, "WOPR")
        self.assertEqual(
            factory.fleet.cluster.remote_stage_dir, "~/.local/share/autofactory-stage"
        )
        self.assertEqual(factory.fleet.cluster.beegfs_hf_hub, "/mnt/beegfs/huggingface/hub")
        self.assertEqual(factory.head_node.node_id, "node-30")
        self.assertEqual(factory.head_node.role, NodeRole.HEAD)
        self.assertTrue(factory.head_node.memory_risky_exclude)
        self.assertEqual(len(factory.fleet.worker_nodes), 2)
        self.assertFalse(factory.fleet.node_by_id("node-31").memory_risky_exclude)

    def test_health_cache_seconds_defaults_and_refuses_a_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            cfg = _write_minimal_config(cfg_dir, repo, root / "state")
            base = cfg.read_text(encoding="utf-8")
            self.assertEqual(load_app_config(cfg).server.health_cache_s, 5.0)
            for value, expected in (("2.5", 2.5), ("0", 0.0)):
                cfg.write_text(
                    base + f"\n[server]\nhealth_cache_s = {value}\n", encoding="utf-8"
                )
                self.assertEqual(load_app_config(cfg).server.health_cache_s, expected)
            cfg.write_text(
                base + "\n[server]\nhealth_cache_s = -1\n", encoding="utf-8"
            )
            with self.assertRaises(ConfigError):
                load_app_config(cfg)

    def test_load_explicit_overrides_and_env_config_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state = root / "state"
            cfg_dir = root / "custom-cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.toml").write_text(
                f"""\
[server]
host = "127.0.0.1"
port = 9001

[paths]
repo_dir = "{repo.as_posix()}"
state_dir = "{state.as_posix()}"

[omp]
binary = "/usr/local/bin/omp"
default_model = "@fast"

[omp.stages.preprod]
model = "@strong"
max_cost_usd = 4.25
max_time_s = 1200

[omp.stages.researching]
max_cost_usd = 0.4
max_time_s = 120

[omp.stages.authoring]
max_cost_usd = 3

[scheduler]
poll_interval_s = 5
fleet_probe_ttl_s = 15
discovery_interval_s = 0
max_parallel_runs = 2
max_retries = 4
retry_backoff_s = [30, 120]
lease_ttl_s = 900
support_dispatch = false
support_max_runs = 2
support_max_episode_cost_usd = 5.5
support_verification_boot = false

[scheduler.priority_models]
"Qwen/" = 1
"deepseek-ai/" = 2

[sparkrun]
binary = "/opt/bin/sparkrun"
home_override = "{(root / 'sr-home').as_posix()}"

[github]
remote = "upstream"
base_branch = "develop"
branch_prefix = "af"
gh_binary = "/usr/bin/gh"
""",
                encoding="utf-8",
            )
            _write_fleet(
                cfg_dir,
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-30"
remote_stage_dir = "/var/tmp/af-stage/"
beegfs_mount = "/mnt/beegfs/"
beegfs_hf_hub = "/mnt/beegfs/custom-hub/"
ssh_connect_timeout_s = 12
ssh_server_alive_interval_s = 20
ssh_server_alive_count_max = 4
ssh_identity_file = "~/.ssh/id_ed25519"
sparkrun_home = "/home/op"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
ssh_host = "203.0.113.30"
ssh_port = 2222
role = "head"
memory_gib = 121.69
gpu_arch = "sm_121"
memory_risky_exclude = false
""",
            )
            with mock.patch.dict(os.environ, {"AUTOFACTORY_CONFIG_DIR": str(cfg_dir)}):
                self.assertEqual(default_config_dir(), cfg_dir)
                factory = load_factory_config()

        self.assertEqual(factory.app.server.port, 9001)
        self.assertEqual(factory.app.omp.budget_for("preprod").model, "@strong")
        self.assertEqual(factory.app.omp.budget_for("preprod").max_cost_usd, 4.25)
        self.assertEqual(factory.app.omp.budget_for("fit").model, "@fast")
        self.assertEqual(factory.app.scheduler.discovery_interval_s, 0.0)
        self.assertEqual(factory.app.scheduler.priority_models, {"Qwen/": 1, "deepseek-ai/": 2})
        self.assertFalse(factory.app.scheduler.support_dispatch)
        self.assertEqual(factory.app.scheduler.support_max_runs, 2)
        self.assertEqual(factory.app.scheduler.support_max_episode_cost_usd, 5.5)
        self.assertFalse(factory.app.scheduler.support_verification_boot)
        self.assertEqual(factory.app.omp.budget_for("researching").max_cost_usd, 0.4)
        self.assertEqual(factory.app.omp.budget_for("researching").max_time_s, 120)
        self.assertEqual(factory.app.omp.budget_for("authoring").max_cost_usd, 3.0)
        self.assertEqual(factory.app.sparkrun.home_override, (root / "sr-home").resolve())
        self.assertEqual(factory.app.github.branch_prefix, "af")
        self.assertEqual(factory.fleet.cluster.remote_stage_dir, "/var/tmp/af-stage")
        self.assertEqual(factory.fleet.cluster.beegfs_hf_hub, "/mnt/beegfs/custom-hub")
        self.assertEqual(factory.fleet.cluster.sparkrun_home, "/home/op")
        self.assertEqual(factory.head_node.effective_ssh_host, "203.0.113.30")
        self.assertEqual(factory.head_node.ssh_port, 2222)
        self.assertFalse(factory.head_node.memory_risky_exclude)

    def test_troubleshooting_defaults_and_actor_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            cfg = _write_minimal_config(cfg_dir, repo, root / "state")
            app = load_app_config(cfg)
            self.assertEqual(app.troubleshooting.actor, "triage-agent")
            self.assertEqual(app.troubleshooting.max_attempts, 3)
            self.assertEqual(app.troubleshooting.max_reassessments, 2)
            self.assertEqual(app.troubleshooting.episode_deadline_s, 7200)
            self.assertEqual(app.troubleshooting.dispatcher, "inline")
            self.assertEqual(app.omp.budget_for("troubleshooting").max_cost_usd, 0.50)
            self.assertEqual(app.omp.budget_for("troubleshooting").max_time_s, 1800)

            cfg.write_text(
                cfg.read_text(encoding="utf-8")
                + '\n[troubleshooting]\nactor = "operator"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_app_config(cfg)
            cfg.write_text(
                cfg.read_text(encoding="utf-8").replace('actor = "operator"', 'bogus = 1'),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_app_config(cfg)
            cfg.write_text(
                cfg.read_text(encoding="utf-8").replace('bogus = 1', 'dispatcher = "pool"'),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "pool.*not implemented"):
                load_app_config(cfg)

    def test_tracked_autofactory_python_sources_contain_no_cluster_addresses(self) -> None:
        rfc1918 = re.compile(r"\b(10\.\d+|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d+\.\d+\b")
        pkg_root = Path(__file__).resolve().parent.parent / "autofactory"
        files = sorted(pkg_root.rglob("*.py"))
        self.assertGreaterEqual(len(files), 3)
        for py_file in files:
            text = py_file.read_text(encoding="utf-8")
            self.assertIsNone(
                rfc1918.search(text),
                f"RFC1918 address literal found in tracked file {py_file}",
            )


class NegativeControls(unittest.TestCase):
    def test_missing_config_toml_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            cfg_dir.mkdir()
            _write_fleet(cfg_dir)
            with self.assertRaisesRegex(ConfigError, "missing config.toml"):
                load_factory_config(cfg_dir)

    def test_missing_fleet_toml_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            _write_minimal_config(cfg_dir, repo, root / "state")
            with self.assertRaisesRegex(ConfigError, "missing fleet.toml"):
                load_factory_config(cfg_dir)

    def test_malformed_toml_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "config.toml"
            bad.write_text("[paths\nrepo_dir = 'broken'\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "invalid TOML"):
                load_app_config(bad)

    def test_unknown_keys_in_config_and_fleet_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg = root / "config.toml"
            cfg.write_text(
                f"""\
[paths]
repo_dir = "{repo.as_posix()}"
state_dir = "{(root / 'state').as_posix()}"
typo_key = "nope"
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "unknown key"):
                load_app_config(cfg)

            fleet = root / "fleet.toml"
            fleet.write_text(
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "unknown key"):
                load_fleet_config(fleet)

    def test_state_dir_inside_repo_dir_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            _write_minimal_config(cfg_dir, repo, repo / ".local" / "autofactory")
            with self.assertRaisesRegex(ConfigError, "must reside outside"):
                load_app_config(cfg_dir / "config.toml")

    def test_config_or_fleet_inside_repo_dir_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state = root / "state"

            cfg_in_repo = _write_minimal_config(repo, repo, state)
            with self.assertRaisesRegex(ConfigError, "must reside outside"):
                load_app_config(cfg_in_repo)

            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            _write_minimal_config(cfg_dir, repo, state)
            fleet_in_repo = _write_fleet(repo)
            with self.assertRaisesRegex(ConfigError, "must reside outside"):
                load_factory_config(
                    config_path=cfg_dir / "config.toml", fleet_path=fleet_in_repo
                )

    def test_nonexistent_repo_dir_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            _write_minimal_config(cfg_dir, root / "missing-repo", root / "state")
            with self.assertRaisesRegex(ConfigError, "does not exist"):
                load_app_config(cfg_dir / "config.toml")

    def test_leading_dot_host_alias_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fleet = _write_fleet(
                Path(tmp),
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = ".30"
role = "head"
""",
            )
            with self.assertRaisesRegex(ConfigError, "leading-dot shorthand alias"):
                load_fleet_config(fleet)

    def test_remote_stage_dir_referencing_synced_repo_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for bad_stage in (
                "~/src/sparkrun-recipe-registry",
                "/home/op/src/sparkrun-recipe-registry/stage",
                "/",
                "~",
            ):
                fleet = _write_fleet(
                    Path(tmp),
                    f"""\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-30"
remote_stage_dir = "{bad_stage}"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"
""",
                )
                with self.assertRaises(ConfigError, msg=f"expected refusal for {bad_stage!r}"):
                    load_fleet_config(fleet)

    def test_head_node_cardinality_and_mismatch_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            no_head = _write_fleet(
                Path(tmp),
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-31"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-31"
host = "198.51.100.31"
role = "worker"
""",
            )
            with self.assertRaisesRegex(ConfigError, "exactly one node with role='head'"):
                load_fleet_config(no_head)

            two_heads = _write_fleet(
                Path(tmp),
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"

[[nodes]]
node_id = "node-31"
host = "198.51.100.31"
role = "head"
""",
            )
            with self.assertRaisesRegex(ConfigError, "exactly one node with role='head'"):
                load_fleet_config(two_heads)

            mismatch = _write_fleet(
                Path(tmp),
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-31"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"

[[nodes]]
node_id = "node-31"
host = "198.51.100.31"
role = "worker"
""",
            )
            with self.assertRaisesRegex(ConfigError, "must match the sole head node"):
                load_fleet_config(mismatch)

    def test_duplicate_node_id_or_host_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dup_id = _write_fleet(
                Path(tmp),
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"

[[nodes]]
node_id = "node-30"
host = "198.51.100.31"
role = "worker"
""",
            )
            with self.assertRaisesRegex(ConfigError, "duplicate node_id"):
                load_fleet_config(dup_id)

            dup_host = _write_fleet(
                Path(tmp),
                """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"

[[nodes]]
node_id = "node-31"
host = "198.51.100.30"
role = "worker"
""",
            )
            with self.assertRaisesRegex(ConfigError, "duplicate host"):
                load_fleet_config(dup_host)

    def test_invalid_types_and_booleans_as_ints_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state = root / "state"

            cases = [
                f'[server]\nport = true\n[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
                f'[server]\nport = 0\n[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
                f'[omp.stages.fit]\nmax_cost_usd = 0\n[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
                f'[scheduler]\nretry_backoff_s = []\n[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
            ]
            for idx, body in enumerate(cases):
                cfg = root / f"bad-{idx}.toml"
                cfg.write_text(body, encoding="utf-8")
                with self.assertRaises(ConfigError, msg=f"case {idx} should fail closed"):
                    load_app_config(cfg)


class PoolCapacityConfigTests(unittest.TestCase):
    def _load(self, body: str):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state = root / "state"
            cfg = root / "config.toml"
            cfg.write_text(
                f'[paths]\nrepo_dir = "{repo.as_posix()}"\n'
                f'state_dir = "{state.as_posix()}"\n' + body,
                encoding="utf-8",
            )
            return load_app_config(cfg)

    def test_default_ceiling_is_64(self) -> None:
        app = self._load("")
        self.assertEqual(app.scheduler.pool_capacity, 64)

    def test_explicit_ceiling_loads(self) -> None:
        app = self._load("[scheduler]\nmax_parallel_runs = 6\npool_capacity = 12\n")
        self.assertEqual(app.scheduler.max_parallel_runs, 6)
        self.assertEqual(app.scheduler.pool_capacity, 12)

    def test_ceiling_below_max_parallel_runs_is_refused(self) -> None:
        with self.assertRaisesRegex(
            ConfigError, r"pool_capacity \(2\) must be >= scheduler\.max_parallel_runs \(4\)"
        ):
            self._load("[scheduler]\npool_capacity = 2\n")

    def test_ceiling_refuses_zero_and_booleans(self) -> None:
        for body in ("[scheduler]\npool_capacity = 0\n", "[scheduler]\npool_capacity = true\n"):
            with self.assertRaises(ConfigError):
                self._load(body)

    def test_merge_lane_cap_defaults_to_unlimited_and_loads(self) -> None:
        self.assertIsNone(self._load("").scheduler.merge_lane_cap)
        self.assertEqual(
            self._load("[scheduler]\nmerge_lane_cap = 2\n").scheduler.merge_lane_cap, 2
        )

    def test_merge_lane_cap_refuses_zero_negatives_and_booleans_by_key(self) -> None:
        for body in (
            "[scheduler]\nmerge_lane_cap = 0\n",
            "[scheduler]\nmerge_lane_cap = -1\n",
            "[scheduler]\nmerge_lane_cap = true\n",
            "[scheduler]\nmerge_lane_cap = 1.5\n",
        ):
            with self.assertRaises(ConfigError) as caught:
                self._load(body)
            self.assertIn("scheduler.merge_lane_cap", str(caught.exception))

    def test_merge_queue_fill_defaults_to_twenty_and_loads(self) -> None:
        app = self._load("")
        self.assertTrue(app.scheduler.merge_queue_fill)
        self.assertEqual(app.scheduler.merge_queue_depth, 20)
        loaded = self._load(
            "[scheduler]\nmerge_queue_fill = false\nmerge_queue_depth = 5\n"
        ).scheduler
        self.assertFalse(loaded.merge_queue_fill)
        self.assertEqual(loaded.merge_queue_depth, 5)

    def test_merge_queue_depth_refuses_zero_and_booleans_by_key(self) -> None:
        for body in (
            "[scheduler]\nmerge_queue_depth = 0\n",
            "[scheduler]\nmerge_queue_depth = true\n",
            "[scheduler]\nmerge_queue_depth = 1.5\n",
        ):
            with self.assertRaisesRegex(ConfigError, "scheduler.merge_queue_depth"):
                self._load(body)

    def test_technical_self_resolve_keys_parse_and_default_true(self) -> None:
        app = self._load("")
        self.assertTrue(app.gates.technical_self_resolve)
        self.assertEqual(app.gates.technical_max_self_repairs, 3)
        self.assertTrue(app.gates.technical_park_on_exhaustion)
        self.assertTrue(app.watch.auto_repair)
        loaded = self._load(
            "[gates]\ntechnical_self_resolve = false\n"
            "technical_max_self_repairs = 5\n"
            "technical_park_on_exhaustion = false\n"
            "[watch]\nauto_repair = false\n"
        )
        self.assertFalse(loaded.gates.technical_self_resolve)
        self.assertEqual(loaded.gates.technical_max_self_repairs, 5)
        self.assertFalse(loaded.gates.technical_park_on_exhaustion)
        self.assertFalse(loaded.watch.auto_repair)

    def test_technical_self_resolve_keys_refuse_unknown_and_bad_values(self) -> None:
        for body in (
            "[gates]\ntechnical_bogus = true\n",
            "[watch]\nauto_repair_bogus = true\n",
            "[gates]\ntechnical_max_self_repairs = 0\n",
        ):
            with self.assertRaises(ConfigError):
                self._load(body)

    def test_merge_queue_fill_refuses_non_boolean_by_key(self) -> None:
        with self.assertRaisesRegex(ConfigError, "scheduler.merge_queue_fill"):
            self._load('[scheduler]\nmerge_queue_fill = "yes"\n')

    def test_merge_batch_defaults_on_with_queue_derived_size(self) -> None:
        policy = self._load("").scheduler.merge_batch
        self.assertTrue(policy.enabled)
        self.assertEqual(policy.batch_size, 0)
        self.assertEqual(policy.max_gate_runs, 4)
        self.assertEqual(policy.queue_retries, 2)
        self.assertEqual(policy.drain_drift_ratio, 0.5)
        self.assertEqual(policy.drain_sample, 5)

    def test_merge_batch_loads_kill_switch_and_limits(self) -> None:
        loaded = self._load(
            "[scheduler.merge_batch]\n"
            "enabled = false\nbatch_size = 3\nmax_gate_runs = 6\n"
            "queue_retries = 0\ndrain_drift_ratio = 0.25\ndrain_sample = 2\n"
        ).scheduler.merge_batch
        self.assertFalse(loaded.enabled)
        self.assertEqual(loaded.batch_size, 3)
        self.assertEqual(loaded.max_gate_runs, 6)
        self.assertEqual(loaded.queue_retries, 0)
        self.assertEqual(loaded.drain_drift_ratio, 0.25)
        self.assertEqual(loaded.drain_sample, 2)

    def test_merge_batch_refuses_bad_values_and_unknown_keys_by_name(self) -> None:
        for body, key in (
            ("[scheduler.merge_batch]\nbatch_size = -1\n", "scheduler.merge_batch.batch_size"),
            ("[scheduler.merge_batch]\nmax_gate_runs = 0\n", "scheduler.merge_batch.max_gate_runs"),
            ("[scheduler.merge_batch]\nqueue_retries = -1\n", "scheduler.merge_batch.queue_retries"),
            ("[scheduler.merge_batch]\ndrain_drift_ratio = -0.1\n", "scheduler.merge_batch.drain_drift_ratio"),
            ("[scheduler.merge_batch]\ndrain_sample = 0\n", "scheduler.merge_batch.drain_sample"),
            ("[scheduler.merge_batch]\nenabled = \"yes\"\n", "scheduler.merge_batch.enabled"),
            ("[scheduler.merge_batch]\nbogus = true\n", "scheduler.merge_batch"),
        ):
            with self.assertRaises(ConfigError) as caught:
                self._load(body)
            self.assertIn(key, str(caught.exception))


class GatesAutonomyConfigTests(unittest.TestCase):
    def _load(self, body: str):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg = root / "config.toml"
            cfg.write_text(
                f'[paths]\nrepo_dir = "{repo.as_posix()}"\n'
                f'state_dir = "{(root / "state").as_posix()}"\n' + body,
                encoding="utf-8",
            )
            return load_app_config(cfg)

    def test_defaults_are_every_owner_type_on(self) -> None:
        app = self._load("")
        self.assertEqual(
            app.gates.auto_approve,
            {
                "post_fit": True,
                "license_unlock": True,
                "ship_or_retire": True,
                "asset_acquisition": True,
                "failure_triage": True,
            },
        )

    def test_explicit_switches_load_and_missing_entries_default_on(self) -> None:
        app = self._load("[gates.auto_approve]\nship_or_retire = false\n")
        self.assertFalse(app.gates.auto_approve["ship_or_retire"])
        self.assertTrue(app.gates.auto_approve["failure_triage"])

    def test_unknown_and_invalid_keys_are_refused(self) -> None:
        for body in (
            "[gates]\nbogus = true\n",
            "[gates.auto_approve]\nunknown_exception = false\n",
            "[gates.auto_approve]\npost_fit = 1\n",
            "[gates.auto_approve]\npost_fit = \"no\"\n",
            "gates = true\n",
        ):
            with self.subTest(body=body):
                with self.assertRaises(ConfigError):
                    self._load(body)


class BudgetConfigTests(unittest.TestCase):
    def _load(self, body: str) -> Any:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state = root / "state"
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            cfg = _write_minimal_config(cfg_dir, repo, state)
            cfg.write_text(cfg.read_text() + body, encoding="utf-8")
            return load_app_config(cfg, require_repo_exists=False)

    def test_defaults_and_overrides(self) -> None:
        default = self._load("")
        self.assertEqual(default.budget.item_allowed_h, 12.0)
        self.assertEqual(default.budget.item_allowed_usd, 3.0)
        custom = self._load("[budget]\nitem_allowed_h = 6\nitem_allowed_usd = 2\n")
        self.assertEqual(custom.budget.item_allowed_h, 6.0)
        self.assertEqual(custom.budget.item_allowed_usd, 2.0)

    def test_invalid_values_are_refused(self) -> None:
        for body in (
            "[budget]\nitem_allowed_h = 0\n",
            "[budget]\nitem_allowed_usd = -1\n",
            "[budget]\nbogus = 1\n",
        ):
            with self.subTest(body=body):
                with self.assertRaises(ConfigError):
                    self._load(body)


class IntakeConfigTests(unittest.TestCase):
    def _load(self, body: str = ""):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = Path(self._td.name)
        repo = root / "repo"
        repo.mkdir()
        state = root / "state"
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        cfg = _write_minimal_config(cfg_dir, repo, state)
        if body:
            cfg.write_text(cfg.read_text() + body, encoding="utf-8")
        return load_app_config(cfg, require_repo_exists=False)

    def test_the_legacy_table_is_absent_by_default(self) -> None:
        self.assertIsNone(self._load().scheduler.legacy_intake)

    def test_parses_the_intake_table(self) -> None:
        policy = self._load(
            "[scheduler.intake]\n"
            "enabled = true\n"
            "per_tick = 3\n"
            "per_day = 9\n"
            'kinds = ["MODEL", "repin"]\n'
            "min_age_s = 60\n"
            "max_in_flight = 4\n"
        ).scheduler.legacy_intake
        self.assertTrue(policy.enabled)
        self.assertEqual((policy.per_tick, policy.per_day, policy.max_in_flight), (3, 9, 4))
        self.assertEqual(policy.kinds, ("model", "repin"))
        self.assertEqual(policy.min_age_s, 60.0)

    def test_merge_and_unknown_kinds_are_refused(self) -> None:
        for body in (
            '[scheduler.intake]\nkinds = ["merge_pr"]\n',
            '[scheduler.intake]\nkinds = ["bogus"]\n',
            "[scheduler.intake]\nbogus = 1\n",
            "[scheduler.intake]\nper_tick = 0\n",
        ):
            with self.subTest(body=body):
                with self.assertRaises(ConfigError):
                    self._load(body)


class StagePolicyStoreTests(unittest.TestCase):
    """The live store over code defaults; a malformed file keeps the last good pair."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.path = Path(self._td.name) / "stage-policies.json"
        self.events: list[tuple[str, str, dict]] = []
        self.store = StagePolicyStore(
            self.path, audit=lambda event, actor, payload: self.events.append((event, actor, payload))
        )

    def test_store_overrides_defaults_and_seeds_once(self) -> None:
        self.assertTrue(self.store.ensure_seed(actor="startup"))
        self.assertFalse(self.store.ensure_seed(actor="startup"))
        self.assertFalse(self.store.policies().intake_new.enabled)
        self.assertTrue(self.store.policies().intake_repin.enabled)
        report = self.store.write(
            {"intake_new": {"enabled": True, "per_tick": 2}}, actor="web-ui"
        )
        self.assertTrue(report["policies"]["intake_new"]["enabled"])
        self.assertEqual(report["policies"]["intake_new"]["per_tick"], 2)
        self.assertTrue(report["policies"]["intake_repin"]["enabled"])
        report = self.store.write({"intake_repin": {"enabled": False}}, actor="cli")
        self.assertTrue(report["policies"]["intake_new"]["enabled"])
        self.assertFalse(report["policies"]["intake_repin"]["enabled"])
        self.assertEqual(
            [event[0] for event in self.events].count("stage_policies.updated"), 3
        )
        self.assertEqual(self.events[-1][1], "cli")

    def test_malformed_store_keeps_the_last_good_policy_and_refuses_writes(self) -> None:
        self.store.ensure_seed()
        self.store.write({"intake_new": {"enabled": True}})
        self.path.write_text('{"intake_new": {"per_tick": 0}}', encoding="utf-8")
        self.assertIn("stage-policies.json", self.store.file_error() or "")
        self.assertTrue(self.store.policies().intake_new.enabled)
        with self.assertRaises(StagePolicyError):
            self.store.write({"intake_new": {"enabled": False}})

    def test_unknown_stage_and_key_are_refused(self) -> None:
        for document in (
            {"scout": {}},
            {"intake_new": {"bogus": 1}},
            {"intake_repin": {"per_tick": -1}},
        ):
            with self.subTest(document=document):
                with self.assertRaises(ValueError):
                    self.store.write(document)


class LegacyIntakeMigrationTests(unittest.TestCase):
    def test_split_by_kind_and_enabled_applies_only_to_selected_stages(self) -> None:
        legacy = IntakePolicy(
            enabled=True,
            min_interval_s=120.0,
            per_tick=3,
            per_day=9,
            max_in_flight=4,
            kinds=("model", "repin"),
            min_age_s=60.0,
        )
        migrated = split_legacy_intake(legacy, TrackPolicies())
        self.assertTrue(migrated.intake_new.enabled)
        self.assertEqual(migrated.intake_new.kinds, ("model",))
        self.assertEqual(
            (migrated.intake_new.per_tick, migrated.intake_new.per_day, migrated.intake_new.max_in_flight),
            (3, 9, 4),
        )
        self.assertTrue(migrated.intake_repin.enabled)
        self.assertEqual(migrated.intake_repin.limits.per_day, 9)
        self.assertEqual(migrated.intake_repin.min_interval_s, 120.0)
        # A table that never selected re-pins cannot switch that stage on.
        migrated = split_legacy_intake(
            IntakePolicy(enabled=False, kinds=("model",)),
            TrackPolicies(intake_repin=RepinPolicy(enabled=True)),
        )
        self.assertFalse(migrated.intake_new.enabled)
        self.assertTrue(migrated.intake_repin.enabled)

    def test_remove_section_is_line_surgery_with_a_backup(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "config.toml"
        path.write_text(
            "[server]\nport = 8420\n\n[scheduler.intake]\nenabled = true\n"
            "per_tick = 2\n\n[scheduler.repin]\nper_day = 5\n",
            encoding="utf-8",
        )
        self.assertTrue(remove_config_section(path, "scheduler.intake"))
        text = path.read_text()
        self.assertNotIn("scheduler.intake", text)
        self.assertIn("[server]\nport = 8420", text)
        self.assertIn("[scheduler.repin]\nper_day = 5", text)
        self.assertTrue((Path(td.name) / "config.toml.bak-stage-policies").exists())
        self.assertFalse(remove_config_section(path, "scheduler.intake"))


class RepinConfigTests(unittest.TestCase):
    """The re-pin ceilings are config, not constants; every value names its source."""

    def _load(self, body: str = "", env: dict[str, str] | None = None):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = Path(self._td.name)
        repo = root / "repo"
        repo.mkdir()
        state = root / "state"
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        cfg = _write_minimal_config(cfg_dir, repo, state)
        if body:
            cfg.write_text(cfg.read_text() + body, encoding="utf-8")
        # A host shell must never decide what these tests see.
        cleared = {name: "" for name in REPIN_LIMIT_ENV.values()}
        cleared.update(env or {})
        with mock.patch.dict(os.environ, cleared):
            return load_app_config(cfg, require_repo_exists=False)

    def test_defaults_are_unbounded_when_unset(self) -> None:
        limits = self._load().scheduler.repin
        self.assertEqual(
            (limits.per_tick, limits.per_day, limits.max_in_flight), (0, 0, 0)
        )
        for key in ("per_tick", "per_day", "max_in_flight"):
            self.assertEqual(limits.source(key), "default")
            self.assertIsNone(limits.effective()[key]["value"])
        self.assertTrue(limits.effective()["budget_driven"])

    def test_the_file_table_is_read(self) -> None:
        limits = self._load(
            "[scheduler.repin]\nper_tick = 2\nper_day = 6\nmax_in_flight = 3\n"
        ).scheduler.repin
        self.assertEqual(
            (limits.per_tick, limits.per_day, limits.max_in_flight), (2, 6, 3)
        )
        self.assertEqual(limits.source("per_day"), "file")
        self.assertEqual(
            limits.effective()["max_in_flight"], {"value": 3, "source": "file"}
        )

    def test_an_env_override_wins_over_the_file(self) -> None:
        limits = self._load(
            "[scheduler.repin]\nper_day = 6\nmax_in_flight = 3\n",
            env={
                "AUTOFACTORY_REPIN_PER_DAY": "9",
                "AUTOFACTORY_REPIN_PER_TICK": "2",
            },
        ).scheduler.repin
        self.assertEqual((limits.per_tick, limits.per_day), (2, 9))
        self.assertEqual(limits.source("per_tick"), "env")
        self.assertEqual(limits.source("per_day"), "env")
        self.assertEqual(limits.source("max_in_flight"), "file")

    def test_invalid_values_are_refused_loudly(self) -> None:
        for body in (
            "[scheduler.repin]\nper_tick = -1\n",
            "[scheduler.repin]\nper_day = -1\n",
            "[scheduler.repin]\nbogus = 1\n",
            "[scheduler.repin]\nper_tick = 5\nper_day = 2\n",
        ):
            with self.subTest(body=body):
                with self.assertRaises(ConfigError):
                    self._load(body)

    def test_zero_is_the_explicit_no_ceiling_sentinel(self) -> None:
        limits = self._load(
            "[scheduler.repin]\nper_tick = 0\nper_day = 6\nmax_in_flight = 0\n"
        ).scheduler.repin
        self.assertEqual((limits.per_tick, limits.per_day, limits.max_in_flight), (0, 6, 0))
        self.assertIsNone(limits.effective()["per_tick"]["value"])
        self.assertEqual(limits.effective()["per_day"], {"value": 6, "source": "file"})
        self.assertFalse(limits.effective()["budget_driven"])
        unbounded = self._load(env={"AUTOFACTORY_REPIN_PER_DAY": "0"}).scheduler.repin
        self.assertEqual((unbounded.per_day, unbounded.source("per_day")), (0, "env"))

    def test_invalid_env_values_are_refused_loudly(self) -> None:
        for env in (
            {"AUTOFACTORY_REPIN_PER_DAY": "zero"},
            {"AUTOFACTORY_REPIN_MAX_IN_FLIGHT": "-1"},
            {"AUTOFACTORY_REPIN_PER_TICK": "5", "AUTOFACTORY_REPIN_PER_DAY": "2"},
        ):
            with self.subTest(env=env):
                with self.assertRaises(ConfigError):
                    self._load(env=env)

    def test_an_override_does_not_leak_between_loads(self) -> None:
        overridden = self._load(
            env={"AUTOFACTORY_REPIN_PER_DAY": "9"}
        ).scheduler.repin
        self.assertEqual((overridden.per_day, overridden.source("per_day")), (9, "env"))
        plain = self._load().scheduler.repin
        self.assertEqual((plain.per_day, plain.source("per_day")), (0, "default"))


class RolesAndWatchConfigTests(unittest.TestCase):
    """Configured step records and the fail-closed watch decision bounds."""

    def _load(self, body: str = ""):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = Path(self._td.name)
        repo = root / "repo"
        repo.mkdir()
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        cfg = _write_minimal_config(cfg_dir, repo, root / "state")
        if body:
            cfg.write_text(cfg.read_text() + body, encoding="utf-8")
        return load_app_config(cfg, require_repo_exists=False)

    def test_a_fresh_install_writes_no_step_model_or_budget(self) -> None:
        omp = self._load().omp
        self.assertEqual(omp.configured_models, frozenset())
        self.assertEqual(omp.configured_budgets, frozenset())
        decisions = self._load().watch.decisions
        self.assertEqual(
            (decisions.timeout_s, decisions.budget_usd, decisions.pass_budget_usd),
            (900, 0.25, 1.00),
        )

    def test_a_written_step_model_or_budget_is_recorded(self) -> None:
        omp = self._load(
            '[omp.stages.fit]\nmax_cost_usd = 1.0\n'
            '[omp.stages.backlog]\nmodel = "@plan"\n'
        ).omp
        self.assertEqual(omp.configured_budgets, frozenset({"fit"}))
        self.assertEqual(omp.configured_models, frozenset({"backlog"}))

    def test_the_absence_grace_defaults_and_refuses_a_non_positive_value(self) -> None:
        self.assertEqual(self._load().watch.absence_grace_s, 900.0)
        self.assertEqual(
            self._load("[watch]\nabsence_grace_s = 60\n").watch.absence_grace_s, 60.0
        )
        with self.assertRaisesRegex(ConfigError, "watch.absence_grace_s"):
            self._load("[watch]\nabsence_grace_s = 0\n")

    def test_watch_timing_knobs_default_configurable_and_validated(self) -> None:
        watch = self._load().watch
        self.assertEqual((watch.finalize_grace_s, watch.heartbeat_fresh_s), (600.0, 180.0))
        overridden = self._load(
            "[watch]\nfinalize_grace_s = 42\nheartbeat_fresh_s = 24\n"
        ).watch
        self.assertEqual(
            (overridden.finalize_grace_s, overridden.heartbeat_fresh_s), (42.0, 24.0)
        )
        for key in ("finalize_grace_s", "heartbeat_fresh_s"):
            for bad in ("0", "-3", '"nope"'):
                with self.subTest(key=key, bad=bad):
                    with self.assertRaisesRegex(ConfigError, f"watch.{key}"):
                        self._load(f"[watch]\n{key} = {bad}\n")

    def test_a_misspelled_decision_key_refuses_start(self) -> None:
        with self.assertRaisesRegex(ConfigError, "watch.decisions"):
            self._load("[watch.decisions]\nturns = 5\n")

    def test_non_positive_bounds_name_the_offending_key(self) -> None:
        with self.assertRaisesRegex(ConfigError, "watch.decisions.budget_usd"):
            self._load("[watch.decisions]\nbudget_usd = 0.0\n")
        with self.assertRaisesRegex(ConfigError, "watch.decisions.pass_budget_usd"):
            self._load("[watch.decisions]\npass_budget_usd = 0.0\n")

    def test_the_pass_budget_cannot_be_below_one_decision(self) -> None:
        with self.assertRaisesRegex(ConfigError, "pass_budget_usd"):
            self._load(
                "[watch.decisions]\nbudget_usd = 0.50\npass_budget_usd = 0.25\n"
            )


class SelfDeployConfigTests(unittest.TestCase):
    """``[scheduler.self_deploy]`` ships on, bounded, and refuses unknown keys."""

    def _load(self, body: str = ""):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = Path(self._td.name)
        repo = root / "repo"
        repo.mkdir()
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        cfg = _write_minimal_config(cfg_dir, repo, root / "state")
        if body:
            cfg.write_text(cfg.read_text() + body, encoding="utf-8")
        return load_app_config(cfg, require_repo_exists=False)

    def test_ships_enabled_with_the_bounded_defaults(self) -> None:
        cfg = self._load().scheduler.self_deploy
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.interval_s, 300.0)
        self.assertEqual(cfg.retry_after_s, 900.0)
        self.assertEqual(cfg.max_attempts_per_head, 3)
        self.assertEqual(cfg.deploy_script, "bin/autofactory-deploy")

    def test_parses_the_table(self) -> None:
        cfg = self._load(
            "[scheduler.self_deploy]\n"
            "enabled = false\n"
            "interval_s = 120\n"
            "retry_after_s = 60\n"
            "max_attempts_per_head = 5\n"
            'deploy_script = "/opt/bin/autofactory-deploy"\n'
        ).scheduler.self_deploy
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.interval_s, 120.0)
        self.assertEqual(cfg.retry_after_s, 60.0)
        self.assertEqual(cfg.max_attempts_per_head, 5)
        self.assertEqual(cfg.deploy_script, "/opt/bin/autofactory-deploy")

    def test_an_unknown_key_refuses_with_its_name(self) -> None:
        with self.assertRaisesRegex(
            ConfigError, r"unknown key.*scheduler\.self_deploy: bogus"
        ):
            self._load("[scheduler.self_deploy]\nbogus = 1\n")

    def test_bounds_name_the_offending_key(self) -> None:
        for body in (
            "[scheduler.self_deploy]\ninterval_s = 59\n",
            "[scheduler.self_deploy]\nretry_after_s = -1\n",
            "[scheduler.self_deploy]\nmax_attempts_per_head = 0\n",
            '[scheduler.self_deploy]\ndeploy_script = ""\n',
        ):
            with self.subTest(body=body):
                with self.assertRaisesRegex(ConfigError, "scheduler.self_deploy"):
                    self._load(body)


if __name__ == "__main__":
    unittest.main()

class SchedulerScheduleLayerTests(unittest.TestCase):
    """Seed -> config.toml [scheduler.tasks] -> schedules.toml, per key."""

    def _load(self, scheduler_toml: str = "", schedules_toml: str | None = None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        repo = root / "repo"
        repo.mkdir()
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        path = _write_minimal_config(cfg_dir, repo, root / "state")
        path.write_text(path.read_text() + scheduler_toml, encoding="utf-8")
        if schedules_toml is not None:
            (cfg_dir / "schedules.toml").write_text(schedules_toml, encoding="utf-8")
        return load_app_config(path)

    def test_defaults_zone_and_no_task_overrides(self) -> None:
        app = self._load()
        self.assertEqual(app.scheduler.time_zone, "America/Detroit")
        self.assertEqual(app.scheduler.tasks, {})

    def test_schedules_toml_overrides_config_per_key(self) -> None:
        app = self._load(
            "[scheduler.tasks.discovery]\nenabled = false\ninterval_s = 7200\n",
            '[discovery]\nat_hour = "02:30"\n',
        )
        schedule = app.scheduler.tasks["discovery"]
        self.assertFalse(schedule.enabled)
        self.assertEqual(schedule.at_hour, "02:30")
        self.assertIsNone(schedule.interval_s)

    def test_unknown_zone_and_task_and_malformed_hour_are_refused(self) -> None:
        with self.assertRaises(ConfigError):
            self._load('[scheduler]\ntime_zone = "Mars/Olympus"\n')
        with self.assertRaises(ConfigError):
            self._load("[scheduler.tasks.not-a-task]\nenabled = true\n")
        with self.assertRaises(ConfigError):
            self._load('[scheduler.tasks.discovery]\nat_hour = "2:30"\n')
        with self.assertRaises(ConfigError):
            self._load(
                "[scheduler.tasks.discovery]\ninterval_s = 3600\nat_hour = \"02:30\"\n"
            )
        with self.assertRaises(ConfigError):
            self._load("", '[discovery]\ninterval_s = 60\nat_hour = "02:30"\n')


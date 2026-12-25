"""Focused guards for plugins/flare_glp_runtime.py.

Stdlib-only, like the rest of tests/ (AGENTS.md). The plugin's sparkrun imports
are stubbed when no sparkrun install is importable; a real install uses the real
base classes. Tests cover structured validation, plain Flare flag parity,
rank-0/worker GLP argv, env-template/API-key plumbing, and executable supervisor
syntax.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = REPO_ROOT / "plugins" / "flare_glp_runtime.py"

try:  # a sparkrun install may or may not be present; both must work
    import sparkrun.runtimes.base  # noqa: F401
    import sparkrun.orchestration.executors.docker  # noqa: F401

    STUBBED = False
except ImportError:
    STUBBED = True


def _stub_sparkrun() -> None:
    def module(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        return mod

    class RuntimePlugin:
        runtime_name = ""
        requires_capability = frozenset()
        readiness_styles = ()
        readiness_health_path = None

        def __init__(self):
            self.executor = None

        def validate_recipe(self, recipe):
            return []

        def recipe_error(self, message):
            return message

        def native_apis(self, recipe):
            return ["chat_completions"]

        def default_executor_config(self):
            return {}

    class DockerExecutor:
        executor_name = "docker"

        @staticmethod
        def container_name(cluster_id, role="head"):
            return f"{cluster_id}_{role}"

        @staticmethod
        def node_container_name(cluster_id, rank):
            return f"{cluster_id}_node_{rank}"

    sparkrun = module("sparkrun")
    plugins = module("sparkrun.plugins")
    runtime_base = module("sparkrun.runtimes.base")
    runtimes = module("sparkrun.runtimes")
    orchestration = module("sparkrun.orchestration")
    executors = module("sparkrun.orchestration.executors")
    docker = module("sparkrun.orchestration.executors.docker")
    plugins.RuntimePlugin = RuntimePlugin
    runtime_base.RuntimePlugin = RuntimePlugin
    docker.DockerExecutor = DockerExecutor
    sparkrun.plugins = plugins
    sparkrun.runtimes = runtimes
    sparkrun.orchestration = orchestration
    runtimes.base = runtime_base
    orchestration.executors = executors
    executors.docker = docker


if STUBBED:
    _stub_sparkrun()


def _load_plugin():
    spec = importlib.util.spec_from_file_location("flare_glp_runtime", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["flare_glp_runtime"] = module
    spec.loader.exec_module(module)
    return module


PLUGIN = _load_plugin()

PRIMARY = "deepseek-ai/DeepSeek-V4.1-Flash-1214"
STEERED = "deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless"
PUBLISHED_CORE = "littlecedar/DeepSeek-V4.1-Flash-1214-FLARE-Weightless"
PUBLISHED_CORE_REVISION = "ff36ca70ba088f733c220940948d35fece1ad077"
GLP_REPO = "msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40"
GLP_REVISION = "6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2"
PUBLISHER_NAMESPACE = "littlecedar"
PUBLISHER_FINGERPRINT = "1c3f711f02d5e673e593d2f6e4d4f5b357c746bd6f94706aaab54236b38f49f4"
PUBLISHER_PUBLIC_KEY = "cb58b9353ad2436a743ac5482354b2585e99d0823725a84abbdf4034ce7977ce"
PUBLISHER_NAME = "Little Cedar Group"
PUBLISHED_SOURCE = {
    "repository": PUBLISHED_CORE,
    "revision": PUBLISHED_CORE_REVISION,
    "publisher_namespace": PUBLISHER_NAMESPACE,
    "publisher_public_key": PUBLISHER_PUBLIC_KEY,
    "publisher_name": PUBLISHER_NAME,
}
PUBLISHED_PACKAGE = (
    f"/cache/huggingface/hub/models--{PUBLISHED_CORE.replace('/', '--')}"
    f"/flare-glp-materialized/{PUBLISHED_CORE_REVISION}/model.safetensors"
)
CORE = "/cache/runtime/flare/core/model.safetensors"


class FakeClusterConfig:
    resolved_model_path = None


class FakeRecipe:
    def __init__(
        self,
        *,
        defaults=None,
        env=None,
        model=PRIMARY,
        model_revision="1589ebaad349c28fa53ee02584ff0b48c1728522",
        container="ghcr.io/littlecedar/littlecedar-flare@sha256:1033d89248db827d9e26fe76e321de0ea13e80751902eb3353e28b9ebec9b2ca",
        command=None,
        builder="",
        min_nodes=1,
        mode=None,
        executor=None,
        metadata=None,
        plugin_items=None,
        runtime="flare-glp",
    ):
        self.model = model
        self.model_revision = model_revision
        self.container = container
        self.command = command
        self.builder = builder
        self.builder_config = {}
        self.min_nodes = min_nodes
        self.mode = mode
        self.executor = executor
        self.env = env or {}
        self.defaults = dict(defaults or {})
        self.metadata = metadata or {}
        self.plugin_items = dict(plugin_items or {})
        self.runtime = runtime
        self.runtime_config = {}
        self.cluster_config = FakeClusterConfig()

    def plugin_item(self, key, default=None):
        return self.plugin_items.get(key, default)
        if self.mode is None:
            self.mode = "cluster" if int(self.defaults.get("tensor_parallel", 1)) > 1 else "solo"

    def build_config_chain(self, overrides=None):
        chain = dict(self.defaults)
        chain.setdefault("model", self.model)
        chain.setdefault("model_revision", self.model_revision)
        chain.update(overrides or {})
        return chain

    def plugin_item(self, name):
        return None


def glp_defaults(**extra):
    defaults = {
        "tensor_parallel": 4,
        "port": 8000,
        "host": "0.0.0.0",
        "internal_host": "127.0.0.1",
        "internal_port": 18000,
        "rendezvous_port": 29800,
        "package_path": CORE,
        "offline": True,
        "prestaged": True,
        "roce_switch_only": True,
        "no_advertise": True,
        "embedding_table_storage": "disk",
        "embedding_table_cache_size": "1GiB",
        "embedding_table_resident_scales": True,
        "embedding_table_workers": 1,
        "max_num_seqs": 10,
        "served_model_name": PRIMARY,
        "steered_model_name": STEERED,
        "steered_alpha": 1.0,
        "steering_param": "steering_scale",
        "allow_alpha_override": True,
        "max_body_bytes": 134217728,
        "proxy_startup_timeout": "180s",
        "trust_store": "/cache/runtime/flare/trust/trust.toml",
        "publisher_keys": "/cache/runtime/flare/trust/publisher.json",
    }
    defaults.update(extra)
    return defaults


def plain_defaults(**extra):
    defaults = {
        "tensor_parallel": 1,
        "port": 8000,
        "max_num_seqs": 2,
        "package_filename": "prepared/tp1.safetensors",
        "offline": True,
    }
    defaults.update(extra)
    return defaults


def parsed_supervisor(command):
    tokens = shlex.split(command)
    marker = tokens.index("flare-glp-supervisor")
    role = tokens[marker + 1]
    count = int(tokens[marker + 2])
    start = marker + 3
    return tokens, role, tokens[start : start + count], tokens[start + count :]


def flag_value(argv, flag):
    idx = argv.index(flag)
    return argv[idx + 1]


class RuntimeDeclarationTests(unittest.TestCase):
    def test_runtime_contract(self):
        runtime = PLUGIN.FlareGlpRuntime()
        self.assertEqual(runtime.runtime_name, "flare-glp")
        self.assertEqual(runtime.get_family(), "vllm")
        self.assertEqual(runtime.default_executor(), "flare-glp-docker")
        self.assertEqual(runtime.readiness_styles, ("openai-chat-stream-v1",))
        self.assertEqual(runtime.readiness_health_path, "/health")
        keys = runtime.known_config_keys()
        for key in (
            "deployment",
            "tensor_parallel",
            "steered_model_name",
            "steered_alpha",
            "package_path",
            "offline",
            "prestaged",
            "internal_port",
            "max_model_len",
            "request_log",
            "no_log_path",
        ):
            self.assertIn(key, keys)

    def test_plugin_api_literal_and_executor_name(self):
        self.assertEqual(PLUGIN.SPARKRUN_PLUGIN_API_VERSION, 1)
        self.assertEqual(PLUGIN.FlareGlpDockerExecutor.executor_name, "flare-glp-docker")
        self.assertIn('labels.get("sparkrun.runtime") != "flare-glp"', PLUGIN._SHUTDOWN_SCRIPT)
        self.assertIn("/tmp/sparkrun_serve.pid", PLUGIN._SHUTDOWN_SCRIPT)


class PlainFlareParityTests(unittest.TestCase):
    def test_plain_command_keeps_structured_flare_flags(self):
        recipe = FakeRecipe(
            model="/srv/packages/example",
            model_revision=None,
            defaults=plain_defaults(
                trust_store="/srv/flare/trust/trust.toml",
                publisher_keys=["/srv/flare/trust/publisher.json"],
                roce_switch_only=False,
            ),
        )
        command = PLUGIN.FlareGlpRuntime().generate_command(recipe, {}, False)
        argv = shlex.split(command)
        self.assertEqual(argv[:4], ["exec", "flare", "run", "/srv/packages/example/prepared/tp1.safetensors"])
        self.assertEqual(flag_value(argv, "--gpus"), "0")
        self.assertEqual(flag_value(argv, "--port"), "8000")
        self.assertEqual(flag_value(argv, "--max-concurrency"), "2")
        self.assertIn("--offline", argv)
        self.assertEqual(flag_value(argv, "--trust-store"), "/srv/flare/trust/trust.toml")
        self.assertEqual(flag_value(argv, "--publisher-keys"), "/srv/flare/trust/publisher.json")
        self.assertEqual(flag_value(argv, "--core-cache"), "/cache/runtime/flare/cores")
        self.assertEqual(argv.count("--core-cache"), 1)
        self.assertNotIn("flare-glp-proxy", command)
        self.assertNotIn("--steered-model", command)

    def test_plain_worker_skips_head_only_flags(self):
        recipe = FakeRecipe(
            model="/srv/packages/example",
            model_revision=None,
            defaults=plain_defaults(tensor_parallel=2, mode="cluster", max_num_seqs=2),
            mode="cluster",
        )
        argv = shlex.split(PLUGIN.FlareGlpRuntime().generate_node_command(recipe, {}, "192.0.2.1", 2, 1, init_port=25000))
        self.assertEqual(flag_value(argv, "--rank"), "1")
        self.assertEqual(flag_value(argv, "--rendezvous"), "192.0.2.1:25000")
        self.assertEqual(flag_value(argv, "--gpus"), "0")
        self.assertEqual(flag_value(argv, "--core-cache"), "/cache/runtime/flare/cores")
        self.assertEqual(argv.count("--core-cache"), 1)
        for head_only in ("--host", "--port", "--served-model-name", "--no-advertise"):
            self.assertNotIn(head_only, argv)

    def test_plain_rejects_recipe_command_template(self):
        recipe = FakeRecipe(
            model="/srv/packages/example",
            model_revision=None,
            defaults=plain_defaults(),
            command="bash /workspace/launch.sh",
        )
        with self.assertRaisesRegex(ValueError, "command templates are not supported"):
            PLUGIN.FlareGlpRuntime()._validated_config(recipe)

    def test_plain_rejects_model_revision_without_package_path(self):
        recipe = FakeRecipe(
            model="/srv/packages/example",
            model_revision="abc",
            defaults=plain_defaults(),
        )
        with self.assertRaisesRegex(ValueError, "model_revision is not used"):
            PLUGIN.FlareGlpRuntime()._validated_config(recipe)


class GlpCommandTests(unittest.TestCase):
    def setUp(self):
        self.runtime = PLUGIN.FlareGlpRuntime()

    def test_head_command_has_loopback_flare_and_proxy_contract(self):
        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        _, role, flare, proxy = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        )
        self.assertEqual(role, "head")
        self.assertEqual(flare[:4], ["flare", "run", CORE, "--gpus"])
        self.assertEqual(flag_value(flare, "--gpus"), "0")
        self.assertEqual(flag_value(flare, "--rank"), "0")
        self.assertEqual(flag_value(flare, "--rendezvous"), "192.0.2.1:29800")
        self.assertEqual(flag_value(flare, "--host"), "127.0.0.1")
        self.assertEqual(flag_value(flare, "--port"), "18000")
        self.assertEqual(flag_value(flare, "--served-model-name"), PRIMARY)
        self.assertEqual(flag_value(flare, "--max-concurrency"), "10")
        self.assertEqual(flag_value(flare, "--embedding-table-storage"), "disk")
        self.assertEqual(flag_value(flare, "--embedding-table-cache-size"), "1GiB")
        self.assertIn("--embedding-table-resident-scales", flare)
        self.assertEqual(flag_value(flare, "--embedding-table-workers"), "1")
        self.assertEqual(flag_value(flare, "--trust-store"), "/cache/runtime/flare/trust/trust.toml")
        self.assertEqual(flag_value(flare, "--publisher-keys"), "/cache/runtime/flare/trust/publisher.json")
        self.assertEqual(flag_value(flare, "--core-cache"), "/cache/runtime/flare/cores")
        self.assertEqual(flare.count("--core-cache"), 1)
        for flag in ("--no-advertise", "--offline", "--prestaged", "--roce-switch-only"):
            self.assertIn(flag, flare)

        self.assertEqual(proxy[0], "flare-glp-proxy")
        self.assertEqual(flag_value(proxy, "--listen"), "0.0.0.0:8000")
        self.assertEqual(flag_value(proxy, "--upstream"), "http://127.0.0.1:18000")
        self.assertEqual(flag_value(proxy, "--primary-model"), PRIMARY)
        self.assertEqual(flag_value(proxy, "--steered-model"), STEERED)
        self.assertEqual(flag_value(proxy, "--param-name"), "steering_scale")
        self.assertEqual(flag_value(proxy, "--steered-alpha"), "1.0")
        self.assertEqual(flag_value(proxy, "--allow-alpha-override"), "true")
        self.assertEqual(flag_value(proxy, "--max-body-bytes"), "134217728")
        self.assertEqual(flag_value(proxy, "--startup-timeout"), "180s")

    def test_proxy_startup_timeout_default_is_180s(self):
        defaults = glp_defaults()
        defaults.pop("proxy_startup_timeout")
        recipe = FakeRecipe(defaults=defaults, mode="cluster")
        _, _, _, proxy = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        )
        self.assertEqual(flag_value(proxy, "--startup-timeout"), "180s")

    def test_deployment_and_tensor_parallel_flags_are_forwarded_on_all_ranks(self):
        recipe = FakeRecipe(
            defaults=glp_defaults(tensor_parallel=2, deployment="gb10-tp2"),
            mode="cluster",
        )
        for rank in (0, 1):
            _, role, flare, _ = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 2, rank)
            )
            self.assertEqual(role, "head" if rank == 0 else "worker")
            self.assertEqual(flag_value(flare, "--deployment"), "gb10-tp2")
            self.assertEqual(flag_value(flare, "--tensor-parallel"), "2")

    def test_deployment_and_tensor_parallel_validate_structured_values(self):
        with self.assertRaisesRegex(ValueError, "deployment must be a nonempty single-line string"):
            self.runtime._validated_config(
                FakeRecipe(defaults=glp_defaults(deployment=""), mode="cluster")
            )
        with self.assertRaisesRegex(ValueError, "tensor_parallel must be an integer >= 1"):
            self.runtime._validated_config(
                FakeRecipe(defaults=glp_defaults(tensor_parallel=0), mode="cluster")
            )

    def test_worker_command_has_rank_and_no_proxy(self):
        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        _, role, flare, proxy = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 2)
        )
        self.assertEqual(role, "worker")
        self.assertEqual(proxy, [])
        self.assertEqual(flag_value(flare, "--rank"), "2")
        self.assertEqual(flag_value(flare, "--rendezvous"), "192.0.2.1:29800")
        self.assertEqual(flag_value(flare, "--core-cache"), "/cache/runtime/flare/cores")
        self.assertEqual(flare.count("--core-cache"), 1)
        for flag in ("--offline", "--prestaged", "--roce-switch-only", "--embedding-table-storage"):
            self.assertIn(flag, flare)
        for head_only in ("--host", "--port", "--served-model-name", "--no-advertise", "--api-key-file"):
            self.assertNotIn(head_only, flare)

    def test_core_cache_override_replaces_default_without_duplicates(self):
        recipe = FakeRecipe(defaults=glp_defaults(core_cache="/mnt/flare-cores"), mode="cluster")
        for rank in (0, 1):
            _, _, flare, _ = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, rank)
            )
            self.assertEqual(flag_value(flare, "--core-cache"), "/mnt/flare-cores")
            self.assertEqual(flare.count("--core-cache"), 1)
        plain = FakeRecipe(
            model="/srv/packages/example",
            model_revision=None,
            defaults=plain_defaults(core_cache="/mnt/flare-cores"),
        )
        argv = shlex.split(self.runtime.generate_command(plain, {}, False))
        self.assertEqual(flag_value(argv, "--core-cache"), "/mnt/flare-cores")
        self.assertEqual(argv.count("--core-cache"), 1)

    def test_solo_glp_starts_head_without_rank(self):
        recipe = FakeRecipe(defaults=glp_defaults(tensor_parallel=1, roce_switch_only=False), mode="solo")
        _, role, flare, proxy = parsed_supervisor(self.runtime.generate_command(recipe, {}, False, num_nodes=1))
        self.assertEqual(role, "head")
        self.assertNotIn("--rank", flare)
        self.assertNotIn("--rendezvous", flare)
        self.assertEqual(proxy[0], "flare-glp-proxy")

    def test_env_auth_selects_shared_api_key_file(self):
        recipe = FakeRecipe(defaults=glp_defaults(), env={"FLARE_AUTH": "1"}, mode="cluster")
        _, _, flare, proxy = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        )
        self.assertEqual(flag_value(flare, "--api-key-file"), "/cache/runtime/flare/run/api-key")
        self.assertEqual(flag_value(proxy, "--api-key-file"), "/cache/runtime/flare/run/api-key")

        _, _, worker_flare, _ = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 1)
        )
        self.assertNotIn("--api-key-file", worker_flare)

    def test_disk_storage_renders_flag_and_cache_budget(self):
        recipe = FakeRecipe(
            defaults=glp_defaults(embedding_table_storage="disk", embedding_table_cache_size="8GiB"),
            mode="cluster",
        )
        _, _, flare, _ = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        )
        self.assertEqual(flag_value(flare, "--embedding-table-storage"), "disk")
        self.assertEqual(flag_value(flare, "--embedding-table-cache-size"), "8GiB")
        self.assertIn("--embedding-table-resident-scales", flare)
        self.assertEqual(flag_value(flare, "--embedding-table-workers"), "1")

    def test_embedding_table_cache_size_accepts_one_gib_steps(self):
        for value in ("0", "1GiB", "2GiB", "3GiB", "4GiB", "5GiB", "6GiB", "7GiB",
                      "8GiB", "9GiB", "10GiB", "11GiB", "12GiB", "13GiB", "14GiB",
                      "15GiB", "16GiB"):
            recipe = FakeRecipe(
                defaults=glp_defaults(embedding_table_storage="disk",
                                      embedding_table_cache_size=value),
                mode="cluster",
            )
            _, _, flare, _ = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
            )
            self.assertEqual(flag_value(flare, "--embedding-table-cache-size"), value)

    def test_override_precedence_applies_to_storage_argv(self):
        recipe = FakeRecipe(
            defaults=glp_defaults(
                embedding_table_storage="ram",
                embedding_table_cache_size="0",
                embedding_table_resident_scales=False,
                embedding_table_workers=None,
            ),
            mode="cluster",
        )
        overrides = {
            "embedding_table_storage": "disk",
            "embedding_table_cache_size": "8GiB",
            "embedding_table_resident_scales": True,
            "embedding_table_workers": 1,
        }
        _, _, flare, _ = parsed_supervisor(
            self.runtime.generate_node_command(recipe, overrides, "192.0.2.1", 4, 0)
        )
        self.assertEqual(flag_value(flare, "--embedding-table-storage"), "disk")
        self.assertEqual(flag_value(flare, "--embedding-table-cache-size"), "8GiB")
        _, _, default_flare, _ = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        )
        self.assertEqual(flag_value(default_flare, "--embedding-table-storage"), "ram")
        self.assertEqual(flag_value(default_flare, "--embedding-table-cache-size"), "0")

    def test_override_alpha_and_custom_proxy_settings(self):
        recipe = FakeRecipe(
            defaults=glp_defaults(
                steered_alpha=1.5,
                allow_alpha_override=False,
                max_body_bytes=1024,
                proxy_startup_timeout="30s",
                steering_param="custom_scale",
            ),
            mode="cluster",
        )
        _, _, _, proxy = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        )
        self.assertEqual(flag_value(proxy, "--steered-alpha"), "1.5")
        self.assertEqual(flag_value(proxy, "--allow-alpha-override"), "false")
        self.assertEqual(flag_value(proxy, "--max-body-bytes"), "1024")
        self.assertEqual(flag_value(proxy, "--startup-timeout"), "30s")
        self.assertEqual(flag_value(proxy, "--param-name"), "custom_scale")


class RequestLogProxyFlagTests(unittest.TestCase):
    def setUp(self):
        self.runtime = PLUGIN.FlareGlpRuntime()

    def test_request_log_default_true_and_false_opt_out(self):
        with mock.patch.object(PLUGIN, "_sparkrun_proxy_trusted_ips", return_value=[]):
            recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
            _, _, glp = self.runtime._validated_config(recipe)
            self.assertTrue(glp["request_log"])
            _, _, _, proxy = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
            )
            self.assertNotIn("--no-request-log", proxy)
            self.assertNotIn("--trusted-proxies", proxy)

            explicit = FakeRecipe(defaults=glp_defaults(request_log=True), mode="cluster")
            _, _, _, proxy = parsed_supervisor(
                self.runtime.generate_node_command(explicit, {}, "192.0.2.1", 4, 0)
            )
            self.assertNotIn("--no-request-log", proxy)

            disabled = FakeRecipe(defaults=glp_defaults(request_log=False), mode="cluster")
            _, _, glp = self.runtime._validated_config(disabled)
            self.assertFalse(glp["request_log"])
            _, _, _, proxy = parsed_supervisor(
                self.runtime.generate_node_command(disabled, {}, "192.0.2.1", 4, 0)
            )
            self.assertIn("--no-request-log", proxy)

        for bad in ("false", 0, 1, []):
            recipe = FakeRecipe(defaults=glp_defaults(request_log=bad), mode="cluster")
            with self.assertRaisesRegex(ValueError, "request_log must be a boolean"):
                self.runtime._validated_config(recipe)
        defaults = glp_defaults(request_log=False)
        defaults.pop("steered_model_name")
        with self.assertRaisesRegex(ValueError, "steered_model_name is required"):
            self.runtime._validated_config(FakeRecipe(defaults=defaults, mode="cluster"))

    def test_no_log_path_default_and_custom_rendering(self):
        with mock.patch.object(PLUGIN, "_sparkrun_proxy_trusted_ips", return_value=[]):
            recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
            _, _, glp = self.runtime._validated_config(recipe)
            self.assertEqual(glp["no_log_path"], ["/metrics", "/health", "/v1/models"])
            _, _, _, proxy = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
            )
            self.assertEqual(
                [proxy[index + 1] for index, value in enumerate(proxy) if value == "--no-log-path"],
                ["/metrics", "/health", "/v1/models"],
            )

            custom = FakeRecipe(
                defaults=glp_defaults(no_log_path=["/internal/status", "/v1/models"]),
                mode="cluster",
            )
            _, _, glp = self.runtime._validated_config(custom)
            self.assertEqual(glp["no_log_path"], ["/internal/status", "/v1/models"])
            _, _, _, proxy = parsed_supervisor(
                self.runtime.generate_node_command(custom, {}, "192.0.2.1", 4, 0)
            )
            self.assertEqual(
                [proxy[index + 1] for index, value in enumerate(proxy) if value == "--no-log-path"],
                ["/internal/status", "/v1/models"],
            )

        for bad in ({"path": "/metrics"}, [None], [""]):
            with self.assertRaises(ValueError):
                self.runtime._validated_config(
                    FakeRecipe(defaults=glp_defaults(no_log_path=bad), mode="cluster")
                )

    def test_trusted_proxies_auto_detected_only_when_proxy_runs(self):
        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        hosts = ["192.0.2.31", "192.0.2.32", "192.0.2.33", "192.0.2.34"]
        with (
            mock.patch.object(PLUGIN, "_sparkrun_proxy_running", return_value=True),
            mock.patch.object(PLUGIN, "_local_ip_for", return_value="192.0.2.10") as local_ip,
        ):
            _, _, _, proxy = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0, hosts=hosts)
            )
            self.assertEqual(flag_value(proxy, "--trusted-proxies"), "192.0.2.10")
            local_ip.assert_called_with("192.0.2.31")

            local_ip.reset_mock()
            _, _, _, worker_proxy = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 1, hosts=hosts)
            )
            self.assertEqual(worker_proxy, [])
            local_ip.assert_not_called()

            local_ip.reset_mock()
            _, _, _, head_ip_proxy = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
            )
            self.assertEqual(flag_value(head_ip_proxy, "--trusted-proxies"), "192.0.2.10")
            local_ip.assert_called_with("192.0.2.1")

            runtime = PLUGIN.FlareGlpRuntime()
            solo_recipe = FakeRecipe(
                defaults=glp_defaults(tensor_parallel=1, roce_switch_only=False),
                mode="solo",
            )
            runtime.prepare(solo_recipe, ["192.0.2.40"])
            local_ip.reset_mock()
            _, _, _, solo_proxy = parsed_supervisor(runtime.generate_command(solo_recipe, {}, False))
            self.assertEqual(flag_value(solo_proxy, "--trusted-proxies"), "192.0.2.10")
            local_ip.assert_called_with("192.0.2.40")

        with mock.patch.object(PLUGIN, "_sparkrun_proxy_running", return_value=False):
            _, _, _, proxy = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
            )
            self.assertNotIn("--trusted-proxies", proxy)
            self.assertEqual(PLUGIN._sparkrun_proxy_trusted_ips("192.0.2.31"), [])

    def test_trusted_proxies_fallback_to_local_ips_and_warning(self):
        with (
            mock.patch.object(PLUGIN, "_sparkrun_proxy_running", return_value=True),
            mock.patch.object(PLUGIN, "_local_ip_for", return_value=None),
            mock.patch.object(PLUGIN, "_get_local_ips", return_value=["192.0.2.10", "192.0.2.11"]),
        ):
            self.assertEqual(
                PLUGIN._sparkrun_proxy_trusted_ips("192.0.2.31"),
                ["192.0.2.10", "192.0.2.11"],
            )
            self.assertEqual(PLUGIN._sparkrun_proxy_trusted_ips(None), ["192.0.2.10", "192.0.2.11"])
        with (
            mock.patch.object(PLUGIN, "_sparkrun_proxy_running", return_value=True),
            mock.patch.object(PLUGIN, "_local_ip_for", return_value=None),
            mock.patch.object(PLUGIN, "_get_local_ips", return_value=[]),
        ):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(PLUGIN._sparkrun_proxy_trusted_ips(None), [])
            self.assertIn("omitting --trusted-proxies", stderr.getvalue())
        self.assertEqual(PLUGIN._normalize_ip("::ffff:192.0.2.10"), "192.0.2.10")
        self.assertEqual(PLUGIN._normalize_ip("fe80::1%eth0"), "fe80::1")
        self.assertIsNone(PLUGIN._normalize_ip("not-an-ip"))

    def test_proxy_state_fallback_checks_profile_pid_and_identity(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(PLUGIN._proxy_state_running(td, "sparkrun"))
            state_dir = Path(td) / "proxy"
            state_dir.mkdir()
            state = state_dir / "state.yaml"
            state.write_text("pid: 999999999\ndistribution: sparkrun\n", encoding="utf-8")
            self.assertFalse(PLUGIN._proxy_state_running(td, "sparkrun"))
            state.write_text(f"pid: {os.getpid()}\ndistribution: other-app\n", encoding="utf-8")
            self.assertFalse(PLUGIN._proxy_state_running(td, "sparkrun"))
            state.write_text(f"pid: {os.getpid()}\ndistribution: sparkrun\n", encoding="utf-8")
            self.assertTrue(PLUGIN._proxy_state_running(td, "sparkrun"))
            state.write_text(
                f"pid: {os.getpid()}\ndistribution: sparkrun\nprocess:\n  pid: {os.getpid() + 1}\n",
                encoding="utf-8",
            )
            self.assertFalse(PLUGIN._proxy_state_running(td, "sparkrun"))
            if Path(f"/proc/{os.getpid()}/stat").exists():
                fields = Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()
                state.write_text(
                    f"pid: {os.getpid()}\ndistribution: sparkrun\nprocess:\n"
                    f"  pid: {os.getpid()}\n  created: 1\n  boot: {Path('/proc/sys/kernel/random/boot_id').read_text().strip()}\n",
                    encoding="utf-8",
                )
                self.assertFalse(PLUGIN._proxy_state_running(td, "sparkrun"))
                state.write_text(
                    f"pid: {os.getpid()}\ndistribution: sparkrun\nprocess:\n"
                    f"  pid: {os.getpid()}\n  created: {fields[19]}\n  boot: {Path('/proc/sys/kernel/random/boot_id').read_text().strip()}\n",
                    encoding="utf-8",
                )
                self.assertTrue(PLUGIN._proxy_state_running(td, "sparkrun"))

    def test_sparkrun_proxy_running_uses_supervisor_then_state_fallback(self):
        with mock.patch.object(PLUGIN, "_gateway_supervisor_running", return_value=True) as supervisor:
            self.assertTrue(PLUGIN._sparkrun_proxy_running())
            supervisor.assert_called_once_with()
        with (
            mock.patch.object(PLUGIN, "_gateway_supervisor_running", side_effect=RuntimeError("no plugin")),
            mock.patch.object(PLUGIN, "_resolve_proxy_cache_dir", return_value=Path("/tmp/nonexistent-sparkrun")),
            mock.patch.object(PLUGIN, "_proxy_state_running", return_value=True) as state,
        ):
            self.assertTrue(PLUGIN._sparkrun_proxy_running())
            state.assert_called_once()
        with (
            mock.patch.object(PLUGIN, "_gateway_supervisor_running", side_effect=RuntimeError("no plugin")),
            mock.patch.object(PLUGIN, "_resolve_proxy_cache_dir", side_effect=RuntimeError("no cache")),
        ):
            self.assertFalse(PLUGIN._sparkrun_proxy_running())


class UnifiedFlagContractTests(unittest.TestCase):
    def setUp(self):
        self.runtime = PLUGIN.FlareGlpRuntime()

    def test_allow_origin_is_head_only_repeated_and_validated(self):
        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        command = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        _, _, flare, _ = parsed_supervisor(command)
        self.assertNotIn("--allow-origin", flare)

        defaults = glp_defaults(allow_origin=["http://localhost:3000", "https://ui.example"])
        recipe = FakeRecipe(defaults=defaults, mode="cluster")
        values = self.runtime._validated_config(recipe)[1]
        self.assertEqual(values["allow_origin"], ["http://localhost:3000", "https://ui.example"])
        head = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        _, _, flare, _ = parsed_supervisor(head)
        self.assertEqual(
            [flare[index + 1] for index, value in enumerate(flare) if value == "--allow-origin"],
            ["http://localhost:3000", "https://ui.example"],
        )
        worker = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 1)
        _, _, flare, _ = parsed_supervisor(worker)
        self.assertNotIn("--allow-origin", flare)

        single = FakeRecipe(defaults=glp_defaults(allow_origin="https://ui.example"), mode="cluster")
        self.assertEqual(self.runtime._validated_config(single)[1]["allow_origin"], ["https://ui.example"])

        for bad in (["*"], ["null"], ["http://localhost:3000/app"], ["http://user@host"], [None], 123):
            with self.assertRaises(ValueError):
                self.runtime._validated_config(
                    FakeRecipe(defaults=glp_defaults(allow_origin=bad), mode="cluster")
                )

    def test_interactive_scheduler_policy_and_retired_flags(self):
        recipe = FakeRecipe(defaults=glp_defaults(scheduler_policy="interactive"), mode="cluster")
        values = self.runtime._validated_config(recipe)[1]
        self.assertEqual(values["scheduler_policy"], "interactive")
        head = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        _, _, flare, _ = parsed_supervisor(head)
        self.assertEqual(flag_value(flare, "--scheduler-policy"), "interactive")
        worker = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 1)
        _, _, flare, _ = parsed_supervisor(worker)
        self.assertNotIn("--scheduler-policy", flare)

        with self.assertRaisesRegex(ValueError, "scheduler_policy must be one of"):
            self.runtime._validated_config(
                FakeRecipe(defaults=glp_defaults(scheduler_policy="bogus"), mode="cluster")
            )
        retired = (
            "scheduler_terminal_value",
            "scheduler_terminal_age_price",
            "scheduler_checkpoint_extra_work_fraction",
            "mtp_verification_token_budget",
            "mtp_max_verification_token_budget",
            "mtp_adaptive_verification_alpha",
        )
        keys = self.runtime.known_config_keys()
        for key in retired:
            self.assertNotIn(key, PLUGIN._FLAGS)
            self.assertNotIn(key, keys)

    def test_pool_budgets_and_greedy_memory_limit_render_v0_7_10_flags(self):
        recipe = FakeRecipe(
            defaults=glp_defaults(
                pool_vram_memory="12G",
                pool_ram_memory="32G",
                memory_limit="greedy",
            ),
            mode="cluster",
        )
        for rank in (0, 1):
            command = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, rank)
            _, _, flare, _ = parsed_supervisor(command)
            self.assertIn("--pool-vram=12G", flare)
            self.assertIn("--pool-ram=32G", flare)
            self.assertIn("--memory-limit=greedy", flare)
            self.assertNotIn("--pool-vram-memory", flare)
            self.assertNotIn("--pool-ram-memory", flare)


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.runtime = PLUGIN.FlareGlpRuntime()

    def assertInvalid(self, pattern, **overrides):
        recipe = FakeRecipe(defaults=glp_defaults(**overrides), mode="cluster")
        with self.assertRaisesRegex(ValueError, pattern):
            self.runtime._validated_config(recipe)

    def test_glp_rejects_bad_structured_values(self):
        self.assertInvalid("must differ", steered_model_name=PRIMARY)
        self.assertInvalid("steered_alpha", steered_alpha=0)
        self.assertInvalid("must differ", internal_port=8000)
        self.assertInvalid("max_body_bytes", max_body_bytes=0)
        self.assertInvalid("boolean", allow_alpha_override="yes")
        self.assertInvalid("served_model_name", served_model_name=None)

    def test_embedding_table_storage_choices(self):
        recipe = FakeRecipe(defaults=glp_defaults(embedding_table_storage="disk"), mode="cluster")
        _, values, _ = self.runtime._validated_config(recipe)
        self.assertEqual(values["embedding_table_storage"], "disk")
        recipe = FakeRecipe(
            defaults=glp_defaults(
                embedding_table_storage="ram",
                embedding_table_cache_size="0",
                embedding_table_resident_scales=False,
                embedding_table_workers=None,
            ),
            mode="cluster",
        )
        _, values, _ = self.runtime._validated_config(recipe)
        self.assertEqual(values["embedding_table_storage"], "ram")
        for storage in ("auto", "hybrid", "nvme"):
            self.assertInvalid("must be one of disk, ram", embedding_table_storage=storage)

    def test_kv_cache_limit_accepts_modes_and_token_count(self):
        for mode in ("memory", "context", "concurrency"):
            recipe = FakeRecipe(defaults=glp_defaults(kv_cache_limit=mode), mode="cluster")
            _, values, _ = self.runtime._validated_config(recipe)
            self.assertEqual(values["kv_cache_limit"], mode)
        for supplied, expected in ((8388608, "8388608"), ("8388608", "8388608"), ("262144", "262144")):
            recipe = FakeRecipe(defaults=glp_defaults(kv_cache_limit=supplied), mode="cluster")
            _, values, _ = self.runtime._validated_config(recipe)
            self.assertEqual(values["kv_cache_limit"], expected)
            _, _, flare, _ = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
            )
            self.assertEqual(flag_value(flare, "--kv-cache-limit"), expected)
        for bad in (0, "0", -1, "8M", "8m", "8388608.0", True, " 8388608"):
            self.assertInvalid("kv_cache_limit", kv_cache_limit=bad)

    def test_memory_limit_negative_reserve_renders_on_all_ranks(self):
        recipe = FakeRecipe(defaults=glp_defaults(memory_limit="-7.9GiB"), mode="cluster")
        for rank in (0, 1):
            _, _, flare, _ = parsed_supervisor(
                self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, rank)
            )
            self.assertIn("--memory-limit=-7.9GiB", flare)

    def test_embedding_table_storage_ram_conflicts(self):
        self.assertInvalid(
            "embedding row cache requires disk table storage",
            embedding_table_storage="ram",
            embedding_table_cache_size="1GiB",
            embedding_table_resident_scales=False,
            embedding_table_workers=None,
        )
        self.assertInvalid(
            "resident embedding scales require disk table storage",
            embedding_table_storage="ram",
            embedding_table_cache_size="0",
            embedding_table_workers=None,
        )
        self.assertInvalid(
            "embedding_table_resident_scales and no_embedding_table_resident_scales conflict",
            embedding_table_resident_scales=True,
            no_embedding_table_resident_scales=True,
        )
        self.assertInvalid(
            "embedding table workers require disk storage",
            embedding_table_storage="ram",
            embedding_table_cache_size="0",
            embedding_table_resident_scales=False,
        )

    def test_package_path_and_revision_rules(self):
        recipe = FakeRecipe(defaults=glp_defaults(package_path="relative/core.safetensors"), mode="cluster")
        with self.assertRaisesRegex(ValueError, "package_path must be an absolute"):
            self.runtime._validated_config(recipe)

        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        recipe.model_revision = "1589ebaad349c28fa53ee02584ff0b48c1728522"
        self.runtime._validated_config(recipe)  # explicit package_path permits model_revision

    def test_scheduler_max_model_len_is_validated_but_not_forwarded(self):
        recipe = FakeRecipe(defaults=glp_defaults(max_model_len=1048576), mode="cluster")
        command = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        self.assertNotIn("--max-model-len", command)
        self.assertNotIn("1048576", command)
        self.assertInvalid("max_model_len must be an integer >= 1", max_model_len=0)

    def test_glp_settings_require_steered_model(self):
        defaults = glp_defaults()
        defaults.pop("steered_model_name")
        recipe = FakeRecipe(defaults=defaults, mode="cluster")
        with self.assertRaisesRegex(ValueError, "steered_model_name is required"):
            self.runtime._validated_config(recipe)

    def test_external_plain_package_requires_container_and_absolute_model(self):
        recipe = FakeRecipe(model="org/model", model_revision=None, defaults=plain_defaults())
        with self.assertRaisesRegex(ValueError, "absolute package directory"):
            self.runtime._validated_config(recipe)

        recipe = FakeRecipe(container="", model="/srv/packages/example", model_revision=None, defaults=plain_defaults())
        with self.assertRaisesRegex(ValueError, "explicit container"):
            self.runtime._validated_config(recipe)


class RecipeMigrationTests(unittest.TestCase):
    def _weightless_recipe_text(self) -> str:
        recipe = REPO_ROOT / "recipes" / "ds4" / "deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"
        text = recipe.read_text(encoding="utf-8")
        return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))

    def test_weightless_recipe_uses_structured_flare_glp_runtime(self):
        clean = self._weightless_recipe_text()
        self.assertRegex(clean, r"(?m)^runtime: flare-glp$")
        self.assertRegex(clean, r"(?m)^executor: flare-glp-docker$")
        self.assertNotRegex(clean, r"(?m)^command:")
        self.assertNotIn("remote_cache_dir", clean)
        self.assertNotIn("launch.sh", clean)
        for key in (
            "tensor_parallel: 4",
            "embedding_table_storage: disk",
            "embedding_table_cache_size: 16GiB",
            "embedding_table_resident_scales: true",
            "embedding_table_workers: 1",
            "max_num_seqs: 16",
            "memory_limit: \"-7.9GiB\"",
            "kv_cache_limit: 8388608",
            "offline: true",
            "prestaged: true",
            "roce_switch_only: true",
            "steered_model_name:",
            "steered_alpha:",
            "allow_alpha_override: true",
        ):
            self.assertIn(key, clean)
        self.assertNotIn("package_path", clean)
        self.assertNotIn("publisher_fingerprint", clean)

    def test_weightless_recipe_distributes_published_core_and_glp_vector(self):
        clean = self._weightless_recipe_text()
        block = clean.split("\ndistribution_config:\n", 1)[1].split("\nmin_nodes:", 1)[0]
        self.assertEqual(
            re.findall(r"(?m)^      - name: (\S+)\n        revision: ([0-9a-f]{40})$", block),
            [(PUBLISHED_CORE, PUBLISHED_CORE_REVISION), (GLP_REPO, GLP_REVISION)],
        )
        self.assertNotRegex(block, r"(?m)^  models:\n    enabled: false$")
        self.assertNotIn("containers:", block)
        self.assertNotIn('name: "{model}"', block)
        self.assertNotIn(PRIMARY, block)

    def test_weightless_recipe_sets_scheduler_max_model_len(self):
        clean = self._weightless_recipe_text()
        self.assertRegex(clean, r"(?m)^  max_model_len: 1048576$")
        self.assertLess(clean.index("\ndefaults:\n"), clean.index("  max_model_len: 1048576"))

    def test_weightless_recipe_keeps_runtime_cache_identity_and_aliases(self):
        clean = self._weightless_recipe_text()
        self.assertIn(f"\nmodel: {PRIMARY}\n", clean)
        self.assertIn(
            "\nmodel_revision: 1589ebaad349c28fa53ee02584ff0b48c1728522\n", clean
        )
        self.assertIn(f"served_model_name: {PRIMARY}", clean)
        self.assertIn(f"steered_model_name: {STEERED}", clean)

    def test_weightless_recipe_declares_littlecedar_published_source(self):
        clean = self._weightless_recipe_text()
        for line in (
            "flare_glp:",
            f"repository: {PUBLISHED_CORE}",
            f"revision: {PUBLISHED_CORE_REVISION}",
            f"publisher_namespace: {PUBLISHER_NAMESPACE}",
            f"publisher_public_key: {PUBLISHER_PUBLIC_KEY}",
            f"publisher_name: {PUBLISHER_NAME}",
        ):
            self.assertIn(line, clean)


class SchedulerFitTests(unittest.TestCase):
    """The recipe's max_model_len reaches sparkrun's VRAM estimator."""

    @classmethod
    def setUpClass(cls):
        exe = shutil.which("sparkrun")
        if exe is None:
            if os.environ.get("SPARKRUN_REQUIRED") == "true":
                raise RuntimeError("SPARKRUN_REQUIRED is set but sparkrun is not on PATH")
            raise unittest.SkipTest("sparkrun not on PATH")
        first = Path(exe).read_text(encoding="utf-8", errors="replace").splitlines()[0]
        cls.python = first[2:].strip().split()[0] if first.startswith("#!") else sys.executable

    def test_recipe_sizes_kv_context_with_model_distribution(self):
        recipe = REPO_ROOT / "recipes" / "ds4" / "deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"
        script = (
            "import json, sys\n"
            "from sparkrun.core.recipe import Recipe\n"
            "recipe = Recipe.load(sys.argv[1])\n"
            "estimate = recipe.estimate_vram(auto_detect=False)\n"
            "print(json.dumps({\n"
            "  'max_model_len': estimate.max_model_len,\n"
            "  'gaps': list(estimate.memory_estimate_gaps),\n"
            "  'models_enabled': recipe.distribution_config.models.enabled,\n"
            "  'models': [[e.name, e.revision] for e in recipe.distribution_config.models.entries],\n"
            "  'containers_enabled': recipe.distribution_config.containers.enabled,\n"
            "  'containers_explicit': recipe.distribution_config.containers.explicit,\n"
            "}))\n"
        )
        result = subprocess.run(
            [self.python, "-c", script, str(recipe)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["max_model_len"], 1048576)
        self.assertNotIn("KV cache not sized (no max_model_len)", data["gaps"])
        self.assertTrue(data["models_enabled"])
        self.assertTrue(data["containers_enabled"])
        self.assertFalse(data["containers_explicit"])
        self.assertEqual(
            data["models"],
            [[PUBLISHED_CORE, PUBLISHED_CORE_REVISION], [GLP_REPO, GLP_REVISION]],
        )


class PublishedSourceTests(unittest.TestCase):
    def setUp(self):
        self.runtime = PLUGIN.FlareGlpRuntime()

    def _with_source(self):
        defaults = glp_defaults()
        defaults.pop("package_path", None)
        return FakeRecipe(
            defaults=defaults,
            mode="cluster",
            plugin_items={"flare_glp": {"source": dict(PUBLISHED_SOURCE)}},
        )

    def test_parse_item_validates_pinned_publisher_profile(self):
        parsed = PLUGIN.parse_flare_glp_item({"source": dict(PUBLISHED_SOURCE)}, FakeRecipe(runtime="flare-glp"))
        self.assertEqual(parsed, {"source": dict(PUBLISHED_SOURCE)})
        bad = dict(PUBLISHED_SOURCE, publisher_fingerprint="0" * 64)
        with self.assertRaisesRegex(ValueError, "unknown flare_glp.source settings"):
            PLUGIN.parse_flare_glp_item({"source": bad}, FakeRecipe(runtime="flare-glp"))
        bad = dict(PUBLISHED_SOURCE, publisher_public_key="bad")
        with self.assertRaisesRegex(ValueError, "32 bytes of lowercase hex"):
            PLUGIN.parse_flare_glp_item({"source": bad}, FakeRecipe(runtime="flare-glp"))
        with self.assertRaisesRegex(ValueError, "only supported by runtime: flare-glp"):
            PLUGIN.parse_flare_glp_item({"source": dict(PUBLISHED_SOURCE)}, FakeRecipe(runtime="other"))

    def test_published_source_command_stages_snapshot_before_serve(self):
        recipe = self._with_source()
        command = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 2)
        _, role, flare, proxy = parsed_supervisor(command)
        self.assertEqual(role, "worker")
        self.assertEqual(proxy, [])
        self.assertEqual(flare[2], PUBLISHED_PACKAGE)
        self.assertIn("flare-glp-published-source", command)
        self.assertIn(PUBLISHED_CORE, command)
        self.assertIn(PUBLISHED_CORE_REVISION, command)
        self.assertIn("flare-glp-materialized", command)
        self.assertIn(PUBLISHER_FINGERPRINT, command)
        self.assertIn(PUBLISHER_PUBLIC_KEY, command)
        self.assertIn("flare inspect", command)
        self.assertIn("--core-cache", command)
        self.assertIn("published core snapshot missing", command)
        self.assertNotIn("/cache/runtime/flare/core/", command)
        self.assertLess(command.index("flare-glp-published-source"), command.index("flare-glp-supervisor"))

    def test_published_source_defaults_trust_paths_when_not_set(self):
        defaults = glp_defaults()
        for key in ("package_path", "trust_store", "publisher_keys"):
            defaults.pop(key, None)
        recipe = FakeRecipe(
            defaults=defaults,
            mode="cluster",
            plugin_items={"flare_glp": {"source": dict(PUBLISHED_SOURCE)}},
        )
        package, values, _ = self.runtime._validated_config(recipe)
        self.assertEqual(str(package), PUBLISHED_PACKAGE)
        self.assertEqual(values["trust_store"], "/cache/runtime/flare/trust/trust.toml")
        self.assertEqual(values["publisher_keys"], ["/cache/runtime/flare/trust/publisher.json"])

    def test_published_source_uses_runtime_hf_hub_cache_path(self):
        self.runtime.get_extra_env = lambda: {"HF_HUB_CACHE": "/mnt/shared/hub"}
        package, _, _ = self.runtime._validated_config(self._with_source())
        self.assertEqual(
            str(package),
            f"/mnt/shared/hub/models--{PUBLISHED_CORE.replace('/', '--')}"
            f"/flare-glp-materialized/{PUBLISHED_CORE_REVISION}/model.safetensors",
        )

    def test_published_source_rejects_package_path_override(self):
        defaults = glp_defaults(package_path="/cache/runtime/flare/core/model.safetensors")
        recipe = FakeRecipe(
            defaults=defaults,
            mode="cluster",
            plugin_items={"flare_glp": {"source": dict(PUBLISHED_SOURCE)}},
        )
        with self.assertRaisesRegex(ValueError, "remove package_path"):
            self.runtime._validated_config(recipe)

    def test_explicit_package_path_without_source_keeps_legacy_command(self):
        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        command = self.runtime.generate_node_command(recipe, {}, "192.0.2.1", 4, 0)
        self.assertTrue(command.startswith("exec bash -c "))
        self.assertNotIn("flare-glp-published-source", command)

    def _stage(self, root, *, use_hf_hub_cache=False, use_home_cache=False, source=None):
        source = dict(source or PUBLISHED_SOURCE)
        if use_hf_hub_cache:
            hf = root / "ignored-home"
            hub_cache = root / "custom" / "hf-hub"
        elif use_home_cache:
            hf = root / "home"
            hub_cache = hf / ".cache" / "huggingface" / "hub"
        else:
            hf = root / "hf"
            hub_cache = hf / "hub"
        repo_dir = hub_cache / f"models--{source['repository'].replace('/', '--')}"
        blobs = repo_dir / "blobs"
        blobs.mkdir(parents=True)
        snapshot = repo_dir / "snapshots" / source["revision"]
        (snapshot / "weights").mkdir(parents=True)
        (snapshot / "deployments").mkdir()
        for blob_name, relative in (
            ("model.blob", snapshot / "model.safetensors"),
            ("weights.blob", snapshot / "weights" / "weights.bin"),
            ("deployments.blob", snapshot / "deployments" / "deployment.json"),
        ):
            blob_path = blobs / blob_name
            blob_path.write_text(f"published-{blob_name}", encoding="utf-8")
            relative.symlink_to(os.path.relpath(blob_path, relative.parent))
        trust = root / "runtime" / "trust"
        fakebin = root / "bin"
        fakebin.mkdir(exist_ok=True)
        log = root / "inspect.log"
        flare = fakebin / "flare"
        flare.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> " + shlex.quote(str(log)) + "\n", encoding="utf-8")
        flare.chmod(0o755)
        argv = PLUGIN.published_source_stage_argv(
            source,
            str(repo_dir / "flare-glp-materialized" / source["revision"] / "model.safetensors"),
            str(trust / "trust.toml"),
            str(trust / "publisher.json"),
            2,
        )
        env = {key: value for key, value in os.environ.items() if key not in ("HF_HOME", "HF_HUB_CACHE")}
        env["PATH"] = str(fakebin) + os.pathsep + os.environ.get("PATH", "")
        if use_home_cache:
            env["HOME"] = str(hf)
        else:
            env["HF_HOME"] = str(hf)
        if use_hf_hub_cache:
            env["HF_HUB_CACHE"] = str(hub_cache)
        result = subprocess.run(argv, env=env, text=True, capture_output=True, check=False)
        return result, trust, snapshot, log

    def _materialized_path(self, snapshot):
        return snapshot.parent.parent / "flare-glp-materialized" / snapshot.name

    def _assert_materialized(self, snapshot):
        materialized = self._materialized_path(snapshot)
        for entry in ("model.safetensors", "weights", "deployments"):
            self.assertFalse((materialized / entry).is_symlink(), entry)
            self.assertTrue((materialized / entry).exists(), entry)
        for path in materialized.rglob("*"):
            self.assertFalse(path.is_symlink(), path)
        blobs = snapshot.parent.parent / "blobs"
        for relative, blob_name in (
            ("model.safetensors", "model.blob"),
            ("weights/weights.bin", "weights.blob"),
            ("deployments/deployment.json", "deployments.blob"),
        ):
            self.assertEqual(
                os.stat(materialized / relative).st_ino,
                os.stat(blobs / blob_name).st_ino,
                relative,
            )
            self.assertGreaterEqual(os.stat(materialized / relative).st_nlink, 2, relative)
        return materialized

    def _run_stage(self, root, trust, hf):
        package = (
            hf / "hub" / f"models--{PUBLISHED_CORE.replace('/', '--')}"
            / "flare-glp-materialized" / PUBLISHED_CORE_REVISION / "model.safetensors"
        )
        argv = PLUGIN.published_source_stage_argv(
            PUBLISHED_SOURCE,
            str(package),
            str(trust / "trust.toml"),
            str(trust / "publisher.json"),
            2,
        )
        env = {key: value for key, value in os.environ.items() if key not in ("HF_HOME", "HF_HUB_CACHE")}
        env["PATH"] = str(root / "bin") + os.pathsep + os.environ.get("PATH", "")
        env["HF_HOME"] = str(hf)
        return subprocess.run(argv, env=env, text=True, capture_output=True, check=False)

    def test_published_stage_materializes_hardlinks_and_verifies(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            result, trust, snapshot, log = self._stage(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            materialized = self._assert_materialized(snapshot)
            package = materialized / "model.safetensors"
            self.assertFalse((root / "runtime" / "core").exists())
            self.assertFalse((root / "runtime" / "core").is_symlink())
            trust_text = (trust / "trust.toml").read_text(encoding="utf-8")
            self.assertIn(f'fingerprint = "{PUBLISHER_FINGERPRINT}"', trust_text)
            self.assertIn(f'namespace = "{PUBLISHER_NAMESPACE}"', trust_text)
            self.assertIn(f'public_key = "{PUBLISHER_PUBLIC_KEY}"', trust_text)
            self.assertIn(f'name = "{PUBLISHER_NAME}"', trust_text)
            self.assertIn('identity = "profile"', trust_text)
            self.assertEqual(
                json.loads((trust / "publisher.json").read_text(encoding="utf-8")),
                [
                    {
                        "development": False,
                        "name": PUBLISHER_NAME,
                        "namespace": PUBLISHER_NAMESPACE,
                        "public_key": list(bytes.fromhex(PUBLISHER_PUBLIC_KEY)),
                    }
                ],
            )
            inspect = log.read_text(encoding="utf-8")
            self.assertIn(f"inspect {package}", inspect)
            self.assertIn("--core-cache", inspect)
            self.assertIn("--rank 2", inspect)
            self.assertIn(f"--trust-store {trust / 'trust.toml'}", inspect)
            self.assertIn(f"--publisher-keys {trust / 'publisher.json'}", inspect)
            self.assertNotIn("/cache/runtime/flare/core/", inspect)

    def test_published_stage_materializes_generic_repository(self):
        source = dict(PUBLISHED_SOURCE, repository="example/other-core", revision="a" * 40)
        with tempfile.TemporaryDirectory() as td:
            result, trust, snapshot, log = self._stage(Path(td), source=source)
            self.assertEqual(result.returncode, 0, result.stderr)
            materialized = self._assert_materialized(snapshot)
            self.assertIn("models--example--other-core", str(materialized))
            self.assertIn("a" * 40, str(materialized))
            self.assertNotIn("/rank-", str(materialized))
            self.assertIn(f"inspect {materialized / 'model.safetensors'}", log.read_text(encoding="utf-8"))

    def test_published_stage_honors_custom_hf_hub_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            result, trust, snapshot, log = self._stage(root, use_hf_hub_cache=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(snapshot.is_relative_to(root / "custom" / "hf-hub"))
            materialized = self._assert_materialized(snapshot)
            self.assertTrue(materialized.is_relative_to(root / "custom" / "hf-hub"))
            self.assertFalse((root / "ignored-home").exists())
            self.assertIn(f"inspect {materialized / 'model.safetensors'}", log.read_text(encoding="utf-8"))

    def test_published_stage_falls_back_to_home_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            result, trust, snapshot, log = self._stage(root, use_home_cache=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            materialized = self._assert_materialized(snapshot)
            self.assertTrue(materialized.is_relative_to(root / "home" / ".cache" / "huggingface" / "hub"))
            self.assertIn(f"inspect {materialized / 'model.safetensors'}", log.read_text(encoding="utf-8"))

    def test_published_stage_reports_missing_snapshot_generically(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = dict(PUBLISHED_SOURCE, repository="example/other-core")
            argv = PLUGIN.published_source_stage_argv(
                source,
                str(
                    root / "cache" / "hub" / "models--example--other-core"
                    / "flare-glp-materialized" / source["revision"] / "model.safetensors"
                ),
                str(root / "trust" / "trust.toml"),
                str(root / "trust" / "publisher.json"),
                0,
            )
            env = {key: value for key, value in os.environ.items() if key not in ("HF_HOME", "HF_HUB_CACHE")}
            env["HF_HOME"] = str(root / "cache")
            result = subprocess.run(argv, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("published core snapshot missing", result.stderr)
            self.assertIn("configured HF cache", result.stderr)
            self.assertIn("example/other-core", result.stderr)

    def test_published_stage_reuses_materialized_core_idempotently(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            result, trust, snapshot, log = self._stage(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            materialized = self._assert_materialized(snapshot)
            sentinel = materialized / "reuse.sentinel"
            sentinel.write_text("keep", encoding="utf-8")
            inode = os.stat(materialized / "model.safetensors").st_ino
            (trust / "publisher.json").write_text("stale", encoding="utf-8")
            (trust / "trust.toml").write_text("stale", encoding="utf-8")
            log.unlink()
            hf = root / "hf"
            result = self._run_stage(root, trust, hf)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(sentinel.exists(), "materialized tree was recreated instead of reused")
            self.assertEqual(os.stat(materialized / "model.safetensors").st_ino, inode)
            self.assertIn(f'fingerprint = "{PUBLISHER_FINGERPRINT}"', (trust / "trust.toml").read_text(encoding="utf-8"))
            self.assertIn(PUBLISHER_PUBLIC_KEY, (trust / "trust.toml").read_text(encoding="utf-8"))
            self.assertFalse((root / "runtime" / "core").exists())
            self.assertFalse((root / "runtime" / "core").is_symlink())
            inspect = log.read_text(encoding="utf-8")
            self.assertIn(f"inspect {materialized / 'model.safetensors'}", inspect)
            self.assertIn("--trust-store", inspect)
            self.assertIn("--publisher-keys", inspect)


class SupervisorAndShutdownTests(unittest.TestCase):
    def test_supervisor_script_is_valid_bash(self):
        proc = subprocess.run(
            ["bash", "-n"], input=PLUGIN._SUPERVISOR_SCRIPT, text=True, capture_output=True, check=False
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_published_stage_script_is_valid_bash(self):
        proc = subprocess.run(
            ["bash", "-n"], input=PLUGIN._PUBLISHED_STAGE_SCRIPT, text=True, capture_output=True, check=False
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_shutdown_helper_is_valid_python(self):
        compile(PLUGIN._SHUTDOWN_SCRIPT, "flare_glp_shutdown.py", "exec")
        self.assertIn("SigCgt", PLUGIN._SHUTDOWN_SCRIPT)


if __name__ == "__main__":
    unittest.main()

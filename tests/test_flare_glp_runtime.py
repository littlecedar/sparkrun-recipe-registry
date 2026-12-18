"""Focused guards for plugins/flare_glp_runtime.py.

Stdlib-only, like the rest of tests/ (AGENTS.md). The plugin's sparkrun imports
are stubbed when no sparkrun install is importable; a real install uses the real
base classes. Tests cover structured validation, plain Flare flag parity,
rank-0/worker GLP argv, env-template/API-key plumbing, and executable supervisor
syntax.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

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
PUBLISHED_CORE_REVISION = "94496e4adea3256a4b9f873fb67c5539b202fe20"
PUBLISHER_NAMESPACE = "littlecedar"
PUBLISHER_FINGERPRINT = "1c3f711f02d5e673e593d2f6e4d4f5b357c746bd6f94706aaab54236b38f49f4"
PUBLISHER_PUBLIC_KEY = "cb58b9353ad2436a743ac5482354b2585e99d0823725a84abbdf4034ce7977ce"
PUBLISHER_NAME = "Little Cedar Group"
PUBLISHED_SOURCE = {
    "repository": PUBLISHED_CORE,
    "revision": PUBLISHED_CORE_REVISION,
    "publisher_namespace": PUBLISHER_NAMESPACE,
    "publisher_fingerprint": PUBLISHER_FINGERPRINT,
    "publisher_public_key": PUBLISHER_PUBLIC_KEY,
    "publisher_name": PUBLISHER_NAME,
}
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
        "max_num_seqs": 32,
        "served_model_name": PRIMARY,
        "steered_model_name": STEERED,
        "steered_alpha": 1.0,
        "steering_param": "steering_scale",
        "allow_alpha_override": True,
        "max_body_bytes": 134217728,
        "proxy_startup_timeout": "1800s",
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
            "steered_model_name",
            "steered_alpha",
            "package_path",
            "offline",
            "prestaged",
            "internal_port",
            "max_model_len",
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
        self.assertNotIn("flare-glp-proxy", command)
        self.assertNotIn("--steered-model", command)

    def test_plain_worker_skips_head_only_flags(self):
        recipe = FakeRecipe(
            model="/srv/packages/example",
            model_revision=None,
            defaults=plain_defaults(tensor_parallel=2, mode="cluster", max_num_seqs=2),
            mode="cluster",
        )
        argv = shlex.split(PLUGIN.FlareGlpRuntime().generate_node_command(recipe, {}, "10.0.0.1", 2, 1, init_port=25000))
        self.assertEqual(flag_value(argv, "--rank"), "1")
        self.assertEqual(flag_value(argv, "--rendezvous"), "10.0.0.1:25000")
        self.assertEqual(flag_value(argv, "--gpus"), "0")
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
            self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 0)
        )
        self.assertEqual(role, "head")
        self.assertEqual(flare[:4], ["flare", "run", CORE, "--gpus"])
        self.assertEqual(flag_value(flare, "--gpus"), "0")
        self.assertEqual(flag_value(flare, "--rank"), "0")
        self.assertEqual(flag_value(flare, "--rendezvous"), "10.0.0.1:29800")
        self.assertEqual(flag_value(flare, "--host"), "127.0.0.1")
        self.assertEqual(flag_value(flare, "--port"), "18000")
        self.assertEqual(flag_value(flare, "--served-model-name"), PRIMARY)
        self.assertEqual(flag_value(flare, "--max-concurrency"), "32")
        self.assertEqual(flag_value(flare, "--embedding-table-storage"), "disk")
        self.assertEqual(flag_value(flare, "--embedding-table-cache-size"), "1GiB")
        self.assertEqual(flag_value(flare, "--trust-store"), "/cache/runtime/flare/trust/trust.toml")
        self.assertEqual(flag_value(flare, "--publisher-keys"), "/cache/runtime/flare/trust/publisher.json")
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
        self.assertEqual(flag_value(proxy, "--startup-timeout"), "1800s")

    def test_worker_command_has_rank_and_no_proxy(self):
        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        _, role, flare, proxy = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 2)
        )
        self.assertEqual(role, "worker")
        self.assertEqual(proxy, [])
        self.assertEqual(flag_value(flare, "--rank"), "2")
        self.assertEqual(flag_value(flare, "--rendezvous"), "10.0.0.1:29800")
        for flag in ("--offline", "--prestaged", "--roce-switch-only", "--embedding-table-storage"):
            self.assertIn(flag, flare)
        for head_only in ("--host", "--port", "--served-model-name", "--no-advertise", "--api-key-file"):
            self.assertNotIn(head_only, flare)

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
            self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 0)
        )
        self.assertEqual(flag_value(flare, "--api-key-file"), "/cache/runtime/flare/run/api-key")
        self.assertEqual(flag_value(proxy, "--api-key-file"), "/cache/runtime/flare/run/api-key")

        _, _, worker_flare, _ = parsed_supervisor(
            self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 1)
        )
        self.assertNotIn("--api-key-file", worker_flare)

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
            self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 0)
        )
        self.assertEqual(flag_value(proxy, "--steered-alpha"), "1.5")
        self.assertEqual(flag_value(proxy, "--allow-alpha-override"), "false")
        self.assertEqual(flag_value(proxy, "--max-body-bytes"), "1024")
        self.assertEqual(flag_value(proxy, "--startup-timeout"), "30s")
        self.assertEqual(flag_value(proxy, "--param-name"), "custom_scale")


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

    def test_package_path_and_revision_rules(self):
        recipe = FakeRecipe(defaults=glp_defaults(package_path="relative/core.safetensors"), mode="cluster")
        with self.assertRaisesRegex(ValueError, "package_path must be an absolute"):
            self.runtime._validated_config(recipe)

        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        recipe.model_revision = "1589ebaad349c28fa53ee02584ff0b48c1728522"
        self.runtime._validated_config(recipe)  # explicit package_path permits model_revision

    def test_scheduler_max_model_len_is_validated_but_not_forwarded(self):
        recipe = FakeRecipe(defaults=glp_defaults(max_model_len=1048576), mode="cluster")
        command = self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 0)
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
        recipe = REPO_ROOT / "recipes" / "ds4" / "zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"
        text = recipe.read_text(encoding="utf-8")
        return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))

    def test_weightless_recipe_uses_structured_flare_glp_runtime(self):
        clean = self._weightless_recipe_text()
        self.assertRegex(clean, r"(?m)^runtime: flare-glp$")
        self.assertNotRegex(clean, r"(?m)^command:")
        self.assertNotIn("remote_cache_dir", clean)
        self.assertNotIn("launch.sh", clean)
        for key in (
            "tensor_parallel: 4",
            "package_path: /cache/runtime/flare/core/model.safetensors",
            "offline: true",
            "prestaged: true",
            "roce_switch_only: true",
            "steered_model_name:",
            "steered_alpha:",
            "allow_alpha_override: true",
        ):
            self.assertIn(key, clean)

    def test_weightless_recipe_disables_model_distribution(self):
        clean = self._weightless_recipe_text()
        block = clean.split("\ndistribution_config:\n", 1)[1].split("\nmin_nodes:", 1)[0]
        self.assertRegex(block, r"(?m)^  models:\n    enabled: false$")
        self.assertNotIn("- name:", block)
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
            f"publisher_fingerprint: {PUBLISHER_FINGERPRINT}",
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

    def test_recipe_sizes_kv_context_without_model_prefetch(self):
        recipe = REPO_ROOT / "recipes" / "ds4" / "zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"
        script = (
            "import json, sys\n"
            "from sparkrun.core.recipe import Recipe\n"
            "recipe = Recipe.load(sys.argv[1])\n"
            "estimate = recipe.estimate_vram(auto_detect=False)\n"
            "print(json.dumps({\n"
            "  'max_model_len': estimate.max_model_len,\n"
            "  'gaps': list(estimate.memory_estimate_gaps),\n"
            "  'models_enabled': recipe.distribution_config.models.enabled,\n"
            "  'model_entries': len(recipe.distribution_config.models.entries),\n"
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
        self.assertFalse(data["models_enabled"])
        self.assertEqual(data["model_entries"], 0)


class PublishedSourceTests(unittest.TestCase):
    def setUp(self):
        self.runtime = PLUGIN.FlareGlpRuntime()

    def _with_source(self):
        return FakeRecipe(
            defaults=glp_defaults(),
            mode="cluster",
            plugin_items={"flare_glp": {"source": dict(PUBLISHED_SOURCE)}},
        )

    def test_parse_item_validates_pinned_publisher_profile(self):
        parsed = PLUGIN.parse_flare_glp_item({"source": dict(PUBLISHED_SOURCE)}, FakeRecipe(runtime="flare-glp"))
        self.assertEqual(parsed, {"source": dict(PUBLISHED_SOURCE)})
        bad = dict(PUBLISHED_SOURCE, publisher_fingerprint="0" * 64)
        with self.assertRaisesRegex(ValueError, "does not match publisher_public_key"):
            PLUGIN.parse_flare_glp_item({"source": bad}, FakeRecipe(runtime="flare-glp"))
        with self.assertRaisesRegex(ValueError, "only supported by runtime: flare-glp"):
            PLUGIN.parse_flare_glp_item({"source": dict(PUBLISHED_SOURCE)}, FakeRecipe(runtime="other"))

    def test_published_source_command_stages_snapshot_before_serve(self):
        recipe = self._with_source()
        command = self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 2)
        _, role, flare, proxy = parsed_supervisor(command)
        self.assertEqual(role, "worker")
        self.assertEqual(proxy, [])
        self.assertEqual(flare[2], CORE)
        self.assertIn("flare-glp-published-source", command)
        self.assertIn(PUBLISHED_CORE, command)
        self.assertIn(PUBLISHED_CORE_REVISION, command)
        self.assertIn(PUBLISHER_FINGERPRINT, command)
        self.assertIn(PUBLISHER_PUBLIC_KEY, command)
        self.assertIn("flare inspect", command)
        self.assertIn("--core-cache", command)
        self.assertIn("published core snapshot missing", command)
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
        self.assertEqual(str(package), CORE)
        self.assertEqual(values["trust_store"], "/cache/runtime/flare/trust/trust.toml")
        self.assertEqual(values["publisher_keys"], ["/cache/runtime/flare/trust/publisher.json"])

    def test_explicit_package_path_without_source_keeps_legacy_command(self):
        recipe = FakeRecipe(defaults=glp_defaults(), mode="cluster")
        command = self.runtime.generate_node_command(recipe, {}, "10.0.0.1", 4, 0)
        self.assertTrue(command.startswith("exec bash -c "))
        self.assertNotIn("flare-glp-published-source", command)

    def _stage(self, root, local_core=None, *, use_hf_hub_cache=False, use_home_cache=False):
        if use_hf_hub_cache:
            hf = root / "ignored-home"
            hub_cache = root / "custom" / "hf-hub"
            snapshot = (
                hub_cache
                / f"models--{PUBLISHED_CORE.replace('/', '--')}"
                / "snapshots"
                / PUBLISHED_CORE_REVISION
            )
        elif use_home_cache:
            hf = root / "home"
            snapshot = (
                hf
                / ".cache"
                / "huggingface"
                / "hub"
                / f"models--{PUBLISHED_CORE.replace('/', '--')}"
                / "snapshots"
                / PUBLISHED_CORE_REVISION
            )
        else:
            hf = root / "hf"
            snapshot = (
                hf
                / "hub"
                / f"models--{PUBLISHED_CORE.replace('/', '--')}"
                / "snapshots"
                / PUBLISHED_CORE_REVISION
            )
        (snapshot / "weights").mkdir(parents=True)
        (snapshot / "deployments").mkdir()
        (snapshot / "model.safetensors").write_text("published-core", encoding="utf-8")
        core = root / "runtime" / "core"
        trust = root / "runtime" / "trust"
        if local_core is not None:
            core.mkdir(parents=True)
            (core / "model.safetensors").write_text(local_core, encoding="utf-8")
            (core / "weights").mkdir()
            (core / "deployments").mkdir()
        fakebin = root / "bin"
        fakebin.mkdir(exist_ok=True)
        log = root / "inspect.log"
        flare = fakebin / "flare"
        flare.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> " + shlex.quote(str(log)) + "\n", encoding="utf-8")
        flare.chmod(0o755)
        argv = PLUGIN.published_source_stage_argv(
            PUBLISHED_SOURCE,
            str(core / "model.safetensors"),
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
        return result, core, trust, snapshot, log

    def _run_stage(self, root, core, trust, hf):
        argv = PLUGIN.published_source_stage_argv(
            PUBLISHED_SOURCE,
            str(core / "model.safetensors"),
            str(trust / "trust.toml"),
            str(trust / "publisher.json"),
            2,
        )
        env = {key: value for key, value in os.environ.items() if key not in ("HF_HOME", "HF_HUB_CACHE")}
        env["PATH"] = str(root / "bin") + os.pathsep + os.environ.get("PATH", "")
        env["HF_HOME"] = str(hf)
        return subprocess.run(argv, env=env, text=True, capture_output=True, check=False)

    def test_published_stage_script_links_snapshot_and_verifies(self):
        with tempfile.TemporaryDirectory() as td:
            result, core, trust, snapshot, log = self._stage(Path(td))
            self.assertEqual(result.returncode, 0, result.stderr)
            for entry in ("model.safetensors", "weights", "deployments"):
                self.assertTrue((core / entry).is_symlink(), entry)
                self.assertEqual(Path(os.readlink(core / entry)), snapshot / entry)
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
            self.assertIn("inspect", inspect)
            self.assertIn("--core-cache", inspect)
            self.assertIn("--rank 2", inspect)
            self.assertIn(f"--trust-store {trust / 'trust.toml'}", inspect)
            self.assertIn(f"--publisher-keys {trust / 'publisher.json'}", inspect)

    def test_published_stage_honors_custom_hf_hub_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            result, core, trust, snapshot, log = self._stage(root, use_hf_hub_cache=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(snapshot.is_relative_to(root / "custom" / "hf-hub"))
            for entry in ("model.safetensors", "weights", "deployments"):
                self.assertTrue((core / entry).is_symlink(), entry)
                self.assertEqual(Path(os.readlink(core / entry)), snapshot / entry)
            self.assertFalse((root / "ignored-home").exists())
            self.assertIn("inspect", log.read_text(encoding="utf-8"))

    def test_published_stage_falls_back_to_home_cache(self):
        with tempfile.TemporaryDirectory() as td:
            result, core, trust, snapshot, log = self._stage(Path(td), use_home_cache=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            for entry in ("model.safetensors", "weights", "deployments"):
                self.assertTrue((core / entry).is_symlink(), entry)
                self.assertEqual(Path(os.readlink(core / entry)), snapshot / entry)
            self.assertIn("inspect", log.read_text(encoding="utf-8"))

    def test_published_stage_reports_missing_snapshot_generically(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = dict(PUBLISHED_SOURCE, repository="example/other-core")
            argv = PLUGIN.published_source_stage_argv(
                source,
                str(root / "core" / "model.safetensors"),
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

    def test_published_stage_replaces_symlinks_idempotently(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            result, core, trust, snapshot, log = self._stage(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            (core / "model.safetensors").unlink()
            (core / "model.safetensors").symlink_to(root / "stale.safetensors")
            (core / "weights").unlink()
            (core / "weights").symlink_to(root / "stale-weights")
            (trust / "publisher.json").write_text("stale", encoding="utf-8")
            (trust / "trust.toml").write_text("stale", encoding="utf-8")
            log.unlink()
            hf = root / "hf"
            result = self._run_stage(root, core, trust, hf)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((core / "model.safetensors").is_symlink())
            self.assertEqual(Path(os.readlink(core / "model.safetensors")), snapshot / "model.safetensors")
            self.assertEqual(Path(os.readlink(core / "weights")), snapshot / "weights")
            self.assertEqual(Path(os.readlink(core / "deployments")), snapshot / "deployments")
            self.assertIn(f'fingerprint = "{PUBLISHER_FINGERPRINT}"', (trust / "trust.toml").read_text(encoding="utf-8"))
            self.assertIn(PUBLISHER_PUBLIC_KEY, (trust / "trust.toml").read_text(encoding="utf-8"))
            inspect = log.read_text(encoding="utf-8")
            self.assertIn("inspect", inspect)
            self.assertIn("--trust-store", inspect)
            self.assertIn("--publisher-keys", inspect)

    def test_published_stage_fails_closed_on_local_core(self):
        with tempfile.TemporaryDirectory() as td:
            result, core, trust, _, log = self._stage(Path(td), local_core="local-core")
            self.assertEqual(result.returncode, 2)
            self.assertIn("move or remove the local core directory", result.stderr)
            self.assertIn(str(core), result.stderr)
            self.assertEqual((core / "model.safetensors").read_text(encoding="utf-8"), "local-core")
            self.assertTrue((core / "weights").is_dir())
            self.assertTrue((core / "deployments").is_dir())
            self.assertFalse((core / "model.safetensors").is_symlink())
            self.assertFalse((trust / "trust.toml").exists())
            self.assertFalse((trust / "publisher.json").exists())
            self.assertFalse(log.exists())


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

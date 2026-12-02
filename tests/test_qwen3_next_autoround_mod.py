# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guards for the vendored `fix-qwen3-next-autoround` mod.

Run:
    uv run python -B -m unittest tests.test_qwen3_next_autoround_mod

Why these exist. `Intel/Qwen3-Coder-Next-int4-AutoRound` ships quantized MoE
router parameters (`layers.0.mlp.gate.qweight`/`qzeros`/`scales`), but vLLM's
`Qwen3NextSparseMoeBlock.__init__` builds `self.gate` unquantized (upstream PR
#35156 forced that, and PR #58234's `GateLinear` kept the default). The mod
edits only that one constructor call, and it is the arm's whole safety claim:
without it the router parameters have no home, with a wrong edit the model
loads an incompatible router.

The mod was vendored from eugr/spark-vllm-docker `de7978a` after upstream
deleted it in `6dfd7a9` (2026-11-22), so these guards are also what keeps the
vendored copy honest: the real `run.sh` is driven against a throwaway vLLM
package (VLLM_PACKAGE_ROOT), both upstream shapes (pre- and post-#58234), and
the negative controls are the point -- garbage or a drifted anchor must exit
non-zero and leave the file byte-identical, never boot half-patched.

Stdlib-only, deliberate (AGENTS.md: "tools/ and tests/ are stdlib-only, on
purpose") -- this must run on a head node, in a container, and on a laptop.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
MOD_DIR = REPO_ROOT / "recipes" / "qwen3" / "mods" / "fix-qwen3-next-autoround"
RUN = MOD_DIR / "run.sh"
PATCHER_PATH = MOD_DIR / "patch_qwen3_next.py"

# Import the patcher by path; register it in sys.modules before exec_module so
# module-level introspection behaves (AGENTS.md, dash-named-tools rule).
_spec = importlib.util.spec_from_file_location("qwen3_next_autoround_patch", PATCHER_PATH)
PATCHER = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = PATCHER
_spec.loader.exec_module(PATCHER)

# The two upstream shapes the mod must handle, quoted from the vendored README:
# pre-#58234 (ReplicatedLinear with an explicit unquantized gate) and current
# (GateLinear, no quant_config keyword).
OLD_GATE = """ReplicatedLinear(
            config.hidden_size,
            config.num_experts,
            bias=False,
            quant_config=None,
            prefix=f"{prefix}.gate",
        )"""
NEW_GATE = """GateLinear(
            config.hidden_size,
            config.num_experts,
            prefix=f"{prefix}.gate",
        )"""
TEMPLATE = '''class Qwen3NextSparseMoeBlock:
    def __init__(self, vllm_config, prefix=""):
        config = vllm_config.model_config.hf_text_config
        quant_config = vllm_config.quant_config
        self.gate = GATE_CALL
        self.shared_expert_gate = ReplicatedLinear(
            config.hidden_size, 1, bias=False, quant_config=None,
            prefix=f"{prefix}.shared_expert_gate",
        )

class UnrelatedModel:
    def __init__(self):
        self.gate = ReplicatedLinear(128, 16, quant_config=None)
'''


def source(gate: str = NEW_GATE) -> str:
    return TEMPLATE.replace("GATE_CALL", gate)


class ReplicatedLinear:
    def __init__(self, input_size, output_size, bias=False, quant_config=None, prefix=""):
        self.prefix = prefix
        self.quant_config = quant_config
        self.parameters = {"weight"} if quant_config is None else {"qweight", "qzeros", "scales"}


class GateLinear(ReplicatedLinear):
    pass


def instantiate(text: str, quant_config):
    """Build the fixture's MoE block the way vLLM would, without vLLM."""
    namespace = {"ReplicatedLinear": ReplicatedLinear, "GateLinear": GateLinear}
    exec(compile(text, "<fixture>", "exec"), namespace)
    config = SimpleNamespace(
        model_config=SimpleNamespace(
            hf_text_config=SimpleNamespace(hidden_size=2048, num_experts=512)
        ),
        quant_config=quant_config,
    )
    return namespace["Qwen3NextSparseMoeBlock"](config, prefix="layers.0.mlp")


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.package = self.root / "vllm"
        self.target = self.package / "model_executor/models/qwen3_next.py"
        self.target.parent.mkdir(parents=True)
        self.log = self.root / "modlogs" / "fix-qwen3-next-autoround.log"

    def run_mod(self) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.pop("VLLM_PACKAGE_ROOT", None)
        env["VLLM_PACKAGE_ROOT"] = str(self.package)
        env["MOD_LOGDIR"] = str(self.log.parent)
        return subprocess.run(
            ["bash", str(RUN)], env=env, text=True, capture_output=True,
            cwd=str(self.root), timeout=120, check=False,
        )

    def run_and_log(self) -> tuple[subprocess.CompletedProcess, str]:
        result = self.run_mod()
        return result, self.log.read_text() if self.log.exists() else ""


class ModShape(unittest.TestCase):
    def test_files_exist_and_carry_spdx(self) -> None:
        for path in (RUN, PATCHER_PATH):
            text = path.read_text()
            self.assertTrue(text.startswith("#!"), path)
            self.assertIn("SPDX-License-Identifier: AGPL-3.0-or-later", text, path)

    def test_patcher_compiles(self) -> None:
        compile(PATCHER_PATH.read_text(), str(PATCHER_PATH), "exec")


class AppliesAndVerifies(Harness):
    """The real script, both upstream shapes: patch applied, then verified."""

    def test_both_gate_shapes_get_the_checkpoint_quant_config(self) -> None:
        for gate, constructor in ((OLD_GATE, ReplicatedLinear), (NEW_GATE, GateLinear)):
            with self.subTest(gate=constructor.__name__):
                original = source(gate)
                self.target.write_text(original)
                quant_config = object()
                result, log = self.run_and_log()
                self.assertEqual(0, result.returncode, log + result.stderr)

                patched = self.target.read_text()
                compile(patched, str(self.target), "exec")
                model = instantiate(patched, quant_config)
                self.assertIs(type(model.gate), constructor)
                self.assertIs(model.gate.quant_config, quant_config)
                checkpoint_keys = {
                    "layers.0.mlp.gate." + name for name in ("qweight", "qzeros", "scales")
                }
                parameter_keys = {model.gate.prefix + "." + name for name in model.gate.parameters}
                self.assertLessEqual(checkpoint_keys, parameter_keys)

                # Only the selected router call changed; the shared gate and the
                # unrelated class stay byte-identical.
                before = ast.parse(original)
                after = ast.parse(patched)
                before.body[0].body[0].body[2].value = after.body[0].body[0].body[2].value
                self.assertEqual(ast.dump(before), ast.dump(after))

    def test_second_run_is_idempotent(self) -> None:
        self.target.write_text(source())
        self.assertEqual(0, self.run_mod().returncode)
        patched = self.target.read_text()
        result, log = self.run_and_log()
        self.assertEqual(0, result.returncode, log + result.stderr)
        self.assertIn("already uses", log)
        self.assertEqual(self.target.read_text(), patched)


class PurposeProven(Harness):
    """A guard that cannot fail proves nothing: the stock source must miss."""

    def test_stock_router_has_no_quantized_parameters(self) -> None:
        for gate in (OLD_GATE, NEW_GATE):
            with self.subTest(gate=gate.splitlines()[0]):
                model = instantiate(source(gate), object())
                self.assertNotIn("qweight", model.gate.parameters)

    def test_shared_expert_gate_stays_unquantized(self) -> None:
        self.target.write_text(source())
        self.assertEqual(0, self.run_mod().returncode)
        model = instantiate(self.target.read_text(), object())
        self.assertEqual(model.shared_expert_gate.parameters, {"weight"})


class FailClosed(Harness):
    """Garbage or drift must exit non-zero and write nothing."""

    def assert_refused(self, text: str) -> None:
        self.target.write_text(text)
        result, log = self.run_and_log()
        self.assertNotEqual(0, result.returncode, log)
        self.assertIn("ERROR: cannot enable quantized router gate", log)
        self.assertEqual(self.target.read_text(), text)

    def test_garbage_source_is_refused(self) -> None:
        self.assert_refused("def swapped():  # upstream moved\n    return None\n")

    def test_invalid_python_is_refused(self) -> None:
        self.assert_refused(source() + "\ninvalid syntax!\n")

    def test_anchor_drift_is_refused(self) -> None:
        cases = {
            "missing class": source().replace("Qwen3NextSparseMoeBlock", "RenamedBlock"),
            "missing gate": source().replace("self.gate = GateLinear", "self.router = GateLinear"),
            "unknown constructor": source().replace("self.gate = GateLinear", "self.gate = CustomLinear"),
            "changed dimensions": source().replace("config.num_experts", "config.num_experts + 1"),
            "changed prefix": source().replace('f"{prefix}.gate"', 'f"{prefix}.router"'),
            "changed config binding": source().replace(
                "quant_config = vllm_config.quant_config", "quant_config = None"
            ),
            "dynamic config": source(OLD_GATE.replace("quant_config=None", "quant_config=choose_config()")),
            "keyword expansion": source(NEW_GATE.replace("config.num_experts,", "config.num_experts, **options,")),
            "duplicate gate": source().replace(
                "        self.shared_expert_gate =",
                "        self.gate = GateLinear(config.hidden_size, config.num_experts)\n"
                "        self.shared_expert_gate =",
            ),
            "duplicate config": source(OLD_GATE.replace("quant_config=None,", "quant_config=None, quant_config=None,")),
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                self.assert_refused(text)

    def test_missing_target_stops_mod(self) -> None:
        result, log = self.run_and_log()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("FATAL: cannot enable the quantized router gate", log)


if __name__ == "__main__":
    unittest.main()

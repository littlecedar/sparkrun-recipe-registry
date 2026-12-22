"""Guards for the shipped decision arms.

Content identity is the same contract as every other lane (full-SHA revision,
@sha256 container, every `defaults:` key consumed by a placeholder, the command
consumes the pinned model). On top of that, this lane has two surfaces that are
silent when broken:

  J  JEV-27B is solo (min/max 1) and runs `--logprobs-mode processed_logprobs`:
     its SystemOne surface is completions logprobs, and the lane's instrument
     reads processed (post-sampling-transform) probabilities.
  X  GPU or CPU is explicit: the GPU arm (JEV-27B) declares a consumed
     `gpu_memory_utilization` or bounds residency with a consumed `max_model_len`.

The retired 2026-10-18 arms (Kai, Sol vllm-srun, Nox, kev, laya, d3-edge, JEV-9B
and the JEV-9B co-location probe) live under `attic/decision/`; their receipts
and verdicts are in `attic/decision/ARMS-MANIFEST.md`. The liquidai d1 recipes
moved to `recipes/liquidai/` on 2026-12-16.

The command-side identity rule is the shared one from
`tests/test_explore_new_arms.py`: `{model}` (clef / Sol GGUF / Timestral), or a
hardcoded prepared snapshot path (JEV-27B, per recipes/MECHANICS.md's vLLM
template rule). No PyYAML: the recipes are parsed as text by the parser the lane
guards use, and an empty parse RAISES rather than passing vacuously.

Run:
    uv run python -B -m unittest tests.test_decision_recipes -v
"""

from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path

from tests.test_explore_new_arms import (
    digest_violations,
    foreign_repo_violations,
    model_consumption_violations,
    revision_violations,
    unconsumed,
)
from tests.test_ornith_recipes import parse_text

REPO_ROOT = Path(__file__).resolve().parent.parent
DECISION = REPO_ROOT / "recipes" / "decision"
ATTIC = REPO_ROOT / "attic" / "decision"
RETIRED = {"jev-27b-decision-vllm.yaml"}


def path_for(name: str) -> Path:
    return (ATTIC if name in RETIRED else DECISION) / name

ARMS = (
    "clef-flash-decision-sglang.yaml",
    "sol-2b-decision2-gguf-llamacpp.yaml",
    "jev-27b-decision-vllm.yaml",
    "timestral-209m-forecast-cpu.yaml",
)
JEV = "jev-27b-decision-vllm.yaml"

# A stand-in for the prepared snapshot path sparkrun substitutes for {model}.
STAND_IN_MODEL = "/cache/models--decision-standin/snapshots/" + "0" * 40


def render(r: dict, model: str = STAND_IN_MODEL) -> str:
    """The command as sparkrun renders it: defaults and {model} substituted."""
    rendered = r["command"]
    for key, value in r["defaults"].items():
        rendered = rendered.replace("{" + key + "}", value)
    return rendered.replace("{model}", model)


def launch_token_violations(r: dict, model: str = STAND_IN_MODEL) -> list[str]:
    """The launch contract of sparkrun's validate_runtime_command (models/runtime.py:80-90).

    It shlex-splits the rendered command and accepts the prepared snapshot
    path only as a whole token or as the value of a `key=<path>` token. A path
    glued to shell syntax -- `<path>)` from a printf, `<path>,"` from JSON --
    matches neither, and the launch dies with "serve command does not identify
    the validated model" after the model has already been prepared.
    """
    if "{model}" not in r["command"]:
        return []
    tokens = shlex.split(render(r, model))
    accepted = {t for t in tokens if t == model or t.endswith("=" + model)}
    violations = [f"model path arrives inside {t!r}" for t in tokens
                  if model in t and t not in accepted]
    if not accepted:
        violations.insert(0, "no whole token or key=<path> token carries the prepared model path")
    return violations


def arm(name: str) -> dict:
    path = path_for(name)
    if not path.is_file():
        raise AssertionError(f"missing recipe: {path}")
    return parse_text(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Predicates (negative controls feed these the same mutated text).
# ---------------------------------------------------------------------------

def jev_violations(r: dict) -> list[str]:
    bad: list[str] = []
    for key in ("min_nodes", "max_nodes"):
        if r["top"].get(key) != "1":
            bad.append(f"{key} is {r['top'].get(key)!r}, JEV-27B is solo")
    if "--logprobs-mode processed_logprobs" not in r["command"]:
        bad.append("command does not run --logprobs-mode processed_logprobs")
    if "--device cpu" in r["command"] or "taskset" in r["command"]:
        bad.append("GPU arm runs a CPU execution path")
    return bad


def gpu_violations(r: dict) -> list[str]:
    defaults, command = r["defaults"], r["command"]
    bad: list[str] = []
    if "vllm serve" not in command:
        bad.append("GPU arm does not run vllm serve")
    if "gpu_memory_utilization" in defaults:
        if "{gpu_memory_utilization}" not in command:
            bad.append("declared gpu_memory_utilization is inert")
    elif not (defaults.get("max_model_len") == "32768"
              and "--max-model-len {max_model_len}" in command):
        bad.append(
            "no gpu_memory_utilization and no consumed max_model_len bound: "
            "GPU residency is not deliberate"
        )
    return bad


class LaneArms(unittest.TestCase):
    def test_lane_has_the_shipped_arms(self):
        for name in ARMS:
            self.assertTrue(path_for(name).is_file(), name)

    def test_every_arm_parses_non_empty(self):
        for name in ARMS:
            with self.subTest(arm=name):
                r = arm(name)
                self.assertTrue(r["top"])
                self.assertTrue(r["defaults"])
                self.assertTrue(r["command"])

    def test_empty_parse_raises(self):
        for raw in ("", "# comment only\n", "model: x\n"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_text(raw)


class ContentIdentity(unittest.TestCase):
    def test_revision_is_a_full_sha(self):
        for name in ARMS:
            with self.subTest(arm=name):
                self.assertEqual(revision_violations(arm(name)), [])

    def test_container_is_digest_pinned(self):
        for name in ARMS:
            with self.subTest(arm=name):
                self.assertEqual(digest_violations(arm(name)), [])

    def test_every_defaults_key_is_consumed(self):
        for name in ARMS:
            with self.subTest(arm=name):
                self.assertEqual(unconsumed(arm(name)), [])

    def test_command_consumes_the_pinned_model_all_arms(self):
        for name in ARMS:
            with self.subTest(arm=name):
                self.assertEqual(model_consumption_violations(arm(name)), [])

    def test_no_sibling_repo_id_in_the_command(self):
        for name in ARMS:
            with self.subTest(arm=name):
                self.assertEqual(foreign_repo_violations(arm(name)), [])


class JevIsSoloAndScoresCompletions(unittest.TestCase):
    def test_jev_holds(self):
        self.assertEqual(jev_violations(arm(JEV)), [])


class CpuOrGpuIsExplicit(unittest.TestCase):
    def test_gpu_arm_bounds_gpu_residency(self):
        self.assertEqual(gpu_violations(arm(JEV)), [])


class ModelPathIsALaunchToken(unittest.TestCase):
    """Every arm that takes {model} must survive sparkrun's own token check."""

    def test_consuming_arms_are_the_model_placeholder_users(self):
        consuming = sorted(n for n in ARMS if "{model}" in arm(n)["command"])
        self.assertEqual(consuming, sorted(("clef-flash-decision-sglang.yaml",
                                            "sol-2b-decision2-gguf-llamacpp.yaml",
                                            "timestral-209m-forecast-cpu.yaml")))

    def test_model_path_is_a_whole_token_or_key_value(self):
        for name in ARMS:
            with self.subTest(arm=name):
                self.assertEqual(launch_token_violations(arm(name)), [])


# ---------------------------------------------------------------------------
# Negative controls: each guard above must reject the mutation it exists for.
# Every mutation is applied to the REAL recipe text.
# ---------------------------------------------------------------------------

def mutate(raw: str, old: str, new: str) -> str:
    if old not in raw:
        raise AssertionError(f"mutation target not found in recipe text: {old!r}")
    return raw.replace(old, new, 1)


class NegativeControls(unittest.TestCase):
    def test_dropped_revision_fails_the_pin_guard(self):
        raw = path_for(JEV).read_text(encoding="utf-8")
        raw = re.sub(r"(?m)^model_revision:.*\n", "", raw)
        self.assertTrue(revision_violations(parse_text(raw)))

    def test_unquoted_digest_fails_the_container_guard(self):
        raw = (DECISION / "clef-flash-decision-sglang.yaml").read_text(encoding="utf-8")
        raw = mutate(raw, "@sha256:", ":sha256:")
        self.assertTrue(digest_violations(parse_text(raw)))

    def test_two_node_jev_fails_the_solo_guard(self):
        raw = path_for(JEV).read_text(encoding="utf-8")
        raw = mutate(raw, "min_nodes: 1", "min_nodes: 2")
        self.assertIn("min_nodes is '2', JEV-27B is solo",
                      jev_violations(parse_text(raw)))

    def test_missing_logprobs_mode_fails_the_jev_guard(self):
        raw = path_for(JEV).read_text(encoding="utf-8")
        raw = mutate(raw, "\n  --logprobs-mode processed_logprobs", "")
        self.assertIn("--logprobs-mode processed_logprobs",
                      " ".join(jev_violations(parse_text(raw))))

    def test_unbounded_gpu_arm_fails_the_gpu_guard(self):
        """An unbounded arm is one with a large window AND no declared residency.

        The control strips the `gpu_memory_utilization` key by name rather than anchoring on its
        value: a control that pasted a number would break at the next retune.
        """
        raw = path_for(JEV).read_text(encoding="utf-8")
        raw = mutate(raw, "  max_model_len: 32768", "  max_model_len: 262144")
        raw = re.sub(r"(?m)^\s*gpu_memory_utilization:.*\n", "", raw)
        self.assertIn("GPU residency is not deliberate",
                      " ".join(gpu_violations(parse_text(raw))))

    def test_unreferenced_default_fails_the_consumed_guard(self):
        raw = path_for(JEV).read_text(encoding="utf-8")
        raw = mutate(raw, "  --port {port}\n", "")
        self.assertIn("port", unconsumed(parse_text(raw)))

    def test_sibling_model_fails_the_identity_and_foreign_id_guards(self):
        raw = path_for(JEV).read_text(encoding="utf-8")
        raw = mutate(raw, "model: autotrust/JEV-27B",
                     "model: autotrust/JEV-9B")
        r = parse_text(raw)
        self.assertTrue(model_consumption_violations(r))
        self.assertEqual(foreign_repo_violations(r), ["autotrust/JEV-27B"])

    def test_glued_model_path_fails_the_launch_guard(self):
        raw = (DECISION / "clef-flash-decision-sglang.yaml").read_text(encoding="utf-8")
        raw = mutate(raw, "--model-path {model}", "--model-path {model})")
        violations = launch_token_violations(parse_text(raw))
        self.assertTrue(violations, "the guard accepted a glued model path")
        self.assertIn(f"{STAND_IN_MODEL})", " ".join(violations))


if __name__ == "__main__":
    unittest.main()

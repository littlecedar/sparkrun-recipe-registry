"""The deterministic bullshit score and the screen refusals it drives.

Every rubric row has a firing fixture and a quiet one; the band boundaries are
pinned at 24/25 and 49/50, so moving a weight or a threshold fails here first.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.discovery_quality import band_for, score_candidate
from autofactory.discovery_screen import screen_candidate
from autofactory.models import ItemKind, ItemSource, ItemStatus, Stage
from autofactory.recipe_index import RecipeArm


def _arm(path: str, model: str, *, runtime: str = "vllm", quant: str = "nvfp4") -> RecipeArm:
    return RecipeArm(
        path=path,
        model=model,
        revision="",
        served="",
        family="qwen4",
        archived=False,
        runtime=runtime,
        quant=quant,
    )


def _clean(**overrides: object) -> dict:
    candidate = {
        "title": "Acme 12B",
        "kind": "runtime",
        "source_urls": ["https://github.com/acme/runtime/releases"],
        "license": "apache-2.0",
        "rationale": "a runtime release",
        "quantization": "nvfp4",
    }
    candidate.update(overrides)
    return candidate


def _model(**overrides: object) -> dict:
    candidate = _clean(
        kind="model",
        title="Acme 12B",
        model_repo="acme/acme-12b",
        source_urls=["https://huggingface.co/acme/acme-12b"],
        rationale="NVFP4 weights fit one DGX Spark",
    )
    candidate.update(overrides)
    return candidate


def _codes(candidate: dict, arms: list[RecipeArm] | None = None) -> set[str]:
    return {signal["code"] for signal in score_candidate(candidate, arms or [])["signals"]}


class BandTests(unittest.TestCase):
    def test_boundaries(self) -> None:
        self.assertEqual(band_for(24), "clean")
        self.assertEqual(band_for(25), "caution")
        self.assertEqual(band_for(49), "caution")
        self.assertEqual(band_for(50), "suppressed")
        self.assertEqual(band_for(100), "suppressed")


class RubricTests(unittest.TestCase):
    def test_no_sources(self) -> None:
        self.assertIn("no_sources", _codes(_clean(source_urls=[])))
        self.assertNotIn("no_sources", _codes(_clean()))

    def test_model_without_repo(self) -> None:
        self.assertIn("model_without_repo", _codes(_model(model_repo="")))
        self.assertNotIn("model_without_repo", _codes(_model()))

    def test_model_without_hub_url(self) -> None:
        self.assertIn(
            "model_without_hub_url",
            _codes(_model(source_urls=["https://github.com/acme/acme-12b"])),
        )
        self.assertNotIn("model_without_hub_url", _codes(_model()))

    def test_no_weights_signal(self) -> None:
        self.assertIn(
            "no_weights_signal", _codes(_model(rationale="a new model for the fleet"))
        )
        self.assertNotIn("no_weights_signal", _codes(_model()))

    def test_claim_without_evidence(self) -> None:
        self.assertIn(
            "claim_without_evidence",
            _codes(_model(rationale="beats Qwen4 by 2x; weights are smaller")),
        )
        self.assertNotIn(
            "claim_without_evidence",
            _codes(_model(rationale="beats Qwen4 by 2x; measured in the benchmark")),
        )

    def test_impossible_quant(self) -> None:
        fired = _model(quantization="nvfp4", rationale="the 70B checkpoint is 70 GB of weights")
        self.assertIn("impossible_quant", _codes(fired))
        sane = _model(quantization="nvfp4", rationale="the 70B checkpoint is 35 GB of weights")
        self.assertNotIn("impossible_quant", _codes(sane))

    def test_quant_dtype_conflict(self) -> None:
        self.assertIn(
            "quant_dtype_conflict",
            _codes(_model(quantization="nvfp4", rationale="NVFP4 weights with a BF16 drafter")),
        )
        self.assertIn(
            "quant_dtype_conflict",
            _codes(_model(quantization="mxfp4", rationale="mxfp4 experts with bf16 weights")),
        )
        self.assertNotIn(
            "quant_dtype_conflict",
            _codes(_model(quantization="nvfp4", rationale="NVFP4 weights")),
        )

    def test_a_documented_fp8_fp4_hybrid_is_not_a_dtype_conflict(self) -> None:
        hybrid = _model(
            title="DeepSeek-V4.1-Flash-1214 (official FP8 + FP4-expert, 1M ctx)",
            model_repo="deepseek-ai/DeepSeek-V4.1-Flash-1214",
            quantization="mxfp4",
            rationale="official FP8 weights with FP4 experts, 1M context",
        )
        self.assertNotIn("quant_dtype_conflict", _codes(hybrid))

    def test_license_gap_and_conflict(self) -> None:
        self.assertIn("license_gap", _codes(_model(license="")))
        self.assertIn("license_gap", _codes(_model(license="unknown")))
        self.assertIn("license_conflict", _codes(_model(license="non-commercial research-only")))
        self.assertNotIn("license_conflict", _codes(_model(license="apache-2.0")))

    def test_thin_novelty(self) -> None:
        arm = _arm("recipes/qwen4/shipped.yaml", "Qwen/Qwen4-35B-A3B")
        candidate = _model(title="Qwen4 35B NVFP4", model_repo="acme/qwen4-35b-nvfp4")
        self.assertIn("thin_novelty", _codes(candidate, [arm]))
        justified = dict(candidate, why_not_duplicate="NVFP4 variant")
        self.assertNotIn("thin_novelty", _codes(justified, [arm]))


class ScreenRefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.arm = _arm("recipes/qwen4/shipped.yaml", "Qwen/Qwen4-35B-A3B")
        (self.root / "recipes" / "qwen4").mkdir(parents=True)
        (self.root / "recipes" / "qwen4" / "shipped.yaml").write_text(
            "model: Qwen/Qwen4-35B-A3B\nruntime: vllm\nmetadata:\n  quantization: nvfp4\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _verdict(self, candidate: dict):
        quality = score_candidate(candidate, arms=[self.arm])
        return quality, screen_candidate(
            candidate, arms=[self.arm], items=[], quality=quality
        )

    def test_suppressed_refusal_names_every_signal(self) -> None:
        candidate = {
            "title": "Sketchy",
            "kind": "model",
            "model_repo": "",
            "rationale": "",
            "source_urls": [],
        }
        quality, verdict = self._verdict(candidate)
        self.assertEqual(quality["band"], "suppressed")
        self.assertEqual(verdict.reason, "low_confidence")
        for signal in quality["signals"]:
            self.assertIn(signal["code"], verdict.detail)

    def test_unverified_claim_over_a_shipped_family_is_existing_better(self) -> None:
        candidate = _model(
            title="Qwen4 35B",
            model_repo="acme/qwen4-35b",
            why_not_duplicate="NVFP4 variant",
            rationale="beats the shipped arm by 2x; NVFP4 weights",
        )
        quality, verdict = self._verdict(candidate)
        self.assertLess(quality["score"], 50)
        self.assertEqual(verdict.reason, "existing_better")
        self.assertIn("recipes/qwen4/shipped.yaml", verdict.detail)
        self.assertIn("claim_without_evidence", verdict.detail)

    def test_a_verified_claim_passes(self) -> None:
        candidate = _model(
            title="Qwen4 35B",
            model_repo="acme/qwen4-35b",
            quantization="mxfp4",
            why_not_duplicate="MXFP4 variant",
            rationale="beats the shipped arm by 2x; measured in the benchmark, MXFP4 weights",
        )
        _quality, verdict = self._verdict(candidate)
        self.assertTrue(verdict.accepted, verdict)

    def test_exact_variant_equality_cannot_be_overridden(self) -> None:
        candidate = _model(
            title="Qwen4 35B NVFP4",
            model_repo="acme/qwen4-35b",
            why_not_duplicate="a brand new NVFP4 route",
            quantization="nvfp4",
            runtime_name="vllm",
            source_urls=["https://huggingface.co/acme/qwen4-35b"],
            rationale="NVFP4 weights, measured in the benchmark",
        )
        _quality, verdict = self._verdict(candidate)
        self.assertEqual(verdict.reason, "duplicate_variant")
        self.assertIn("recipes/qwen4/shipped.yaml", verdict.detail)


if __name__ == "__main__":
    unittest.main()

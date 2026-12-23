"""Deterministic Discovery screen: one reason code per rejection, no LLM."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.discovery_quality import score_candidate
from autofactory.discovery_screen import (
    EVIDENCE_SIGNALS,
    FLEET_MAX_TP_NODES,
    FLEET_USABLE_GIB_PER_NODE,
    RUNTIME_OVERHEAD_FACTOR,
    FOUR_BIT_BYTES_PER_PARAM,
    ScreenReportRow,
    minimum_tp_nodes,
    screen_candidate,
    validate_supersede,
)
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.omp_runner import OmpRunResult, OmpRunner
from autofactory.pipeline.discovery import (
    DISCOVERY_PROMPT_BUDGET_CHARS,
    run_discovery_sweep,
)
from autofactory.recipe_census import CENSUS_BUDGET_CHARS, CENSUS_KEEP_ENTRIES
from autofactory.recipe_index import scan_recipe_arms


def _write(root: Path, rel: str, model: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"model: {model}\n", encoding="utf-8")


class _FakeOmp:
    def __init__(self, candidates: list[dict]) -> None:
        self.candidates = candidates

    def run_stage(self, stage: str, **_kwargs: object) -> OmpRunResult:
        return OmpRunResult(ok=True, stage=stage, returncode=0, payload={"candidates": self.candidates})


class DiscoveryScreenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _verdict(self, candidate: dict) -> object:
        return screen_candidate(
            candidate, arms=scan_recipe_arms(self.root), items=self.db.list_items(include_dismissed=True)
        )

    def test_a_previously_refused_key_is_refused(self) -> None:
        verdict = screen_candidate(
            {"title": "again", "kind": "model", "model_repo": "org/refused"},
            arms=[],
            items=[],
            refused={"org/refused"},
        )
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "previously_refused")

    # --- the three owner examples -------------------------------------------------

    def test_superseded_example_names_the_newer_release(self) -> None:
        _write(self.root, "recipes/ds4/deepseek-v4.1-flash-1017.yaml", "deepseek-ai/DeepSeek-V4.1-Flash-1017")
        verdict = self._verdict(
            {
                "title": "DeepSeek-V4-Flash-Vision-Exp NVFP4",
                "kind": "model",
                "model_repo": "deepseek-ai/DeepSeek-V4-Flash-Vision-Exp",
                "quantization": "nvfp4",
            }
        )
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "superseded_by")
        self.assertIn("superseded_by DeepSeek-V4.1-Flash", verdict.detail)

    def test_ring_topology_beats_the_attic_and_names_the_fabric(self) -> None:
        _write(self.root, "recipes/glm/glm-5.3-flash-exl3.yaml", "Mia-AiLab/GLM-5.3-Flash-EXL3-4bpw-TensorFold")
        _write(self.root, "attic/glm/glm-5.3-flash-nvfp4.yaml", "RedHatAI/GLM-5.3-Flash-NVFP4")
        candidate = {
            "title": "GLM-5.3-Flash NVFP4",
            "kind": "model",
            "model_repo": "RedHatAI/GLM-5.3-Flash-NVFP4",
            "quantization": "nvfp4",
            "rationale": "The vendor deploys it on a switchless RiNGSiDE ring.",
        }
        verdict = self._verdict(candidate)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "ring_topology")
        self.assertIn("switchless", verdict.detail)

        # Control: the same model with no ring wording falls through to its attic history.
        candidate.pop("rationale")
        self.assertEqual(self._verdict(candidate).reason, "deprecated_attic")

    def test_exceeds_tp6_shows_the_arithmetic(self) -> None:
        verdict = self._verdict(
            {
                "title": "NVIDIA Kimi-K3.1-Pro 1.42T NVFP4",
                "kind": "model",
                "model_repo": "nvidia/Kimi-K3.1-Pro-NVFP4",
                "quantization": "nvfp4",
            }
        )
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "exceeds_tp6")
        self.assertIn("661.2 GiB", verdict.detail)
        self.assertIn(f"{FLEET_USABLE_GIB_PER_NODE} GiB/node", verdict.detail)
        self.assertIn(f"= {FLEET_MAX_TP_NODES + 1} nodes > {FLEET_MAX_TP_NODES}", verdict.detail)

    def test_tp_arithmetic_is_one_constant_site(self) -> None:
        self.assertEqual(minimum_tp_nodes(12e9), 1)
        self.assertEqual(minimum_tp_nodes(1.42e12), FLEET_MAX_TP_NODES + 1)
        weight_gib = 1.42e12 * FOUR_BIT_BYTES_PER_PARAM / 1024**3
        self.assertGreater(weight_gib * RUNTIME_OVERHEAD_FACTOR / FLEET_USABLE_GIB_PER_NODE, FLEET_MAX_TP_NODES)
        # A model that states TP=8 wins over the size estimate.
        stated = self._verdict(
            {"title": "Tiny-7B TP8 NVFP4", "model_repo": "org/tiny-7b"}
        )
        self.assertEqual((stated.accepted, stated.reason), (False, "exceeds_tp6"))
        self.assertIn("TP=8", stated.detail)

    # --- positive controls --------------------------------------------------------

    def test_a_plausible_small_model_passes(self) -> None:
        verdict = self._verdict(
            {
                "title": "Acme-12B-Instruct NVFP4",
                "kind": "model",
                "model_repo": "acme/Acme-12B-Instruct-NVFP4",
                "quantization": "nvfp4",
                "rationale": "Fits one Spark at 4-bit.",
            }
        )
        self.assertTrue(verdict.accepted)

    def test_attic_only_is_retired_while_a_live_recipe_is_published(self) -> None:
        _write(self.root, "attic/old/retired.yaml", "org/retired-model")
        _write(self.root, "recipes/new/live.yaml", "org/live-model")
        retired = self._verdict({"title": "Retired Model", "model_repo": "org/retired-model"})
        live = self._verdict({"title": "Live Model", "model_repo": "org/live-model"})
        self.assertEqual((retired.accepted, retired.reason), (False, "deprecated_attic"))
        self.assertIn("attic/old/retired.yaml", retired.detail)
        self.assertEqual((live.accepted, live.reason), (False, "already_published"))
        self.assertIn("recipes/new/live.yaml", live.detail)

    # --- pipeline state -----------------------------------------------------------

    def test_in_pipeline_uses_model_or_title_and_retired_is_terminal(self) -> None:
        running = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Pipeline Model",
            model_repo="org/pipeline-model",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        verdict = self._verdict({"title": "Pipeline Model NVFP4", "model_repo": "org/pipeline-model"})
        self.assertEqual((verdict.accepted, verdict.reason), (False, "in_pipeline"))
        self.assertIn(running.id, verdict.detail)

        retired = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Old Model",
            model_repo="org/old-model",
            stage=Stage.RETIRED,
            status=ItemStatus.RETIRED,
        )
        self.assertEqual(retired.stage, Stage.RETIRED)
        self.assertTrue(self._verdict({"title": "Old Model", "model_repo": "org/old-model"}).accepted)

    # --- the sweep never queues a rejected candidate -------------------------------

    def test_sweep_reports_rejections_and_writes_nothing_for_them(self) -> None:
        _write(self.root, "recipes/ds4/deepseek-v4.1-flash-1017.yaml", "deepseek-ai/DeepSeek-V4.1-Flash-1017")
        rejected = {
            "title": "NVIDIA Kimi-K3.1-Pro 1.42T NVFP4",
            "kind": "model",
            "model_repo": "nvidia/Kimi-K3.1-Pro-NVFP4",
        }
        accepted = {
            "title": "Acme-12B-Instruct NVFP4",
            "kind": "model",
            "model_repo": "acme/Acme-12B-Instruct-NVFP4",
            "source_urls": ["https://huggingface.co/acme/Acme-12B-Instruct-NVFP4"],
            "license": "apache-2.0",
            "quantization": "nvfp4",
            "rationale": "NVFP4 weights fit one DGX Spark",
        }
        lines: list[str] = []
        res = run_discovery_sweep(
            self.db,
            _FakeOmp([rejected, accepted]),  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id="disc-screen",
            on_progress=lines.append,
        )
        self.assertTrue(res.ok)
        self.assertEqual([item.model_repo for item in res.discovered], ["acme/Acme-12B-Instruct-NVFP4"])
        self.assertEqual([row.decision for row in res.screen_report], ["rejected", "accepted"])
        self.assertEqual(res.screen_report[0].reason, "exceeds_tp6")
        self.assertTrue(any("screened out: nvidia/Kimi-K3.1-Pro-NVFP4 (exceeds_tp6:" in line for line in lines), lines)
        queued = {item.model_repo for item in self.db.list_items(include_dismissed=True)}
        self.assertNotIn("nvidia/Kimi-K3.1-Pro-NVFP4", queued)

    def test_sweep_rejects_an_exact_shipped_model_even_with_a_why(self) -> None:
        _write(self.root, "recipes/qwen4/shipped.yaml", "Qwen/Qwen4-35B-A3B")
        candidate = {
            "title": "Qwen4 35B A3B",
            "kind": "model",
            "model_repo": "Qwen/Qwen4-35B-A3B",
            "why_not_duplicate": "a new route for the same weights",
        }
        res = run_discovery_sweep(
            self.db,
            _FakeOmp([candidate]),  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id="disc-shipped-exact",
        )
        self.assertEqual(res.discovered, ())
        self.assertEqual(res.screen_report[0].reason, "already_published")
        self.assertEqual(self.db.list_items(include_dismissed=True), [])

    def test_report_row_serializes_for_the_event_payload(self) -> None:
        row = ScreenReportRow("T", "org/m", "rejected", "ring_topology", "switchless")
        self.assertEqual(json.loads(json.dumps(row.to_dict()))["reason"], "ring_topology")


def _write_arm(root: Path, rel: str, model: str, served: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    body = f"model: {model}\n"
    if served:
        body += f"served_model_name: {served}\n"
    path.write_text(body, encoding="utf-8")


class NewerCheckpointTests(unittest.TestCase):
    """A later build of a shipped family needs an accepted supersedes link."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write(
            self.root,
            "recipes/ds4/deepseek-v4.1-flash-1017.yaml",
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
        )
        self.arms = scan_recipe_arms(self.root)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _candidate(self, **overrides: object) -> dict:
        candidate = {
            "title": "DeepSeek-V4.1-Flash-1214 (official FP8 + FP4-expert, 1M ctx)",
            "kind": "model",
            "model_repo": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
            "quantization": "mxfp4",
            "license": "mit",
            "source_urls": ["https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214"],
            "why_not_duplicate": "a later official build of the shipped family",
            "rationale": "beats the shipped 1017 arm by 2x; FP8 weights with FP4 experts",
        }
        candidate.update(overrides)
        return candidate

    def _verdict(self, candidate: dict) -> object:
        quality = score_candidate(candidate, arms=self.arms)
        return screen_candidate(candidate, arms=self.arms, items=[], quality=quality)

    def test_a_newer_checkpoint_requires_a_supersede_link(self) -> None:
        verdict = self._verdict(self._candidate())
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "supersede_required")
        self.assertIn("recipes/ds4/deepseek-v4.1-flash-1017.yaml", verdict.detail)

    def test_a_newer_checkpoint_with_no_evidence_signal_still_requires_a_link(self) -> None:
        candidate = self._candidate(
            rationale="official FP8 weights with FP4 experts, 1M context"
        )
        quality = score_candidate(candidate, arms=self.arms)
        self.assertFalse(
            {signal["code"] for signal in quality["signals"]} & EVIDENCE_SIGNALS,
            quality,
        )
        verdict = screen_candidate(candidate, arms=self.arms, items=[], quality=quality)
        self.assertEqual(verdict.reason, "supersede_required")
        self.assertIn("recipes/ds4/deepseek-v4.1-flash-1017.yaml", verdict.detail)

    def test_an_equal_or_older_checkpoint_still_refuses_existing_better(self) -> None:
        equivalent = self._candidate(model_repo="acme/DeepSeek-V4.1-Flash-1017-weights")
        older = self._candidate(model_repo="acme/DeepSeek-V4.1-Flash-1000")
        for candidate in (equivalent, older):
            verdict = self._verdict(candidate)
            self.assertFalse(verdict.accepted)
            self.assertEqual(verdict.reason, "existing_better", verdict.detail)

    def test_an_equal_or_older_checkpoint_without_signals_still_falls_through(self) -> None:
        rationale = "official FP8 weights with FP4 experts, 1M context"
        equal = self._candidate(
            model_repo="acme/DeepSeek-V4.1-Flash-NVFP4-1017", rationale=rationale
        )
        older = self._candidate(
            model_repo="acme/DeepSeek-V4.1-Flash-1000", rationale=rationale
        )
        for candidate in (equal, older):
            quality = score_candidate(candidate, arms=self.arms)
            self.assertFalse(
                {signal["code"] for signal in quality["signals"]} & EVIDENCE_SIGNALS,
                quality,
            )
            verdict = screen_candidate(
                candidate, arms=self.arms, items=[], quality=quality
            )
            self.assertTrue(verdict.accepted, verdict)


class NewerCheckpointSweepTests(unittest.TestCase):
    """An accepted supersedes link lands a newer checkpoint; without one it is refused."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write_arm(
            self.root,
            "recipes/ds4/deepseek-v4.1-flash-1017.yaml",
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            "deepseek-v4.1-flash",
        )
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.link = {
            "recipe_path": "recipes/ds4/deepseek-v4.1-flash-1017.yaml",
            "served_model_name": "deepseek-v4.1-flash",
            "why": "a later official build of the same family",
        }

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _run(self, candidate: dict, run_id: str):
        card = {
            "title": "DeepSeek-V4.1-Flash-1214 (official FP8 + FP4-expert, 1M ctx)",
            "kind": "model",
            "model_repo": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
            "source_urls": ["https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214"],
            "license": "mit",
            "quantization": "mxfp4",
            "why_not_duplicate": "a later official build of the shipped family",
            "rationale": "beats the shipped 1017 arm by 2x; FP8 weights with FP4 experts",
        }
        card.update(candidate)
        return run_discovery_sweep(
            self.db,
            _FakeOmp([card]),  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id=run_id,
        )

    def test_an_accepted_link_lands_the_newer_checkpoint(self) -> None:
        res = self._run({"supersedes": self.link}, "disc-newer-checkpoint")
        self.assertTrue(res.ok)
        self.assertEqual(len(res.discovered), 1)
        self.assertEqual(res.screen_report[0].decision, "accepted")
        self.assertEqual(res.discovered[0].spec["supersedes"], self.link)

    def test_without_a_link_the_card_is_refused_supersede_required(self) -> None:
        res = self._run({}, "disc-newer-checkpoint-unlinked")
        self.assertTrue(res.ok)
        self.assertEqual(res.discovered, ())
        self.assertEqual(res.screen_report[0].decision, "rejected")
        self.assertEqual(res.screen_report[0].reason, "supersede_required")
        self.assertIn(
            "recipes/ds4/deepseek-v4.1-flash-1017.yaml", res.screen_report[0].detail
        )


class SupersedeValidationTests(unittest.TestCase):
    """One refusal code per rule, first match wins, in the documented order."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write_arm(self.root, "recipes/ds4/old.yaml", "org/old-weights", "deepseek-v4.1-flash")
        _write_arm(self.root, "recipes/ds4/plain.yaml", "org/plain-weights")
        _write_arm(self.root, "attic/ds4/old.yaml", "org/retired-weights", "retired-flash")
        self.arms = scan_recipe_arms(self.root)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.link = {
            "recipe_path": "recipes/ds4/old.yaml",
            "served_model_name": "deepseek-v4.1-flash",
            "why": "new NVFP4 weights behind the same name",
        }

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _verdict(self, link: object, card: dict | None = None, items: tuple = ()) -> object:
        return validate_supersede(
            link,
            card=card if card is not None else {"title": "Replacement"},
            repo_dir=self.root,
            arms=self.arms,
            items=items,
        )

    def test_malformed(self) -> None:
        self.assertEqual(self._verdict("nope").reason, "malformed")
        self.assertEqual(self._verdict({"recipe_path": "recipes/ds4/old.yaml"}).reason, "malformed")

    def test_missing_reason(self) -> None:
        self.assertEqual(self._verdict({**self.link, "why": " "}).reason, "missing_reason")

    def test_wrong_card_kind(self) -> None:
        verdict = self._verdict(self.link, card={"source": "operator"})
        self.assertEqual(verdict.reason, "wrong_card_kind")

    def test_same_path(self) -> None:
        verdict = self._verdict(self.link, card={"recipe_path": "recipes/ds4/old.yaml"})
        self.assertEqual(verdict.reason, "same_path")

    def test_missing_recipe(self) -> None:
        self.assertEqual(
            self._verdict({**self.link, "recipe_path": "recipes/ds4/nope.yaml"}).reason,
            "missing_recipe",
        )

    def test_retired_only(self) -> None:
        verdict = self._verdict(
            {
                "recipe_path": "attic/ds4/old.yaml",
                "served_model_name": "retired-flash",
                "why": "replace it",
            }
        )
        self.assertEqual(verdict.reason, "retired_only")

    def test_no_served_id(self) -> None:
        verdict = self._verdict({**self.link, "recipe_path": "recipes/ds4/plain.yaml"})
        self.assertEqual(verdict.reason, "no_served_id")

    def test_served_mismatch(self) -> None:
        verdict = self._verdict({**self.link, "served_model_name": "other-name"})
        self.assertEqual(verdict.reason, "served_mismatch")

    def test_claimed_elsewhere_ignores_terminal_items(self) -> None:
        live = self.db.create_item(
            kind=ItemKind.MODEL,
            title="First replacement",
            model_repo="org/first",
            spec={"supersedes": dict(self.link)},
        )
        self.assertEqual(self._verdict(self.link, items=(live,)).reason, "claimed_elsewhere")
        retired = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Retired replacement",
            model_repo="org/retired",
            stage=Stage.RETIRED,
            status=ItemStatus.RETIRED,
            spec={"supersedes": dict(self.link)},
        )
        self.assertTrue(self._verdict(self.link, items=(retired,)).accepted)

    def test_a_live_recipe_with_the_matching_served_name_is_accepted(self) -> None:
        verdict = self._verdict(self.link)
        self.assertTrue(verdict.accepted)
        self.assertEqual((verdict.reason, verdict.detail), ("", ""))


class SupersedeSweepTests(unittest.TestCase):
    """The sweep stores an accepted link, refuses a bad one on the landed card."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write_arm(self.root, "recipes/ds4/old.yaml", "org/old-weights", "deepseek-v4.1-flash")
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.link = {
            "recipe_path": "recipes/ds4/old.yaml",
            "served_model_name": "deepseek-v4.1-flash",
            "why": "new NVFP4 weights behind the same name",
        }

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _run(self, candidates: list[dict], run_id: str):
        safe = {
            "source_urls": ["https://huggingface.co/org/new-weights"],
            "license": "apache-2.0",
            "quantization": "nvfp4",
            "rationale": "NVFP4 weights fit one DGX Spark",
        }
        candidates = [{**safe, **candidate} for candidate in candidates]
        return run_discovery_sweep(
            self.db,
            _FakeOmp(candidates),  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id=run_id,
        )

    def test_valid_link_is_stored_and_beats_an_already_published_served_match(self) -> None:
        candidate = {
            # The title is the served name, so the screen's already_published rule fires.
            "title": "deepseek-v4.1-flash",
            "kind": "model",
            "model_repo": "org/new-weights",
            "supersedes": self.link,
        }
        res = self._run([candidate], "disc-supersede-ok")
        self.assertTrue(res.ok)
        self.assertEqual(len(res.discovered), 1)
        self.assertEqual(res.screen_report[0].decision, "accepted")
        spec = res.discovered[0].spec
        self.assertEqual(spec["supersedes"], self.link)
        self.assertNotIn("supersede_refused", spec)

    def test_a_different_served_name_is_refused_and_the_card_lands_unlinked(self) -> None:
        candidate = {
            "title": "Another replacement",
            "kind": "model",
            "model_repo": "org/new-weights",
            "supersedes": {**self.link, "served_model_name": "other-name"},
        }
        res = self._run([candidate], "disc-supersede-mismatch")
        self.assertEqual(len(res.discovered), 1)
        spec = res.discovered[0].spec
        self.assertNotIn("supersedes", spec)
        self.assertEqual(spec["supersede_refused"]["reason"], "served_mismatch")
        self.assertIn("other-name", spec["supersede_refused"]["detail"])

    def test_two_cards_cannot_claim_one_recipe(self) -> None:
        first = {
            "title": "deepseek-v4.1-flash",
            "kind": "model",
            "model_repo": "org/new-weights",
            "supersedes": self.link,
        }
        second = {
            "title": "Another replacement",
            "kind": "model",
            "model_repo": "org/another-weights",
            "source_urls": ["https://huggingface.co/org/another-weights"],
            "supersedes": self.link,
        }
        self.assertEqual(len(self._run([first], "disc-supersede-1").discovered), 1)
        res = self._run([second], "disc-supersede-2")
        self.assertEqual(len(res.discovered), 1)
        spec = res.discovered[0].spec
        self.assertNotIn("supersedes", spec)
        self.assertEqual(spec["supersede_refused"]["reason"], "claimed_elsewhere")
        claims = [
            item
            for item in self.db.list_items(include_dismissed=True)
            if "supersedes" in item.spec
        ]
        self.assertEqual(len(claims), 1)

    def test_the_turn_context_carries_live_arms_path_to_served_name(self) -> None:
        class _CapturingOmp:
            def __init__(self) -> None:
                self.context: dict = {}

            def run_stage(self, stage: str, **kwargs: object) -> OmpRunResult:
                self.context = json.loads(str(kwargs["context_block"]))
                return OmpRunResult(ok=True, stage=stage, returncode=0, payload={"candidates": []})

        omp = _CapturingOmp()
        run_discovery_sweep(
            self.db,
            omp,  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id="disc-live-arms",
        )
        self.assertEqual(
            omp.context["live_arms"], {"recipes/ds4/old.yaml": "deepseek-v4.1-flash"}
        )


class _ReviewOmp:
    """Discovery returns the cards; every later stage returns ``review``."""

    def __init__(self, candidates: list[dict], review: OmpRunResult) -> None:
        self.candidates = candidates
        self.review = review
        self.stages: list[str] = []

    def run_stage(self, stage: str, **_kwargs: object) -> OmpRunResult:
        self.stages.append(stage)
        if stage == "discovery":
            return OmpRunResult(
                ok=True, stage=stage, returncode=0, payload={"candidates": self.candidates}
            )
        return self.review


class SupersedeRoutingTests(unittest.TestCase):
    """A card that supersedes a shipped arm lands as a re-pin candidate."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write_arm(
            self.root,
            "recipes/ds4/deepseek-v4.1-flash-1017.yaml",
            "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            "deepseek-v4.1-flash",
        )
        _write_arm(
            self.root, "recipes/qwen4/shipped.yaml", "Qwen/Qwen4-35B-A3B", "qwen4-35b-instruct"
        )
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.ds4_link = {
            "recipe_path": "recipes/ds4/deepseek-v4.1-flash-1017.yaml",
            "served_model_name": "deepseek-v4.1-flash",
            "why": "a later official build of the same family",
        }

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _sweep(self, omp: object, run_id: str = "disc-routing"):
        return run_discovery_sweep(
            self.db,
            omp,  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id=run_id,
        )

    def _evidence_less_qwen(self) -> dict:
        """A card the screen refuses ``existing_better``: the family ships, no proof."""
        return {
            "title": "Qwen4 35B",
            "kind": "model",
            "model_repo": "acme/qwen4-35b",
            "source_urls": ["https://huggingface.co/acme/qwen4-35b"],
            "license": "apache-2.0",
            "quantization": "nvfp4",
            "why_not_duplicate": "NVFP4 variant",
            "rationale": "beats the shipped arm by 2x; NVFP4 weights",
        }

    def test_an_accepted_link_lands_a_repin_card_at_intake_repin(self) -> None:
        card = {
            "title": "DeepSeek-V4.1-Flash-1214 (official FP8 + FP4-expert, 1M ctx)",
            "kind": "model",
            "model_repo": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
            "source_urls": ["https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214"],
            "license": "mit",
            "quantization": "mxfp4",
            "why_not_duplicate": "a later official build of the shipped family",
            "rationale": "beats the shipped 1017 arm by 2x; FP8 weights with FP4 experts",
            "supersedes": self.ds4_link,
        }
        res = self._sweep(_FakeOmp([card]))

        self.assertEqual(len(res.discovered), 1)
        item = res.discovered[0]
        self.assertEqual(item.kind, ItemKind.REPIN)
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)
        self.assertEqual(item.spec["supersedes"], self.ds4_link)

    def test_a_reviewer_supersede_lands_a_repin_card_at_intake_repin(self) -> None:
        review = OmpRunResult(
            ok=True,
            stage="discovery_screen_review",
            returncode=0,
            payload={
                "decision": "supersede",
                "supersedes": "recipes/qwen4/shipped.yaml",
                "reason": "a newer checkpoint of the shipped arm",
            },
        )
        res = self._sweep(_ReviewOmp([self._evidence_less_qwen()], review))

        self.assertEqual(len(res.discovered), 1)
        item = res.discovered[0]
        self.assertEqual(item.kind, ItemKind.REPIN)
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)
        self.assertEqual(
            item.spec["supersedes"],
            {
                "recipe_path": "recipes/qwen4/shipped.yaml",
                "served_model_name": "qwen4-35b-instruct",
                "why": "a newer checkpoint of the shipped arm",
            },
        )

    def test_a_plain_model_card_still_lands_at_intake_new(self) -> None:
        card = {
            "title": "Acme-12B-Instruct NVFP4",
            "kind": "model",
            "model_repo": "acme/Acme-12B-Instruct-NVFP4",
            "source_urls": ["https://huggingface.co/acme/Acme-12B-Instruct-NVFP4"],
            "license": "apache-2.0",
            "quantization": "nvfp4",
            "rationale": "NVFP4 weights fit one DGX Spark",
        }
        res = self._sweep(_FakeOmp([card]))

        self.assertEqual(len(res.discovered), 1)
        item = res.discovered[0]
        self.assertEqual(item.kind, ItemKind.MODEL)
        self.assertEqual(item.stage, Stage.INTAKE_NEW)

    def test_an_existing_better_refusal_with_a_link_still_refuses(self) -> None:
        card = {
            **self._evidence_less_qwen(),
            "supersedes": {
                "recipe_path": "recipes/qwen4/shipped.yaml",
                "served_model_name": "qwen4-35b-instruct",
                "why": "a newer checkpoint",
            },
        }
        res = self._sweep(_FakeOmp([card]))

        self.assertEqual(res.discovered, ())
        self.assertEqual(res.screen_report[0].reason, "existing_better")
        self.assertEqual(self.db.list_items(include_dismissed=True), [])


class CensusBudgetTests(unittest.TestCase):
    """The injected census is capped; its summary names every omitted row."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write_arm(self.root, "recipes/ds4/old.yaml", "org/old-weights", "deepseek-v4.1-flash")
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    @staticmethod
    def _inflated_census(scale: int) -> dict:
        def queued(index: int) -> dict:
            return {
                "id": f"q{index}",
                "title": f"Queued card {index}",
                "model_repo": f"org/queued-{index}",
                "family": f"queued-family-{index % 20}",
                "quant": "nvfp4",
                "runtime": "sglang",
                "created_at": f"2026-12-{(index % 28) + 1:02d}T00:00:00Z",
            }

        def unlanded(index: int) -> dict:
            return {
                "id": f"u{index}",
                "stage": "pre_production",
                "path": f"recipes/lane/authored-{index}.yaml",
                "family": f"authored-family-{index % 40}",
                "quant": "fp8",
                "runtime": "vllm",
                "created_at": f"2026-11-{(index % 28) + 1:02d}T00:00:00Z",
            }

        def recipe(index: int) -> dict:
            return {
                "path": f"recipes/lane/arm-{index}.yaml",
                "status": "shipped",
                "lane": "lane",
                "family": f"shipped-family-{index % 300}",
                "quant": "nvfp4",
                "runtime": "sglang",
                "model_params": "35b",
                "model": f"org/model-{index}",
            }

        recipes = [recipe(index) for index in range(256 * scale)]
        queued_rows = [queued(index) for index in range(63 * scale)]
        unlanded_rows = [unlanded(index) for index in range(674 * scale)]
        families = [
            {
                "family": f"shipped-family-{index}",
                "shipped": 1,
                "attic": 0,
                "quants": ["nvfp4"],
                "runtimes": ["sglang"],
                "sizes": ["35b"],
                "shipped_path": f"recipes/lane/arm-{index}.yaml",
            }
            for index in range(256)
        ]
        return {
            "snapshot": {
                "version": 1,
                "source_commit": "",
                "recipes": recipes,
                "families": families,
                "aggregates": {"by_lane": {}},
                "counts": {"recipes": len(recipes), "families": len(families)},
            },
            "queued": queued_rows,
            "unlanded": unlanded_rows,
            "counts": {
                "recipes": len(recipes),
                "queued": len(queued_rows),
                "unlanded": len(unlanded_rows),
            },
            "stale": False,
        }

    def test_an_inflated_census_is_summarised_with_an_omitted_count(self) -> None:
        class _CapturingOmp:
            block = ""

            def run_stage(self, stage: str, **kwargs: object) -> OmpRunResult:
                self.block = str(kwargs["context_block"])
                return OmpRunResult(
                    ok=True, stage=stage, returncode=0, payload={"candidates": []}
                )

        omp = _CapturingOmp()
        census_in = self._inflated_census(10)
        with mock.patch(
            "autofactory.pipeline.discovery.live_census", return_value=census_in
        ):
            res = run_discovery_sweep(
                self.db,
                omp,  # type: ignore[arg-type]
                repo_dir=self.root,
                transcript_dir=self.root / "t",
                run_id="disc-census-budget",
            )

        self.assertTrue(res.ok, res.error)
        census = json.loads(omp.block)["census"]
        self.assertLessEqual(
            len(json.dumps({"census": census}, indent=2, sort_keys=True)),
            CENSUS_BUDGET_CHARS,
        )
        self.assertLessEqual(len(census["queued"]), CENSUS_KEEP_ENTRIES)
        self.assertLessEqual(len(census["unlanded"]), CENSUS_KEEP_ENTRIES)
        marker = census["summarised"]["marker"]
        self.assertIn(
            f"{len(census_in['queued']) - len(census['queued'])} of "
            f"{len(census_in['queued'])} queued",
            marker,
        )
        self.assertIn(
            f"{len(census_in['unlanded']) - len(census['unlanded'])} of "
            f"{len(census_in['unlanded'])} unlanded",
            marker,
        )
        # Totals stay honest even though the detail was dropped.
        self.assertEqual(census["counts"], census_in["counts"])
        self.assertIn("by_family", census["summarised"]["unlanded"])
        self.assertIn("fp8", census["summarised"]["unlanded"]["by_quant"])

    def test_an_oversized_prompt_fails_with_the_measured_size_and_budget(self) -> None:
        res = run_discovery_sweep(
            self.db,
            OmpRunner(omp_bin="/nonexistent/omp"),
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id="disc-over-budget",
            focus_hint="x" * (DISCOVERY_PROMPT_BUDGET_CHARS + 1),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_class, "prompt_over_budget")
        self.assertIn("assembled prompt is", res.error)
        self.assertIn(f"{DISCOVERY_PROMPT_BUDGET_CHARS}-char budget", res.error)


def _write_feature_arm(
    root: Path,
    rel: str,
    *,
    model: str,
    runtime: str,
    vector_repo: str,
    vector_revision: str,
    vector_label: str = "GLP-L40",
) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "recipe_version: \"2\"\n"
        f"model: {model}\n"
        f"model_revision: {'a' * 40}\n"
        f"runtime: {runtime}\n"
        "distribution_config:\n"
        "  models:\n"
        "    entries:\n"
        f"      - name: {model}\n"
        f"        revision: {'a' * 40}\n"
        f"      - name: {vector_repo}\n"
        f"        revision: {vector_revision}\n"
        "env:\n"
        f"  GLP_REPO: {vector_repo}\n"
        f"  GLP_REVISION: {vector_revision}\n"
        "  WEIGHTLESS_STEER_PATH: /cache/runtime/glp/vector.gguf\n"
        "  WEIGHTLESS_STEER_MODEL: deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless\n"
        "mods:\n"
        "  - \"mods/glp-vector-stage\"\n"
        "defaults:\n"
        "  steered_model_name: deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless\n"
        "description: >-\n"
        f"  Shipped weightless steering arm with {vector_label} GLP vector.\n"
    )
    path.write_text(body, encoding="utf-8")


class CapabilityScreenTests(unittest.TestCase):
    VECTOR = "msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40"
    VECTOR_REV = "6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2"
    LIVE = "recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"
    ATTIC = "attic/ds4/zz-deepseek-v4.1-flash-1214-sglang-weightless.yaml"

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        _write_feature_arm(
            self.root,
            self.LIVE,
            model="deepseek-ai/DeepSeek-V4.1-Flash-1214",
            runtime="flare-glp",
            vector_repo=self.VECTOR,
            vector_revision=self.VECTOR_REV,
        )
        self.duplicate = {
            "title": (
                "weightless-steer GLP v3 vLLM plugin with "
                "DeepSeek-V4.1-Flash-1214 GLP-L40 vector"
            ),
            "kind": "runtime",
            "model_repo": "",
            "model_revision": "",
            "runtime_name": "vllm",
            "license": "mit",
            "quantization": "unknown",
            "source_urls": [
                "https://github.com/msuiche/weightless",
                "https://weightle.ss/",
                f"https://huggingface.co/{self.VECTOR}",
            ],
            "why_not_duplicate": (
                "Adds the weightless-steer vLLM boot plugin (projective refusal "
                "steering, sub-MB vector, no weight redistribution) and the first GLP "
                "vector for the newer 1214 checkpoint (v3, L1-30, thinking on/off); "
                "existing entry only points at the site/earlier vectors."
            ),
            "rationale": "Adds vLLM plugin for 1214 GLP-L40 vector.",
        }

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _arms(self):
        return scan_recipe_arms(self.root)

    def _verdict(self, candidate: dict):
        return screen_candidate(
            candidate,
            arms=self._arms(),
            items=self.db.list_items(include_dismissed=True),
            quality=score_candidate(candidate, arms=self._arms()),
        )

    def _sweep(self, candidate: dict, run_id: str = "cap-sweep"):
        return run_discovery_sweep(
            self.db,
            _FakeOmp([candidate]),  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id=run_id,
        )

    def test_exact_duplicate_candidate_is_rejected_and_creates_nothing(self) -> None:
        verdict = self._verdict(self.duplicate)
        self.assertFalse(verdict.accepted)
        self.assertIn(verdict.reason, {"already_published", "duplicate_capability"})
        self.assertIn(self.LIVE, verdict.detail)
        res = self._sweep(self.duplicate)
        self.assertTrue(res.ok)
        self.assertEqual(res.discovered, ())
        self.assertEqual(res.screen_report[0].decision, "rejected")
        self.assertIn(
            res.screen_report[0].reason, {"already_published", "duplicate_capability"}
        )
        self.assertEqual(self.db.list_items(include_dismissed=True), [])

    def test_empty_model_repo_feature_card_matches_capability_without_vector_url(self) -> None:
        candidate = {
            **self.duplicate,
            "source_urls": [
                "https://github.com/msuiche/weightless",
                "https://weightle.ss/",
            ],
        }
        verdict = self._verdict(candidate)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "duplicate_capability")
        self.assertIn(self.LIVE, verdict.detail)
        self.assertIn("claims a new vector and checkpoint", verdict.detail)

        # Negative control: a plain repo-less runtime release still passes.
        plain = {
            "title": "Hyperflare Inference v0.7.2",
            "kind": "runtime",
            "model_repo": "",
            "runtime_name": "other",
            "license": "apache-2.0",
            "rationale": "GB10-native runtime release.",
            "source_urls": [
                "https://github.com/NVIDIA/hyperflare-inference/releases"
            ],
        }
        self.assertTrue(self._verdict(plain).accepted)

    def test_feature_candidate_matches_attic_capability(self) -> None:
        (self.root / self.LIVE).unlink()
        _write_feature_arm(
            self.root,
            self.ATTIC,
            model="deepseek-ai/DeepSeek-V4.1-Flash-1214",
            runtime="sglang",
            vector_repo=self.VECTOR,
            vector_revision=self.VECTOR_REV,
        )
        candidate = {
            **self.duplicate,
            "source_urls": [
                "https://github.com/msuiche/weightless",
                "https://weightle.ss/",
            ],
        }
        verdict = self._verdict(candidate)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "deprecated_attic")
        self.assertIn(self.ATTIC, verdict.detail)

    def test_feature_candidate_requires_structured_identity(self) -> None:
        vague = {
            "title": "weightless steering plugin update",
            "kind": "runtime",
            "model_repo": "",
            "runtime_name": "vllm",
            "license": "mit",
            "rationale": "adds steering.",
            "source_urls": ["https://github.com/msuiche/weightless"],
        }
        verdict = self._verdict(vague)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "identity_required")
        self.assertIn("missing:", verdict.detail)
        ambiguous = {
            **self.duplicate,
            "title": (
                "weightless steering plugin for DeepSeek-V4.1-Flash-1214 "
                "and Acme-V2-Flash-1315"
            ),
            "source_urls": [
                "https://github.com/msuiche/weightless",
                "https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40",
                "https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L50",
            ],
            "why_not_duplicate": "new vector",
        }
        ambiguous_verdict = self._verdict(ambiguous)
        self.assertFalse(ambiguous_verdict.accepted)
        self.assertEqual(ambiguous_verdict.reason, "identity_required")

    def test_all_source_urls_are_compared_against_live_items(self) -> None:
        existing = self.db.create_item(
            kind=ItemKind.RUNTIME,
            title="Known lead",
            model_repo="",
            spec={"source_urls": ["https://example.com/lead"]},
        )
        candidate = {
            "title": "Different title",
            "kind": "runtime",
            "model_repo": "",
            "runtime_name": "other",
            "license": "apache-2.0",
            "rationale": "runtime release.",
            "source_urls": [
                "https://github.com/new-project/runtime/releases",
                "https://example.com/lead",
            ],
        }
        verdict = self._verdict(candidate)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "in_pipeline")
        self.assertIn(existing.id, verdict.detail)

    def test_free_text_why_not_duplicate_is_not_a_bypass(self) -> None:
        _write_feature_arm(
            self.root,
            "recipes/qwen4/shipped.yaml",
            model="Qwen/Qwen4-35B-A3B",
            runtime="vllm",
            vector_repo="",
            vector_revision="",
        )
        # Remove the feature wording so this is a plain family candidate.
        (self.root / "recipes/qwen4/shipped.yaml").write_text(
            "model: Qwen/Qwen4-35B-A3B\nruntime: vllm\nmetadata:\n  quantization: nvfp4\n",
            encoding="utf-8",
        )
        candidate = {
            "title": "Qwen4 35B",
            "kind": "model",
            "model_repo": "acme/qwen4-35b",
            "quantization": "nvfp4",
            "license": "mit",
            "source_urls": ["https://huggingface.co/acme/qwen4-35b"],
            "why_not_duplicate": "a brand new route for the same weights",
            "rationale": "measured in the benchmark; NVFP4 weights.",
        }
        verdict = self._verdict(candidate)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "already_published")
        self.assertIn("proves no new", verdict.detail)

        control = {
            **candidate,
            "quantization": "mxfp4",
            "why_not_duplicate": "new MXFP4 quantization",
            "rationale": "measured in the benchmark; MXFP4 weights.",
        }
        self.assertTrue(self._verdict(control).accepted)

    def test_new_runtime_route_goes_to_an_owner_gate_not_an_asset(self) -> None:
        candidate = {
            **self.duplicate,
            "model_repo": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
            "source_urls": [
                "https://github.com/msuiche/weightless",
                "https://weightle.ss/",
            ],
            "why_not_duplicate": (
                "New vLLM runtime route for the already-served 1214 GLP-L40 vector"
            ),
        }
        verdict = self._verdict(candidate)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "owner_gate_required")
        self.assertIn(self.LIVE, verdict.detail)

        res = self._sweep(candidate)
        self.assertTrue(res.ok)
        self.assertEqual(len(res.discovered), 1)
        item = res.discovered[0]
        self.assertEqual((item.stage, item.status), (Stage.INTAKE_NEW, ItemStatus.AWAITING_APPROVAL))
        self.assertEqual(res.screen_report[0].reason, "owner_gate_required")
        self.assertIn("owner_gate_required", item.spec)
        pending = self.db.list_gates(item_id=item.id)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].status.value, "pending")
        from autofactory import gates as gate_helpers

        self.assertEqual(gate_helpers.classify_gate(pending[0]), "owner")
        self.assertEqual(self.db.list_items(kind=ItemKind.ASSET), [])

    def test_genuinely_new_model_and_vector_passes(self) -> None:
        candidate = {
            **self.duplicate,
            "title": (
                "weightless-steer GLP v3 plugin with Acme-V2-Flash-1315 GLP-L50 vector"
            ),
            "model_repo": "acme/Acme-V2-Flash-1315",
            "source_urls": [
                "https://huggingface.co/msuiche/Acme-V2-Flash-1315-GLP-L50"
            ],
            "why_not_duplicate": "New model and new GLP-L50 vector",
        }
        self.assertTrue(self._verdict(candidate).accepted)
        res = self._sweep(candidate, "cap-new")
        self.assertTrue(res.ok)
        self.assertEqual(len(res.discovered), 1)
        self.assertEqual(res.discovered[0].stage, Stage.INTAKE_NEW)
        self.assertEqual(self.db.list_gates(), [])


if __name__ == "__main__":
    unittest.main()

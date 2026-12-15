"""Adjudication of deterministic screen refusals: one bounded turn, fail-closed."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from autofactory import intake
from autofactory.db import FactoryDB
from autofactory.discovery_quality import score_candidate
from autofactory.models import ItemKind, ItemSource, ItemStatus, Stage, Track
from autofactory.omp_runner import OmpRunResult, OmpSchemaError, validate_stage_payload
from autofactory.pipeline.discovery import run_discovery_sweep
from autofactory.recipe_index import scan_recipe_arms


LIVE_RECIPE = "recipes/qwen4/shipped.yaml"


def _recipe(root: Path, rel: str, model: str, served: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    body = f"model: {model}\n"
    if served:
        body += f"served_model_name: {served}\n"
    body += "metadata:\n  quantization: nvfp4\n  context_length: 32768\n"
    path.write_text(body, encoding="utf-8")


def _existing_better(model_repo: str = "acme/qwen4-35b") -> dict:
    """A card the screen refuses `existing_better`: a shipped family plus a bare claim."""
    return {
        "title": "Qwen4 35B",
        "kind": "model",
        "model_repo": model_repo,
        "source_urls": [f"https://huggingface.co/{model_repo}"],
        "license": "apache-2.0",
        "quantization": "nvfp4",
        "why_not_duplicate": "NVFP4 variant",
        "rationale": "beats the shipped arm by 2x; NVFP4 weights",
    }


class _ReviewOmp:
    """Discovery returns the candidate list; every review stage returns the next result."""

    def __init__(self, candidates: list[dict], *reviews: OmpRunResult) -> None:
        self.candidates = candidates
        self.reviews = list(reviews)
        self.stages: list[str] = []
        self.contexts: list[str] = []

    def run_stage(self, stage: str, **kwargs: object) -> OmpRunResult:
        self.stages.append(stage)
        if stage == "discovery":
            return OmpRunResult(
                ok=True,
                stage=stage,
                returncode=0,
                payload={"candidates": self.candidates},
                cost_usd=0.5,
            )
        self.contexts.append(str(kwargs.get("context_block") or ""))
        return self.reviews.pop(0)


def _review(**payload: object) -> OmpRunResult:
    body = {"decision": "reject", "supersedes": "", "reason": "the screen is right"}
    body.update(payload)
    return OmpRunResult(
        ok=True,
        stage="discovery_screen_review",
        returncode=0,
        payload=body,
        cost_usd=0.02,
        model="deepseek-flash",
        raw_text='{"decision": "..."}',
    )


def _failed(error_class: str = "schema_error", raw: str = "no json here") -> OmpRunResult:
    return OmpRunResult(
        ok=False,
        stage="discovery_screen_review",
        returncode=0,
        raw_text=raw,
        error_class=error_class,
        error_detail="no JSON object in the assistant text",
        cost_usd=0.01,
    )


class ScreenRefusalReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        _recipe(self.root, LIVE_RECIPE, "Qwen/Qwen4-35B-A3B", "qwen4-35b-instruct")
        self.lines: list[str] = []

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _sweep(self, omp: _ReviewOmp, **kwargs: object):
        return run_discovery_sweep(
            self.db,
            omp,  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id="disc-review",
            on_progress=self.lines.append,
            **kwargs,
        )

    def _queued(self) -> list[str]:
        return [item.model_repo for item in self.db.list_items(include_dismissed=True)]

    def test_admit_overrides_existing_better_and_the_card_proceeds(self) -> None:
        omp = _ReviewOmp([_existing_better()], _review(decision="admit", reason="the claim is in the card"))
        res = self._sweep(omp)

        self.assertEqual(omp.stages, ["discovery", "discovery_screen_review"])
        self.assertEqual(self._queued(), ["acme/qwen4-35b"])
        self.assertEqual([row.decision for row in res.screen_report], ["accepted"])
        self.assertEqual(len(res.reviews), 1)
        self.assertEqual(res.reviews[0]["decision"], "admit")
        self.assertEqual(res.reviews[0]["screen_reason"], "existing_better")
        self.assertEqual(res.reviews[0]["model"], "deepseek-flash")
        card = self.db.list_items(include_dismissed=True)[0]
        self.assertEqual(card.spec["screen_review"]["decision"], "admit")
        self.assertEqual(card.spec["screen_review"]["screen_reason"], "existing_better")
        self.assertEqual(set(res.reviews[0]), {
            "card_key", "screen_reason", "decision", "reason", "model",
            "cost_usd", "duration_s", "supersedes",
        })
        # The reviewer's cost lands in the sweep's own total.
        self.assertAlmostEqual(res.cost_usd, 0.52)
        self.assertTrue(any(line.startswith("screen review:") for line in self.lines), self.lines)

    def test_supersede_attaches_the_hint_to_the_card(self) -> None:
        omp = _ReviewOmp(
            [_existing_better()],
            _review(
                decision="supersede",
                supersedes=LIVE_RECIPE,
                reason="a newer checkpoint of the shipped arm",
            ),
        )
        res = self._sweep(omp)

        item = self.db.list_items(include_dismissed=True)[0]
        self.assertEqual(
            item.spec["supersedes"],
            {
                "recipe_path": LIVE_RECIPE,
                "served_model_name": "qwen4-35b-instruct",
                "why": "a newer checkpoint of the shipped arm",
            },
        )
        self.assertEqual(res.reviews[0]["supersedes"], LIVE_RECIPE)
        self.assertEqual(res.reviews[0]["decision"], "supersede")

    def test_supersede_naming_an_unknown_arm_keeps_the_refusal(self) -> None:
        omp = _ReviewOmp(
            [_existing_better()],
            _review(decision="supersede", supersedes="recipes/fake/arm.yaml"),
        )
        res = self._sweep(omp)

        self.assertEqual(self._queued(), [])
        self.assertEqual(res.screen_report[0].reason, "existing_better")
        self.assertIn("named no shipped arm", res.reviews[0]["reason"])
        self.assertIn("review: named no shipped arm", res.screen_report[0].detail)

    def test_reject_keeps_the_refusal_with_the_review_prefix(self) -> None:
        omp = _ReviewOmp([_existing_better()], _review(decision="reject", reason="no evidence at all"))
        res = self._sweep(omp)

        self.assertEqual(self._queued(), [])
        self.assertEqual(res.screen_report[0].decision, "rejected")
        self.assertEqual(res.screen_report[0].reason, "existing_better")
        self.assertTrue(
            res.screen_report[0].detail.startswith("review: no evidence at all; screen: "),
            res.screen_report[0].detail,
        )
        self.assertIn("recipes/qwen4/shipped.yaml", res.screen_report[0].detail)

    def test_unparseable_review_falls_back_to_the_refusal(self) -> None:
        omp = _ReviewOmp([_existing_better()], _failed())
        res = self._sweep(omp)

        self.assertEqual(self._queued(), [])
        self.assertEqual(res.screen_report[0].reason, "existing_better")
        self.assertTrue(res.screen_report[0].detail.startswith("review: schema_error:"))
        self.assertEqual(res.reviews[0]["decision"], "reject")
        self.assertEqual(res.reviews[0]["raw_tail"], "no json here")

    def test_the_cap_stops_further_reviews(self) -> None:
        cards = [_existing_better(f"acme/qwen4-{n}") for n in range(4)]
        omp = _ReviewOmp(cards, *[_review(decision="reject") for _ in range(2)])
        res = self._sweep(omp, review_per_sweep=2)

        self.assertEqual(omp.stages.count("discovery_screen_review"), 2)
        self.assertEqual(len(res.reviews), 2)
        self.assertEqual(
            [line for line in self.lines if line.startswith("review_skipped: cap")],
            ["review_skipped: cap (acme/qwen4-2 existing_better)",
             "review_skipped: cap (acme/qwen4-3 existing_better)"],
        )
        self.assertEqual(self._queued(), [])

    def test_an_in_pipeline_refusal_makes_no_reviewer_call(self) -> None:
        self.db.create_item(
            kind=ItemKind.MODEL,
            title="Qwen4 35B",
            model_repo="acme/qwen4-35b",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={"source": "discovery"},
        )
        omp = _ReviewOmp([_existing_better()])
        res = self._sweep(omp)

        self.assertEqual(omp.stages, ["discovery"])
        self.assertEqual(res.reviews, ())
        self.assertEqual(res.screen_report[0].reason, "in_pipeline")

    def test_the_reviewer_prompt_carries_the_family_arm(self) -> None:
        omp = _ReviewOmp([_existing_better()], _review(decision="reject"))
        self._sweep(omp)

        prompt = omp.contexts[0]
        self.assertIn(LIVE_RECIPE, prompt)
        self.assertIn('"model_revision"', prompt)
        self.assertIn('"context": "32768"', prompt)
        self.assertIn('"screen"', prompt)
        self.assertIn("claim_without_evidence", prompt)
        self.assertIn('"census"', prompt)


class IntakeExemptionTests(unittest.TestCase):
    """The intake screen re-run must not destroy a card the reviewer admitted."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        _recipe(self.root, LIVE_RECIPE, "Qwen/Qwen4-35B-A3B", "qwen4-35b-instruct")

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _card(self, review: dict) -> object:
        candidate = _existing_better()
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="Qwen4 35B",
            model_repo="acme/qwen4-35b",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={
                "source": "discovery",
                "quantization": "nvfp4",
                "license": "apache-2.0",
                "source_urls": ["https://huggingface.co/acme/qwen4-35b"],
                "why_not_duplicate": "NVFP4 variant",
                "rationale": "beats the shipped arm by 2x; NVFP4 weights",
                "quality": score_candidate(
                    candidate, arms=scan_recipe_arms(self.root)
                ),
                "screen_review": review,
            },
        )

    def _verdict(self, item: object):
        return intake._screen(
            item,
            repo_dir=self.root,
            arms=scan_recipe_arms(self.root),
            items=[],
            refused=set(),
        )

    def test_a_recorded_admit_survives_the_intake_screen(self) -> None:
        item = self._card({"decision": "admit", "screen_reason": "existing_better"})
        self.assertTrue(self._verdict(item).accepted)

    def test_a_review_of_another_reason_is_no_excuse(self) -> None:
        item = self._card({"decision": "admit", "screen_reason": "low_confidence"})
        verdict = self._verdict(item)
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "existing_better")


class ScreenReviewPayloadTests(unittest.TestCase):
    def test_the_three_decisions_validate(self) -> None:
        for payload in (
            {"decision": "admit", "supersedes": "", "reason": "the claim is cited"},
            {"decision": "supersede", "supersedes": LIVE_RECIPE, "reason": "newer checkpoint"},
            {"decision": "reject", "reason": "no evidence"},
        ):
            self.assertEqual(
                validate_stage_payload("discovery_screen_review", dict(payload)), payload
            )

    def test_anything_outside_the_contract_is_refused(self) -> None:
        for payload in (
            {"decision": "ship", "reason": "why not"},
            {"decision": "admit", "reason": ""},
            {"decision": "admit", "supersedes": LIVE_RECIPE, "reason": "only for supersede"},
            {"decision": "supersede", "supersedes": "", "reason": "needs a path"},
            {"decision": "reject", "reason": "x" * 401},
        ):
            with self.assertRaises(OmpSchemaError, msg=payload):
                validate_stage_payload("discovery_screen_review", dict(payload))


if __name__ == "__main__":
    unittest.main()

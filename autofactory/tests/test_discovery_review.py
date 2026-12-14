"""Per-card Discovery review: one bounded turn, guarded writes, immediate reject."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemSource, ItemStatus, Stage, Track
from autofactory.omp_runner import OmpRunResult
from autofactory.pipeline.discovery import (
    REVIEW_CONTENT_KEYS,
    run_discovery_review,
)


LIVE_RECIPE = "recipes/sglang/qwen3-32b.yaml"


def _recipe(root: Path, rel: str, model: str, served: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"model: {model}\nserved_model_name: {served}\n", encoding="utf-8"
    )


class _FakeOmp:
    def __init__(self, *results: OmpRunResult) -> None:
        self.results = list(results)
        self.stages: list[str] = []

    def transcript_path(self, stage: str, run_id: str, transcript_dir: Path) -> Path:
        return Path(transcript_dir) / f"{stage}-{run_id}.jsonl"

    def run_stage(self, stage: str, **_kwargs: object) -> OmpRunResult:
        self.stages.append(stage)
        return self.results.pop(0)


def _ok(payload: dict) -> OmpRunResult:
    return OmpRunResult(ok=True, stage="discovery_review", returncode=0, payload=payload, cost_usd=0.12)


def _accepted(**overrides: object) -> dict:
    payload = {
        "verdict": "accepted",
        "reason": "checked the model card and the live arm",
        "rationale": "4-bit weights fit one node with room to spare",
        "existing_recipe": LIVE_RECIPE,
        "why_not_duplicate": "no fp4 variant ships today",
        "evidence": ["https://huggingface.co/org/qwen3", LIVE_RECIPE],
    }
    payload.update(overrides)
    return payload


class DiscoveryReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        _recipe(self.root, LIVE_RECIPE, "Qwen/Qwen3-32B", "qwen3-32b")

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _card(self, **spec_overrides: object):
        spec = {
            "source": "discovery",
            "quantization": "nvfp4",
            "license": "apache-2.0",
            "source_urls": ["https://huggingface.co/org/qwen3"],
            "rationale": "old rationale",
            "existing_recipe": "recipes/old.yaml",
            "why_not_duplicate": "old why",
            "extra_key": {"nested": [1, 2]},
        }
        spec.update(spec_overrides)
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="Qwen3 NVFP4",
            model_repo="org/qwen3",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec=spec,
        )

    def _run(self, omp: _FakeOmp, item, **kwargs):
        return run_discovery_review(
            self.db,
            omp,
            item,
            repo_dir=self.root,
            transcript_dir=self.root / "sessions",
            **kwargs,
        )

    def _events(self, event_type: str) -> list:
        return self.db.list_recent_events(
            entity_type="item", event_type=event_type, limit=10
        )

    def _content(self, item) -> dict:
        return {k: item.spec.get(k) for k in REVIEW_CONTENT_KEYS}

    # ---- accept -------------------------------------------------------------

    def test_accept_writes_only_the_three_keys_and_audits_before_after(self) -> None:
        card = self._card()
        before = dict(card.spec)
        result = self._run(_FakeOmp(_ok(_accepted())), card, actor="alice")

        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.verdict, "accepted")
        updated = self.db.get_item(card.id)
        self.assertEqual(updated.spec["rationale"], "4-bit weights fit one node with room to spare")
        self.assertEqual(updated.spec["existing_recipe"], LIVE_RECIPE)
        self.assertEqual(updated.spec["why_not_duplicate"], "no fp4 variant ships today")

        untouched_before = {
            k: v for k, v in before.items() if k not in REVIEW_CONTENT_KEYS and k != "review_request"
        }
        untouched_after = {
            k: v
            for k, v in updated.spec.items()
            if k not in REVIEW_CONTENT_KEYS and k != "review_request"
        }
        self.assertEqual(untouched_before, untouched_after)
        self.assertEqual(updated.spec["extra_key"], {"nested": [1, 2]})

        request = updated.spec["review_request"]
        self.assertEqual(request["state"], "reviewed")
        self.assertEqual(request["verdict"], "accepted")
        self.assertEqual(request["requested_by"], "alice")

        events = self._events("discovery.review_applied")
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertEqual(payload["verdict"], "accepted")
        self.assertEqual(payload["applied_by"], "alice")
        self.assertTrue(payload["applied_at"])
        self.assertEqual(payload["before"], self._content(card))
        self.assertEqual(
            payload["after"],
            {
                "rationale": updated.spec["rationale"],
                "existing_recipe": LIVE_RECIPE,
                "why_not_duplicate": updated.spec["why_not_duplicate"],
            },
        )
        self.assertEqual(payload["evidence"], _accepted()["evidence"])

    def test_accept_clears_already_ships_when_nothing_live_covers_it(self) -> None:
        card = self._card()
        result = self._run(
            _FakeOmp(_ok(_accepted(existing_recipe="", why_not_duplicate=""))), card
        )
        self.assertTrue(result.ok, result.error)
        updated = self.db.get_item(card.id)
        self.assertNotIn("existing_recipe", updated.spec)
        self.assertNotIn("why_not_duplicate", updated.spec)

    # ---- write guards -------------------------------------------------------

    def test_unknown_existing_recipe_is_a_refusal_that_changes_nothing(self) -> None:
        card = self._card()
        before = self._content(card)
        result = self._run(
            _FakeOmp(_ok(_accepted(existing_recipe="recipes/not-live.yaml"))), card
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_class, "guard_refused")
        updated = self.db.get_item(card.id)
        self.assertEqual(self._content(updated), before)
        request = updated.spec["review_request"]
        self.assertEqual(request["state"], "failed")
        self.assertEqual(request["count"], 1)
        self.assertIn("not a scanned live arm", request["error"])

    def test_hygiene_failure_is_a_refusal(self) -> None:
        card = self._card()
        private = "10" + ".0.0.5"
        result = self._run(
            _FakeOmp(_ok(_accepted(rationale=f"fits the host at {private}"))), card
        )
        self.assertFalse(result.ok)
        updated = self.db.get_item(card.id)
        self.assertEqual(self._content(updated), self._content(card))
        self.assertIn("hygiene", updated.spec["review_request"]["error"])

    def test_third_refusal_says_decide_manually(self) -> None:
        card = self._card()
        for _ in range(3):
            self._run(_FakeOmp(_ok(_accepted(existing_recipe="recipes/not-live.yaml"))), self.db.get_item(card.id))
        updated = self.db.get_item(card.id)
        request = updated.spec["review_request"]
        self.assertEqual(request["count"], 3)
        self.assertIn("decide manually", request["error"])
        self.assertEqual(updated.stage, Stage.INTAKE_NEW)
        self.assertEqual(updated.status, ItemStatus.QUEUED)

    def test_a_failed_turn_records_the_failure_and_keeps_the_card(self) -> None:
        card = self._card()
        before = self._content(card)
        failed = OmpRunResult(
            ok=False,
            stage="discovery_review",
            returncode=124,
            error_class="timeout",
            error_detail="omp timed out after 600s",
        )
        result = self._run(_FakeOmp(failed), card)
        self.assertFalse(result.ok)
        updated = self.db.get_item(card.id)
        self.assertEqual(self._content(updated), before)
        request = updated.spec["review_request"]
        self.assertEqual(request["state"], "failed")
        self.assertEqual(request["count"], 1)
        self.assertIn("timed out", request["error"])
        self.assertEqual(len(self._events("discovery.review_failed")), 1)

    # ---- reject -------------------------------------------------------------

    def test_reject_retires_the_card_in_the_same_step_with_the_reason(self) -> None:
        card = self._card()
        payload = {
            "verdict": "rejected",
            "reason": "the only tracked variant is retired in attic",
            "evidence": ["attic/old.yaml"],
        }
        result = self._run(_FakeOmp(_ok(payload)), card, actor="bob")

        self.assertTrue(result.ok, result.error)
        self.assertTrue(result.retired)
        updated = self.db.get_item(card.id)
        self.assertEqual(updated.stage, Stage.RETIRED)
        self.assertEqual(updated.status, ItemStatus.RETIRED)
        self.assertEqual(updated.spec["review_request"]["verdict"], "rejected")
        self.assertEqual(
            updated.spec["review_request"]["reason"],
            "the only tracked variant is retired in attic",
        )
        transitioned = self._events("item.transitioned")[0]
        self.assertIn(
            "retired in attic", transitioned.payload["reason"]
        )
        applied = self._events("discovery.review_applied")[0]
        self.assertEqual(applied.payload["verdict"], "rejected")
        self.assertIn("retired in attic", applied.payload["reason"])
        self.assertEqual(applied.payload["before"], applied.payload["after"])

    # ---- concurrency --------------------------------------------------------

    def test_a_card_that_moved_mid_turn_records_a_superseded_review(self) -> None:
        card = self._card()
        stale = card
        self.db.update_item(card.id, title="renamed mid-turn", actor="operator")
        result = self._run(_FakeOmp(_ok(_accepted())), stale)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_class, "superseded")
        self.assertEqual(len(self._events("discovery.review_superseded")), 1)
        self.assertEqual(self._content(self.db.get_item(card.id)), self._content(card))


if __name__ == "__main__":
    unittest.main()

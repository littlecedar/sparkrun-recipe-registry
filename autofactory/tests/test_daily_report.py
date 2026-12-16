"""The daily report: one UTC day of money, ships, re-pins, failures, gates, boots.

Fixtures use the accessors the factory writes with, then stamp the timestamps a
historical day needs (the accessors always stamp "now"). The page tests drive the
real Django view through the in-process API, so the 400s and the nav entry are
exercised where the operator sees them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from autofactory import autonomy, daily, spend
from autofactory.api import FactoryAPI
from autofactory.budgets import BudgetStore
from autofactory.db import FactoryDB
from autofactory.models import GateStatus, GateType, RunnerKind, Stage

HAVE_DJANGO = importlib.util.find_spec("django") is not None

DAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
DAY_START = "2026-12-07T00:00:00.000000Z"
OLD_REF = "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:" + "54" * 32
NEW_REF = "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:" + "e0" * 32

_SETTINGS_READY = False


def _django_ready() -> None:
    """Configure Django once; the sidecar's own DB is never used (services is configured)."""
    global _SETTINGS_READY
    if _SETTINGS_READY:
        return
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "autofactory.webdjango.settings")
    from django.conf import settings as django_settings

    if not django_settings.configured:
        root = Path(tempfile.mkdtemp(prefix="autofactory-daily-"))
        os.environ["AUTOFACTORY_FACTORY_DB"] = str(root / "factory.db")
        os.environ["AUTOFACTORY_ADMIN_DB"] = str(root / "admin.db")
        db = FactoryDB(Path(os.environ["AUTOFACTORY_FACTORY_DB"]))
        db.initialize()
        db.close()
    import django

    django.setup()
    _SETTINGS_READY = True


class DailyFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.store = BudgetStore(self.root / "budget.json")
        self.store.update({"window": "monthly", "total_usd": 100.0, "node_hour_usd": 0.0}, actor="test")

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    # -- fixtures ---------------------------------------------------------

    def _stamp(self, table: str, row_id: str, **fields: object) -> None:
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE {table} SET {assignments} WHERE id = ?",
                (*fields.values(), row_id),
            )

    def _item(
        self,
        *,
        kind: str = "model",
        title: str = "daily fixture",
        item_id: str | None = None,
        spec: dict | None = None,
        recipe_path: str = "",
        pr_url: str = "",
    ):
        if kind == "merge_pr":
            track, stage, status = "support", "done", "done"
        elif kind == "repin":
            track, stage, status = "production", "inclusion_assessment", "running"
        else:
            track, stage, status = "production", "fit_assessment", "queued"
        return self.db.create_item(
            kind=kind,
            title=title,
            item_id=item_id,
            track=track,
            stage=stage,
            status=status,
            spec=spec or {},
            recipe_path=recipe_path,
            pr_url=pr_url,
        )

    def _run(
        self,
        item,
        *,
        stage: str = "fit_assessment",
        status: str = "ok",
        cost: float = 0.0,
        model: str = "",
        error_class: str = "",
        error_detail: str = "",
        started_at: str = f"{DAY.isoformat()}T12:00:00.000000Z",
    ):
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=stage,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            status="running",
        )
        self.db.finish_stage_run(
            run.id,
            status=status,
            cost_usd=cost,
            model=model,
            error_class=error_class,
            error_detail=error_detail,
        )
        self._stamp("stage_runs", run.id, started_at=started_at)
        return run

    def _merge_job(self, source, *, number: int = 399, state: str = "merged"):
        job = self.db.create_item(
            kind="merge_pr",
            title=f"Merge PR #{number} — {source.title}",
            item_id=f"item-merge-pr-{number}",
            track="support",
            source="maintenance",
            stage="done",
            status="done",
            pr_url=f"https://github.com/o/r/pull/{number}",
            spec={
                "merge": {
                    "state": state,
                    "source_item_id": source.id,
                    "pr_number": number,
                    "merge_commit": "abc123def4567890",
                    "pr_url": f"https://github.com/o/r/pull/{number}",
                }
            },
        )
        self._stamp("items", job.id, shipped_at=f"{DAY.isoformat()}T19:45:00.000000Z")
        return job

    def _receipt(self, item, receipt_id: str = "rcpt-daily", **kwargs):
        base = {
            "item_id": item.id,
            "recipe_path": "recipes/3d/arm.yaml",
            "hosts": ["node-31"],
            "boot_verdict": "healthy",
            "receipt_dir": ".scratch/daily",
            "receipt_id": receipt_id,
            "measured": True,
            "ttr_s": 123.0,
        }
        base.update(kwargs)
        receipt = self.db.create_receipt(**base)
        self._stamp("receipts", receipt.id, created_at=f"{DAY.isoformat()}T10:00:00.000000Z")
        return receipt

    def _bypass(self, item, *, boot: str = "rcpt-boot", number: int = 399):
        # The events table is append-only, so the ts comes from the clock at insert.
        with mock.patch(
            "autofactory.db.utc_now_iso",
            return_value=f"{DAY.isoformat()}T19:37:00.000000Z",
        ):
            event = self.db.append_event(
                "item",
                item.id,
                autonomy.GATE_BYPASS_EVENT,
                actor="autonomy",
                payload={
                    "gate_type": GateType.SHIP_OR_RETIRE.value,
                    "class": "repin",
                    "decision": "approved",
                    "details": {
                        "repin": {
                            "pin": {"field": "container", "from": OLD_REF, "to": NEW_REF},
                            "boot_receipt": boot,
                            "performance": {
                                "candidate_receipt": "rcpt-cand",
                                "baseline_receipt": "rcpt-base",
                            },
                        }
                    },
                    "evidence": {},
                },
            )
        return event

    def _repin_item(self, *, title: str = "container pin drift"):
        return self._item(
            kind="repin",
            title=title,
            recipe_path="recipes/3d/arm.yaml",
            spec={
                "updates": {
                    "deterministic": {
                        "proposed_change": {
                            "field": "container",
                            "from": OLD_REF,
                            "to": NEW_REF,
                        }
                    }
                }
            },
        )

    def _security_item(self, *, security: dict | None = None):
        """A re-pin card whose workspace probe is ``zz-``; the shipped path is the original."""
        spec: dict = {
            "updates": {
                "deterministic": {
                    "proposed_change": {
                        "field": "container",
                        "from": OLD_REF,
                        "to": NEW_REF,
                    }
                }
            },
            "retest": {
                "original": "recipes/3d/arm.yaml",
                "pin": {"field": "container", "from": OLD_REF, "to": NEW_REF},
            },
        }
        if security is not None:
            spec["security"] = security
        return self._item(
            kind="repin",
            title="security re-pin",
            recipe_path="recipes/3d/zz-arm-retest.yaml",
            spec=spec,
        )

    def _finding(self, key: str, detector: str, severity: str, first_seen: str, last_seen: str | None = None):
        self.db.upsert_watch_finding(
            key=key,
            detector=detector,
            severity=severity,
            subject="item-x",
            evidence={},
            state="open",
            now_iso=first_seen,
        )
        if last_seen is not None:
            self.db.upsert_watch_finding(
                key=key,
                detector=detector,
                severity=severity,
                subject="item-x",
                evidence={},
                state="open",
                now_iso=last_seen,
            )

    def _resolver_stop(
        self,
        *,
        state: str = "case_budget_exhausted",
        reason: str = "recorded $10.00 of $10.00 and 2.50 h of 24.00 h",
    ):
        affected = self._item(kind="maintenance", title="Affected arm")
        case_item = self._item(kind="maintenance", title="Resolver case: affected arm")
        gate = self.db.open_gate(
            case_item.id,
            GateType.FAILURE_TRIAGE,
            "Resolver case stopped",
            details={
                "origin": "resolver",
                "boundary": "ambiguity",
                "support_class": "owner",
                "question": "extend, park or retire?",
            },
        )
        # Events are append-only: insert the row with the day's stamp rather than
        # appending "now" and rewriting it.
        payload = {
            "state": state,
            "which": "budget",
            "reason": reason,
            "case_item_id": case_item.id,
            "affected": [affected.id],
            "attempts": 3,
            "measured_usd": 10.0,
            "allowed_usd": 10.0,
            "measured_h": 2.5,
            "allowed_h": 24.0,
            "conversation_path": str(
                self.root / "state" / "resolver" / case_item.id / "conversation.jsonl"
            ),
            "gate_id": gate.id,
        }
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO events (ts, entity_type, entity_id, event_type, actor, payload_json)"
                " VALUES (?, 'item', ?, 'resolver.stopped', 'resolver', ?)",
                (
                    f"{DAY.isoformat()}T12:00:00.000000Z",
                    case_item.id,
                    json.dumps(payload, sort_keys=True),
                ),
            )
        self.assertTrue(cursor.lastrowid)
        return case_item, affected, gate

    def _budget_verdict(self, title: str = "Over-budget arm"):
        item = self._item(title=title)
        payload = {
            "stage": "inclusion_assessment",
            "measured_usd": 0.4,
            "allowed_usd": 3.0,
            "ceiling_usd": 7.25,
            "measured_h": 4.1,
            "allowed_h": 4.0,
            "ceiling_h": 5.5,
            "extension_usd": 0.0,
            "extension_h": 0.0,
            "reason": "budget exhausted: 4.10 h of the 5.50 h ceiling",
        }
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO events (ts, entity_type, entity_id, event_type, actor, payload_json)"
                " VALUES (?, 'item', ?, 'item.budget_exhausted', 'runtime', ?)",
                (
                    f"{DAY.isoformat()}T12:00:00.000000Z",
                    item.id,
                    json.dumps(payload, sort_keys=True),
                ),
            )
        return item, payload

    def _report(self, day: date = DAY, *, now: datetime = NOW) -> dict:
        return daily.report(self.db, self.store, day, now=now)


class DailyReportTests(DailyFixture):
    def test_empty_day_is_sentences_not_zeros(self) -> None:
        report = self._report()
        self.assertEqual(report["money"]["run_count"], 0)
        self.assertEqual(report["money"]["spent_usd"], 0.0)
        self.assertFalse(report["money"]["before_ledger"])
        self.assertEqual(report["ships"], [])
        self.assertEqual(report["repins"]["rows"], [])
        self.assertEqual(report["failures"]["runs"], [])
        self.assertEqual(report["failures"]["findings"], [])
        self.assertEqual(report["gates"]["decisions"], [])
        self.assertEqual(report["gates"]["waiting"], 0)
        self.assertEqual(report["outcomes"]["rows"], [])
        self.assertEqual(report["boots"]["rows"], [])
        self.assertEqual(report["date"], DAY.isoformat())
        self.assertFalse(report["in_progress"])

    def test_mission_leads_report_and_empty_queue_holds_the_ratchet(self) -> None:
        report = self._report()
        self.assertEqual(list(report.keys())[0], "mission")
        mission = report["mission"]
        self.assertEqual(mission["advanced"], [])
        self.assertEqual(
            mission["counts"],
            {"fitted": 0, "booted": 0, "benchmarked": 0},
        )
        self.assertTrue(mission["held"])
        self.assertEqual(
            mission["sentence"],
            "No candidate cleared the bar today; the ratchet held.",
        )
        self.assertEqual(mission["top_defect"], "")

    def test_shipped_recipe_with_comparative_evidence_is_an_advance(self) -> None:
        item = self._item(
            title="improved arm",
            recipe_path="recipes/3d/arm.yaml",
            spec={
                "supersedes": {
                    "recipe_path": "recipes/3d/old-arm.yaml",
                    "served_model_name": "old-arm",
                    "why": "faster checkpoint",
                }
            },
        )
        self._run(item, stage="fit_assessment", status="ok")
        self._run(item, stage="pre_production", status="ok")
        self._run(item, stage="performance_assessment", status="ok")
        self._receipt(
            item,
            throughput={"cells": [{"cell": "tg128", "tps": 120.5}]},
            quality={"axes": {"math": {"band": 0.01, "score": 0.9}}},
        )
        self._merge_job(item)

        mission = self._report()["mission"]
        self.assertFalse(mission["held"])
        self.assertEqual(mission["sentence"], "")
        self.assertEqual(len(mission["advanced"]), 1)
        row = mission["advanced"][0]
        self.assertEqual(row["item_id"], item.id)
        self.assertEqual(row["title"], "improved arm")
        self.assertEqual(row["lane"], "3d")
        self.assertEqual(row["recipe_path"], "recipes/3d/arm.yaml")
        self.assertEqual(row["replaced"], "recipes/3d/old-arm.yaml")
        self.assertEqual(row["evidence"]["ship"]["pr_number"], 399)
        self.assertEqual(row["evidence"]["receipt_id"], "rcpt-daily")
        self.assertEqual(
            row["evidence"]["throughput"], {"cells": [{"cell": "tg128", "tps": 120.5}]}
        )
        self.assertEqual(
            row["evidence"]["quality"], {"axes": {"math": {"band": 0.01, "score": 0.9}}}
        )
        self.assertEqual(
            mission["counts"], {"fitted": 1, "booted": 1, "benchmarked": 1}
        )
        self.assertEqual(mission["top_defect"], "")

    def test_advance_evidence_summaries_are_human_words(self) -> None:
        item = self._item(
            title="improved arm",
            recipe_path="recipes/3d/arm.yaml",
            spec={"supersedes": {"recipe_path": "recipes/3d/old-arm.yaml"}},
        )
        self._receipt(
            item,
            receipt_id="rcpt-sum",
            throughput={
                "aggregate": "mean",
                "legs": 2,
                "ok": True,
                "cells": [
                    {"concurrency": 1, "tg_ts_mean": 112.9956, "aggregated_legs": 2},
                    {"concurrency": 2, "tg_ts_mean": 152.0043, "aggregated_legs": 2},
                    {"concurrency": 5, "tg_ts_mean": 207.07705, "aggregated_legs": 2},
                    {"concurrency": 10, "tg_ts_mean": 185.95925, "aggregated_legs": 2},
                ],
                "paired_baseline": {"receipt_id": "rcpt-base", "cell": 1},
            },
            quality={
                "axes": {
                    "bfcl": {
                        "axis": "bfcl",
                        "passed": 2,
                        "total": 2,
                        "score": 1.0,
                        "metadata": {"max_tokens": 4096},
                    },
                    "house": {
                        "axis": "house",
                        "passed": 3,
                        "total": 4,
                        "score": 0.75,
                        "error_count": 1,
                        "metadata": {"max_tokens": 4096},
                    },
                }
            },
        )
        self._merge_job(item)
        row = self._report()["mission"]["advanced"][0]
        self.assertEqual(
            row["evidence"]["throughput_summary"],
            "C1 113 / C2 152 / C5 207 / C10 186 tg t/s "
            "(2 legs, paired baseline rcpt-base)",
        )
        self.assertEqual(
            row["evidence"]["quality_summary"],
            "BFCL 2/2, house 3/4 [1 error] (max_tokens 4096)",
        )
        self.assertIn("cells", row["evidence"]["throughput"])
        self.assertIn("axes", row["evidence"]["quality"])

    def test_partial_evidence_summaries_omit_unreadable_parts(self) -> None:
        self.assertEqual(
            daily._throughput_summary(
                {"cells": [{"concurrency": 2, "tg_ts_mean": 152.4}]}
            ),
            "C2 152 tg t/s",
        )
        self.assertEqual(daily._throughput_summary({"cells": [{"concurrency": 1}]}), "")
        self.assertEqual(daily._throughput_summary({"cells": "bad"}), "")
        self.assertEqual(daily._throughput_summary(None), "")
        self.assertEqual(
            daily._quality_summary({"axes": {"math": {"band": 0.01, "score": 0.9}}}),
            "math score 0.9",
        )
        self.assertEqual(
            daily._quality_summary({"axes": {"needle": {"ok": False}}}),
            "needle failed",
        )
        self.assertEqual(daily._quality_summary({"axes": "bad"}), "")
        self.assertEqual(daily._quality_summary(None), "")

    def test_operator_text_sanitizes_raw_payloads(self) -> None:
        payload = (
            'omp exited 143: ss\\", \\"decision\\", \\"recommendation\\": ...'
            ', "usage": {"totalTokens": 0}, "errorMessage": "Previous OMP process"'
        )
        self.assertEqual(daily._operator_text(payload), "omp exited 143: SIGTERM")
        self.assertEqual(
            daily._operator_text('{"error": {"message": "boom"}}'), "boom"
        )
        self.assertEqual(
            daily._operator_text("{'aggregate': 'mean', 'cells': []}"),
            "structured error",
        )
        self.assertEqual(
            daily._operator_text("must be one of ['a', 'b'], got 'c'"),
            "must be one of a, b, got 'c'",
        )
        self.assertEqual(
            daily._operator_text("fit payload invalid 'estimate_h': 0.0"),
            "fit payload invalid 'estimate_h': 0.0",
        )
        long_text = daily._operator_text("word " * 200)
        self.assertLessEqual(len(long_text), daily._OPERATOR_TEXT_MAX)
        self.assertTrue(long_text.endswith("…"))

    def test_improved_repin_advance_carries_the_pin_and_receipt_pair(self) -> None:
        item = self._repin_item(title="faster pin")
        baseline = self._receipt(
            item,
            receipt_id="rcpt-base",
            throughput={"cells": [{"cell": "tg128", "tps": 100.0}]},
        )
        candidate = self._receipt(
            item,
            receipt_id="rcpt-cand",
            throughput={
                "cells": [{"cell": "tg128", "tps": 115.0}],
                "paired_baseline": {"receipt_id": baseline.id, "cell": "tg128"},
            },
            quality={"axes": {"math": {"band": 0.01, "score": 0.9}}},
        )
        self._merge_job(item)
        mission = self._report()["mission"]
        row = mission["advanced"][0]
        self.assertIn("container:", row["replaced"])
        self.assertIn(OLD_REF, row["replaced"])
        self.assertEqual(row["evidence"]["receipt_id"], candidate.id)
        self.assertEqual(row["evidence"]["baseline"]["id"], baseline.id)
        self.assertFalse(mission["held"])

    def test_failed_run_becomes_top_defect_in_operator_words(self) -> None:
        item = self._item(title="broken arm")
        self._run(
            item,
            stage="fit_assessment",
            status="failed",
            error_class="timeout",
            error_detail="first line\nsecond line",
        )
        mission = self._report()["mission"]
        self.assertTrue(mission["held"])
        self.assertEqual(
            mission["sentence"],
            "No candidate cleared the bar today; the ratchet held.",
        )
        self.assertIn("fit check", mission["top_defect"])
        self.assertIn("failed", mission["top_defect"])
        self.assertIn("timeout", mission["top_defect"])
        self.assertIn("broken arm", mission["top_defect"])

    def test_shipped_security_regression_becomes_top_defect(self) -> None:
        item = self._security_item(
            security={
                "cves": ["CVE-2026-1111"],
                "max_cvss": 9.8,
                "kev": False,
                "evidence": [],
                "regression": {
                    "pin": {"field": "container", "from": OLD_REF, "to": NEW_REF},
                    "metric": "decode",
                    "cell": "tg128",
                    "measured": 100.0,
                    "baseline": 110.0,
                    "delta_pct": -9.09,
                    "tolerated_pct": 12.0,
                    "receipt_id": "rcpt-sec",
                    "pr_number": 402,
                },
            }
        )
        self._merge_job(item, number=402)
        mission = self._report()["mission"]
        self.assertIn("Regression", mission["top_defect"])
        self.assertIn("decode", mission["top_defect"])

    def test_day_before_the_ledger_names_the_ledger_start(self) -> None:
        item = self._item()
        self._run(item)
        report = self._report(date(2026, 12, 1))
        self.assertTrue(report["money"]["before_ledger"])
        self.assertEqual(report["money"]["ledger_start"], f"{DAY.isoformat()}T12:00:00.000000Z")
        self.assertEqual(report["money"]["run_count"], 0)

    def test_closed_day_money_equals_budget_state_and_utc_boundary(self) -> None:
        item = self._item()
        self._run(item, cost=0.25, started_at=f"{DAY.isoformat()}T00:00:00.000000Z")
        self._run(item, cost=0.5, started_at=f"{DAY.isoformat()}T23:59:59.999999Z")
        self._run(item, cost=9.0, started_at="2026-12-08T00:00:00.000000Z")
        state = spend.budget_state(
            self.db,
            self.store.document(),
            datetime(2026, 12, 7, 23, 59, 59, 999999, tzinfo=timezone.utc),
            window="daily",
        )
        self.assertEqual(state["window"], "daily")
        self.assertEqual(state["spent_usd"], 0.75)
        report = self._report()
        self.assertEqual(report["money"]["spent_usd"], state["spent_usd"])
        self.assertEqual(report["money"]["run_count"], 2)
        self.assertEqual(report["money"]["billed_count"], 2)
        self.assertEqual(report["money"]["window_start"], DAY_START)

    def test_unreconciled_split_reports_unattributed(self) -> None:
        item = self._item()
        self._run(item, cost=0.5, model="model-a")
        self._run(item, cost=0.25)
        report = self._report()
        self.assertEqual(report["money"]["agent_spend_usd"], 0.75)
        self.assertEqual(report["money"]["by_model"], [])
        self.assertEqual(report["money"]["unattributed_usd"], 0.25)

    def test_merge_job_is_a_ship(self) -> None:
        source = self._item(title="shipped card")
        job = self._merge_job(source)
        report = self._report()
        self.assertEqual(len(report["ships"]), 1)
        ship = report["ships"][0]
        self.assertEqual(ship["item_id"], source.id)
        self.assertEqual(ship["job_id"], job.id)
        self.assertEqual(ship["pr_number"], 399)
        self.assertEqual(ship["merge_commit"], "abc123def4567890")
        self.assertEqual(ship["kind"], "model")
        self.assertFalse(ship["cached"])
        self.assertEqual(ship["shipped_at"], f"{DAY.isoformat()}T19:45:00.000000Z")

    def test_merge_job_outside_the_day_is_not_a_ship(self) -> None:
        source = self._item()
        job = self._merge_job(source)
        self._stamp("items", job.id, shipped_at="2026-12-06T19:45:00.000000Z")
        self.assertEqual(self._report()["ships"], [])

    def test_cached_pr_merge_is_the_labelled_fallback(self) -> None:
        item = self._item(
            title="cached card",
            pr_url="https://github.com/o/r/pull/12",
            spec={"pr_merged_at": f"{DAY.isoformat()}T08:00:00.000000Z"},
        )
        report = self._report()
        self.assertEqual(len(report["ships"]), 1)
        ship = report["ships"][0]
        self.assertEqual(ship["item_id"], item.id)
        self.assertTrue(ship["cached"])
        self.assertEqual(ship["pr_number"], 12)
        self.assertEqual(ship["merge_commit"], "")

    def test_merge_job_wins_the_dedupe_over_the_cache(self) -> None:
        source = self._item(
            spec={"pr_merged_at": f"{DAY.isoformat()}T08:00:00.000000Z"},
        )
        self._merge_job(source)
        report = self._report()
        self.assertEqual(len(report["ships"]), 1)
        self.assertFalse(report["ships"][0]["cached"])

    def test_repin_with_bypass_shows_pin_boot_and_pr(self) -> None:
        item = self._repin_item()
        self._bypass(item)
        self._merge_job(item)
        report = self._report()
        self.assertEqual(len(report["repins"]["rows"]), 1)
        row = report["repins"]["rows"][0]
        self.assertEqual(row["decision"], "auto")
        self.assertEqual(row["pin"], {"field": "container", "from": OLD_REF, "to": NEW_REF})
        self.assertEqual(row["boot_receipt"], "rcpt-boot")
        self.assertEqual(row["pr_number"], 399)
        self.assertEqual(row["resolved_at"], f"{DAY.isoformat()}T19:37:00.000000Z")

    def test_repin_with_approved_gate_shows_resolved_by(self) -> None:
        item = self._repin_item()
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Ship the re-pin",
            details={"recommendation": "ship"},
            actor="operator",
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator", note="checked")
        self._stamp("gates", gate.id, resolved_at=f"{DAY.isoformat()}T19:30:00.000000Z")
        self._merge_job(item)
        row = self._report()["repins"]["rows"][0]
        self.assertEqual(row["decision"], "gate")
        self.assertEqual(row["resolved_by"], "operator")
        self.assertEqual(row["decision_note"], "checked")
        self.assertEqual(row["pin"], {"field": "container", "from": OLD_REF, "to": NEW_REF})

    def test_repin_without_a_decision_is_the_gap(self) -> None:
        item = self._repin_item()
        self._merge_job(item)
        row = self._report()["repins"]["rows"][0]
        self.assertEqual(row["decision"], "")
        self.assertEqual(row["pin"], {"field": "container", "from": OLD_REF, "to": NEW_REF})
        self.assertEqual(row["pr_number"], 399)

    def test_repin_whose_bypass_is_not_the_ship_class_is_not_approved(self) -> None:
        item = self._repin_item()
        with mock.patch(
            "autofactory.db.utc_now_iso",
            return_value=f"{DAY.isoformat()}T19:37:00.000000Z",
        ):
            self.db.append_event(
                "item",
                item.id,
                autonomy.GATE_BYPASS_EVENT,
                actor="autonomy",
                payload={"gate_type": "ship_or_retire", "class": "model_download"},
            )
        self._merge_job(item)
        self.assertEqual(self._report()["repins"]["rows"][0]["decision"], "")

    def test_declared_but_unverified_cve_never_appears_as_a_security_ship(self) -> None:
        declared_only = self._security_item(security={"cves": ["CVE-2026-2222"]})
        self._merge_job(declared_only, number=401)
        partial = self._security_item(
            security={
                "cves": ["CVE-2026-1111", "CVE-2026-2222"],
                "max_cvss": 9.8,
                "kev": False,
                "evidence": [
                    {
                        "cve": "CVE-2026-1111",
                        "cvss": 9.8,
                        "kev": False,
                        "source": "https://api.github.com/advisories",
                        "fetched_at": f"{DAY.isoformat()}T09:00:00.000000Z",
                    }
                ],
                "regression": {
                    "pin": {"field": "container", "from": OLD_REF, "to": NEW_REF},
                    "metric": "decode",
                    "cell": "tg128",
                    "measured": 100.0,
                    "baseline": 110.0,
                    "delta_pct": 9.09,
                    "tolerated_pct": 12.0,
                    "receipt_id": "rcpt-sec",
                    "pr_number": 402,
                },
            }
        )
        self._merge_job(partial, number=402)
        rows = self._report()["security"]["rows"]
        self.assertEqual([row["item_id"] for row in rows], [partial.id])
        self.assertEqual([cve["id"] for cve in rows[0]["cves"]], ["CVE-2026-1111"])

    def test_failed_runs_group_by_stage_and_class_and_cap(self) -> None:
        item = self._item()
        self._run(item, stage="fit_assessment", status="failed", error_class="timeout",
                  error_detail="first line\nsecond line",
                  started_at=f"{DAY.isoformat()}T09:00:00.000000Z")
        self._run(item, stage="fit_assessment", status="failed", error_class="timeout",
                  error_detail="another",
                  started_at=f"{DAY.isoformat()}T10:00:00.000000Z")
        other = self._item(title="other")
        self._run(other, stage="authoring", status="failed", error_class="ssh")
        self._run(item, stage="fit_assessment", status="ok", error_class="timeout")
        report = self._report()
        rows = report["failures"]["runs"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["stage"], "fit_assessment")
        self.assertEqual(rows[0]["error_class"], "timeout")
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(rows[0]["items"], [item.id])
        self.assertEqual(rows[0]["detail"], "first line")
        self.assertEqual(rows[1]["stage"], "authoring")
        self.assertEqual(report["failures"]["run_more"], 0)

    def test_failed_run_groups_are_capped_at_ten(self) -> None:
        item = self._item()
        # watch and scout are run-only: a stage run never records either name.
        stages = [
            stage.value for stage in Stage if stage.value not in {"watch", "scout"}
        ]
        for index, stage in enumerate(stages[:11]):
            self._run(item, stage=stage, status="failed", error_class=f"class-{index}")
        report = self._report()
        self.assertEqual(len(report["failures"]["runs"]), 10)
        self.assertEqual(report["failures"]["run_more"], 1)

    def test_finding_raised_and_still_firing(self) -> None:
        self._finding("k1", "stall", "warn", first_seen=f"{DAY.isoformat()}T09:00:00.000000Z")
        self._finding(
            "k2",
            "stall",
            "warn",
            first_seen="2026-12-05T09:00:00.000000Z",
            last_seen=f"{DAY.isoformat()}T10:00:00.000000Z",
        )
        self._finding("k3", "disk", "info", first_seen="2026-12-01T09:00:00.000000Z")
        rows = self._report()["failures"]["findings"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["detector"], "stall")
        self.assertEqual(rows[0]["severity"], "warn")
        self.assertEqual(rows[0]["raised"], 1)
        self.assertEqual(rows[0]["firing"], 1)

    def test_resolved_gate_and_pending_owner_count(self) -> None:
        item = self._item()
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Ship verdict",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "question": "Ship?",
            },
            gate_id="gate-daily",
            actor="operator",
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator", note="ok")
        self._stamp("gates", gate.id, resolved_at=f"{DAY.isoformat()}T11:00:00.000000Z")
        other = self._item(title="pending card")
        self.db.open_gate(
            other.id, GateType.SHIP_OR_RETIRE, "Ship or retire?", gate_id="gate-pending", actor="operator"
        )
        report = self._report()
        self.assertEqual(report["gates"]["decisions"], [{"class": "owner", "gate_type": "ship_or_retire", "count": 1}])
        self.assertEqual(len(report["gates"]["owner_gates"]), 1)
        self.assertEqual(report["gates"]["owner_gates"][0]["resolved_by"], "operator")
        self.assertEqual(report["gates"]["waiting"], 1)

    def test_wait_outcomes_use_plain_result_words_and_reasons(self) -> None:
        item = self._item(title="stale owner question")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO events (ts, entity_type, entity_id, event_type, actor, payload_json)"
                " VALUES (?, 'item', ?, 'wait.resolved', 'startup', ?)",
                (
                    f"{DAY.isoformat()}T12:10:00.000000Z",
                    item.id,
                    json.dumps(
                        {
                            "state": "owner_question",
                            "outcome": "retire",
                            "reason": "owner_no_answer:Accept the license",
                            "deadline": f"{DAY.isoformat()}T12:00:00.000000Z",
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO events (ts, entity_type, entity_id, event_type, actor, payload_json)"
                " VALUES (?, 'item', ?, 'wait.resolved', 'startup', ?)",
                (
                    f"{DAY.isoformat()}T13:10:00.000000Z",
                    item.id,
                    json.dumps(
                        {
                            "state": "blocked",
                            "outcome": "proceed",
                            "reason": "blockers_cleared",
                            "deadline": f"{DAY.isoformat()}T13:00:00.000000Z",
                        }
                    ),
                ),
            )
        report = self._report()
        rows = report["outcomes"]["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["title"], "stale owner question")
        self.assertEqual(rows[0]["result"], "retired")
        self.assertEqual(rows[0]["reason"], "owner_no_answer:Accept the license")
        self.assertEqual(rows[1]["result"], "moved on")
        self.assertEqual(report["outcomes"]["total"], 2)

    def test_receipt_on_the_day(self) -> None:
        item = self._item()
        self._receipt(item)
        self._receipt(item, receipt_id="rcpt-old")
        self._stamp("receipts", "rcpt-old", created_at="2026-12-01T10:00:00.000000Z")
        report = self._report()
        self.assertEqual(report["boots"]["total"], 1)
        row = report["boots"]["rows"][0]
        self.assertEqual(row["id"], "rcpt-daily")
        self.assertEqual(row["item_id"], item.id)
        self.assertEqual(row["boot_verdict"], "healthy")
        self.assertTrue(row["measured"])
        self.assertEqual(row["ttr_s"], 123.0)

    def test_api_rejects_bad_and_future_dates(self) -> None:
        api = FactoryAPI(self.db, budget_store=self.store)
        good = api.handle("GET", f"/api/report/daily?date={DAY.isoformat()}")
        self.assertEqual(good.status, 200)
        self.assertEqual(good.body["date"], DAY.isoformat())
        bad = api.handle("GET", "/api/report/daily?date=2026-13-40")
        self.assertEqual(bad.status, 400)
        future = api.handle("GET", "/api/report/daily?date=2999-01-01")
        self.assertEqual(future.status, 400)

    def test_bare_date_is_the_last_complete_utc_day(self) -> None:
        self.assertEqual(daily.parse_day(None, now=NOW), date(2026, 12, 7))
        self.assertEqual(daily.parse_day("", now=NOW), date(2026, 12, 7))
        self.assertEqual(daily.parse_day("2026-12-08", now=NOW), date(2026, 12, 8))
        with self.assertRaises(ValueError):
            daily.parse_day("2026-12-09", now=NOW)
        with self.assertRaises(ValueError):
            daily.parse_day("yesterday", now=NOW)
        api = FactoryAPI(self.db, budget_store=self.store)
        with mock.patch("autofactory.daily._utc", return_value=NOW):
            response = api.handle("GET", "/api/report/daily")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["date"], "2026-12-07")
        encoded = json.loads(response.encode())
        self.assertEqual(list(encoded.keys())[0], "mission")

    def test_today_is_in_progress(self) -> None:
        report = self._report(now=datetime(2026, 12, 7, 18, tzinfo=timezone.utc))
        self.assertTrue(report["in_progress"])
        self.assertEqual(report["next_date"], "")

    def test_resolver_total_failure_is_a_system_notice(self) -> None:
        case_item, affected, gate = self._resolver_stop()
        notices = self._report()["notices"]
        self.assertEqual(len(notices["failures"]), 1)
        row = notices["failures"][0]
        self.assertEqual(row["case_item_id"], case_item.id)
        self.assertEqual(row["case_title"], case_item.title)
        self.assertEqual(
            row["affected"], [{"item_id": affected.id, "title": affected.title}]
        )
        self.assertEqual(row["attempts"], 3)
        self.assertEqual(row["measured_usd"], 10.0)
        self.assertEqual(row["allowed_usd"], 10.0)
        self.assertEqual(row["gate_id"], gate.id)
        self.assertTrue(row["conversation_path"].endswith("conversation.jsonl"))

    def test_only_total_failures_are_notices(self) -> None:
        # A turn-ceiling stop, a reviewer no-fix retirement and an operator budget
        # extension are recoverable or decided outcomes, never total failures.
        self._resolver_stop(state="turn_ceiling_exhausted")
        self.db.append_event(
            "item",
            "item-case-x",
            "resolver.no_fix",
            actor="resolver",
            payload={"by": "reviewer", "reason": "obsolete", "affected": ["item-x"]},
        )
        self.db.append_event(
            "item", "item-x", "item.budget_extended", actor="operator", payload={"usd": 5.0}
        )
        report = self._report()
        self.assertEqual(report["notices"]["failures"], [])

    def test_budget_exhausted_verdict_is_a_notice(self) -> None:
        item, payload = self._budget_verdict()
        report = self._report()
        rows = report["notices"]["budget"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["item_id"], item.id)
        self.assertEqual(row["title"], item.title)
        self.assertEqual(row["stage"], "inclusion_assessment")
        self.assertEqual(row["measured_h"], payload["measured_h"])
        self.assertEqual(row["ceiling_h"], payload["ceiling_h"])
        self.assertIn("budget exhausted", row["reason"])


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class DiscoveryReportTests(DailyFixture):
    """The refused-candidate block: reasons, counts, five-title cap, overflow."""

    class _Event:
        def __init__(self, ts: str, payload: dict) -> None:
            self.ts = ts
            self.payload = payload

    class _DB:
        def __init__(self, events: list) -> None:
            self.events = events

        def list_recent_events(self, **_kwargs):
            return self.events

    def _event(self, ts: str, rows: list[dict], discovered: int = 1):
        return self._Event(
            ts,
            {
                "discovered": [f"item-{n}" for n in range(discovered)],
                "screen_report": rows,
            },
        )

    def test_groups_by_reason_with_cap_and_remainder(self) -> None:
        rows = [
            {"title": f"bad-{n}", "decision": "rejected", "reason": "low_confidence"}
            for n in range(7)
        ] + [
            {"title": "old", "decision": "rejected", "reason": "already_published"},
            {"title": "kept", "decision": "accepted"},
        ]
        report = daily._discoveries(
            self._DB([self._event(DAY_START, rows, discovered=2)]),
            DAY_START,
            "2026-12-08T00:00:00.000000Z",
        )
        self.assertTrue(report["available"])
        self.assertEqual((report["sweeps"], report["accepted"], report["refused"]), (1, 2, 8))
        by_reason = {row["reason"]: row for row in report["by_reason"]}
        self.assertEqual(by_reason["low_confidence"]["count"], 7)
        self.assertEqual(len(by_reason["low_confidence"]["examples"]), 5)
        self.assertEqual(by_reason["low_confidence"]["more"], 2)
        self.assertEqual(by_reason["already_published"]["count"], 1)

    def test_an_empty_day_is_zero_rows_not_a_failure(self) -> None:
        report = daily._discoveries(self._DB([]), DAY_START, "2026-12-08T00:00:00.000000Z")
        self.assertEqual(
            (report["available"], report["sweeps"], report["by_reason"]), (True, 0, [])
        )

    def test_a_full_window_marks_the_block_unavailable(self) -> None:
        events = [self._event(DAY_START, []) for _ in range(daily.BYPASS_LIMIT)]
        report = daily._discoveries(
            self._DB(events), DAY_START, "2026-12-08T00:00:00.000000Z"
        )
        self.assertFalse(report["available"])


class DailyPageTests(DailyFixture):
    def _get(self, query: str = ""):
        _django_ready()
        from django.test import Client, override_settings

        from autofactory.webdjango import services

        api = FactoryAPI(self.db, budget_store=self.store)
        old = os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        services.configure(api)
        try:
            with override_settings(ALLOWED_HOSTS=["testserver"]):
                return Client().get(f"/board/spend/daily/{query}")
        finally:
            services.reset()
            if old is not None:
                os.environ["AUTOFACTORY_BOARD_API_URL"] = old

    def _page(self, query: str = "") -> str:
        response = self._get(query)
        self.assertEqual(response.status_code, 200, response.content[:2000])
        return response.content.decode("utf-8")

    def test_empty_day_renders_sentences(self) -> None:
        html = self._page(f"?date={DAY.isoformat()}")
        for sentence in (
            "No stage run was recorded on this UTC day.",
            "No PR was merged on this day.",
            "No re-pin shipped on this day.",
            "No failed run and no watch finding was recorded.",
            "The factory recorded no decision on this day.",
            "Nothing is waiting on you now.",
            "No boot receipt was recorded.",
            "No Discovery sweep finished on this UTC day.",
        ):
            self.assertIn(sentence, html)
        self.assertNotIn("Measured spend</span>", html)
        self.assertIn("All times UTC.", html)

    def test_ratchet_section_leads_the_page_with_held_sentence(self) -> None:
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("The ratchet", html)
        self.assertIn("No candidate cleared the bar today; the ratchet held.", html)
        self.assertIn("Moved today (evidence)", html)
        self.assertLess(html.index("The ratchet"), html.index("System notices"))

    def test_ratchet_page_shows_advanced_row_evidence(self) -> None:
        item = self._item(
            title="shipped faster arm",
            recipe_path="recipes/3d/arm.yaml",
            spec={
                "supersedes": {
                    "recipe_path": "recipes/3d/old-arm.yaml",
                    "served_model_name": "old-arm",
                    "why": "faster checkpoint",
                }
            },
        )
        self._receipt(
            item,
            receipt_id="rcpt-advanced",
            throughput={"cells": [{"cell": "tg128", "tps": 120.5}]},
            quality={"axes": {"math": {"band": 0.01, "score": 0.9}}},
        )
        self._merge_job(item)
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("The ratchet", html)
        self.assertIn("shipped faster arm", html)
        self.assertIn("recipes/3d/old-arm.yaml", html)
        self.assertIn("PR #399", html)
        self.assertIn("rcpt-advanced", html)
        self.assertIn("Moved today (evidence)", html)
        self.assertNotIn("No candidate cleared the bar today; the ratchet held.", html)

    def test_ratchet_evidence_renders_human_summaries_not_dicts(self) -> None:
        item = self._item(
            title="shipped faster arm",
            recipe_path="recipes/3d/arm.yaml",
            spec={"supersedes": {"recipe_path": "recipes/3d/old-arm.yaml"}},
        )
        self._receipt(
            item,
            receipt_id="rcpt-readable",
            throughput={
                "aggregate": "mean",
                "legs": 2,
                "ok": True,
                "cells": [
                    {"concurrency": 1, "tg_ts_mean": 112.9956, "aggregated_legs": 2},
                    {"concurrency": 2, "tg_ts_mean": 152.0043, "aggregated_legs": 2},
                ],
                "paired_baseline": {"receipt_id": "rcpt-base", "cell": 1},
            },
            quality={
                "axes": {
                    "bfcl": {
                        "axis": "bfcl",
                        "passed": 2,
                        "total": 2,
                        "score": 1.0,
                        "metadata": {"max_tokens": 4096},
                    },
                    "house": {
                        "axis": "house",
                        "passed": 3,
                        "total": 4,
                        "score": 0.75,
                    },
                }
            },
        )
        self._merge_job(item)
        html = self._page(f"?date={DAY.isoformat()}")
        for text in (
            "PR #399",
            "rcpt-readable",
            "throughput C1 113 / C2 152 tg t/s",
            "2 legs",
            "paired baseline rcpt-base",
            "quality BFCL 2/2, house 3/4",
            "max_tokens 4096",
        ):
            self.assertIn(text, html)
        for blob in (
            "{&#x27;",
            "&#x27;aggregate&#x27;",
            "&#x27;cells&#x27;",
            "&#x27;axes&#x27;",
        ):
            self.assertNotIn(blob, html)

    def test_partial_evidence_payload_renders_cleanly(self) -> None:
        item = self._item(title="partial arm", recipe_path="recipes/3d/arm.yaml")
        self._receipt(
            item,
            receipt_id="rcpt-partial",
            throughput={"cells": [{"concurrency": 2, "tg_ts_mean": 152.4}]},
            quality={"axes": {"house": {"ok": True}}},
        )
        self._merge_job(item)
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("throughput C2 152 tg t/s", html)
        self.assertNotIn("{&#x27;", html)
        self.assertNotIn("&#x27;cells&#x27;", html)
        self.assertNotIn("&#x27;axes&#x27;", html)

    def test_failures_humanize_omp_and_json_error_details(self) -> None:
        item = self._item(title="failing card")
        self._run(
            item,
            stage="watch",
            status="failed",
            error_class="nonzero_exit",
            error_detail=(
                'omp exited 143: ss\\", \\"decision\\", \\"recommendation\\": ...'
                ', "usage": {"totalTokens": 0}, "errorMessage": "Previous OMP process"'
            ),
            started_at=f"{DAY.isoformat()}T09:00:00.000000Z",
        )
        self._run(
            item,
            stage="fit_assessment",
            status="failed",
            error_class="schema_error",
            error_detail='{"error": {"message": "bad payload"}}',
            started_at=f"{DAY.isoformat()}T10:00:00.000000Z",
        )
        self._run(
            item,
            stage="pre_production",
            status="failed",
            error_class="config",
            error_detail="must be one of ['authoring', 'backlog'], got 'x'",
            started_at=f"{DAY.isoformat()}T11:00:00.000000Z",
        )
        rows = {
            row["error_class"]: row["detail"]
            for row in self._report()["failures"]["runs"]
        }
        self.assertEqual(rows["nonzero_exit"], "omp exited 143: SIGTERM")
        self.assertEqual(rows["schema_error"], "bad payload")
        self.assertEqual(
            rows["config"], "must be one of authoring, backlog, got 'x'"
        )
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("omp exited 143: SIGTERM", html)
        self.assertIn("bad payload", html)
        self.assertIn("must be one of authoring, backlog, got", html)
        for raw in ("&#x27;decision&#x27;", "&quot;usage&quot;", "errorMessage"):
            self.assertNotIn(raw, html)

    def test_resolver_notice_renders_with_its_links(self) -> None:
        case_item, affected, _gate = self._resolver_stop()
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("System notices", html)
        self.assertIn(f"/board/items/{case_item.id}/detail/", html)
        self.assertIn(f"/board/items/{case_item.id}/conversation/", html)
        self.assertIn(affected.title, html)
        self.assertIn("/board/gates/", html)
        self.assertIn("3 attempts", html)

    def test_quiet_notices_day_prints_the_none_line(self) -> None:
        self._resolver_stop(state="turn_ceiling_exhausted")
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("System notices", html)
        self.assertIn("None: no total failure was recorded on this UTC day.", html)
        self.assertNotIn("/conversation/", html)

    def test_budget_verdict_renders_in_system_notices(self) -> None:
        item, _payload = self._budget_verdict()
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("System notices", html)
        self.assertIn(f"/board/items/{item.id}/detail/", html)
        self.assertIn("budget exhausted at inclusion_assessment", html)
        self.assertIn("5.50 h ceiling", html)

    def test_wait_outcomes_render_plain_columns(self) -> None:
        item = self._item(title="expired technical wait")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO events (ts, entity_type, entity_id, event_type, actor, payload_json)"
                " VALUES (?, 'item', ?, 'wait.resolved', 'startup', ?)",
                (
                    f"{DAY.isoformat()}T12:10:00.000000Z",
                    item.id,
                    json.dumps(
                        {
                            "state": "technical_wait",
                            "outcome": "retire",
                            "reason": "technical_unresolved:boom",
                            "deadline": f"{DAY.isoformat()}T12:00:00.000000Z",
                        }
                    ),
                ),
            )
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("Wait outcomes", html)
        for column in ("<th>Card</th>", "<th>Result</th>", "<th>Reason</th>", "<th>When</th>"):
            self.assertIn(column, html)
        self.assertIn("expired technical wait", html)
        self.assertIn("retired", html)
        self.assertIn("technical_unresolved:boom", html)

    def test_day_before_the_ledger_names_it(self) -> None:
        item = self._item()
        self._run(item)
        html = self._page("?date=2026-12-01")
        self.assertIn("No stage run was recorded on this UTC day.", html)
        self.assertIn("The run ledger starts at", html)

    def test_discovery_rejected_list_renders(self) -> None:
        import json as _json

        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO events (ts, entity_type, entity_id, event_type, actor, payload_json) "
                "VALUES (?, 'discovery', 'disc-daily-1', 'discovery.finished', 'discovery', ?)",
                (
                    DAY_START,
                    _json.dumps(
                        {
                            "ok": True,
                            "discovered": ["item-a", "item-b"],
                            "screen_report": [
                                {"title": "Sketchy Card", "decision": "rejected",
                                 "reason": "low_confidence", "detail": "score 50"},
                                {"title": "Fine Card", "decision": "accepted"},
                            ],
                        }
                    ),
                ),
            )
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("1 sweep", html)
        self.assertIn("2 candidates accepted", html)
        self.assertIn("1 refused", html)
        self.assertIn("<code>low_confidence</code>", html)
        self.assertIn("Sketchy Card", html)

    def test_unattributed_split_is_printed(self) -> None:
        item = self._item()
        self._run(item, cost=0.5, model="model-a")
        self._run(item, cost=0.25)
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("unattributed $0.25", html)

    def test_ship_repin_and_decision_render(self) -> None:
        item = self._repin_item(title="container pin drift")
        self._bypass(item, boot="rcpt-boot")
        self._merge_job(item)
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("container pin drift", html)
        self.assertIn(f"/board/items/{item.id}/detail/", html)
        self.assertIn("PR #399", html)
        self.assertIn("Approved by autonomy", html)
        self.assertIn("rcpt-boot", html)
        self.assertIn(f"container: {OLD_REF}", html)

    def test_attended_repin_names_the_resolver(self) -> None:
        item = self._repin_item(title="attended repin")
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Ship the re-pin",
            details={"recommendation": "ship"},
            actor="operator",
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator", note="looks right")
        self._merge_job(item)
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("Approved by operator", html)
        self.assertIn("looks right", html)

    def test_repin_gap_line_renders(self) -> None:
        item = self._repin_item()
        self._merge_job(item)
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("no ship decision is recorded for this item", html)

    def test_security_tolerated_ship_renders_one_row_with_cves_cvss_kev_band_and_receipt(self) -> None:
        item = self._security_item(
            security={
                "cves": ["CVE-2026-1111"],
                "max_cvss": 9.8,
                "kev": True,
                "evidence": [
                    {
                        "cve": "CVE-2026-1111",
                        "cvss": 9.8,
                        "kev": True,
                        "source": "https://api.github.com/advisories",
                        "fetched_at": f"{DAY.isoformat()}T09:00:00.000000Z",
                    }
                ],
                "regression": {
                    "pin": {"field": "container", "from": OLD_REF, "to": NEW_REF},
                    "metric": "decode",
                    "cell": "tg128",
                    "measured": 100.0,
                    "baseline": 110.0,
                    "delta_pct": 9.09,
                    "tolerated_pct": 12.0,
                    "receipt_id": "rcpt-sec",
                    "pr_number": 399,
                },
            }
        )
        self._merge_job(item)
        rows = self._report()["security"]["rows"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["recipe_path"], "recipes/3d/arm.yaml")
        self.assertEqual(row["cves"], [{"id": "CVE-2026-1111", "cvss": 9.8, "kev": True}])
        self.assertEqual(row["max_cvss"], 9.8)
        self.assertTrue(row["kev"])
        self.assertEqual(row["tolerated_pct"], 12.0)
        self.assertEqual(row["receipt_id"], "rcpt-sec")
        self.assertEqual(row["shipped_at"], f"{DAY.isoformat()}T19:45:00.000000Z")
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("Security re-pins", html)
        self.assertIn("CVE-2026-1111 CVSS 9.8 KEV", html)
        self.assertIn("within a 12.0% band", html)
        self.assertIn("rcpt-sec", html)
        self.assertIn("recipes/3d/arm.yaml", html)
        self.assertNotIn("zz-arm-retest", html)

    def test_day_without_a_security_tolerated_ship_renders_the_sentence(self) -> None:
        item = self._repin_item()
        self._merge_job(item)
        self.assertEqual(self._report()["security"]["rows"], [])
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("No security-tolerated regression was shipped on this day.", html)

    def test_failures_and_gates_and_boots_render(self) -> None:
        item = self._item(title="failing card")
        self._run(item, status="failed", error_class="timeout", error_detail="boom")
        self._finding("k1", "stall", "warn", first_seen=f"{DAY.isoformat()}T09:00:00.000000Z")
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Ship verdict",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "question": "Ship?",
            },
            gate_id="gate-render",
            actor="operator",
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")
        self._stamp("gates", gate.id, resolved_at=f"{DAY.isoformat()}T11:00:00.000000Z")
        self._receipt(item)
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn("timeout", html)
        self.assertIn("boom", html)
        self.assertIn("stall", html)
        self.assertIn("Ship verdict", html)
        self.assertIn("recipes/3d/arm.yaml", html)
        self.assertIn(f"/board/items/{item.id}/detail/", html)
        self.assertIn("123 s", html)
        self.assertIn("/board/receipts/", html)

    def test_bad_and_future_dates_are_400(self) -> None:
        for query in ("?date=2026-13-40", "?date=2999-01-01", "?date=nonsense"):
            with self.subTest(query=query):
                response = self._get(query)
                self.assertEqual(response.status_code, 400, query)

    def test_bare_url_defaults_to_yesterday(self) -> None:
        yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
        html = self._page()
        self.assertIn(f"UTC day {yesterday.isoformat()}", html)

    def test_nav_entry_points_at_the_page(self) -> None:
        html = self._page(f"?date={DAY.isoformat()}")
        self.assertIn('href="/board/spend/daily/"', html)
        self.assertIn("Daily report", html)

    def test_daily_money_matches_the_budget_page_for_the_same_window(self) -> None:
        item = self._item()
        self._run(item, cost=0.4, model="model-a")
        self._run(item, cost=0.35, model="model-a")
        self.store.update({"window": "daily"}, actor="test")
        anchor = datetime(2026, 12, 7, 18, 0, 0, tzinfo=timezone.utc)
        _django_ready()
        from django.test import Client, override_settings

        from autofactory.webdjango import services

        api = FactoryAPI(self.db, budget_store=self.store)
        old = os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        services.configure(api)
        try:
            with mock.patch("autofactory.spend._as_utc", return_value=anchor):
                with override_settings(ALLOWED_HOSTS=["testserver"]):
                    budget_html = Client().get("/board/budget/").content.decode("utf-8")
                    daily_html = Client().get(
                        f"/board/spend/daily/?date={DAY.isoformat()}"
                    ).content.decode("utf-8")
        finally:
            services.reset()
            if old is not None:
                os.environ["AUTOFACTORY_BOARD_API_URL"] = old
        budget_spend = re.search(
            r"Measured spend</span><span class=\"field-value\">\$([0-9.]+)", budget_html
        )
        daily_spend = re.search(
            r"Measured spend</span><span class=\"field-value\"><a[^>]*>\$([0-9.]+)", daily_html
        )
        self.assertIsNotNone(budget_spend, budget_html[:4000])
        self.assertIsNotNone(daily_spend, daily_html[:4000])
        self.assertEqual(budget_spend.group(1), "0.75")
        self.assertEqual(daily_spend.group(1), budget_spend.group(1))


if __name__ == "__main__":
    unittest.main()

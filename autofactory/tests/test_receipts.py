"""Unit tests and negative controls for field-based receipt verification (receipts.py)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from autofactory.benchmarks.receipts import evaluate_measured, record_verified_receipt
from autofactory.db import FactoryDB
from autofactory.models import ItemKind


def _valid_chat_tp() -> dict:
    return {
        "ok": True,
        "returncode": 0,
        "cells": [
            {"concurrency": 1, "samples": 3, "tg_ts_mean": 82.4, "tg_ts_median": 82.1, "decode_measurable": True},
            {"concurrency": 10, "samples": 3, "tg_ts_mean": 340.5, "tg_ts_median": 339.0, "decode_measurable": True},
        ],
    }


def _valid_chat_quality() -> dict:
    return {
        "ok": True,
        "axes": {
            "contract": {"ok": True, "passed": 2, "total": 2, "error_count": 0},
            "house": {"ok": True, "passed": 4, "total": 4, "error_count": 0},
        },
    }


class ReceiptVerificationTests(unittest.TestCase):
    def test_valid_chat_pooling_decision_media_receipts_pass(self) -> None:
        v_chat = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
        )
        self.assertTrue(v_chat.measured, v_chat.reasons)

        v_pool = evaluate_measured(
            lane_kind="pooling",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput={
                "dim_ok": True,
                "cells": [{"concurrency": 1, "succeeded": 4, "failed": 0, "units_per_sec": 120.5}],
            },
        )
        self.assertTrue(v_pool.measured, v_pool.reasons)

        v_dec = evaluate_measured(
            lane_kind="decision",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput={
                "cells": [{"concurrency": 4, "succeeded": 8, "failed": 0, "req_per_sec": 45.2, "accuracy": 1.0}],
            },
        )
        self.assertTrue(v_dec.measured, v_dec.reasons)

        v_med = evaluate_measured(
            lane_kind="media",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput={
                "tasks_requested": 2,
                "tasks_succeeded": 2,
                "tasks_per_sec": 0.4,
                "samples": [
                    {"format_valid": True, "bytes_written": 1024},
                    {"format_valid": True, "bytes_written": 1024},
                ],
            },
        )
        self.assertTrue(v_med.measured, v_med.reasons)

    def test_flung_impossible_rates_and_unevidenced_decode_never_measure(self) -> None:
        """rcpt-5226856c9749: c1 tg 4,138 from one sampler block and pp 760,479 from a pre-generation chunk."""
        fl = {
            "ok": True,
            "returncode": 0,
            "cells": [
                {
                    "concurrency": 1,
                    "samples": 5,
                    "tg_ts_mean": None,
                    "decode_measurable": False,
                    "decode_reason": "decode rate 4138.47 tok/s exceeds the GB10 physical roof 1000 tok/s",
                    "pp_ts_mean": None,
                    "pp_reason": "pp 760479.00 tok/s came from a pre-generation chunk",
                },
                {"concurrency": 2, "samples": 5, "tg_ts_mean": 17.12, "decode_measurable": True},
            ],
        }
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=fl,
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v.measured)
        joined = " ".join(v.reasons)
        self.assertIn("throughput.cells[0] decode not measurable", joined)
        self.assertIn("GB10 physical roof", joined)
        self.assertIn("throughput.cells[0] pp not recorded", joined)

        # Mutation proof: dropping the impossible cell makes the same receipt measure.
        fl["cells"] = [
            {"concurrency": 2, "samples": 5, "tg_ts_mean": 17.12, "decode_measurable": True},
            {"concurrency": 10, "samples": 5, "tg_ts_mean": 9.96, "decode_measurable": True},
        ]
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=fl,
            quality=_valid_chat_quality(),
        )
        self.assertTrue(v.measured, v.reasons)

        # Legacy row without the evidence field fails closed, never passes on tg alone.
        v_legacy = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput={
                "ok": True,
                "returncode": 0,
                "cells": [{"concurrency": 1, "samples": 5, "tg_ts_mean": 4138.47}],
            },
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_legacy.measured)
        self.assertTrue(
            any("missing decode measurability evidence" in r for r in v_legacy.reasons),
            v_legacy.reasons,
        )

    def test_presence_only_empty_ladder_and_rc0_negative_control(self) -> None:
        """Negative control: rc=0 + non-empty artifact map with empty cells MUST evaluate measured=False."""
        v_empty = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput={
                "ok": False,
                "returncode": 0,
                "artifact_sha256": {"ladder.yaml": "abc123", "runs/empty.json": "def456"},
                "cells": [],
            },
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_empty.measured)
        self.assertTrue(any("empty" in r for r in v_empty.reasons))

        # Prefill-only cell smuggled into cells list is ALSO rejected.
        v_prefill = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput={
                "ok": True,
                "cells": [{"concurrency": 1, "samples": 1, "tg_ts_mean": 5000.0, "is_context_prefill_phase": True}],
            },
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_prefill.measured)

        # Earlyoom / cgroup OOM or failed boot NEVER evaluates measured=True.
        v_oom = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="earlyoom-terminated",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_oom.measured)

        # Missing metrics scrape when required evaluates measured=False.
        v_metrics = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
            metrics_status={"ok": False},
            require_metrics_scrape=True,
        )
        self.assertFalse(v_metrics.measured)

    def test_record_verified_receipt_persists_sqlite_and_atomic_json(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        item = db.create_item(kind=ItemKind.MODEL, title="Test model")
        with tempfile.TemporaryDirectory() as td:
            receipt_dir = Path(td) / "rcpt-1"
            receipt, verdict, json_path = record_verified_receipt(
                db,
                item_id=item.id,
                lane_kind="chat",
                recipe_path="recipes/qwen4/test.yaml",
                hosts=("node-31",),
                boot_verdict="healthy",
                oom_verdict="clean",
                receipt_dir=receipt_dir,
                sparkrun_task_id="boot42",
                ttr_s=45.2,
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
            )
            self.assertTrue(verdict.measured)
            self.assertTrue(receipt.measured)
            self.assertTrue(json_path.is_file())
            disk = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(disk["receipt_id"], receipt.id)
            self.assertTrue(disk["measured"])
            stored = db.get_receipt(receipt.id)
            assert stored is not None
            self.assertTrue(stored.measured)
        db.close()


if __name__ == "__main__":
    unittest.main()

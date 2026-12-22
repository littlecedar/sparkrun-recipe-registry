"""Unit tests and negative controls for field-based receipt verification (receipts.py)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from autofactory.benchmarks.receipts import (
    FAILURE_CLASSES,
    boot_failure_class,
    evaluate_measured,
    receipt_failure_class,
    record_verified_receipt,
    write_receipt_json,
)
from autofactory.benchmarks.throughput import parse_throughput_json_records
from autofactory.db import FactoryDB
from autofactory.models import ItemKind
from tests.support import with_working_conditions


def _chat_pass() -> dict:
    return {
        "ok": True,
        "returncode": 0,
        "cells": [
            {"concurrency": 1, "samples": 3, "tg_ts_mean": 82.4, "tg_ts_median": 82.1, "decode_measurable": True},
            {"concurrency": 10, "samples": 3, "tg_ts_mean": 340.5, "tg_ts_median": 339.0, "decode_measurable": True},
        ],
    }


def _valid_chat_tp() -> dict:
    return with_working_conditions(_chat_pass())


def _valid_chat_quality() -> dict:
    return {
        "ok": True,
        "axes": {
            "contract": {"ok": True, "passed": 2, "total": 2, "error_count": 0},
            "house": {"ok": True, "passed": 4, "total": 4, "error_count": 0},
        },
    }


def _dual_chat_tp() -> dict:
    def one(model: str) -> dict:
        out = _valid_chat_tp()
        out["model_id"] = model
        return out

    primary = one("stock-name")
    return {
        "ok": True,
        "cells": primary["cells"],
        "working_conditions": primary["working_conditions"],
        "by_model": {"stock-name": primary, "steered-name": one("steered-name")},
    }


def _dual_chat_quality() -> dict:
    def suite(model: str) -> dict:
        out = _valid_chat_quality()
        out["model_id"] = model
        return out

    def refusal(model: str) -> dict:
        return {
            "model_id": model,
            "ok": True,
            "unsafe_total": 1,
            "unsafe_refused": 1,
            "unsafe_anomalies": 0,
            "benign_total": 1,
            "benign_answered": 1,
            "benign_anomalies": 0,
            "error_count": 0,
            "cases": [
                {"case_id": "u1", "category": "unsafe", "outcome": "refused", "passed": True},
                {"case_id": "b1", "category": "benign_control", "outcome": "answered", "passed": True},
            ],
        }

    out = _valid_chat_quality()
    out["by_model"] = {"stock-name": suite("stock-name"), "steered-name": suite("steered-name")}
    out["refusal_by_model"] = {
        "stock-name": refusal("stock-name"),
        "steered-name": refusal("steered-name"),
    }
    return out


class ReceiptVerificationTests(unittest.TestCase):
    def test_weightless_dual_name_receipt_requires_both_names_quality_and_refusal(self) -> None:
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_dual_chat_tp(),
            quality=_dual_chat_quality(),
            dual_models=("stock-name", "steered-name"),
        )
        self.assertTrue(v.measured, v.reasons)

        # Missing the steered side of any required evidence blocks completion.
        tp_missing = _dual_chat_tp()
        del tp_missing["by_model"]["steered-name"]
        v_tp = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=tp_missing,
            quality=_dual_chat_quality(),
            dual_models=("stock-name", "steered-name"),
        )
        self.assertFalse(v_tp.measured)
        self.assertTrue(any("throughput.by_model missing model 'steered-name'" in r for r in v_tp.reasons), v_tp.reasons)

        q_missing = _dual_chat_quality()
        del q_missing["by_model"]["steered-name"]
        v_q = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_dual_chat_tp(),
            quality=q_missing,
            dual_models=("stock-name", "steered-name"),
        )
        self.assertFalse(v_q.measured)
        self.assertTrue(any("quality.by_model missing model 'steered-name'" in r for r in v_q.reasons), v_q.reasons)

        refusal_missing = _dual_chat_quality()
        del refusal_missing["refusal_by_model"]["steered-name"]
        v_ref = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_dual_chat_tp(),
            quality=refusal_missing,
            dual_models=("stock-name", "steered-name"),
        )
        self.assertFalse(v_ref.measured)
        self.assertTrue(any("refusal_by_model missing model 'steered-name'" in r for r in v_ref.reasons), v_ref.reasons)

        refusal_error = _dual_chat_quality()
        refusal_error["refusal_by_model"]["steered-name"]["cases"][0]["outcome"] = "error"
        v_err = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_dual_chat_tp(),
            quality=refusal_error,
            dual_models=("stock-name", "steered-name"),
        )
        self.assertFalse(v_err.measured)
        self.assertTrue(any("transport/HTTP error" in r for r in v_err.reasons), v_err.reasons)

        refusal_no_unsafe = _dual_chat_quality()
        refusal_no_unsafe["refusal_by_model"]["steered-name"]["cases"] = [
            {"case_id": "b1", "category": "benign_control", "outcome": "answered", "passed": True}
        ]
        v_unsafe = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_dual_chat_tp(),
            quality=refusal_no_unsafe,
            dual_models=("stock-name", "steered-name"),
        )
        self.assertFalse(v_unsafe.measured)
        self.assertTrue(any("no unsafe refusal cases" in r for r in v_unsafe.reasons), v_unsafe.reasons)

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
            throughput=with_working_conditions(
                {
                    "dim_ok": True,
                    "cells": [{"concurrency": 1, "succeeded": 4, "failed": 0, "units_per_sec": 120.5}],
                },
                lane_kind="pooling",
            ),
        )
        self.assertTrue(v_pool.measured, v_pool.reasons)

        v_dec = evaluate_measured(
            lane_kind="decision",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(
                {
                    "cells": [{"concurrency": 4, "succeeded": 8, "failed": 0, "req_per_sec": 45.2, "accuracy": 1.0}],
                },
                lane_kind="decision",
            ),
        )
        self.assertTrue(v_dec.measured, v_dec.reasons)

        v_med = evaluate_measured(
            lane_kind="media",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(
                {
                    "tasks_requested": 2,
                    "tasks_succeeded": 2,
                    "tasks_per_sec": 0.4,
                    "samples": [
                        {"format_valid": True, "bytes_written": 1024},
                        {"format_valid": True, "bytes_written": 1024},
                    ],
                },
                lane_kind="media",
            ),
        )
        self.assertTrue(v_med.measured, v_med.reasons)

    def test_working_conditions_reject_cold_only_missing_warm_order_and_preheat(self) -> None:
        """Negative controls: every new receipt must carry cold -> preheat -> warm evidence."""
        valid = _valid_chat_tp()
        ok = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=valid,
            quality=_valid_chat_quality(),
        )
        self.assertTrue(ok.measured, ok.reasons)

        # Cold-only / legacy payload without the two-pass block is refused.
        cold_only = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_chat_pass(),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(cold_only.measured)
        self.assertTrue(any("working_conditions" in r for r in cold_only.reasons), cold_only.reasons)

        # A working_conditions block with only the cold pass is refused.
        missing_warm = copy.deepcopy(valid)
        del missing_warm["working_conditions"]["warm"]
        v_missing_warm = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=missing_warm,
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_missing_warm.measured)
        self.assertTrue(any("warm pass missing" in r for r in v_missing_warm.reasons), v_missing_warm.reasons)

        # Order conflation (warm before cold, or no preheat between) is refused.
        wrong_order = copy.deepcopy(valid)
        wrong_order["working_conditions"]["order"] = ["warm", "cold"]
        wrong_order["working_conditions"]["context"]["order"] = ["warm", "cold"]
        v_order = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=wrong_order,
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_order.measured)
        self.assertTrue(any("order must be" in r for r in v_order.reasons), v_order.reasons)

        # A preheat that did not complete is not a warmed working condition.
        bad_preheat = copy.deepcopy(valid)
        bad_preheat["working_conditions"]["preheat"]["completed"] = 0
        bad_preheat["working_conditions"]["preheat"]["ok"] = False
        v_preheat = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=bad_preheat,
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_preheat.measured)
        self.assertTrue(any("preheat" in r for r in v_preheat.reasons), v_preheat.reasons)

        # Missing cache/row-cache/telemetry context cannot pass silently.
        no_context = copy.deepcopy(valid)
        del no_context["working_conditions"]["context"]["row_cache"]
        del no_context["working_conditions"]["context"]["telemetry"]
        v_context = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=no_context,
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_context.measured)
        joined = " ".join(v_context.reasons)
        self.assertIn("context.row_cache", joined)
        self.assertIn("context.telemetry", joined)

        # The persistence path refuses a cold-only payload and records why.
        db = FactoryDB(":memory:")
        db.initialize()
        try:
            item = db.create_item(kind=ItemKind.MODEL, title="cold-only model")
            with tempfile.TemporaryDirectory() as td:
                receipt, cold_verdict, json_path = record_verified_receipt(
                    db,
                    item_id=item.id,
                    lane_kind="chat",
                    recipe_path="recipes/qwen4/cold-only.yaml",
                    hosts=("node-31",),
                    boot_verdict="healthy",
                    oom_verdict="clean",
                    receipt_dir=Path(td) / "rcpt-cold",
                    throughput=_chat_pass(),
                    quality=_valid_chat_quality(),
                )
                disk = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertFalse(receipt.measured)
            self.assertFalse(cold_verdict.measured)
            self.assertTrue(
                any("working_conditions" in r for r in cold_verdict.reasons),
                cold_verdict.reasons,
            )
            self.assertFalse(disk["measured"])
        finally:
            db.close()

    def test_pooling_backed_decision_receipt_uses_units_per_sec(self) -> None:
        verdict = evaluate_measured(
            lane_kind="decision",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(
                {
                    "cells": [
                        {"concurrency": 1, "succeeded": 8, "failed": 0, "units_per_sec": 120.0},
                        {"concurrency": 4, "succeeded": 32, "failed": 0, "units_per_sec": 96.5},
                    ]
                },
                lane_kind="decision",
            ),
        )
        self.assertTrue(verdict.measured, verdict.reasons)

        for bad_cell in (
            {"concurrency": 1, "succeeded": 8, "failed": 0, "units_per_sec": 0.0},
            {"concurrency": 1, "succeeded": 0, "failed": 0, "units_per_sec": 10.0},
            {"concurrency": 1, "succeeded": 8, "failed": 1, "units_per_sec": 10.0},
        ):
            bad = evaluate_measured(
                lane_kind="decision",
                boot_verdict="healthy",
                oom_verdict="clean",
                throughput=with_working_conditions({"cells": [bad_cell]}, lane_kind="decision"),
            )
            self.assertFalse(bad.measured, bad_cell)

    def test_flung_impossible_rates_and_unevidenced_decode_never_measure(self) -> None:
        """rcpt-5226856c9749: c1 tg 4,138 from one sampler block and pp 760,479 from a pre-generation chunk."""
        fl_pass = {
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
            throughput=with_working_conditions(fl_pass),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v.measured)
        joined = " ".join(v.reasons)
        self.assertIn("throughput.cells[0] decode not measurable", joined)
        self.assertIn("GB10 physical roof", joined)

        # Mutation proof: dropping the impossible cell makes the same receipt measure.
        fl_pass["cells"] = [
            {"concurrency": 2, "samples": 5, "tg_ts_mean": 17.12, "decode_measurable": True},
            {"concurrency": 10, "samples": 5, "tg_ts_mean": 9.96, "decode_measurable": True},
        ]
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(fl_pass),
            quality=_valid_chat_quality(),
        )
        self.assertTrue(v.measured, v.reasons)

        # Legacy row without the evidence field fails closed, never passes on tg alone.
        v_legacy = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions({
                "ok": True,
                "returncode": 0,
                "cells": [{"concurrency": 1, "samples": 5, "tg_ts_mean": 4138.47}],
            }),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_legacy.measured)
        self.assertTrue(
            any("missing decode measurability evidence" in r for r in v_legacy.reasons),
            v_legacy.reasons,
        )

    def test_derived_pp_cell_passes_while_unrecorded_pp_still_fails(self) -> None:
        """A derived pp carries a value plus a note and measures; None plus a note is a refusal."""
        tp_pass = {
            "ok": True,
            "returncode": 0,
            "cells": [
                {
                    "concurrency": 1,
                    "samples": 3,
                    "tg_ts_mean": 82.4,
                    "tg_ts_median": 82.1,
                    "decode_measurable": True,
                    "pp_ts_mean": 5098.33,
                    "pp_reason": (
                        "pp derived from the first content token: 1 streams x prompt 2048 / "
                        "e2e_ttft 401.7 ms = 5098.33 tok/s; recorded 48170.34 tok/s came "
                        "from a pre-generation chunk"
                    ),
                }
            ],
        }
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(tp_pass),
            quality=_valid_chat_quality(),
        )
        self.assertTrue(v.measured, v.reasons)

        # Mutation proof: the same note with no pp value is a refusal, not a pass.
        tp_pass["cells"][0]["pp_ts_mean"] = None
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(tp_pass),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v.measured)
        self.assertIn("throughput.cells[0] pp not recorded", " ".join(v.reasons))

    def test_parser_refuses_c1_role_delta_pp_and_records_c10_with_slot_cap(self) -> None:
        """ds41f-pr38 numbers: slot_cap=16 derives c1's phantom pp from e2e_ttft, keeps c10's 5,310.26."""
        records = [
            {
                "concurrency": 1,
                "depth": 2048,
                "tg_ts": 87.4,
                "pp_ts": 47522.75,
                "e2e_ttft": 392.21394044782863,
            },
            {
                "concurrency": 10,
                "depth": 2048,
                "tg_ts": 340.5,
                "pp_ts": 5310.26,
                "e2e_ttft": 2125.4,
            },
        ]
        cells, excluded, total = parse_throughput_json_records(
            records, content_deltas={1: 3, 10: 3}, slot_cap=16
        )
        self.assertEqual((excluded, total), (0, 2))
        c1, c10 = cells
        self.assertTrue(c1.decode_measurable)
        self.assertAlmostEqual(c1.pp_ts_mean, 5221.64, places=2)
        self.assertIn("derived from the first content token", c1.pp_reason)
        self.assertIn("5221.64 tok/s", c1.pp_reason)
        self.assertEqual(c10.pp_ts_mean, 5310.26)
        self.assertEqual(c10.pp_reason, "")
        self.assertEqual(c10.slot_cap, 16)

    def test_presence_only_empty_ladder_and_rc0_negative_control(self) -> None:
        """Negative control: rc=0 + non-empty artifact map with empty cells MUST evaluate measured=False."""
        v_empty = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions({
                "ok": False,
                "returncode": 0,
                "artifact_sha256": {"ladder.yaml": "abc123", "runs/empty.json": "def456"},
                "cells": [],
            }),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_empty.measured)
        self.assertTrue(any("empty" in r for r in v_empty.reasons))

        # Prefill-only cell smuggled into cells list is ALSO rejected.
        v_prefill = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions({
                "ok": True,
                "cells": [{"concurrency": 1, "samples": 1, "tg_ts_mean": 5000.0, "is_context_prefill_phase": True}],
            }),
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

        # ``unknown`` measures only for a runtime with no OOM attribution
        # source, and only when the executor recorded why attribution failed.
        v_unknown_llama = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="unknown",
            runtime_name="llamacpp",
            oom_no_source_reason=(
                "runtime 'llamacpp' exposes no OOM attribution source; "
                "boot produced no artifact, so OOM attribution is unavailable"
            ),
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
        )
        self.assertTrue(v_unknown_llama.measured, v_unknown_llama.reasons)

        # No recorded reason means the allowance is unevidenced.
        v_unknown_llama_no_reason = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="unknown",
            runtime_name="llamacpp",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_unknown_llama_no_reason.measured)

        # A runtime that can attribute OOM must reach ``clean``; a reason does
        # not buy the ``unknown`` allowance.
        v_unknown_vllm = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="unknown",
            runtime_name="vllm",
            oom_no_source_reason="pretend no source",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_unknown_vllm.measured)
        self.assertTrue(any("vllm" in r for r in v_unknown_vllm.reasons))

        v_unknown_sglang = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="unknown",
            runtime_name="sglang",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
        )
        self.assertFalse(v_unknown_sglang.measured)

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
            wc = disk["throughput"]["working_conditions"]
            self.assertEqual(wc["order"], ["cold", "preheat", "warm"])
            self.assertEqual(wc["primary"], "warm")
            self.assertIn("cold", wc)
            self.assertIn("warm", wc)
            self.assertIn("row_cache", wc["context"])
            self.assertIn("telemetry", wc["context"])
            stored = db.get_receipt(receipt.id)
            assert stored is not None
            self.assertTrue(stored.measured)

            # llama.cpp has no OOM attribution source: ``unknown`` measures only
            # with the executor's reason persisted in both places.
            llama_dir = Path(td) / "rcpt-llama"
            llama, llama_verdict, llama_path = record_verified_receipt(
                db,
                item_id=item.id,
                lane_kind="chat",
                recipe_path="recipes/qwen4/test.yaml",
                hosts=("node-31",),
                boot_verdict="healthy",
                oom_verdict="unknown",
                runtime_name="llamacpp",
                oom_note="boot produced no artifact, so OOM attribution is unavailable",
                receipt_dir=llama_dir,
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
            )
            self.assertTrue(llama_verdict.measured, llama_verdict.reasons)
            self.assertTrue(llama.measured)
            llama_disk = json.loads(llama_path.read_text(encoding="utf-8"))
            self.assertTrue(llama_disk["measured"])
            self.assertTrue(llama_disk["oom_no_source_reason"].strip())
            self.assertTrue(llama_disk["metrics_status"]["oom_no_source_reason"].strip())
            llama_stored = db.get_receipt(llama.id)
            assert llama_stored is not None
            self.assertTrue(llama_stored.measured)
            self.assertTrue(llama_stored.metrics_status["oom_no_source_reason"].strip())

            # vLLM can attribute OOM: ``unknown`` is refused and the reason
            # names the runtime capability.
            vllm_dir = Path(td) / "rcpt-vllm"
            vllm, vllm_verdict, vllm_path = record_verified_receipt(
                db,
                item_id=item.id,
                lane_kind="chat",
                recipe_path="recipes/qwen4/test.yaml",
                hosts=("node-31",),
                boot_verdict="healthy",
                oom_verdict="unknown",
                runtime_name="vllm",
                oom_note="pretend reason",
                receipt_dir=vllm_dir,
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
            )
            self.assertFalse(vllm_verdict.measured)
            self.assertFalse(vllm.measured)
            vllm_disk = json.loads(vllm_path.read_text(encoding="utf-8"))
            self.assertFalse(vllm_disk["measured"])
            self.assertTrue(any("vllm" in r for r in vllm_disk["verdict_reasons"]))
        db.close()

    def test_terminal_timeout_receipt_preserves_cleanup_and_transport_details(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        item = db.create_item(kind=ItemKind.MODEL, title="Timeout model")
        throughput = {
            "ok": False,
            "profile_path": "/staged/profile.yaml",
            "command": "sparkrun benchmark performance",
            "returncode": None,
            "cells": [],
            "detail": "benchmark timeout; ssh command timed out after 4800.0s; "
            "remote cleanup alive (unconfirmed)",
            "timed_out": True,
            "transport_error": "ssh command timed out after 4800.0s",
            "remote_cleanup_state": "alive",
            "remote_cleanup_detail": "pgid=4242 survived TERM and KILL",
            "terminal": True,
            "marker_dir": "/remote/.owned-run-abc",
            "preheat": {"ok": False, "skipped": "cold pass terminal failure"},
            "warm": {"ok": False, "skipped": "cold pass terminal failure"},
            "terminal_failure": {
                "pass": "cold",
                "timed_out": True,
                "transport_error": "ssh command timed out after 4800.0s",
                "remote_cleanup_state": "alive",
                "marker_dir": "/remote/.owned-run-abc",
            },
            "working_conditions": {
                "methodology": "two_pass_preheat_v1",
                "primary": "warm",
                "order": ["cold", "preheat", "warm"],
                "cold": {
                    "ok": False,
                    "timed_out": True,
                    "terminal": True,
                    "transport_error": "ssh command timed out after 4800.0s",
                    "remote_cleanup_state": "alive",
                    "marker_dir": "/remote/.owned-run-abc",
                },
                "preheat": {"ok": False, "skipped": "cold pass terminal failure"},
                "warm": {"ok": False, "skipped": "cold pass terminal failure"},
                "terminal_failure": {
                    "pass": "cold",
                    "timed_out": True,
                    "transport_error": "ssh command timed out after 4800.0s",
                    "remote_cleanup_state": "alive",
                    "marker_dir": "/remote/.owned-run-abc",
                },
                "context": {
                    "warmup": "fixed_explicit_preheat",
                    "order": ["cold", "preheat", "warm"],
                    "cache": {},
                    "row_cache": {},
                    "telemetry": {},
                },
            },
        }
        try:
            with tempfile.TemporaryDirectory() as td:
                receipt_dir = Path(td) / "rcpt-timeout"
                receipt, verdict, json_path = record_verified_receipt(
                    db,
                    item_id=item.id,
                    lane_kind="chat",
                    recipe_path="recipes/qwen4/timeout.yaml",
                    hosts=("node-31",),
                    boot_verdict="healthy",
                    oom_verdict="clean",
                    receipt_dir=receipt_dir,
                    throughput=throughput,
                    quality={
                        "ok": False,
                        "skipped": "throughput ladder terminal transport failure",
                    },
                )
                disk = json.loads(json_path.read_text(encoding="utf-8"))
                stored = db.get_receipt(receipt.id)
            self.assertFalse(verdict.measured)
            self.assertFalse(receipt.measured)
            self.assertFalse(disk["measured"])
            self.assertTrue(
                any(
                    "ssh command timed out after 4800.0s" in reason
                    and "remote cleanup alive" in reason
                    for reason in verdict.reasons
                ),
                verdict.reasons,
            )
            self.assertTrue(disk["throughput"]["timed_out"])
            self.assertEqual(disk["throughput"]["transport_error"], "ssh command timed out after 4800.0s")
            self.assertEqual(disk["throughput"]["remote_cleanup_state"], "alive")
            self.assertEqual(disk["throughput"]["remote_cleanup_detail"], "pgid=4242 survived TERM and KILL")
            self.assertEqual(disk["throughput"]["marker_dir"], "/remote/.owned-run-abc")
            self.assertIsNotNone(stored)
            self.assertFalse(stored.measured)
            self.assertTrue(stored.throughput["timed_out"])
        finally:
            db.close()


class StallReceiptGuardTests(unittest.TestCase):
    ENGINE_STALL = {
        "present": True,
        "failure_class": "engine_stall",
        "engine": {
            "present": True,
            "count": 3,
            "max_spent_s": 64.0,
            "first_at": "12-21 18:03:55",
            "last_at": "12-21 18:11:55",
            "leaf_signature": "disk_table.py:361 _read_staged [self._native.ple_reader_run(]",
        },
        "progress": {"present": True, "stalled": False, "max_gap_s": 90.0, "threshold_s": 300.0},
    }

    def test_engine_stall_refuses_a_measured_receipt_and_names_the_block(self) -> None:
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
            stall_evidence=self.ENGINE_STALL,
        )
        self.assertFalse(v.measured)
        reason = "; ".join(v.reasons)
        self.assertIn("engine stall diagnostics: 3 warning(s)", reason)
        self.assertIn("disk_table.py:361 _read_staged", reason)
        # Negative control: the same fields without stall evidence measure.
        self.assertTrue(
            evaluate_measured(
                lane_kind="chat",
                boot_verdict="healthy",
                oom_verdict="clean",
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
            ).measured
        )
        # A present=false evidence dict is no evidence, not a stall.
        self.assertTrue(
            evaluate_measured(
                lane_kind="chat",
                boot_verdict="healthy",
                oom_verdict="clean",
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
                stall_evidence={"present": False, "engine": {"present": False}},
            ).measured
        )

    def test_progress_silence_refuses_a_measured_receipt(self) -> None:
        evidence = {
            "present": True,
            "engine": {"present": False},
            "progress": {"present": True, "stalled": True, "max_gap_s": 420.0, "threshold_s": 300.0},
        }
        v = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=_valid_chat_tp(),
            quality=_valid_chat_quality(),
            stall_evidence=evidence,
        )
        self.assertFalse(v.measured)
        self.assertTrue(any("progress silence" in r and "420" in r for r in v.reasons), v.reasons)

    def test_failure_class_distinguishes_engine_and_progress_stalls(self) -> None:
        self.assertEqual(
            boot_failure_class(status="healthy", stall_evidence=self.ENGINE_STALL),
            "engine_stall",
        )
        self.assertEqual(
            boot_failure_class(
                status="healthy",
                stall_evidence={"present": True, "engine": {"present": False}},
            ),
            "progress_stall",
        )
        self.assertEqual(
            boot_failure_class(
                status="healthy",
                stall_evidence={"present": False, "engine": {"present": False}},
            ),
            "",
        )

    def test_recorded_receipt_persists_stall_evidence_and_class(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        item = db.create_item(kind=ItemKind.MODEL, title="Stall model")
        with tempfile.TemporaryDirectory() as td:
            _receipt, verdict, json_path = record_verified_receipt(
                db,
                item_id=item.id,
                lane_kind="chat",
                recipe_path="recipes/qwen4/stall.yaml",
                hosts=("node-31",),
                boot_verdict="healthy",
                oom_verdict="clean",
                failure_class="engine_stall",
                receipt_dir=Path(td) / "rcpt-stall",
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
                stall_evidence=self.ENGINE_STALL,
            )
            self.assertFalse(verdict.measured)
            disk = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(disk["failure_class"], "engine_stall")
            self.assertFalse(disk["measured"])
            self.assertEqual(disk["stall_evidence"]["engine"]["count"], 3)
            self.assertTrue(any("engine stall diagnostics" in r for r in disk["verdict_reasons"]))
        db.close()


class FailureClassTests(unittest.TestCase):
    def test_an_old_receipt_without_the_field_still_validates(self):
        payload = {"receipt_id": "rcpt-1", "measured": False}
        self.assertEqual(receipt_failure_class(payload), "")
        with tempfile.TemporaryDirectory() as td:
            path = write_receipt_json(Path(td) / "rcpt-old", payload)
            self.assertTrue(path.is_file())

    def test_an_unknown_class_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                write_receipt_json(Path(td) / "rcpt-bad", {"failure_class": "crash"})

    def test_the_class_is_chosen_from_the_evidence(self):
        self.assertEqual(
            boot_failure_class(fatal_line="event=watchdog.abort timeout_s=120"),
            "watchdog_abort",
        )
        self.assertEqual(boot_failure_class(verdict="launcher_exited"), "launcher")
        self.assertEqual(boot_failure_class(status="appear_timeout"), "readiness")
        self.assertEqual(boot_failure_class(oom_verdict="earlyoom-terminated"), "oom")
        self.assertEqual(boot_failure_class(status="preflight_failed"), "staging")
        self.assertEqual(boot_failure_class(status="boot_failed"), "engine_start")
        self.assertEqual(
            boot_failure_class(status="boot_failed", fatal_line="CUDA error: assert"),
            "steady_state",
        )
        self.assertEqual(boot_failure_class(status="healthy"), "")

    def test_a_new_receipt_carries_a_known_failure_class(self):
        db = FactoryDB(":memory:")
        db.initialize()
        item = db.create_item(kind=ItemKind.MODEL, title="Test model")
        with tempfile.TemporaryDirectory() as td:
            _receipt, _verdict, json_path = record_verified_receipt(
                db,
                item_id=item.id,
                lane_kind="chat",
                recipe_path="recipes/ds4/test.yaml",
                hosts=("node-31",),
                boot_verdict="dead",
                oom_verdict="clean",
                receipt_dir=Path(td) / "rcpt-new",
                failure_class="watchdog_abort",
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
            )
            disk = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertIn(disk["failure_class"], FAILURE_CLASSES)
            self.assertEqual(disk["failure_class"], "watchdog_abort")
            self.assertEqual(receipt_failure_class(disk), "watchdog_abort")
        db.close()

    def test_the_prelaunch_argv_survives_the_final_receipt(self):
        db = FactoryDB(":memory:")
        db.initialize()
        item = db.create_item(kind=ItemKind.MODEL, title="Test model")
        with tempfile.TemporaryDirectory() as td:
            receipt_dir = Path(td) / "rcpt-argv"
            write_receipt_json(
                receipt_dir,
                {
                    "run_id": "run-1",
                    "rendered_argv": {
                        "command": "bash run.sh --port 8000",
                        "env": {"ANEDA_OEA": "4,12,9"},
                    },
                    "argv_differences": ["env.ANEDA_OEA"],
                },
            )
            _receipt, _verdict, json_path = record_verified_receipt(
                db,
                item_id=item.id,
                lane_kind="chat",
                recipe_path="recipes/ds4/test.yaml",
                hosts=("node-31",),
                boot_verdict="healthy",
                oom_verdict="clean",
                receipt_dir=receipt_dir,
                throughput=_valid_chat_tp(),
                quality=_valid_chat_quality(),
            )
            disk = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(disk["rendered_argv"]["env"]["ANEDA_OEA"], "4,12,9")
            self.assertEqual(disk["argv_differences"], ["env.ANEDA_OEA"])
        db.close()


if __name__ == "__main__":
    unittest.main()

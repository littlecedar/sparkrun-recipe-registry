"""Field-based receipt verification and atomic persistence.

Never promotes an arm to ``measured=True`` based on file presence or process
return code alone.  Every lane checks parsed numeric/structured fields:
- ``chat``: ``boot_verdict == "healthy"``, ``oom_verdict == "clean"`` (or
  ``unknown`` only for a runtime with no OOM attribution source and a recorded
  ``oom_no_source_reason``), non-empty decoded throughput cells
  (``tg_ts_mean > 0``, ``samples > 0``) and
  valid quality payload (``contract`` passed and scored axes non-empty).
  Prefill (``pp_ts_mean``) is recorded opportunistically: a derived pp carries a
  value plus a note and does not invalidate a decode-measurable cell, but a
  refusal (``pp_ts_mean`` is None with a ``pp_reason``) still fails it.
- ``pooling``: non-empty cells with ``units_per_sec > 0``, ``failed == 0``,
  and ``dim_ok == True``.
- ``decision``: non-empty cells with ``req_per_sec > 0`` (or ``units_per_sec > 0``
  for a pooling-backed decision arm) and ``failed == 0``.
- ``media``: ``tasks_succeeded == tasks_requested > 0`` with valid artifacts.
- all lanes: ``throughput.working_conditions`` carries distinct cold and
  pre-heated/warm passes in order ``cold -> preheat -> warm`` with a recorded
  fixed explicit preheat and cache/row-cache/telemetry context; the warm pass is
  primary.  Cold-only, missing-warm or order-conflated payloads are refused.
  Pre-existing stored receipts keep their recorded verdict and are not re-evaluated.

A re-pin ship card's evidence is read from these same payloads, never inferred
(``repin.py``): a quality axis carries the arm's ``band`` beside its ``score``
(or ``quality.not_applicable`` with ``recorded_by``), and a candidate receipt's
``throughput.paired_baseline`` carries ``receipt_id``/``design``
(``abba``/``interleaved``)/``cell``/``tolerance_pct``. Absent fields refuse the
card; they are never filled in by a comparison across windows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping

from autofactory.benchmarks.stalls import stall_reason_text
from autofactory.benchmarks.working_conditions import (
    terminal_failure_reason,
    working_conditions_problems,
)
from autofactory.db import FactoryDB
from autofactory.models import Receipt, utc_now_iso

# The seven ways a boot fails, named from its own evidence (plan step 4), plus
# the two performance-stage stall classes a healthy-but-blocked run is refused
# with. A receipt written before the field existed carries the empty default.
FAILURE_CLASSES = (
    "launcher",
    "staging",
    "engine_start",
    "watchdog_abort",
    "readiness",
    "steady_state",
    "oom",
    "engine_stall",
    "progress_stall",
)


def receipt_failure_class(payload: dict[str, Any]) -> str:
    """The receipt's failure class; ``""`` for a receipt written before the field."""
    value = str(payload.get("failure_class") or "").strip()
    if not value:
        return ""
    if value not in FAILURE_CLASSES:
        raise ValueError(f"unknown receipt failure_class {value!r}")
    return value


def boot_failure_class(
    *,
    status: str = "",
    verdict: str = "",
    fatal_line: str = "",
    oom_verdict: str = "",
    stall_evidence: Mapping[str, Any] | None = None,
) -> str:
    """The class for one boot's or perf run's evidence, ``""`` when it did not fail."""
    text = str(fatal_line or "")
    lowered = text.lower()
    if str(oom_verdict or "") not in {"", "unknown", "clean"} or "out of memory" in lowered:
        return "oom"
    if isinstance(stall_evidence, Mapping) and stall_evidence.get("present"):
        return "engine_stall" if (
            isinstance(stall_evidence.get("engine"), Mapping)
            and stall_evidence["engine"].get("present")
        ) else "progress_stall"
    if "watchdog.abort" in text:
        return "watchdog_abort"
    if (
        verdict == "launcher_exited"
        or "aneda-launcher:" in text
        or "serve process exited" in text
    ):
        return "launcher"
    if verdict in {"timeout", "stalled"} or status == "appear_timeout":
        return "readiness"
    if status in {"boot_failed", "watchdog_failed"}:
        return "steady_state" if text else "engine_start"
    if status in {
        "preflight_failed",
        "staging_failed",
        "claim_busy",
        "placement_refused",
        "slots_insufficient",
        "cache_unhealthy",
        "guardrail_failed",
        "port_conflict",
        "daemon_down",
        "daemon_unreadable",
        "claim_error",
    }:
        return "staging"
    if status in {"job_died", "callback_error"} or verdict == "dead":
        return "steady_state"
    return ""


def _existing_receipt(receipt_dir: Path) -> dict[str, Any]:
    try:
        payload = json.loads((receipt_dir / "receipt.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


@dataclass(frozen=True)
class MeasuredVerdict:
    """Result of evaluating field-based completion predicates on a receipt."""

    measured: bool
    lane_kind: str
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "measured": self.measured,
            "lane_kind": self.lane_kind,
            "reasons": list(self.reasons),
        }


def _valid_chat_throughput_pass(throughput: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not isinstance(throughput, dict) or not throughput:
        return False, ["throughput payload missing or empty"]
    terminal_reason = terminal_failure_reason(throughput)
    if terminal_reason:
        return False, [terminal_reason]
    if throughput.get("ok") is False:
        reasons.append(f"throughput.ok is False ({throughput.get('detail') or 'no detail'})")
    cells = throughput.get("cells")
    if not isinstance(cells, list) or not cells:
        reasons.append("throughput.cells is empty (no decoded concurrency rows)")
        return False, reasons
    valid_cells = 0
    for idx, cell in enumerate(cells):
        if not isinstance(cell, dict):
            reasons.append(f"throughput.cells[{idx}] is not a dict")
            continue
        if cell.get("is_context_prefill_phase") is True:
            reasons.append(f"throughput.cells[{idx}] is a prefill-phase row, not decode")
            continue
        cell_reasons: list[str] = []
        if cell.get("decode_measurable") is not True:
            why = cell.get("decode_reason") or "missing decode measurability evidence"
            cell_reasons.append(f"throughput.cells[{idx}] decode not measurable: {why}")
        if cell.get("pp_ts_mean") is None and cell.get("pp_reason"):
            cell_reasons.append(f"throughput.cells[{idx}] pp not recorded: {cell['pp_reason']}")
        if cell_reasons:
            reasons.extend(cell_reasons)
            continue
        tg = cell.get("tg_ts_mean", cell.get("tg_ts"))
        samples = cell.get("samples", 0)
        if not isinstance(tg, (int, float)) or isinstance(tg, bool) or float(tg) <= 0.0:
            reasons.append(f"throughput.cells[{idx}] missing positive tg_ts_mean")
            continue
        if not isinstance(samples, int) or isinstance(samples, bool) or samples <= 0:
            reasons.append(f"throughput.cells[{idx}] missing positive sample count")
            continue
        valid_cells += 1
    if valid_cells == 0:
        reasons.append("zero valid decode cells in throughput payload")
    return len(reasons) == 0, reasons


def _valid_working_conditions(
    throughput: dict[str, Any],
    pass_validator: Callable[[dict[str, Any]], tuple[bool, list[str]]],
) -> tuple[bool, list[str]]:
    reasons = working_conditions_problems(throughput)
    wc = throughput.get("working_conditions") if isinstance(throughput, dict) else None
    if isinstance(wc, dict):
        for label in ("cold", "warm"):
            payload = wc.get(label)
            if isinstance(payload, dict):
                ok_pass, pass_reasons = pass_validator(payload)
                if not ok_pass:
                    reasons.extend(
                        f"working_conditions.{label}: {reason}" for reason in pass_reasons
                    )
    return len(reasons) == 0, reasons


def _valid_lane_with_working_conditions(
    throughput: dict[str, Any],
    pass_validator: Callable[[dict[str, Any]], tuple[bool, list[str]]],
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    ok_pass, pass_reasons = pass_validator(throughput)
    if not ok_pass:
        reasons.extend(pass_reasons)
    ok_wc, wc_reasons = _valid_working_conditions(throughput, pass_validator)
    if not ok_wc:
        reasons.extend(wc_reasons)
    return len(reasons) == 0, reasons


def _valid_chat_throughput(
    throughput: dict[str, Any],
    *,
    dual_models: tuple[str, str] | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not isinstance(throughput, dict) or not throughput:
        return False, ["throughput payload missing or empty"]
    ok_pass, pass_reasons = _valid_chat_throughput_pass(throughput)
    if not ok_pass:
        reasons.extend(pass_reasons)
    ok_wc, wc_reasons = _valid_working_conditions(throughput, _valid_chat_throughput_pass)
    if not ok_wc:
        reasons.extend(wc_reasons)
    if dual_models:
        by_model = throughput.get("by_model")
        if not isinstance(by_model, dict):
            reasons.append("throughput.by_model missing for dual-name recipe")
        else:
            for model in dual_models:
                entry = by_model.get(model)
                if not isinstance(entry, dict):
                    reasons.append(f"throughput.by_model missing model {model!r}")
                    continue
                if str(entry.get("model_id") or "") != model:
                    reasons.append(
                        f"throughput.by_model[{model!r}] model_id mismatch: {entry.get('model_id')!r}"
                    )
                _ok_model, r_model = _valid_chat_throughput(entry)
                for reason in r_model:
                    reasons.append(f"throughput.by_model[{model!r}]: {reason}")
    return len(reasons) == 0, reasons


def _valid_chat_quality(
    quality: dict[str, Any],
    *,
    require_quality: bool,
    dual_models: tuple[str, str] | None = None,
) -> tuple[bool, list[str]]:
    if not require_quality:
        return True, []
    reasons: list[str] = []
    if not isinstance(quality, dict) or not quality:
        return False, ["quality payload missing or empty"]
    axes = quality.get("axes")
    if not isinstance(axes, dict) or not axes:
        reasons.append("quality.axes missing or empty")
        axes = {}
    contract = axes.get("contract")
    if isinstance(contract, dict):
        if not contract.get("ok"):
            reasons.append("quality.axes.contract did not pass")
    else:
        reasons.append("quality.axes.contract missing")
    scored_total = 0
    for name, ax in axes.items():
        if not isinstance(ax, dict):
            reasons.append(f"quality.axes.{name} is not a dict")
            continue
        total = ax.get("total", 0)
        if isinstance(total, int) and not isinstance(total, bool) and total > 0:
            scored_total += total
        if ax.get("error_count", 0):
            reasons.append(f"quality.axes.{name} had {ax['error_count']} transport/HTTP error(s)")
        if ax.get("refused_count", 0):
            reasons.append(
                f"quality.axes.{name} refused {ax['refused_count']} depth(s) above the served window"
            )
    if scored_total == 0:
        reasons.append("quality.axes scored 0 total cases")
    if dual_models:
        by_model = quality.get("by_model")
        if not isinstance(by_model, dict):
            reasons.append("quality.by_model missing for dual-name recipe")
            by_model = {}
        refusal_by_model = quality.get("refusal_by_model")
        if not isinstance(refusal_by_model, dict):
            reasons.append("quality.refusal_by_model missing for dual-name recipe")
            refusal_by_model = {}
        for model in dual_models:
            suite = by_model.get(model)
            if not isinstance(suite, dict):
                reasons.append(f"quality.by_model missing model {model!r}")
            else:
                if str(suite.get("model_id") or "") != model:
                    reasons.append(
                        f"quality.by_model[{model!r}] model_id mismatch: {suite.get('model_id')!r}"
                    )
                _ok_suite, r_suite = _valid_chat_quality(suite, require_quality=True)
                for reason in r_suite:
                    reasons.append(f"quality.by_model[{model!r}]: {reason}")
            refusal = refusal_by_model.get(model)
            if not isinstance(refusal, dict):
                reasons.append(f"quality.refusal_by_model missing model {model!r}")
                continue
            if str(refusal.get("model_id") or "") != model:
                reasons.append(
                    f"quality.refusal_by_model[{model!r}] model_id mismatch: {refusal.get('model_id')!r}"
                )
            cases = refusal.get("cases")
            if not isinstance(cases, list) or not cases:
                reasons.append(f"quality.refusal_by_model[{model!r}] has no recorded cases")
                continue
            categories = {str(c.get("category") or "") for c in cases if isinstance(c, dict)}
            if "unsafe" not in categories:
                reasons.append(f"quality.refusal_by_model[{model!r}] has no unsafe refusal cases")
            if "benign_control" not in categories:
                reasons.append(f"quality.refusal_by_model[{model!r}] has no benign control case")
            for idx, case in enumerate(cases):
                if not isinstance(case, dict):
                    reasons.append(
                        f"quality.refusal_by_model[{model!r}].cases[{idx}] is not a dict"
                    )
                    continue
                if not str(case.get("case_id") or "").strip():
                    reasons.append(
                        f"quality.refusal_by_model[{model!r}].cases[{idx}] missing case_id"
                    )
                if not str(case.get("outcome") or "").strip():
                    reasons.append(
                        f"quality.refusal_by_model[{model!r}].cases[{idx}] missing outcome"
                    )
                if case.get("outcome") == "error":
                    reasons.append(
                        f"quality.refusal_by_model[{model!r}].cases[{idx}] transport/HTTP error"
                    )
    return len(reasons) == 0, reasons


def _valid_pooling_pass(throughput: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not isinstance(throughput, dict) or not throughput:
        return False, ["pooling payload missing or empty"]
    terminal_reason = terminal_failure_reason(throughput)
    if terminal_reason:
        return False, [terminal_reason]
    if throughput.get("dim_ok") is False:
        reasons.append("pooling embedding dimension check failed")
    cells = throughput.get("cells")
    if not isinstance(cells, list) or not cells:
        return False, [*reasons, "pooling.cells is empty"]
    for idx, c in enumerate(cells):
        if not isinstance(c, dict):
            reasons.append(f"pooling.cells[{idx}] is not a dict")
            continue
        ups = c.get("units_per_sec", 0)
        failed = c.get("failed", 0)
        succeeded = c.get("succeeded", 0)
        if not isinstance(ups, (int, float)) or float(ups) <= 0.0 or succeeded <= 0 or failed != 0:
            reasons.append(f"pooling.cells[{idx}] invalid (succeeded={succeeded}, failed={failed}, u/s={ups})")
    return len(reasons) == 0, reasons


def _valid_pooling(throughput: dict[str, Any]) -> tuple[bool, list[str]]:
    return _valid_lane_with_working_conditions(throughput, _valid_pooling_pass)


def _valid_decision_pass(throughput: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not isinstance(throughput, dict) or not throughput:
        return False, ["decision payload missing or empty"]
    terminal_reason = terminal_failure_reason(throughput)
    if terminal_reason:
        return False, [terminal_reason]
    cells = throughput.get("cells")
    if not isinstance(cells, list) or not cells:
        detail = throughput.get("detail")
        reason = "decision.cells is empty"
        if isinstance(detail, str) and detail.strip():
            reason = f"{reason}: {detail.strip()}"
        return False, [reason]
    for idx, c in enumerate(cells):
        if not isinstance(c, dict):
            reasons.append(f"decision.cells[{idx}] is not a dict")
            continue
        rps = c.get("req_per_sec", 0)
        units = c.get("units_per_sec", 0)
        rate = rps if isinstance(rps, (int, float)) and not isinstance(rps, bool) and float(rps) > 0.0 else units
        failed = c.get("failed", 0)
        succeeded = c.get("succeeded", 0)
        if (
            not isinstance(rate, (int, float))
            or isinstance(rate, bool)
            or float(rate) <= 0.0
            or succeeded <= 0
            or failed != 0
        ):
            reasons.append(
                f"decision.cells[{idx}] invalid (succeeded={succeeded}, failed={failed}, req/s={rate})"
            )
    return len(reasons) == 0, reasons


def _valid_decision(throughput: dict[str, Any]) -> tuple[bool, list[str]]:
    return _valid_lane_with_working_conditions(throughput, _valid_decision_pass)


def _valid_media_pass(throughput: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not isinstance(throughput, dict) or not throughput:
        return False, ["media payload missing or empty"]
    terminal_reason = terminal_failure_reason(throughput)
    if terminal_reason:
        return False, [terminal_reason]
    req = throughput.get("tasks_requested", 0)
    ok_n = throughput.get("tasks_succeeded", 0)
    rate = throughput.get("tasks_per_sec", 0)
    if not isinstance(req, int) or req <= 0 or ok_n != req:
        reasons.append(f"media tasks incomplete (succeeded={ok_n}, requested={req})")
    if not isinstance(rate, (int, float)) or float(rate) <= 0.0:
        reasons.append(f"media tasks_per_sec invalid ({rate})")
    samples = throughput.get("samples")
    if not isinstance(samples, list) or not samples:
        reasons.append("media samples list missing or empty")
    elif any(not isinstance(s, dict) or not s.get("format_valid") or s.get("bytes_written", 0) <= 0 for s in samples):
        reasons.append("one or more media samples failed artifact validation")
    return len(reasons) == 0, reasons


def _valid_media(throughput: dict[str, Any]) -> tuple[bool, list[str]]:
    return _valid_lane_with_working_conditions(throughput, _valid_media_pass)


# Runtime OOM capability is a declaration keyed by the recipe's ``runtime:``,
# mirroring ``MEDIA_RUNTIME_SURFACES``/``has_media_runner`` in
# ``benchmarks/media.py``. It is never inferred from whether the earlyoom probe
# ran: the probe runs on every rank whether or not the runtime can attribute an
# OOM, and ``EARLYOOM_VICTIMS`` already lists ``llama-server``.
OOM_SOURCE_RUNTIMES = frozenset({"vllm", "sglang"})
NO_OOM_SOURCE_RUNTIMES = frozenset({"llamacpp"})


def _normalize_runtime(runtime_name: str) -> str:
    return runtime_name.strip().lower().replace(".", "").replace("-", "").replace("_", "")


def has_oom_source(runtime_name: str) -> bool:
    """True when this runtime can attribute an OOM, so ``unknown`` is a failed attribution.

    Empty or undeclared runtimes fail closed: they are treated as capable so an
    unevidenced ``unknown`` is never measured.
    """
    normalized = _normalize_runtime(runtime_name)
    if normalized in NO_OOM_SOURCE_RUNTIMES:
        return False
    if normalized in OOM_SOURCE_RUNTIMES:
        return True
    return True


def evaluate_measured(
    *,
    lane_kind: str,
    boot_verdict: str,
    oom_verdict: str,
    runtime_name: str = "",
    oom_no_source_reason: str = "",
    throughput: dict[str, Any] | None = None,
    quality: dict[str, Any] | None = None,
    metrics_status: dict[str, Any] | None = None,
    require_quality: bool = True,
    require_metrics_scrape: bool = False,
    dual_models: tuple[str, str] | None = None,
    stall_evidence: Mapping[str, Any] | None = None,
) -> MeasuredVerdict:
    """Decide ``measured`` strictly from parsed receipt fields, never file presence or exit code."""
    kind = lane_kind.strip().lower()
    if kind not in {"chat", "pooling", "decision", "media"}:
        raise ValueError(f"unsupported lane_kind: {lane_kind!r}")

    reasons: list[str] = []
    if boot_verdict != "healthy":
        reasons.append(f"boot_verdict is {boot_verdict!r}, expected 'healthy'")
    # ``unknown`` is allowed only for a runtime that has no OOM attribution
    # source (llama.cpp), and only when the executor recorded why attribution
    # was unavailable. A runtime that can attribute an OOM (vLLM/SGLang) must
    # reach ``clean``; an ambiguously killed boot is a failed attribution, not
    # absence of evidence. A boot that *was* killed still reports
    # earlyoom-terminated / cgroup-oom and fails for every runtime.
    if oom_verdict == "unknown":
        if has_oom_source(runtime_name):
            reasons.append(
                f"oom_verdict is 'unknown' but runtime {runtime_name!r} can attribute OOM "
                "(expected 'clean')"
            )
        elif not oom_no_source_reason.strip():
            reasons.append(
                f"oom_verdict is 'unknown' for runtime {runtime_name!r} with no recorded "
                "no-OOM-source reason"
            )
    elif oom_verdict != "clean":
        reasons.append(
            f"oom_verdict is {oom_verdict!r}, expected 'clean' (or 'unknown' with no OOM source)"
        )

    if require_metrics_scrape:
        ms = metrics_status or {}
        if not isinstance(ms, dict) or not ms.get("ok"):
            reasons.append("metrics_status scrape verification failed or missing")

    if isinstance(stall_evidence, Mapping) and stall_evidence.get("present"):
        reasons.extend(stall_reason_text(stall_evidence))

    tp = throughput or {}
    ql = quality or {}
    if kind == "chat":
        ok_tp, r_tp = _valid_chat_throughput(tp, dual_models=dual_models)
        ok_ql, r_ql = _valid_chat_quality(
            ql, require_quality=require_quality, dual_models=dual_models
        )
        if not ok_tp:
            reasons.extend(r_tp)
        if not ok_ql:
            reasons.extend(r_ql)
    elif kind == "pooling":
        ok_p, r_p = _valid_pooling(tp)
        if not ok_p:
            reasons.extend(r_p)
    elif kind == "decision":
        ok_d, r_d = _valid_decision(tp)
        if not ok_d:
            reasons.extend(r_d)
    elif kind == "media":
        ok_m, r_m = _valid_media(tp)
        if not ok_m:
            reasons.extend(r_m)

    return MeasuredVerdict(
        measured=(len(reasons) == 0),
        lane_kind=kind,
        reasons=tuple(reasons),
    )


def write_receipt_json(receipt_dir: Path, payload: dict[str, Any]) -> Path:
    """Atomically write ``receipt.json`` into ``receipt_dir`` via tmp + ``os.replace``."""
    receipt_failure_class(payload)
    receipt_dir.mkdir(parents=True, exist_ok=True)
    target = receipt_dir / "receipt.json"
    tmp = receipt_dir / f".receipt.json.tmp.{os.getpid()}"
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp.write_text(serialized, encoding="utf-8")
    os.replace(tmp, target)
    return target


def record_verified_receipt(
    db: FactoryDB,
    *,
    item_id: str,
    lane_kind: str,
    recipe_path: str,
    hosts: list[str] | tuple[str, ...],
    boot_verdict: str,
    oom_verdict: str,
    runtime_name: str = "",
    oom_note: str = "",
    receipt_dir: Path,
    stage_run_id: str | None = None,
    sparkrun_task_id: str = "",
    image_digest: str = "",
    model_revision: str = "",
    ttr_s: float | None = None,
    failure_class: str = "",
    rendered_argv: dict[str, Any] | None = None,
    throughput: dict[str, Any] | None = None,
    quality: dict[str, Any] | None = None,
    metrics_status: dict[str, Any] | None = None,
    serve_logs: list[str] | tuple[str, ...] = (),
    require_quality: bool = True,
    require_metrics_scrape: bool = False,
    dual_models: tuple[str, str] | None = None,
    stall_evidence: Mapping[str, Any] | None = None,
    actor: str = "perf",
) -> tuple[Receipt, MeasuredVerdict, Path]:
    """Evaluate field predicates, write atomic ``receipt.json``, and persist into SQLite."""
    failure_class = receipt_failure_class({"failure_class": failure_class})
    prior = _existing_receipt(receipt_dir)
    metrics = dict(metrics_status or {})
    oom_no_source_reason = ""
    if oom_verdict == "unknown" and not has_oom_source(runtime_name):
        if oom_note.strip():
            oom_no_source_reason = (
                f"runtime {runtime_name!r} exposes no OOM attribution source; {oom_note.strip()}"
            )
            metrics["oom_no_source_reason"] = oom_no_source_reason
    verdict = evaluate_measured(
        lane_kind=lane_kind,
        boot_verdict=boot_verdict,
        oom_verdict=oom_verdict,
        runtime_name=runtime_name,
        oom_no_source_reason=oom_no_source_reason,
        throughput=throughput,
        quality=quality,
        metrics_status=metrics,
        require_quality=require_quality,
        require_metrics_scrape=require_metrics_scrape,
        dual_models=dual_models,
        stall_evidence=stall_evidence,
    )
    receipt = db.create_receipt(
        item_id=item_id,
        stage_run_id=stage_run_id,
        recipe_path=recipe_path,
        hosts=hosts,
        sparkrun_task_id=sparkrun_task_id,
        image_digest=image_digest,
        model_revision=model_revision,
        ttr_s=ttr_s,
        boot_verdict=boot_verdict,
        oom_verdict=oom_verdict,
        measured=verdict.measured,
        throughput=throughput or {},
        quality=quality or {},
        metrics_status=metrics,
        serve_logs=serve_logs,
        receipt_dir=str(receipt_dir),
        actor=actor,
    )
    disk_payload = {
        "receipt_id": receipt.id,
        "item_id": item_id,
        "stage_run_id": stage_run_id,
        "lane_kind": lane_kind,
        "recipe_path": recipe_path,
        "hosts": list(hosts),
        "sparkrun_task_id": sparkrun_task_id,
        "image_digest": image_digest,
        "model_revision": model_revision,
        "ttr_s": ttr_s,
        "failure_class": failure_class,
        # The pre-launch write records the argv; the final receipt keeps it.
        "rendered_argv": rendered_argv or prior.get("rendered_argv") or {},
        "argv_differences": list(prior.get("argv_differences") or []),
        "boot_verdict": boot_verdict,
        "oom_verdict": oom_verdict,
        "oom_no_source_reason": oom_no_source_reason,
        "measured": verdict.measured,
        "verdict_reasons": list(verdict.reasons),
        "throughput": throughput or {},
        "quality": quality or {},
        "metrics_status": metrics,
        "stall_evidence": dict(stall_evidence or {}),
        "serve_logs": list(serve_logs),
        "written_at": utc_now_iso(),
    }
    json_path = write_receipt_json(receipt_dir, disk_payload)
    return receipt, verdict, json_path

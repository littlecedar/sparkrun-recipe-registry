"""Greenfield chat throughput benchmark runner and llama-benchy receipt parser.

Drives ``sparkrun benchmark performance --skip-run --fresh --profile <staged>``
over SSH on head ``.30``, enforces slot-grant >= concurrency rung before launch,
pulls remote output artifacts back to the workstation, and parses JSON receipts
with mandatory ``is_context_prefill_phase == False`` filtering and SHA256
provenance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import shlex
import statistics
from typing import Any
import uuid

from autofactory.executor import ReadyContext, assert_no_head_repo_reference
from autofactory.fleet import pinned_sparkrun_env_prefix
from autofactory.ssh import SSHResult, SSHTransport, cleanup_confirmed, run_head_owned


class ThroughputError(Exception):
    """Raised on invalid throughput configuration or slot-grant refusal."""


class SlotGrantError(ThroughputError):
    """Raised when the served engine has fewer slots than a requested concurrency rung."""


# GB10 (DGX Spark) HBM3e unified memory: 273 GB/s peak.
GB10_MEMORY_BANDWIDTH_GB_S = 273.0
# Decode roof. Every generated token reads the active weights once: the
# smallest chat checkpoint this fleet serves (d1-2B, ~1.1 GB at NVFP4) puts
# 273 GB/s / 1.1 GB = 248 tok/s; speculative decoding accepts at most ~3
# tokens per pass, so ~744 tok/s is the physical ceiling. Round up to 1,000;
# anything above it is a fixture of impossible tokens (FLUNG c1 reported
# 4,138 tok/s from a single sampler block).
TG_ROOF_TOKENS_PER_SEC = 1_000.0
# Prefill roof. The fastest measured prefill on the fleet is ~6,200 tok/s
# (factory receipts, measured=1); 50,000 is 8x that, so a raw pre-generation
# chunk (FLUNG c1: 760,479 tok/s) cannot pass as prefill.
PP_ROOF_TOKENS_PER_SEC = 50_000.0
# llama-benchy pp_throughput is the aggregate over the cell's concurrent
# streams, so the first-content-token bound it must respect is also aggregate:
# concurrency * prompt / e2e_ttft (c5 on the Qwen4 ladder: 5 * 2048 / 114.157 s
# = 89.7 tok/s). A single-request bound would refuse every healthy ladder above
# c4 for a factor of N. Aggregate pp also opens its window at submission and
# charges queueing to the phase, so 4x is the observed spread on real ladders.
PP_PREGEN_TOLERANCE = 4.0
# A decode rate needs at least two emission gaps between content deltas:
# three deltas. One gap (two deltas) is a batched sampler block, whose spread
# is not a per-token rate (llama-benchy 0.4 computes it from last-first
# timestamps of chunks, not tokens).
MIN_CONTENT_DELTAS_FOR_DECODE = 3
# llama-benchy 0.4 caches its book prompt corpus under ``$HOME/.cache/llama-benchy``
# and ``prompts.py`` divides by the corpus token count.  A fetch that wrote a
# zero-length file makes every ladder task raise ``ZeroDivisionError``, so the
# schedule ends with no throughput cells.  The cache is host state outside every
# container mount (only the HF cache is bind-mounted), so a recipe hook cannot
# repair it and a plain retry reproduces the same failure; the head-side preflight
# moves a stale empty corpus aside so llama-benchy re-fetches it.
LLAMA_BENCHY_CORPUS_PREFLIGHT = (
    'if [ -d "$HOME/.cache/llama-benchy" ]; then '
    'find "$HOME/.cache/llama-benchy" -maxdepth 1 -type f -name "*.txt" '
    '-empty -mmin +5 -exec mv -v {} {}.empty \\; ; fi'
)


@dataclass(frozen=True)
class ConcurrencyCell:
    """Aggregated decode-only metrics for one concurrency rung.

    ``tg_ts_mean``/``pp_ts_mean`` are None when the metric failed an evidence
    guard; ``decode_reason``/``pp_reason`` then carry the exact refusal, so the
    receipt says why instead of publishing a silent zero.
    """

    concurrency: int
    prompt_tokens: int
    decode_tokens: int
    samples: int
    tg_ts_mean: float | None
    tg_ts_median: float | None
    pp_ts_mean: float | None = None
    ttft_ms_mean: float | None = None
    tpot_ms_mean: float | None = None
    decode_measurable: bool = False
    decode_reason: str = ""
    pp_reason: str = ""
    # The serve's effective slot grant for this cell, when the recipe declares one.
    slot_cap: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "prompt_tokens": self.prompt_tokens,
            "decode_tokens": self.decode_tokens,
            "samples": self.samples,
            "tg_ts_mean": round(self.tg_ts_mean, 4) if self.tg_ts_mean is not None else None,
            "tg_ts_median": round(self.tg_ts_median, 4) if self.tg_ts_median is not None else None,
            "pp_ts_mean": round(self.pp_ts_mean, 4) if self.pp_ts_mean is not None else None,
            "slot_cap": self.slot_cap,
            "ttft_ms_mean": round(self.ttft_ms_mean, 4) if self.ttft_ms_mean is not None else None,
            "tpot_ms_mean": round(self.tpot_ms_mean, 4) if self.tpot_ms_mean is not None else None,
            "decode_measurable": self.decode_measurable,
            "decode_reason": self.decode_reason,
            "pp_reason": self.pp_reason,
        }


@dataclass(frozen=True)
class ThroughputResult:
    """Structured result of a throughput ladder run."""

    ok: bool
    profile_path: str
    command: str = ""
    returncode: int | None = None
    cells: tuple[ConcurrencyCell, ...] = ()
    prefill_rows_excluded: int = 0
    total_records_seen: int = 0
    artifact_sha256: dict[str, str] = field(default_factory=dict)
    local_output_dir: str = ""
    detail: str = ""
    timed_out: bool = False
    transport_error: str = ""
    remote_cleanup_state: str = ""
    remote_cleanup_detail: str = ""
    terminal: bool = False
    marker_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "profile_path": self.profile_path,
            "command": self.command,
            "returncode": self.returncode,
            "cells": [c.to_dict() for c in self.cells],
            "prefill_rows_excluded": self.prefill_rows_excluded,
            "total_records_seen": self.total_records_seen,
            "artifact_sha256": dict(self.artifact_sha256),
            "local_output_dir": self.local_output_dir,
            "detail": self.detail,
            "timed_out": self.timed_out,
            "transport_error": self.transport_error,
            "remote_cleanup_state": self.remote_cleanup_state,
            "remote_cleanup_detail": self.remote_cleanup_detail,
            "terminal": self.terminal,
            "marker_dir": self.marker_dir,
        }


def _ssh_failure_detail(res: SSHResult, *, limit: int = 1000) -> str:
    """Join transport error first, exit code, and bounded stderr/stdout tail.

    Never use ``stderr or transport_error``: a non-empty progress stderr must
    not hide the SSH timeout that ended the run.
    """
    parts: list[str] = []
    if res.transport_error.strip():
        parts.append(res.transport_error.strip())
    if res.returncode is not None:
        parts.append(f"rc={res.returncode}")
    tail = "\n".join(
        part for part in (res.stderr.strip(), res.stdout.strip()) if part
    )
    if tail:
        parts.append(tail[-limit:])
    return "; ".join(parts) or "no output"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_slot_grant(
    *,
    granted_slots: int | None,
    concurrency_rungs: list[int] | tuple[int, ...],
    runtime_name: str = "",
    allow_few_slots: bool = False,
) -> str:
    """Refuse before launching a ladder if granted slots < max requested concurrency.

    Prevents llama.cpp ``--parallel < 10`` runs from silently queueing C10
    behind fewer slots and reporting bogus aggregate t/s.

    ``allow_few_slots`` is a narrow waiver for repin A/B probes of arms that
    deliberately serve one slot: the ladder still runs, and the returned note
    records that rungs above the grant measure queue time. The default keeps
    the refusal for every other caller.
    """
    if not concurrency_rungs:
        return ""
    max_rung = max(int(r) for r in concurrency_rungs)
    if max_rung <= 0:
        raise ThroughputError(f"invalid concurrency rungs: {concurrency_rungs!r}")
    if granted_slots is None:
        return ""
    if int(granted_slots) < max_rung:
        rt = f" ({runtime_name})" if runtime_name else ""
        if allow_few_slots:
            return (
                f"slot grant waived{rt}: granted_slots={int(granted_slots)} < "
                f"max concurrency rung {max_rung}"
            )
        raise SlotGrantError(
            f"slot grant refusal{rt}: granted_slots={granted_slots} < max concurrency rung {max_rung}; "
            "increase --parallel before launching the ladder"
        )
    return ""


def _extract_numeric(rec: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = rec.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        if isinstance(val, dict):
            mean = val.get("mean")
            if isinstance(mean, (int, float)) and not isinstance(mean, bool):
                return float(mean)
    return None


def _extract_int(rec: dict[str, Any], *keys: str, default: int = 0) -> int:
    for key in keys:
        val = rec.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        if isinstance(val, float) and val.is_integer():
            return int(val)
    return default


def _iter_raw_records(payload: Any) -> list[dict[str, Any]]:
    """Extract benchmark record dicts from llama-benchy JSON payloads.

    llama-benchy 0.4 aggregates one record per concurrency with
    ``tg_throughput: {mean, std, values}``; expand ``values`` into per-run
    records so cell samples and medians reflect the real runs.
    """
    records: list[dict[str, Any]] = []
    if isinstance(payload, list):
        records = [r for r in payload if isinstance(r, dict)]
    elif isinstance(payload, dict):
        for key in ("benchmarks", "results", "runs", "records", "cells", "data"):
            nested = payload.get(key)
            if isinstance(nested, list):
                records = [r for r in nested if isinstance(r, dict)]
                break
        else:
            # Single record dict?
            if any(k in payload for k in ("ts", "tg_ts", "tokens_per_second", "is_context_prefill_phase")):
                records = [payload]
    expanded: list[dict[str, Any]] = []
    for rec in records:
        tg = rec.get("tg_throughput")
        values = tg.get("values") if isinstance(tg, dict) else None
        if isinstance(values, list) and values:
            for val in values:
                if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0.0:
                    run = dict(rec)
                    run["ts"] = float(val)
                    expanded.append(run)
            continue
        expanded.append(rec)
    return expanded


def parse_throughput_json_records(
    records: list[dict[str, Any]],
    *,
    content_deltas: dict[int, int] | None = None,
    slot_cap: int | None = None,
) -> tuple[tuple[ConcurrencyCell, ...], int, int]:
    """Parse decode-only rows, strictly excluding ``is_context_prefill_phase == True``.

    Returns ``(cells, prefill_rows_excluded, total_records_seen)``.
    Records missing explicit ``is_context_prefill_phase`` are accepted ONLY when
    they do not look like prefill-only rows (``test_type == "pp"`` or ``phase == "prefill"``);
    when ``is_context_prefill_phase`` is present and truthy, the record is always
    excluded and counted in ``prefill_rows_excluded``.

    ``content_deltas`` maps concurrency to the minimum number of content-delta
    emissions observed per request (llama-benchy ``--emit-progress`` tokens
    events). Decode is measurable only with at least
    ``MIN_CONTENT_DELTAS_FOR_DECODE``; a missing map fails closed. Every
    impossible value is nulled with its reason, never rounded into a zero.

    ``slot_cap`` is the serve's effective slot cap (``defaults.parallel`` or
    vLLM's ``max_num_seqs``). A rung wider than the cap cannot aggregate more
    than ``min(concurrency, slot_cap)`` requests' first content tokens, so the
    pre-generation bound is scaled by that effective slot count; a serve that
    declares no cap holds one slot. The recorded ``pp_ts_mean`` stays aggregate.
    """
    prefill_excluded = 0
    total_seen = len(records)
    grouped: dict[tuple[int, int, int], list[dict[str, Any]]] = {}

    for rec in records:
        if rec.get("is_context_prefill_phase") is True:
            prefill_excluded += 1
            continue
        phase = str(rec.get("phase") or rec.get("test_type") or "").strip().lower()
        if phase in {"prefill", "pp", "context_prefill"}:
            prefill_excluded += 1
            continue

        tg = _extract_numeric(
            rec,
            "tg_ts",
            "decode_ts",
            "tokens_per_second",
            "ts",
            "gen_tps",
            "throughput_tps",
        )
        if tg is None or tg <= 0.0:
            continue

        conc = _extract_int(rec, "concurrency", "c", "parallel", "num_concurrent", default=1)
        if conc <= 0:
            conc = 1
        prompt_toks = _extract_int(rec, "depth", "prompt_tokens", "n_prompt", "p", "prompt_size", default=0)
        decode_toks = _extract_int(rec, "n_gen", "decode_tokens", "output_tokens", "n", "response_size", default=0)

        grouped.setdefault((conc, prompt_toks, decode_toks), []).append(rec)

    cells: list[ConcurrencyCell] = []
    for (conc, p_toks, d_toks), group in sorted(grouped.items()):
        tg_vals = [
            v
            for r in group
            if (v := _extract_numeric(r, "tg_ts", "decode_ts", "tokens_per_second", "ts", "gen_tps", "throughput_tps"))
            is not None
            and v > 0.0
        ]
        if not tg_vals:
            continue
        pp_vals = [
            v
            for r in group
            if (v := _extract_numeric(r, "pp_ts", "prompt_ts", "prefill_tps", "pp_throughput")) is not None and v > 0.0
        ]
        ttft_vals = [
            v
            for r in group
            if (v := _extract_numeric(r, "ttft_ms", "ttft", "time_to_first_token_ms")) is not None and v >= 0.0
        ]
        tpot_vals = [
            v
            for r in group
            if (v := _extract_numeric(r, "tpot_ms", "tpot", "time_per_output_token_ms")) is not None and v >= 0.0
        ]
        e2e_vals = [
            v
            for r in group
            if (v := _extract_numeric(r, "e2e_ttft", "e2e_ttft_ms")) is not None and v > 0.0
        ]

        tg_mean = statistics.fmean(tg_vals)
        tg_reasons: list[str] = []
        deltas = None if content_deltas is None else content_deltas.get(conc)
        if deltas is None:
            tg_reasons.append(
                "decode rate not measurable: no content-delta evidence "
                "(llama-benchy --emit-progress tokens events absent)"
            )
        elif deltas < MIN_CONTENT_DELTAS_FOR_DECODE:
            tg_reasons.append(
                "decode rate not measurable: %d content delta(s) = %d emission gap(s); "
                "need >=%d deltas (>=2 gaps) between content emissions"
                % (deltas, max(0, deltas - 1), MIN_CONTENT_DELTAS_FOR_DECODE)
            )
        if max(tg_vals) > TG_ROOF_TOKENS_PER_SEC:
            tg_reasons.append(
                "decode rate %.2f tok/s exceeds the GB10 physical roof %.0f tok/s "
                "(%.0f GB/s memory bandwidth / smallest fleet checkpoint, x3 speculative acceptance)"
                % (max(tg_vals), TG_ROOF_TOKENS_PER_SEC, GB10_MEMORY_BANDWIDTH_GB_S)
            )

        pp_mean = statistics.fmean(pp_vals) if pp_vals else None
        pp_reason = ""
        if pp_mean is not None:
            e2e_ttft_ms = statistics.fmean(e2e_vals) if e2e_vals else None
            if e2e_ttft_ms and p_toks > 0:
                slots = max(1, min(conc, slot_cap or 1))
                aggregate_bound = slots * p_toks / (e2e_ttft_ms / 1000.0)
                if pp_mean > aggregate_bound * PP_PREGEN_TOLERANCE:
                    # llama-benchy stamps pp from the first chunk. A server whose
                    # opening chunk is content-free (picom dsfront opens every
                    # stream with a role delta) makes that rate a phantom, but the
                    # same record's e2e_ttft is a real prefill measurement: publish
                    # it with the derivation note instead of losing the cell.
                    recorded = pp_mean
                    pp_mean = aggregate_bound
                    pp_reason = (
                        "pp derived from the first content token: %d streams x "
                        "prompt %d / e2e_ttft %.1f ms = %.2f tok/s; recorded "
                        "%.2f tok/s came from a pre-generation chunk"
                        % (slots, p_toks, e2e_ttft_ms, aggregate_bound, recorded)
                    )
            else:
                # No first-content-token measurement, so a phantom rate cannot be
                # told from real prefill. The roof still names an impossible raw
                # rate; anything else is a refusal for missing evidence.
                if max(pp_vals) > PP_ROOF_TOKENS_PER_SEC:
                    pp_reason = (
                        "pp %.2f tok/s exceeds the GB10 physical roof %.0f tok/s "
                        "(%.0f GB/s memory bandwidth)"
                        % (max(pp_vals), PP_ROOF_TOKENS_PER_SEC, GB10_MEMORY_BANDWIDTH_GB_S)
                    )
                else:
                    pp_reason = (
                        "pp %.2f tok/s has no first-content-token measurement "
                        "(e2e_ttft or prompt tokens absent), so a pre-generation "
                        "chunk cannot be distinguished from prefill" % pp_mean
                    )
                pp_mean = None
            if pp_mean is not None and pp_mean > PP_ROOF_TOKENS_PER_SEC:
                pp_mean = None
                pp_reason = (
                    "pp %.2f tok/s exceeds the GB10 physical roof %.0f tok/s "
                    "(%.0f GB/s memory bandwidth)" % (max(pp_vals), PP_ROOF_TOKENS_PER_SEC, GB10_MEMORY_BANDWIDTH_GB_S)
                )

        decode_measurable = not tg_reasons
        cells.append(
            ConcurrencyCell(
                concurrency=conc,
                prompt_tokens=p_toks,
                decode_tokens=d_toks,
                samples=len(tg_vals),
                tg_ts_mean=tg_mean if decode_measurable else None,
                tg_ts_median=statistics.median(tg_vals) if decode_measurable else None,
                pp_ts_mean=pp_mean,
                ttft_ms_mean=statistics.fmean(ttft_vals) if ttft_vals else None,
                tpot_ms_mean=statistics.fmean(tpot_vals) if tpot_vals else None,
                decode_measurable=decode_measurable,
                decode_reason="; ".join(tg_reasons),
                pp_reason=pp_reason,
                slot_cap=slot_cap,
            )
        )
    return tuple(cells), prefill_excluded, total_seen


def parse_progress_content_deltas(task_runs_dir: Path) -> dict[int, int]:
    """Minimum content-delta emissions per request, by concurrency.

    llama-benchy's ``--emit-progress`` stream writes one ``tokens`` event per
    content-bearing SSE chunk. Their count is the number of content deltas; a
    decode rate needs at least ``MIN_CONTENT_DELTAS_FOR_DECODE`` (two emission
    gaps). Returns ``{}`` when no progress events survive.
    """
    per_conc: dict[int, list[int]] = {}
    for log_file in sorted(task_runs_dir.glob("*.log")):
        concurrency_by_request: dict[int, int] = {}
        deltas: dict[int, int] = {}
        for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line.startswith("{") or "llama-benchy-progress.v1" not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "request_start":
                rid, conc = event.get("request_id"), event.get("concurrency")
                if isinstance(rid, int) and isinstance(conc, int) and conc > 0:
                    concurrency_by_request[rid] = conc
            elif event.get("type") == "tokens":
                rid = event.get("request_id")
                if isinstance(rid, int):
                    deltas[rid] = deltas.get(rid, 0) + 1
        for rid, conc in concurrency_by_request.items():
            per_conc.setdefault(conc, []).append(deltas.get(rid, 0))
    return {conc: min(counts) for conc, counts in per_conc.items() if counts}


def parse_throughput_dir(
    output_dir: Path, task_runs_dir: Path | None = None, *, slot_cap: int | None = None
) -> ThroughputResult:
    """Parse all ``*.json`` receipt files under ``output_dir`` with SHA256 provenance.

    ``task_runs_dir`` is the harvested ``<benchmark state>/runs`` directory
    holding llama-benchy's per-task logs; its progress events supply the
    emission-gap evidence. Missing evidence fails decode closed.
    """
    json_files = sorted(p for p in output_dir.rglob("*.json") if p.is_file())
    sha_map: dict[str, str] = {}
    all_records: list[dict[str, Any]] = []
    parse_errors: list[str] = []

    for jf in json_files:
        rel = jf.relative_to(output_dir).as_posix()
        sha_map[rel] = sha256_file(jf)
        raw = jf.read_text(encoding="utf-8").strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            parse_errors.append(f"{rel}: invalid JSON ({exc})")
            continue
        all_records.extend(_iter_raw_records(payload))

    # Also hash any YAML summary files for provenance (never used to grant measured!).
    for yf in sorted(p for p in output_dir.rglob("*.yaml") if p.is_file()):
        rel = yf.relative_to(output_dir).as_posix()
        sha_map[rel] = sha256_file(yf)

    content_deltas = (
        parse_progress_content_deltas(task_runs_dir)
        if task_runs_dir is not None and task_runs_dir.is_dir()
        else None
    )
    cells, prefill_excluded, total_seen = parse_throughput_json_records(
        all_records, content_deltas=content_deltas, slot_cap=slot_cap
    )
    unmeasurable = [c for c in cells if not c.decode_measurable]
    ok = len(cells) > 0 and not parse_errors
    detail = ""
    if parse_errors:
        detail = "; ".join(parse_errors)
    elif not cells:
        detail = "no valid decode-phase throughput rows found in JSON artifacts"
    elif unmeasurable:
        detail = "decode not measurable: " + "; ".join(
            "c=%d: %s" % (c.concurrency, c.decode_reason) for c in unmeasurable
        )

    return ThroughputResult(
        ok=ok,
        profile_path="",
        cells=cells,
        prefill_rows_excluded=prefill_excluded,
        total_records_seen=total_seen,
        artifact_sha256=sha_map,
        local_output_dir=str(output_dir),
        detail=detail,
    )


def measured_decode_tps(payload: dict[str, Any]) -> float | None:
    """Lowest per-stream decode rate in a throughput payload that passed the guards.

    ``None`` when the ladder failed or every cell is unmeasurable, so callers
    fall back to a prior receipt or an assumed minimum instead of trusting a
    null number.
    """
    cells = payload.get("cells") if isinstance(payload, dict) else None
    if not isinstance(cells, list):
        return None
    rates: list[float] = []
    for cell in cells:
        if not isinstance(cell, dict) or cell.get("decode_measurable") is not True:
            continue
        rate = cell.get("tg_ts_mean")
        if isinstance(rate, (int, float)) and not isinstance(rate, bool) and float(rate) > 0.0:
            rates.append(float(rate))
    return min(rates) if rates else None


def _harvest_benchmark_logs(
    transport: SSHTransport,
    stdout: str,
    stderr: str,
    log_dir: Path,
    *,
    download_runs: bool = True,
) -> tuple[Path | None, dict[str, str], str]:
    """Persist the benchmark console and llama-benchy per-task logs beside the receipt.

    llama-benchy's per-task stderr is only in ``<state>/runs/*.log``; keeping it
    makes the next "schedule did not complete" diagnosable without re-running
    the ladder (receipt rcpt-1aebcf26313d had none).
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    console_path = log_dir / "benchmark-console.log"
    console_path.write_text(
        stdout + ("\n--- stderr ---\n" + stderr if stderr.strip() else ""), encoding="utf-8"
    )
    runs_dir: Path | None = None
    harvest_detail = ""
    state_match = re.search(r"^State directory:\s*(\S+)\s*$", stdout, re.MULTILINE)
    if state_match and download_runs:
        target = log_dir / "runs"
        downloaded = transport.download_dir(
            state_match.group(1).rstrip("/") + "/runs", target, timeout=120.0
        )
        if downloaded.ok:
            runs_dir = target
        else:
            harvest_detail = (
                "failed to harvest benchmark task logs: "
                f"{_ssh_failure_detail(downloaded)}"
            )
    elif state_match:
        harvest_detail = (
            "skipped per-task llama-benchy log download: "
            "benchmark process may still be running"
        )
    else:
        harvest_detail = (
            "sparkrun did not report its benchmark state directory; "
            "per-task llama-benchy logs are missing"
        )
    hashes = {
        f.relative_to(log_dir.parent).as_posix(): sha256_file(f)
        for f in sorted(log_dir.rglob("*"))
        if f.is_file()
    }
    return runs_dir, hashes, harvest_detail


def clear_stale_llama_benchy_corpus(transport: SSHTransport) -> str:
    """Best-effort head-side preflight: move zero-length llama-benchy corpora aside.

    Returns a receipt detail naming the moved paths, or ``""`` when nothing was
    moved (or the check could not reach the head).  A stale-empty corpus must
    never turn an otherwise healthy ladder into a false failure, so a transport
    error is swallowed.
    """
    try:
        res = transport.run_head(LLAMA_BENCHY_CORPUS_PREFLIGHT, timeout=30.0)
    except Exception:  # noqa: BLE001 - preflight must never abort the ladder
        return ""
    moved = " ".join(res.stdout.split())
    if not res.ok or not moved:
        return ""
    return f"moved stale empty llama-benchy corpus: {moved}"


def build_benchmark_command(
    *,
    remote_recipe_path: str,
    remote_profile_path: str,
    remote_output_yaml: str,
    cluster_name: str,
    target_hosts: tuple[str, ...],
    env_prefix: str,
    sparkrun_bin: str = "sparkrun",
    extra_args: tuple[str, ...] = (),
) -> str:
    """Construct the head-side ``sparkrun benchmark performance`` command using staged paths."""
    if not remote_profile_path:
        raise ThroughputError("remote_profile_path is required to run throughput benchmark")
    assert_no_head_repo_reference(remote_recipe_path)
    assert_no_head_repo_reference(remote_profile_path)
    assert_no_head_repo_reference(remote_output_yaml)

    parts = [
        shlex.quote(sparkrun_bin),
        "benchmark",
        "performance",
        shlex.quote(remote_recipe_path),
        "--cluster",
        shlex.quote(cluster_name),
        "--skip-run",
        "--fresh",
        "--profile",
        shlex.quote(remote_profile_path),
        "--output",
        shlex.quote(remote_output_yaml),
    ]
    # One comma-separated --hosts value.  ``-H/--hosts`` is a single-value
    # click option, so emitting it once per target host keeps only the LAST
    # host: on a multi-node serve that is a worker rank with no API server.
    # llama-benchy then warms up against a dead endpoint, sends zero requests,
    # and the run ends "Benchmark incomplete; schedule did not complete".
    if target_hosts:
        parts.extend(["--hosts", shlex.quote(",".join(target_hosts))])
    # Per-task progress JSONL on the task's own stdout (sparkrun captures it
    # into runs/<idx>.log). The tokens events are the only honest source for
    # the number of content-delta emissions the decode guard needs.
    parts.extend(["-b", "emit_progress=-"])
    for arg in extra_args:
        parts.append(shlex.quote(arg))

    cmd = f"{env_prefix}; {' '.join(parts)}"
    assert_no_head_repo_reference(cmd)
    return cmd


def run_throughput_benchmark(
    ctx: ReadyContext,
    transport: SSHTransport,
    *,
    granted_slots: int | None = None,
    concurrency_rungs: tuple[int, ...] = (1, 2, 5, 10),
    runtime_name: str = "",
    sparkrun_bin: str = "sparkrun",
    # The ladder is four rungs x five runs; on a slow arm (a PLE table streamed from
    # disk) C1+C2 alone can take ~27 minutes and C5/C10 ~13 minutes each, so the old
    # 1800 s ceiling killed a valid run mid-ladder. 4800 s stays under the 7200 s
    # perf lease TTL and is a ceiling, not a target.
    timeout: float = 4800.0,
    extra_args: tuple[str, ...] = (),
    # The serve's effective slot cap (defaults.parallel or vLLM max_num_seqs):
    # a rung wider than the grant is slot-limited, never a pre-generation chunk.
    slot_cap: int | None = None,
    # Repin A/B probes may measure an arm that deliberately serves one slot;
    # the ladder still runs and the waiver is recorded in ``detail``.
    allow_few_slots: bool = False,
    # Working-condition pass label (``cold`` / ``warm``) so two passes on one
    # boot keep separate output and log directories. Empty preserves the
    # historical single-pass layout for direct callers.
    pass_name: str = "",
) -> ThroughputResult:
    """Run ``sparkrun benchmark performance --skip-run --fresh`` on head ``.30`` and harvest outputs.

    Enforces ``granted_slots >= max(concurrency_rungs)`` before launching unless
    ``allow_few_slots`` waives it for a repin probe, uses
    only staged remote paths, downloads remote outputs to ``ctx.local_receipt_dir/throughput``,
    and parses decode-only JSON rows.
    """
    slot_detail = check_slot_grant(
        granted_slots=granted_slots,
        concurrency_rungs=concurrency_rungs,
        runtime_name=runtime_name,
        allow_few_slots=allow_few_slots,
    )

    # Shared-head state, not recipe state: clear a zero-length llama-benchy
    # corpus cache before the ladder so prompts.py cannot divide by zero.
    corpus_detail = clear_stale_llama_benchy_corpus(transport)

    pass_suffix = f"/{pass_name}" if pass_name else ""
    remote_out_dir = f"{ctx.bundle.remote_outputs_dir}/throughput{pass_suffix}"
    remote_out_yaml = f"{remote_out_dir}/ladder.yaml"
    env_prefix = pinned_sparkrun_env_prefix(transport.fleet_config)
    cmd = build_benchmark_command(
        remote_recipe_path=ctx.bundle.remote_recipe_path,
        remote_profile_path=ctx.bundle.remote_profile_path,
        remote_output_yaml=remote_out_yaml,
        cluster_name=transport.fleet_config.cluster.name,
        target_hosts=tuple(n.host for n in ctx.target_nodes),
        env_prefix=env_prefix,
        sparkrun_bin=sparkrun_bin,
        extra_args=extra_args,
    )

    # Ensure remote output dir exists before running benchmark.
    mk = transport.run_head(f"mkdir -p -- {shlex.quote(remote_out_dir)}", timeout=20.0)
    if not mk.ok:
        return ThroughputResult(
            ok=False,
            profile_path=ctx.bundle.remote_profile_path,
            command=cmd,
            returncode=mk.returncode,
            transport_error=mk.transport_error,
            detail="; ".join(
                part
                for part in (
                    slot_detail,
                    corpus_detail,
                    f"failed to create remote throughput dir: {_ssh_failure_detail(mk)}",
                )
                if part
            ),
        )

    marker_dir = f"{remote_out_dir}/.owned-run-{uuid.uuid4().hex}"
    res = run_head_owned(transport, cmd, timeout=timeout, marker_dir=marker_dir)
    local_dir = ctx.local_receipt_dir / "throughput" / pass_name if pass_name else ctx.local_receipt_dir / "throughput"
    local_dir.mkdir(parents=True, exist_ok=True)
    log_dir = (
        ctx.local_receipt_dir / "throughput-logs" / pass_name
        if pass_name
        else ctx.local_receipt_dir / "throughput-logs"
    )
    terminal = bool(res.timed_out or res.returncode is None or res.no_probe)
    task_runs_dir, log_hashes, harvest_detail = _harvest_benchmark_logs(
        transport,
        res.stdout,
        res.stderr,
        log_dir,
        download_runs=not terminal,
    )
    console_path = log_dir / "benchmark-console.log"

    if terminal:
        cleanup_state = res.remote_cleanup_state or "unverified"
        cleanup_label = "confirmed" if cleanup_confirmed(cleanup_state) else "unconfirmed"
        cleanup_text = f"remote cleanup {cleanup_state} ({cleanup_label})"
        if res.remote_cleanup_detail:
            cleanup_text += f": {res.remote_cleanup_detail}"
        return ThroughputResult(
            ok=False,
            profile_path=ctx.bundle.remote_profile_path,
            command=cmd,
            returncode=res.returncode,
            artifact_sha256=dict(log_hashes),
            local_output_dir=str(local_dir),
            detail="; ".join(
                part
                for part in (
                    slot_detail,
                    corpus_detail,
                    "benchmark timeout: sparkrun benchmark performance did not exit "
                    f"normally ({_ssh_failure_detail(res)})",
                    cleanup_text,
                    f"marker dir: {marker_dir}",
                    harvest_detail,
                    f"console log: {console_path}",
                )
                if part
            ),
            timed_out=res.timed_out,
            transport_error=res.transport_error,
            remote_cleanup_state=res.remote_cleanup_state,
            remote_cleanup_detail=res.remote_cleanup_detail,
            terminal=True,
            marker_dir=marker_dir,
        )

    if not res.ok:
        return ThroughputResult(
            ok=False,
            profile_path=ctx.bundle.remote_profile_path,
            command=cmd,
            returncode=res.returncode,
            artifact_sha256=dict(log_hashes),
            local_output_dir=str(local_dir),
            detail="; ".join(
                part
                for part in (
                    slot_detail,
                    corpus_detail,
                    f"sparkrun benchmark performance failed: {_ssh_failure_detail(res)}",
                    harvest_detail,
                    f"console log: {console_path}",
                )
                if part
            ),
            transport_error=res.transport_error,
            marker_dir=marker_dir,
        )

    dl = transport.download_dir(remote_out_dir, local_dir, timeout=120.0)
    if not dl.ok:
        return ThroughputResult(
            ok=False,
            profile_path=ctx.bundle.remote_profile_path,
            command=cmd,
            returncode=res.returncode,
            artifact_sha256=dict(log_hashes),
            local_output_dir=str(local_dir),
            detail="; ".join(
                part
                for part in (
                    slot_detail,
                    corpus_detail,
                    f"failed to download throughput artifacts: {_ssh_failure_detail(dl)}",
                )
                if part
            ),
            transport_error=dl.transport_error,
            marker_dir=marker_dir,
        )

    parsed = parse_throughput_dir(local_dir, task_runs_dir=task_runs_dir, slot_cap=slot_cap)
    detail = "; ".join(
        part for part in (slot_detail, corpus_detail, parsed.detail, harvest_detail) if part
    )
    return ThroughputResult(
        ok=parsed.ok,
        profile_path=ctx.bundle.remote_profile_path,
        command=cmd,
        returncode=res.returncode,
        cells=parsed.cells,
        prefill_rows_excluded=parsed.prefill_rows_excluded,
        total_records_seen=parsed.total_records_seen,
        artifact_sha256={**parsed.artifact_sha256, **log_hashes},
        local_output_dir=str(local_dir),
        detail=detail,
        marker_dir=marker_dir,
    )

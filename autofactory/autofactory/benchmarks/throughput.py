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
import shlex
import statistics
from typing import Any

from autofactory.executor import ReadyContext, assert_no_head_repo_reference
from autofactory.fleet import pinned_sparkrun_env_prefix
from autofactory.ssh import SSHTransport


class ThroughputError(Exception):
    """Raised on invalid throughput configuration or slot-grant refusal."""


class SlotGrantError(ThroughputError):
    """Raised when the served engine has fewer slots than a requested concurrency rung."""


@dataclass(frozen=True)
class ConcurrencyCell:
    """Aggregated decode-only metrics for one concurrency rung."""

    concurrency: int
    prompt_tokens: int
    decode_tokens: int
    samples: int
    tg_ts_mean: float
    tg_ts_median: float
    pp_ts_mean: float | None = None
    ttft_ms_mean: float | None = None
    tpot_ms_mean: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "prompt_tokens": self.prompt_tokens,
            "decode_tokens": self.decode_tokens,
            "samples": self.samples,
            "tg_ts_mean": round(self.tg_ts_mean, 4),
            "tg_ts_median": round(self.tg_ts_median, 4),
            "pp_ts_mean": round(self.pp_ts_mean, 4) if self.pp_ts_mean is not None else None,
            "ttft_ms_mean": round(self.ttft_ms_mean, 4) if self.ttft_ms_mean is not None else None,
            "tpot_ms_mean": round(self.tpot_ms_mean, 4) if self.tpot_ms_mean is not None else None,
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
        }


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
) -> None:
    """Refuse before launching a ladder if granted slots < max requested concurrency.

    Prevents llama.cpp ``--parallel < 10`` or clamped ``max_num_seqs`` runs from
    silently queueing C10 behind fewer slots and reporting bogus aggregate t/s.
    """
    if not concurrency_rungs:
        return
    max_rung = max(int(r) for r in concurrency_rungs)
    if max_rung <= 0:
        raise ThroughputError(f"invalid concurrency rungs: {concurrency_rungs!r}")
    if granted_slots is None:
        return
    if int(granted_slots) < max_rung:
        rt = f" ({runtime_name})" if runtime_name else ""
        raise SlotGrantError(
            f"slot grant refusal{rt}: granted_slots={granted_slots} < max concurrency rung {max_rung}; "
            "increase --parallel / max_num_seqs before launching the ladder"
        )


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
) -> tuple[tuple[ConcurrencyCell, ...], int, int]:
    """Parse decode-only rows, strictly excluding ``is_context_prefill_phase == True``.

    Returns ``(cells, prefill_rows_excluded, total_records_seen)``.
    Records missing explicit ``is_context_prefill_phase`` are accepted ONLY when
    they do not look like prefill-only rows (``test_type == "pp"`` or ``phase == "prefill"``);
    when ``is_context_prefill_phase`` is present and truthy, the record is always
    excluded and counted in ``prefill_rows_excluded``.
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
        cells.append(
            ConcurrencyCell(
                concurrency=conc,
                prompt_tokens=p_toks,
                decode_tokens=d_toks,
                samples=len(tg_vals),
                tg_ts_mean=statistics.fmean(tg_vals),
                tg_ts_median=statistics.median(tg_vals),
                pp_ts_mean=statistics.fmean(pp_vals) if pp_vals else None,
                ttft_ms_mean=statistics.fmean(ttft_vals) if ttft_vals else None,
                tpot_ms_mean=statistics.fmean(tpot_vals) if tpot_vals else None,
            )
        )
    return tuple(cells), prefill_excluded, total_seen


def parse_throughput_dir(output_dir: Path) -> ThroughputResult:
    """Parse all ``*.json`` receipt files under ``output_dir`` with SHA256 provenance."""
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

    cells, prefill_excluded, total_seen = parse_throughput_json_records(all_records)
    ok = len(cells) > 0 and not parse_errors
    detail = ""
    if parse_errors:
        detail = "; ".join(parse_errors)
    elif not cells:
        detail = "no valid decode-phase throughput rows found in JSON artifacts"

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
    timeout: float = 1800.0,
    extra_args: tuple[str, ...] = (),
) -> ThroughputResult:
    """Run ``sparkrun benchmark performance --skip-run --fresh`` on head ``.30`` and harvest outputs.

    Enforces ``granted_slots >= max(concurrency_rungs)`` before launching, uses
    only staged remote paths, downloads remote outputs to ``ctx.local_receipt_dir/throughput``,
    and parses decode-only JSON rows.
    """
    check_slot_grant(
        granted_slots=granted_slots,
        concurrency_rungs=concurrency_rungs,
        runtime_name=runtime_name,
    )

    remote_out_dir = f"{ctx.bundle.remote_outputs_dir}/throughput"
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
            detail=f"failed to create remote throughput dir: {mk.transport_error or mk.stderr.strip()}",
        )

    res = transport.run_head(cmd, timeout=timeout)
    local_dir = ctx.local_receipt_dir / "throughput"
    local_dir.mkdir(parents=True, exist_ok=True)
    dl = transport.download_dir(remote_out_dir, local_dir, timeout=120.0)

    if not res.ok:
        return ThroughputResult(
            ok=False,
            profile_path=ctx.bundle.remote_profile_path,
            command=cmd,
            returncode=res.returncode,
            local_output_dir=str(local_dir),
            detail=(
                f"sparkrun benchmark performance failed (rc={res.returncode}): "
                f"{res.transport_error or res.stderr.strip() or res.stdout.strip()[:240]}"
            ),
        )

    if not dl.ok:
        return ThroughputResult(
            ok=False,
            profile_path=ctx.bundle.remote_profile_path,
            command=cmd,
            returncode=res.returncode,
            local_output_dir=str(local_dir),
            detail=f"failed to download throughput artifacts: {dl.transport_error or dl.stderr.strip()}",
        )

    parsed = parse_throughput_dir(local_dir)
    return ThroughputResult(
        ok=parsed.ok,
        profile_path=ctx.bundle.remote_profile_path,
        command=cmd,
        returncode=res.returncode,
        cells=parsed.cells,
        prefill_rows_excluded=parsed.prefill_rows_excluded,
        total_records_seen=parsed.total_records_seen,
        artifact_sha256=parsed.artifact_sha256,
        local_output_dir=str(local_dir),
        detail=parsed.detail,
    )

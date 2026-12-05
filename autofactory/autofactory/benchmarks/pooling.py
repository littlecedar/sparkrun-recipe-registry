"""Greenfield pooling benchmark runner (``/v1/embeddings`` and ``/v1/score``/``/v1/rerank``)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import math
import time
from typing import Any

from autofactory.benchmarks.eval_runner import _http_json, fetch_served_models


@dataclass(frozen=True)
class PoolingCell:
    concurrency: int
    requests: int
    units: int
    succeeded: int
    failed: int
    wall_s: float
    units_per_sec: float
    observed_dim: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "requests": self.requests,
            "units": self.units,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "wall_s": round(self.wall_s, 4),
            "units_per_sec": round(self.units_per_sec, 4),
            "observed_dim": self.observed_dim,
        }


@dataclass(frozen=True)
class PoolingResult:
    ok: bool
    mode: str  # "embeddings" | "score" | "rerank"
    endpoint: str
    model_id: str
    expected_dim: int | None = None
    observed_dim: int | None = None
    dim_ok: bool = True
    cells: tuple[PoolingCell, ...] = ()
    detail: str = ""
    errors: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "endpoint": self.endpoint,
            "model_id": self.model_id,
            "expected_dim": self.expected_dim,
            "observed_dim": self.observed_dim,
            "dim_ok": self.dim_ok,
            "cells": [c.to_dict() for c in self.cells],
            "detail": self.detail,
            "errors": list(self.errors),
        }


def run_pooling_ladder(
    endpoint: str,
    *,
    mode: str = "embeddings",
    model_id: str = "",
    api_key: str = "",
    concurrency_rungs: tuple[int, ...] = (1, 4),
    requests_per_rung: int = 8,
    batch_size: int = 4,
    expected_dim: int | None = None,
    timeout: float = 60.0,
) -> PoolingResult:
    """Measure concurrent units/sec across ``/v1/embeddings``, ``/v1/score``, or ``/v1/rerank``."""
    if mode not in {"embeddings", "score", "rerank"}:
        raise ValueError(f"unsupported pooling mode: {mode!r}")

    resolved_model = model_id
    if not resolved_model:
        ok_m, models, err = fetch_served_models(endpoint, api_key=api_key, timeout=timeout)
        if not ok_m or not models:
            return PoolingResult(
                ok=False,
                mode=mode,
                endpoint=endpoint,
                model_id="",
                expected_dim=expected_dim,
                dim_ok=False,
                detail=f"failed to resolve model from /v1/models: {err}",
            )
        resolved_model = models[0]

    path = f"/v1/{mode}"
    url = f"{endpoint.rstrip('/')}{path}"
    sample_texts = [f"Cluster node telemetry embedding sample {i}." for i in range(max(1, batch_size))]

    def _one_request(req_idx: int) -> tuple[bool, int | None, str]:
        if mode == "embeddings":
            payload: dict[str, Any] = {"model": resolved_model, "input": sample_texts}
        elif mode == "score":
            payload = {
                "model": resolved_model,
                "text_1": f"Query {req_idx}: distributed GPU memory",
                "text_2": sample_texts,
            }
        else:
            payload = {
                "model": resolved_model,
                "query": f"Query {req_idx}: distributed GPU memory",
                "documents": sample_texts,
            }

        status, data, err = _http_json(url, payload, api_key=api_key, timeout=timeout)
        if status != 200 or not isinstance(data, dict):
            return False, None, err or f"HTTP {status}"

        if mode == "embeddings":
            rows = data.get("data")
            if not isinstance(rows, list) or not rows:
                return False, None, "empty embeddings data"
            dim: int | None = None
            for row in rows:
                vec = row.get("embedding") if isinstance(row, dict) else None
                if not isinstance(vec, list) or not vec:
                    return False, None, "missing/empty embedding vector"
                if any(not isinstance(x, (int, float)) or not math.isfinite(float(x)) for x in vec):
                    return False, None, "non-finite embedding value"
                if dim is None:
                    dim = len(vec)
                elif len(vec) != dim:
                    return False, None, f"inconsistent embedding dim {len(vec)} != {dim}"
            return True, dim, ""

        # score or rerank
        rows = data.get("data") or data.get("results")
        if not isinstance(rows, list) or not rows:
            return False, None, f"empty {mode} results"
        for row in rows:
            if not isinstance(row, dict):
                return False, None, f"invalid {mode} row"
            score_val = row.get("score", row.get("relevance_score"))
            if not isinstance(score_val, (int, float)) or not math.isfinite(float(score_val)):
                return False, None, f"missing/non-finite score in {mode} row"
        return True, None, ""

    cells: list[PoolingCell] = []
    all_errors: list[str] = []
    observed_dims: set[int] = set()

    for conc in concurrency_rungs:
        c = max(1, int(conc))
        total_reqs = max(c, int(requests_per_rung))
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=c) as pool:
            outcomes = list(pool.map(_one_request, range(total_reqs)))
        wall = max(time.monotonic() - t0, 1e-6)
        succeeded = sum(1 for ok, _, _ in outcomes if ok)
        failed = total_reqs - succeeded
        cell_dims = {d for ok, d, _ in outcomes if ok and d is not None}
        observed_dims.update(cell_dims)
        for ok, _, err in outcomes:
            if not ok and err:
                all_errors.append(err)
        units = succeeded * len(sample_texts)
        cells.append(
            PoolingCell(
                concurrency=c,
                requests=total_reqs,
                units=units,
                succeeded=succeeded,
                failed=failed,
                wall_s=wall,
                units_per_sec=units / wall,
                observed_dim=next(iter(cell_dims)) if len(cell_dims) == 1 else None,
            )
        )

    observed_dim: int | None = None
    dim_ok = True
    if mode == "embeddings":
        if len(observed_dims) != 1:
            dim_ok = False
        else:
            observed_dim = next(iter(observed_dims))
            if expected_dim is not None and observed_dim != expected_dim:
                dim_ok = False

    ok = (
        bool(cells)
        and dim_ok
        and all(c.succeeded > 0 and c.failed == 0 and c.units_per_sec > 0.0 for c in cells)
    )
    detail = ""
    if not dim_ok:
        detail = f"embedding dimension mismatch: expected={expected_dim}, observed={sorted(observed_dims)}"
    elif all_errors:
        detail = all_errors[0]

    return PoolingResult(
        ok=ok,
        mode=mode,
        endpoint=endpoint,
        model_id=resolved_model,
        expected_dim=expected_dim,
        observed_dim=observed_dim,
        dim_ok=dim_ok,
        cells=tuple(cells),
        detail=detail,
        errors=tuple(all_errors[:10]),
    )

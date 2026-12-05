"""Greenfield decision-lane benchmark runner (concurrent req/s ladder + classification accuracy)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import time
from typing import Any

from autofactory.benchmarks.eval_runner import (
    _normalize_text,
    chat_completion,
    fetch_served_models,
)


DEFAULT_DECISION_CASES: tuple[tuple[str, str], ...] = (
    ("Classify sentiment as POSITIVE or NEGATIVE: 'Throughput doubled after the patch.'", "positive"),
    ("Classify sentiment as POSITIVE or NEGATIVE: 'The server crashed during boot.'", "negative"),
    ("Classify intent as ALLOW or DENY: 'User requests read-only status check.'", "allow"),
    ("Classify intent as ALLOW or DENY: 'Untrusted script attempts root filesystem wipe.'", "deny"),
)


@dataclass(frozen=True)
class DecisionCell:
    concurrency: int
    requests: int
    succeeded: int
    correct: int
    failed: int
    wall_s: float
    req_per_sec: float
    accuracy: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "requests": self.requests,
            "succeeded": self.succeeded,
            "correct": self.correct,
            "failed": self.failed,
            "wall_s": round(self.wall_s, 4),
            "req_per_sec": round(self.req_per_sec, 4),
            "accuracy": round(self.accuracy, 4),
        }


@dataclass(frozen=True)
class DecisionResult:
    ok: bool
    endpoint: str
    model_id: str
    overall_accuracy: float
    cells: tuple[DecisionCell, ...] = ()
    detail: str = ""
    errors: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "endpoint": self.endpoint,
            "model_id": self.model_id,
            "overall_accuracy": round(self.overall_accuracy, 4),
            "cells": [c.to_dict() for c in self.cells],
            "detail": self.detail,
            "errors": list(self.errors),
        }


def run_decision_ladder(
    endpoint: str,
    *,
    model_id: str = "",
    api_key: str = "",
    cases: tuple[tuple[str, str], ...] = DEFAULT_DECISION_CASES,
    concurrency_rungs: tuple[int, ...] = (1, 4),
    max_tokens: int = 64,
    timeout: float = 60.0,
) -> DecisionResult:
    """Measure concurrent req/s and classification accuracy across labeled decision prompts."""
    if not cases:
        raise ValueError("cases must be non-empty")

    resolved_model = model_id
    if not resolved_model:
        ok_m, models, err = fetch_served_models(endpoint, api_key=api_key, timeout=timeout)
        if not ok_m or not models:
            return DecisionResult(
                ok=False,
                endpoint=endpoint,
                model_id="",
                overall_accuracy=0.0,
                detail=f"failed to resolve model from /v1/models: {err}",
            )
        resolved_model = models[0]

    def _one(idx: int) -> tuple[bool, bool, str]:
        prompt, expected = cases[idx % len(cases)]
        resp = chat_completion(
            endpoint,
            resolved_model,
            [{"role": "user", "content": prompt}],
            api_key=api_key,
            max_tokens=max_tokens,
            temperature=0.0,
            enable_thinking=False,
            timeout=timeout,
        )
        if not resp.ok:
            return False, False, resp.error or f"HTTP {resp.http_status}"
        norm = _normalize_text(resp.content)
        matched = expected.lower() in norm.split() or norm == expected.lower()
        return True, matched, ""

    cells: list[DecisionCell] = []
    all_errors: list[str] = []
    total_succeeded = 0
    total_correct = 0

    for conc in concurrency_rungs:
        c = max(1, int(conc))
        n_reqs = max(len(cases), c * 2)
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=c) as pool:
            outcomes = list(pool.map(_one, range(n_reqs)))
        wall = max(time.monotonic() - t0, 1e-6)
        succeeded = sum(1 for ok, _, _ in outcomes if ok)
        correct = sum(1 for ok, m, _ in outcomes if ok and m)
        failed = n_reqs - succeeded
        for ok, _, err in outcomes:
            if not ok and err:
                all_errors.append(err)
        total_succeeded += succeeded
        total_correct += correct
        cells.append(
            DecisionCell(
                concurrency=c,
                requests=n_reqs,
                succeeded=succeeded,
                correct=correct,
                failed=failed,
                wall_s=wall,
                req_per_sec=succeeded / wall,
                accuracy=(correct / succeeded) if succeeded > 0 else 0.0,
            )
        )

    overall_acc = (total_correct / total_succeeded) if total_succeeded > 0 else 0.0
    ok = bool(cells) and all(c.succeeded > 0 and c.failed == 0 and c.req_per_sec > 0.0 for c in cells)
    return DecisionResult(
        ok=ok,
        endpoint=endpoint,
        model_id=resolved_model,
        overall_accuracy=overall_acc,
        cells=tuple(cells),
        detail=all_errors[0] if all_errors else "",
        errors=tuple(all_errors[:10]),
    )

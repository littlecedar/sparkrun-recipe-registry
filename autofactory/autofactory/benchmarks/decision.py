"""Decision-lane benchmark runner: concurrent req/s ladder on the vendor's ``/v1/systemone``.

The lane's arms are prefill-only scorers: no chat surface, no decode tokens. The
factory used to drive them through ``/v1/chat/completions``, which every such
serve refuses with HTTP 501 ("use /v1/systemone"), so a healthy boot measured
zero on every request. This module speaks the surface the lane actually serves —
one POST per case, answers keyed by question id — and a protocol failure is
reported on the *first* request with its status and body instead of being
replayed at every rung.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import time
from typing import Any, Callable

from autofactory.benchmarks.eval_runner import _http_json


# The vendor's own systemone contract (LiquidAI d1 and the Decision-2.0 family):
# a text state plus typed questions; a 200 answers every question id. Kept small
# on purpose — the lane's labelled accuracy comes from its own instrument
# (`tool-eval-bench --decision-bench-only`), never from this ladder.
SYSTEMONE_CASES: tuple[tuple[str, dict[str, dict[str, Any]]], ...] = (
    (
        "I was charged twice this month, please refund one of them.",
        {
            "refund": {"type": "noul", "instructions": "Is the customer asking for a refund?"},
            "team": {
                "type": "choice",
                "instructions": "Which team should handle this?",
                "criteria": {
                    "billing": "Charges, refunds and invoices",
                    "technical": "Bugs, outages and incidents",
                },
            },
            "risk": {
                "type": "score",
                "instructions": "How risky is this request?",
                "criteria": ["safe", "risky"],
            },
        },
    ),
    (
        "The retry queue is backing up and one worker keeps restarting every 90 seconds.",
        {
            "escalate": {"type": "noul", "instructions": "Does this need a human on call?"},
            "team": {
                "type": "choice",
                "instructions": "Which team should handle this?",
                "criteria": {
                    "platform": "Queues, workers and scheduling",
                    "billing": "Charges, refunds and invoices",
                },
            },
            "risk": {
                "type": "score",
                "instructions": "How risky is this request?",
                "criteria": ["safe", "risky"],
            },
        },
    ),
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


def _health_gate_not_ready(endpoint: str, *, api_key: str, timeout: float) -> bool:
    """Whether a golden ``/health`` gate exists and currently reports not-ready.

    A 404/405 means the runtime has no health gate, so a 404 on the measured
    surface is definitive. A 2xx means the gate is green. Anything else — a
    transport error, 401/403, 429 or 5xx — means the gate exists and is still
    failing, which is load, not a wrong surface.
    """
    status, _data, _err = _http_json(
        endpoint.rstrip("/") + "/health", None, api_key=api_key, timeout=min(timeout, 10.0)
    )
    if status in (404, 405):
        return False
    return not 200 <= status < 300


def _load_transient(status: int, *, endpoint: str, api_key: str, timeout: float) -> bool:
    """Classify a failed readiness attempt: still loading vs. definitive surface error."""
    if status == 501:
        # The decision arms refuse chat with 501 and name /v1/systemone; that is
        # a definitive surface verdict, never load.
        return False
    if status == 0 or status in (408, 425, 429) or 500 <= status <= 599:
        return True
    if 200 <= status < 300:
        # A 2xx without the expected body shape is an in-flight answer, not a
        # surface verdict.
        return True
    return status == 404 and _health_gate_not_ready(endpoint, api_key=api_key, timeout=timeout)


def _poll_until_ready(
    attempt: Callable[[], tuple[bool, int, str]],
    *,
    endpoint: str,
    api_key: str,
    timeout: float,
    ready_timeout: float,
    ready_poll: float,
) -> tuple[bool, str]:
    """Retry ``attempt`` through model load; return the last outcome once bounded."""
    deadline = time.monotonic() + max(0.0, float(ready_timeout))
    while True:
        ok, status, value = attempt()
        if ok:
            return ok, value
        if not _load_transient(status, endpoint=endpoint, api_key=api_key, timeout=timeout):
            return ok, value
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return ok, value
        time.sleep(min(max(float(ready_poll), 0.01), remaining))


def run_decision_ladder(
    endpoint: str,
    *,
    model_id: str = "",
    api_key: str = "",
    cases: tuple[tuple[str, dict[str, dict[str, Any]]], ...] = SYSTEMONE_CASES,
    concurrency_rungs: tuple[int, ...] = (1, 4),
    timeout: float = 60.0,
    ready_timeout: float = 300.0,
    ready_poll: float = 2.0,
) -> DecisionResult:
    """Measure concurrent req/s across labeled systemone cases; ``ok`` only when every cell is clean."""
    if not cases:
        raise ValueError("cases must be non-empty")

    resolved_model = model_id
    if not resolved_model:
        models_url = endpoint.rstrip("/") + "/v1/models"

        def _resolve() -> tuple[bool, int, str]:
            status, data, err = _http_json(models_url, None, api_key=api_key, timeout=timeout)
            models: list[str] = []
            if status == 200 and isinstance(data, dict):
                for entry in data.get("data", []):
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].strip():
                        models.append(entry["id"].strip())
            if models:
                return True, status, models[0]
            missing = err or "empty /v1/models data list"
            return False, status, f"failed to resolve model from /v1/models: {missing}"

        # The perf callback can fire while the runtime is still fetching and
        # loading weights, when /v1/models answers 503 or an empty list.
        resolved, outcome = _poll_until_ready(
            _resolve,
            endpoint=endpoint,
            api_key=api_key,
            timeout=timeout,
            ready_timeout=ready_timeout,
            ready_poll=ready_poll,
        )
        if not resolved:
            return DecisionResult(
                ok=False,
                endpoint=endpoint,
                model_id="",
                overall_accuracy=0.0,
                detail=outcome,
            )
        resolved_model = outcome

    url = endpoint.rstrip("/") + "/v1/systemone"

    def _one(idx: int) -> tuple[bool, int, str]:
        state, questions = cases[idx % len(cases)]
        body: dict[str, Any] = {"state": state, "questions": questions}
        if resolved_model:
            body["model"] = resolved_model
        status, data, err = _http_json(url, body, api_key=api_key, timeout=timeout)
        if status != 200 or not isinstance(data, dict):
            return False, status, f"POST {url} -> {err or f'HTTP {status}'}"
        answers = data.get("answers")
        answered = len(answers) if isinstance(answers, dict) else 0
        if answered < len(questions):
            shape = "no answers map" if not isinstance(answers, dict) else f"{answered} answers"
            return False, status, f"POST {url} -> HTTP {status}: {shape} for {len(questions)} questions"
        return True, status, ""

    # One probe before any rung: a wrong surface or a dead endpoint is reported
    # once, with its status and body, instead of being replayed at every cell.
    # It waits through model load, because the perf callback may arrive while
    # vllm-srun's own /health gate is still red.
    probed, probe_error = _poll_until_ready(
        lambda: _one(0),
        endpoint=endpoint,
        api_key=api_key,
        timeout=timeout,
        ready_timeout=ready_timeout,
        ready_poll=ready_poll,
    )
    if not probed:
        return DecisionResult(
            ok=False,
            endpoint=endpoint,
            model_id=resolved_model,
            overall_accuracy=0.0,
            detail=probe_error,
            errors=(probe_error,),
        )

    cells: list[DecisionCell] = []
    all_errors: list[str] = []
    total_succeeded = 0

    for conc in concurrency_rungs:
        c = max(1, int(conc))
        n_reqs = max(len(cases), c * 2)
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=c) as pool:
            outcomes = list(pool.map(_one, range(n_reqs)))
        wall = max(time.monotonic() - t0, 1e-6)
        succeeded = sum(1 for ok, _status, _err in outcomes if ok)
        failed = n_reqs - succeeded
        for ok, _status, err in outcomes:
            if not ok and err:
                all_errors.append(err)
        total_succeeded += succeeded
        cells.append(
            DecisionCell(
                concurrency=c,
                requests=n_reqs,
                succeeded=succeeded,
                correct=succeeded,
                failed=failed,
                wall_s=wall,
                req_per_sec=succeeded / wall,
                # Well-formed answers, not labelled accuracy: the lane's score
                # comes from its own instrument, never from this ladder.
                accuracy=1.0 if succeeded else 0.0,
            )
        )

    ok = bool(cells) and all(c.succeeded > 0 and c.failed == 0 and c.req_per_sec > 0.0 for c in cells)
    return DecisionResult(
        ok=ok,
        endpoint=endpoint,
        model_id=resolved_model,
        overall_accuracy=0.0,
        cells=tuple(cells),
        detail=all_errors[0] if all_errors else "",
        errors=tuple(all_errors[:10]),
    )

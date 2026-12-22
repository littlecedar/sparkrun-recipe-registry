"""Two-pass cold/preheat/warm working-condition methodology for recipe benchmarks.

A single benchmark run from a freshly booted engine measures a cold working set:
engine caches, compiled paths and disk-backed lookup tables (Engram row caches
and similar) are populated while the first pass runs.  Reporting only that pass
can turn warmup order into a fake configuration or cache-size result.

Every recipe benchmark therefore runs the same ladder twice on the same boot:

1. ``cold`` — the first pass immediately after the boot is ready;
2. ``preheat`` — a fixed, explicit, recorded warm-up workload;
3. ``warm`` — the second pass after preheat, which is the primary practical
   working-condition evidence.

The combined payload mirrors the warm pass at its top level so existing
consumers keep using steady-state numbers, while ``working_conditions`` carries
both passes, the preheat record, and the order/cache/row-cache/telemetry context
separately.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import hashlib
import json
import time
from typing import Any

from autofactory.benchmarks.eval_runner import _http_json, fetch_served_models


METHODOLOGY = "two_pass_preheat_v1"
PREHEAT_POLICY = "fixed_explicit_preheat"
PASS_ORDER = ("cold", "preheat", "warm")

# Fixed preheat: deliberately small, deterministic, and identical for every run
# of a lane.  The record in the receipt states the exact request shape so the
# warmup cannot be confused with a recipe or cache-size change.
PREHEAT_CHAT_REQUESTS = 2
PREHEAT_CHAT_MAX_TOKENS = 64
_PREHEAT_SENTENCE = (
    "The quick brown fox jumps over the lazy dog while the serving engine "
    "warms model weights, kernels, and row caches for steady-state measurement. "
)
PREHEAT_PROMPT = (_PREHEAT_SENTENCE * 48).strip()
PREHEAT_POOLING_REQUESTS = 2
PREHEAT_POOLING_TEXTS = tuple(
    f"Cluster node telemetry embedding sample {i}." for i in range(4)
)
PREHEAT_DECISION_REQUESTS = 2


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _preheat_spec(lane_kind: str, *, mode: str = "") -> dict[str, Any]:
    if lane_kind == "chat":
        return {
            "surface": "/v1/chat/completions",
            "requests": PREHEAT_CHAT_REQUESTS,
            "max_tokens": PREHEAT_CHAT_MAX_TOKENS,
            "temperature": 0,
            "stream": False,
            "prompt_chars": len(PREHEAT_PROMPT),
            "prompt_sha256": _sha256_text(PREHEAT_PROMPT),
        }
    if lane_kind == "pooling":
        texts = list(PREHEAT_POOLING_TEXTS)
        return {
            "surface": f"/v1/{mode}",
            "mode": mode,
            "requests": PREHEAT_POOLING_REQUESTS,
            "batch_size": len(texts),
            "texts_sha256": _sha256_text(json.dumps(texts, separators=(",", ":"))),
        }
    if lane_kind == "decision":
        return {
            "surface": "/v1/systemone",
            "requests": PREHEAT_DECISION_REQUESTS,
            "case_index": 0,
        }
    raise ValueError(f"unsupported preheat lane: {lane_kind!r}")


def make_preheat_record(
    *,
    lane_kind: str,
    spec: dict[str, Any],
    completed: int,
    requests: int,
    elapsed_s: float,
    telemetry: dict[str, Any] | None = None,
    outcomes: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Build the recorded preheat block for ``working_conditions``."""
    completed_n = max(0, int(completed))
    requests_n = max(0, int(requests))
    return {
        "policy": PREHEAT_POLICY,
        "lane_kind": lane_kind,
        "spec": dict(spec),
        "requests": requests_n,
        "completed": completed_n,
        "failed": max(0, requests_n - completed_n),
        "ok": requests_n > 0 and completed_n == requests_n,
        "elapsed_s": round(float(elapsed_s), 4),
        "telemetry": {
            **dict(telemetry or {}),
            "outcomes": [dict(outcome) for outcome in outcomes],
        },
    }


def _usage_totals(outcomes: Sequence[dict[str, Any]]) -> dict[str, int]:
    totals: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
    for outcome in outcomes:
        usage = outcome.get("usage")
        if not isinstance(usage, dict):
            continue
        for key in totals:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                totals[key] += value
    return totals


def _resolve_model(
    endpoint: str,
    model_id: str,
    *,
    api_key: str,
    timeout: float,
) -> tuple[str, str]:
    if model_id.strip():
        return model_id.strip(), ""
    ok, models, err = fetch_served_models(endpoint, api_key=api_key, timeout=timeout)
    if not ok or not models:
        return "", err or "failed to resolve model from /v1/models"
    return models[0], ""


def _chat_request(
    endpoint: str,
    model_id: str,
    *,
    api_key: str,
    timeout: float,
) -> dict[str, Any]:
    url = endpoint.rstrip("/") + "/v1/chat/completions"
    body: dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": PREHEAT_PROMPT}],
        "max_tokens": PREHEAT_CHAT_MAX_TOKENS,
        "temperature": 0,
        "stream": False,
    }
    started = time.monotonic()
    status, data, err = _http_json(url, body, api_key=api_key, timeout=timeout)
    elapsed = time.monotonic() - started
    ok = (
        status == 200
        and isinstance(data, dict)
        and isinstance(data.get("choices"), list)
        and bool(data["choices"])
    )
    outcome: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "elapsed_s": round(elapsed, 4),
    }
    if ok:
        usage = data.get("usage")
        if isinstance(usage, dict):
            outcome["usage"] = {
                key: usage.get(key)
                for key in ("prompt_tokens", "completion_tokens")
                if isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool)
            }
    else:
        outcome["error"] = err or f"chat preheat returned HTTP {status}"
    return outcome


def _pooling_request(
    endpoint: str,
    mode: str,
    model_id: str,
    *,
    api_key: str,
    timeout: float,
) -> dict[str, Any]:
    url = endpoint.rstrip("/") + f"/v1/{mode}"
    texts = list(PREHEAT_POOLING_TEXTS)
    if mode == "embeddings":
        body: dict[str, Any] = {"model": model_id, "input": texts}
    elif mode == "score":
        body = {
            "model": model_id,
            "text_1": "Preheat query: distributed GPU memory",
            "text_2": texts,
        }
    else:
        body = {
            "model": model_id,
            "query": "Preheat query: distributed GPU memory",
            "documents": texts,
        }
    started = time.monotonic()
    status, data, err = _http_json(url, body, api_key=api_key, timeout=timeout)
    elapsed = time.monotonic() - started
    rows = None
    if isinstance(data, dict):
        rows = data.get("data") if mode == "embeddings" else (data.get("data") or data.get("results"))
    ok = status == 200 and isinstance(rows, list) and bool(rows)
    outcome: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "elapsed_s": round(elapsed, 4),
    }
    if not ok:
        outcome["error"] = err or f"{mode} preheat returned HTTP {status}"
    return outcome


def _decision_request(
    endpoint: str,
    model_id: str,
    *,
    api_key: str,
    timeout: float,
) -> dict[str, Any]:
    from autofactory.benchmarks.decision import SYSTEMONE_CASES

    state, questions = SYSTEMONE_CASES[0]
    body: dict[str, Any] = {"state": state, "questions": questions}
    if model_id:
        body["model"] = model_id
    url = endpoint.rstrip("/") + "/v1/systemone"
    started = time.monotonic()
    status, data, err = _http_json(url, body, api_key=api_key, timeout=timeout)
    elapsed = time.monotonic() - started
    answers = data.get("answers") if isinstance(data, dict) else None
    ok = (
        status == 200
        and isinstance(answers, dict)
        and len(answers) >= len(questions)
    )
    outcome: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "elapsed_s": round(elapsed, 4),
    }
    if not ok:
        outcome["error"] = err or f"decision preheat returned HTTP {status}"
    return outcome


def run_preheat(
    endpoint: str,
    *,
    lane_kind: str,
    mode: str = "",
    model_id: str = "",
    api_key: str = "",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run the fixed explicit HTTP preheat for ``lane_kind`` and record it."""
    spec = _preheat_spec(lane_kind, mode=mode)
    if lane_kind == "pooling" and mode not in {"embeddings", "score", "rerank"}:
        raise ValueError(f"unsupported pooling preheat mode: {mode!r}")
    started = time.monotonic()
    resolved_model, resolve_error = _resolve_model(
        endpoint, model_id, api_key=api_key, timeout=timeout
    )
    outcomes: list[dict[str, Any]] = []
    if not resolved_model and lane_kind in {"chat", "pooling"}:
        outcomes.append(
            {
                "ok": False,
                "status": 0,
                "elapsed_s": 0.0,
                "error": resolve_error or "no model resolved",
            }
        )
    else:
        for _ in range(int(spec["requests"])):
            try:
                if lane_kind == "chat":
                    outcome = _chat_request(
                        endpoint,
                        resolved_model,
                        api_key=api_key,
                        timeout=timeout,
                    )
                elif lane_kind == "pooling":
                    outcome = _pooling_request(
                        endpoint,
                        mode,
                        resolved_model,
                        api_key=api_key,
                        timeout=timeout,
                    )
                else:
                    outcome = _decision_request(
                        endpoint,
                        resolved_model,
                        api_key=api_key,
                        timeout=timeout,
                    )
            except Exception as exc:  # noqa: BLE001 - a failed preheat is recorded, not fatal
                outcome = {
                    "ok": False,
                    "status": 0,
                    "elapsed_s": 0.0,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            outcomes.append(outcome)
    elapsed = time.monotonic() - started
    completed = sum(1 for outcome in outcomes if outcome.get("ok"))
    telemetry: dict[str, Any] = {
        "endpoint": endpoint,
        "model_id": resolved_model,
        "statuses": [outcome.get("status") for outcome in outcomes],
        "errors": [
            str(outcome.get("error"))
            for outcome in outcomes
            if not outcome.get("ok") and outcome.get("error")
        ][:5],
    }
    if lane_kind == "chat":
        telemetry.update(_usage_totals(outcomes))
    return make_preheat_record(
        lane_kind=lane_kind,
        spec=spec,
        completed=completed,
        requests=len(outcomes),
        elapsed_s=elapsed,
        telemetry=telemetry,
        outcomes=outcomes,
    )


def _as_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        payload = to_dict()
        if isinstance(payload, dict):
            return dict(payload)
    raise TypeError(f"benchmark pass must return a dict or to_dict() object, got {type(value).__name__}")


TERMINAL_COLD_SKIP = "cold pass terminal failure"


def terminal_failure_block(payload: Any) -> dict[str, Any] | None:
    """Return normalized terminal-failure evidence for a terminal throughput payload."""
    if not isinstance(payload, dict):
        return None
    wc = payload.get("working_conditions")
    tf = payload.get("terminal_failure")
    if not isinstance(tf, dict) and isinstance(wc, dict):
        tf = wc.get("terminal_failure")
    terminal = (
        payload.get("terminal") is True
        or payload.get("timed_out") is True
        or isinstance(tf, dict)
    )
    if not terminal:
        return None
    source = tf if isinstance(tf, dict) else {}
    cold = (
        wc.get("cold")
        if isinstance(wc, dict) and isinstance(wc.get("cold"), dict)
        else {}
    )

    def pick(key: str, default: Any = "") -> Any:
        for container in (source, payload, cold):
            value = container.get(key)
            if value is not None and value != "" and value is not False:
                return value
        return default

    block = {
        "pass": str(pick("pass", "cold")),
        "timed_out": bool(
            source.get("timed_out")
            or payload.get("timed_out")
            or cold.get("timed_out")
            or False
        ),
        "transport_error": str(pick("transport_error")),
        "remote_cleanup_state": str(pick("remote_cleanup_state")),
        "remote_cleanup_detail": str(pick("remote_cleanup_detail")),
        "marker_dir": str(pick("marker_dir")),
        "returncode": pick("returncode", None),
        "detail": str(pick("detail")),
    }
    return block


def terminal_failure_reason(payload: Any) -> str:
    """One receipt/validation reason naming timeout, transport error and cleanup state."""
    block = terminal_failure_block(payload)
    if block is None:
        return ""
    prefix = "benchmark terminal failure"
    if block["timed_out"]:
        prefix += " (timed out)"
    parts: list[str] = []
    if block["transport_error"]:
        parts.append(f"transport_error={block['transport_error']}")
    if block["detail"] and block["detail"] not in parts:
        parts.append(block["detail"])
    if block["remote_cleanup_state"]:
        parts.append(f"remote cleanup {block['remote_cleanup_state']}")
    if block["remote_cleanup_detail"]:
        parts.append(f"cleanup detail: {block['remote_cleanup_detail']}")
    if block["marker_dir"]:
        parts.append(f"marker dir: {block['marker_dir']}")
    return f"{prefix}: " + "; ".join(parts) if parts else prefix


def combine_working_conditions(
    *,
    lane_kind: str,
    cold: dict[str, Any],
    warm: dict[str, Any],
    preheat: dict[str, Any],
    cold_elapsed_s: float | None = None,
    warm_elapsed_s: float | None = None,
    preheat_elapsed_s: float | None = None,
) -> dict[str, Any]:
    """Combine two passes into a warm-primary payload with cold evidence kept separately."""
    cold_payload = _as_payload(cold)
    warm_payload = _as_payload(warm)
    warm_preheat_elapsed = preheat_elapsed_s
    if warm_preheat_elapsed is None:
        raw_elapsed = preheat.get("elapsed_s")
        if isinstance(raw_elapsed, (int, float)) and not isinstance(raw_elapsed, bool):
            warm_preheat_elapsed = float(raw_elapsed)
    payload = dict(warm_payload)
    payload["ok"] = (
        bool(cold_payload.get("ok"))
        and bool(warm_payload.get("ok"))
        and preheat.get("ok") is True
    )
    payload["working_conditions"] = {
        "methodology": METHODOLOGY,
        "primary": "warm",
        "order": list(PASS_ORDER),
        "cold": cold_payload,
        "warm": warm_payload,
        "preheat": preheat,
        "context": {
            "warmup": PREHEAT_POLICY,
            "order": list(PASS_ORDER),
            "same_boot": True,
            "cache": {
                "reset_between_passes": False,
                "cold": "booted_engine_before_preheat",
                "warm": "same_boot_after_explicit_preheat",
            },
            "row_cache": {
                "reset_between_passes": False,
                "cold": "not_preheated_at_boot",
                "warm": "warmed_by_cold_pass_and_fixed_preheat",
            },
            "telemetry": {
                "lane_kind": lane_kind,
                "cold_elapsed_s": None if cold_elapsed_s is None else round(float(cold_elapsed_s), 4),
                "preheat_elapsed_s": (
                    None if warm_preheat_elapsed is None else round(float(warm_preheat_elapsed), 4)
                ),
                "warm_elapsed_s": None if warm_elapsed_s is None else round(float(warm_elapsed_s), 4),
                "preheat": preheat.get("telemetry") if isinstance(preheat.get("telemetry"), dict) else {},
            },
        },
    }
    return payload


def run_two_pass(
    *,
    lane_kind: str,
    run_pass: Callable[[str], Any],
    preheat: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Run cold pass, fixed explicit preheat, then warm pass on one boot."""
    cold_started = time.monotonic()
    cold = _as_payload(run_pass("cold"))
    cold_elapsed = time.monotonic() - cold_started

    terminal = terminal_failure_block(cold)
    if terminal is not None:
        skipped = {"ok": False, "skipped": TERMINAL_COLD_SKIP}
        terminal_failure = dict(terminal)
        if not terminal_failure.get("detail"):
            terminal_failure["detail"] = terminal_failure_reason(cold)
        payload = dict(cold)
        payload["ok"] = False
        payload["terminal"] = True
        payload["terminal_failure"] = terminal_failure
        payload["preheat"] = dict(skipped)
        payload["warm"] = dict(skipped)
        if not payload.get("detail"):
            payload["detail"] = terminal_failure["detail"]
        payload["working_conditions"] = {
            "methodology": METHODOLOGY,
            "primary": "warm",
            "order": list(PASS_ORDER),
            "cold": cold,
            "preheat": dict(skipped),
            "warm": dict(skipped),
            "terminal_failure": terminal_failure,
            "context": {
                "warmup": PREHEAT_POLICY,
                "order": list(PASS_ORDER),
                "same_boot": True,
                "cache": {
                    "reset_between_passes": False,
                    "cold": "booted_engine_before_preheat",
                    "warm": "skipped_terminal_cold_failure",
                },
                "row_cache": {
                    "reset_between_passes": False,
                    "cold": "not_preheated_at_boot",
                    "warm": "skipped_terminal_cold_failure",
                },
                "telemetry": {
                    "lane_kind": lane_kind,
                    "cold_elapsed_s": round(float(cold_elapsed), 4),
                    "preheat_elapsed_s": None,
                    "warm_elapsed_s": None,
                    "preheat": {},
                },
            },
        }
        return payload

    preheat_started = time.monotonic()
    preheat_record = preheat(cold)
    if not isinstance(preheat_record, dict):
        raise TypeError("preheat callback must return a dict record")
    preheat_elapsed = time.monotonic() - preheat_started

    warm_started = time.monotonic()
    warm = _as_payload(run_pass("warm"))
    warm_elapsed = time.monotonic() - warm_started
    return combine_working_conditions(
        lane_kind=lane_kind,
        cold=cold,
        warm=warm,
        preheat=preheat_record,
        cold_elapsed_s=cold_elapsed,
        warm_elapsed_s=warm_elapsed,
        preheat_elapsed_s=preheat_elapsed,
    )


def working_conditions_problems(payload: dict[str, Any]) -> list[str]:
    """Structural problems with a receipt's ``working_conditions`` block."""
    reasons: list[str] = []
    terminal_reason = terminal_failure_reason(payload)
    if terminal_reason:
        reasons.append(terminal_reason)
    wc = payload.get("working_conditions") if isinstance(payload, dict) else None
    if not isinstance(wc, dict):
        reasons.append(
            "working_conditions missing: two-pass cold+preheat+warm evidence required"
        )
        return reasons
    if wc.get("methodology") != METHODOLOGY:
        reasons.append(
            f"working_conditions.methodology must be {METHODOLOGY!r}, got {wc.get('methodology')!r}"
        )
    if wc.get("primary") != "warm":
        reasons.append(
            f"working_conditions.primary must be 'warm', got {wc.get('primary')!r}"
        )
    order = wc.get("order")
    if order != list(PASS_ORDER):
        reasons.append(
            f"working_conditions.order must be {list(PASS_ORDER)!r}, got {order!r} "
            "(warm must follow cold and explicit preheat)"
        )
    if not isinstance(wc.get("cold"), dict):
        reasons.append("working_conditions.cold pass missing")
    if not isinstance(wc.get("warm"), dict):
        reasons.append("working_conditions.warm pass missing (cold-only evidence rejected)")

    preheat = wc.get("preheat")
    if not isinstance(preheat, dict):
        reasons.append("working_conditions.preheat record missing")
    else:
        if preheat.get("policy") != PREHEAT_POLICY:
            reasons.append(
                f"working_conditions.preheat.policy must be {PREHEAT_POLICY!r}, got "
                f"{preheat.get('policy')!r}"
            )
        if preheat.get("ok") is not True:
            reasons.append(
                "working_conditions.preheat not completed "
                f"(completed={preheat.get('completed')!r}, requests={preheat.get('requests')!r})"
            )
        requests_n = preheat.get("requests")
        completed_n = preheat.get("completed")
        if (
            not isinstance(requests_n, int)
            or isinstance(requests_n, bool)
            or requests_n <= 0
            or not isinstance(completed_n, int)
            or isinstance(completed_n, bool)
            or completed_n != requests_n
        ):
            reasons.append(
                "working_conditions.preheat must record completed == positive requests "
                f"(completed={completed_n!r}, requests={requests_n!r})"
            )
        if not isinstance(preheat.get("spec"), dict) or not preheat["spec"]:
            reasons.append("working_conditions.preheat.spec missing (fixed explicit preheat required)")
        if not isinstance(preheat.get("telemetry"), dict):
            reasons.append("working_conditions.preheat.telemetry missing")

    context = wc.get("context")
    if not isinstance(context, dict):
        reasons.append("working_conditions.context missing")
    else:
        if context.get("warmup") != PREHEAT_POLICY:
            reasons.append(
                f"working_conditions.context.warmup must be {PREHEAT_POLICY!r}, got "
                f"{context.get('warmup')!r}"
            )
        if context.get("order") != list(PASS_ORDER):
            reasons.append(
                f"working_conditions.context.order must be {list(PASS_ORDER)!r}, got "
                f"{context.get('order')!r}"
            )
        for key in ("cache", "row_cache", "telemetry"):
            if not isinstance(context.get(key), dict):
                reasons.append(f"working_conditions.context.{key} missing or not a dict")
    return reasons

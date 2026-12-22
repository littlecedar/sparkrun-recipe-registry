"""Every waiting state has a deadline and one of three outcomes.

The table below is the single source of truth for how long the factory may wait
in each state. A sweep is a state transition, not a launch: it runs at startup,
on every scheduler tick (even while dispatch is paused), and never creates a new
owner question.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any, Mapping

from . import gates as gate_rules
from .models import (
    GateStatus,
    HOLDING_STAGES,
    Item,
    ItemKind,
    ItemStatus,
    Stage,
    TERMINAL_STAGES,
    pr_slug,
    utc_now_iso,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_DURATIONS: dict[str, int] = {
    "discovery_terminal": 0,
    "discovery_transient": 24 * 3600,
    "owner_question": 72 * 3600,
    "technical_wait": 12 * 3600,
    "blocked": 6 * 3600,
    "queued_no_run": 6 * 3600,
    "parked": 72 * 3600,
    "merge_blocked": 4 * 3600,
}
CEILING_S = 72 * 3600
# Watch detectors stay read-only alarms and read this threshold from here.
AGED_GATE_S = 24 * 3600.0

WAIT_LABELS: dict[str, str] = {
    "discovery_terminal": "Discovery terminal refusal (s)",
    "discovery_transient": "Discovery transient refusal (s)",
    "owner_question": "Owner question (s)",
    "technical_wait": "Technical wait (s)",
    "blocked": "Blocked card (s)",
    "queued_no_run": "Queued card without a run (s)",
    "parked": "Parked review (s)",
    "merge_blocked": "Blocked merge job (s)",
}
TERMINAL_REFUSALS = frozenset(
    {"source_not_selected", "kind_not_selected", "wrong_track"}
)
DISPATCH_STAGES = frozenset(
    {
        Stage.FIT_ASSESSMENT,
        Stage.PRE_PRODUCTION,
        Stage.PERFORMANCE_ASSESSMENT,
        Stage.INCLUSION_ASSESSMENT,
        Stage.ASSET_ACQUISITION,
        Stage.BACKLOG,
        Stage.RESEARCHING,
        Stage.AUTHORING,
        Stage.VERIFYING,
    }
)


def _parse_ts(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(float(ts), timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _short(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value or "").split())
    return text[: limit - 1].rstrip() + "…" if len(text) > limit else text


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def resolve_durations(
    document: Mapping[str, Any] | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Effective durations from the budget document (or an explicit override map).

    A file/default value above the ceiling is clamped unless the document marks
    that state as an explicit operator override. An explicit ``overrides`` map
    supplied by a caller is itself operator authority and is not clamped.
    """
    result = {
        state: min(float(seconds), float(CEILING_S))
        for state, seconds in DEFAULT_DURATIONS.items()
    }
    raw_doc: Mapping[str, Any] = document or {}
    if isinstance(raw_doc.get("document"), Mapping):
        raw_doc = raw_doc["document"]
    section = raw_doc.get("waits") if isinstance(raw_doc, Mapping) else None
    if isinstance(section, Mapping):
        explicit = {
            str(state)
            for state in (section.get("explicit") or [])
            if str(state) in DEFAULT_DURATIONS
        }
        stored = section.get("durations")
        if isinstance(stored, Mapping):
            for state in DEFAULT_DURATIONS:
                if state not in stored:
                    continue
                seconds = _number(stored[state])
                if seconds is None or seconds < 0:
                    continue
                if seconds > CEILING_S and state not in explicit:
                    seconds = float(CEILING_S)
                result[state] = seconds
    for state, raw in (overrides or {}).items():
        name = str(state)
        if name not in DEFAULT_DURATIONS:
            continue
        seconds = _number(raw)
        if seconds is not None and seconds >= 0:
            result[name] = seconds
    return result


def durations_from_document(document: Mapping[str, Any] | None) -> dict[str, float]:
    return resolve_durations(document)


def _intake_wait(item: Item, now: float) -> tuple[str, float, str] | None:
    spec = item.spec if isinstance(item.spec, dict) else {}
    intake = spec.get("intake") if isinstance(spec.get("intake"), dict) else {}
    history = [
        dict(entry)
        for entry in (intake.get("history") or [])
        if isinstance(entry, dict) and entry.get("at")
    ]
    if not history and intake.get("at") and (
        intake.get("decision") or intake.get("reason")
    ):
        history = [
            {
                "at": intake.get("at"),
                "decision": intake.get("decision"),
                "reason": intake.get("reason"),
            }
        ]
    if not history:
        return None
    last = history[-1]
    reason = str(last.get("reason") or intake.get("reason") or "refused")
    if reason in TERMINAL_REFUSALS:
        started = _parse_ts(last.get("at")) or _parse_ts(item.updated_at) or now
        return "discovery_terminal", started, f"intake_refused:{reason}"
    started = (
        _parse_ts(history[0].get("at"))
        or _parse_ts(intake.get("at"))
        or _parse_ts(item.created_at)
        or now
    )
    return "discovery_transient", started, f"intake_refused:{reason}"


def _block_reason(db: Any, item: Item) -> str:
    events = db.list_recent_events(
        entity_type="item", entity_id=item.id, limit=200
    )
    for event in reversed(events):
        if event.event_type != "item.transitioned":
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        if str(payload.get("to_status") or "") != ItemStatus.BLOCKED.value:
            continue
        reason = str(payload.get("reason") or payload.get("note") or "")
        if reason:
            return _short(reason)
    spec = item.spec if isinstance(item.spec, dict) else {}
    support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
    for value in (
        support.get("waiting_reason"),
        support.get("blocked_reason"),
        item.last_error_sig,
    ):
        text = _short(value)
        if text:
            return text
    return "blocked"


def _technical_last_error(gate: Any) -> str:
    details = gate.details if isinstance(gate.details, dict) else {}
    handling = (
        details.get("agent_handling")
        if isinstance(details.get("agent_handling"), dict)
        else {}
    )
    for key in ("last_error", "error", "waiting_reason", "message"):
        text = _short(handling.get(key))
        if text:
            return text
    updates = details.get("agent_updates")
    if isinstance(updates, list):
        for entry in reversed(updates):
            if isinstance(entry, dict) and entry.get("text"):
                text = _short(entry.get("text"))
                if text:
                    return text
    return _short(gate.summary) or "unresolved"


def _budget_spent(db: Any, item: Item) -> bool:
    try:
        from . import estimates

        totals = estimates.item_totals(db, item)
        budget = estimates.item_budget(item)
        grants = estimates.item_budget_grants(item)
        allowed_usd = float(budget.get("allowed_usd") or 0.0) + float(
            grants.get("usd_extension") or 0.0
        )
        allowed_h = float(budget.get("allowed_h") or 0.0) + float(
            grants.get("h_extension") or 0.0
        )
        spent_usd = float(totals.get("recorded_usd") or 0.0)
        spent_h = float(totals.get("recorded_h") or 0.0)
        if allowed_usd > 0 and spent_usd >= allowed_usd:
            return True
        if allowed_h > 0 and spent_h >= allowed_h:
            return True
        if allowed_usd <= 0 and allowed_h <= 0:
            return spent_usd > 0 or spent_h > 0
        return False
    except Exception:  # noqa: BLE001 - a broken ledger must not look like spend
        return False


def _queue_limit(item: Item) -> str:
    spec = item.spec if isinstance(item.spec, dict) else {}
    wait_spec = spec.get("wait") if isinstance(spec.get("wait"), dict) else {}
    if wait_spec.get("queue_limit"):
        return str(wait_spec["queue_limit"])
    if spec.get("queue_cap"):
        return str(spec["queue_cap"])
    return "item_budget"


def _has_running_run(db: Any, item_id: str) -> bool:
    try:
        return bool(
            db.list_stage_runs(item_id=item_id, status=("queued", "running"))
        )
    except Exception:  # noqa: BLE001 - status shape in old databases
        return bool(db.list_stage_runs(item_id=item_id, status="running"))


def _blockers_clear(db: Any, item: Item) -> bool:
    if db.get_unresolved_blockers(item.id):
        return False
    for status in (GateStatus.PENDING, GateStatus.DEFERRED):
        if db.list_gates(item_id=item.id, status=status):
            return False
    return True


def _row(
    item: Item,
    state: str,
    started: float,
    now: float,
    duration: float,
    *,
    outcome: str,
    reason: str,
    expired: bool | None = None,
    gate_id: str = "",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    deadline = started + duration
    is_expired = now >= deadline if expired is None else bool(expired)
    row = {
        "item_id": item.id,
        "title": item.title,
        "state": state,
        "started_at": _iso(started),
        "since": started,
        "deadline": _iso(deadline),
        "deadline_ts": deadline,
        "age_s": max(0.0, now - started),
        "duration_s": duration,
        "expired": is_expired,
        "outcome": outcome,
        "reason": reason,
        "gate_id": gate_id,
    }
    if extra:
        row.update(dict(extra))
    return row


def wait_rows(
    db: Any,
    now: float | None = None,
    *,
    durations: Mapping[str, Any] | None = None,
    document: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Every current wait with its clock start, deadline and expired verdict."""
    ts = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    lengths = resolve_durations(document, overrides=durations)
    rows: list[dict[str, Any]] = []
    items = db.list_items(include_dismissed=True)
    for item in items:
        if item.stage in TERMINAL_STAGES or item.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if item.kind is ItemKind.MERGE_PR and (
            item.status is ItemStatus.BLOCKED or bool(merge.get("escalated"))
        ):
            if merge.get("queue_resolver_case"):
                from . import resolver as resolver_mod

                if resolver_mod.merge_queue_case_active(db, merge):
                    # A live resolver case owns this ejection; the wait sweep
                    # must not retire or close the PR underneath it.
                    continue
            started = _parse_ts(item.updated_at) or ts
            rows.append(
                _row(
                    item,
                    "merge_blocked",
                    started,
                    ts,
                    lengths["merge_blocked"],
                    outcome="retire",
                    reason="conflict_verdict",
                )
            )
            continue
        if item.stage in HOLDING_STAGES:
            found = _intake_wait(item, ts)
            if found is not None:
                state, started, reason = found
                rows.append(
                    _row(
                        item,
                        state,
                        started,
                        ts,
                        lengths[state],
                        outcome="retire",
                        reason=reason,
                    )
                )
            continue
        if item.status is ItemStatus.PARKED:
            started = _parse_ts(item.updated_at) or ts
            rows.append(
                _row(
                    item,
                    "parked",
                    started,
                    ts,
                    lengths["parked"],
                    outcome="parked_review",
                    reason="operator_hold",
                )
            )
            continue
        if item.status is ItemStatus.BLOCKED:
            started = _parse_ts(item.updated_at) or ts
            clear = _blockers_clear(db, item)
            rows.append(
                _row(
                    item,
                    "blocked",
                    started,
                    ts,
                    lengths["blocked"],
                    outcome="proceed" if clear else "retire",
                    reason="blockers_cleared"
                    if clear
                    else f"blocked_expired:{_block_reason(db, item)}",
                    extra={"blockers_clear": clear},
                )
            )
            continue
        if (
            item.status is ItemStatus.QUEUED
            and item.stage in DISPATCH_STAGES
            and not _has_running_run(db, item.id)
        ):
            # A queued card held by an open gate/blocker is already represented
            # by the owner/technical wait; do not double-count it here.
            if _blockers_clear(db, item):
                started = _parse_ts(item.updated_at) or ts
                spent = _budget_spent(db, item)
                rows.append(
                    _row(
                        item,
                        "queued_no_run",
                        started,
                        ts,
                        lengths["queued_no_run"],
                        outcome="retire" if spent else "proceed",
                        reason=f"queue_cap:{_queue_limit(item)}"
                        if spent
                        else "forced_turn_in_budget",
                        extra={"budget_spent": spent},
                    )
                )

    for gate in db.list_gates():
        if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
            continue
        item = db.get_item(gate.item_id)
        if (
            item is None
            or item.stage in TERMINAL_STAGES
            or item.status in {ItemStatus.DONE, ItemStatus.RETIRED}
        ):
            continue
        details = gate.details if isinstance(gate.details, dict) else {}
        handling = (
            details.get("agent_handling")
            if isinstance(details.get("agent_handling"), dict)
            else {}
        )
        if (
            gate.status is GateStatus.PENDING
            and gate_rules.classify_gate(gate) == "owner"
        ):
            started = _parse_ts(gate.requested_at) or (
                _parse_ts(item.updated_at) or ts
            )
            summary = _short(gate.summary or details.get("question") or "question")
            rows.append(
                _row(
                    item,
                    "owner_question",
                    started,
                    ts,
                    lengths["owner_question"],
                    outcome="retire",
                    reason=f"owner_no_answer:{summary}",
                    gate_id=gate.id,
                )
            )
            continue
        if gate.status is GateStatus.DEFERRED and gate_rules.classify_gate(
            gate
        ) != "owner":
            state = str(handling.get("state") or "").strip().lower()
            if state not in {"waiting", "active"}:
                continue
            started = (
                _parse_ts(handling.get("started_at"))
                or _parse_ts(gate.requested_at)
                or _parse_ts(item.updated_at)
                or ts
            )
            spent = _budget_spent(db, item)
            deadline = started + lengths["technical_wait"]
            rows.append(
                _row(
                    item,
                    "technical_wait",
                    started,
                    ts,
                    lengths["technical_wait"],
                    outcome="retire",
                    reason=f"technical_unresolved:{_technical_last_error(gate)}",
                    expired=(ts >= deadline or spent),
                    gate_id=gate.id,
                    extra={"budget_spent": spent},
                )
            )

    rows.sort(key=lambda row: (row["item_id"], row["state"], row["since"]))
    return rows


def _close_open_gates(db: Any, item_id: str, reason: str, actor: str) -> None:
    for gate in db.list_gates(item_id=item_id):
        if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
            continue
        try:
            db.resolve_gate(
                gate.id,
                GateStatus.REJECTED,
                actor=actor,
                note=reason[:300],
            )
        except Exception:  # noqa: BLE001 - best effort on a retiring card
            pass


def _retire(db: Any, item: Item, reason: str, actor: str) -> Item | None:
    try:
        retired = db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=item.version,
            actor=actor,
            reason=reason[:300],
            allow_pending_gates=True,
        )
    except Exception:  # noqa: BLE001 - lost race or already terminal
        return None
    _close_open_gates(db, item.id, reason, actor)
    return retired


def _resolve_merge_job(
    db: Any,
    item: Item,
    merge: Mapping[str, Any],
    actor: str,
    *,
    repo_dir: Path | None = None,
    gh_bin: str = "",
) -> bool:
    number = int(merge.get("pr_number") or item.pr_url.rsplit("/", 1)[-1] or 0)
    reason = str(merge.get("blocked_reason") or "merge_wait_deadline")
    signature = str(
        merge.get("conflict_signature")
        or merge.get("signature")
        or f"wait:{item.id}"
    )
    paths = []
    spec = item.spec if isinstance(item.spec, dict) else {}
    support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
    artifacts = (
        support.get("artifacts") if isinstance(support.get("artifacts"), dict) else {}
    )
    if isinstance(artifacts.get("paths"), list):
        paths = [str(path) for path in artifacts["paths"]]
    evidence = {
        "pr_number": number,
        "paths": paths,
        "excerpt": reason[:800],
        "head_sha": str(merge.get("head_sha") or ""),
        "base_sha": str(merge.get("base_sha") or ""),
        "blocked_reason": reason[:1000],
        "signature": signature,
        "previous_signature": str(merge.get("previous_conflict_signature") or ""),
        "auto_retries": int(merge.get("auto_retries") or 0),
        "repair_attempts": int(merge.get("repair_attempts") or 0),
        "failed_fix_runs": {"count": 0, "classes": []},
        "fix_item_id": str(merge.get("fix_item_id") or ""),
        "first_blocked_at": str(merge.get("first_blocked_at") or item.updated_at),
        "conditions": ["wait_deadline"],
    }
    from . import scheduler as scheduler_mod

    try:
        scheduler_mod._escalate_exhausted_pr(
            db,
            item,
            merge,
            None,
            evidence,
            owner_id=str(merge.get("source_item_id") or ""),
            actor=actor,
            repo_dir=repo_dir,
            gh_bin=gh_bin,
        )
        return True
    except Exception:  # noqa: BLE001
        if repo_dir is not None:
            LOGGER.exception(
                "PR close failed for %s; leaving the wait open to retry", item.id
            )
            return False
        LOGGER.exception(
            "PR close failed for %s; recording the conflict verdict locally", item.id
        )
    updated_merge = {
        **dict(merge),
        "conflict_verdict": True,
        "conflict_signature": signature,
    }
    try:
        db.update_item(
            item.id,
            actor=actor,
            spec={**spec, "merge": updated_merge},
        )
    except Exception:  # noqa: BLE001 - best effort
        pass
    repair_id = str(merge.get("fix_item_id") or f"item-merge-fix-pr-{number}")
    repair = db.get_item(repair_id)
    if repair is not None:
        _retire(db, repair, "PR conflict verdict: the repair loop wait expired", actor)
    db.append_event(
        "pr",
        str(number),
        "pr.conflict_verdict",
        actor=actor,
        payload={
            "verdict": "conflict_verdict",
            "pr_number": number,
            "owner_item_id": str(merge.get("source_item_id") or ""),
            "merge_item_id": item.id,
            "fix_item_id": repair_id,
            "conditions": ["wait_deadline"],
            "signature": signature,
            "base_sha": str(merge.get("base_sha") or ""),
            "paths": paths,
            "blocked_reason": reason[:1000],
        },
    )
    return True


def _apply(
    db: Any,
    row: Mapping[str, Any],
    *,
    actor: str,
    repo_dir: Path | None = None,
    gh_bin: str = "",
) -> dict[str, Any] | None:
    item = db.get_item(str(row["item_id"]))
    if (
        item is None
        or item.stage in TERMINAL_STAGES
        or item.status in {ItemStatus.DONE, ItemStatus.RETIRED}
    ):
        return None
    state = str(row["state"])
    reason = str(row.get("reason") or "")
    spec = item.spec if isinstance(item.spec, dict) else {}
    if state in {"discovery_terminal", "discovery_transient"}:
        if item.stage not in HOLDING_STAGES:
            return None
        retired = _retire(db, item, reason, actor)
        return None if retired is None else dict(row)
    if state == "owner_question":
        retired = _retire(db, item, reason, actor)
        return None if retired is None else dict(row)
    if state == "technical_wait":
        retired = _retire(db, item, reason, actor)
        return None if retired is None else dict(row)
    if state == "parked":
        # Operator hold: record the review verdict and stay parked.
        return dict(row)
    if state == "blocked":
        if _blockers_clear(db, item):
            try:
                db.transition_item(
                    item.id,
                    to_status=ItemStatus.QUEUED,
                    expected_status=ItemStatus.BLOCKED,
                    expected_version=item.version,
                    actor=actor,
                    reason="blocked wait expired: blockers cleared",
                )
            except Exception:  # noqa: BLE001 - raced
                return None
            return {**dict(row), "outcome": "proceed", "reason": "blockers_cleared"}
        block_reason = _block_reason(db, item)
        reason = f"blocked_expired:{block_reason}"
        retired = _retire(db, item, reason, actor)
        return None if retired is None else {**dict(row), "reason": reason}
    if state == "queued_no_run":
        if _budget_spent(db, item):
            limit = _queue_limit(item)
            reason = f"queue_cap:{limit}"
            retired = _retire(db, item, reason, actor)
            return (
                None
                if retired is None
                else {**dict(row), "outcome": "retire", "reason": reason}
            )
        force = {
            "at": utc_now_iso(),
            "since": row.get("started_at") or "",
            "state": "queued_no_run",
        }
        try:
            db.update_item(
                item.id,
                expected_version=item.version,
                actor=actor,
                spec={**spec, "wait_force_turn": force},
            )
        except Exception:  # noqa: BLE001 - raced with another update
            return None
        return {**dict(row), "outcome": "proceed", "reason": "forced_turn_in_budget"}
    if state == "merge_blocked":
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if not merge.get("conflict_verdict"):
            if not _resolve_merge_job(
                db, item, merge, actor, repo_dir=repo_dir, gh_bin=gh_bin
            ):
                return None
        current = db.get_item(item.id) or item
        retired = _retire(db, current, f"merge_wait_expired:{reason}", actor)
        if retired is None:
            return None
        return {**dict(row), "outcome": "retire", "reason": "conflict_verdict"}
    return None


def _reconcile_conflict_verdicts(
    db: Any,
    *,
    actor: str,
    repo_dir: Path | None = None,
    gh_bin: str = "",
) -> None:
    """Close a still-blocked merge job's PR when the verdict predates this sweep.

    Only records that are still ``conflicted`` (or absent) are closed: a repaired
    PR whose row is green/open/terminal is left open. Re-armed, queued, or armed
    jobs are left alone even with a stale flag.
    """
    if repo_dir is None:
        return
    from . import scheduler as scheduler_mod

    for item in db.list_items(include_dismissed=True):
        if item.kind is not ItemKind.MERGE_PR:
            continue
        if item.stage in TERMINAL_STAGES or item.status not in {
            ItemStatus.BLOCKED,
            ItemStatus.PARKED,
        }:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if not merge.get("conflict_verdict"):
            continue
        if str(merge.get("state") or "") != "blocked":
            continue
        if not str(merge.get("blocked_reason") or "").strip():
            continue
        try:
            number = int(merge.get("pr_number") or item.pr_url.rsplit("/", 1)[-1] or 0)
        except (TypeError, ValueError):
            continue
        repo = pr_slug(str(merge.get("pr_url") or item.pr_url or ""))
        if number <= 0 or not repo:
            continue
        record = db.pull_request(repo, number)
        if record is not None and str(record.get("state") or "") != "conflicted":
            continue
        signature = str(
            merge.get("conflict_signature") or merge.get("signature") or f"wait:{item.id}"
        )
        base_sha = str(merge.get("base_sha") or "")
        comment = (
            "Closed automatically: the merge wait deadline expired with a conflict "
            f"verdict (signature `{signature[:12]}`, base `{base_sha[:12]}`)."
        )
        try:
            scheduler_mod._close_pull_request(
                number, comment, repo_dir=repo_dir, gh_bin=gh_bin
            )
        except Exception:  # noqa: BLE001 - the next sweep retries the close
            LOGGER.exception("PR close failed for %s; leaving record open", item.id)
            continue
        try:
            db.close_pull_request(
                repo, number, state="closed", reason="conflict_verdict", actor=actor
            )
        except Exception:  # noqa: BLE001 - the item verdict still stops the loop
            LOGGER.exception("PR record could not be closed for %s", item.id)


def sweep(
    db: Any,
    now: float | None = None,
    actor: str = "waits",
    *,
    durations: Mapping[str, Any] | None = None,
    document: Mapping[str, Any] | None = None,
    repo_dir: Path | None = None,
    gh_bin: str = "",
) -> dict[str, Any]:
    """Apply every expired wait outcome and record one ``wait.resolved`` per wait."""
    ts = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    rows = wait_rows(db, ts, durations=durations, document=document)
    events = db.list_recent_events(event_type="wait.resolved", limit=1000)
    seen: dict[tuple[str, str], set[str]] = {}
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        key = (str(event.entity_id or ""), str(payload.get("state") or ""))
        seen.setdefault(key, set()).add(str(payload.get("since") or ""))
    resolved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row in rows:
        if not row["expired"]:
            continue
        key = (str(row["item_id"]), str(row["state"]))
        since = str(row.get("started_at") or "")
        if since in seen.get(key, set()):
            skipped.append(
                {"item_id": key[0], "state": key[1], "reason": "already_resolved"}
            )
            continue
        applied = _apply(
            db, row, actor=actor, repo_dir=repo_dir, gh_bin=gh_bin
        )
        if applied is None:
            skipped.append(
                {"item_id": key[0], "state": key[1], "reason": "not_applicable"}
            )
            continue
        payload = {
            "state": applied["state"],
            "outcome": applied["outcome"],
            "reason": applied["reason"],
            "deadline": applied["deadline"],
            "since": applied["started_at"],
        }
        db.append_event(
            "item",
            applied["item_id"],
            "wait.resolved",
            actor=actor,
            payload=payload,
        )
        seen.setdefault(key, set()).add(since)
        resolved.append({"item_id": applied["item_id"], **payload})
    _reconcile_conflict_verdicts(
        db, actor=actor, repo_dir=repo_dir, gh_bin=gh_bin
    )
    return {"resolved": resolved, "skipped": skipped, "rows": rows}

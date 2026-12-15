# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The permanent-fence keeper: probe the endpoint, file a case, restart, guard.

A permanent fence records what it protects, but nothing restarted it: the gap
sweep only drives booked windows, and the task row of a fenced serve can read
`Up` while the endpoint is dead (a keeper PID 1 outlives a dead serve). This
task closes that gap with the evidence the fence itself records:

* every 60 s it asks each permanent fence's own ``healthy_check`` on the head
  node — for a recipe record with a recorded ``port`` that is a ``curl`` of
  ``/v1/models``, never ``sparkrun status``;
* a failed probe opens (or folds into) one deduplicated resolver case in the
  troubleshooting queue, carrying the probe, the containers, the log tails and
  the newest guard bundle path as evidence;
* it then stops and starts the workload through the gap runner's own commands,
  so the start obeys the recipe revision gate and the health verification is the
  same endpoint check;
* guards: single-flight (a start in flight blocks another for
  ``INFLIGHT_S``), at most ``MAX_STARTS_PER_HOUR`` starts in a rolling hour,
  backoff ``60/300/900 s``, no start while the queue is paused or a gap window
  of this fence is open or being opened/closed;
* a refused start (the revision gate) or an exhausted budget marks the case
  ``blocked`` with the refusal and stops retrying; the first healthy probe
  closes the case with the receipt and resets the budget.

An unreadable transport is not a failed probe: nothing is stopped on an ssh
failure, because a flaky link is no evidence that the serve is dead.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from autofactory import resolver
from autofactory.gaprunner import effective_spec, start_workload, stop_workload
from autofactory.gaps import window_at
from autofactory.models import GapState, ItemStatus, Lease, LeasePurpose, Stage

LOGGER = logging.getLogger(__name__)

STATE_FILE = "fence-keepalive.json"
PROBE_TIMEOUT_S = 20.0
CHECK_TIMEOUT_S = 15.0
#: A start that has not answered inside this is no longer "in flight".
INFLIGHT_S = 1200.0
MAX_STARTS_PER_HOUR = 3
BACKOFF_S = (60.0, 300.0, 900.0)
FAMILY = "fence:keepalive"
#: The guard's own bundle store (tools/aneda-serve-guard.py), under the repo.
BUNDLE_DIR = Path(".scratch") / "aneda-serve-guard" / "postmortem"


class KeepaliveStore:
    """``<state_dir>/fence-keepalive.json``: per-fence attempts and the next try."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def read(self) -> dict[str, Any]:
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def write(self, doc: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


def _state(doc: dict[str, Any], fence_id: str) -> dict[str, Any]:
    return doc.setdefault("fences", {}).setdefault(
        fence_id, {"inflight_at": 0.0, "attempts": [], "next_at": 0.0, "blocked": "", "case": ""}
    )


def _case_key(fence: Lease) -> str:
    return f"fence:{fence.id}:health"


def _gap_active(db: Any, fence: Lease, now: float) -> str:
    """The reason no start may happen now (a gap of this fence is live), or ``""``."""
    for gap in db.list_gaps():
        if gap.fence_lease_id != fence.id or gap.is_cancelled:
            continue
        if gap.state in {GapState.OPENING, GapState.OPEN, GapState.CLOSING}:
            return f"gap {gap.id} is {gap.state.value}"
        if window_at(gap, now) is not None:
            return f"gap {gap.id} window is open"
    return ""


def _bundle_path(repo_dir: Path | None) -> str:
    """The newest complete guard bundle, or ``""``: evidence only with a manifest."""
    root = Path(repo_dir or ".") / BUNDLE_DIR
    if not root.is_dir():
        return ""
    candidates = sorted(
        (p for p in root.glob("*/*") if (p / "manifest.json").is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return str(candidates[0]) if candidates else ""


def _probe_evidence(transport: Any, nodes: list[Any], fence: Lease, spec: dict[str, Any]) -> dict:
    """The failed probe plus the remote evidence a person triages from."""
    del fence  # the spec carries everything the evidence names
    node = transport.fleet_config.head_node
    command = str(spec.get("healthy_check") or "")
    probe = transport.run(node, command, timeout=PROBE_TIMEOUT_S)
    token = str(spec.get("name") or "").rsplit("/", 1)[-1]
    evidence: dict[str, Any] = {
        "probe": {
            "node": node.node_id,
            "command": command,
            "rc": probe.returncode,
            "stdout": (probe.stdout or "")[-1000:],
            "stderr": (probe.stderr or "")[-1000:],
        },
        "containers": [],
        "docker_inspect": [],
        "log_tail": [],
    }
    if not token:
        return evidence
    for target in nodes:
        listing = transport.run(
            target,
            "docker ps -a --format '{{.Names}}|{{.Status}}|{{.Label \"sparkrun.recipe\"}}'"
            f" | grep -F -- {json.dumps(token)} | head -4",
            timeout=CHECK_TIMEOUT_S,
        )
        if not (listing.ok and listing.stdout.strip()):
            continue
        rows = listing.stdout.strip().splitlines()
        evidence["containers"].append({"node": target.node_id, "ps": rows})
        for row in rows:
            name = row.split("|", 1)[0]
            inspected = transport.run(
                target,
                f"docker inspect -f '{{{{.Name}}}}|{{{{.State.Status}}}}|"
                f"{{{{.State.ExitCode}}}}|{{{{.RestartCount}}}}|{{{{.State.OOMKilled}}}}' "
                f"{json.dumps(name)}",
                timeout=CHECK_TIMEOUT_S,
            )
            if inspected.ok and inspected.stdout.strip():
                evidence["docker_inspect"].append(
                    {"node": target.node_id, "row": inspected.stdout.strip()}
                )
        tail = transport.run(
            target, "tail -n 5 /tmp/sparkrun_serve.log 2>/dev/null", timeout=CHECK_TIMEOUT_S
        )
        if tail.ok and tail.stdout.strip():
            evidence["log_tail"].append(
                {"node": target.node_id, "lines": tail.stdout.strip().splitlines()[-5:]}
            )
    return evidence


def _open_case(ctx: Any, fence: Lease, evidence: dict) -> Any:
    """One deduplicated troubleshooting item for this fence's failed health."""
    known = resolver.case_id_for(_case_key(fence))
    held = ctx.db.get_item(known)
    if held is not None and held.stage is not Stage.RETIRED:
        return held
    return resolver.ensure_case(
        ctx.db,
        {"key": _case_key(fence), "family": FAMILY, "kind": "keepalive", "evidence": evidence},
        repo_dir=ctx.cfg.app.paths.repo_dir,
        actor="keepalive",
        cfg=ctx.cfg,
    )


def _close_case(ctx: Any, fence: Lease, state: dict[str, Any], receipt: str) -> str:
    item_id = str(state.get("case") or "")
    item = ctx.db.get_item(item_id) if item_id else None
    ctx.db.append_event(
        "fence",
        fence.id,
        "fence.keepalive_recovered",
        actor="keepalive",
        payload={"case": item_id, "receipt": receipt[:1000]},
    )
    if item is None or item.stage is Stage.RETIRED or item.status is ItemStatus.DONE:
        return f"{fence.id}: recovered (no open case)"
    try:
        ctx.db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="keepalive",
            reason=f"endpoint recovered: {receipt}"[:300],
        )
    except Exception:  # noqa: BLE001 - a lost close must not fail the tick
        LOGGER.exception("could not close keepalive case %s", item.id)
    return f"{fence.id}: recovered; case {item.id} closed"


def _block_case(ctx: Any, fence: Lease, state: dict[str, Any], refusal: str) -> str:
    item_id = str(state.get("case") or "")
    item = ctx.db.get_item(item_id) if item_id else None
    ctx.db.append_event(
        "fence",
        fence.id,
        "fence.keepalive_blocked",
        actor="keepalive",
        payload={"case": item_id, "refusal": refusal[:1000]},
    )
    if item is None or item.stage is Stage.RETIRED:
        return f"{fence.id}: blocked ({refusal})"
    if item.status in {ItemStatus.BLOCKED, ItemStatus.DONE, ItemStatus.RETIRED}:
        return f"{fence.id}: blocked ({refusal})"
    try:
        ctx.db.transition_item(
            item.id,
            to_status=ItemStatus.BLOCKED,
            actor="keepalive",
            reason=f"restart refused: {refusal}"[:300],
        )
    except Exception:  # noqa: BLE001 - the case may already be past this status
        LOGGER.exception("could not block keepalive case %s", item.id)
    return f"{fence.id}: blocked ({refusal})"


def _tick(ctx: Any, fence: Lease, doc: dict[str, Any], now: float) -> str:
    state = _state(doc, fence.id)
    transport = ctx.transport
    nodes = [
        transport.fleet_config.node_by_id(node_id)
        for node_id in fence.node_ids
        if _known_node(transport, node_id)
    ]
    spec = effective_spec(transport, fence, fence.workload_spec)
    command = str(spec.get("healthy_check") or "")
    if not command:
        return f"{fence.id}: no healthy_check recorded; nothing to probe"
    probe = transport.run(transport.fleet_config.head_node, command, timeout=PROBE_TIMEOUT_S)
    if probe.no_probe:
        return (
            f"{fence.id}: probe unreadable ({probe.transport_error or 'no answer'}); "
            "nothing stopped on a broken instrument"
        )
    if probe.ok:
        state["inflight_at"] = 0.0
        if state.get("blocked"):
            receipt = f"endpoint answered: {(probe.stdout or '').strip()[:200]}"
            note = _close_case(ctx, fence, state, receipt)
        else:
            note = f"{fence.id}: healthy"
        state.update(attempts=[], next_at=0.0, blocked="", case="")
        return note

    # The endpoint is dead (a definitive answer): file the case once.
    if not state.get("case"):
        evidence = _probe_evidence(transport, nodes, fence, spec)
        evidence["bundle"] = _bundle_path(ctx.repo_dir)
        item = _open_case(ctx, fence, evidence)
        state["case"] = item.id if item is not None else ""
    reason = (probe.stderr or probe.stdout or f"rc={probe.returncode}").strip()[:300]
    if state.get("inflight_at") and now - float(state["inflight_at"]) < INFLIGHT_S:
        return f"{fence.id}: unhealthy; a restart is in flight"
    state["inflight_at"] = 0.0
    if state.get("blocked"):
        return f"{fence.id}: unhealthy; blocked ({state['blocked']})"
    if ctx.paused():
        return f"{fence.id}: unhealthy ({reason}); queue paused, not restarting"
    gap = _gap_active(ctx.db, fence, now)
    if gap:
        return f"{fence.id}: unhealthy ({reason}); {gap}, not restarting"
    attempts = [float(a) for a in state.get("attempts") or [] if now - float(a) < 3600.0]
    state["attempts"] = attempts
    if len(attempts) >= MAX_STARTS_PER_HOUR:
        state["blocked"] = f"{MAX_STARTS_PER_HOUR} starts in the last hour did not recover it"
        return _block_case(ctx, fence, state, state["blocked"])
    if now < float(state.get("next_at") or 0.0):
        return f"{fence.id}: unhealthy; backoff until {int(state['next_at'])}"
    state["inflight_at"] = now
    ctx.db.record_fence_keepalive(
        fence.id,
        actor="keepalive",
        reason=f"health check failed: {reason}"[:300],
        detail={"probe": {"rc": probe.returncode, "detail": reason}, "attempt": len(attempts) + 1},
    )
    try:
        stop = stop_workload(transport, fence, fence.workload_spec)
        start = (
            start_workload(
                transport, fence, fence.workload_spec, repo_dir=ctx.repo_dir
            )
            if stop.ok
            else None
        )
    finally:
        state["inflight_at"] = 0.0
    attempts.append(now)
    state["attempts"] = attempts
    if start is not None and start.ok:
        note = _close_case(
            ctx, fence, state, f"restarted and the endpoint verified: {start.detail}"
        )
        state.update(attempts=[], next_at=0.0, blocked="", case="")
        return note
    detail = stop.detail if start is None else start.detail
    state["next_at"] = now + BACKOFF_S[min(len(attempts) - 1, len(BACKOFF_S) - 1)]
    gate_refusal = bool(
        start is not None
        and not start.ok
        and (detail.startswith("cutover-pending:") or detail.startswith("registry-gate:"))
    )
    if gate_refusal:
        # The revision gate cannot be fixed by retrying: name it and stop.
        state["blocked"] = detail[:300]
        return _block_case(ctx, fence, state, state["blocked"])
    return f"{fence.id}: restart failed ({detail}); retry after backoff"


def _known_node(transport: Any, node_id: str) -> bool:
    try:
        transport.fleet_config.node_by_id(node_id)
    except (KeyError, ValueError):
        return False
    return True


def keepalive_pass(ctx: Any) -> Any:
    """One keeper pass over every permanent fence (see the module docstring)."""
    from autofactory.scheduled import HandlerResult

    if ctx.transport is None:
        return HandlerResult("failed", "no fleet transport configured")
    if ctx.cfg is None:
        return HandlerResult("failed", "no factory config configured")
    store = KeepaliveStore(Path(ctx.state_dir) / STATE_FILE)
    doc = store.read()
    notes: list[str] = []
    for fence in ctx.db.list_leases(include_released=False):
        if fence.purpose is not LeasePurpose.FENCE or not fence.permanent:
            continue
        try:
            notes.append(_tick(ctx, fence, doc, ctx.clock()))
        except Exception as exc:  # noqa: BLE001 - one fence must not stop the pass
            LOGGER.exception("fence keepalive tick failed for %s", fence.id)
            notes.append(f"{fence.id}: error {type(exc).__name__}: {exc}")
    store.write(doc)
    return HandlerResult("ok", "; ".join(notes)[:500] or "no permanent fences")

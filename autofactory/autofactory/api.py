"""Typed JSON REST + SSE API router backed by SQLite, LeaseManager, and FactoryScheduler."""

from __future__ import annotations

from collections import deque
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from autofactory import __version__, budgets, dag, daily, discovery_sources, escalation, estimates, failure_classes, gates, gc, intake, repin, repin_ingest, resolver, roles, spend, storage
from autofactory import fenceworkload
from autofactory.watch.repairs import run_lease, stop_run_boot
from autofactory.db import FactoryDB, validate_lane_name
from autofactory.fdhealth import fd_soft_limit, open_fd_count
from autofactory.gaps import fence_removal_needs_confirmation, recipe_ref
from autofactory.leases import LeaseManager, LeasePolicyError, reservation_priority
from autofactory.omp_runner import TRUNCATION_MARKER, format_omp_progress
from autofactory.retirement import (
    RetirementRankError,
    ensure_batch_card,
    load_retirement_document,
)
from autofactory.logs import MAX_LINES, read_tail, read_tail_bytes
from autofactory import health
from autofactory.config import SchedulerConfig
from autofactory.models import (
    HOLDING_STAGES,
    ORIGIN_AGENT,
    ORIGIN_OPERATOR,
    TERMINAL_STAGES,
    TRACK_STAGES,
    ConflictError,
    CycleError,
    GateStatus,
    GateType,
    GateViolationError,
    InvalidTransitionError,
    Item,
    ItemKind,
    ItemSource,
    ItemStatus,
    LeasePurpose,
    NotFoundError,
    Reservation,
    Stage,
    Track,
    fold_support_title,
    holding_route_for,
    holding_stage_for,
    http_urls,
    utc_now_iso,
)
from autofactory.scheduler import (
    REQUIRED_PIPELINE_STAGES,
    FactoryScheduler,
    PullRequestListError,
    ResumeRefusedError,
    SchedulerNotReadyError,
    compute_item_weight,
    list_open_pull_requests,
    merge_queue_states,
    reconcile_open_pull_requests,
    request_identity,
)
from autofactory.stagepolicy import StagePolicyStore
from autofactory.trackpolicy import STAGES, TrackPolicies, policy_document


def _pr_number(url: str) -> int | None:
    match = re.search(r"/pull/(\d+)", str(url or ""))
    return int(match.group(1)) if match else None


# Operator lease priority is never inferred from the transport: the loopback
# API is open to any same-user process, so it takes a one-time token minted by
# a human surface (``POST /api/leases`` with this header).
OPERATOR_HEADER = "X-Autofactory-Operator"
LEASE_ORIGIN_REFUSAL = "lease.operator_refused"


def _header(headers: dict[str, str] | None, name: str) -> str:
    """One header value, case-insensitively; ``""`` when absent."""
    for key, value in (headers or {}).items():
        if str(key).lower() == name.lower():
            return str(value).strip()
    return ""


_PR_VIEW_CACHE: dict[str, tuple[float, str, dict[str, Any]]] = {}
_PR_SYNC_BUDGET = 5.0
_PR_SYNC_TTL = 60.0
_PR_SYNC_WORKERS = 6

# The run view is a diagnosis, not a dump: bounded lines, bounded event text,
# and a log path instead of the run's inline output when that output is large.
_RUN_EVENT_TEXT_LIMIT = 800
_RUN_EVENT_LIMIT = 50
_RUN_ERROR_LINE_LIMIT = 300
_RUN_ERROR_LINES = 10
_RUN_RECENT_EVENTS = 5
_RUN_OUTPUT_INLINE_LIMIT = 16 * 1024


def _cap_text(text: Any, limit: int) -> tuple[str, bool, int]:
    value = "" if text is None else str(text)
    if len(value) <= limit:
        return value, False, 0
    budget = max(1, limit - len(TRUNCATION_MARKER))
    kept = value[:budget].rstrip() + TRUNCATION_MARKER
    return kept, True, len(value) - budget


def _event_text(payload: Any) -> str:
    """The human sentence an event carries, never its whole JSON payload."""
    if not isinstance(payload, dict):
        return str(payload)
    for key in ("line", "reason", "message", "summary", "error", "detail", "text", "status"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    try:
        return json.dumps(payload, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(payload)


def _run_events(db: FactoryDB, run: Any) -> list[dict[str, Any]]:
    """The run's audited events, each with bounded text and its full log path."""
    events: list[dict[str, Any]] = []
    for event in db.list_recent_events(
        entity_type="stage_run", entity_id=run.id, limit=_RUN_EVENT_LIMIT
    ):
        text, truncated, omitted = _cap_text(_event_text(event.payload), _RUN_EVENT_TEXT_LIMIT)
        events.append(
            {
                "id": event.id,
                "type": event.event_type,
                "at": event.ts,
                "actor": event.actor,
                "text": text,
                "truncated": truncated,
                "omitted_chars": omitted,
                "log_path": run.log_path,
            }
        )
    return events


def _split_error_text(text: Any) -> list[str]:
    if not str(text or "").strip():
        return []
    parts: list[str] = []
    for line in str(text).splitlines():
        parts.extend(part.strip() for part in line.split("; ") if part.strip())
    return parts


def _run_exit_code(run: Any, attempts: list[dict[str, Any]]) -> int | None:
    last = attempts[-1] if attempts else {}
    code = escalation._exit_code(last) if last else None
    if code is None:
        match = escalation.EXIT_RE.search(str(run.error_detail or ""))
        if match:
            code = int(match.group(1))
    if code is None and run.status == "succeeded":
        return 0
    return code


def _run_verdict(
    run: Any, events: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The failure diagnosis a reader sees before any event or log body."""
    if run.status == "succeeded" and not run.error_class:
        return None
    if not run.error_class and run.status not in {"failed", "interrupted"}:
        return None
    output = run.output if isinstance(run.output, dict) else {}
    attempts = [a for a in output.get("attempts") or [] if isinstance(a, dict)]
    last = attempts[-1] if attempts else {}
    tail, last_command = escalation._read_log(str(run.log_path or ""))
    lines: list[str] = _split_error_text(run.error_detail)
    if last:
        lines.extend(_split_error_text(last.get("detail")))
        lines.extend(_split_error_text(last.get("error")))
    lines.extend(tail)
    bounded: list[str] = []
    for line in lines:
        text = escalation.clean_line(line, _RUN_ERROR_LINE_LIMIT)
        if text and text not in bounded:
            bounded.append(text)
    return {
        "run_id": run.id,
        "item_id": run.item_id,
        "stage": run.stage.value,
        "status": run.status,
        "failure_class": run.error_class
        or str(last.get("error_class") or "")
        or run.status,
        "last_error_lines": bounded[-_RUN_ERROR_LINES:],
        "last_command": last_command,
        "exit_code": _run_exit_code(run, attempts),
        "log_path": run.log_path,
        "recent_events": [
            {"type": event["type"], "at": event["at"]}
            for event in events[-_RUN_RECENT_EVENTS:]
        ],
    }


def _run_view(run: Any) -> dict[str, Any]:
    """The run record with any large inline output replaced by its log path."""
    view = run.to_dict()
    output = view.get("output")
    if not output:
        return view
    try:
        size = len(json.dumps(output, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        size = 0
    if size <= _RUN_OUTPUT_INLINE_LIMIT:
        return view
    attempts = output.get("attempts") if isinstance(output, dict) else None
    view["output"] = {
        "truncated": True,
        "original_chars": size,
        "attempt_count": len(attempts) if isinstance(attempts, list) else 0,
        "log_path": run.log_path,
    }
    return view


def _run_log_sources(run: Any) -> list[dict[str, Any]]:
    """Candidate log artifacts under a run's receipt dir, present or not.

    A booted stage (perf, verification) persists the live launch+serve stream into
    ``legs/<label>/run.log`` -- the file its watchdog reads -- while the stage
    run's own ``run.log`` stays empty. Listing both lets the viewer open the boot
    log instead of an empty transcript; absent files are listed too, so the screen
    can say which source is missing rather than show a blank pane.
    """
    raw = str(run.log_path or "").strip()
    if not raw:
        return []
    log_path = Path(raw)
    root = log_path.parent
    sources: list[dict[str, Any]] = []

    def add(key: str, label: str, kind: str, path: Path | None) -> None:
        text = str(path) if path is not None else ""
        if text and any(entry["path"] == text for entry in sources):
            return
        if any(entry["key"] == key for entry in sources):
            return
        try:
            size = path.stat().st_size if path is not None and path.is_file() else 0
        except OSError:
            size = 0
        sources.append(
            {
                "key": key,
                "label": label,
                "kind": kind,
                "path": text,
                "present": size > 0,
                "size": size,
            }
        )

    transcript = root / "run.log" if log_path.name == "receipt.json" else log_path
    add("transcript", "stage transcript", "transcript", transcript)
    leg_root = root / "legs"
    legs = (
        sorted(entry for entry in leg_root.glob("*") if entry.is_dir())
        if leg_root.is_dir()
        else []
    )
    for leg in legs:
        add(f"boot:{leg.name}", f"boot log {leg.name}", "boot", leg / "run.log")
        for extra in sorted(leg.glob("serve-live-*.log")):
            rank = extra.stem.removeprefix("serve-live-")
            add(f"serve:{leg.name}:{rank}", f"serve log {leg.name} {rank}", "serve", extra)
        add(
            f"launch:{leg.name}",
            f"launch {leg.name}",
            "launch",
            leg / "remote-stage" / "launch.log",
        )
        # The verdict log is written at boot end under the task id, so before that
        # only the kind is known; list it absent rather than hide the source.
        watchdog = next(iter(sorted(leg.glob("watchdog-*.log"))), None)
        add(f"watchdog:{leg.name}", f"watchdog {leg.name}", "watchdog", watchdog)
    if not legs:
        add("boot", "boot log", "boot", root / "run.log")
        for extra in sorted(root.glob("serve-live-*.log")):
            rank = extra.stem.removeprefix("serve-live-")
            add(f"serve:{rank}", f"serve log {rank}", "serve", extra)
        add("launch", "launch log", "launch", root / "remote-stage" / "launch.log")
        watchdog = next(iter(sorted(root.glob("watchdog-*.log"))), None)
        add("watchdog", "watchdog log", "watchdog", watchdog)
    return sources


def _run_nodes(db: Any, run: Any) -> str:
    """Active lease nodes for the run's item, for the viewer's waiting line."""
    ids: list[str] = []
    for lease in db.list_active_leases():
        if lease.item_id == run.item_id:
            ids.extend(lease.node_ids)
    return ", ".join(dict.fromkeys(ids))


def _receipt_files(root: Path) -> dict[str, Path]:
    """Resolved regular files under ``root``, keyed by their on-disk relative path.

    Values are the result of ``resolve()``: a symlinked entry can still point
    outside ``root``, so a caller re-checks containment before serving it.
    """
    entries: dict[str, Path] = {}
    if not root.is_dir():
        return entries
    for path in sorted(root.rglob("*")):
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.is_file():
            entries[path.relative_to(root).as_posix()] = resolved
    return entries


def _live_pr_views(urls: list[str]) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """Fetch live PR states in a bounded pool: (views, checked_at, errors).

    A successful view is cached for a minute, so a reload costs no gh calls.
    The whole pool waits at most the budget; URLs still pending then are left
    out (and report their staleness) rather than blocking the page.
    """
    try:
        budget = float(os.environ.get("AUTOFACTORY_PR_SYNC_BUDGET", _PR_SYNC_BUDGET))
        ttl = float(os.environ.get("AUTOFACTORY_PR_SYNC_TTL", _PR_SYNC_TTL))
        workers = int(os.environ.get("AUTOFACTORY_PR_SYNC_WORKERS", _PR_SYNC_WORKERS))
    except ValueError:
        budget, ttl, workers = _PR_SYNC_BUDGET, _PR_SYNC_TTL, _PR_SYNC_WORKERS
    now = time.monotonic()
    views: dict[str, dict[str, Any]] = {}
    checked: dict[str, str] = {}
    errors: dict[str, str] = {}
    pending: list[str] = []
    for url in urls:
        cached = _PR_VIEW_CACHE.get(url)
        if cached is not None and now - cached[0] < ttl:
            views[url], checked[url] = cached[2], cached[1]
        else:
            pending.append(url)
    if not pending:
        return views, checked, errors
    pool = ThreadPoolExecutor(max_workers=max(1, min(workers, len(pending))))
    futures = {pool.submit(_gh_pr_view, url): url for url in pending}
    done, _pending = wait(futures, timeout=max(0.1, budget))
    # Timed-out calls keep running on their own 8 s subprocess bound; the page
    # never waits for them.
    pool.shutdown(wait=False, cancel_futures=True)
    for future in done:
        url = futures[future]
        try:
            view = future.result()
        except Exception as exc:  # network, gh auth, rate limit
            errors[url] = str(exc) or "gh pr view failed"
            continue
        stamp = utc_now_iso()
        views[url] = view
        checked[url] = stamp
        _PR_VIEW_CACHE[url] = (time.monotonic(), stamp, view)
    return views, checked, errors


def _gh_pr_view(url: str) -> dict[str, Any]:
    gh = os.environ.get("AUTOFACTORY_GH_BIN", "gh")
    proc = subprocess.run(
        [gh, "pr", "view", url, "--json", "number,state,title,mergedAt,closedAt,url"],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[:200] or f"gh exited {proc.returncode}")
    return json.loads(proc.stdout)


def _flag(raw: Any) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class APIResponse:
    status: int
    body: Any
    content_type: str = "application/json; charset=utf-8"

    def encode(self) -> bytes:
        if isinstance(self.body, bytes):
            return self.body
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        # Preserve insertion order: the daily report builds ``mission`` first
        # and the HTTP representation must keep that lead.
        return (json.dumps(self.body, indent=2) + "\n").encode("utf-8")


class FactoryAPI:
    """Stateless HTTP router translating REST calls into transactional DB/scheduler/lease actions."""

    def __init__(
        self,
        db: FactoryDB,
        *,
        lease_manager: LeaseManager | None = None,
        scheduler: FactoryScheduler | None = None,
        fleet_prober: Callable[[], Any] | None = None,
        discovery_trigger: Callable[[str], Any] | None = None,
        review_trigger: Callable[[str, str, str], Any] | None = None,
        repo_dir: Path | None = None,
        log_path: Path | None = None,
        health_provider: Callable[..., dict[str, Any]] | None = None,
        state_dir: Path | None = None,
        schedules_dir: Path | None = None,
        stage_policies: StagePolicyStore | None = None,
        time_zone: str = "America/Detroit",
        budget_store: budgets.BudgetStore | None = None,
        roles_store: roles.RolesStore | None = None,
        budgets_configured: bool = False,
        factory_config: Any = None,
        gc_runner: Callable[[bool], dict[str, Any]] | None = None,
        gap_cutover: Callable[[str], dict[str, Any]] | None = None,
        watch_runner: Callable[..., Any] | None = None,
        watch_escalator: Callable[[Any], dict[str, Any]] | None = None,
        retirement_provider: Callable[[], dict[str, Any]] | None = None,
        transport: Any | None = None,
    ) -> None:
        self.db = db
        self.leases = lease_manager
        self.scheduler = scheduler
        self._fleet_prober = fleet_prober
        self._discovery_trigger = discovery_trigger
        self._review_trigger = review_trigger
        self._health_provider = health_provider
        # Tick-refreshed board snapshot: GET /api/graph and the unscoped
        # GET /api/gates serve one published dict; only the scheduler tick (or
        # a cold cache) rebuilds it, never a request on TTL expiry.
        self._board_lock = threading.Lock()
        self._board_snap: dict[str, Any] | None = None
        self._gc_runner = gc_runner
        self._gap_cutover = gap_cutover
        self._watch_runner = watch_runner
        self._watch_escalator = watch_escalator
        self._retirement_provider = retirement_provider
        self._factory_config = factory_config
        self.transport = transport
        self.repo_dir = repo_dir
        self.log_path = log_path
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.schedules_dir = Path(schedules_dir) if schedules_dir is not None else None
        self.time_zone = str(time_zone or "America/Detroit")
        if budget_store is None:
            base = self.state_dir
            if base is None and str(db.db_path) != ":memory:":
                base = db.db_path.parent
            budget_store = budgets.BudgetStore(
                None if base is None else base / budgets.BUDGET_FILE_NAME,
                state_dir=base,
            )
        self.budget_store = budget_store
        if roles_store is None and self.state_dir is not None:
            roles_store = roles.RolesStore(
                self.state_dir / roles.ROLE_FILE_NAME
            )
        self.roles_store = roles_store
        self.stage_policies = stage_policies
        self.budgets_configured = bool(budgets_configured)
        if getattr(db, "item_budget_provider", None) is None:
            db.item_budget_provider = lambda track: self.budget_store.card_default(track)
        self.worktree = health.worktree_status(repo_dir)

    def _resolver_enabled(self) -> bool:
        """The live resolver kill switch; on when this process has no policy store."""
        store = getattr(self.scheduler, "autonomy", None) if self.scheduler is not None else None
        if store is None:
            return True
        try:
            return bool(store.resolver())
        except Exception:  # noqa: BLE001 - a broken switch must refuse, as the sweep does
            return False

    def _track_policies_now(self) -> TrackPolicies:
        """The live pair: the store when this process has one, else the scheduler."""
        if self.stage_policies is not None:
            return self.stage_policies.policies()
        if self.scheduler is not None:
            return self.scheduler.track_policies()
        return TrackPolicies()

    def _discovery_track(self, method: str, data: dict[str, Any]) -> APIResponse:
        if method == "PUT":
            store = self.stage_policies
            if store is None:
                return APIResponse(409, {"error": "stage_policies_not_configured"})
            stage = str(data.get("stage") or "").strip()
            if stage == "scout":
                raise ValueError(
                    "the scout is a scheduled task; POST /api/scheduled-tasks/update "
                    "with name 'discovery'"
                )
            if stage not in STAGES:
                raise ValueError(
                    f"unknown stage {stage!r}; expected {' or '.join(STAGES)}"
                )
            policy = data.get("policy")
            if not isinstance(policy, dict):
                raise ValueError("body must carry a 'policy' object")
            store.write({stage: policy}, actor=str(data.get("actor") or "operator"))
        return APIResponse(200, self.discovery_track())

    def discovery_track(self) -> dict[str, Any]:
        """The three discovery stages: the scout row, both intake policies and state."""
        policies = self._track_policies_now()
        document = policy_document(policies)
        stage_state = {row["stage"]: row for row in self.db.list_stage_state()}
        counts: dict[str, int] = {}
        for row in self.db.item_rollup():
            counts[row["stage"]] = counts.get(row["stage"], 0) + int(row["n"])
        refusals = self.db.list_discovery_refusals()
        scout = self.db.get_scheduled_task("discovery")
        stages: list[dict[str, Any]] = [
            {
                "stage": "scout",
                "driver": "scheduled",
                "enabled": bool(scout.enabled) if scout is not None else False,
                "interval_s": int(scout.interval_s) if scout is not None else 0,
                "at_hour": str(scout.at_hour) if scout is not None else "",
                "next_run_at": float(scout.next_run_at) if scout is not None else 0.0,
                "last_started_at": str(scout.last_started_at) if scout is not None else "",
                "last_finished_at": str(scout.last_finished_at) if scout is not None else "",
                "last_outcome": str(scout.last_outcome) if scout is not None else "",
                "last_detail": str(scout.last_detail) if scout is not None else "",
                "depth": 0,
            }
        ]
        for stage in (Stage.INTAKE_NEW, Stage.INTAKE_REPIN):
            row = stage_state.get(stage.value) or {}
            stages.append(
                {
                    "stage": stage.value,
                    "driver": "tick",
                    **document[stage.value],
                    "last_started_at": str(row.get("last_started_at") or ""),
                    "last_finished_at": str(row.get("last_finished_at") or ""),
                    "last_outcome": str(row.get("last_outcome") or ""),
                    "last_detail": str(row.get("last_detail") or ""),
                    "depth": counts.get(stage.value, 0),
                    "screened_out": len(refusals) if stage is Stage.INTAKE_NEW else 0,
                }
            )
        store = self.stage_policies
        return {
            "file": str(store.path) if store is not None and store.path else "",
            "file_error": (store.file_error() if store is not None else "") or "",
            "stages": stages,
            "screened_out": len(refusals),
            "refused": refusals[:10],
        }

    def _limits_payload(self, report: dict[str, Any] | None = None) -> dict[str, Any]:
        """The caps report plus the discovery stages the same screen shows read-only.

        The discovery ceilings live in the stage-policies document, so the caps
        screen renders them from the discovery payload and edits them there.
        """
        payload = dict(report if report is not None else self.scheduler.limits_report())
        payload["discovery"] = self.discovery_track()
        return payload

    def _discovery_sources_path(self) -> Path:
        state_dir = self.state_dir or self.db.db_path.parent
        return state_dir / discovery_sources.DISCOVERY_SOURCES_FILE_NAME

    def _deploy_fence(self) -> Any:
        """The pending deploy marker, from the scheduler's shared reader when hosted."""
        if self.scheduler is not None:
            return self.scheduler.deploy_fence()
        from autofactory.deploy import DEPLOY_PENDING_FILE_NAME, read_deploy_pending

        state_dir = self.state_dir or self.db.db_path.parent
        return read_deploy_pending(Path(state_dir) / DEPLOY_PENDING_FILE_NAME)

    def _update_pending(self) -> Any:
        """Is the deployed revision behind origin/main? The cached read; no network."""
        from autofactory.deploy import update_pending

        state_dir = self.state_dir or self.db.db_path.parent
        repo_dir = Path(self.repo_dir) if self.repo_dir is not None else None
        return update_pending(Path(state_dir), repo_dir, refresh=False)

    def _lane_names(self) -> set[str]:
        names = set(self.db.list_lanes())
        if self.repo_dir is not None:
            recipes = self.repo_dir / "recipes"
            if recipes.is_dir():
                names.update(p.name for p in recipes.iterdir() if p.is_dir())
        names.update(it.target_lane for it in self.db.list_items() if it.target_lane)
        return names

    def _scaffold_lane(self, name: str) -> None:
        """Create ``recipes/<lane>/README.md`` so the lane is real and git-trackable; never overwrite."""
        if self.repo_dir is None:
            return
        recipes = os.path.join(str(self.repo_dir), "recipes")
        # Normalize before the containment check, so a name that escapes
        # recipes/ (already refused by validate_lane_name) cannot be opened.
        lane_dir = os.path.normpath(os.path.join(recipes, name))
        if not lane_dir.startswith(recipes + os.sep):
            raise ValueError(f"invalid lane directory: {name!r}")
        readme = os.path.join(lane_dir, "README.md")
        try:
            Path(lane_dir).mkdir(parents=True, exist_ok=True)
            with open(readme, "x", encoding="utf-8") as fh:
                fh.write(f"# {name} lane\n\n**No arm ships yet.** Arms land here as they ship.\n")
        except FileExistsError as exc:
            raise ConflictError(f"lane README already exists: {readme}") from exc
        except OSError as exc:
            raise ValueError(f"cannot scaffold lane at {lane_dir}: {exc}") from exc

    def retirement_document(self) -> dict[str, Any]:
        """The ranked lanes and arms, from ``tools/retire-select.py --json``.

        The page, the CLI and the conservation gate quote one tool, so the
        endpoint invokes it instead of re-deriving a score. Tests inject a
        document through ``retirement_provider``.
        """
        if self._retirement_provider is not None:
            return self._retirement_provider()
        root = (
            Path(self.repo_dir)
            if self.repo_dir is not None
            else Path(__file__).resolve().parents[2]
        )
        return load_retirement_document(root)

    def _retirement_card_sync(self, *, batch_id: str = "") -> dict[str, Any] | None:
        """Keep the selected batch's durable retirement card in step.

        The selection is already committed; a ranking or card failure is recorded
        and left for the ``retirement-sweep`` scheduled task instead of failing
        the operator's click.
        """
        try:
            return ensure_batch_card(
                self.db,
                repo_dir=Path(self.repo_dir) if self.repo_dir is not None else None,
                document_provider=self.retirement_document,
                batch_id=batch_id or None,
                actor="retirement-select",
            )
        except Exception as exc:  # noqa: BLE001 - the recorded choice stands; sweep retries
            logging.getLogger(__name__).warning("retirement card sync failed: %s", exc)
            current = self.db.retirement_batch()
            entity = batch_id or (
                str(current[0]["batch_id"]) if current else "selection"
            )
            try:
                self.db.append_event(
                    "retirement_batch",
                    entity,
                    "retirement.card_deferred",
                    actor="retirement-select",
                    payload={"error": f"{type(exc).__name__}: {exc}"[:300]},
                )
            except Exception:  # noqa: BLE001 - audit best effort
                pass
            return None

    def _retirement_rows(self, document: dict[str, Any]) -> dict[str, Any]:
        """The ranked document merged with the operator's holds and selections."""
        choices = {
            (str(row["target_kind"]), str(row["target"])): row
            for row in self.db.list_retirement_choices()
        }

        def state(kind: str, target: str) -> dict[str, Any]:
            row = choices.get((kind, target)) or {}
            return {
                "hold": bool(row.get("hold")),
                "selected": bool(row.get("selected_at")),
                "batch_id": str(row.get("batch_id") or ""),
            }

        lanes = []
        for row in document.get("lanes") or []:
            lane = str(row.get("lane") or "")
            lanes.append(
                {
                    "lane": lane,
                    "arms": int(row.get("arms") or 0),
                    "scored": int(row.get("scored") or 0),
                    "score": float(row.get("score") or 0.0),
                    "retires": [str(path) for path in row.get("retires") or ()],
                    "skipped": [str(path) for path in row.get("skipped") or ()],
                    "reclaimable_gb": float(row.get("reclaimable_gb") or 0.0),
                    "whole": bool(row.get("whole")),
                    "partial": bool(row.get("partial")),
                    **state("lane", lane),
                }
            )
        arms = []
        ranked: set[str] = set()
        for row in document.get("arms") or []:
            path = str(row.get("path") or "")
            if not path:
                continue
            ranked.add(path)
            arms.append(
                {
                    "path": path,
                    "lane": str(row.get("lane") or ""),
                    "score": float(row.get("score") or 0.0),
                    "model_gb": float(row.get("model_gb") or 0.0),
                    "family": str(row.get("family") or ""),
                    # The newest recorded observation the ranking tool scored.
                    "last_receipt": str(row.get("evidence_at") or ""),
                    "verdict": str(row.get("verdict") or ""),
                    **state("arm", path),
                }
            )
        # A held arm is a veto, so the tool drops it from the ranked list; its
        # store row is the only trace, and the page shows it until released.
        for (kind, target), row in sorted(choices.items()):
            if kind != "arm" or target in ranked or not row.get("hold"):
                continue
            parts = target.split("/")
            arms.append(
                {
                    "path": target,
                    "lane": parts[1] if len(parts) > 2 else "",
                    "score": None,
                    "model_gb": None,
                    "family": "",
                    "last_receipt": "",
                    "verdict": "held",
                    **state("arm", target),
                }
            )
        return {
            "lanes": lanes,
            "arms": arms,
            "now": str(document.get("now") or ""),
            "digest": str(document.get("digest") or ""),
        }

    def _lease_origin(
        self,
        data: dict[str, Any],
        headers: dict[str, str] | None,
        *,
        holder: str,
        node_ids: list[str],
    ) -> str:
        """Operator priority needs a minted token; the transport never grants it.

        Any same-user process can post to the loopback API, so a claimed
        ``origin: operator`` without a valid one-time token becomes an agent
        hold, with an audited refusal saying why.
        """
        claimed = str(data.get("origin") or "").strip()
        token = _header(headers, OPERATOR_HEADER)
        _, refusal = self.db.consume_operator_token(token)
        if refusal == "ok":
            return ORIGIN_OPERATOR
        if claimed == ORIGIN_OPERATOR or token:
            self.db.append_event(
                "lease",
                ",".join(node_ids) or holder or "unassigned",
                LEASE_ORIGIN_REFUSAL,
                actor=str(data.get("actor") or "unknown"),
                payload={
                    "claimed_origin": claimed,
                    "token_state": refusal,
                    "holder": holder,
                    "node_ids": node_ids,
                },
            )
        return ORIGIN_AGENT

    def _recipe_spec(self, name: str, cluster: str = "") -> dict[str, Any]:
        """The stored workload record for one listed recipe, resolved now.

        The listing is re-run at submit, so a recipe that vanished from
        sparkrun's catalog between the page load and the write is refused, and
        the file's sha256 is computed from the tree this daemon serves.
        """
        clean = name.strip()
        try:
            entries = fenceworkload.sparkrun_catalog(self.repo_dir, refresh=True)
        except fenceworkload.CatalogError as exc:
            raise ValueError(f"catalog-unavailable: {exc}") from exc
        entry = next((item for item in entries if item.name == clean), None)
        if entry is None:
            raise ValueError(f"recipe-not-listed: sparkrun no longer lists {clean}")
        try:
            revision = fenceworkload.recipe_sha256(self.repo_dir, entry.path)
        except fenceworkload.RecipeGate as exc:
            raise ValueError(f"recipe-not-in-tree: {exc.detail}") from exc
        return {
            "kind": "sparkrun",
            "name": entry.name,
            "recipe": entry.path,
            "recipe_revision": revision,
            "cluster": cluster.strip(),
        }

    def _fence_row(self, lease: Any, gaps: list[Any]) -> dict[str, Any]:
        """One fence with the derived facts the board and the menu render."""
        row = lease.to_dict()
        row["recipe_status"] = fenceworkload.recipe_status_view(
            self.repo_dir, lease.workload_spec
        )
        row["removal_needs_confirmation"] = fence_removal_needs_confirmation(lease, gaps)
        return row

    def _retire_item(self, item: Any, *, actor: str, reason: str) -> Any:
        """Retire one card, disarming an armed merge job before the row moves."""
        if item.kind is ItemKind.MERGE_PR:
            # An armed merge is GitHub-owned; retiring the job must
            # stop that arm, best-effort, before the row goes away.
            from autofactory.pipeline import merge as merge_stage

            note = merge_stage.retire_armed_item(
                self.db,
                item,
                repo_dir=self.repo_dir,
                actor=actor,
            )
            if note:
                self.db.append_event(
                    "item",
                    item.id,
                    "merge.auto_disabled",
                    actor=actor,
                    payload={"note": note[:500]},
                )
            item = self.db.get_item(item.id) or item
        retired = self.db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=item.version,
            actor=actor,
            reason=reason,
            allow_pending_gates=True,
        )
        if resolver.is_case(retired):
            resolver.release_merge_jobs_for_case(
                self.db, retired, actor=actor, reason=reason
            )
        return retired

    def _stop_item_boots(
        self, item: Any, *, actor: str, why: str
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Stop recorded boots on non-fence leases tied to one item; release only when clean."""
        leases = [
            lease.to_dict()
            for lease in self.db.list_leases(include_released=False)
            if lease.purpose is not LeasePurpose.FENCE
        ]
        matched: dict[str, tuple[dict[str, Any], str]] = {}
        for run in self.db.list_stage_runs(item_id=item.id):
            lease = run_lease(leases, run.id)
            if lease is not None:
                matched.setdefault(str(lease["id"]), (lease, run.id))
        for lease in leases:
            if str(lease.get("item_id") or "") == item.id:
                meta = (
                    lease.get("launch_meta")
                    if isinstance(lease.get("launch_meta"), dict)
                    else {}
                )
                matched.setdefault(
                    str(lease["id"]),
                    (lease, str(meta.get("run_id") or item.id)),
                )
        teardowns: list[dict[str, Any]] = []
        warnings: list[str] = []
        for lease, run_id in matched.values():
            meta = (
                lease.get("launch_meta")
                if isinstance(lease.get("launch_meta"), dict)
                else {}
            )
            if not meta:
                warnings.append(
                    f"lease {lease.get('id')} has no recorded sparkrun boot; "
                    "left held for release from the Fleet page"
                )
                continue
            teardown = stop_run_boot(
                self.db,
                lease,
                transport=self.transport,
                actor=actor,
                why=why,
                run_id=run_id,
            )
            if not teardown:
                continue
            teardowns.append(teardown)
            if not teardown.get("clean"):
                warnings.append(
                    f"boot not stopped for lease {teardown.get('lease_id') or lease.get('id')}: "
                    f"{teardown.get('detail') or 'stop could not be verified'}; "
                    "lease left to the orphan-lease repair"
                )
        return teardowns, warnings

    def _axe_item(self, item: Any, *, actor: str, reason: str) -> APIResponse:
        clean = str(reason or "").strip()
        if not clean:
            raise ValueError("a reason is required to axe or retire an item")
        if len(clean) > 500:
            raise ValueError("the axe reason must be at most 500 characters")
        if item.stage is Stage.RETIRED or item.status is ItemStatus.RETIRED:
            raise ConflictError(f"item {item.id!r} is already retired")
        if intake.is_discovery_hold(item):
            updated = intake.decline(self.db, item, reason=clean, actor=actor)
            discovery_declined = True
        else:
            updated = self._retire_item(item, actor=actor, reason=clean)
            discovery_declined = False
        teardowns, warnings = self._stop_item_boots(
            item, actor=actor, why="operator axe"
        )
        warning = "; ".join(warnings)
        payload = {
            "target_type": "item",
            "target_id": item.id,
            "verb": "retire",
            "reason": clean,
            "teardown": teardowns,
            "warning": warning,
            "discovery_declined": discovery_declined,
        }
        self.db.append_event("item", item.id, "item.axe", actor=actor, payload=payload)
        return APIResponse(
            200,
            {
                "item": updated.to_dict(),
                "verb": "retire",
                "discovery_declined": discovery_declined,
                "teardown": teardowns,
                "warning": warning,
            },
        )

    def handle(
        self,
        method: str,
        raw_path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> APIResponse:
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)
        data = body or {}

        try:
            response = self._dispatch(method.upper(), path, qs, data, headers)
        except NotFoundError as exc:
            return APIResponse(404, {"error": "not_found", "detail": str(exc)})
        except (ConflictError, CycleError, LeasePolicyError) as exc:
            return APIResponse(409, {"error": type(exc).__name__, "detail": str(exc)})
        except SchedulerNotReadyError as exc:
            return APIResponse(409, {"error": "scheduler_not_ready", "detail": str(exc)})
        except GateViolationError as exc:
            payload: dict[str, Any] = {"error": type(exc).__name__, "detail": str(exc)}
            if getattr(exc, "blocked", None):
                payload["blocked"] = exc.blocked
            return APIResponse(400, payload)
        except (InvalidTransitionError, ValueError, KeyError, TypeError) as exc:
            return APIResponse(400, {"error": "bad_request", "detail": str(exc)})
        except Exception as exc:
            logging.getLogger(__name__).exception("unhandled API error: %s %s", method, path)
            return APIResponse(500, {"error": "internal_error", "detail": f"{type(exc).__name__}: {exc}"})

        if method.upper() not in {"GET", "HEAD", "OPTIONS"} and response.status < 400:
            # Writes are rare; rebuild the published snapshot before replying so
            # the redirect's board read sees the decision without a request-thread
            # rebuild. GETs stay plain dict reads.
            try:
                self.refresh_board_snapshot()
            except Exception:  # noqa: BLE001 - a derived cache must never fail a committed write
                logging.getLogger(__name__).exception(
                    "board snapshot refresh failed after %s %s", method, path
                )
                self.invalidate_board_snapshot()
        return response

    def _gate_payload(
        self,
        gate: Any,
        *,
        totals: dict[str, Any] | None = None,
        queue_provider: Any = None,
    ) -> dict[str, Any]:
        """One gate with its class, tier/state, agent history and item estimates.

        ``queue_provider`` lets a list caller share one ``queue_waits`` sweep:
        every gate still needed its own pass over all items to find one card's
        queue position.
        """
        payload = gate.to_dict()
        classification = gates.classify_gate(gate)
        details = gate.details if isinstance(gate.details, dict) else {}
        handling = details.get("agent_handling")
        handling = handling if isinstance(handling, dict) else {}
        payload["class"] = classification
        payload["tier"] = gates.gate_tier(gate)
        payload["state"] = gates.gate_state(gate)
        payload["support_item_id"] = str(handling.get("support_item_id") or "")
        payload["waiting_reason"] = str(handling.get("waiting_reason") or "")
        support_item = (
            self.db.get_item(payload["support_item_id"])
            if payload["support_item_id"]
            else gates.support_item_for_gate(self.db, gate)
        )
        payload["support_item"] = (
            {
                "id": support_item.id,
                "title": support_item.title,
                "stage": support_item.stage.value,
                "status": support_item.status.value,
                "updated_at": support_item.updated_at,
                "retry_count": support_item.retry_count,
                "next_retry_at": support_item.next_retry_at,
                "last_error_sig": support_item.last_error_sig,
                "queue_position": None,
                "queue_binding": "",
                "queue_gate": None,
                "active_run": any(
                    str(run.status) == "running" or not run.finished_at
                    for run in self.db.list_stage_runs(item_id=support_item.id)
                )
                if support_item is not None
                else False,
            }
            if support_item is not None
            else None
        )
        if support_item is not None and support_item.status is ItemStatus.QUEUED:
            # The card says "held by the support cap" only when that is the
            # binding reason; a stale holder still shows where it sits.
            from autofactory.health import queue_waits

            waits = queue_provider() if queue_provider is not None else queue_waits(self.db)
            position = 0
            for index, wait in enumerate(waits, start=1):
                if wait.track != "support":
                    continue
                position += 1
                if wait.item_id != support_item.id:
                    continue
                payload["support_item"]["queue_position"] = position
                payload["support_item"]["queue_binding"] = (
                    "support cap"
                    if wait.reason.startswith(("waiting_behind:", "waiting_for_free_slot"))
                    else wait.reason
                )
                if wait.reason.startswith("unresolved_gate:"):
                    try:
                        blocking = self.db.get_gate(wait.reason.split(":", 1)[1])
                        blocking_item = self.db.get_item(blocking.item_id)
                        payload["support_item"]["queue_gate"] = {
                            "id": blocking.id,
                            "gate_type": blocking.gate_type.value,
                            "support_class": gates.classify_gate(blocking),
                            "stage": blocking_item.stage.value if blocking_item else "",
                        }
                    except (KeyError, NotFoundError, AttributeError):
                        pass
                break
        payload["last_agent_update"] = gates.last_agent_update(details)
        payload["escalation"] = details.get("escalation")
        # Why the autonomy pass left this gate for the operator (empty when it
        # was never considered); the card states it instead of the raw event.
        skipped = self.db.list_recent_events(
            entity_type="gate",
            entity_id=gate.id,
            event_type="gate.auto_resolve_skipped",
            limit=1,
        )
        payload["auto_resolve_skipped"] = (
            str(skipped[-1].payload.get("reason") or "") if skipped else ""
        )
        payload["actions"] = (
            gates.technical_actions(gate.id)
            if gates.is_tier3_technical(gate)
            else []
        )
        age_s = 0
        try:
            requested = datetime.fromisoformat(
                str(gate.requested_at or "").replace("Z", "+00:00")
            )
            age_s = max(0, int(time.time() - requested.timestamp()))
        except (TypeError, ValueError):
            pass
        payload["age_s"] = age_s
        # Whether a reject retires the item, so the inbox can name the consequence.
        payload["reject_retires_item"] = gate.status in (
            GateStatus.PENDING,
            GateStatus.DEFERRED,
        ) and not gates.other_blockers(self.db, gate)
        prior = [
            other
            for other in self.db.list_gates(item_id=gate.item_id, gate_type=gate.gate_type)
            if other.id != gate.id
            and other.status in (GateStatus.APPROVED, GateStatus.REJECTED)
            and gates.classify_gate(other) == "technical"
        ]
        payload["tier_history"] = [
            {
                "id": other.id,
                "tier": gates.gate_tier(other),
                "status": other.status.value,
                "resolved_at": other.resolved_at,
                "resolved_by": other.resolved_by,
            }
            for other in prior
        ]
        item = self.db.get_item(gate.item_id)
        if item is not None:
            spec = item.spec if isinstance(item.spec, dict) else {}
            hf = (
                item.fit.get("hf_checkpoint")
                if isinstance(item.fit.get("hf_checkpoint"), dict)
                else {}
            )
            payload["item"] = {
                "id": item.id,
                "title": item.title,
                "kind": item.kind.value,
                "track": item.track.value,
                "stage": item.stage.value,
                "model_repo": item.model_repo,
                "model_revision": item.model_revision,
                "license_status": item.license_status.value,
                "license_name": str(hf.get("license_name") or spec.get("license") or ""),
                "source_urls": list(http_urls(spec.get("source_urls"))),
            }
            row_totals = totals if totals is not None else estimates.item_totals(self.db, item)
            payload["estimate_h"] = row_totals["estimate_h"]
            payload["recorded_h"] = row_totals["recorded_h"]
            payload["recorded_usd"] = row_totals["recorded_usd"]
            payload["budget_usd"] = row_totals.get("budget_usd", 0.0)
            payload["remaining_budget_usd"] = row_totals["remaining_budget_usd"]
            receipts = self.db.list_receipts(item_id=item.id)
            payload["latest_receipt"] = receipts[-1].to_dict() if receipts else None
        else:
            payload["estimate_h"] = 0.0
            payload["recorded_h"] = 0.0
            payload["recorded_usd"] = 0.0
            payload["budget_usd"] = 0.0
            payload["remaining_budget_usd"] = 0.0
            payload["latest_receipt"] = None
        return payload

    def _filter_gates(
        self,
        rows: list[Any],
        *,
        class_filter: str | None,
        active: bool,
        include_resolved: bool,
        cache: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        totals_by_item: dict[str, dict[str, Any]] = {}
        # The retired/dead-support probes only ask whether a row exists, so one
        # batched read serves every gate instead of a lookup per gate.
        wanted: set[str] = set()
        for gate in rows:
            if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED):
                wanted.add(gate.item_id)
                holder_id = gates.support_item_id(gate)
                if holder_id:
                    wanted.add(holder_id)
        items = self.db.get_items_by_id(wanted)

        def dead(gate: Any) -> bool:
            """A pending gate whose item or support holder is already retired."""
            if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
                return False
            item = items.get(gate.item_id)
            # Fail-safe: a gate left pending on a retired item is dead weight,
            # never a live decision the inbox should render.
            if item is not None and (
                item.stage is Stage.RETIRED or item.status is ItemStatus.RETIRED
            ):
                return True
            holder_id = gates.support_item_id(gate)
            if not holder_id:
                return False
            holder = items.get(holder_id)
            # Fail-safe for a legacy race the retirement sweep missed.
            return holder is None or (
                holder.stage is Stage.RETIRED or holder.status is ItemStatus.RETIRED
            )

        dead_ids = {gate.id for gate in rows if dead(gate)}
        # The totals cache is seeded by the first payload of an item and carries
        # no budget_usd, so every later gate for that item reports 0.0. Filters
        # run before payloads now, so remember which row seeded the cache.
        first_row: dict[str, str] = {}
        for gate in rows:
            if gate.id not in dead_ids:
                first_row.setdefault(gate.item_id, gate.id)
        queue: list[Any] | None = None

        def shared_queue() -> list[Any]:
            nonlocal queue
            if queue is None:
                from autofactory.health import queue_waits

                queue = queue_waits(self.db)
            return queue

        for gate in rows:
            # Status and class filters need nothing from the payload, so apply
            # them first: the active view builds payloads for a handful of gates
            # instead of every resolved row in the table.
            if not include_resolved and gate.status in (
                GateStatus.APPROVED,
                GateStatus.REJECTED,
            ):
                continue
            if active and gate.status in (GateStatus.APPROVED, GateStatus.REJECTED):
                continue
            if class_filter is not None and gates.classify_gate(gate) != class_filter:
                continue
            if gate.id in dead_ids:
                continue
            cached_payload = None if cache is None else cache.get(gate.id)
            if cached_payload is not None:
                payload = copy.deepcopy(cached_payload)
            else:
                totals = totals_by_item.get(gate.item_id)
                if totals is None and first_row.get(gate.item_id) != gate.id:
                    item = items.get(gate.item_id) or self.db.get_item(gate.item_id)
                    if item is not None:
                        totals = estimates.item_totals(self.db, item)
                        totals.pop("budget_usd", None)  # a reused cache never had one
                payload = self._gate_payload(
                    gate,
                    totals=totals,
                    queue_provider=shared_queue,
                )
            totals_by_item.setdefault(
                gate.item_id,
                {
                    "estimate_h": payload["estimate_h"],
                    "recorded_h": payload["recorded_h"],
                    "recorded_usd": payload["recorded_usd"],
                    "remaining_budget_usd": payload["remaining_budget_usd"],
                },
            )
            enriched.append(payload)
        return enriched

    def _delegate_other(self, gate_id: str, data: dict[str, Any]) -> APIResponse:
        """An operator instruction on any actionable gate; the factory owns it.

        Owner gate: unchanged. A gate that already has a support item gets the
        instruction appended to that item (never a twin). A technical gate with
        no support item gets exactly one delegated item carrying the
        instruction. A resolved gate refuses with the real reason.
        """
        gate = self.db.get_gate(gate_id)
        if gate is None:
            raise NotFoundError(f"gate not found: {gate_id!r}")
        if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
            raise ConflictError(f"gate {gate_id!r} is already resolved ({gate.status.value})")
        instruction = str(data.get("instruction") or "").strip()
        if not instruction:
            raise ValueError("instruction must be non-empty")
        if len(instruction) > 4000:
            raise ValueError("instruction must be at most 4000 characters")
        if self.scheduler is None or not self.scheduler.support_dispatch:
            raise ConflictError(
                "support dispatch is disabled; an owner instruction cannot be delegated"
            )
        actor = str(data.get("actor") or "operator")
        owner_class = gates.classify_gate(gate) == "owner"
        details = gate.details if isinstance(gate.details, dict) else {}
        handling = details.get("agent_handling")
        handling = dict(handling) if isinstance(handling, dict) else {}
        tier = gates.gate_tier(gate)
        now = utc_now_iso()
        support_id = str(handling.get("support_item_id") or "")
        support = self.db.get_item(support_id) if support_id else None
        note = f"Operator instruction: {instruction}"
        if support is not None:
            spec = dict(support.spec)
            delegation = dict(spec.get("delegation") or {})
            current = str(delegation.get("instruction") or "").strip()
            if not current.endswith(note):
                delegation["instruction"] = f"{current}\n\n{note}".strip()[:8000]
            delegation["updated_at"] = now
            spec["delegation"] = delegation
            updated_support = self.db.update_item(support.id, actor=actor, spec=spec)
            self.db.annotate_gate(
                gate_id,
                "agent_handling",
                {
                    **handling,
                    "state": "active",
                    "tier": tier,
                    "support_item_id": support.id,
                    "started_at": str(handling.get("started_at") or now),
                    "updated_at": now,
                    "waiting_reason": "",
                },
                actor=actor,
            )
            if gate.status is GateStatus.PENDING:
                resolved = self.db.resolve_gate(
                    gate_id,
                    GateStatus.DEFERRED,
                    actor=actor,
                    note=instruction[:300],
                    details={"operator_instruction": instruction},
                )
            else:
                resolved = self.db.annotate_gate(
                    gate_id, "operator_instruction", instruction, actor=actor
                )
            self.db.append_event(
                "gate",
                gate_id,
                "gate.instruction_appended",
                actor=actor,
                payload={
                    "support_item_id": support.id,
                    "instruction": instruction[:2000],
                    "class": "owner" if owner_class else "technical",
                },
            )
            source_item = self.db.get_item(gate.item_id)
            return APIResponse(
                200,
                {
                    "gate": self._gate_payload(resolved),
                    "item": source_item.to_dict() if source_item else None,
                    "support_item": updated_support.to_dict(),
                },
            )
        item = self.db.get_item(gate.item_id)
        if item is None:
            raise NotFoundError(f"gate item not found: {gate.item_id!r}")
        delegated = gates.create_delegated_item(
            self.db,
            item,
            gate,
            tier=tier,
            actor=actor,
            origin="owner_other" if owner_class else "technical_other",
            extra={"instruction": instruction},
        )
        try:
            resolved = self.db.resolve_gate(
                gate_id,
                GateStatus.DEFERRED,
                actor=actor,
                note=instruction[:300],
                next_item_status=(
                    ItemStatus.AWAITING_APPROVAL if owner_class else None
                ),
                details={
                    "operator_instruction": instruction,
                    "agent_handling": {
                        "state": "active",
                        "tier": tier,
                        "support_item_id": delegated.id,
                        "started_at": utc_now_iso(),
                        "waiting_reason": "",
                    },
                },
            )
        except Exception:
            try:
                self.db.transition_item(
                    delegated.id,
                    to_stage=Stage.RETIRED,
                    to_status=ItemStatus.RETIRED,
                    expected_status=ItemStatus.QUEUED,
                    actor=actor,
                    reason="owner instruction could not be attached to the gate",
                )
            except Exception:  # noqa: BLE001 - the original failure is what matters
                pass
            raise
        self.db.append_event(
            "gate",
            gate_id,
            "gate.delegated",
            actor=actor,
            payload={
                "support_item_id": delegated.id,
                "tier": tier,
                "origin": "owner_other" if owner_class else "technical_other",
                "instruction": instruction[:2000],
            },
        )
        updated_item = self.db.get_item(resolved.item_id)
        return APIResponse(
            200,
            {
                "gate": self._gate_payload(resolved),
                "item": updated_item.to_dict() if updated_item else None,
                "delegated_item": delegated.to_dict(),
            },
        )

    def _dispatch(
        self,
        method: str,
        path: str,
        qs: dict[str, list[str]],
        data: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> APIResponse:
        # ---- Status ----
        if method == "GET" and path == "/api/status":
            return APIResponse(200, self.get_status(fresh=_flag(qs.get("fresh", [""])[0])))

        if method == "GET" and path == "/api/health":
            return APIResponse(200, self.get_health(fresh=_flag(qs.get("fresh", [""])[0])))

        if method == "GET" and path == "/api/events/recent":
            try:
                limit = int(qs.get("limit", ["200"])[0])
            except (TypeError, ValueError):
                limit = 200
            events = self.db.list_recent_events(
                limit=limit,
                entity_type=qs.get("entity_type", [None])[0],
                entity_id=qs.get("entity_id", [None])[0],
                event_type=qs.get("event_type", [None])[0],
                search=qs.get("search", [None])[0],
            )
            return APIResponse(200, {"events": [event.to_dict() for event in events]})

        if method == "POST" and path == "/api/events/prune":
            from datetime import datetime, timedelta, timezone as _tz

            def _cutoff(days: float) -> str:
                return (
                    (datetime.now(_tz.utc) - timedelta(days=max(0.0, float(days))))
                    .isoformat()
                    .replace("+00:00", "Z")
                )

            progress_days = float(data.get("progress_days", 7.0))
            include_evidence = bool(data.get("include_evidence", False))
            keep_days = float(data.get("keep_days", 90.0))
            progress_before = self.db.event_id_cutoff(_cutoff(progress_days))
            evidence_before = self.db.event_id_cutoff(_cutoff(keep_days))
            result = self.db.prune_events(
                progress_before_id=progress_before,
                evidence_before_id=evidence_before,
                include_evidence=include_evidence,
                dry_run=bool(data.get("dry_run", False)),
                actor=str(data.get("actor", "operator")),
            )
            return APIResponse(200, result)

        if method == "GET" and path == "/api/shipped":
            shipped = self.db.list_shipped(within_days=7)
            return APIResponse(
                200, {"window_days": 7, "items": [it.to_dict() for it in shipped]}
            )

        # ---- Items / Queue ----
        if method == "GET" and path == "/api/item-titles":
            include_dismissed = _flag(qs.get("dismissed", ["0"])[0])
            ids = [i for i in (qs.get("ids", [None])[0] or "").split(",") if i]
            return APIResponse(
                200,
                {"titles": self.db.item_titles(ids, include_dismissed=include_dismissed)},
            )

        if method == "GET" and path == "/api/items":
            stage = qs.get("stage", [None])[0]
            status = qs.get("status", [None])[0]
            track = qs.get("track", [None])[0]
            include_dismissed = _flag(qs.get("dismissed", ["0"])[0])
            items = self.db.list_items(
                stage=stage, status=status, track=track, include_dismissed=include_dismissed
            )
            by_id = {
                it.id: it
                for it in self.db.list_items(include_dismissed=include_dismissed)
            }
            active_runs = {
                run.item_id
                for run in self.db.list_stage_runs()
                if str(run.status) == "running" or not run.finished_at
            }
            enriched = []
            review_ready = self._review_trigger is not None
            deferrals = {row.item_id: row for row in self.db.list_deferrals()}
            for it in items:
                d = it.to_dict()
                w = compute_item_weight(self.db, it, items_by_id=by_id)
                d["weight"] = round(w.weight, 3)
                d["transitively_blocked_ids"] = list(w.transitively_blocked_ids)
                d["active_run"] = it.id in active_runs
                d["review_ready"] = bool(
                    review_ready
                    and it.stage in HOLDING_STAGES
                    and it.status is ItemStatus.QUEUED
                )
                deferral = deferrals.get(it.id)
                if deferral is not None:
                    d["deferral"] = deferral.to_dict()
                enriched.append(d)
            if any(it.status is ItemStatus.QUEUED for it in items):
                waits = {w["item_id"]: w for w in self.get_health()["waiting_items"]}
                for d in enriched:
                    wait = waits.get(d["id"])
                    if wait is None:
                        continue
                    d["queued_s"] = wait["wait_s"]
                    d["waiting_reason"] = wait["reason"]
                    d["blocking_item_id"] = wait["blocking_item_id"]
                    d["blocking_run_id"] = wait["blocking_run_id"]
            return APIResponse(200, {"items": enriched})

        if method == "POST" and path == "/api/items":
            track = Track(data.get("track", Track.PRODUCTION.value))
            kind = ItemKind(data.get("kind", "model"))
            source_choice = ItemSource(data.get("source", ItemSource.OPERATOR.value))
            if data.get("stage"):
                stage_choice = Stage(data["stage"])
            elif track is Track.DISCOVERY:
                track, stage_choice = holding_route_for(kind, source_choice)
            elif track is Track.SUPPORT:
                stage_choice = Stage.BACKLOG
            elif kind is ItemKind.ASSET:
                stage_choice = Stage.ASSET_ACQUISITION
            else:
                stage_choice = Stage.FIT_ASSESSMENT
            status_choice = ItemStatus(data.get("status", "queued"))
            if status_choice is ItemStatus.TROUBLESHOOTING:
                raise ValueError(
                    "troubleshooting status is daemon-owned; use the stop-troubleshooting action"
                )
            spec_payload = data.get("spec") if isinstance(data.get("spec"), dict) else {}
            # An item admitted straight into `verifying` has no authoring turn to
            # write its boot request, so the request must be here and complete.
            # Silently parking a bootless verifying item is the failure this refuses.
            if stage_choice is Stage.VERIFYING:
                support_spec = spec_payload.get("support") if isinstance(spec_payload, dict) else None
                boot_spec = (
                    support_spec.get("verification_boot")
                    if isinstance(support_spec, dict)
                    else None
                )
                if not isinstance(boot_spec, dict) or not (
                    str(boot_spec.get("recipe_path") or "").strip()
                    or isinstance(boot_spec.get("legs"), list)
                ):
                    raise ValueError(
                        "an item admitted at `verifying` needs "
                        "spec.support.verification_boot with a recipe_path or legs"
                    )
            if ItemKind(data.get("kind", "model")) is ItemKind.REPIN:
                trigger_code = repin.trigger_error(spec_payload)
                if trigger_code:
                    raise ValueError(
                        f"a re-pin item needs a trigger: {repin.trigger_detail(trigger_code)}"
                    )
            if kind is ItemKind.ASSET:
                from autofactory.pipeline.asset import (
                    MissingAssetIdentity,
                    download_key,
                    normalize_model_repo,
                )

                asset_spec = spec_payload.get("asset")
                if not isinstance(asset_spec, dict):
                    raise ValueError("an asset item needs spec.asset")
                asset_spec = dict(asset_spec)
                key = str(asset_spec.get("key") or "").strip()
                asset_kind = str(asset_spec.get("kind") or "").strip().lower()
                if asset_kind not in {"download", "build", "pull"}:
                    raise ValueError(
                        "spec.asset.kind must be download, build or pull"
                    )
                if asset_kind == "download":
                    repo = normalize_model_repo(
                        str(asset_spec.get("model_repo") or data.get("model_repo") or "")
                    )
                    revision = str(
                        asset_spec.get("model_revision")
                        or data.get("model_revision")
                        or ""
                    ).strip()
                    try:
                        expected_key = download_key(repo, revision)
                    except MissingAssetIdentity as exc:
                        raise ValueError(f"asset download spec is invalid: {exc}") from exc
                    if key and key != expected_key:
                        raise ValueError(
                            f"asset download key must be {expected_key!r}, got {key!r}"
                        )
                    asset_spec["key"] = expected_key
                    asset_spec["model_repo"] = repo
                    asset_spec["model_revision"] = revision
                else:
                    requirements = asset_spec.get("requirements")
                    if not isinstance(requirements, list) or not requirements:
                        raise ValueError(
                            "a build asset needs spec.asset.requirements with a build requirement"
                        )
                    from autofactory.pipeline.asset import (
                        build_requirement_identity,
                        validate_build_requirement,
                    )

                    transient = Item(
                        id="asset-request",
                        kind=kind,
                        title=str(data["title"]),
                        model_repo=str(data.get("model_repo", "")),
                        model_revision=str(data.get("model_revision", "")),
                        runtime_name=str(data.get("runtime_name", "")),
                        spec=spec_payload,
                    )
                    validate_build_requirement(
                        requirements[0], transient, repo_dir=self.repo_dir
                    )
                    identity = build_requirement_identity(
                        requirements[0], repo_dir=self.repo_dir
                    )
                    key = str(identity["key"])
                    asset_spec["key"] = key
                    asset_spec["requirement_key"] = identity["key"]
                    asset_spec["requirement_digest"] = identity["digest"]
                    asset_spec["requirement_digest_base"] = identity["base_digest"]
                    if identity.get("dockerfile_sha256"):
                        asset_spec["dockerfile_sha256"] = identity["dockerfile_sha256"]
                    existing = self.db.find_live_asset_for_requirement(
                        keys={key},
                        digests={identity["digest"]},
                        legacy_digests={identity["base_digest"]},
                    )
                    if existing is not None:
                        raise ConflictError(
                            f"live asset {existing.id} already satisfies this requirement"
                        )
                asset_spec.setdefault(
                    "requirements",
                    [
                        {
                            "kind": "download",
                            "summary": f"download {asset_spec.get('model_repo')}@{asset_spec.get('model_revision')}",
                        }
                    ]
                    if asset_kind == "download"
                    else [],
                )
                spec_payload = {**spec_payload, "asset": asset_spec}
                spec_payload.setdefault(
                    "no_pr_reason", "asset acquisition; no repository change"
                )
                if not str(data.get("model_repo") or "").strip():
                    data["model_repo"] = asset_spec.get("model_repo") or ""
                if not str(data.get("model_revision") or "").strip():
                    data["model_revision"] = asset_spec.get("model_revision") or ""
            item = self.db.create_item(
                kind=kind,
                title=str(data["title"]),
                model_repo=str(data.get("model_repo", "")),
                model_revision=str(data.get("model_revision", "")),
                runtime_name=str(data.get("runtime_name", "")),
                target_lane=str(data.get("target_lane", "")),
                recipe_path=str(data.get("recipe_path", "")),
                node_cost=int(data.get("node_cost", 1)),
                tp=int(data.get("tp", int(data.get("node_cost", 1)))),
                pp=int(data.get("pp", 1)),
                memory_risky=bool(data.get("memory_risky", False)),
                priority_tier=int(data.get("priority_tier", 10)),
                estimate_h=float(data.get("estimate_h", 1.0)),
                track=track,
                stage=stage_choice,
                status=status_choice,
                source=source_choice,
                spec=spec_payload,
                actor=str(data.get("actor", "operator")),
            )
            return APIResponse(201, {"item": item.to_dict()})

        if method == "POST" and path == "/api/repin/propose":
            kind = str(data.get("kind") or "operator").strip().lower()
            ref = data.get("ref")
            refs = [str(r).strip() for r in ref] if isinstance(ref, list) else [str(ref or "").strip()]
            pin = {
                "field": str(data.get("field") or "container").strip(),
                "from": str(data.get("from") or "").strip(),
                "to": str(data.get("to") or "").strip(),
            }
            spec = {
                "repin": {
                    "pin": pin,
                    "trigger": {
                        "kind": kind,
                        "ref": refs[0] if len(refs) == 1 else [r for r in refs if r],
                        "reason": str(data.get("reason") or "").strip(),
                    },
                }
            }
            code = repin.trigger_error(spec)
            if code:
                raise ValueError(f"cannot propose this re-pin: {repin.trigger_detail(code)}")
            if not pin["from"] or not pin["to"] or pin["from"] == pin["to"]:
                raise ValueError("a proposal needs a resolved old -> new pin")
            recipe = str(data.get("recipe_path") or "").strip()
            if not recipe or not (Path(self.repo_dir) / recipe).is_file():
                raise ValueError(f"recipe_path is not a tracked recipe: {recipe!r}")
            lane = str(data.get("target_lane") or "").strip()
            if not lane and "/" in recipe:
                lane = recipe.split("/")[1]
            item = self.db.create_item(
                kind=ItemKind.REPIN,
                title=str(data.get("title") or f"re-pin {recipe}")[:200],
                recipe_path=recipe,
                target_lane=lane,
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
                source=ItemSource.OPERATOR,
                spec=spec,
                actor=str(data.get("actor", "operator")),
            )
            return APIResponse(201, {"item": item.to_dict()})

        if method == "POST" and path == "/api/repin/reconcile":
            report = repin_ingest.reconcile_untriaged(
                self.db,
                actor=str(data.get("actor") or "operator"),
                apply=bool(data.get("apply", False)),
            )
            return APIResponse(200, report)

        # ---- Lanes ----
        if method == "GET" and path == "/api/lanes":
            return APIResponse(200, {"lanes": sorted(self._lane_names())})

        if method == "POST" and path == "/api/lanes":
            name = validate_lane_name(str(data["name"]))
            if name in self._lane_names():
                raise ConflictError(f"lane already exists: {name!r}")
            self._scaffold_lane(name)
            self.db.create_lane(name, actor=str(data.get("actor", "operator")))
            return APIResponse(201, {"lane": name})

        if method == "GET" and path == "/api/lanes/arms":
            try:
                document = self.retirement_document()
            except RetirementRankError as exc:
                return APIResponse(
                    503, {"error": "retirement_rank_unavailable", "detail": str(exc)}
                )
            return APIResponse(200, self._retirement_rows(document))

        if method == "POST" and path == "/api/retirement/hold":
            hold = data.get("hold")
            if not isinstance(hold, bool):
                raise ValueError("hold must be true or false")
            row = self.db.set_retirement_hold(
                str(data.get("target_kind") or ""),
                str(data.get("target") or ""),
                hold,
                actor=str(data.get("actor") or "operator"),
            )
            current = self.db.retirement_batch()
            sync = self._retirement_card_sync(
                batch_id=str(current[0]["batch_id"]) if current else ""
            )
            body: dict[str, Any] = {"choice": row}
            if sync is not None:
                body["retirement"] = sync
            return APIResponse(200, body)

        if method == "POST" and path == "/api/retirement/select":
            selected = data.get("selected")
            if not isinstance(selected, bool):
                raise ValueError("selected must be true or false")
            kind = str(data.get("target_kind") or "")
            target = str(data.get("target") or "")
            previous = self.db.retirement_choice(kind, target) or {}
            row = self.db.select_retirement(
                kind,
                target,
                selected,
                note=str(data.get("note") or ""),
                actor=str(data.get("actor") or "operator"),
            )
            current = self.db.retirement_batch()
            batch_id = (
                str(current[0]["batch_id"])
                if current
                else str(previous.get("batch_id") or "")
            )
            sync = self._retirement_card_sync(batch_id=batch_id)
            body: dict[str, Any] = {"choice": row}
            if sync is not None:
                body["retirement"] = sync
            return APIResponse(200, body)

        parts = [unquote(p) for p in path.strip("/").split("/")]
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "items":
            item_id = parts[2]
            if len(parts) == 3 and method == "GET":
                item = self.db.get_item(item_id)
                if item is None:
                    raise NotFoundError(f"item not found: {item_id!r}")
                gate_rows = [
                    self._gate_payload(g) for g in self.db.list_gates(item_id=item_id)
                ]
                runs = [r.to_dict() for r in self.db.list_stage_runs(item_id=item_id)]
                receipts = [r.to_dict() for r in self.db.list_receipts(item_id=item_id)]
                blockers = [b.id for b in self.db.get_unresolved_blockers(item_id)]
                blocks = sorted(self.db.get_transitively_blocked(item_id))
                return APIResponse(
                    200,
                    {
                        "item": item.to_dict(),
                        "gates": gate_rows,
                        "stage_runs": runs,
                        "receipts": receipts,
                        "unresolved_blockers": blockers,
                        "transitively_blocks": blocks,
                        "review_ready": bool(
                            self._review_trigger is not None
                            and item.stage in HOLDING_STAGES
                            and item.status is ItemStatus.QUEUED
                        ),
                    },
                )
            if len(parts) == 3 and method == "PATCH":
                allowed_fields = {
                    "title",
                    "priority_tier",
                    "estimate_h",
                    "node_cost",
                    "tp",
                    "pp",
                    "memory_risky",
                    "target_lane",
                    "runtime_name",
                    "recipe_path",
                    "model_repo",
                    "model_revision",
                }
                updates = {k: v for k, v in data.items() if k in allowed_fields}
                updated = self.db.update_item(
                    item_id,
                    actor=str(data.get("actor", "operator")),
                    **updates,
                )
                return APIResponse(200, {"item": updated.to_dict()})

            if len(parts) == 4 and parts[3] == "evict" and method == "GET":
                item = self.db.get_item(item_id)
                if item is None:
                    raise NotFoundError(f"item not found: {item_id!r}")
                preview = resolver.evict_preview(
                    self.db,
                    item,
                    budget_store=self.budget_store,
                    enabled=self._resolver_enabled(),
                )
                return APIResponse(
                    200, {"item": item.to_dict(), "preview": preview.to_dict()}
                )

            if len(parts) == 4 and method == "POST":
                action = parts[3]
                actor = str(data.get("actor", "operator"))
                reason = str(data.get("reason", f"operator action: {action}"))
                item = self.db.get_item(item_id)
                if item is None:
                    raise NotFoundError(f"item not found: {item_id!r}")
                if action == "evict":
                    subject, case, preview = resolver.evict(
                        self.db,
                        item,
                        actor=actor,
                        reason=reason,
                        repo_dir=self.repo_dir,
                        budget_store=self.budget_store,
                        enabled=self._resolver_enabled(),
                    )
                    return APIResponse(
                        200,
                        {
                            "item": subject.to_dict(),
                            "case": case.to_dict(),
                            "preview": preview.to_dict(),
                        },
                    )
                if action == "budget":
                    updated = self.db.set_item_budget(
                        item_id,
                        allowed_h=data.get("allowed_h"),
                        allowed_usd=data.get("allowed_usd"),
                        actor=actor,
                        note=str(data.get("note") or ""),
                    )
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "dismiss":
                    updated = self.db.dismiss_item(
                        item_id,
                        rule=str(data.get("rule") or "operator"),
                        basis=str(data.get("basis") or ""),
                        window_s=float(data.get("window_s") or 0.0),
                        actor=actor,
                    )
                    if resolver.is_case(updated):
                        resolver.release_merge_jobs_for_case(
                            self.db,
                            updated,
                            actor=actor,
                            reason=str(data.get("reason") or "resolver case dismissed"),
                        )
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "undismiss":
                    updated = self.db.undismiss_item(item_id, actor=actor)
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "retry":
                    updated = self.db.transition_item(
                        item_id,
                        to_status=ItemStatus.QUEUED,
                        expected_version=item.version,
                        updates={"retry_count": 0, "next_retry_at": 0.0, "last_error_sig": ""},
                        actor=actor,
                        reason=reason,
                    )
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "park":
                    updated = self.db.transition_item(
                        item_id,
                        to_status=ItemStatus.PARKED,
                        expected_version=item.version,
                        actor=actor,
                        reason=reason,
                        allow_pending_gates=True,
                    )
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "kill":
                    return self._axe_item(
                        item,
                        actor=actor,
                        reason=str(data.get("reason") or ""),
                    )
                if action == "cancel":
                    updated = self._retire_item(item, actor=actor, reason=reason)
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "review":
                    if self._review_trigger is None:
                        return APIResponse(
                            400,
                            {
                                "error": "no Discovery review runner is registered in this process",
                            },
                        )
                    try:
                        out = self._review_trigger(
                            item_id, str(data.get("context") or ""), actor
                        )
                    except (ValueError, ConflictError) as exc:
                        # The card's own refusal sentence, not a generic key: the
                        # operator reads why the click was refused.
                        return APIResponse(400, {"error": str(exc), "detail": str(exc)})
                    return APIResponse(
                        202, {"ok": True, "review_ready": True, **dict(out or {})}
                    )
                if action == "retest":
                    updated = self.db.transition_item(
                        item_id,
                        to_stage=Stage.PERFORMANCE_ASSESSMENT,
                        to_status=ItemStatus.QUEUED,
                        expected_version=item.version,
                        updates={"retry_count": 0, "next_retry_at": 0.0},
                        actor=actor,
                        reason=reason,
                    )
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "advance":
                    if item.track is not Track.SUPPORT:
                        raise InvalidTransitionError(
                            f"item {item_id!r} is on the {item.track.value} track; "
                            f"advance is support-only"
                        )
                    if item.stage in TERMINAL_STAGES:
                        raise InvalidTransitionError(
                            f"item {item_id!r} is already {item.stage.value}; nothing to advance"
                        )
                    stages = TRACK_STAGES[Track.SUPPORT]
                    next_stage = stages[stages.index(item.stage) + 1]
                    next_status = (
                        ItemStatus.DONE if next_stage is Stage.DONE else ItemStatus.QUEUED
                    )
                    updates: dict[str, Any] = {}
                    if next_stage is Stage.DONE:
                        pr_url = str(data.get("pr_url") or item.pr_url or "").strip()
                        no_pr_reason = str(data.get("no_pr_reason") or "").strip()
                        if not pr_url and not no_pr_reason:
                            raise InvalidTransitionError(
                                f"advancing {item_id!r} to done needs a pr_url or a "
                                "no_pr_reason"
                            )
                        if pr_url:
                            updates["pr_url"] = pr_url
                        if no_pr_reason:
                            support = item.spec.get("support") if isinstance(item.spec, dict) else None
                            spec = {**item.spec} if isinstance(item.spec, dict) else {}
                            spec["support"] = {
                                **(support if isinstance(support, dict) else {}),
                                "no_pr_reason": no_pr_reason,
                            }
                            updates["spec"] = spec
                    updated = self.db.transition_item(
                        item_id,
                        to_stage=next_stage,
                        to_status=next_status,
                        expected_version=item.version,
                        updates=updates or None,
                        actor=actor,
                        reason=reason,
                    )
                    return APIResponse(200, {"item": updated.to_dict()})
                if action in {"stop-troubleshooting", "stop_troubleshooting"}:
                    if item.status is not ItemStatus.TROUBLESHOOTING:
                        raise InvalidTransitionError(
                            f"item {item_id!r} is {item.status.value}; nothing to stop"
                        )
                    events = self.db.list_events(
                        entity_type="item", entity_id=item_id, limit=2000
                    )
                    attempts = [
                        {
                            "n": e.payload.get("n"),
                            "action": e.payload.get("action"),
                            "reason": e.payload.get("reason"),
                            "error_sig": e.payload.get("error_sig"),
                            "applied": e.payload.get("applied"),
                        }
                        for e in events
                        if e.event_type == "troubleshooting.action"
                    ]
                    summary = f"operator stopped troubleshooting for {item.title} at {item.stage.value}"
                    question = (
                        f"Automatic troubleshooting was stopped for {item.title} at "
                        f"{item.stage.value}. Retry with an instruction, park, or retire it."
                    )
                    try:
                        gate = self.db.open_gate(
                            item_id,
                            GateType.FAILURE_TRIAGE,
                            summary=summary,
                            details={
                                "stage": item.stage.value,
                                "origin": "operator",
                                "support_class": "owner",
                                "decision_kind": "operator_request",
                                "question": question,
                                "agent_reason": reason[:2000],
                                "attempts": attempts,
                                "attempt_count": len(attempts),
                                "story": failure_classes.owner_story(
                                    what=summary,
                                    tried=(
                                        f"{len(attempts)} troubleshooting attempt(s) ran."
                                        if attempts
                                        else ""
                                    ),
                                    decide=question,
                                ),
                            },
                            actor=actor,
                            pause_item=True,
                        )
                    except ConflictError:
                        gate = None
                        current = self.db.get_item(item_id)
                        if current is not None and current.status is ItemStatus.TROUBLESHOOTING:
                            try:
                                self.db.park_item(
                                    item_id,
                                    expected_version=current.version,
                                    actor=actor,
                                    reason=reason[:300],
                                )
                            except ConflictError:
                                pass
                    self.db.append_event(
                        "item",
                        item_id,
                        "troubleshooting.escalated",
                        actor=actor,
                        payload={
                            "origin": "operator",
                            "agent_reason": reason[:2000],
                            "attempts": attempts,
                            "gate_id": gate.id if gate else "",
                        },
                    )
                    updated = self.db.get_item(item_id) or item
                    return APIResponse(
                        200,
                        {"item": updated.to_dict(), "gate": gate.to_dict() if gate else None},
                    )
                if action == "reassess":
                    new_track = Track(data["track"]) if data.get("track") else None
                    new_stage = Stage(data["stage"]) if data.get("stage") else None
                    new_status = ItemStatus(data["status"]) if data.get("status") else None
                    if new_status is ItemStatus.TROUBLESHOOTING:
                        raise ValueError(
                            "troubleshooting status is daemon-owned; use the stop-troubleshooting action"
                        )
                    new_source = ItemSource(data["source"]) if data.get("source") else None
                    if new_status is None and new_stage is not None and new_stage is not item.stage:
                        new_status = (
                            ItemStatus(new_stage.value) if new_stage in TERMINAL_STAGES
                            else ItemStatus.QUEUED
                        )
                    updated = self.db.reassess_item(
                        item_id,
                        track=new_track,
                        stage=new_stage,
                        status=new_status,
                        source=new_source,
                        actor=actor,
                        reason=reason,
                    )
                    return APIResponse(200, {"item": updated.to_dict()})
                if action == "promote":
                    if item.stage not in HOLDING_STAGES:
                        raise InvalidTransitionError(
                            f"item {item_id!r} is in {item.stage.value}; only a discovery "
                            "holding item can be promoted"
                        )
                    updated = self.db.transition_item(
                        item_id,
                        to_track=Track.PRODUCTION,
                        to_stage=Stage.FIT_ASSESSMENT,
                        to_status=ItemStatus.QUEUED,
                        expected_stage=item.stage,
                        expected_version=item.version,
                        actor=actor,
                        reason=reason,
                    )
                    return APIResponse(200, {"item": updated.to_dict()})

        # ---- Dependency & Holder Graph ----
        if method == "GET" and path == "/api/graph":
            return APIResponse(200, self.get_graph())

        if method == "POST" and path == "/api/dependencies":
            dep = self.db.add_dependency(
                str(data["blocker_id"]),
                str(data["blocked_id"]),
                actor=str(data.get("actor", "operator")),
            )
            return APIResponse(201, {"dependency": dep.to_dict()})

        if method == "DELETE" and path == "/api/dependencies":
            blocker_id = str(data.get("blocker_id") or qs.get("blocker_id", [""])[0])
            blocked_id = str(data.get("blocked_id") or qs.get("blocked_id", [""])[0])
            removed = self.db.remove_dependency(
                blocker_id,
                blocked_id,
                actor=str(data.get("actor", "operator")),
            )
            return APIResponse(200, {"removed": removed, "blocker_id": blocker_id, "blocked_id": blocked_id})

        # ---- Storage pool ----
        if method == "GET" and path == "/api/storage":
            return APIResponse(
                200,
                storage.status(
                    self.db,
                    repo_dir=self.repo_dir,
                    cfg=self._factory_config,
                    transport=self.transport,
                ),
            )

        # ---- Budget document ----
        if method == "GET" and path == "/api/budget":
            report = self.budget_store.report()
            report["scheduled"] = [
                task.to_dict() for task in self.db.list_scheduled_tasks()
            ]
            return APIResponse(200, report)

        if method == "PUT" and path == "/api/budget":
            actor = str(data.get("actor") or "operator")
            payload = {key: value for key, value in data.items() if key != "actor"}
            if not payload:
                raise ValueError("body must carry at least one budget key")
            before = self.budget_store.document()
            applied = self.budget_store.update(payload, actor=actor)
            if not self.budget_store.has_audit():
                self.db.append_event(
                    "budget",
                    "document",
                    "budget.updated",
                    actor=actor,
                    payload={
                        "before": before,
                        "after": applied,
                        "revision": applied["revision"],
                    },
                )
            return APIResponse(200, self.budget_store.report())

        # ---- Spend budget ----
        if method == "GET" and path == "/api/spend":
            return APIResponse(200, self.get_spend())

        if method == "GET" and path == "/api/report/daily":
            day = daily.parse_day((qs.get("date") or [None])[0])
            return APIResponse(200, daily.report(self.db, self.budget_store, day))

        if method == "GET" and path == "/api/spend/history":
            range_name = str((qs.get("range") or ["day"])[0])
            return APIResponse(200, spend.history(self.db, range_name))

        if method == "POST" and path == "/api/spend/backfill":
            actor = str(data.get("actor") or "operator")
            since = data.get("since")
            since_iso = str(since).strip() if since else None
            result = spend.backfill_attribution(self.db, since=since_iso)
            self.db.append_event(
                "spend",
                "backfill",
                "spend.backfill",
                actor=actor,
                payload={"runs": result["runs"], "since": result["since"]},
            )
            return APIResponse(200, result)

        # ---- Per-worker model slots ----
        if path == "/api/roles" and method == "GET":
            if self.roles_store is None:
                return APIResponse(409, {"error": "roles_not_configured"})
            return APIResponse(200, self.roles_store.report())

        if path == "/api/roles" and method == "PUT":
            if self.roles_store is None:
                return APIResponse(409, {"error": "roles_not_configured"})
            document = data.get("roles")
            if not isinstance(document, dict):
                raise ValueError("body must carry a 'roles' object")
            actor = str(data.get("actor") or "operator")
            before = self.roles_store.report().get("choices")
            report = self.roles_store.write(document)
            self.db.append_event(
                "roles",
                "roles",
                "roles.updated",
                actor=actor,
                payload={"before": before, "after": report.get("choices")},
            )
            return APIResponse(200, report)

        if path == "/api/roles/refresh" and method == "POST":
            if self.roles_store is None:
                return APIResponse(409, {"error": "roles_not_configured"})
            self.roles_store.refresh_catalog()
            return APIResponse(200, self.roles_store.report())

        # ---- Approval Gates ----
        if path == "/api/gates/autonomy" and method in {"GET", "POST"}:
            if self.scheduler is None or self.scheduler.autonomy is None:
                return APIResponse(409, {"error": "autonomy_not_configured"})
            if method == "GET":
                return APIResponse(200, self.scheduler.autonomy_report())
            if "resolver" in data:
                enabled = data.get("resolver")
                if not isinstance(enabled, bool):
                    raise ValueError("body must carry a boolean 'resolver'")
                report = self.scheduler.update_resolver(
                    enabled, actor=str(data.get("actor") or "operator")
                )
                return APIResponse(200, report)
            auto_approve = data.get("auto_approve")
            if not isinstance(auto_approve, bool):
                raise ValueError("body must carry a boolean 'auto_approve'")
            decision_class = data.get("decision_class")
            gate_type = data.get("gate_type")
            if decision_class is not None:
                if not isinstance(decision_class, str) or not decision_class.strip():
                    raise ValueError("body must carry a 'decision_class' string")
                report = self.scheduler.update_autonomy_class(
                    decision_class.strip().lower(),
                    auto_approve,
                    actor=str(data.get("actor") or "operator"),
                )
                return APIResponse(200, report)
            if not isinstance(gate_type, str) or not gate_type.strip():
                raise ValueError("body must carry a 'gate_type' or 'decision_class' string")
            report = self.scheduler.update_autonomy(
                gate_type.strip().lower(),
                auto_approve,
                actor=str(data.get("actor") or "operator"),
            )
            return APIResponse(200, report)

        if method == "GET" and path == "/api/gates":
            status = qs.get("status", [None])[0]
            gate_type = qs.get("gate_type", [None])[0]
            item_id = qs.get("item_id", [None])[0]
            raw_class = (qs.get("class", [None])[0] or "").strip().lower()
            class_filter = raw_class or None
            if class_filter is not None and class_filter not in gates.SUPPORT_CLASSES:
                raise ValueError(f"unknown gate class: {class_filter!r}")
            active = _flag(qs.get("active", [None])[0])
            scoped = class_filter is not None or active or "include_resolved" in qs
            include_resolved = (
                _flag(qs.get("include_resolved", [None])[0]) if scoped else True
            )
            rows = self.db.list_gates(
                item_id=item_id, status=status, gate_type=gate_type
            )
            return APIResponse(
                200,
                {
                    "gates": self._filter_gates(
                        rows,
                        class_filter=class_filter,
                        active=active,
                        include_resolved=include_resolved,
                        cache=self.board_gate_cache(),
                    )
                },
            )

        if method == "POST" and path == "/api/gates/selfresolve":
            try:
                max_gates = int(data.get("max_gates", 200))
            except (TypeError, ValueError):
                max_gates = 200
            report = gates.selfresolve_technical_gates(
                self.db,
                cfg=self._factory_config,
                dry_run=bool(data.get("dry_run", True)),
                actor=str(data.get("actor", "operator")),
                max_gates=max(0, min(max_gates, 2000)),
            )
            return APIResponse(200, report)

        if method == "POST" and path == "/api/gates/reconcile":
            report = gates.reconcile_gate_lifecycle(
                self.db,
                cfg=self._factory_config,
                store=self.budget_store,
                dry_run=bool(data.get("dry_run", True)),
                actor=str(data.get("actor", "operator")),
            )
            return APIResponse(200, report)

        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "gates":
            gate_id = parts[2]
            if len(parts) == 3 and method == "GET":
                gate = self.db.get_gate(gate_id)
                if gate is None:
                    raise NotFoundError(f"gate not found: {gate_id!r}")
                payload = self._gate_payload(gate)
                item = self.db.get_item(gate.item_id)
                return APIResponse(
                    200,
                    {
                        "gate": payload,
                        "item": item.to_dict() if item else None,
                    },
                )
            if len(parts) == 4 and method == "POST" and parts[3] == "other":
                return self._delegate_other(gate_id, data)
            if len(parts) == 4 and method == "POST" and parts[3] == "technical":
                action = str(data.get("action") or "").strip()
                gate_row, item_row, idempotent = gates.technical_action(
                    self.db,
                    gate_id,
                    action,
                    instruction=str(data.get("instruction") or ""),
                    reason=str(data.get("reason") or ""),
                    actor=str(data.get("actor") or "operator"),
                )
                return APIResponse(
                    200,
                    {
                        "action": action,
                        "idempotent": idempotent,
                        "gate": self._gate_payload(gate_row),
                        "item": item_row.to_dict(),
                    },
                )
            if (
                len(parts) == 5
                and method == "POST"
                and parts[3] == "support"
                and parts[4] in {"retry", "clarify", "cancel", "escalate"}
            ):
                action = parts[4]
                actor = str(data.get("actor") or "operator")
                if action == "retry":
                    gate_row, support = gates.retry_support(
                        self.db, gate_id, actor=actor, reason=str(data.get("reason") or "")
                    )
                elif action == "clarify":
                    gate_row, support = gates.clarify_support(
                        self.db, gate_id, str(data.get("text") or ""), actor=actor
                    )
                elif action == "cancel":
                    gate_row = gates.cancel_support(
                        self.db, gate_id, str(data.get("reason") or ""), actor=actor
                    )
                    support = gates.support_item_for_gate(self.db, gate_row)
                else:
                    gate_row = gates.escalate_support(
                        self.db,
                        gate_id,
                        reason=str(data.get("reason") or ""),
                        question=str(data.get("question") or ""),
                        actor=actor,
                    )
                    support = gates.support_item_for_gate(self.db, gate_row)
                return APIResponse(
                    200,
                    {
                        "action": action,
                        "gate": self._gate_payload(gate_row),
                        "support_item": support.to_dict() if support is not None else None,
                    },
                )
            if len(parts) == 4 and method == "POST" and parts[3] in {
                "approve",
                "reject",
                "defer",
                "ship",
                "retire",
                "retest",
            }:
                decision_map = {
                    "approve": GateStatus.APPROVED,
                    "reject": GateStatus.REJECTED,
                    "defer": GateStatus.DEFERRED,
                }
                verb = parts[3]
                gate = self.db.get_gate(gate_id)
                if gate is None:
                    raise NotFoundError(f"gate not found: {gate_id!r}")
                extra_details: dict[str, Any] | None = None
                option = str(data.get("option") or "").strip()
                if option:
                    allowed = [
                        str(value)
                        for value in (gate.details.get("agent_options") or [])
                    ]
                    if option not in allowed:
                        raise ValueError(
                            f"gate option {option!r} is not one of {sorted(allowed)}"
                        )
                    extra_details = {"chosen_option": option}
                if verb in {"approve", "retest"} and gate.details.get("retest_cap_exhausted"):
                    raise ConflictError(
                        "retest budget is spent for this item; choose ship or retire explicitly"
                    )
                if verb == "retest":
                    # An explicit retest keeps the recommendation the inclusion
                    # agent recorded; the item requeues for its own assessment.
                    if gate.gate_type is not GateType.SHIP_OR_RETIRE:
                        raise ValueError(
                            "decision 'retest' only applies to ship_or_retire gates"
                        )
                    if str(gate.details.get("recommendation") or "").strip().lower() != "retest":
                        raise ConflictError("gate carries no retest recommendation")
                    decision = GateStatus.APPROVED
                    extra_details = {"recommendation": "retest"}
                elif verb in {"ship", "retire"}:
                    # The operator overrides the inclusion recommendation on the
                    # gate; the runtime then publishes the matching PR.
                    if gate.gate_type is not GateType.SHIP_OR_RETIRE:
                        raise ValueError(f"decision {verb!r} only applies to ship_or_retire gates")
                    decision = GateStatus.APPROVED
                    extra_details = {"recommendation": verb}
                else:
                    decision = decision_map[verb]
                if decision is GateStatus.REJECTED and not data.get("next_stage") and not data.get("next_status"):
                    next_stage, next_status = gates.rejection_transition(self.db, gate)
                else:
                    next_stage, next_status = gates.default_transition(
                        gate.gate_type,
                        decision,
                        data.get("next_stage"),
                        data.get("next_status"),
                    )
                resolved = self.db.resolve_gate(
                    gate_id,
                    decision,
                    actor=str(data.get("actor", "operator")),
                    note=str(data.get("note", "")),
                    next_item_stage=next_stage,
                    next_item_status=next_status,
                    details=(
                        {**(extra_details or {}), "chosen_option": option}
                        if option
                        else extra_details
                    ),
                )
                item = self.db.get_item(resolved.item_id)
                return APIResponse(200, {"gate": resolved.to_dict(), "item": item.to_dict() if item else None})

        # ---- Fleet, Leases & Fences ----
        if method == "GET" and path == "/api/fleet":
            fleet = self.get_fleet()
            fleet["gaps"] = [gap.to_dict() for gap in self.db.list_gaps()]
            fleet["gap_audit_log"] = [
                entry.to_dict() for entry in self.db.list_gap_audit_log()
            ]
            return APIResponse(200, fleet)

        if method == "GET" and path == "/api/recipes":
            try:
                entries = fenceworkload.sparkrun_catalog(self.repo_dir)
            except fenceworkload.CatalogError as exc:
                return APIResponse(
                    400, {"error": "catalog-unavailable", "detail": str(exc)}
                )
            return APIResponse(200, {"recipes": [entry.to_dict() for entry in entries]})

        if method == "GET" and path == "/api/fences":
            gaps = self.db.list_gaps()
            return APIResponse(
                200,
                {
                    "fences": [
                        self._fence_row(lease, gaps)
                        for lease in self.db.list_leases(include_released=False)
                        if lease.purpose is LeasePurpose.FENCE
                    ]
                },
            )

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "fences" and method == "GET":
            lease = self.db.get_lease(parts[2])
            if lease is None:
                raise NotFoundError(f"fence not found: {parts[2]!r}")
            if lease.purpose is not LeasePurpose.FENCE:
                raise LeasePolicyError(f"lease {parts[2]!r} is not a fence")
            return APIResponse(
                200, {"fence": self._fence_row(lease, self.db.list_gaps())}
            )

        if method == "POST" and path == "/api/fleet/probe":
            if self._fleet_prober is not None:
                self._fleet_prober()
            return APIResponse(200, self.get_fleet())

        if method == "POST" and path == "/api/leases":
            node_ids = [str(n) for n in data.get("node_ids", [])]
            holder = str(data.get("holder", "operator"))
            purpose = LeasePurpose(data.get("purpose", "manual"))
            ttl_s = float(data.get("ttl_s", 3600.0))
            reason = str(data.get("reason", "operator reservation"))
            actor = str(data.get("actor", "operator"))
            node_cost = data.get("node_cost")
            tp = int(data.get("tp", 1))
            count = int(data.get("count", 1))
            origin = self._lease_origin(data, headers, holder=holder, node_ids=node_ids)
            if node_ids or node_cost is not None:
                holder_item_id = data.get("holder_item_id")
                if self.leases is not None:
                    reservation = self.leases.reserve(
                        node_ids,
                        holder=holder,
                        reason=reason,
                        ttl_s=ttl_s,
                        purpose=purpose,
                        tp=tp,
                        node_cost=None if node_cost is None else int(node_cost),
                        count=count,
                        holder_item_id=(
                            str(holder_item_id) if holder_item_id else None
                        ),
                        actor=actor,
                        origin=origin,
                    )
                else:
                    reservation = self.db.create_reservation(
                        holder=holder,
                        reason=reason,
                        expires_at=time.time() + ttl_s,
                        node_ids=node_ids,
                        tp=tp,
                        node_cost=int(node_cost) if node_cost is not None else len(node_ids),
                        count=count,
                        purpose=purpose,
                        holder_item_id=(
                            str(holder_item_id) if holder_item_id else None
                        ),
                        actor=actor,
                        origin=origin,
                    )
                leases = [
                    lease.to_dict()
                    for lease in (
                        self.db.get_lease(lease_id) for lease_id in reservation.lease_ids
                    )
                    if lease is not None and not lease.released_at
                ]
                body: dict[str, Any] = {
                    "reservation": reservation.to_dict(),
                    "leases": leases,
                }
                if len(leases) == 1:
                    body["lease"] = leases[0]
                return APIResponse(201, body)
            if self.leases is not None:
                lease = self.leases.acquire_nodes(
                    node_ids,
                    holder=holder,
                    purpose=purpose,
                    ttl_s=ttl_s,
                    reason=reason,
                    actor=actor,
                )
            else:
                lease = self.db.create_lease(
                    node_ids=node_ids,
                    holder=holder,
                    purpose=purpose,
                    ttl_s=ttl_s,
                    reason=reason,
                    actor=actor,
                )
            return APIResponse(201, {"lease": lease.to_dict()})

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "leases" and method == "DELETE":
            lease_id = parts[2]
            actor = str(data.get("actor", "operator"))
            reason = str(data.get("reason", "operator release"))
            if self.leases is not None:
                lease = self.leases.release(lease_id, actor=actor, reason=reason)
            else:
                lease = self.db.release_lease(lease_id, actor=actor, reason=reason)
            return APIResponse(200, {"lease": lease.to_dict()})

        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "leases"
            and parts[3] == "kill"
            and method == "POST"
        ):
            lease_id = parts[2]
            clean = str(data.get("reason") or "").strip()
            if not clean:
                raise ValueError("a reason is required to axe a lease")
            if len(clean) > 500:
                raise ValueError("the axe reason must be at most 500 characters")
            actor = str(data.get("actor") or "operator")
            lease = self.db.get_lease(lease_id)
            if lease is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            if lease.purpose is LeasePurpose.FENCE:
                raise LeasePolicyError(
                    f"lease {lease_id!r} is a permanent fence; use unfence instead"
                )
            if lease.released_at:
                raise ConflictError(f"lease {lease_id!r} is already released")
            meta = lease.launch_meta if isinstance(lease.launch_meta, dict) else {}
            teardown: dict[str, Any] = {}
            warning = ""
            if meta:
                run_id = str(meta.get("run_id") or lease.id)
                teardown = stop_run_boot(
                    self.db,
                    lease.to_dict(),
                    transport=self.transport,
                    actor=actor,
                    why="operator axe",
                    run_id=run_id,
                )
                released = bool(teardown.get("clean"))
                if not released:
                    warning = (
                        f"boot not stopped for lease {lease.id}: "
                        f"{teardown.get('detail') or 'stop could not be verified'}; "
                        "lease left to the orphan-lease repair"
                    )
                updated = self.db.get_lease(lease.id) or lease
            else:
                if self.leases is not None:
                    updated = self.leases.release(lease_id, actor=actor, reason=clean)
                else:
                    updated = self.db.release_lease(
                        lease_id, actor=actor, reason=clean
                    )
                released = True
            if meta:
                verb = "stop_boot_release" if released else "stop_boot"
            else:
                verb = "release"
            self.db.append_event(
                "lease",
                lease_id,
                "lease.axe",
                actor=actor,
                payload={
                    "target_type": "lease",
                    "target_id": lease_id,
                    "verb": verb,
                    "reason": clean,
                    "teardown": teardown,
                    "released": released,
                    "warning": warning,
                },
            )
            return APIResponse(
                200,
                {
                    "lease": updated.to_dict(),
                    "released": released,
                    "teardown": teardown,
                    "warning": warning,
                },
            )

        if method == "POST" and path == "/api/fences":
            node_ids = [str(n) for n in data.get("node_ids", [])]
            reason = str(data["reason"])
            actor = str(data.get("actor", "operator"))
            recipe = str(data.get("recipe") or "").strip()
            raw_spec = data.get("workload_spec")
            workload_spec = dict(raw_spec) if isinstance(raw_spec, dict) else None
            if recipe:
                if workload_spec is not None:
                    raise ValueError("recipe-mixed: send a recipe or a workload_spec, not both")
                cluster = str(data.get("cluster") or "").strip()
                if not cluster:
                    raise ValueError(
                        "cluster-missing: a recipe fence must name its sparkrun cluster"
                    )
                workload_spec = self._recipe_spec(recipe, cluster)
                workload = workload_spec["name"]
            else:
                workload = str(data["workload"])
            origin = self._lease_origin(data, headers, holder=actor, node_ids=node_ids)
            if self.leases is not None:
                result = self.leases.fence(
                    node_ids,
                    workload=workload,
                    reason=reason,
                    actor=actor,
                    origin=origin,
                    workload_spec=workload_spec,
                )
                if isinstance(result, Reservation):
                    # The nodes are busy: the fence waits, it never evicts.
                    return APIResponse(
                        201, {"fence": None, "reservation": result.to_dict()}
                    )
                lease = result
            else:
                if not workload.strip():
                    raise ValueError("fence requires a non-empty workload")
                lease = self.db.create_lease(
                    holder=actor,
                    purpose=LeasePurpose.FENCE,
                    node_ids=node_ids,
                    permanent=True,
                    workload=workload,
                    workload_spec=workload_spec,
                    reason=reason,
                    actor=actor,
                    origin=origin,
                )
            return APIResponse(201, {"fence": lease.to_dict()})

        if method == "DELETE" and path == "/api/fences":
            lease_id = data.get("lease_id") or qs.get("lease_id", [None])[0]
            node_ids = data.get("node_ids")
            if node_ids is None and "node_ids" in qs:
                node_ids = [n for n in qs["node_ids"][0].split(",") if n]
            actor = str(data.get("actor") or qs.get("actor", ["operator"])[0])
            reason = str(data.get("reason") or qs.get("reason", ["operator unfence"])[0])
            force = bool(data.get("force", False)) or (qs.get("force", ["false"])[0].lower() in {"1", "true", "yes"})
            if self.leases is not None:
                lease = self.leases.unfence(
                    lease_id=str(lease_id) if lease_id else None,
                    node_ids=node_ids,
                    actor=actor,
                    reason=reason,
                    force=force,
                )
            else:
                if not lease_id:
                    raise ValueError("lease_id is required when no LeaseManager is configured")
                existing = self.db.get_lease(str(lease_id))
                if existing is None:
                    raise NotFoundError(f"fence not found: {lease_id!r}")
                if existing.purpose is not LeasePurpose.FENCE:
                    raise LeasePolicyError(f"lease {lease_id!r} is not a fence")
                lease = self.db.release_lease(
                    str(lease_id), actor=actor, reason=reason, forced=force
                )
            return APIResponse(200, {"fence": lease.to_dict()})

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "fences" and method == "PATCH":
            fence_id = parts[2]
            if "node_ids" in data:
                raise ValueError(
                    "nodes-changed: a fence edit never moves nodes; release and re-fence"
                )
            # Nodes, kind, the workload label and the hold are not here and can
            # never be changed by an edit.  A recipe moves through the cutover.
            editable = (
                "name",
                "start_command",
                "stop_command",
                "gone_check",
                "healthy_check",
                # A recipe record's one legal extra: the served port makes the
                # derived checks ask the endpoint, not `sparkrun status`.
                "port",
            )
            allowed = set(editable) | {"reason", "actor", "recipe", "cluster", "apply"}
            refused = sorted(set(data) - allowed)
            if refused:
                raise ValueError(
                    "a fence edit changes only its workload name and recorded "
                    "checks/commands, or records a recipe replacement; "
                    f"refusing {', '.join(refused)} (nodes, workload kind/label and "
                    "the hold never change)"
                )
            reason = str(data.get("reason") or "").strip()
            if not reason:
                raise ValueError("a fence edit requires a non-empty reason")
            actor = str(data.get("actor") or "operator")
            recipe = str(data.get("recipe") or "").strip()
            apply_mode = str(data.get("apply") or "").strip()
            if recipe or apply_mode:
                if apply_mode and apply_mode not in ("now", "next_gap"):
                    raise ValueError(f"apply must be now or next_gap: {apply_mode!r}")
                if recipe:
                    spec = self._recipe_spec(recipe, str(data.get("cluster") or ""))
                    cutover = fenceworkload.pending_cutover(
                        spec["recipe"],
                        spec["recipe_revision"],
                        spec["cluster"],
                        apply=apply_mode or "next_gap",
                    )
                else:
                    cutover = dict(self.db.get_pending_cutover(fence_id))
                    if not cutover:
                        raise ValueError(
                            "replacement-required: record a recipe before applying it"
                        )
                    cutover["apply"] = apply_mode
                if apply_mode == "now" and self._gap_cutover is None:
                    raise ValueError(
                        "cutover-unavailable: this daemon has no gap runner wired"
                    )
                # The pending row is durable before anything stops, so a crash
                # resumes on the next sweep or a retried Now.
                lease = self.db.set_pending_cutover(
                    fence_id, cutover, actor=actor, reason=reason
                )
                result: dict[str, Any] = {"fence": self._fence_row(lease, self.db.list_gaps())}
                if apply_mode == "now":
                    result["cutover"] = self._gap_cutover(fence_id)  # type: ignore[misc]
                return APIResponse(200, result)
            edits = {field: data.get(field) for field in editable if field in data}
            if not edits:
                raise ValueError(
                    "a fence edit requires at least one of name, start_command, "
                    "stop_command, gone_check or healthy_check"
                )
            lease = self.db.update_fence_commands(
                fence_id,
                reason=reason,
                actor=actor,
                **edits,
            )
            return APIResponse(200, {"fence": self._fence_row(lease, self.db.list_gaps())})

        if method == "POST" and path == "/api/gaps":
            # create_gap refuses fail-closed; handle() maps GapValidationError to a
            # 400 whose detail is the stable reason (e.g. "no-workload").
            gap = self.db.create_gap(
                fence_lease_id=str(data.get("fence_lease_id") or ""),
                start_at=data.get("start_at"),
                end_at=data.get("end_at"),
                reason=str(data.get("reason") or ""),
                creator=str(data.get("creator") or "operator"),
                weekdays=data.get("weekdays") or (),
                recur_start=str(data.get("recur_start") or ""),
                recur_end=str(data.get("recur_end") or ""),
                timezone=str(data.get("timezone") or ""),
                recur_until=data.get("recur_until"),
            )
            return APIResponse(201, {"gap": gap.to_dict()})

        if method == "DELETE" and len(parts) == 3 and parts[:2] == ["api", "gaps"]:
            gap = self.db.cancel_gap(
                parts[2],
                actor=str(data.get("actor") or "operator"),
                reason=str(data.get("reason") or "operator cancelled"),
            )
            return APIResponse(200, {"gap": gap.to_dict()})

        # ---- Receipts & Logs ----
        if method == "GET" and path == "/api/receipts":
            item_id = qs.get("item_id", [None])[0]
            receipts = self.db.list_receipts(item_id=item_id)
            # Absent param: the historical payload, unchanged for every other caller.
            raw_include = qs.get("include_drained", [None])[0]
            if raw_include is None:
                return APIResponse(200, {"receipts": [r.to_dict() for r in receipts]})
            drained = self.db.drained_item_ids()
            kept = [r for r in receipts if r.item_id not in drained]
            visible = receipts if _flag(raw_include) else kept
            return APIResponse(
                200,
                {
                    "receipts": [r.to_dict() for r in visible],
                    "hidden_drained": len(receipts) - len(kept),
                },
            )

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "receipts" and method == "GET":
            rcpt = self.db.get_receipt(parts[2])
            if rcpt is None:
                raise NotFoundError(f"receipt not found: {parts[2]!r}")
            return APIResponse(200, {"receipt": rcpt.to_dict()})

        if (
            len(parts) == 4
            and parts[0] == "api"
            and parts[1] == "receipts"
            and parts[3] in {"files", "file"}
            and method == "GET"
        ):
            rcpt = self.db.get_receipt(parts[2])
            if rcpt is None:
                raise NotFoundError(f"receipt not found: {parts[2]!r}")
            if not str(rcpt.receipt_dir or "").strip():
                raise NotFoundError(f"receipt {rcpt.id!r} has no artifact directory")
            root = Path(rcpt.receipt_dir).resolve()
            files = _receipt_files(root)
            if parts[3] == "files":
                entries = [
                    {"name": name, "size": path.stat().st_size}
                    for name, path in files.items()
                    if path.is_relative_to(root)
                ]
                return APIResponse(
                    200,
                    {"receipt_id": rcpt.id, "receipt_dir": str(root), "files": entries},
                )
            name = str(qs.get("name", [""])[0] or "").strip()
            if not name:
                raise ValueError("file name is required")
            key = PurePosixPath(name.replace("\\", "/"))
            if key.is_absolute() or ".." in key.parts:
                raise ValueError("file path escapes the receipt directory")
            # The served path is the directory scan's own resolved entry; the
            # request string is only a key into that map, so no request-supplied
            # path reaches a filesystem call.
            target = files.get(key.as_posix())
            if target is None:
                raise NotFoundError(f"receipt file not found: {name!r}")
            if not target.is_relative_to(root) or not target.is_file():
                raise ValueError("file path escapes the receipt directory")
            size = target.stat().st_size
            if size > 1024 * 1024:
                raise ValueError("receipt file exceeds 1 MiB")
            text = target.read_bytes().decode("utf-8", errors="replace")
            return APIResponse(
                200, text, content_type="text/plain; charset=utf-8"
            )

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" and parts[3] == "log" and method == "GET":
            run = self.db.get_stage_run(parts[2])
            if run is None:
                raise NotFoundError(f"stage_run not found: {parts[2]!r}")
            log_text = ""
            offset_value = 0
            next_offset = 0
            size = 0
            reset = False
            sources = _run_log_sources(run)
            requested = str(qs.get("source", [""])[0] or "")
            chosen: dict[str, Any] | None = None
            if requested:
                chosen = next((s for s in sources if s["key"] == requested), None)
                if chosen is None:
                    raise NotFoundError(f"log source not found: {requested!r}")
            elif sources:
                # A live boot's transcript is usually empty; open its boot log.
                chosen = (
                    next(
                        (s for s in sources if s["present"] and s["kind"] == "boot"),
                        None,
                    )
                    or next(
                        (s for s in sources if s["present"] and s["kind"] == "transcript"),
                        None,
                    )
                    or next((s for s in sources if s["present"]), None)
                    or sources[0]
                )
            if chosen is not None:
                chosen_path = str(chosen.get("path") or "")
                path_obj = Path(chosen_path) if chosen_path else None
            else:
                path_obj = Path(run.log_path) if run.log_path else None
            try:
                size = path_obj.stat().st_size if path_obj is not None and path_obj.is_file() else 0
            except OSError:
                size = 0
            try:
                max_bytes = int(qs.get("max_bytes", ["65536"])[0])
            except (TypeError, ValueError):
                max_bytes = 65536
            max_bytes = max(1024, min(max_bytes, 1024 * 1024))
            want_progress = qs.get("format", [""])[0] == "progress"
            if want_progress:
                # The transcript tail can be pure message_update noise; scan a
                # wider window so the live view has renderable lines.
                max_bytes = max(max_bytes, 1024 * 1024)
            raw_offset = qs.get("offset", [None])[0]
            if raw_offset is not None:
                try:
                    offset_value = max(0, int(raw_offset))
                except (TypeError, ValueError):
                    offset_value = 0
            if path_obj is not None and path_obj.is_file():
                if raw_offset is not None:
                    if offset_value > size:
                        reset = True
                        data_bytes = read_tail_bytes(path_obj, max_bytes)
                        offset_value = max(0, size - len(data_bytes))
                        next_offset = size
                    else:
                        try:
                            with path_obj.open("rb") as handle:
                                handle.seek(offset_value)
                                data_bytes = handle.read(max_bytes)
                        except OSError:
                            data_bytes = b""
                        cut = data_bytes.rfind(b"\n") + 1
                        data_bytes = data_bytes[:cut]
                        next_offset = offset_value + len(data_bytes)
                else:
                    data_bytes = read_tail_bytes(path_obj, max_bytes)
                    offset_value = max(0, size - len(data_bytes))
                    next_offset = size
                log_text = data_bytes.decode("utf-8", errors="replace")
            else:
                next_offset = 0
            if want_progress:
                rendered = [
                    line
                    for line in (format_omp_progress(raw) for raw in log_text.splitlines())
                    if line
                ]
                log_text = "\n".join(rendered) + ("\n" if rendered else "")
            if raw_offset is None and offset_value > 0:
                # A fresh read shows only the file's tail; say the numbers and the artifact.
                log_text = (
                    f"[log: last {size - offset_value} of {size} bytes; "
                    f"full artifact: {path_obj}]\n" + log_text
                )
            events = _run_events(self.db, run)
            # Preserve insertion order: a reader opening this URL must see the
            # verdict before any event or log body (the generic encoder sorts).
            payload = {
                "verdict": _run_verdict(run, events),
                "events": events,
                "run": _run_view(run),
                "log": log_text,
                "offset": offset_value,
                "next_offset": next_offset,
                "size": size,
                "reset": reset,
                "source": str(chosen["key"]) if chosen is not None else "",
                "sources": [
                    {field: entry[field] for field in ("key", "label", "kind", "present", "size")}
                    for entry in sources
                ],
                "node": _run_nodes(self.db, run),
                "truncated": bool(raw_offset is None and offset_value > 0),
                "artifact": str(path_obj) if path_obj is not None else "",
            }
            return APIResponse(
                200, json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
            )

        # ---- Discovery & Scheduler ----
        if path == "/api/discovery/track" and method in {"GET", "PUT"}:
            return self._discovery_track(method, data)

        if path == "/api/discovery/sources" and method in {"GET", "POST", "DELETE"}:
            sources_path = self._discovery_sources_path()
            if method == "GET":
                return APIResponse(200, discovery_sources.describe(sources_path))
            actor = str(data.get("actor") or "operator")
            if method == "POST":
                record = discovery_sources.add_source(
                    self.db,
                    sources_path,
                    str(data.get("kind") or ""),
                    str(data.get("value") or ""),
                    actor=actor,
                )
                return APIResponse(201, {"source": record})
            record = discovery_sources.remove_source(
                self.db, sources_path, str(data.get("id") or ""), actor=actor
            )
            return APIResponse(200, {"removed": True, "source": record})

        if method == "POST" and path == "/api/discovery/run":
            mode = str(data.get("mode") or "sweep").strip().lower()
            if mode not in {"sweep", "targeted"}:
                raise ValueError("mode must be 'sweep' or 'targeted'")
            context = str(data.get("context") or data.get("focus_hint") or "")
            if mode == "targeted":
                if not context.strip():
                    return APIResponse(
                        400,
                        {
                            "error": "discovery_context_required",
                            "detail": "a targeted run needs a prompt, URLs, or both",
                        },
                    )
                if len(context) > 4000:
                    return APIResponse(
                        400,
                        {
                            "error": "discovery_context_too_long",
                            "detail": f"the request is {len(context)} characters; the cap is 4000",
                        },
                    )
            if self._discovery_trigger is None:
                return APIResponse(
                    503,
                    {"error": "discovery_not_configured", "detail": "no Discovery stage handler is registered"},
                )
            try:
                out = self._discovery_trigger(context=context, mode=mode)
            except ConflictError as exc:
                return APIResponse(
                    409, {"error": "discovery_running", "detail": str(exc)}
                )
            return APIResponse(200, {"ok": True, "result": out})

        if method == "POST" and path in ("/api/scheduler/pause", "/api/scheduler/resume"):
            if self.scheduler is None:
                return APIResponse(409, {"error": "scheduler_not_configured"})
            # Never attribute an unattended call to the operator, and let a
            # worker pause but not lift a pause a human set.
            actor, source = request_identity(
                data.get("actor"), data.get("source"), default_source="api"
            )
            reason = str(data.get("reason") or "").strip() or "unknown"
            client = data.get("client")
            try:
                if path.endswith("/pause"):
                    changed = self.scheduler.pause(
                        actor=actor, reason=reason, source=source, client=client
                    )
                else:
                    # The body's actor is only the refused claim recorded in a
                    # refusal, or the deploy self-resume's own name; a successful
                    # resume records the actor stored on the consumed intent.
                    changed = self.scheduler.resume(
                        intent=str(data.get("intent") or ""),
                        actor=actor,
                        reason=reason,
                        source=source,
                        client=client,
                    )
                    recorded = self.scheduler.last_change or {}
                    actor = str(recorded.get("actor") or actor)
                    source = str(recorded.get("source") or source)
            except ResumeRefusedError as exc:
                return APIResponse(
                    403,
                    {
                        "error": getattr(
                            exc, "code", "scheduler.resume_refused_missing_intent"
                        ),
                        "detail": str(exc),
                        "paused": self.scheduler.paused,
                        "changed": False,
                        "actor": actor,
                        "source": source,
                        "reason": reason,
                        "client": client,
                    },
                )
            return APIResponse(
                200,
                {
                    "paused": self.scheduler.paused,
                    "changed": changed,
                    "actor": actor,
                    "source": source,
                    "reason": reason,
                    "client": client,
                },
            )

        if method == "GET" and path == "/api/scheduler/limits":
            if self.scheduler is None:
                return APIResponse(409, {"error": "scheduler_not_configured"})
            return APIResponse(200, self._limits_payload())

        if method == "PUT" and path == "/api/scheduler/limits":
            if self.scheduler is None:
                return APIResponse(409, {"error": "scheduler_not_configured"})
            document = data.get("limits")
            if not isinstance(document, dict):
                raise ValueError("body must carry a 'limits' object")
            actor = str(data.get("actor") or "operator")
            report = self.scheduler.update_limits(document, actor=actor)
            return APIResponse(200, self._limits_payload(report))

        # ---- Scheduled tasks ----
        if method == "GET" and path == "/api/scheduled-tasks":
            fence = self._deploy_fence()
            return APIResponse(
                200,
                {
                    "tasks": [t.to_dict() for t in self.db.list_scheduled_tasks()],
                    "time_zone": self.time_zone,
                    "deploy": fence.to_dict() if fence.pending else None,
                },
            )

        if method == "POST" and path == "/api/scheduled-tasks/run":
            name = str(data.get("name") or "").strip()
            task = self.db.get_scheduled_task(name)
            if task is None:
                raise NotFoundError(f"scheduled task not found: {name!r}")
            if not task.enabled:
                raise ConflictError(f"scheduled task is disabled: {name!r}")
            if task.claim_holder:
                raise ConflictError(f"scheduled task is already running: {name!r}")
            updated = self.db.request_scheduled_run(
                name, actor=str(data.get("actor") or "operator")
            )
            return APIResponse(200, {"task": updated.to_dict()})

        if method == "POST" and path == "/api/scheduled-tasks/update":
            from zoneinfo import ZoneInfo

            from autofactory import schedules as schedule_store
            from autofactory.scheduled import TASK_SPECS, next_due

            name = str(data.get("name") or "").strip()
            task = self.db.get_scheduled_task(name)
            if task is None:
                raise NotFoundError(f"scheduled task not found: {name!r}")
            if not any(key in data for key in ("enabled", "interval_s", "at_hour")):
                raise ValueError("body must carry enabled, interval_s or at_hour")
            enabled = data.get("enabled")
            if "enabled" in data and not isinstance(enabled, bool):
                raise ValueError("'enabled' must be true or false")
            interval_s = data.get("interval_s")
            if "interval_s" in data and (
                isinstance(interval_s, bool)
                or not isinstance(interval_s, int)
                or int(interval_s) < 60
            ):
                raise ValueError("'interval_s' must be an integer of at least 60")
            at_hour = data.get("at_hour")
            if "at_hour" in data:
                try:
                    at_hour = schedule_store.parse_hour(at_hour)
                except schedule_store.ScheduleError as exc:
                    raise ValueError(str(exc)) from exc
            if interval_s is not None and at_hour is not None:
                raise ValueError("choose interval_s or at_hour, not both")
            if self.schedules_dir is None:
                raise ConflictError(
                    "this API instance has no config directory to persist schedules.toml"
                )
            actor = str(data.get("actor") or "operator")
            try:
                document = schedule_store.write_schedule(
                    schedule_store.schedules_path(self.schedules_dir),
                    name,
                    schedule_store.TaskSchedule(
                        enabled=enabled, interval_s=interval_s, at_hour=at_hour
                    ),
                    db=self.db,
                    actor=actor,
                    known=TASK_SPECS,
                )
            except schedule_store.ScheduleError as exc:
                raise ValueError(str(exc)) from exc
            merged = document[name]
            resolved_enabled = task.enabled if merged.enabled is None else merged.enabled
            resolved_interval = (
                task.interval_s if merged.interval_s is None else merged.interval_s
            )
            resolved_hour = merged.at_hour or ""
            next_run = float(task.next_run_at)
            if resolved_hour and (
                str(task.at_hour or "") != resolved_hour
                or (resolved_enabled and not task.enabled)
            ):
                next_run = next_due(
                    resolved_hour, resolved_interval, time.time(), ZoneInfo(self.time_zone)
                )
            updated = self.db.apply_scheduled_schedule(
                name,
                enabled=resolved_enabled,
                interval_s=resolved_interval,
                at_hour=resolved_hour,
                next_run_at=next_run,
                actor=actor,
            )
            return APIResponse(200, {"task": updated.to_dict()})

        # ---- Garbage collection ----
        if method == "GET" and path == "/api/gc/state":
            base = self.state_dir or self.db.db_path.parent
            store = gc.GcStore(Path(base) / gc.GC_STORE_FILE_NAME)
            latest = Path(base) / "logs" / "gc" / "gc-latest.json"
            report: Any = None
            try:
                report = json.loads(latest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report = None
            task = self.db.get_scheduled_task("gc-sweep")
            return APIResponse(
                200,
                {
                    "enabled": bool(task.enabled) if task is not None else False,
                    "open_digest": store.open_digest(),
                    "last_report": report,
                    "task": task.to_dict() if task is not None else None,
                    "available": self._gc_runner is not None,
                },
            )

        # ---- Watch ----
        if method == "GET" and path == "/api/watch":
            state = str(qs.get("state", ["open"])[0] or "").strip()
            rows = self.db.list_watch_findings(
                state=None if state in {"", "all"} else state
            )
            payload = [row.to_dict() for row in rows]
            counts: dict[str, int] = {}
            for row in payload:
                counts[str(row.get("state"))] = counts.get(str(row.get("state")), 0) + 1
                counts[str(row.get("severity"))] = (
                    counts.get(str(row.get("severity")), 0) + 1
                )
            return APIResponse(200, {"findings": payload, "counts": counts})

        if method == "POST" and path == "/api/watch/run":
            if self._watch_runner is None:
                raise ConflictError(
                    "watch runs inside autofactoryd; this API instance has no runner"
                )
            result = self._watch_runner(
                dry_run=bool(data.get("dry_run", False)),
                apply_repairs=bool(data.get("apply", False)),
            )
            body = result.to_dict() if hasattr(result, "to_dict") else result
            return APIResponse(200, body)

        if method == "POST" and path == "/api/watch/escalate":
            key = str(data.get("key") or "").strip()
            if not key:
                raise ValueError("watch escalate requires a finding key")
            if self._watch_escalator is None:
                raise ConflictError(
                    "watch escalation runs inside autofactoryd; this API instance has none"
                )
            finding = self.db.get_watch_finding(key)
            if finding is None:
                raise NotFoundError(f"watch finding not found: {key!r}")
            return APIResponse(200, self._watch_escalator(finding))

        if method == "POST" and path == "/api/gc/sweep":
            if self._gc_runner is None:
                raise ConflictError(
                    "gc sweep runs inside autofactoryd; this API instance has no runner"
                )
            dry_run = bool(data.get("dry_run", False))
            return APIResponse(200, self._gc_runner(dry_run))

        # ---- Daemon log ----
        if method == "GET" and path == "/api/logs":
            try:
                wanted = int(qs.get("lines", ["200"])[0])
            except (TypeError, ValueError):
                wanted = 200
            wanted = max(1, min(wanted, MAX_LINES))
            size = 0
            if self.log_path is not None:
                try:
                    size = self.log_path.stat().st_size
                except OSError:
                    size = 0
            return APIResponse(
                200,
                {
                    "path": str(self.log_path) if self.log_path else None,
                    "lines": read_tail(self.log_path, wanted),
                    "size": size,
                },
            )

        # ---- PRs & Export ----
        if method == "GET" and path == "/api/prs":
            items = self.db.list_items()
            queue_states = merge_queue_states(self.db)
            merge_jobs: dict[int, dict[str, Any]] = {}
            for job in items:
                if job.kind is not ItemKind.MERGE_PR:
                    continue
                state = self.db.merge_job_state(job)
                if state["pr_number"]:
                    merge_jobs[int(state["pr_number"])] = state
            prs = []
            for it in items:
                if it.kind is ItemKind.MERGE_PR:
                    # The merge job follows its source PR; it is not another PR.
                    continue
                if not (it.pr_branch or it.pr_url):
                    continue
                cached = it.spec if isinstance(it.spec, dict) else {}
                support = cached.get("support") if isinstance(cached.get("support"), dict) else {}
                artifacts = support.get("artifacts") if isinstance(support.get("artifacts"), dict) else {}
                paths = artifacts.get("paths") if isinstance(artifacts.get("paths"), list) else []
                changed = artifacts.get("changed_files")
                if not isinstance(changed, list):
                    changed = cached.get("changed_files")
                if isinstance(changed, list):
                    changed_files = len([path for path in changed if str(path).strip()])
                else:
                    changed_files = len([path for path in paths if str(path).strip()])
                no_pr_reason = str(support.get("no_pr_reason") or "").strip()
                if not it.pr_url and not no_pr_reason:
                    # Why a branch has no PR: superseded, stranded with no PR
                    # opened, or no repository change at all (the receipt is
                    # the evidence).
                    superseded = str(cached.get("superseded_by_pr") or "").strip()
                    error = support.get("pr_error") if isinstance(support.get("pr_error"), dict) else {}
                    if superseded:
                        no_pr_reason = f"superseded by PR #{superseded}"
                    elif error.get("error"):
                        no_pr_reason = (
                            f"waiting on automation: PR creation failed ({error['error']})"
                        )
                    elif changed_files:
                        no_pr_reason = (
                            "No pull request. This branch is not merged; it needs a PR "
                            "or the item must be retired."
                        )
                    else:
                        no_pr_reason = "no repository change; the receipt is the evidence"
                number = int(_pr_number(it.pr_url) or 0)
                queue = dict(queue_states.get(number) or {})
                if queue and str(cached.get("pr_state") or "").upper() == "MERGED":
                    queue["state"] = "merged"
                prs.append(
                    {
                        "item_id": it.id,
                        "title": it.title,
                        "stage": it.stage.value,
                        "status": it.status.value,
                        "pr_branch": it.pr_branch,
                        "pr_url": it.pr_url,
                        "has_pr": bool(it.pr_url),
                        "pr_number": _pr_number(it.pr_url),
                        "changed_files": changed_files,
                        "no_pr_reason": no_pr_reason,
                        "merge": merge_jobs.get(number, {}),
                        "queue": queue,
                        # Cached by the inclusion stage's gh pr view; never fetched here.
                        "pr_title": str(cached.get("pr_title") or ""),
                        "pr_state": str(cached.get("pr_state") or ""),
                        "merged_at": str(cached.get("pr_merged_at") or ""),
                        "closed_at": str(cached.get("pr_closed_at") or ""),
                    }
                )
            return APIResponse(200, {"prs": prs})

        merge_match = re.fullmatch(r"/api/prs/(\d+)/merge", path)
        if method == "POST" and merge_match:
            body = data if isinstance(data, dict) else {}
            return APIResponse(
                200,
                self.db.request_pr_merge(
                    int(merge_match.group(1)),
                    requester=str(body.get("requester") or "operator")[:80],
                ),
            )

        if path == "/api/prs/reconcile" and method in {"GET", "POST"}:
            dry_run = method == "GET"
            if method == "POST":
                dry_run = bool(data.get("dry_run", False))
            try:
                views = list_open_pull_requests(
                    gh_bin=os.environ.get("AUTOFACTORY_GH_BIN", "gh"),
                    repo_dir=self.repo_dir,
                )
            except PullRequestListError as exc:
                return APIResponse(
                    503, {"error": "pull_request_list_error", "detail": str(exc)}
                )
            lane_cap = self.scheduler.limits_report()["merge_lane_cap"]
            report = reconcile_open_pull_requests(
                self.db,
                views=views,
                lane_cap=lane_cap,
                repo_dir=self.repo_dir,
                gh_bin=os.environ.get("AUTOFACTORY_GH_BIN", "gh"),
                dry_run=dry_run,
                merge_queue_fill=bool(
                    getattr(self.scheduler, "_merge_queue_fill", True)
                ),
                merge_queue_depth=int(
                    getattr(self.scheduler, "_merge_queue_depth", 20)
                ),
                merge_batch=getattr(self.scheduler, "_merge_batch", None),
                refresh_views=lambda: list_open_pull_requests(
                    gh_bin=os.environ.get("AUTOFACTORY_GH_BIN", "gh"),
                    repo_dir=self.repo_dir,
                ),
            )
            return APIResponse(200, report)

        if method == "GET" and path == "/api/prs/live":
            urls: list[str] = []
            items_by_url: dict[str, dict[str, str]] = {}
            for it in self.db.list_items():
                if it.kind is ItemKind.MERGE_PR:
                    continue
                if not it.pr_url or it.pr_url in items_by_url:
                    continue
                urls.append(it.pr_url)
                items_by_url[it.pr_url] = {"item_id": it.id, "title": it.title, "item": it}
            checked_at = utc_now_iso()
            views, checked, errors = _live_pr_views(urls)
            rows = []
            for url in urls:
                item = items_by_url[url]["item"]
                spec = item.spec if isinstance(item.spec, dict) else {}
                row: dict[str, Any] = {
                    "pr_url": url,
                    "item_id": items_by_url[url]["item_id"],
                    "title": items_by_url[url]["title"],
                    "number": _pr_number(url),
                    "state": "",
                    "pr_title": "",
                    "merged_at": "",
                    "closed_at": "",
                    "checked_at": "",
                    "stale": False,
                    "error": "",
                }
                if url in errors:
                    row["error"] = errors[url]
                elif url in views:
                    view = views[url]
                    row["number"] = view.get("number") or row["number"]
                    row["state"] = str(view.get("state") or "")
                    row["pr_title"] = str(view.get("title") or "")
                    row["merged_at"] = str(view.get("mergedAt") or "")
                    row["closed_at"] = str(view.get("closedAt") or "")
                    row["checked_at"] = checked.get(url, "")
                else:
                    # Budget spent before this check finished: render the last
                    # confirmed state and say when it was confirmed.
                    row["state"] = str(spec.get("pr_state") or "")
                    row["pr_title"] = str(spec.get("pr_title") or "")
                    row["merged_at"] = str(spec.get("pr_merged_at") or "")
                    row["closed_at"] = str(spec.get("pr_closed_at") or "")
                    row["checked_at"] = str(spec.get("pr_checked_at") or "")
                    row["stale"] = True
                rows.append(row)
            if _flag(qs.get("persist", ["0"])[0]):
                # Keep the item cache in step with the live state so every SSR
                # surface (and later /api/prs reads) agrees on what is merged.
                for row in rows:
                    if row["error"] or row["stale"]:
                        continue
                    target = items_by_url.get(row["pr_url"], {}).get("item_id", "")
                    item = self.db.get_item(target) if target else None
                    if item is None:
                        continue
                    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
                    spec.update(
                        {
                            "pr_state": row["state"].upper(),
                            "pr_title": row["pr_title"],
                            "pr_merged_at": row["merged_at"],
                            "pr_closed_at": row["closed_at"],
                            "pr_checked_at": row["checked_at"],
                        }
                    )
                    self.db.update_item(item.id, actor="pr-sync", spec=spec)
            return APIResponse(200, {"checked_at": checked_at, "rows": rows})

        if method == "GET" and path == "/api/export":
            fmt = (qs.get("format", ["json"])[0] or "json").lower()
            if fmt == "md":
                return APIResponse(200, self.export_markdown(), content_type="text/markdown; charset=utf-8")
            return APIResponse(200, self.export_json())

        return APIResponse(404, {"error": "not_found", "detail": f"unknown endpoint {method} {path}"})

    def get_status(self, *, fresh: bool = False) -> dict[str, Any]:
        stage_counts: dict[str, int] = {}
        status_counts: dict[str, int] = {}
        track_counts: dict[str, int] = {t.value: 0 for t in Track}
        total_items = 0
        support_inflight = 0
        for row in self.db.item_rollup():
            n = int(row["n"])
            stage_counts[row["stage"]] = stage_counts.get(row["stage"], 0) + n
            status_counts[row["status"]] = status_counts.get(row["status"], 0) + n
            track_counts[row["track"]] = track_counts.get(row["track"], 0) + n
            total_items += n
            if row["track"] == Track.SUPPORT.value and row["status"] == ItemStatus.RUNNING.value:
                support_inflight += n
        pending_gates = self.db.list_gates(status=GateStatus.PENDING)
        deferred_gates = self.db.list_gates(status=GateStatus.DEFERRED)
        open_gates = [*pending_gates, *deferred_gates]
        # Resolve only the ids the dead-gate filter reads: each open gate's own
        # item and its delegated support holder, never the full item list.
        by_id = self.db.get_items_by_id(
            [gate.item_id for gate in open_gates]
            + [gates.support_item_id(gate) for gate in open_gates]
        )

        def dead(gate: Any) -> bool:
            """A pending gate whose item or support holder is already retired."""
            item = by_id.get(gate.item_id)
            if item is not None and (
                item.stage is Stage.RETIRED or item.status is ItemStatus.RETIRED
            ):
                return True
            holder_id = gates.support_item_id(gate)
            if not holder_id:
                return False
            holder = by_id.get(holder_id)
            return holder is None or (
                holder.stage is Stage.RETIRED or holder.status is ItemStatus.RETIRED
            )

        placeholder_buckets = gates.placement_buckets(
            [
                item.to_dict()
                for item in self.db.list_items(status=ItemStatus.AWAITING_APPROVAL)
            ],
            [gate.to_dict() for gate in open_gates if not dead(gate)],
        )
        gate_count = (
            len(placeholder_buckets["waiting"])
            + len(placeholder_buckets["handled"])
            + len(placeholder_buckets["repair"])
        )
        support_count = len(placeholder_buckets["technical"])
        health_snap = self.get_health(fresh=fresh)
        lease_count, fence_count = self.db.lease_counts()
        stage_state = {row["stage"]: row for row in self.db.list_stage_state()}
        return {
            "generated_at": utc_now_iso(),
            "version": __version__,
            "worktree": health_snap["worktree"],
            "scheduler_paused": self.scheduler.paused if self.scheduler is not None else False,
            "scheduler": {
                "paused": self.scheduler.paused if self.scheduler is not None else False,
                "last_change": (
                    self.scheduler.last_change if self.scheduler is not None else None
                ),
            },
            "deploy": health_snap.get("deploy"),
            # Read the files directly: a cached health snapshot can lag the
            # deploy record or remote-tip cache and disagree with the badge.
            "update_pending": self._update_pending().to_dict(),
            "pipeline_ready": self.scheduler.pipeline_ready if self.scheduler is not None else False,
            "missing_stage_handlers": (
                list(self.scheduler.missing_stage_handlers) if self.scheduler is not None else [
                    stage.value for stage in REQUIRED_PIPELINE_STAGES
                ]
            ),
            "stage_without_consumer": health.stage_without_consumer(self.db),
            "support_dispatch": bool(
                self.scheduler.support_dispatch if self.scheduler is not None else False
            ),
            # The two tick-driven discovery stages: each one's last pass, read
            # from the state the scheduler stamps (cadence guard + verdict).
            "discovery_track": {
                stage.value: stage_state.get(stage.value, {})
                for stage in (Stage.INTAKE_NEW, Stage.INTAKE_REPIN)
            },
            # The re-pin promotion policy in force: each ceiling (null when it is
            # budget-driven), where it came from, and the operator budget's
            # remaining money, which is what actually stops promotion.
            "repin_limits": (
                self.scheduler.repin_limits.effective(
                    self.scheduler.budget_state().get("remaining_usd")
                )
                if self.scheduler is not None
                else {}
            ),
            "missing_support_handlers": (
                list(self.scheduler.missing_support_handlers)
                if self.scheduler is not None
                else []
            ),
            "support_inflight": support_inflight,
            "discovery_ready": self._discovery_trigger is not None,
            "review_ready": self._review_trigger is not None,
            # False on a fresh install: every step runs on its shipped ceiling,
            # which is finite, so the board can say so instead of implying "unlimited".
            "budgets_configured": self.budgets_configured,
            "total_items": total_items,
            "gate_count": gate_count,
            # The nav badge: both intake stages are one discovery queue.
            "discovery_count": (
                stage_counts.get(Stage.INTAKE_NEW.value, 0)
                + stage_counts.get(Stage.INTAKE_REPIN.value, 0)
            ),
            "support_count": support_count,
            "shipped_recent": self.db.count_shipped(),
            "by_stage": stage_counts,
            "by_status": status_counts,
            "by_track": track_counts,
            "pending_gates": self.db.count_gates(status=GateStatus.PENDING),
            "active_leases": lease_count,
            "active_fences": fence_count,
            "open_fds": open_fd_count(),
            "fd_soft_limit": fd_soft_limit(),
            "health": {
                "unhealthy": health_snap["unhealthy"],
                "banner": health_snap["banner"],
                "worktree": health_snap["worktree"],
                "stalled_runs": len(health_snap["stalled_runs"]),
                "silent_runs": len(health_snap["silent_runs"]),
                "starved_items": len(health_snap["starved_items"]),
                "not_yet_admitted_items": len(health_snap["not_yet_admitted_items"]),
                "parked_items": len(health_snap["parked_items"]),
                "reservations": health_snap["reservations"],
                "blocking": health_snap["blocking"],
                "stuck_gates": len(health_snap["stuck_gates"]),
                "support_queue_depth": health_snap["queue"]["support_depth"],
                "queue_depth_alert": health_snap["queue"]["depth_alert"],
                # Stamped by the cached provider; absent on a bare router.
                "computed_at": health_snap.get("computed_at"),
                "cache_age_s": health_snap.get("cache_age_s"),
            },
        }

    def get_spend(self) -> dict[str, Any]:
        """The live spend window: measured spend, limits and the one document's graph."""
        return spend.spend_report(self.db, self.budget_store)

    def _budget_stopped(self) -> bool:
        try:
            state = spend.budget_state(self.db, self.budget_store.document())
        except Exception:  # noqa: BLE001 - health must never fail on the budget
            return False
        return state["status"] == "stop"

    def get_health(self, *, fresh: bool = False) -> dict[str, Any]:
        """Stalled runs, starved items, stuck gates, the worktree state, and supervisor actions."""
        if self._health_provider is not None:
            snap = dict(
                self._health_provider(fresh=fresh) if fresh else self._health_provider()
            )
        else:
            cfg = SchedulerConfig()
            snap = health.snapshot(
                self.db,
                paused=bool(self.scheduler.paused if self.scheduler is not None else False),
                stall_silence_s=cfg.stall_silence_s,
                queue_starve_s=cfg.queue_starve_s,
                support_queue_alert_depth=cfg.support_queue_alert_depth,
                gate_stuck_s=cfg.gate_stuck_s,
                support_verification_boot=cfg.support_verification_boot,
                budget_stopped=self._budget_stopped(),
                scheduler_limits=(
                    self.scheduler.limits_report() if self.scheduler is not None else None
                ),
                deploy_fence=(
                    self.scheduler.deploy_fence() if self.scheduler is not None else None
                ),
                update_pending=self._update_pending().to_dict(),
                skip_reasons=(
                    self.scheduler.skip_reasons if self.scheduler is not None else None
                ),
            )
        worktree = self.worktree
        snap["worktree"] = worktree
        tracked_dirty = worktree.get("tracked_dirty")
        if tracked_dirty is None:
            tracked_dirty = worktree.get("state") == "dirty"
        if tracked_dirty:
            count = worktree.get("tracked_count", worktree.get("count", 0))
            warning = (
                f"running from a worktree with {count} tracked uncommitted file(s) "
                f"(HEAD {worktree['head'] or 'unknown'}); "
                "a restart may load half-landed code"
            )
            snap["banner"] = f"{snap['banner']}; {warning}" if snap.get("banner") else warning
        return snap

    def get_fleet(self) -> dict[str, Any]:
        nodes = [n.to_dict() for n in self.db.list_nodes()]
        gaps = self.db.list_gaps()
        leases = [
            self._fence_row(le, gaps) if le.purpose is LeasePurpose.FENCE else le.to_dict()
            for le in self.db.list_active_leases()
        ]
        now = time.time()
        if self.leases is not None:
            pending = self.leases.pending_reservations(now=now)
            blocking = {
                reservation.id: self.leases.blocking_nodes(reservation)
                for reservation in pending
            }
        else:
            # No manager wired (bare router): expire-only view, still ranked.
            pending = sorted(
                (
                    reservation
                    for reservation in self.db.list_reservations()
                    if reservation.fence or reservation.expires_at > now
                ),
                key=reservation_priority,
            )
            blocking = {reservation.id: [] for reservation in pending}
        positions = {reservation.id: index + 1 for index, reservation in enumerate(pending)}
        reservations = []
        for reservation in sorted(
            self.db.list_reservations(),
            key=lambda row: positions.get(row.id, len(positions) + 1),
        ):
            row = reservation.to_dict()
            row["position"] = positions.get(reservation.id, 0)
            row["blocking_nodes"] = blocking.get(reservation.id, [])
            reservations.append(row)
        audit = [a.to_dict() for a in self.db.list_fence_audit_log()[-50:]]
        return {
            "nodes": nodes,
            "leases": leases,
            "reservations": reservations,
            "fence_audit_log": audit,
        }

    @staticmethod
    def _node_wait_reason(
        item: Any,
        blocked_by: list[dict[str, Any]],
        node_gates: list[Any],
        readiness: str,
        *,
        hold: str = "",
    ) -> str:
        """One plain sentence explaining what this node waits on, if anything."""
        if blocked_by:
            names = ", ".join(f"“{row['title']}”" for row in blocked_by[:2])
            more = " and more" if len(blocked_by) > 2 else ""
            return f"Waiting for {names}{more} to finish."
        if node_gates:
            first = node_gates[0]
            label = first.gate_type.value.replace("_", " ")
            state = gates.gate_state(first)
            if gates.gate_tier(first) >= 3 or state == "escalated":
                return f"Blocked: waiting for your decision on the {label}."
            return f"Waiting on the {label} — the factory is handling it ({state})."
        if hold:
            return hold
        status = item.status.value
        if status == "blocked":
            return f"Blocked: {item.last_error_sig or 'the last run failed'}."
        if status == "parked":
            return "Paused by the operator."
        if status == "running":
            return "Running now."
        if status == "troubleshooting":
            return "Diagnosing a failed attempt."
        if status == "awaiting_approval":
            return "Waiting for a decision."
        if readiness == "shipped":
            return "Shipped."
        if readiness == "shippable":
            return "Ready to ship."
        return "Queued for the next free slot."

    def _build_graph(self) -> dict[str, Any]:
        items = self.db.list_items()
        by_id = {it.id: it for it in items}
        active_leases = self.db.list_active_leases()
        lease_by_item = {le.item_id: le.to_dict() for le in active_leases if le.item_id}
        pending_gates = self.db.list_gates(status=GateStatus.PENDING)
        gates_by_item: dict[str, list[dict[str, Any]]] = {}
        for g in pending_gates:
            gates_by_item.setdefault(g.item_id, []).append(g.to_dict())
        # Deferred gates pause an item too; the DAG explains both flavours.
        waiting_gates_by_item: dict[str, list[Any]] = {}
        for g in [*pending_gates, *self.db.list_gates(status=GateStatus.DEFERRED)]:
            waiting_gates_by_item.setdefault(g.item_id, []).append(g)

        dependencies = self.db.list_dependencies()
        blockers_of: dict[str, list[str]] = {}
        downstream: dict[str, list[str]] = {}
        for dep in dependencies:
            blockers_of.setdefault(dep.blocked_id, []).append(dep.blocker_id)
            downstream.setdefault(dep.blocker_id, []).append(dep.blocked_id)

        # Kahn topological order over the dependency DAG (the DB rejects cycles; a
        # corrupt cycle leaves its members and their followers with an empty chain).
        indegree = {item_id: 0 for item_id in by_id}
        for blocked_id, blocker_ids in blockers_of.items():
            indegree[blocked_id] = len(blocker_ids)
        ready = deque(item_id for item_id, degree in indegree.items() if degree == 0)
        topo_order: list[str] = []
        while ready:
            node_id = ready.popleft()
            topo_order.append(node_id)
            for successor in downstream.get(node_id, []):
                indegree[successor] -= 1
                if indegree[successor] == 0:
                    ready.append(successor)

        # Longest unresolved-blocker chain ending at each node, blocker estimates included.
        chain_hours: dict[str, float] = {}
        chain_ids: dict[str, list[str]] = {}
        for node_id in topo_order:
            item = by_id[node_id]
            hours = float(item.estimate_h)
            ids: list[str] = []
            for blocker_id in blockers_of.get(node_id, []):
                blocker = by_id.get(blocker_id)
                if blocker is None or blocker.stage in TERMINAL_STAGES:
                    continue
                if blocker_id not in chain_hours:
                    continue
                candidate = float(item.estimate_h) + chain_hours[blocker_id]
                if candidate > hours:
                    hours = candidate
                    ids = chain_ids[blocker_id] + [blocker_id]
            chain_hours[node_id] = hours
            chain_ids[node_id] = ids

        # Terminal items are omitted from the board graph: it shows live work only.
        # They stay countable through ``omitted_terminal`` and the Shipped drain.
        live_items = [it for it in items if it.stage not in TERMINAL_STAGES]
        active_ids = {it.id for it in live_items}
        # Troubleshooting attempts are counted from daemon events, not columns.
        ts_events = self.db.list_events(limit=5000)
        ts_attempts: dict[str, int] = {}
        for event in ts_events:
            if event.entity_type == "item" and event.event_type == "troubleshooting.started":
                ts_attempts[event.entity_id] = ts_attempts.get(event.entity_id, 0) + 1

        # Active items with no active downstream dependent drain straight into Shipped.
        leaves = active_ids - {
            dep.blocker_id
            for dep in dependencies
            if dep.blocker_id in active_ids and dep.blocked_id in active_ids
        }

        # The scheduler's last tick decided, per item, why a rankable card did
        # not start; surface that same decision with its numbers.
        holds: dict[str, str] = {}
        if self.scheduler is not None and self.scheduler.skip_reasons:
            skip_reasons = self.scheduler.skip_reasons
            cap_report = self.scheduler.limits_report()
            for it in live_items:
                reason = skip_reasons.get(it.id, "")
                if reason and it.status is ItemStatus.QUEUED:
                    hold = health.explain_dispatch_hold(
                        self.db, it, reason, limits_report=cap_report
                    )
                    if hold:
                        holds[it.id] = hold

        ceilings = {it.id: estimates.item_budget(it) for it in live_items}
        nodes = []
        for it in live_items:
            w = compute_item_weight(self.db, it, items_by_id=by_id)
            ladder = TRACK_STAGES[it.track]
            if Stage.DONE in ladder:
                remaining = ladder.index(Stage.DONE) - ladder.index(it.stage)
            else:
                # A discovery card's remaining work is the promotion plus the
                # production ladder from the stage it lands on.
                production = TRACK_STAGES[Track.PRODUCTION]
                remaining = (
                    production.index(Stage.DONE)
                    - production.index(Stage.FIT_ASSESSMENT)
                    + 1
                )
            blocked_by = [
                {
                    "id": by_id[blocker_id].id,
                    "title": by_id[blocker_id].title,
                    "stage": by_id[blocker_id].stage.value,
                    "status": by_id[blocker_id].status.value,
                }
                for blocker_id in blockers_of.get(it.id, [])
                if blocker_id in by_id and by_id[blocker_id].stage not in TERMINAL_STAGES
            ]
            waiting_gate: dict[str, Any] | None = None
            node_gates = waiting_gates_by_item.get(it.id, [])
            if node_gates:
                first_gate = node_gates[0]
                is_technical = (
                    gates.classify_gate(first_gate) == "technical"
                    and gates.gate_tier(first_gate) < 3
                )
                waiting_gate = {
                    "id": first_gate.id,
                    "gate_type": first_gate.gate_type.value,
                    "status": gates.gate_state(first_gate),
                    "href": (
                        f"/board/support/#gate-{first_gate.id}"
                        if is_technical
                        else f"/board/gates/#gate-{first_gate.id}"
                    ),
                }
            readiness = (
                "blocked" if blocked_by else ("shippable" if it.id in leaves else "ready")
            )
            nodes.append(
                {
                    "id": it.id,
                    "kind": "item",
                    "source": it.source.value,
                    "title": fold_support_title(it.title),
                    "track": it.track.value,
                    "stage": it.stage.value,
                    "status": it.status.value,
                    "readiness": readiness,
                    "blocked_by": blocked_by,
                    "waiting_gate": waiting_gate,
                    "wait_reason": self._node_wait_reason(
                        it, blocked_by, node_gates, readiness, hold=holds.get(it.id, "")
                    ),
                    "target_lane": it.target_lane,
                    "priority_tier": it.priority_tier,
                    "estimate_h": it.estimate_h,
                    "allowed_h": ceilings[it.id]["allowed_h"],
                    "budget_usd": ceilings[it.id]["allowed_usd"],
                    "weight": round(w.weight, 3),
                    "node_cost": it.node_cost,
                    "retry_count": it.retry_count,
                    "last_error_sig": it.last_error_sig,
                    "troubleshooting_attempts": ts_attempts.get(it.id, 0),
                    "active_lease": lease_by_item.get(it.id),
                    "pending_gates": gates_by_item.get(it.id, []),
                    "drain": {"stage": Stage.DONE.value, "remaining_states": remaining},
                    "critical_path": {
                        "ids": chain_ids.get(it.id, []),
                        "hours": chain_hours.get(it.id, float(it.estimate_h)),
                    },
                }
            )
        item_totals = {it.id: estimates.item_totals(self.db, it) for it in live_items}
        source_totals: dict[ItemSource, list[dict[str, Any]]] = {}
        for it in live_items:
            source_totals.setdefault(it.source, []).append(item_totals[it.id])
        for source in ItemSource:
            rows = source_totals.get(source, [])
            if not rows:
                continue
            sums = estimates.sum_totals(rows)
            nodes.append(
                {
                    "id": f"source:{source.value}",
                    "kind": "source",
                    "label": source.value.capitalize(),
                    "source": source.value,
                    "count": sums["count"],
                    "estimate_h": sums["estimate_h"],
                    "recorded_h": sums["recorded_h"],
                    "recorded_usd": sums["recorded_usd"],
                    "estimate": estimates.estimate_line(sums),
                }
            )
        shipped = self.db.list_shipped(within_days=7)
        drain = estimates.sum_totals(
            estimates.item_totals(self.db, it) for it in shipped
        )
        nodes.append(
            {
                "id": "drain:shipped",
                "kind": "drain",
                "label": "Shipped",
                "count": drain["count"],
                "estimate_h": drain["estimate_h"],
                "recorded_h": drain["recorded_h"],
                "recorded_usd": drain["recorded_usd"],
                "window_days": 7,
                "estimate": estimates.estimate_line(drain),
            }
        )
        machines = [
            {
                "track": track.value,
                "label": track.value.capitalize(),
                "states": [stage.value for stage in TRACK_STAGES[track]],
                "terminal": [
                    stage.value for stage in TRACK_STAGES[track] if stage in TERMINAL_STAGES
                ],
            }
            for track in Track
        ]
        edges: list[dict[str, Any]] = [
            {
                "blocker_id": f"source:{it.source.value}",
                "blocked_id": it.id,
                "kind": "flow",
            }
            for it in live_items
        ]
        edges.extend(
            {
                "blocker_id": dep.blocker_id,
                "blocked_id": dep.blocked_id,
                "kind": "blocker",
            }
            for dep in dependencies
            if dep.blocker_id in active_ids and dep.blocked_id in active_ids
        )
        edges.extend(
            {"blocker_id": it.id, "blocked_id": "drain:shipped", "kind": "flow"}
            for it in live_items
            if it.id in leaves
        )
        nodes, edges, unreachable = dag.place(nodes, edges)
        nodes.sort(key=lambda node: str(node.get("id") or ""))
        edges.sort(
            key=lambda edge: (
                str(edge.get("blocker_id") or ""),
                str(edge.get("blocked_id") or ""),
                str(edge.get("kind") or ""),
            )
        )
        return {
            "machines": machines,
            "nodes": nodes,
            "edges": edges,
            "item_count": len(items),
            "omitted_terminal": len(items) - len(live_items),
            "unreachable": unreachable,
        }

    def board_gate_cache(self) -> dict[str, dict[str, Any]]:
        """Published unscoped gate payloads keyed by id; empty on a cold cache."""
        snap = self._board_snap
        return snap["gates"] if snap is not None else {}

    def board_snapshot_cached(self) -> dict[str, Any]:
        """The published board snapshot; a cold cache builds the graph once."""
        snap = self._board_snap
        if snap is not None:
            return snap
        graph = self._build_graph()
        with self._board_lock:
            if self._board_snap is None:
                self._board_snap = {"graph": graph, "gates": {}}
            return self._board_snap

    def board_page_cached(self) -> dict[str, Any] | None:
        """Tick-published status/spend for the board chrome; None on a cold cache.

        The returned payload is the published snapshot: callers read it and
        never mutate it.
        """
        snap = self._board_snap
        if snap is None or "status" not in snap:
            return None
        page = {"status": snap["status"]}
        if "spend" in snap:
            page["spend"] = snap["spend"]
        return page

    def refresh_board_snapshot(self) -> dict[str, Any]:
        """Rebuild the graph, gates and board chrome, then publish them.

        Called from the scheduler tick (off the request thread) and explicitly
        by tests; a request never rebuilds an already-published snapshot.
        """
        graph = self._build_graph()
        gates = {
            payload["id"]: payload
            for payload in self._filter_gates(
                self.db.list_gates(),
                class_filter=None,
                active=False,
                include_resolved=True,
                cache={},
            )
        }
        # The board chrome reads these on every render; build them with the rest
        # of the snapshot so the request path stays a dict read. A failure keeps
        # the graph published (the view falls back to the live route).
        page: dict[str, Any] = {}
        try:
            page["status"] = self.get_status()
        except Exception:  # noqa: BLE001 - a derived cache must not drop the graph
            logging.getLogger(__name__).exception("board status snapshot failed")
        try:
            page["spend"] = self.get_spend()
        except Exception:  # noqa: BLE001 - a daemon without spend keeps the graph
            logging.getLogger(__name__).exception("board spend snapshot failed")
        snap = {"graph": graph, "gates": gates, **page}
        with self._board_lock:
            self._board_snap = snap
        return snap

    def invalidate_board_snapshot(self) -> None:
        """Drop the published snapshot; the next read or tick rebuilds it.

        Production reads never take this path (writes refresh and the tick
        republishes); tests that seed the DB behind the API use it to keep one
        test from observing another test's rows.
        """
        with self._board_lock:
            self._board_snap = None

    def get_graph(self) -> dict[str, Any]:
        # Serve the published graph as-is: the board view decorates copies of its
        # nodes, and every other caller only reads or serializes it.
        return self.board_snapshot_cached()["graph"]

    def export_json(self) -> dict[str, Any]:
        return {
            "status": self.get_status(),
            "items": [it.to_dict() for it in self.db.list_items(include_dismissed=True)],
            "dependencies": [d.to_dict() for d in self.db.list_dependencies()],
            "gates": [g.to_dict() for g in self.db.list_gates()],
            "fleet": self.get_fleet(),
            "receipts": [r.to_dict() for r in self.db.list_receipts()],
        }

    def export_markdown(self) -> str:
        st = self.get_status()
        lines = [
            f"# Autofactory Snapshot ({st['generated_at']})",
            "",
            f"- Items: {st['total_items']} | Pending gates: {st['pending_gates']} | Active leases: {st['active_leases']} (fences: {st['active_fences']})",
            f"- Scheduler paused: {st['scheduler_paused']}",
            "",
            "## Pipeline Queue",
            "| ID | Title | Source | Track | Stage | Status | Tier | Nodes | Est(h) |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        deploy = st.get("deploy") or {}
        if deploy.get("error"):
            lines.insert(4, f"- Deploy fence error: {deploy['error']}")
        elif deploy:
            lines.insert(
                4,
                "- Update pending: deployed "
                f"{str(deploy.get('deployed_head') or '')[:12]}, "
                f"main {str(deploy.get('main_head') or '')[:12]}",
            )
        for it in self.db.list_items():
            lines.append(
                f"| `{it.id}` | {it.title} | `{it.source.value}` | `{it.track.value}` | `{it.stage.value}` | `{it.status.value}` | {it.priority_tier} | {it.node_cost} | {it.estimate_h:.1f} |"
            )
        gates = self.db.list_gates(status=GateStatus.PENDING)
        if gates:
            lines.extend(["", "## Pending Approval Gates", "| Gate ID | Item | Type | Summary |", "|---|---|---|---|"])
            for g in gates:
                lines.append(f"| `{g.id}` | `{g.item_id}` | `{g.gate_type.value}` | {g.summary} |")
        return "\n".join(lines) + "\n"

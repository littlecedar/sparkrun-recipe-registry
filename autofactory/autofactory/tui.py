"""Live queue viewer: a Textual app over the loopback autofactoryd HTTP API.

Optional dependency (the ``tui`` extra). Every HTTP call runs on a Textual
thread worker so the UI never blocks; the UI thread only renders snapshots.
All human text is Rich ``Text`` -- never JSON -- and every string the daemon
sent is control-character stripped before it is drawn.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import math
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
from urllib.parse import quote

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Footer, Header, Input, RichLog, Select, Static

from autofactory import budgetpage, receiptlog, rolepage
from autofactory.cli import CLIError, FactoryClient
from autofactory.config import default_state_dir
from autofactory.db import FactoryDB
from autofactory.limits import STAGE_LIMIT_KEYS, TRACK_LIMIT_KEYS
from autofactory.models import HOLDING_STAGE_VALUES, display_support_title
from autofactory.webdjango.cards import (
    GATE_KICKERS,
    decision_rows,
    stage_progress,
    status_tone,
)
from autofactory.webdjango.labels import (
    human_gate_type,
    human_stage,
    human_status,
    human_track,
)

TERMINAL_STATUSES = frozenset({"done", "retired"})
RUNNING_STATUSES = frozenset({"running", "troubleshooting"})
TONE_STYLES = {
    "running": "green",
    "queued": "cyan",
    "awaiting": "yellow",
    "blocked": "red",
    "troubleshooting": "magenta",
    "done": "dim",
}
WIDE_TERMINAL = 100
# One tick drives every snapshot; an endpoint is fetched only when its own
# interval is due, and a failure backs off only that endpoint.
POLL_INTERVALS = {"items": 5.0, "health": 5.0, "limits": 10.0, "status": 15.0}
TICK_SECONDS = 2.0
QUEUE_STALE_SECONDS = 10.0
VERDICT_STYLES = {
    "quiet": "green",
    "dead": "red",
    "node_down": "yellow",
    "unresolvable": "yellow",
}

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def at_the_end(log: RichLog) -> bool:
    """True when *log* sits at its end; one row of slack for a fractional scroll."""
    return log.max_scroll_y - log.scroll_y < 1.0


def clean(value: Any, limit: int = 400) -> str:
    """Single-line, control-character-free text for anything the daemon sent."""
    text = _CONTROL.sub("", str(value if value is not None else ""))
    text = text.replace("\n", " ").replace("\r", " ")
    return text[:limit]


def clean_block(value: Any, limit: int = 2000) -> str:
    """Multiline text with control characters stripped; newlines kept."""
    text = _CONTROL.sub("", str(value if value is not None else "")).replace("\r", "")
    return text[:limit]


def default_resume_db_path() -> Path:
    """The daemon's database beside the state dir the receipts view already reads."""
    return default_state_dir() / "factory.db"


def mint_resume_intent(db_path: Path | str, *, actor: str = "tui", source: str = "tui") -> str:
    """Mint the one-time token the resume endpoint consumes, from the TUI process.

    No API route mints one: the row is written straight to the daemon's database,
    so an unattended request has nothing to spend.
    """
    db = FactoryDB(db_path)
    try:
        return str(db.mint_resume_intent(actor=actor, source=source)["token"])
    finally:
        db.close()


def age_text(created_at: Any, now: float | None = None) -> str:
    """Compact age of an item: 42s, 7m, 3h 10m, 2d 04h."""
    text = str(created_at or "").strip()
    if not text:
        return ""
    try:
        started = datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return ""
    seconds = max(0, int((time.time() if now is None else now) - started))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600:02d}h"


def human_wait_reason(reason: Any, titles: dict[str, str] | None = None) -> str:
    """Turn a health ``waiting_reason`` token into one plain sentence."""
    text = clean(reason, 200)
    known = titles or {}
    if not text:
        return ""
    if text == "scheduler_paused":
        return "the scheduler is paused"
    if text == "deploy_pending":
        return "the deployed code is behind main (update pending)"
    if text == "waiting_for_free_slot":
        return "waiting for a free worker slot"
    if text.startswith("retry_backoff:"):
        return f"retry backoff, {text.split(':', 1)[1]} left"
    if text.startswith("unresolved_gate:"):
        return "waiting on your decision — the card below has it"
    if text.startswith("blocked_by:"):
        ids = [part for part in text.split(":", 1)[1].split(",") if part]
        names = [known.get(item_id, item_id) for item_id in ids]
        return "blocked by " + ", ".join(names)
    if text.startswith("waiting_behind:"):
        item_id = text.split(":", 1)[1]
        return "waiting behind " + known.get(item_id, item_id)
    return text.replace("_", " ")


def group_items(items: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Queue groups in the viewer's labelled order; terminal items never appear."""
    live = [item for item in items if str(item.get("status")) not in TERMINAL_STATUSES]
    groups: list[tuple[str, Callable[[dict[str, Any]], bool]]] = [
        ("Needs you", lambda it: it.get("status") == "awaiting_approval"),
        ("Running", lambda it: it.get("status") in RUNNING_STATUSES),
        (
            "Queued",
            lambda it: it.get("status") == "queued"
            and it.get("stage") not in HOLDING_STAGE_VALUES,
        ),
        ("Held", lambda it: it.get("status") in {"blocked", "parked"}),
        ("Discovery hold", lambda it: it.get("stage") in HOLDING_STAGE_VALUES),
    ]
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for label, predicate in groups:
        members = [item for item in live if predicate(item)]
        if members:
            out.append((label, members))
    return out


# The three discovery stages, in ladder order; the scout is the scheduled row.
DISCOVERY_STAGE_KEYS: tuple[str, ...] = ("scout", "intake_new", "intake_repin")

# The discovery screen's table, in drawn order. The policy columns are exactly the
# fields each stage's schema can store, so every drawn cell is one editable knob.
TRACK_COLUMNS: tuple[tuple[str, str], ...] = (
    ("stage", "Stage"),
    ("enabled", "Enabled"),
    ("cadence", "Cadence"),
    ("per_tick", "Per tick"),
    ("per_day", "Per day"),
    ("max_in_flight", "In flight"),
    ("min_age_s", "Min age"),
    ("last", "Last pass"),
    ("depth", "Depth"),
)


def limit_row_specs() -> list[tuple[str, str, str, bool]]:
    """(section, key, label, editable) for every cap row, overall first.

    The discovery rows are read-only: nothing on that track dispatches, so its
    track cap can never bind, and its stages' ceilings live in the stage-policies
    document the discovery screen (d) writes -- one edit path per setting.
    """
    rows = [
        ("top", "max_parallel_runs", "Overall", True),
        ("top", "merge_repair", "Merge repairs", True),
        ("top", "merge_lane_cap", "Merge lane", True),
    ]
    for track in TRACK_LIMIT_KEYS:
        rows.append(("tracks", track, f"Track: {human_track(track)}", track != "discovery"))
    for stage in DISCOVERY_STAGE_KEYS:
        rows.append(("discovery", stage, f"Stage: {human_stage(stage)}", False))
    for stage in STAGE_LIMIT_KEYS:
        rows.append(("stages", stage, f"Stage: {human_stage(stage)}", True))
    return rows


_OPTIONAL_TOP_KEYS = frozenset({"merge_repair", "merge_lane_cap"})


def resolve_cap(
    report: dict[str, Any], doc: dict[str, Any], section: str, key: str
) -> int | None:
    """The effective cap a merged limits document produces for one row."""
    if section == "discovery":
        # Discovery rows are read-only; they never enter the caps document.
        return None
    if section == "top":
        if key in doc:
            return doc[key]
        fallback = report.get(key)
        # merge_repair and merge_lane_cap are optional: absent or null is unlimited.
        return fallback if fallback is not None or key in _OPTIONAL_TOP_KEYS else 1
    if section == "tracks":
        fallback = (report.get("tracks") or {}).get(key, 0)
        return int((doc.get("tracks") or {}).get(key, fallback))
    return (doc.get("stages") or {}).get(key)


def cap_text(value: int | None, key: str | None = None) -> str:
    if value is None:
        return "unlimited" if key in _OPTIONAL_TOP_KEYS else "no cap"
    return str(value)


def cap_changes(
    report: dict[str, Any], before_doc: dict[str, Any], after_doc: dict[str, Any]
) -> list[str]:
    """Plain sentences for each cap the pending document changes."""
    changes: list[str] = []
    for section, key, label, _editable in limit_row_specs():
        before = resolve_cap(report, before_doc, section, key)
        after = resolve_cap(report, after_doc, section, key)
        if before != after:
            changes.append(f"{label}: {cap_text(before, key)} → {cap_text(after, key)}")
    return changes


def progress_bar(percent: Any, width: int = 18) -> str:
    try:
        filled = max(0, min(width, round(width * float(percent) / 100.0)))
    except (TypeError, ValueError):
        filled = 0
    return "█" * filled + "░" * (width - filled)


def state_text(item: dict[str, Any]) -> Text:
    status = str(item.get("status") or "")
    tone = status_tone(status)
    return Text(clean(human_status(status), 40), style=TONE_STYLES.get(tone, ""))


def _evict_message(item: dict[str, Any], preview: dict[str, Any]) -> str:
    """The confirmation text: exactly what the POST will do, from the preview."""
    turn = preview.get("turn") or {}
    cost_usd = float(turn.get("cost_usd") or 0.0)
    minutes = max(int(turn.get("time_s") or 0), 0) // 60
    hours, rest = divmod(minutes, 60)
    case_id = clean(preview.get("case_id"), 60)
    case_note = "folds into the open case" if preview.get("case_exists") else "new"
    return (
        f"Evict {clean(item.get('title'), 80)} to the resolver?\n"
        f"{clean(human_track(item.get('track')), 40)} · "
        f"{clean(human_stage(item.get('stage')), 40)} · "
        f"{clean(human_status(item.get('status')), 40)}\n"
        f"case: {case_id} ({case_note})\n"
        f"resolver turn ceiling: ${cost_usd:.2f} and {hours}h{rest:02d}m per turn "
        "(budget step resolver); iterates until verified, rejected, or a ceiling "
        "opens an owner card\n"
        "parks until the case's fix deploys, then requeues\n"
        "undo: cancel the case card, then retry"
    )


class FactoryTui(App[None]):
    """The viewer: one queue screen, modal detail/log/limits/confirm screens."""

    TITLE = "autofactory queue"
    BINDINGS = [Binding("q", "quit", "Quit")]
    CSS = """
    Screen { layout: vertical; }
    #health { height: 1; text-overflow: ellipsis; padding: 0 1; }
    DataTable { height: 1fr; }
    #receipt-table { height: 10; }
    #receipt-state { height: auto; padding: 0 1; }
    #log-head { height: auto; padding: 0 1; }
    RichLog { height: 1fr; }
    .box { border: round $accent; background: $surface; padding: 1 2; }
    ConfirmScreen { align: center middle; }
    LimitsScreen { align: center middle; }
    BudgetsScreen { align: center middle; }
    RolesScreen { align: center middle; }
    AutonomyScreen { align: center middle; }
    DetailScreen { align: center middle; }
    #confirm-box { width: 72; max-width: 96%; height: auto; }
    #limits-box { width: 80; max-width: 98%; height: 90%; }
    #limits-table { height: 1fr; }
    #budget-box { width: 96%; max-width: 140; height: 88%; }
    #budget-table { height: 1fr; }
    #budget-head, #budget-status { height: auto; }
    #roles-box { width: 96%; max-width: 140; height: 88%; }
    #roles-rows { height: 1fr; }
    #roles-head, #roles-errors, #roles-status { height: auto; }
    .roles-section { text-style: bold; padding: 1 0 0 0; }
    .roles-row { height: auto; }
    .roles-label { width: 1fr; height: auto; }
    RolesScreen Select { width: 42; }
    #autonomy-box { width: 96%; max-width: 140; height: 88%; }
    #autonomy-table { height: 1fr; }
    #detail-box { width: 90%; max-width: 120; height: 88%; }
    """

    def __init__(
        self,
        base_url: str,
        receipt_roots: list[Path] | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        super().__init__()
        self.client = FactoryClient(base_url)
        # The daemon's receipt artifacts are files beside its state dir, not an API:
        # the viewer reads them directly (see autofactory.receiptlog).
        self.receipt_roots = list(receipt_roots or [default_state_dir() / "receipts"])
        # Resume intents are minted here, never over the API; this is the same
        # daemon-local database the browser board writes to.
        self.db_path = Path(db_path) if db_path is not None else default_resume_db_path()
        self.items: list[dict[str, Any]] = []
        self.health: dict[str, Any] = {}
        self.status: dict[str, Any] = {}
        self.limits: dict[str, Any] = {}
        # One error per endpoint: a health success must not hide a failed items
        # poll. Insertion order is recency, so the last value is the newest.
        self.errors: dict[str, str] = {}
        self.offline = False
        self._unreachable: set[str] = set()
        self._failures: dict[str, int] = {}
        self._next_poll: dict[str, float] = {}
        self._items_ok_at = time.monotonic()
        self._confirm_action: Callable[[], None] | None = None

    @property
    def error_text(self) -> str:
        """The newest endpoint error; the header shows one line."""
        return next(reversed(self.errors.values()), "")

    # ---- lifecycle ----
    def on_mount(self) -> None:
        self.push_screen(QueueScreen())
        self.refresh_all()
        self.set_interval(TICK_SECONDS, self._tick)

    # ---- cross-thread plumbing ----
    def _ui(self, callback: Callable[..., Any], *args: Any) -> None:
        """Run a worker's result on the UI thread; drop it during shutdown."""
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:
            pass

    def _tick(self) -> None:
        """Fetch what is due; do nothing while a modal covers the queue."""
        if self.screen is not self._queue_screen():
            return
        for group, interval in POLL_INTERVALS.items():
            if time.monotonic() >= self._next_poll.get(group, 0.0):
                self.refresh_group(group)

    # ---- snapshots and errors ----
    def refresh_all(self) -> None:
        for group in POLL_INTERVALS:
            self.refresh_group(group)

    def refresh_group(self, group: str) -> None:
        self._next_poll[group] = time.monotonic() + POLL_INTERVALS[group]
        getattr(self, f"fetch_{group}")()

    def refresh_items(self) -> None:
        self.refresh_group("items")

    def refresh_health(self) -> None:
        self.refresh_group("health")

    def refresh_status(self) -> None:
        self.refresh_group("status")

    def refresh_limits(self) -> None:
        self.refresh_group("limits")

    def _succeed(self, group: str) -> None:
        self.errors.pop(group, None)
        self._unreachable.discard(group)
        self._failures.pop(group, None)
        self.offline = bool(self._unreachable)
        if group == "items":
            self._items_ok_at = time.monotonic()
        self._refresh_chrome()

    def _fail(self, group: str, exc: CLIError) -> None:
        if exc.status is None:
            message = f"Cannot reach autofactoryd at {self.client.base_url}"
            self._unreachable.add(group)
        else:
            message = f"Error: {clean(exc.detail or str(exc), 300)}"
            self._unreachable.discard(group)
        # Re-insert so the header shows the newest failure, and back off only
        # this endpoint: a broken limits route must not silence the queue.
        self.errors.pop(group, None)
        self.errors[group] = message
        self.offline = bool(self._unreachable)
        failures = self._failures.get(group, 0) + 1
        self._failures[group] = failures
        self._next_poll[group] = time.monotonic() + min(
            30.0, 5.0 * float(2 ** min(failures - 1, 3))
        )
        self._refresh_chrome()

    def _refresh_chrome(self) -> None:
        screen = self._queue_screen()
        if screen is not None:
            screen.refresh_chrome()

    def _queue_screen(self) -> QueueScreen | None:
        for screen in self.screen_stack:
            if isinstance(screen, QueueScreen):
                return screen
        return None

    def _titles(self) -> dict[str, str]:
        return {
            str(item.get("id")): clean(display_support_title(str(item.get("title") or "")), 80)
            for item in self.items
            if item.get("id")
        }

    def _apply_items(self, payload: dict[str, Any]) -> None:
        self.items = list(payload.get("items") or [])
        screen = self._queue_screen()
        if screen is not None:
            screen.render_queue()
            screen.refresh_chrome()

    def _apply_health(self, payload: dict[str, Any]) -> None:
        self.health = payload
        self._refresh_chrome()

    def _apply_status(self, payload: dict[str, Any]) -> None:
        self.status = payload
        self._refresh_chrome()

    def _apply_limits(self, payload: dict[str, Any]) -> None:
        self.limits = payload

    # ---- workers: snapshots ----
    @work(thread=True, exclusive=True, group="items")
    def fetch_items(self) -> None:
        try:
            payload = self.client.request("GET", "/api/items")
        except CLIError as exc:
            self._ui(self._fail, "items", exc)
            return
        self._ui(self._succeed, "items")
        self._ui(self._apply_items, payload)

    @work(thread=True, exclusive=True, group="health")
    def fetch_health(self) -> None:
        try:
            payload = self.client.request("GET", "/api/health")
        except CLIError as exc:
            self._ui(self._fail, "health", exc)
            return
        self._ui(self._succeed, "health")
        self._ui(self._apply_health, payload)

    @work(thread=True, exclusive=True, group="status")
    def fetch_status(self) -> None:
        try:
            payload = self.client.request("GET", "/api/status")
        except CLIError as exc:
            self._ui(self._fail, "status", exc)
            return
        self._ui(self._succeed, "status")
        self._ui(self._apply_status, payload)

    @work(thread=True, exclusive=True, group="limits")
    def fetch_limits(self) -> None:
        try:
            payload = self.client.request("GET", "/api/scheduler/limits")
        except CLIError as exc:
            self._ui(self._fail, "limits", exc)
            return
        self._ui(self._succeed, "limits")
        self._ui(self._apply_limits, payload)

    @work(thread=True, exclusive=True, group="autonomy")
    def fetch_autonomy(self) -> None:
        try:
            payload = self.client.request("GET", "/api/gates/autonomy")
        except CLIError as exc:
            self._ui(self._fail, "autonomy", exc)
            return
        self._ui(self._succeed, "autonomy")
        self._ui(self._push_autonomy, payload)

    def _push_autonomy(self, payload: dict[str, Any]) -> None:
        if not self.is_running:
            return
        screen = next(
            (row for row in self.screen_stack if isinstance(row, AutonomyScreen)),
            None,
        )
        if screen is not None:
            screen.apply(payload)
        else:
            self.push_screen(AutonomyScreen(payload))

    @work(thread=True, exclusive=True, group="autonomy-update")
    def toggle_autonomy(self, row: dict[str, Any], enabled: bool) -> None:
        body: dict[str, Any] = {"auto_approve": enabled, "actor": "tui"}
        if row.get("kind") == "class":
            body["decision_class"] = row.get("name")
        else:
            body["gate_type"] = row.get("name")
        try:
            payload = self.client.request(
                "POST",
                "/api/gates/autonomy",
                body=body,
            )
        except CLIError as exc:
            self._ui(self._fail, "autonomy", exc)
            return
        self._ui(self._succeed, "autonomy")
        self._ui(self._push_autonomy, payload)

    # ---- workers: detail, log, controls ----
    @work(thread=True, exclusive=True, group="detail")
    def fetch_detail(self, item_id: str) -> None:
        try:
            payload = self.client.request("GET", f"/api/items/{quote(item_id, safe='')}")
        except CLIError as exc:
            self._ui(self._fail, "detail", exc)
            return
        self._ui(self._succeed, "detail")
        self._ui(self._push_detail, payload)

    def _push_detail(self, payload: dict[str, Any]) -> None:
        if not self.is_running:
            return
        item_id = str((payload.get("item") or {}).get("id") or "")
        row = next((it for it in self.items if str(it.get("id")) == item_id), None)
        self.push_screen(DetailScreen(payload, row, self._titles(), self.client.base_url))

    def open_detail(self, item_id: str) -> None:
        self.fetch_detail(item_id)

    def begin_evict(self, item_id: str) -> None:
        self.fetch_evict_preview(item_id)

    @work(thread=True, exclusive=True, group="evict")
    def fetch_evict_preview(self, item_id: str) -> None:
        try:
            payload = self.client.request(
                "GET", f"/api/items/{quote(item_id, safe='')}/evict"
            )
        except CLIError as exc:
            self._ui(self._fail, "evict", exc)
            return
        self._ui(self._succeed, "evict")
        self._ui(self._ask_evict, payload)

    def _ask_evict(self, payload: dict[str, Any]) -> None:
        preview = payload.get("preview") or {}
        item = payload.get("item") or {}
        if not preview.get("allowed"):
            self._pop_detail()
            self._note(str(preview.get("reason") or "the resolver refused this eviction"))
            return
        item_id = str(item.get("id") or "")
        self.ask(
            _evict_message(item, preview), lambda: self.send_evict(item_id)
        )

    @work(thread=True, exclusive=True, group="evict")
    def send_evict(self, item_id: str) -> None:
        try:
            payload = self.client.request(
                "POST",
                f"/api/items/{quote(item_id, safe='')}/evict",
                body={"actor": "tui", "reason": "evicted from the item detail pane"},
            )
        except CLIError as exc:
            self._ui(self._fail, "evict", exc)
            self._ui(self._pop_detail)
            return
        self._ui(self._succeed, "evict")
        self._ui(self._evicted, payload)

    def _evicted(self, payload: dict[str, Any]) -> None:
        self._pop_detail()
        item = payload.get("item") or {}
        case = payload.get("case") or {}
        self._note(
            f"evicted {clean(item.get('title'), 60)} → {clean(case.get('id'), 40)}"
        )
        self.refresh_all()

    def _pop_detail(self) -> None:
        """Dismiss the detail pane: the row it describes just changed."""
        for screen in reversed(self.screen_stack):
            if isinstance(screen, DetailScreen):
                screen.dismiss()
                return

    @work(thread=True, exclusive=True, group="open-log")
    def fetch_run_for_log(self, item_id: str) -> None:
        try:
            payload = self.client.request("GET", f"/api/items/{quote(item_id, safe='')}")
        except CLIError as exc:
            self._ui(self._fail, "open-log", exc)
            return
        self._ui(self._succeed, "open-log")
        runs = list(payload.get("stage_runs") or [])
        if not runs:
            self._ui(self._note, "No stage run yet for this item.")
            return
        self._ui(self._push_log, payload.get("item") or {}, runs[-1])

    def _push_log(self, item: dict[str, Any], run: dict[str, Any]) -> None:
        if self.is_running:
            self.push_screen(LogScreen(item, run))

    def open_log(self, item_id: str) -> None:
        self.fetch_run_for_log(item_id)

    def _note(self, message: str) -> None:
        self.errors.clear()
        self._unreachable.clear()
        self.offline = False
        screen = self._queue_screen()
        if screen is not None:
            screen.note = clean(message, 120)
            screen.refresh_chrome()

    @work(thread=True, exclusive=True, group="log")
    def load_log(
        self,
        run_id: str,
        offset: int | None,
        progress: bool,
        source: str,
        sink: Callable[[dict[str, Any] | None, CLIError | None, int], None],
        generation: int,
    ) -> None:
        path = f"/api/runs/{quote(run_id, safe='')}/log"
        params: list[str] = []
        if offset is not None:
            params.append(f"offset={int(offset)}")
        if source:
            params.append(f"source={quote(source, safe='')}")
        if progress:
            params.append("format=progress")
        if params:
            path += "?" + "&".join(params)
        try:
            payload = self.client.request("GET", path)
        except CLIError as exc:
            self._ui(sink, None, exc, generation)
            return
        self._ui(sink, payload, None, generation)

    def begin_pause_toggle(self) -> None:
        self._fresh_status_then_pause()

    @work(thread=True, exclusive=True, group="control")
    def _fresh_status_then_pause(self) -> None:
        try:
            payload = self.client.request("GET", "/api/status")
        except CLIError as exc:
            self._ui(self._fail, "status", exc)
            return
        self._ui(self._succeed, "status")
        self._ui(self._apply_status, payload)
        self._ui(self._confirm_pause, bool(payload.get("scheduler_paused")))

    def _confirm_pause(self, paused: bool) -> None:
        if paused:
            self.ask(
                "Resume scheduling?\nQueued work starts on the next tick.",
                lambda: self.send_pause(False),
            )
        else:
            self.ask(
                "Pause scheduling?\nRunning work finishes; queued work holds until resume.",
                lambda: self.send_pause(True),
            )

    @work(thread=True, exclusive=True, group="control")
    def send_pause(self, paused: bool) -> None:
        if paused:
            path = "/api/scheduler/pause"
            body: dict[str, Any] = {"actor": "tui", "source": "tui", "reason": "queue viewer"}
        else:
            path = "/api/scheduler/resume"
            try:
                token = mint_resume_intent(self.db_path, actor="tui", source="tui")
            except Exception as exc:  # noqa: BLE001 - a failed mint must show on the error bar
                self._ui(self._fail, "control", CLIError(f"cannot mint a resume intent: {exc}"))
                return
            body = {"intent": token, "reason": "queue viewer"}
        try:
            self.client.request("POST", path, body=body)
        except CLIError as exc:
            self._ui(self._fail, "control", exc)
            return
        self._ui(self._succeed, "control")
        self._ui(self.refresh_status)
        self._ui(self.refresh_health)

    def open_limits(self) -> None:
        self._fresh_limits_then_push()

    def open_discovery_track(self) -> None:
        self._fresh_track_then_push()

    @work(thread=True, exclusive=True, group="control")
    def _fresh_track_then_push(self) -> None:
        try:
            payload = self.client.request("GET", "/api/discovery/track")
        except CLIError as exc:
            self._ui(self._push_track, None, str(exc.detail or exc))
            return
        self._ui(self._succeed, "track")
        self._ui(self._push_track, payload, "")

    def _push_track(self, payload: dict[str, Any] | None, error: str) -> None:
        if not self.is_running:
            return
        screen = next(
            (row for row in self.screen_stack if isinstance(row, DiscoveryScreen)),
            None,
        )
        if screen is not None:
            if payload is not None:
                screen.apply(payload)
            return
        self.push_screen(DiscoveryScreen(payload, error=error))

    @work(thread=True, exclusive=True, group="track-save")
    def save_track(
        self,
        policies: dict[str, dict[str, Any]],
        scout: dict[str, Any] | None,
        sink: Callable[[dict[str, Any] | None, CLIError | None], None],
    ) -> None:
        """One worker: every edited intake stage, then the scout row, then a fresh read.

        One worker keeps the surfaces from racing: a second save could otherwise
        apply an older track payload over a newer one.
        """
        try:
            payload: dict[str, Any] | None = None
            for stage in sorted(policies):
                payload = self.client.request(
                    "PUT",
                    "/api/discovery/track",
                    body={"actor": "tui", "stage": stage, "policy": policies[stage]},
                )
            if scout is not None:
                self.client.request(
                    "POST",
                    "/api/scheduled-tasks/update",
                    body={"name": "discovery", "actor": "tui", **scout},
                )
                payload = self.client.request("GET", "/api/discovery/track")
        except CLIError as exc:
            self._ui(sink, None, exc)
            return
        self._ui(self._succeed, "track")
        self._ui(sink, payload, None)

    def open_budgets(self) -> None:
        self._fresh_budget_then_push()

    @work(thread=True, exclusive=True, group="control")
    def _fresh_budget_then_push(self) -> None:
        try:
            report = self.client.request("GET", "/api/budget")
        except CLIError as exc:
            self._ui(self._fail, "budget", exc)
            return
        self._ui(self._succeed, "budget")
        self._ui(self._push_budget, report)

    def _push_budget(self, report: dict[str, Any]) -> None:
        if not self.is_running:
            return
        screen = next(
            (row for row in self.screen_stack if isinstance(row, BudgetsScreen)),
            None,
        )
        if screen is not None:
            screen.apply(report)
        else:
            self.push_screen(BudgetsScreen(report))

    @work(thread=True, exclusive=True, group="budget-save")
    def save_budget(
        self,
        document: dict[str, Any],
        sink: Callable[[dict[str, Any] | None, CLIError | None], None],
    ) -> None:
        try:
            report = self.client.request(
                "PUT", "/api/budget", body={"actor": "tui", **document}
            )
        except CLIError as exc:
            self._ui(sink, None, exc)
            return
        self._ui(self._succeed, "budget")
        self._ui(sink, report, None)

    @work(thread=True, exclusive=True, group="control")
    def _fresh_limits_then_push(self) -> None:
        try:
            report = self.client.request("GET", "/api/scheduler/limits")
        except CLIError as exc:
            self._ui(self._fail, "limits", exc)
            return
        self._ui(self._succeed, "limits")
        self._ui(self._apply_limits, report)
        self._ui(self._push_limits, report)

    def _push_limits(self, report: dict[str, Any]) -> None:
        if self.is_running:
            self.push_screen(LimitsScreen(report))

    @work(thread=True, exclusive=True, group="control")
    def save_limits(
        self,
        document: dict[str, Any],
        sink: Callable[[dict[str, Any] | None, CLIError | None], None],
    ) -> None:
        try:
            report = self.client.request(
                "PUT", "/api/scheduler/limits", body={"actor": "tui", "limits": document}
            )
        except CLIError as exc:
            self._ui(sink, None, exc)
            return
        self._ui(self._succeed, "limits")
        self._ui(self._apply_limits, report)
        self._ui(sink, report, None)

    def open_roles(self) -> None:
        self._fresh_roles_then_push()

    @work(thread=True, exclusive=True, group="control")
    def _fresh_roles_then_push(self) -> None:
        try:
            report = self.client.request("GET", "/api/roles")
        except CLIError as exc:
            self._ui(self._fail, "roles", exc)
            return
        self._ui(self._succeed, "roles")
        self._ui(self._push_roles, report)

    def _push_roles(self, report: dict[str, Any]) -> None:
        if not self.is_running:
            return
        screen = next(
            (row for row in self.screen_stack if isinstance(row, RolesScreen)),
            None,
        )
        if screen is not None:
            screen.apply(report)
        else:
            self.push_screen(RolesScreen(report))

    @work(thread=True, exclusive=True, group="roles-save")
    def save_roles(
        self,
        document: dict[str, Any],
        sink: Callable[[dict[str, Any] | None, CLIError | None], None],
    ) -> None:
        try:
            report = self.client.request(
                "PUT", "/api/roles", body={"actor": "tui", "roles": document}
            )
        except CLIError as exc:
            self._ui(sink, None, exc)
            return
        self._ui(self._succeed, "roles")
        self._ui(sink, report, None)

    @work(thread=True, exclusive=True, group="roles-refresh")
    def refresh_roles(
        self,
        sink: Callable[[dict[str, Any] | None, CLIError | None], None],
    ) -> None:
        try:
            report = self.client.request("POST", "/api/roles/refresh")
        except CLIError as exc:
            self._ui(sink, None, exc)
            return
        self._ui(self._succeed, "roles")
        self._ui(sink, report, None)

    # ---- confirmations ----
    def ask(self, message: str, on_yes: Callable[[], None]) -> None:
        self._confirm_action = on_yes
        self.push_screen(ConfirmScreen(message), callback=self._confirm_result)

    def _confirm_result(self, confirmed: bool | None) -> None:
        action, self._confirm_action = self._confirm_action, None
        if confirmed and action is not None:
            action()


class QueueScreen(Screen[None]):
    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("l", "open_log", "Log"),
        Binding("L", "open_receipts", "Receipts"),
        Binding("r", "refresh", "Refresh"),
        Binding("p", "pause_toggle", "Pause/resume"),
        Binding("c", "limits", "Caps"),
        Binding("b", "budgets", "Budgets"),
        Binding("m", "roles", "Roles"),
        Binding("a", "autonomy", "Autonomy"),
        Binding("e", "evict", "Evict to resolver"),
        Binding("d", "discovery_track", "Discovery track"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.row_keys: list[str] = []
        self._wide: bool | None = None
        self._resumed = False
        self.note = ""

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Connecting to autofactoryd…", id="health")
        yield DataTable(id="queue")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.cursor_type = "row"
        self.render_queue()
        self.refresh_chrome()
        table.focus()

    # ---- rendering ----
    def current_item_id(self) -> str:
        table = self.query_one(DataTable)
        row = table.cursor_row
        if 0 <= row < len(self.row_keys):
            return self._item_id(self.row_keys[row])
        return ""

    @staticmethod
    def _item_id(key: str) -> str:
        return key[len("item:") :] if key.startswith("item:") else ""

    def _columns(self) -> tuple[str, ...]:
        wide = ("state", "stage", "title", "age", "nodes", "tries")
        return wide if self._wide else wide[:4]

    def _ensure_columns(self, wide: bool) -> None:
        if wide == self._wide:
            return
        self._wide = wide
        table = self.query_one(DataTable)
        table.clear(columns=True)
        # The cleared table lost every keyed row; the next render must rebuild.
        self.row_keys = []
        table.add_column("State", key="state")
        table.add_column("Stage", key="stage")
        table.add_column("Title", key="title")
        table.add_column("Age", key="age", width=7)
        if wide:
            table.add_column("Nodes", key="nodes", width=5)
            table.add_column("Tries", key="tries", width=5)

    def _plan(self, items: list[dict[str, Any]]) -> list[tuple[str, list[Text]]]:
        """One (row key, cells) pair per drawn row, in drawing order."""
        rows: list[tuple[str, list[Text]]] = []
        for label, group in group_items(items):
            group_cells = [
                Text(f"{label} ({len(group)})", style="bold"),
                Text(""),
                Text(""),
                Text(""),
            ]
            if self._wide:
                group_cells += [Text(""), Text("")]
            rows.append((f"group:{label}", group_cells))
            for item in group:
                title = clean(display_support_title(str(item.get("title") or "")), 80)
                cells = [
                    state_text(item),
                    Text(clean(human_stage(item.get("stage")), 40)),
                    Text(title),
                    Text(age_text(item.get("created_at"))),
                ]
                if self._wide:
                    cells.append(Text(str(item.get("node_cost") or 1)))
                    cells.append(Text(str(int(item.get("retry_count") or 0))))
                rows.append((f"item:{item.get('id')}", cells))
        return rows

    def render_queue(self) -> None:
        # A snapshot can land while this screen is on the stack but before its
        # compose has run: ``is_attached`` is already true and the table is not
        # there yet (measured 2026-12-10, test_external_payloads_never_render_as_json_or_blobs:
        # WorkerFailed NoMatches('DataTable' on QueueScreen)). on_mount renders the
        # same app.items once the children exist, so skipping here loses nothing.
        if not self.is_attached or not self.query(DataTable):
            return
        app = self.app
        self._ensure_columns(app.size.width >= WIDE_TERMINAL)
        table = self.query_one(DataTable)
        rows = self._plan(app.items)
        keys = [key for key, _ in rows]
        columns = self._columns()
        if keys == self.row_keys:
            # Same rows in the same order: repaint only the cells that changed.
            # update_cell touches neither the cursor nor the scroll offset.
            for key, cells in rows:
                for column, cell in zip(columns, cells):
                    if table.get_cell(key, column) != cell:
                        table.update_cell(key, column, cell)
            return
        cursor_row = table.cursor_row
        cursor_key = self.row_keys[cursor_row] if 0 <= cursor_row < len(self.row_keys) else ""
        top = int(table.scroll_y)
        top_key = self.row_keys[top] if 0 <= top < len(self.row_keys) else ""
        table.clear()
        self.row_keys = keys
        for key, cells in rows:
            table.add_row(*cells, key=key)
        if not rows:
            return
        target = keys.index(cursor_key) if cursor_key in keys else min(cursor_row, len(rows) - 1)
        # scroll=False: the cursor watcher still scrolls it into view, so the
        # previously top row is restored after the refresh, below.
        table.move_cursor(row=target, scroll=False)
        top_row = keys.index(top_key) if top_key in keys else min(top, len(rows) - 1)
        table.call_after_refresh(table.scroll_to, y=top_row, animate=False)

    def header_text(self) -> Text:
        app = self.app
        if app.error_text:
            style = "bold yellow" if app.offline else "bold red"
            return Text(clean(app.error_text, 300), style=style)
        status = app.status or {}
        counts = status.get("by_status") or {}
        paused = bool(status.get("scheduler_paused", (app.health or {}).get("scheduler_paused")))
        update = status.get("update_pending") or {}
        line = ""
        if update.get("pending"):
            line = (
                f"update pending: {str(update.get('deployed') or '')[:12]}"
                f" → {str(update.get('target') or '')[:12]}"
            )
        # The header is one clipped line: lead with the update so a long health
        # banner cannot push it off screen. The banner may carry a stale copy.
        text = Text()
        if line:
            text.append(line, style="bold yellow")
            text.append(" · ")
        text.append(f"autofactoryd {app.client.base_url}")
        if not status:
            text.append(" · connecting…", style="dim")
        else:
            text.append(f" · {'paused' if paused else 'running'}")
            running = int(counts.get("running") or 0) + int(
                counts.get("troubleshooting") or 0
            )
            text.append(f" · {running} running")
            text.append(f" · {int(counts.get('queued') or 0)} queued")
            text.append(f" · {int(counts.get('awaiting_approval') or 0)} need you")
            if status.get("pipeline_ready") is False:
                text.append(" · pipeline not ready", style="yellow")
        stale = time.monotonic() - app._items_ok_at
        if stale > QUEUE_STALE_SECONDS:
            text.append(f" · queue stale {int(stale)}s", style="yellow")
        raw_banner = str((app.health or {}).get("banner") or "")
        banner = clean(
            "; ".join(
                part
                for part in raw_banner.split("; ")
                if not part.startswith("update pending:")
            ),
            200,
        )
        if banner:
            text.append(f" · {banner}", style="yellow")
        if self.note:
            text.append(f" · {self.note}", style="yellow")
        return text

    def refresh_chrome(self) -> None:
        if not self.is_attached or not self.query("#health"):
            return
        self.query_one("#health", Static).update(self.header_text())

    # ---- actions ----
    def action_cursor_down(self) -> None:
        self.query_one(DataTable).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one(DataTable).action_cursor_up()

    def action_refresh(self) -> None:
        self.note = ""
        self.app.refresh_all()

    def action_pause_toggle(self) -> None:
        self.note = ""
        self.app.begin_pause_toggle()

    def action_limits(self) -> None:
        self.note = ""
        self.app.open_limits()

    def action_budgets(self) -> None:
        self.note = ""
        self.app.open_budgets()

    def action_roles(self) -> None:
        self.note = ""
        self.app.open_roles()

    def action_autonomy(self) -> None:
        self.note = ""
        self.app.fetch_autonomy()

    def action_discovery_track(self) -> None:
        self.note = ""
        self.app.open_discovery_track()

    def action_open_log(self) -> None:
        item_id = self.current_item_id()
        if item_id:
            self.app.open_log(item_id)

    def action_open_receipts(self) -> None:
        self.note = ""
        self.app.push_screen(ReceiptScreen(self.app.receipt_roots))

    def action_evict(self) -> None:
        item_id = self.current_item_id()
        if item_id:
            self.app.begin_evict(item_id)

    def on_screen_resume(self) -> None:
        # Ticks are suspended while a modal covers the queue; returning takes a
        # fresh snapshot. The first resume lands right after on_mount's fetch.
        if self._resumed:
            self.app.refresh_all()
        self._resumed = True

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if 0 <= event.cursor_row < len(self.row_keys):
            item_id = self._item_id(self.row_keys[event.cursor_row])
            if item_id:
                self.app.open_detail(item_id)


class DetailScreen(ModalScreen[None]):
    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("e", "evict", "Evict to resolver"),
    ]

    def __init__(
        self,
        payload: dict[str, Any],
        queue_row: dict[str, Any] | None,
        titles: dict[str, str],
        base_url: str = "",
    ) -> None:
        super().__init__()
        self.payload = payload
        self.queue_row = queue_row or {}
        self.titles = titles
        self.base_url = base_url.rstrip("/")

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="detail-box", classes="box"):
            yield Static(self.body_text(), id="detail-body")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss()

    def action_evict(self) -> None:
        item_id = str((self.payload.get("item") or {}).get("id") or "")
        if item_id:
            self.app.begin_evict(item_id)

    def _decision_block(
        self, gate: dict[str, Any], rows: list[dict[str, str]], text: Text
    ) -> None:
        gate_type = str(gate.get("gate_type") or "")
        text.append(
            "\nYour decision · "
            + clean(GATE_KICKERS.get(gate_type) or human_gate_type(gate_type), 60)
            + "\n",
            style="bold",
        )
        for row in rows:
            text.append(f"  {row['label']}\n", style="bold")
            body = row.get("href") or row.get("text") or ""
            if row.get("href") and self.base_url:
                body = f"{self.base_url}{row['href']}"
            text.append("    " + clean(body, 900) + "\n")

    def body_text(self) -> Text:
        item = self.payload.get("item") or {}
        titles = self.titles
        text = Text()
        text.append(clean(display_support_title(str(item.get("title") or "Item")), 120), style="bold")
        text.append("\n")
        text.append(
            " · ".join(
                [
                    clean(human_track(item.get("track")), 40),
                    clean(human_stage(item.get("stage")), 40),
                    clean(human_status(item.get("status")), 40),
                ]
            ),
            style="dim",
        )
        text.append("\n")
        gates = list(self.payload.get("gates") or [])
        waiting = []
        for gate in gates:
            rows = decision_rows(gate)
            if rows:
                self._decision_block(gate, rows, text)
            else:
                waiting.append(gate)
        text.append("\n")
        progress = stage_progress(
            item.get("stage"), item.get("status"), item.get("track") or "production"
        )
        if progress:
            text.append(progress_bar(progress.get("percent")) + "  ")
            text.append(clean(progress.get("label"), 120))
            text.append("\n")
        facts = [
            f"Attempt {int(item.get('retry_count') or 0) + 1}",
            f"retries {int(item.get('retry_count') or 0)}",
            f"estimate {clean(item.get('estimate_h'), 20)}h",
            f"nodes {int(item.get('node_cost') or 1)}",
            f"tier {int(item.get('priority_tier') or 0)}",
        ]
        text.append(" · ".join(facts) + "\n")
        reason = human_wait_reason(self.queue_row.get("waiting_reason"), titles)
        if reason:
            text.append("Waiting: " + clean(reason, 200) + "\n")
        if waiting:
            text.append("\nGates\n", style="bold")
            for gate in waiting:
                text.append(
                    "  · "
                    + clean(human_gate_type(gate.get("gate_type")), 60)
                    + " · "
                    + clean(gate.get("status"), 20)
                    + " · "
                    + clean(gate.get("summary"), 160)
                    + "\n"
                )
        for label, key in (("Blocked by", "unresolved_blockers"), ("Blocks", "transitively_blocks")):
            ids = [str(part) for part in (self.payload.get(key) or [])]
            if ids:
                names = [titles.get(item_id, item_id) for item_id in ids]
                text.append(f"\n{label}\n", style="bold")
                text.append("  · " + clean(", ".join(names), 300) + "\n")
        last_error = clean(item.get("last_error_sig"), 200)
        if last_error:
            text.append("\nLast error\n", style="bold")
            text.append("  " + last_error + "\n")
        runs = list(self.payload.get("stage_runs") or [])
        text.append("\nLatest run\n", style="bold")
        if runs:
            run = runs[-1]
            text.append(
                "  "
                + " · ".join(
                    [
                        clean(human_stage(run.get("stage")), 40),
                        f"attempt {int(run.get('attempt') or 0)}",
                        clean(run.get("status"), 20),
                        clean(run.get("started_at"), 40),
                    ]
                )
                + "\n"
            )
        else:
            text.append("  no run yet\n", style="dim")
        return text


class LogScreen(Screen[None]):
    BINDINGS = [
        Binding("escape", "close", "Back"),
        Binding("f", "toggle_follow", "Follow"),
        Binding("t", "cycle_source", "Source"),
        Binding("j", "scroll_down", "Down", show=False),
        Binding("k", "scroll_up", "Up", show=False),
    ]

    def __init__(self, item: dict[str, Any], run: dict[str, Any]) -> None:
        super().__init__()
        self.item = item
        self.run = run
        self.log_offset: int | None = None
        self.follow = True
        self.source = ""
        self.sources: list[dict[str, Any]] = []
        self.node = ""
        self.truncated = False
        self.artifact = ""
        self._waiting = ""
        self._pinned_by_user = False
        self._generation = 0
        self._pending = False
        self._poll_started: float | None = None
        self._timer: Any = None
        self._error = ""

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="log-head")
        yield RichLog(id="log", wrap=True, markup=False, highlight=False)
        yield Footer()

    def on_mount(self) -> None:
        self._update_head()
        self.query_one(RichLog).focus()
        self._timer = self.set_interval(1.0, self.poll)
        self.poll()

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()

    def head_text(self) -> Text:
        title = clean(display_support_title(str(self.item.get("title") or "Item")), 80)
        text = Text(title, style="bold")
        text.append(
            " · "
            + " · ".join(
                [
                    clean(human_stage(self.run.get("stage")), 40),
                    f"attempt {int(self.run.get('attempt') or 0)}",
                    clean(self.run.get("status"), 20),
                ]
            ),
            style="dim",
        )
        text.append(" · follow " + ("on" if self._following() else "off"), style="dim")
        selected = next((s for s in self.sources if s.get("key") == self.source), None)
        if selected is not None:
            text.append(" · source " + clean(str(selected.get("label") or ""), 60), style="dim")
            if not selected.get("present"):
                text.append(" (absent)", style="yellow")
        if self.truncated:
            text.append(
                " · tail truncated, full artifact: " + clean(self.artifact, 160),
                style="yellow",
            )
        if self._error:
            text.append(" · " + self._error, style="bold red")
        # A read in flight over 2s means the pane is stale; say so instead of
        # letting it sit there looking current.
        if self._pending and self._poll_started is not None:
            age = time.monotonic() - self._poll_started
            if age >= 2.0:
                text.append(f" · poll {int(age)}s", style="yellow")
        return text

    def _following(self) -> bool:
        """Follow the tail only while the view is still at the end of the log.

        Every poll appends with ``scroll_end``; doing that after the reader scrolled
        up would throw their position away, so the append stays put until the view is
        back at the end (or ``f`` re-follows).
        """
        log = self.query_one(RichLog)
        return self.follow and at_the_end(log)

    def _update_head(self) -> None:
        if not self.is_attached:
            return
        self.query_one("#log-head", Static).update(self.head_text())

    def poll(self) -> None:
        if self._pending:
            if (
                self._poll_started is not None
                and time.monotonic() - self._poll_started >= 2.0
            ):
                self._update_head()
            return
        run_id = str(self.run.get("id") or "")
        if not run_id:
            return
        self._pending = True
        self._poll_started = time.monotonic()
        self._generation += 1
        self.app.load_log(
            run_id,
            self.log_offset,
            str(self.run.get("runner_kind")) == "omp",
            self.source,
            self.apply,
            self._generation,
        )

    def apply(
        self,
        payload: dict[str, Any] | None,
        exc: CLIError | None,
        generation: int,
    ) -> None:
        self._pending = False
        self._poll_started = None
        if generation != self._generation or not self.is_attached:
            return
        log = self.query_one(RichLog)
        if exc is not None:
            self._error = clean(exc.detail or str(exc), 200)
            self._update_head()
            return
        assert payload is not None
        self._error = ""
        incoming = str(payload.get("source") or "")
        if incoming != self.source:
            self.source = incoming
            self.log_offset = None
            self.truncated = False
        self.sources = [dict(row) for row in payload.get("sources") or []]
        switched = False
        if not self._pinned_by_user:
            # Waiting on a source that does not exist yet: adopt the first present
            # one (prefer the boot log) instead of leaving the pane empty forever.
            current = next((s for s in self.sources if s.get("key") == self.source), None)
            if self.source and current is not None and not current.get("present"):
                present = next(
                    (s for s in self.sources if s.get("present") and s.get("kind") == "boot"),
                    None,
                ) or next((s for s in self.sources if s.get("present")), None)
                if present is not None:
                    self.source = str(present["key"])
                    self.log_offset = None
                    self.truncated = False
                    switched = True
        self.node = clean(payload.get("node"), 80)
        self.truncated = self.truncated or bool(payload.get("truncated"))
        self.artifact = str(payload.get("artifact") or "")
        following = self._following()
        reset = bool(payload.get("reset"))
        if reset:
            log.clear()
            log.write(Text("── log reset ──", style="dim"), scroll_end=following)
        elif self.log_offset is None:
            log.clear()
        text = str(payload.get("log") or "")
        for line in text.splitlines():
            if line.strip():
                log.write(Text(clean(line, 2000)), scroll_end=following)
        if not switched:
            self.log_offset = int(payload.get("next_offset") or 0)
        if not text.strip() and self.log_offset in (None, 0):
            self._show_waiting(log, following)
        self._update_head()

    def _waiting_text(self) -> Text:
        """What the pane says before a source has produced any bytes."""
        present = [row for row in self.sources if row.get("present")]
        selected = next((row for row in self.sources if row.get("key") == self.source), None)
        label = (
            "boot log"
            if not present
            else str((selected or {}).get("label") or "log")
        )
        text = Text("waiting for " + clean(label, 60), style="dim")
        run_id = clean(str(self.run.get("id") or ""), 60)
        if run_id:
            text.append(f" · run {run_id}", style="dim")
        if self.node:
            text.append(f" · node {self.node}", style="dim")
        return text

    def _show_waiting(self, log: RichLog, following: bool) -> None:
        plain = self._waiting_text().plain
        if plain == self._waiting and len(log.lines) == 1:
            return
        log.clear()
        log.write(Text(plain, style="dim"), scroll_end=following)
        self._waiting = plain

    def action_cycle_source(self) -> None:
        keys = [str(row.get("key") or "") for row in self.sources]
        if not keys:
            return
        index = keys.index(self.source) if self.source in keys else -1
        self.source = keys[(index + 1) % len(keys)]
        self._pinned_by_user = True
        self.log_offset = None
        self.truncated = False
        self._waiting = ""
        # Abandon any in-flight read of the previous source; its reply is stale.
        self._generation += 1
        self._pending = False
        self._poll_started = None
        if self.is_attached:
            self.query_one(RichLog).clear()
            self._update_head()
            self.poll()

    def action_toggle_follow(self) -> None:
        # Toggle what the reader sees, not the raw intent: while the view is scrolled
        # up the head already reads "follow off", so one press must resume following.
        self.follow = not self._following()
        self._update_head()
        if self.follow:
            self.query_one(RichLog).scroll_end(animate=False)

    def action_scroll_down(self) -> None:
        self.query_one(RichLog).scroll_relative(y=1, animate=False)

    def action_scroll_up(self) -> None:
        self.query_one(RichLog).scroll_relative(y=-1, animate=False)

    def action_close(self) -> None:
        self.dismiss()


class ReceiptScreen(Screen[None]):
    """Receipt artifacts over the state dir: one row per run, its log, its heartbeat.

    The run's persisted log outlives the daemon channel, and the verdict over it is
    `tools/run-log-state.py`'s rule, so this screen reads the two files directly and
    shows the tool's word beside them. Position rules match the live log screen: a
    refresh appends without moving a reader who scrolled away from the end.
    """

    BINDINGS = [
        Binding("j", "next_run", "Next", show=False),
        Binding("k", "prev_run", "Prev", show=False),
        Binding("f", "toggle_follow", "Follow"),
        Binding("space", "page_down", "Page"),
        Binding("b", "page_up", "Page", show=False),
        Binding("g", "top", "Top", show=False),
        Binding("G", "bottom", "Bottom", show=False),
        Binding("r", "reread", "Re-read"),
        Binding("escape", "close", "Back"),
    ]

    def __init__(self, roots: list[Path]) -> None:
        super().__init__()
        self.roots = roots
        self.entries: list[dict[str, Any]] = []
        self.row_receipts: dict[int, str] = {}
        self.selected = ""
        self.reader: receiptlog.Reader | None = None
        self.follow = True
        self._timer: Any = None
        self._index_timer: Any = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="receipt-state")
        yield DataTable(id="receipt-table")
        yield RichLog(id="receipt-log", wrap=True, markup=False, highlight=False)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.cursor_type = "row"
        table.clear(columns=True)
        table.add_column("Run", key="run")
        table.add_column("Verdict", key="verdict")
        table.add_column("Tail", key="tail")
        table.add_column("Serve", key="serve")
        table.add_column("Age", key="age")
        self.refresh_index()
        table.focus()
        self._timer = self.set_interval(1.0, self.poll)
        self._index_timer = self.set_interval(5.0, self.refresh_index)

    def on_unmount(self) -> None:
        for timer in (self._timer, self._index_timer):
            if timer is not None:
                timer.stop()

    # ---- rendering ----
    def refresh_index(self) -> None:
        if not self.is_attached:
            return
        table = self.query_one(DataTable)
        keep = self.selected
        self.entries = receiptlog.build_index(self.roots)
        self.row_receipts = {row: entry["receipt"] for row, entry in enumerate(self.entries)}
        table.clear()
        for entry in self.entries:
            table.add_row(
                Text(clean(entry["run"], 24)),
                Text(entry["verdict"], style=VERDICT_STYLES.get(entry["verdict"], "dim")),
                Text(clean(entry["tail"] or "-", 10)),
                Text(clean(entry["serve"] or "-", 10)),
                Text(age_text(entry["heartbeat"]) or "-"),
            )
        if not self.entries:
            self.selected = ""
            self.reader = None
            self.query_one(RichLog).clear()
            self._update_state()
            return
        target = next(
            (row for row, path in self.row_receipts.items() if path == keep), 0
        )
        table.move_cursor(row=target)
        self._open(self.row_receipts[target])

    def _update_state(self) -> None:
        if not self.is_attached:
            return
        state = self.query_one("#receipt-state", Static)
        entry = next((row for row in self.entries if row["receipt"] == self.selected), None)
        if entry is None:
            roots = ", ".join(str(root) for root in self.roots)
            state.update(Text(f"no receipts under {roots}", style="dim"))
            return
        text = Text(clean(entry["task"] or entry["run"], 40), style="bold")
        text.append(" · " + entry["verdict"], style=VERDICT_STYLES.get(entry["verdict"], "dim"))
        for label, value in (("ctr", entry["ctr"]), ("serve", entry["serve"]), ("node", entry["node"])):
            if value:
                text.append(f" · {label} {clean(value, 24)}", style="dim")
        probe = entry.get("probe_s")
        if probe is not None:
            text.append(f" · probe {float(probe):.0f}s", style="dim")
        stamp = age_text(entry["heartbeat"])
        if stamp:
            text.append(f" · heartbeat {stamp} ago", style="dim")
        log = self.query_one(RichLog)
        text.append(
            " · follow " + ("on" if self.follow and at_the_end(log) else "off"), style="dim"
        )
        if entry["verdict"] not in {"quiet", "?"} and entry["reason"]:
            text.append(" · " + clean(entry["reason"], 160), style="yellow")
        state.update(text)

    # ---- log paging ----
    def _write_lines(self, log: RichLog, lines: list[str], follow: bool) -> None:
        for line in lines:
            log.write(Text(clean(line, 2000)), scroll_end=False)
        if follow:
            log.scroll_end(animate=False)

    def _open(self, receipt: str) -> None:
        if not receipt:
            return
        if receipt == self.selected and self.reader is not None:
            self._update_state()
            return
        self.selected = receipt
        self.follow = True
        self.reader = receiptlog.Reader(Path(receipt) / "run.log")
        log = self.query_one(RichLog)
        log.clear()
        self._write_lines(log, list(self.reader.lines), True)
        self._update_state()

    def poll(self) -> None:
        if not self.is_attached or self.reader is None:
            return
        log = self.query_one(RichLog)
        following = self.follow and at_the_end(log)
        new = self.reader.poll()
        if new:
            self._write_lines(log, new, following)
        self._update_state()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        receipt = self.row_receipts.get(event.cursor_row, "")
        if receipt:
            self._open(receipt)

    # ---- actions ----
    def action_next_run(self) -> None:
        self.query_one(DataTable).action_cursor_down()

    def action_prev_run(self) -> None:
        self.query_one(DataTable).action_cursor_up()

    def action_toggle_follow(self) -> None:
        log = self.query_one(RichLog)
        self.follow = not (self.follow and at_the_end(log))
        if self.follow:
            log.scroll_end(animate=False)
        self._update_state()

    def action_page_down(self) -> None:
        log = self.query_one(RichLog)
        log.scroll_relative(y=max(1, log.scrollable_content_region.height - 1), animate=False)

    def action_page_up(self) -> None:
        log = self.query_one(RichLog)
        log.scroll_relative(y=-max(1, log.scrollable_content_region.height - 1), animate=False)

    def action_top(self) -> None:
        self.query_one(RichLog).scroll_home(animate=False)

    def action_bottom(self) -> None:
        self.query_one(RichLog).scroll_end(animate=False)

    def action_reread(self) -> None:
        if not self.selected:
            return
        self.reader = receiptlog.Reader(Path(self.selected) / "run.log")
        log = self.query_one(RichLog)
        log.clear()
        self._write_lines(log, list(self.reader.lines), self.follow)
        self._update_state()

    def action_close(self) -> None:
        self.dismiss()


class LimitsScreen(ModalScreen[dict[str, Any]]):
    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("plus", "raise_cap", "+1", show=False),
        Binding("minus", "lower_cap", "-1", show=False),
        Binding("x", "clear_cap", "Clear", show=False),
        Binding("enter", "edit", "Exact", show=False),
        Binding("d", "discovery_track", "Discovery track"),
        Binding("s", "save", "Save"),
    ]

    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__()
        self.report = report
        self.original = deepcopy(report.get("file_limits") or {})
        self.doc = deepcopy(self.original)
        self.ceiling = int(report.get("pool_ceiling") or 0)
        self.rows = limit_row_specs()
        self.message = ""
        self.error_text = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="limits-box", classes="box"):
            yield Static(self.head_text(), id="limits-head")
            yield DataTable(id="limits-table")
            yield Input(
                placeholder="exact value for the selected cap; enter applies",
                id="limits-input",
            )
            yield Static(id="limits-status")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.cursor_type = "row"
        table.clear(columns=True)
        table.add_column("Cap", key="cap")
        table.add_column("Value", key="value")
        table.add_column("In flight", key="flight")
        table.add_column("Source", key="source")
        self.render_rows()
        self._update_status()
        table.focus()

    # ---- document helpers ----
    def head_text(self) -> Text:
        overall = resolve_cap(self.report, self.doc, "top", "max_parallel_runs")
        text = Text(f"Effective overview: overall {overall}", style="bold")
        text.append(f" · pool ceiling {self.ceiling}\n", style="dim")
        text.append(
            "Caps up to the ceiling apply at the next scheduler tick; raising the "
            "ceiling is a [scheduler] pool_capacity config edit plus a daemon restart.\n",
            style="dim",
        )
        text.append(
            "0 means stop new starts in that lane — never unlimited. Merges are exempt; "
            "merge repairs and the merge lane are unlimited unless capped here or in "
            "config (clear the row to follow the config default); a track cap of 0 stops "
            "that whole queue.",
            style="dim",
        )
        text.append(
            "\nDiscovery is read-only here: nothing on that track dispatches, and its "
            "stage ceilings live in the stage-policies document — press d to edit them.",
            style="dim",
        )
        return text

    def row_at_cursor(self) -> tuple[str, str, str, bool] | None:
        table = self.query_one(DataTable)
        index = table.cursor_row
        if 0 <= index < len(self.rows):
            return self.rows[index]
        return None

    def _value(self, section: str, key: str) -> int | None:
        return resolve_cap(self.report, self.doc, section, key)

    def _set(self, section: str, key: str, value: int) -> None:
        if section == "top":
            self.doc[key] = int(value)
        elif section == "tracks":
            self.doc.setdefault("tracks", {})[key] = int(value)
        else:
            self.doc.setdefault("stages", {})[key] = int(value)

    def _clear(self, section: str, key: str) -> None:
        if section == "top":
            self.doc.pop(key, None)
            return
        name = "tracks" if section == "tracks" else "stages"
        sub = self.doc.get(name) or {}
        sub.pop(key, None)
        if sub:
            self.doc[name] = sub
        else:
            self.doc.pop(name, None)

    def _source(self, section: str, key: str) -> str:
        if section == "discovery":
            return "discovery screen (d)"
        if section == "top":
            base = "file" if key in self.doc else "config default"
        elif section == "tracks":
            if key in (self.doc.get("tracks") or {}):
                base = "file"
            else:
                base = (
                    "follows overall"
                    if key in ("production", "discovery")
                    else "config default"
                )
        else:
            base = "file" if key in (self.doc.get("stages") or {}) else "no cap"
        if base == "file" and self._value(section, key) == 0:
            prov = self.report.get("cap_provenance") or {}
            actor = str(prov.get("actor") or "")
            stamp = str(prov.get("updated_at") or "")
            if actor or stamp:
                return f"file by {actor} {stamp}".strip()
        return base

    def _in_flight(self, section: str, key: str) -> int:
        counts = self.report.get("counts") or {}
        if section == "discovery":
            # A holding stage never runs: its live number is the queue it holds.
            for stage in (self.report.get("discovery") or {}).get("stages") or []:
                if stage.get("stage") == key:
                    return int(stage.get("depth") or 0)
            return 0
        if section == "top":
            field = {"merge_repair": "repair", "merge_lane_cap": "merge"}.get(key, "total")
            return int(counts.get(field) or 0)
        if section == "tracks":
            return int((counts.get("tracks") or {}).get(key) or 0)
        return int((counts.get("stages") or {}).get(key) or 0)

    def _value_cell(self, section: str, key: str) -> Text:
        if section == "discovery":
            return Text(clean(self._discovery_text(key), 34), justify="right")
        value = self._value(section, key)
        text = cap_text(value, key)
        if value == 0:
            text = f"disabled ({text})"
        if section == "tracks" and key == "discovery":
            text += " (inert)"
        return Text(text, justify="right")

    def _discovery_text(self, key: str) -> str:
        """One discovery row's live setting, in the discovery screen's words."""
        stages = (self.report.get("discovery") or {}).get("stages") or []
        stage = next((row for row in stages if row.get("stage") == key), None)
        if stage is None:
            return "not configured"
        if not stage.get("enabled"):
            return "off"
        if stage.get("driver") == "scheduled":
            if stage.get("at_hour"):
                return f"daily {stage['at_hour']}"
            return f"every {int(stage.get('interval_s') or 0)} s"
        per_tick, per_day, in_flight = (
            int(stage.get(field) or 0)
            for field in ("per_tick", "per_day", "max_in_flight")
        )
        if not (per_tick or per_day or in_flight):
            return "budget-driven"

        def word(value: int) -> str:
            return "∞" if value == 0 else str(value)

        return f"{word(per_tick)}/tick · {word(per_day)}/day · {word(in_flight)} in flight"

    # ---- rendering ----
    def render_rows(self) -> None:
        # Same pre-compose window as QueueScreen.render_queue: a push that has not
        # composed yet must not raise from a callback that lands mid-push.
        if not self.query(DataTable) or not self.query("#limits-head"):
            return
        table = self.query_one(DataTable)
        # Read the row before the rebuild clears it: every cap key re-renders, and a
        # reset to row 0 would make the next "+" adjust the wrong cap.
        selected = table.cursor_row
        table.clear()
        for section, key, label, _editable in self.rows:
            table.add_row(
                Text(clean(label, 40)),
                self._value_cell(section, key),
                Text(str(self._in_flight(section, key)), justify="right"),
                Text(self._source(section, key)),
                key=f"{section}:{key}",
            )
        if table.row_count:
            table.move_cursor(row=min(selected, table.row_count - 1))
        self.query_one("#limits-head", Static).update(self.head_text())

    def _update_status(self) -> None:
        status = self.query_one("#limits-status", Static)
        if self.error_text:
            status.update(Text(clean(self.error_text, 300), style="bold red"))
        elif self.message:
            status.update(Text(clean(self.message, 200), style="green"))
        else:
            status.update(
                Text(
                    "+/- adjust · enter exact · x clear · s save · d discovery",
                    style="dim",
                )
            )

    # ---- actions ----
    def _editable_row(self) -> tuple[str, str] | None:
        """The selected editable cap; a read-only row says where it is edited."""
        row = self.row_at_cursor()
        if row is None:
            return None
        section, key, _label, editable = row
        if not editable:
            self.message = "Discovery settings are edited on the discovery screen — press d."
            self.error_text = ""
            self._update_status()
            return None
        return section, key

    def action_raise_cap(self) -> None:
        selected = self._editable_row()
        if selected is None:
            return
        section, key = selected
        value = self._value(section, key)
        new_value = 1 if value is None else min(self.ceiling, value + 1)
        self._set(section, key, new_value)
        self.message = ""
        self.error_text = ""
        self.render_rows()
        self._update_status()

    def action_lower_cap(self) -> None:
        selected = self._editable_row()
        if selected is None:
            return
        section, key = selected
        value = self._value(section, key)
        new_value = self.ceiling if value is None else max(0, min(self.ceiling, value - 1))
        self._set(section, key, new_value)
        self.message = ""
        self.error_text = ""
        self.render_rows()
        self._update_status()

    def action_clear_cap(self) -> None:
        selected = self._editable_row()
        if selected is None:
            return
        self._clear(selected[0], selected[1])
        self.message = ""
        self.error_text = ""
        self.render_rows()
        self._update_status()

    def action_discovery_track(self) -> None:
        self.app.open_discovery_track()

    def action_edit(self) -> None:
        if self._editable_row() is None:
            return
        field = self.query_one(Input)
        field.value = ""
        field.focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_edit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        selected = self._editable_row()
        if selected is None:
            return
        section, key = selected
        raw = event.value.strip()
        if not raw:
            self.query_one(DataTable).focus()
            return
        try:
            value = int(raw)
        except ValueError:
            self.error_text = "Enter a whole number."
            self._update_status()
            return
        if value < 0:
            self.error_text = "Caps are non-negative; 0 stops new starts."
            self._update_status()
            return
        self._set(section, key, value)
        self.message = ""
        self.error_text = ""
        self.render_rows()
        self._update_status()
        self.query_one(DataTable).focus()

    def action_save(self) -> None:
        changes = cap_changes(self.report, self.original, self.doc)
        if not changes:
            self.message = "No changes to save."
            self.error_text = ""
            self._update_status()
            return
        message = "Save caps?\n" + "\n".join(f" · {change}" for change in changes)
        message += (
            "\n\nThe new caps apply at the next scheduler tick. "
            "0 stops new starts in that lane (never unlimited); clearing the "
            "merge-repair row makes it unlimited."
        )
        self.app.ask(message, self._send)

    def _send(self) -> None:
        self.app.save_limits(self.doc, self._saved)

    def _saved(
        self, report: dict[str, Any] | None, exc: CLIError | None
    ) -> None:
        if exc is not None:
            self.error_text = f"Error: {clean(exc.detail or str(exc), 300)}"
            self.message = ""
            self._update_status()
            return
        assert report is not None
        self.report = report
        self.original = deepcopy(report.get("file_limits") or {})
        self.doc = deepcopy(self.original)
        self.ceiling = int(report.get("pool_ceiling") or self.ceiling)
        self.message = "Saved. Caps apply at the next scheduler tick."
        self.error_text = ""
        self.render_rows()
        self._update_status()

    def action_close(self) -> None:
        self.dismiss(deepcopy(self.doc))


class DiscoveryScreen(ModalScreen[dict[str, Any] | None]):
    """The three discovery stages: one row each, one policy write on save.

    ``t`` toggles the selected stage; left/right picks a column and ``e`` edits the
    value under the cursor (the scout's interval or fixed hour, or one intake knob:
    ``min_interval_s``, ``per_tick``, ``per_day``, ``max_in_flight`` and, for
    ``intake_new`` only, ``min_age_s``); ``s`` saves every edited stage through the
    same API the web page and the CLI use. With no payload (the API unreachable)
    the screen is read-only and says so.
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("t", "toggle", "On/off"),
        Binding("e", "edit", "Edit", show=False),
        Binding("s", "save", "Save"),
        Binding("r", "refresh", "Refresh", show=False),
    ]

    def __init__(self, payload: dict[str, Any] | None, *, error: str = "") -> None:
        super().__init__()
        self.payload: dict[str, Any] = {}
        self.doc: dict[str, dict[str, Any]] = {}
        self.dirty: set[str] = set()
        self.message = ""
        self.error_text = error
        self._editing = ""
        self._editing_field = ""
        if payload is not None:
            self.apply(payload)

    def compose(self) -> ComposeResult:
        with Vertical(id="track-box", classes="box"):
            yield Static(self.head_text(), id="track-head")
            yield DataTable(id="track-table")
            yield Input(
                placeholder="value for the selected column; enter applies",
                id="track-input",
            )
            yield Static(id="track-status")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.cursor_type = "cell"
        table.clear(columns=True)
        for field, label in TRACK_COLUMNS:
            table.add_column(label, key=field)
        self.render_rows()
        self._update_status()
        table.focus()

    # ---- document helpers ----
    def head_text(self) -> Text:
        text = Text("Discovery track: scout + two intake stages", style="bold")
        text.append(f" · {clean(self.payload.get('file') or 'code defaults', 120)}\n", style="dim")
        text.append(
            "t toggles the selected stage; left/right picks a value and e edits it; "
            "s saves every edit. The scout row is the scheduled discovery task; the "
            "intake stages run on the scheduler tick.",
            style="dim",
        )
        return text

    def stage_at_cursor(self) -> dict[str, Any] | None:
        table = self.query_one(DataTable)
        index = table.cursor_row
        stages = self.payload.get("stages") or []
        if 0 <= index < len(stages):
            return stages[index]
        return None

    def apply(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.error_text = str(payload.get("file_error") or "")
        self.doc = {}
        for stage in payload.get("stages") or []:
            name = str(stage.get("stage"))
            if stage.get("driver") == "scheduled":
                self.doc[name] = {
                    "enabled": bool(stage.get("enabled")),
                    "interval_s": int(stage.get("interval_s") or 0),
                    "at_hour": str(stage.get("at_hour") or ""),
                }
            else:
                self.doc[name] = {
                    "enabled": bool(stage.get("enabled")),
                    "min_interval_s": float(stage.get("min_interval_s") or 0),
                    "per_tick": int(stage.get("per_tick") or 0),
                    "per_day": int(stage.get("per_day") or 0),
                    "max_in_flight": int(stage.get("max_in_flight") or 0),
                    "kinds": list(stage.get("kinds") or []),
                }
                if name == "intake_new":
                    # Re-pin's schema has no minimum age; omitting it leaves that
                    # cell uneditable instead of silently dropping the edit on save.
                    self.doc[name]["min_age_s"] = float(stage.get("min_age_s") or 0)
        self.dirty.clear()
        self.render_rows()
        self._update_status()

    def _cadence_text(self, name: str, row: dict[str, Any]) -> str:
        if name == "scout":
            if row.get("at_hour"):
                return f"daily {row['at_hour']}"
            return f"every {int(row.get('interval_s') or 0)} s"
        every = float(row.get("min_interval_s") or 0)
        return "every tick" if every <= 0 else f"every {every:g} s"

    def _cadence_value(self, name: str, row: dict[str, Any]) -> str:
        if name == "scout":
            if row.get("at_hour"):
                return str(row["at_hour"])
            return str(int(row.get("interval_s") or 0))
        return f"{float(row.get('min_interval_s') or 0):g}"

    def _cell_text(
        self, name: str, row: dict[str, Any], stage: dict[str, Any], field: str
    ) -> str:
        if field == "stage":
            return clean(name, 20)
        if field == "enabled":
            return "on" if row.get("enabled") else "off"
        if field == "cadence":
            return self._cadence_text(name, row)
        if field == "last":
            return (
                f"{clean(stage.get('last_finished_at') or 'never', 30)} "
                f"{clean(stage.get('last_outcome') or '-', 12)}"
            )
        if field == "depth":
            return str(stage.get("depth") or 0)
        if name == "scout" or field not in row:
            return "—"
        if field == "min_age_s":
            return f"{float(row[field] or 0):g}s"
        return str(int(row.get(field) or 0))

    # ---- rendering ----
    def render_rows(self) -> None:
        if not self.query(DataTable) or not self.query("#track-head"):
            return
        table = self.query_one(DataTable)
        selected = table.cursor_row
        table.clear()
        for stage in self.payload.get("stages") or []:
            name = str(stage.get("stage"))
            row = self.doc.get(name) or {}
            table.add_row(
                *[
                    Text(
                        self._cell_text(name, row, stage, field),
                        justify="right" if field == "depth" else "left",
                    )
                    for field, _label in TRACK_COLUMNS
                ],
                key=name,
            )
        if table.row_count:
            table.move_cursor(row=min(selected, table.row_count - 1))
        self.query_one("#track-head", Static).update(self.head_text())

    def _update_status(self) -> None:
        # Same pre-compose window as render_rows: __init__ applies a payload
        # before the widgets exist, so a status write must wait for compose.
        if not self.query("#track-status"):
            return
        status = self.query_one("#track-status", Static)
        if self.error_text:
            prefix = "read-only: " if not self.payload else ""
            status.update(Text(clean(prefix + self.error_text, 300), style="bold red"))
        elif not self.payload:
            status.update(Text("read-only: the daemon did not answer", style="bold red"))
        elif self.message:
            status.update(Text(clean(self.message, 200), style="green"))
        else:
            status.update(Text("←/→ pick · e edit · t toggle · s save · r refresh", style="dim"))

    # ---- actions ----
    def action_toggle(self) -> None:
        stage = self.stage_at_cursor()
        if stage is None or not self.payload:
            return
        name = str(stage.get("stage"))
        row = self.doc.get(name) or {}
        row["enabled"] = not bool(row.get("enabled"))
        self.doc[name] = row
        self.dirty.add(name)
        self.message = ""
        self.render_rows()
        self._update_status()

    def _column_field(self) -> str:
        table = self.query_one(DataTable)
        columns = table.ordered_columns
        if 0 <= table.cursor_column < len(columns):
            # add_column(key=...) is wrapped in a ColumnKey, whose string is .value.
            return str(getattr(columns[table.cursor_column].key, "value", ""))
        return ""

    def action_edit(self) -> None:
        stage = self.stage_at_cursor()
        if stage is None or not self.payload:
            return
        name = str(stage.get("stage"))
        row = self.doc.get(name) or {}
        field = self._column_field()
        try:
            self._check_editable(name, row, field)
        except ValueError as exc:
            self.error_text = str(exc)
            self._update_status()
            return
        self._editing = name
        self._editing_field = field
        box = self.query_one("#track-input", Input)
        box.placeholder = f"{field.replace('_', ' ')} for {name}; enter applies"
        box.value = self._field_value(name, row, field)
        box.focus()

    def _check_editable(self, name: str, row: dict[str, Any], field: str) -> None:
        """Refuse a column that holds no policy value, naming the wall."""
        if field in {"stage", "last", "depth"}:
            raise ValueError("that column is read-only; move right to a policy value")
        if field == "enabled":
            raise ValueError("t toggles the stage; e edits the other columns")
        if name == "scout" and field != "cadence":
            raise ValueError(
                "the scout is a scheduled task; only its cadence is editable here"
            )
        # The cadence column is the stage's min_interval_s, not a row key of its own.
        if field == "cadence":
            return
        if field not in row:
            raise ValueError(f"{name} has no {field.replace('_', ' ')} policy value")

    def _field_value(self, name: str, row: dict[str, Any], field: str) -> str:
        if field == "cadence":
            return self._cadence_value(name, row)
        if field == "min_age_s":
            return f"{float(row.get(field) or 0):g}"
        return str(int(row.get(field) or 0))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        name = self._editing
        row = self.doc.get(name)
        if not name or row is None or not self._editing_field:
            return
        try:
            self._apply_edit(name, row, self._editing_field, event.value.strip())
        except ValueError as exc:
            self.error_text = f"{self._editing_field}: {exc}"
            self._update_status()
            return
        self.doc[name] = row
        self.dirty.add(name)
        self.message = ""
        self.error_text = ""
        self.query_one(DataTable).focus()
        self.render_rows()
        self._update_status()

    def _apply_edit(
        self, name: str, row: dict[str, Any], field: str, text: str
    ) -> None:
        """One cell's new value, bounded the way the policy store bounds it."""
        if name == "scout":
            if row.get("at_hour"):
                if not text:
                    raise ValueError("enter HH:MM")
                row["at_hour"] = text
                return
            interval = self._number(text, int)
            if interval < 60:
                raise ValueError("the interval must be at least 60 seconds")
            row["interval_s"] = interval
            return
        kind = float if field in {"cadence", "min_age_s"} else int
        number = self._number(text, kind)
        if not math.isfinite(number):
            raise ValueError("a finite number")
        if field == "cadence":
            if number < 0:
                raise ValueError("the interval must be 0 or more")
            row["min_interval_s"] = number
        elif field == "min_age_s":
            if number < 0:
                raise ValueError("the age must be 0 or more")
            row["min_age_s"] = number
        else:
            # intake_new's ceilings start at 1; intake_repin's 0 is the unbounded sentinel.
            floor = 1 if name == "intake_new" else 0
            if number < floor:
                raise ValueError(f"must be at least {floor}")
            row[field] = int(number)

    @staticmethod
    def _number(text: str, kind: type) -> float:
        try:
            return kind(text)
        except ValueError:
            raise ValueError(
                "a whole number" if kind is int else "a number"
            ) from None

    def action_save(self) -> None:
        if not self.payload:
            return
        if not self.dirty:
            self.message = "Nothing to save."
            self._update_status()
            return
        self.message = "Saving…"
        self.error_text = ""
        self._update_status()
        policies: dict[str, dict[str, Any]] = {}
        scout: dict[str, Any] | None = None
        for name in sorted(self.dirty):
            row = self.doc.get(name) or {}
            if name == "scout":
                scout = {"enabled": bool(row.get("enabled"))}
                if row.get("at_hour"):
                    scout["at_hour"] = str(row["at_hour"])
                else:
                    scout["interval_s"] = int(row.get("interval_s") or 0)
            else:
                policies[name] = self._policy(name, row)
        self.app.save_track(policies, scout, self._saved)

    def _policy(self, name: str, row: dict[str, Any]) -> dict[str, Any]:
        policy: dict[str, Any] = {
            key: row[key]
            for key in ("enabled", "min_interval_s", "per_tick", "per_day", "max_in_flight")
            if key in row
        }
        if name == "intake_new":
            policy["min_age_s"] = row.get("min_age_s", 0)
            policy["kinds"] = list(row.get("kinds") or [])
        return policy

    def _saved(self, payload: dict[str, Any] | None, exc: CLIError | None) -> None:
        if exc is not None:
            self.error_text = f"Error: {clean(exc.detail or str(exc), 300)}"
            self.message = ""
            self._update_status()
            return
        assert payload is not None
        self.message = "Saved."
        self.apply(payload)

    def action_refresh(self) -> None:
        self.message = ""
        self.app.open_discovery_track()

    def action_close(self) -> None:
        self.dismiss(deepcopy(self.doc))


class BudgetsScreen(ModalScreen[None]):
    """Every budget row: stored, effective and source; one PUT on save.

    The rows are ``budgetpage.rows`` -- the same rows, source labels and write
    route the web page and the CLI use. ``file_error`` means the last good
    document is in force and writes are refused, so the screen says so instead
    of pretending an edit landed.
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("enter", "edit", "Set", show=False),
        Binding("s", "save", "Save"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__()
        self.report = report
        self.fields = self._stored_fields()
        self.rows: list[dict[str, str] | None] = []
        self.message = ""
        self.error_text = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="budget-box", classes="box"):
            yield Static(self.head_text(), id="budget-head")
            yield DataTable(id="budget-table")
            yield Input(
                placeholder="new value for the selected row; enter stages it",
                id="budget-input",
            )
            yield Static(id="budget-status")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.cursor_type = "row"
        table.clear(columns=True)
        table.add_column("Budget", key="budget")
        table.add_column("Stored", key="stored")
        table.add_column("Effective", key="effective")
        table.add_column("Source", key="source")
        self.render_rows()
        self._update_status()
        table.focus()

    # ---- report helpers ----
    def all_rows(self) -> list[dict[str, str]]:
        return [
            row
            for section in budgetpage.rows(self.report)
            for row in section["rows"]
        ]

    def _stored_fields(self) -> dict[str, str]:
        return {row["field"]: row["value"] for row in self.all_rows()}

    def pending(self) -> dict[str, Any]:
        return budgetpage.document(self.fields)

    def changed(self) -> bool:
        return self.pending() != budgetpage.document(self._stored_fields())

    def row_at_cursor(self) -> dict[str, str] | None:
        index = self.query_one(DataTable).cursor_row
        if 0 <= index < len(self.rows):
            return self.rows[index]
        return None

    def head_text(self) -> Text:
        text = Text("Budgets — one live document.", style="bold")
        text.append(
            " Stored is what the document carries; effective is what a card or a "
            "turn gets right now; source names the level that supplied it. A card "
            "inherits its stream, then the factory row; a turn inherits its step, "
            "then its stream, then the factory.",
            style="dim",
        )
        file_error = clean(self.report.get("file_error") or "", 300)
        if file_error:
            text.append(
                f"\nfile: {file_error} — the last good document is in force and "
                "writes are refused.",
                style="bold red",
            )
        return text

    # ---- rendering ----
    def render_rows(self) -> None:
        # Same pre-compose window as LimitsScreen.render_rows.
        if not self.is_attached or not self.query(DataTable):
            return
        table = self.query_one(DataTable)
        selected = table.cursor_row
        table.clear()
        self.rows = []
        for section in budgetpage.rows(self.report):
            table.add_row(
                Text(clean(section["label"], 60), style="bold"),
                Text(""),
                Text(""),
                Text(""),
            )
            self.rows.append(None)
            for row in section["rows"]:
                stored = self.fields.get(row["field"], row["value"])
                table.add_row(
                    Text(clean(row["label"], 60)),
                    Text(stored or "—", justify="right"),
                    Text(row["effective"] or "—", justify="right"),
                    Text(clean(row["source"], 30)),
                )
                self.rows.append(row)
        if table.row_count:
            table.move_cursor(row=min(selected, table.row_count - 1))
        self.query_one("#budget-head", Static).update(self.head_text())

    def _update_status(self) -> None:
        status = self.query_one("#budget-status", Static)
        if self.error_text:
            status.update(Text(clean(self.error_text, 300), style="bold red"))
        elif self.message:
            status.update(Text(clean(self.message, 200), style="green"))
        elif self.changed():
            status.update(Text("unsaved changes · s save · r discard · esc close", style="yellow"))
        else:
            status.update(
                Text("enter set a value · s save · r re-read · esc close", style="dim")
            )

    def apply(self, report: dict[str, Any]) -> None:
        if not self.is_attached or not self.query("#budget-table"):
            return
        self.report = report
        self.fields = self._stored_fields()
        self.render_rows()
        self._update_status()

    # ---- actions ----
    def action_edit(self) -> None:
        row = self.row_at_cursor()
        if row is None or not row.get("field"):
            return
        field = self.query_one(Input)
        field.value = ""
        field.focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_edit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        row = self.row_at_cursor()
        if row is None or not row.get("field"):
            return
        self.query_one(DataTable).focus()
        if self.report.get("file_error"):
            self.error_text = (
                "The budget file is malformed; fix or remove it before changing it."
            )
            self._update_status()
            return
        self.fields[row["field"]] = event.value.strip()
        try:
            self.pending()
        except ValueError as exc:
            self.error_text = str(exc)
            self.message = ""
            self._update_status()
            return
        self.message = ""
        self.error_text = ""
        self.render_rows()
        self._update_status()

    def action_save(self) -> None:
        if self.report.get("file_error"):
            self.error_text = (
                "The budget file is malformed; fix or remove it before changing it."
            )
            self._update_status()
            return
        if not self.changed():
            self.message = "No changes to save."
            self.error_text = ""
            self._update_status()
            return
        try:
            document = self.pending()
        except ValueError as exc:
            self.error_text = str(exc)
            self.message = ""
            self._update_status()
            return
        self.message = "Saving…"
        self.error_text = ""
        self._update_status()
        self.app.save_budget(document, self._saved)

    def _saved(
        self, report: dict[str, Any] | None, exc: CLIError | None
    ) -> None:
        if exc is not None:
            self.error_text = f"Error: {clean(exc.detail or str(exc), 300)}"
            self.message = ""
            self._update_status()
            return
        assert report is not None
        self.apply(report)
        self.message = "Saved. Inherited cards follow on the next tick."
        self.error_text = ""
        self._update_status()

    def action_refresh(self) -> None:
        self.message = "Re-reading the budget document…"
        self.error_text = ""
        self._update_status()
        self.app.open_budgets()

    def action_close(self) -> None:
        self.dismiss()


class RolesScreen(ModalScreen[None]):
    """One dropdown per model slot, saved as one merged roles document.

    Same store and endpoint as the web page: ``GET /api/roles`` for the values,
    the effective slot and the ``@slot — model`` option list, a single ``PUT``
    on save and a single ``POST /api/roles/refresh`` for the slot list.
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("ctrl+s", "save", "Save"),
        Binding("ctrl+r", "refresh", "Refresh"),
    ]

    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__()
        self.report = report
        self.message = ""
        self.error_text = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="roles-box", classes="box"):
            yield Static(self.head_text(), id="roles-head")
            yield Static(self.error_rows(), id="roles-errors")
            with VerticalScroll(id="roles-rows"):
                yield from self.row_widgets()
            yield Static(id="roles-status")
        yield Footer()

    def on_mount(self) -> None:
        self.update_status()

    # ---- report helpers ----
    @staticmethod
    def select_id(field: str) -> str:
        return "role-" + field.replace(".", "-")

    @staticmethod
    def label_id(field: str) -> str:
        return "label-" + RolesScreen.select_id(field)

    def all_rows(self) -> list[dict[str, str]]:
        return [
            row
            for section in rolepage.sections(self.report)
            for row in section["rows"]
        ]

    def select_options(self) -> list[tuple[str, str]]:
        return [
            (option["label"], option["value"])
            for option in rolepage.options(self.report)
        ]

    def row_text(self, row: dict[str, str]) -> Text:
        text = Text(clean(row["label"], 40))
        if row["field"].startswith("stage."):
            text.append(
                f" → {clean(row['effective'] or 'no model', 60)}"
                f" ({clean(row['source'], 20)})",
                style="dim",
            )
        return text

    def row_widgets(self) -> list[Any]:
        widgets: list[Any] = []
        options = self.select_options()
        for section in rolepage.sections(self.report):
            widgets.append(
                Static(clean(section["label"], 60), classes="roles-section")
            )
            for row in section["rows"]:
                widgets.append(
                    Horizontal(
                        Static(
                            self.row_text(row),
                            id=self.label_id(row["field"]),
                            classes="roles-label",
                        ),
                        Select(
                            options,
                            value=row["value"],
                            allow_blank=False,
                            id=self.select_id(row["field"]),
                        ),
                        classes="roles-row",
                    )
                )
        return widgets

    def head_text(self) -> Text:
        text = Text("Model roles — the screen overrides config.toml.", style="bold")
        text.append(
            " Each worker takes its step choice, then its stream default, then the "
            "global default; the reviewer never inherits the global default.",
            style="dim",
        )
        text.append(
            f"\n{len(self.all_rows())} settings · enter opens a dropdown · "
            "ctrl+s save (one PUT) · ctrl+r re-read omp's slots · esc close",
            style="dim",
        )
        return text

    def error_rows(self) -> Text:
        report = self.report
        text = Text()
        file_error = clean(report.get("file_error") or "", 300)
        catalog_error = clean((report.get("catalog") or {}).get("error") or "", 300)
        if file_error:
            text.append(f"roles file: {file_error}\n", style="bold red")
        if catalog_error:
            text.append(f"slot catalog: {catalog_error}", style="bold red")
        return text

    def update_status(self) -> None:
        status = self.query_one("#roles-status", Static)
        if self.error_text:
            status.update(Text(clean(self.error_text, 300), style="bold red"))
        elif self.message:
            status.update(Text(clean(self.message, 200), style="green"))
        else:
            status.update(
                Text(
                    "enter opens a dropdown · ctrl+s save · ctrl+r refresh · esc close",
                    style="dim",
                )
            )

    def current_document(self) -> dict[str, Any]:
        fields = {
            row["field"]: self.query_one(
                "#" + self.select_id(row["field"]), Select
            ).value
            for row in self.all_rows()
        }
        return rolepage.document(fields)

    def apply(self, report: dict[str, Any]) -> None:
        if not self.is_attached or not self.query("#roles-rows"):
            return
        self.report = report
        options = self.select_options()
        for row in self.all_rows():
            widget = self.query_one("#" + self.select_id(row["field"]), Select)
            widget.set_options(options)
            widget.value = row["value"]
            self.query_one("#" + self.label_id(row["field"]), Static).update(
                self.row_text(row)
            )
        self.query_one("#roles-head", Static).update(self.head_text())
        self.query_one("#roles-errors", Static).update(self.error_rows())

    # ---- actions ----
    def action_save(self) -> None:
        document = self.current_document()
        if document == (self.report.get("choices") or {}):
            self.message = "No changes to save."
            self.error_text = ""
            self.update_status()
            return
        self.message = "Saving…"
        self.error_text = ""
        self.update_status()
        self.app.save_roles(document, self._saved)

    def _saved(
        self, report: dict[str, Any] | None, exc: CLIError | None
    ) -> None:
        if exc is not None:
            self.error_text = f"Error: {clean(exc.detail or str(exc), 300)}"
            self.message = ""
            self.update_status()
            return
        assert report is not None
        self.apply(report)
        self.message = "Saved — the next omp command uses these slots."
        self.update_status()

    def action_refresh(self) -> None:
        self.message = "Refreshing omp's slot list…"
        self.error_text = ""
        self.update_status()
        self.app.refresh_roles(self._refreshed)

    def _refreshed(
        self, report: dict[str, Any] | None, exc: CLIError | None
    ) -> None:
        if exc is not None:
            self.error_text = f"Error: {clean(exc.detail or str(exc), 300)}"
            self.message = ""
            self.update_status()
            return
        assert report is not None
        self.apply(report)
        self.message = "Refreshed omp's slot list."
        self.update_status()

    def action_close(self) -> None:
        self.dismiss()


class AutonomyScreen(ModalScreen[None]):
    """Every autonomy row (gate types, switches, classes) from the one view model."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__()
        self.report = report
        self.rows: list[dict[str, Any] | None] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="autonomy-box", classes="box"):
            yield Static(self.head_text(), id="autonomy-head")
            yield DataTable(id="autonomy-table")
            yield Static(id="autonomy-status")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.cursor_type = "row"
        table.add_column("Autonomy", key="label")
        table.add_column("Key", key="key")
        table.add_column("Risk", key="risk")
        table.add_column("State", key="state")
        table.add_column("Held", key="held")
        table.add_column("What it enables", key="enables")
        self.render_rows()
        table.focus()

    def head_text(self) -> Text:
        text = Text("Autonomy", style="bold")
        text.append(
            "\nOne policy table for the gate types, the extra switches and the decision classes.\n",
            style="dim",
        )
        text.append(
            "A class resolves only when its own switch and its gate type's switch are both on; "
            "Held counts the live gates waiting on that row right now.\n",
            style="dim",
        )
        text.append(
            "Read live from the policy file; a change applies on the next scheduler tick, no restart.\n",
            style="dim",
        )
        error = str((self.report or {}).get("file_error") or "")
        if error:
            text.append(f"Policy file problem: {error}\n", style="red")
        return text

    def render_rows(self) -> None:
        table = self.query_one(DataTable)
        table.clear()
        self.rows = []
        view = (self.report or {}).get("overview") or {}
        header = ""
        for row in view.get("rows") or []:
            if row["kind"] == "class":
                marker = str(row.get("risk") or "")
                heading = str(row.get("risk_label") or marker)
            elif row["kind"] == "gate_type":
                marker, heading = "gate_type", "Gate types"
            else:
                marker, heading = "switch", "Other switches"
            if marker != header:
                header = marker
                table.add_row(Text(heading, style="bold"), Text(""), Text(""), Text(""), Text(""), Text(""))
                self.rows.append(None)
            state = "on" if row["on"] else "off"
            if not row["executable"]:
                state += " · not executable"
            table.add_row(
                Text(row["label"]),
                Text(row["key"], style="dim"),
                Text(str(row.get("risk_label") or "—")),
                Text(state),
                Text(str(row["held_count"]) if row["held_count"] else ""),
                Text(clean(row["enables"], 100)),
            )
            self.rows.append(row)

    def _current(self) -> dict[str, Any] | None:
        table = self.query_one(DataTable)
        index = table.cursor_row
        if 0 <= index < len(self.rows):
            return self.rows[index]
        return None

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_toggle()

    def action_toggle(self) -> None:
        status = self.query_one("#autonomy-status", Static)
        current = self._current()
        if current is None:
            status.update(Text("Select an autonomy row.", style="dim"))
            return
        if not current["executable"]:
            status.update(
                Text(
                    f"{current['label']}: not executable automatically — the operator keeps this one.",
                    style="yellow",
                )
            )
            return
        status.update(Text(f"Saving {current['label']} …", style="dim"))
        self.app.toggle_autonomy(current, not bool(current["on"]))

    def action_refresh(self) -> None:
        self.app.fetch_autonomy()

    def apply(self, report: dict[str, Any]) -> None:
        if not self.is_attached:
            return
        selected = self._current()
        self.report = report
        self.render_rows()
        if selected is not None:
            for index, row in enumerate(self.rows):
                if row is not None and row["key"] == selected["key"]:
                    self.query_one(DataTable).move_cursor(row=index)
                    break
        self.query_one("#autonomy-head", Static).update(self.head_text())
        self.query_one("#autonomy-status", Static).update(
            Text("Saved — the next scheduler tick uses it.", style="green")
        )

    def action_close(self) -> None:
        self.dismiss()


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [
        Binding("y", "confirm", "Yes"),
        Binding("n", "cancel", "No"),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box", classes="box"):
            yield Static(Text(clean_block(self.message)))
            yield Static(Text("y confirm · n cancel", style="dim"))

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


def main(
    base_url: str,
    receipt_roots: list[Path] | None = None,
    db_path: Path | str | None = None,
) -> int:
    FactoryTui(base_url, receipt_roots, db_path).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8420"))

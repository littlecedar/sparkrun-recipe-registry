"""Index redirect, health probe, and the t9 board pages backed by ``FactoryAPI``.

``_call`` proxies every read and write through ``AUTOFACTORY_BOARD_API_URL`` when
set (the live daemon owns scheduler and lease state); without it the sidecar
falls back to t8's in-process API. t10 flips this seam to the in-process API and
deletes the temporary graph/events/detail endpoints.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timezone
import functools
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Iterable
import urllib.request
from urllib.parse import quote, urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    JsonResponse,
    QueryDict,
    StreamingHttpResponse,
)
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt

from autofactory import budgetpage, daily, discovery_sources, estimates, resolver, rolepage
from autofactory.api import FactoryAPI
from autofactory.autonomy import (
    DECISION_CLASSES,
    GATE_BYPASS_EVENT,
    GATE_TYPE_ROWS,
    RISK_LEVELS,
)
from autofactory.cli import CLIError, FactoryClient
from autofactory.db import FactoryDB
from autofactory.fenceworkload import CUTOVER_GATE_TEXT
from autofactory.gates import classify_gate, gate_tier
from autofactory.spend import (
    HISTORY_RANGES,
    history_plot,
)
from autofactory.logs import MAX_LINES, LogFollower
from autofactory.models import (
    HOLDING_STAGE_VALUES,
    display_support_title,
    http_urls,
    model_card_url,
)
from autofactory.watch.detectors import WATCH_DETECTORS
from autofactory.webdjango import cards, forms, services


@functools.lru_cache(maxsize=4)
def _factory_api_for(path_text: str) -> FactoryAPI:
    path = Path(path_text)
    if not path.is_file():
        raise ImproperlyConfigured(f"factory.db not found at {path}")
    return FactoryAPI(FactoryDB(path))


def get_factory_api() -> FactoryAPI:
    """The daemon's live API when this process hosts it, else the sidecar's read-only one.

    The sidecar fallback is a bare ``FactoryAPI(FactoryDB(path))``: no scheduler,
    discovery trigger, or repo_dir, so it must never answer for a running daemon.
    """
    try:
        return services.get_api()
    except RuntimeError:  # standalone sidecar: no daemon API configured
        return _factory_api_for(str(settings.FACTORY_DB_PATH))


# Tests and settings overrides reset the cache; keep the familiar attribute.
get_factory_api.cache_clear = _factory_api_for.cache_clear  # type: ignore[attr-defined]
get_factory_api.cache_info = _factory_api_for.cache_info  # type: ignore[attr-defined]


class ThreadDBCloseMiddleware:
    """Close request-thread SQLite connections after non-streaming responses.

    Django can run each sync view on a fresh worker thread; a thread-local
    connection cached by FactoryDB would otherwise leak one fd per request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            return self.get_response(request)
        finally:
            _close_thread_dbs()


def _close_thread_dbs() -> None:
    try:
        db = get_factory_api().db
    except Exception:  # noqa: BLE001 - optional during startup
        return
    try:
        db.close_thread_connection()
    except Exception:  # noqa: BLE001
        pass


_SYNC_STREAM_END = object()


def _next_sync_chunk(iterator: Any) -> Any:
    return next(iterator, _SYNC_STREAM_END)


async def _async_chunks(iterator: Any):
    """Read a blocking iterator one chunk per executor hop; never buffer it."""
    while True:
        chunk = await asyncio.to_thread(_next_sync_chunk, iterator)
        if chunk is _SYNC_STREAM_END:
            return
        yield chunk


class AsyncStreamingMiddleware:
    """Hand the ASGI handler an async iterator for synchronously-read streams.

    WhiteNoise answers ``/static/`` with a ``FileResponse`` whose iterator blocks
    on file reads; Django's ASGI handler then maps it with a warning once per
    process. Read it chunk-wise in a thread instead of buffering the file.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # Only ASGI needs the rewrite; the WSGI/test-client path consumes the
        # response's sync iterator and would choke on an async generator.
        if (
            getattr(request, "scope", None) is not None
            and getattr(response, "streaming", False)
            and not getattr(response, "is_async", False)
        ):
            response.streaming_content = _async_chunks(response.streaming_content)
        return response


class _StreamWorker:
    """One SQLite-owning thread per SSE response, closed when the stream ends."""

    def __init__(self, db: FactoryDB) -> None:
        self._db = db
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sse-db")

    async def run(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, functools.partial(fn, *args, **kwargs))

    def close(self) -> None:
        """Close the worker thread's SQLite connection, then retire the thread."""
        self._pool.submit(self._db.close_thread_connection)
        self._pool.shutdown(wait=False)


def index(request):
    return redirect("board")


def healthz(request):
    resp = get_factory_api().handle("GET", "/api/status")
    return JsonResponse(resp.body, status=resp.status)


# ---------------------------------------------------------------------------
# API bridge
# ---------------------------------------------------------------------------


class BoardAPIError(Exception):
    """A non-2xx response or transport failure from the board's API source."""

    def __init__(self, status: int, detail: str, body: Any = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.body = body if isinstance(body, dict) else {}


def _api_detail(body: Any) -> str:
    if isinstance(body, dict):
        return str(body.get("detail") or body.get("error") or body)
    return str(body)


def _proxy_error(exc: CLIError) -> BoardAPIError:
    message = str(exc)
    status = 502
    detail = message
    parsed: Any = None
    if message.startswith("HTTP "):
        head, _, rest = message[5:].partition(": ")
        try:
            status = int(head)
        except ValueError:
            pass
        detail = rest or message
        try:
            parsed = json.loads(detail)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            detail = str(parsed.get("detail") or parsed.get("error") or detail)
    return BoardAPIError(status, detail, parsed)


def _call(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    text: bool = False,
    headers: dict[str, str] | None = None,
) -> Any:
    base_url = os.environ.get("AUTOFACTORY_BOARD_API_URL", "").strip()
    if base_url:
        try:
            return FactoryClient(base_url).request(
                method, path, body=body, expect_text=text, headers=headers
            )
        except CLIError as exc:
            raise _proxy_error(exc) from exc
    response = get_factory_api().handle(method, path, body, headers)
    if response.status >= 400:
        raise BoardAPIError(response.status, _api_detail(response.body), response.body)
    return response.encode().decode("utf-8", "replace") if text else response.body


# ---------------------------------------------------------------------------
# Page context
# ---------------------------------------------------------------------------


def _item_totals(item_id: str) -> dict[str, Any]:
    try:
        db = get_factory_api().db
        item = db.get_item(item_id)
        if item is None:
            return {}
        return {
            **estimates.item_totals(db, item),
            "allowed_h": estimates.item_budget(item)["allowed_h"],
        }
    except Exception:  # noqa: BLE001 - the sidecar may not own a DB path
        return {}


def _source_url(item: dict[str, Any]) -> str:
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    recorded = spec.get("source_urls") if isinstance(spec.get("source_urls"), list) else []
    fallback = model_card_url(str(item.get("model_repo") or ""))
    urls = http_urls([*recorded, fallback]) if fallback else http_urls(recorded)
    return urls[0] if urls else ""


def _fmt_ts(value: Any) -> str:
    text = str(value or "")
    if not text:
        return "unknown"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return parsed.strftime("%Y-%m-%d %H:%M")


def _gate_class(gate: dict[str, Any]) -> str:
    explicit = str(gate.get("class") or gate.get("support_class") or "")
    if explicit in {"owner", "technical"}:
        return explicit
    return classify_gate(gate)


def _gate_state(gate: dict[str, Any]) -> str:
    explicit = str(gate.get("state") or "")
    if explicit:
        return explicit
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = details.get("agent_handling") if isinstance(details.get("agent_handling"), dict) else {}
    return str(handling.get("state") or gate.get("status") or "")


def _delegated_gate(gate: dict[str, Any]) -> bool:
    """A gate an agent is carrying out on the operator's behalf, not awaiting them."""
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = details.get("agent_handling") if isinstance(details.get("agent_handling"), dict) else {}
    has_item = bool(handling.get("support_item_id") or gate.get("support_item_id"))
    return has_item and _gate_state(gate) in {"active", "waiting"} and gate_tier(gate) < 3


AWAITING_STATUS = "awaiting_approval"
RETIRED_SUPPORT_STATUSES = frozenset({"retired"})


def _support_of(gate: dict[str, Any]) -> dict[str, Any]:
    support = gate.get("support_item")
    return support if isinstance(support, dict) else {}


def _support_live(gate: dict[str, Any]) -> bool:
    """A gate whose delegated support task still exists and is not retired.

    A known item status is authoritative; a bare id with no payload keeps the
    legacy reading so older callers still place the gate.
    """
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = details.get("agent_handling") if isinstance(details.get("agent_handling"), dict) else {}
    support = _support_of(gate)
    support_id = str(
        support.get("id")
        or handling.get("support_item_id")
        or gate.get("support_item_id")
        or ""
    )
    if not support_id:
        return False
    if support:
        return str(support.get("status") or "") not in RETIRED_SUPPORT_STATUSES
    return True


def _support_retired(gate: dict[str, Any]) -> bool:
    support = _support_of(gate)
    return bool(support) and str(support.get("status") or "") == "retired"


def _owner_handled_gate(gate: dict[str, Any]) -> bool:
    """Owner work a factory agent carries: a live support task, or an active turn."""
    if _gate_class(gate) != "owner" or _support_retired(gate):
        return False
    return _support_live(gate) or _gate_state(gate) in {"active", "waiting"}


def _placement_buckets(
    items: list[dict[str, Any]], gates: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Partition every awaiting-approval item into exactly one page bucket.

    Priority order is the invariant: an actionable pending owner gate, then an
    owner gate with a live support task, then technical work (including a tier-3
    escalation whose support task is retired), then a state-repair alert. Each
    awaiting item lands in one bucket, so no item is on two pages and none is
    on zero.
    """
    by_item: dict[str, list[dict[str, Any]]] = {}
    for gate in gates:
        if isinstance(gate, dict) and gate.get("item_id"):
            by_item.setdefault(str(gate["item_id"]), []).append(gate)
    buckets: dict[str, list[dict[str, Any]]] = {
        "waiting": [],
        "handled": [],
        "technical": [],
        "repair": [],
    }
    for item in items:
        if not isinstance(item, dict) or str(item.get("status") or "") != AWAITING_STATUS:
            continue
        live = [
            gate
            for gate in by_item.get(str(item.get("id")), [])
            if str(gate.get("status") or "") in {"pending", "deferred"}
        ]
        waiting = [
            gate
            for gate in live
            if _gate_class(gate) == "owner"
            and str(gate.get("status") or "") == "pending"
            and cards.actionable_owner_gate(gate)
        ]
        handled = [
            gate for gate in live if gate not in waiting and _owner_handled_gate(gate)
        ]
        technical = [
            gate
            for gate in live
            if gate not in waiting
            and gate not in handled
            and (
                _gate_class(gate) == "technical"
                or gate_tier(gate) >= 3
                or _gate_state(gate) == "escalated"
            )
        ]
        entry = {"item": item, "gates": live}
        if waiting:
            buckets["waiting"].extend({**entry, "gate": gate} for gate in waiting)
        elif handled:
            buckets["handled"].extend({**entry, "gate": gate} for gate in handled)
        elif technical:
            buckets["technical"].extend({**entry, "gate": gate} for gate in technical)
        else:
            buckets["repair"].append({**entry, "gate": None})
    # A delegated owner gate whose item is not awaiting approval still belongs
    # on the Inbox as factory-handled work; it is never shown on Support.
    awaiting_ids = {
        str(entry["item"].get("id"))
        for entries in buckets.values()
        for entry in entries
    }
    for item_id, item_gates in by_item.items():
        if item_id in awaiting_ids:
            continue
        for gate in item_gates:
            if (
                str(gate.get("status") or "") in {"pending", "deferred"}
                and _owner_handled_gate(gate)
                and not cards.actionable_owner_gate(gate)
            ):
                item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
                buckets["handled"].append(
                    {
                        "item": item
                        or {"id": item_id, "title": gate.get("item_title") or item_id},
                        "gate": gate,
                        "gates": item_gates,
                    }
                )
                break
    # Factory-handled technical gates stay visible on Technical Support even
    # though their items wait blocked, never in the owner's queue.
    for item_id, item_gates in by_item.items():
        if item_id in awaiting_ids:
            continue
        for gate in item_gates:
            if str(gate.get("status") or "") not in {"pending", "deferred"}:
                continue
            if _gate_class(gate) != "technical":
                continue
            item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
            buckets["technical"].append(
                {
                    "item": item
                    or {"id": item_id, "title": gate.get("item_title") or item_id},
                    "gate": gate,
                    "gates": item_gates,
                }
            )
            break
    return buckets


def _awaiting_buckets() -> dict[str, list[dict[str, Any]]]:
    """The one list every Inbox/Support surface and the nav counts read."""
    items = _call("GET", f"/api/items?status={AWAITING_STATUS}").get("items", [])
    gates = _call("GET", "/api/gates?active=1").get("gates", [])
    return _placement_buckets(items, gates)


# Each bucket is read through its own accessor: pages and the nav counts use
# these, and a test can empty one to prove the item appears nowhere else.
def _waiting_entries(buckets: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return list(buckets.get("waiting") or [])


def _handled_entries(buckets: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return list(buckets.get("handled") or [])


def _technical_entries(buckets: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return list(buckets.get("technical") or [])


def _repair_entries(buckets: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return list(buckets.get("repair") or [])


def _gate_entries(gates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "gate": gate,
            "card": _gate_card(gate),
            "retires_on_reject": bool(gate.get("reject_retires_item")),
        }
        for gate in gates
    ]


def _repair_rows(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for entry in entries:
        item = entry["item"]
        item_id = str(item.get("id") or "")
        rows.append(
            {
                "item": item,
                "card": cards.item_card(
                    item,
                    gates=[gate for gate in entry["gates"] if isinstance(gate, dict)],
                    totals=_item_totals(item_id),
                    refs=_item_resolver_refs(item),
                ),
            }
        )
    return rows


def _scheduler_badge_title(status: dict[str, Any]) -> str:
    scheduler = status.get("scheduler")
    if not isinstance(scheduler, dict):
        return ""
    change = scheduler.get("last_change")
    if not isinstance(change, dict):
        return ""
    action = str(change.get("action") or "")
    actor = str(change.get("actor") or "unknown")
    source = str(change.get("source") or "unknown")
    at = _scheduled_stamp(change.get("at"))
    reason = str(change.get("reason") or "")
    title = f"Last {action}: {actor} via {source} at {at} — reason: {reason}"
    client = change.get("client")
    client = client if isinstance(client, dict) else {}
    remote = str(client.get("remote_addr") or "")
    agent = str(client.get("user_agent") or "")
    user = str(client.get("user") or "")
    if remote or agent:
        title += f", client {remote} ({agent})"
    if user:
        title += f", user {user}"
    return title


# Reader-facing pages, grouped by what the reader is doing. base.html renders
# one <details> menu per group; the nav test derives the page roster from the
# URLconf, so a new page fails until it is placed in exactly one group.
NAV_MENUS: tuple[tuple[str, tuple[dict[str, Any], ...]], ...] = (
    (
        "Work",
        (
            {"page": "board", "label": "Work DAG", "url": "board"},
            {
                "page": "gates",
                "label": "Approval Inbox",
                "url": "board_gates",
                "count": "gate_count",
                "count_id": "gate-count",
                "live": True,
            },
            {
                "page": "discovery",
                "label": "Discovery",
                "url": "board_discovery",
                "count": "discovery_count",
                "count_id": "discovery-count",
                "count_title": "discovered candidates awaiting a decision",
            },
            {
                "page": "support",
                "label": "Technical Support",
                "url": "board_support",
                "count": "support_count",
                "count_id": "support-count",
            },
        ),
    ),
    (
        "Ship",
        (
            {"page": "shipped", "label": "Shipped", "url": "board_shipped"},
            {
                "page": "pull_requests",
                "label": "Pull Requests",
                "url": "board_pull_requests",
            },
            {"page": "lanes", "label": "Lanes and Arms", "url": "board_lanes"},
        ),
    ),
    (
        "Operate",
        (
            {"page": "fleet", "label": "WOPR Fleet", "url": "board_fleet"},
            {"page": "storage", "label": "Storage", "url": "board_storage"},
            {"page": "scheduled", "label": "Scheduled", "url": "board_scheduled"},
            {"page": "watch", "label": "Watch", "url": "board_watch"},
            {"page": "receipts", "label": "Receipts", "url": "board_receipts"},
        ),
    ),
    (
        "Spend",
        (
            {"page": "daily", "label": "Daily report", "url": "board_daily"},
            {"page": "roles", "label": "Model roles", "url": "board_roles"},
            {"page": "budget", "label": "Budget", "url": "board_budget"},
            {"page": "activity", "label": "Activity", "url": "board_activity"},
        ),
    ),
)


def _nav_menus(page: str, counts: dict[str, Any]) -> list[dict[str, Any]]:
    menus = []
    for label, links in NAV_MENUS:
        built = []
        for link in links:
            entry = dict(link)
            entry["active"] = link["page"] == page
            if "count" in link:
                entry["count_value"] = counts.get(link["count"], 0)
            built.append(entry)
        current = next((entry["label"] for entry in built if entry["active"]), "")
        menus.append(
            {"label": label, "links": built, "active": bool(current), "current": current}
        )
    return menus


def _board_page_snapshot() -> dict[str, Any] | None:
    """The daemon's tick-published status/spend, when this process hosts it."""
    try:
        return get_factory_api().board_page_cached()
    except Exception:  # noqa: BLE001 - a sidecar or bare router publishes none
        return None


def _base_context(
    request: HttpRequest, page: str, *, buckets: dict[str, list[dict[str, Any]]] | None = None
) -> dict[str, Any]:
    snapshot = _board_page_snapshot()
    if snapshot is not None:
        status = snapshot["status"]
    else:
        status = _call("GET", "/api/status")
    if buckets is None:
        buckets = _awaiting_buckets()
    discovery = [
        item
        for item in _call("GET", "/api/items?track=discovery").get("items", [])
        if item.get("stage") in HOLDING_STAGE_VALUES
    ]
    for item in discovery:
        item["source_url"] = _source_url(item)
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        review = spec.get("review_request")
        if isinstance(review, dict) and review.get("requested_at"):
            review["requested_display"] = _fmt_ts(review["requested_at"])
    if snapshot is not None and "spend" in snapshot:
        spend_band = snapshot["spend"]
    else:
        try:
            spend_band = _call("GET", "/api/spend")
        except BoardAPIError:
            # A daemon that predates the spend surface must not break every page.
            spend_band = None
    context = {
        "page": page,
        "status": status,
        "update_pending": status.get("update_pending") or None,
        "scheduler_paused": bool(status.get("scheduler_paused")),
        "scheduler_badge_title": _scheduler_badge_title(status),
        "gate_count": int(status.get("gate_count") or 0),
        "support_count": int(status.get("support_count") or 0),
        "discovery_items": discovery,
        "discovery_count": int(status.get("discovery_count") or 0),
        # Same daemon-side runner flag the discovery trigger uses; review_ready
        # lands with the review trigger and falls back so an older daemon still renders.
        "review_ready": bool(status.get("review_ready", status.get("discovery_ready", True))),
        "spend_band": spend_band,
        "spend_status_word": SPEND_STATUS_WORDS.get(
            str((spend_band or {}).get("status") or ""), ""
        ),
    }
    context["nav_menus"] = _nav_menus(page, context)
    return context


BOARD_LIVE_BASE_PAGES = frozenset({"board", "activity", "budget", "daily", "roles"})
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_LIVE_PAGE_BY_URL_NAME = {
    str(link["url"]): str(link["page"]) for _, links in NAV_MENUS for link in links
}
_LIVE_PAGE_BY_URL_NAME["board"] = "board"


def _live_context(request: HttpRequest, page: str) -> dict[str, Any]:
    """Base-chrome context for one live update: status and spend only.

    No page view runs here, so a ``/board/`` refresh never touches the DAG,
    lanes, discovery, or active-gate endpoints; the counts come from the one
    item scan inside ``get_status``.
    """
    try:
        status = _call("GET", "/api/status")
    except BoardAPIError:
        status = {}
    try:
        spend_band = _call("GET", "/api/spend")
    except BoardAPIError:
        spend_band = None
    context = {
        "page": page,
        "status": status,
        "update_pending": status.get("update_pending") or None,
        "scheduler_paused": bool(status.get("scheduler_paused")),
        "scheduler_badge_title": _scheduler_badge_title(status),
        "gate_count": int(status.get("gate_count") or 0),
        "discovery_count": int(status.get("discovery_count") or 0),
        "support_count": int(status.get("support_count") or 0),
        "spend_band": spend_band,
        "spend_status_word": SPEND_STATUS_WORDS.get(
            str((spend_band or {}).get("status") or ""), ""
        ),
        **board_build_context(request),
    }
    context["nav_menus"] = _nav_menus(page, context)
    return context


class _LiveFragmentParser(HTMLParser):
    """Collect the outerHTML of every id-bearing ``data-live`` element."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.fragments: dict[str, str] = {}
        self._id = ""
        self._depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        text = self.get_starttag_text() or ""
        if self._id:
            if tag not in _VOID_TAGS:
                self._depth += 1
            self._parts.append(text)
            return
        attributes = dict(attrs)
        if "data-live" in attributes and attributes.get("id"):
            self._id = str(attributes["id"])
            self._depth = 0
            self._parts = [text]

    def handle_startendtag(self, tag, attrs):
        text = self.get_starttag_text() or ""
        if self._id:
            self._parts.append(text)
            return
        attributes = dict(attrs)
        if "data-live" in attributes and attributes.get("id"):
            self.fragments[str(attributes["id"])] = text

    def handle_endtag(self, tag):
        if not self._id:
            return
        text = f"</{tag}>"
        if self._depth:
            self._depth -= 1
            self._parts.append(text)
            return
        self._parts.append(text)
        self.fragments[self._id] = "".join(self._parts)
        self._id = ""
        self._parts = []

    def handle_data(self, data):
        if self._id:
            self._parts.append(data)

    def handle_entityref(self, name):
        if self._id:
            self._parts.append(f"&{name};")

    def handle_charref(self, name):
        if self._id:
            self._parts.append(f"&#{name};")


def board_live(request):
    """JSON partial update for one board page; never a full-page render."""
    url = str(request.GET.get("url") or "")
    split = urlsplit(url)
    path = split.path
    if (
        split.scheme
        or split.netloc
        or not path.startswith("/board/")
        or path.startswith("/board/live/")
    ):
        return JsonResponse(
            {"error": "bad_request", "detail": "local board path required"}, status=400
        )
    try:
        match = resolve(path)
    except Resolver404:
        return JsonResponse(
            {"error": "bad_request", "detail": "unknown board page"}, status=400
        )
    page = _LIVE_PAGE_BY_URL_NAME.get(str(match.url_name or ""))
    if page is None:
        return JsonResponse(
            {"error": "bad_request", "detail": "unknown board page"}, status=400
        )
    if page in BOARD_LIVE_BASE_PAGES:
        response = render(request, "base.html", _live_context(request, page))
    else:
        # The page view must see the page it was asked for, not this JSON route:
        # a hidden ``next`` or a query filter has to match a fresh load exactly.
        inner = copy.copy(request)
        inner.path = path
        inner.path_info = path
        inner.META = {
            **request.META,
            "PATH_INFO": path,
            "QUERY_STRING": split.query,
        }
        inner.GET = QueryDict(split.query)
        response = match.func(inner, *match.args, **match.kwargs)
    if not isinstance(response, HttpResponse):
        return JsonResponse(
            {"error": "bad_request", "detail": "not a board page"}, status=400
        )
    parser = _LiveFragmentParser()
    parser.feed(response.content.decode(getattr(response, "charset", None) or "utf-8"))
    parser.close()
    return JsonResponse(
        {
            "page": url,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "fragments": parser.fragments,
        }
    )


def _form_error(form) -> str:
    return "; ".join(
        f"{field}: {', '.join(messages)}" for field, messages in form.errors.items()
    )


def _render(
    request: HttpRequest,
    template: str,
    page: str,
    *,
    status: int = 200,
    form=None,
    api_error: str = "",
    buckets: dict[str, list[dict[str, Any]]] | None = None,
    **extra: Any,
) -> HttpResponse:
    context = _base_context(request, page, buckets=buckets)
    context.update(extra)
    if form is not None:
        context["form"] = form
    if api_error:
        context["api_error"] = api_error
    return render(request, template, context, status=status)


def _next_target(request: HttpRequest, fallback: str) -> str:
    """The posted return path when it is a local board path; the fallback otherwise.

    Every redirect built from a request value goes through here, and Django's
    own guard rejects a target naming another host or scheme, so a crafted
    ``next`` cannot send the operator off-site.
    """
    target = request.POST.get("next", "")
    if target.startswith("/board/") and url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return target
    return fallback


# ---------------------------------------------------------------------------
# Read-only pages
# ---------------------------------------------------------------------------


def _gate_card(gate: dict[str, Any], gate_class: str | None = None) -> dict[str, Any]:
    """A gate card with the owning item's live allowance attached for its editor."""
    card_class = gate_class or _gate_class(gate)
    ident = str(gate.get("item_id") or "")
    item = None
    if ident:
        try:
            item = get_factory_api().db.get_item(ident)
        except Exception:  # noqa: BLE001 - the sidecar may not own a DB path
            item = None
        if item is not None:
            gate["allowed_h"] = estimates.item_budget(item)["allowed_h"]
            node_item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
            node_item["status"] = item.status.value
            gate["item"] = node_item
    _attach_resolver(gate, item)
    return cards.gate_card(gate, card_class)


def _resolver_refs(db: FactoryDB, case: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Short names for every item and gate a resolver case names, for its prose."""
    item_ids: list[str] = []
    gate_ids: list[str] = []
    for ident in case.get("affected") or []:
        if str(ident):
            item_ids.append(str(ident))
    if str(case.get("gate_id") or ""):
        gate_ids.append(str(case["gate_id"]))
    key_parts = str(case.get("key") or "").split(":")
    if key_parts and key_parts[0] == "tier3":
        if len(key_parts) > 1:
            item_ids.append(key_parts[1])
        if len(key_parts) > 2:
            gate_ids.append(key_parts[2])
    for entry in case.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("item_id") or ""):
            item_ids.append(str(entry["item_id"]))
        item_ids.extend(str(ident) for ident in entry.get("item_ids") or [] if str(ident))
        if str(entry.get("gate_id") or ""):
            gate_ids.append(str(entry["gate_id"]))
    refs: dict[str, dict[str, str]] = {"items": {}, "gates": {}}
    for ident in dict.fromkeys(item_ids):
        item = db.get_item(ident)
        if item is not None:
            refs["items"][ident] = cards._short(
                display_support_title(item.title), 140
            )
    for ident in dict.fromkeys(gate_ids):
        gate = db.get_gate(ident)
        if gate is not None:
            refs["gates"][ident] = cards._short(gate.summary, 140)
    return refs


def _resolver_transcript(db: FactoryDB, case_item_id: str) -> dict[str, str]:
    """The newest resolver or reviewer transcript, linked through the run log reader."""
    if not case_item_id:
        return {}
    runs = db.list_stage_runs(item_id=case_item_id)
    for prefix in ("omp-resolver_review-", "omp-resolver-"):
        matches = [
            run for run in runs if Path(str(run.log_path or "")).name.startswith(prefix)
        ]
        if matches:
            run = max(matches, key=lambda row: (str(row.started_at or ""), row.id))
            return {
                "key": "dialogue",
                "label": "Full dialogue",
                "text": f"support/{Path(str(run.log_path or '')).name}",
                "href": f"/api/runs/{run.id}/log",
            }
    return {}


def _attach_resolver(
    gate: dict[str, Any] | None, item: Any = None
) -> list[dict[str, str]]:
    """The resolver case's first-screen rows; attached to ``gate`` when there is one.

    A render-time projection: the case lives in the item's spec, so every gate
    already on disk shows its argument with no backfill, and a missing store
    never breaks a page.
    """
    try:
        db = get_factory_api().db
        case: dict[str, Any] = {}
        case_item_id = ""
        if item is not None:
            spec = getattr(item, "spec", None)
            if not isinstance(spec, dict):
                spec = item.get("spec") if isinstance(item, dict) else {}
            spec = spec if isinstance(spec, dict) else {}
            block = spec.get("resolver_case")
            case = block if isinstance(block, dict) else {}
            case_item_id = str(
                getattr(item, "id", "")
                or (item.get("id") if isinstance(item, dict) else "")
                or ""
            )
        if not case and isinstance(gate, dict):
            details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
            block = details.get("resolver_case")
            block_id = str(block.get("case_item_id") or "") if isinstance(block, dict) else ""
            if block_id:
                case_item_id = block_id
                row = db.get_item(block_id)
                if row is not None and isinstance(row.spec, dict):
                    found = row.spec.get("resolver_case")
                    case = found if isinstance(found, dict) else {}
        if not case:
            return []
        rows = cards.resolver_case_rows(case, _resolver_refs(db, case))
        transcript = _resolver_transcript(db, case_item_id)
        if transcript:
            rows.append(transcript)
        if isinstance(gate, dict):
            gate["resolver"] = rows
        return rows
    except Exception:  # noqa: BLE001 - a missing store must never break a page
        return []


def _item_resolver_refs(item: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Refs for an item card's resolver prose; an empty map keeps the raw ids."""
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    case = spec.get("resolver_case") if isinstance(spec.get("resolver_case"), dict) else {}
    if not case:
        return {}
    try:
        return _resolver_refs(get_factory_api().db, case)
    except Exception:  # noqa: BLE001 - a missing store must never break a card
        return {}


def _decorate_graph(graph: dict[str, Any]) -> dict[str, Any]:
    # Build fresh node dicts: the graph is the API's published snapshot and must
    # never be mutated after publication. Budget ceilings travel on the node.
    nodes: list[Any] = []
    for node in graph.get("nodes", []) or []:
        if not isinstance(node, dict):
            nodes.append(node)
            continue
        kind = str(node.get("kind") or "")
        if kind == "source":
            card = cards.source_card(node)
        elif kind == "drain":
            card = cards.drain_card(node)
        else:
            card = cards.graph_node_card(node)
        nodes.append({**node, "card": card})
    return {**graph, "nodes": nodes}


def _gated_block(exc: BoardAPIError) -> dict[str, Any] | None:
    """Humanize the API's structured refusal, naming the gate and its support task."""
    blocked = exc.body.get("blocked")
    if not isinstance(blocked, dict):
        return None
    gate_row = None
    support_row = None
    try:
        db = get_factory_api().db
        gate_row = db.get_gate(str(blocked.get("gate_id") or ""))
        support_id = str((blocked.get("support_item") or {}).get("id") or "")
        if support_id:
            support_row = db.get_item(support_id)
    except Exception:  # noqa: BLE001 - the sidecar may not own a DB path
        pass
    return cards.transition_block(
        blocked,
        gate=gate_row.to_dict() if gate_row is not None else None,
        support=support_row.to_dict() if support_row is not None else None,
    )


def _render_board(
    request: HttpRequest,
    *,
    status: int = 200,
    form=None,
    api_error: str = "",
    transition_block: dict[str, Any] | None = None,
    message: str = "",
) -> HttpResponse:
    return _render(
        request,
        "board.html",
        "board",
        status=status,
        form=form,
        api_error=api_error,
        transition_block=transition_block,
        message=message,
        lanes=_call("GET", "/api/lanes").get("lanes", []),
        graph=_decorate_graph(_call("GET", "/api/graph")),
    )


_CARD_HOLDER_PREFIXES = frozenset({"item", "build", "perf", "support"})


def _card_id_for(row: dict[str, Any]) -> str:
    """The work-card id behind a lease, reservation, or fence row, if any."""
    explicit = str(row.get("item_id") or row.get("holder_item_id") or "")
    if explicit:
        return explicit
    prefix, sep, rest = str(row.get("holder") or "").partition(":")
    return rest if sep and prefix in _CARD_HOLDER_PREFIXES else ""


def _attach_card(
    rows: list[dict[str, Any]], titles: dict[str, str]
) -> list[dict[str, Any]]:
    decorated = []
    for row in rows:
        card_id = _card_id_for(row)
        decorated.append(
            {
                **row,
                "card": (
                    {
                        "id": card_id,
                        "title": titles.get(card_id, ""),
                        "known": card_id in titles,
                    }
                    if card_id
                    else None
                ),
            }
        )
    return decorated


def _fleet_node_rows(fleet: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per inventory node, with a visible reason when it is taken."""
    held: dict[str, str] = {}
    for lease in fleet.get("leases") or []:
        if lease.get("released_at"):
            continue
        kind = "fenced" if lease.get("permanent") else "held"
        why = f"{kind} by {lease.get('id') or lease.get('holder') or 'lease'}"
        if lease.get("reason"):
            why += f": {lease['reason']}"
        for node_id in lease.get("node_ids") or []:
            held.setdefault(str(node_id), why)
    for reservation in fleet.get("reservations") or []:
        if reservation.get("released_at"):
            continue
        why = (
            f"reserved by {reservation.get('id') or reservation.get('holder') or 'reservation'}"
        )
        if reservation.get("reason"):
            why += f": {reservation['reason']}"
        for node_id in reservation.get("node_ids") or []:
            held.setdefault(str(node_id), why)
    rows = []
    for node in fleet.get("nodes") or []:
        node_id = str(node.get("node_id") or "")
        if not node_id:
            continue
        hints = []
        if node_id in held:
            hints.append(held[node_id])
        health = str(node.get("health") or "")
        if health not in {"", "healthy", "unknown"}:
            hints.append(f"health: {health}")
        if node.get("beegfs_ok") is False:
            hints.append("BeeGFS unavailable")
        label = f"{node_id} ({node.get('role') or 'node'})"
        if hints:
            label += " — " + "; ".join(hints)
        rows.append({"node_id": node_id, "label": label})
    return rows


def _fleet_node_choices() -> list[tuple[str, str]]:
    return [
        (row["node_id"], row["label"])
        for row in _fleet_node_rows(_call("GET", "/api/fleet"))
    ]


_GAP_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _gap_defaults(fence_id: str) -> dict[str, Any]:
    """A valid starting point: the next quarter-hour, one hour long."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo(forms.GAP_DEFAULT_TZ))
    start = now.replace(second=0, microsecond=0) + timedelta(minutes=15 - now.minute % 15)
    end = start + timedelta(minutes=60)
    return {
        "fence_lease_id": fence_id,
        "mode": "once",
        "start": start.strftime("%Y-%m-%dT%H:%M"),
        "end": end.strftime("%Y-%m-%dT%H:%M"),
        "days": [str(now.weekday())],
        "start_time": start.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "timezone": forms.GAP_DEFAULT_TZ,
        "first_date": now.date().isoformat(),
        "until": "",
        "reason": "",
    }


def _gap_form_state(form, *, submitted: bool) -> dict[str, Any]:
    """Template-friendly values and per-field errors for one fence's form."""
    data = form.data

    def get(name: str) -> str:
        return str(data.get(name) or "")

    getlist = getattr(data, "getlist", None)
    days = getlist("days") if getlist is not None else list(data.get("days") or [])
    start_time = get("start_time")
    end_time = get("end_time")
    mode = get("mode") or "once"
    selected_tz = (
        (get("timezone") or forms.GAP_DEFAULT_TZ)
        if mode == "weekly"
        else forms.GAP_DEFAULT_TZ
    )
    return {
        "mode": mode,
        "start": get("start"),
        "end": get("end"),
        "days": [str(day) for day in days],
        "start_time": start_time,
        "end_time": end_time,
        "timezone": selected_tz,
        "once_timezone": forms.GAP_DEFAULT_TZ,
        "first_date": get("first_date"),
        "until": get("until"),
        "reason": get("reason"),
        "ends_next_day": forms.gap_hhmm(start_time) is not None
        and forms.gap_hhmm(end_time) is not None
        and forms.gap_hhmm(end_time) <= forms.gap_hhmm(start_time),
        "preview": getattr(form, "preview_text", ""),
        "errors": (
            {field: [str(message) for message in messages] for field, messages in form.errors.items()}
            if submitted
            else {}
        ),
    }


def _gap_attach_forms(
    fences: list[dict[str, Any]], fleet: dict[str, Any], bound_form=None
) -> None:
    """Give every fence a form state: the submitted one when bound, else defaults."""
    used: list[str] = []
    for gap in fleet.get("gaps") or []:
        name = str(gap.get("timezone") or "").strip()
        if name and name not in used:
            used.append(name)
    bound_fence = str(bound_form.data.get("fence_lease_id") or "") if bound_form else ""
    for fence in fences:
        fence_id = str(fence["id"])
        if bound_form is not None and bound_fence == fence_id:
            state = _gap_form_state(bound_form, submitted=True)
        else:
            default_form = forms.GapForm(_gap_defaults(fence_id))
            default_form.is_valid()
            state = _gap_form_state(default_form, submitted=False)
        selected = state["timezone"]
        state["timezone_options"] = [
            selected,
            *[name for name in used if name != selected],
            *[
                name
                for name in forms.GAP_TZ_COMMON
                if name != selected and name not in used
            ],
        ]
        fence["form"] = state


def _gap_window(gap: dict[str, Any]) -> str:
    from datetime import datetime, timezone as _utc

    def stamp(value: Any) -> str:
        return datetime.fromtimestamp(float(value), _utc.utc).strftime("%Y-%m-%d %H:%M")

    return f"{stamp(gap['start_at'])}–{stamp(gap['end_at'])} UTC"


def _gap_recurrence(gap: dict[str, Any]) -> str:
    if not gap.get("weekdays"):
        return ""
    days = ",".join(_GAP_DAYS[day] for day in gap["weekdays"])
    text = f"{days} {gap.get('recur_start') or '?'}-{gap.get('recur_end') or '?'} {gap.get('timezone') or ''}".strip()
    if gap.get("recur_until"):
        text += f" until {_gap_window({'start_at': gap['recur_until'], 'end_at': gap['recur_until']})}"
    return text


def _gap_rows(fleet: dict[str, Any]) -> list[dict[str, Any]]:
    """Gaps joined to their fence, with display strings the template can print."""
    fences = {str(lease.get("id")): lease for lease in fleet.get("leases") or []}
    rows: list[dict[str, Any]] = []
    for gap in fleet.get("gaps") or []:
        fence = fences.get(str(gap.get("fence_lease_id"))) or {}
        rows.append(
            {
                **gap,
                "fence": gap.get("fence_lease_id"),
                "fence_nodes": ", ".join(fence.get("node_ids") or []),
                "window": _gap_window(gap),
                "recurrence": _gap_recurrence(gap),
                "state": "cancelled" if gap.get("cancelled_at") else gap.get("state") or "idle",
                "cancellable": not gap.get("cancelled_at"),
            }
        )
    return rows


def _gap_fences(fleet: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per live permanent fence, carrying its booked gaps' short state."""
    by_fence: dict[str, list[dict[str, Any]]] = {}
    for gap in fleet.get("gaps") or []:
        by_fence.setdefault(str(gap.get("fence_lease_id")), []).append(gap)
    fences = []
    for lease in fleet.get("leases") or []:
        if not lease.get("permanent") or lease.get("released_at"):
            continue
        booked = by_fence.get(str(lease.get("id")), [])
        fences.append(
            {
                "id": lease.get("id"),
                "node_ids": lease.get("node_ids") or [],
                "workload": lease.get("workload") or "",
                "recipe": (lease.get("workload_spec") or {}).get("recipe", ""),
                "recipe_status": lease.get("recipe_status"),
                "pending_cutover": lease.get("pending_cutover") or {},
                "removal_needs_confirmation": bool(
                    lease.get("removal_needs_confirmation")
                ),
                "bookings": [
                    {
                        "window": _gap_window(gap),
                        "state": "cancelled"
                        if gap.get("cancelled_at")
                        else gap.get("state") or "idle",
                    }
                    for gap in booked
                ],
            }
        )
    return fences


def _render_fleet(
    request: HttpRequest,
    *,
    status: int = 200,
    form=None,
    api_error: str = "",
    gap_form=None,
    message: str = "",
) -> HttpResponse:
    fleet = _call("GET", "/api/fleet")
    titles = _item_titles(
        (
            card_id
            for key in ("leases", "reservations")
            for row in fleet.get(key) or []
            if (card_id := _card_id_for(row))
        ),
        include_dismissed=True,
    )
    for key in ("leases", "reservations"):
        fleet[key] = _attach_card(fleet.get(key) or [], titles)
    submitted = set(request.POST.getlist("node_ids")) if request.method == "POST" else set()
    node_rows = _fleet_node_rows(fleet)
    for row in node_rows:
        row["checked"] = row["node_id"] in submitted
    gap_fences = _gap_fences(fleet)
    _gap_attach_forms(gap_fences, fleet, gap_form)
    gap_rows = _gap_rows(fleet)
    # The menu is sparkrun's own catalog, read through the daemon's API; a
    # catalog that cannot answer leaves the form disabled rather than guessing.
    recipe_menu: list[dict[str, Any]] = []
    catalog_error = ""
    try:
        recipe_menu = _call("GET", "/api/recipes").get("recipes") or []
    except BoardAPIError as exc:
        catalog_error = exc.detail
    return _render(
        request,
        "fleet.html",
        "fleet",
        status=status,
        form=form,
        api_error=api_error,
        fleet=fleet,
        fleet_node_rows=node_rows,
        gap_fences=gap_fences,
        gap_rows=gap_rows,
        message=message,
        recipe_menu=recipe_menu,
        catalog_error=catalog_error,
        cutover_gate_text=CUTOVER_GATE_TEXT,
    )


def board(request):
    return _render_board(request)


def activity_page(request):
    return _render(request, "activity.html", "activity")


def _logs_daemon_call(path: str, *, body: dict[str, Any] | None = None, timeout: float = 3.0) -> Any:
    base = str(getattr(settings, "LOGS_DAEMON_URL", "") or "").rstrip("/")
    if not base:
        raise BoardAPIError(503, "log_daemon_offline")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - surface a clear offline state
        raise BoardAPIError(503, f"log_daemon_offline: {exc}") from exc


def logs_channel(request):
    if request.method != "POST":
        return JsonResponse({"error": "method_not_allowed"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except ValueError:
        return JsonResponse({"error": "bad_request", "detail": "JSON object required"}, status=400)
    run_id = str(body.get("run_id") or "").strip()
    if not run_id:
        return JsonResponse({"error": "bad_request", "detail": "run_id is required"}, status=400)
    api = get_factory_api()
    meta: dict[str, Any] = {}
    for lease in api.db.list_active_leases():
        if str(lease.launch_meta.get("run_id") or "") == run_id:
            meta = dict(lease.launch_meta)
            break
    if not meta:
        return JsonResponse(
            {"error": "not_launched", "detail": "no active lease launch metadata for this run"},
            status=409,
        )
    payload: dict[str, Any] = {
        "run_id": run_id,
        "remote_stage_dir": str(meta.get("remote_stage_dir") or ""),
        "node_ids": list(meta.get("node_ids") or []),
    }
    job_id = str(meta.get("sparkrun_task_id") or "").strip()
    if job_id:
        payload["job_id"] = job_id
    if body.get("persist_path"):
        payload["persist_path"] = str(body["persist_path"])
    try:
        data = _logs_daemon_call("/channels", body=payload)
    except BoardAPIError as exc:
        return JsonResponse({"error": "log_daemon_offline", "detail": exc.detail}, status=exc.status)
    response = JsonResponse(data)
    response["Cache-Control"] = "no-store"
    return response


def logs_health(request):
    try:
        data = _logs_daemon_call("/healthz", timeout=1.5)
    except BoardAPIError as exc:
        return JsonResponse({"ok": False, "detail": exc.detail}, status=503)
    return JsonResponse(data)


def _autonomy_panel() -> dict[str, Any]:
    """The autonomy switches, rendered from ``autonomy.overview`` and nothing else.

    Nothing here goes through the HTTP API: the daemon hosts this view in the
    scheduler's own process, and a standalone sidecar has no policy to show.
    """
    try:
        api = services.get_api()
    except RuntimeError:  # standalone sidecar: no scheduler, no policy store
        api = None
    scheduler = api.scheduler if api is not None else None
    view = scheduler.autonomy_overview() if scheduler is not None else None
    if not isinstance(view, dict) or not view.get("available"):
        return {
            "available": False,
            "file_error": "",
            "ignored_keys": [],
            "bypasses_today": 0,
            "rows": [],
            "class_groups": [],
        }
    rows = [row for row in view.get("rows") or [] if row.get("kind") != "class"]
    class_groups = []
    for risk, risk_label in RISK_LEVELS:
        group_rows = [
            row
            for row in view.get("rows") or []
            if row.get("kind") == "class" and row.get("risk") == risk
        ]
        if group_rows:
            class_groups.append({"risk": risk, "label": risk_label, "rows": group_rows})
    return {
        "available": True,
        "file_error": str(view.get("file_error") or ""),
        "ignored_keys": list(view.get("ignored_keys") or []),
        "bypasses_today": int(view.get("bypasses_today") or 0),
        "rows": rows,
        "class_groups": class_groups,
    }


def _inbox_pointers(buckets: dict[str, list[dict[str, Any]]]) -> list[dict[str, str]]:
    """Sentences that send the operator to awaiting work filed on another page.

    Counts come from the same buckets the sections and the tab counts read, so a
    pointer can never double-count an item the Inbox already shows.
    """
    pointers: list[dict[str, str]] = []
    technical = _technical_entries(buckets)
    if technical:
        count = len(technical)
        noun = "item" if count == 1 else "items"
        pointers.append(
            {
                "text": f"{count} {noun} factory-handled on Technical Support",
                "href": "/board/support/",
            }
        )
    repair = _repair_entries(buckets)
    if repair:
        count = len(repair)
        noun = "item's" if count == 1 else "items'"
        state = "state" if count == 1 else "states"
        verb = "needs" if count == 1 else "need"
        pointers.append(
            {
                "text": f"{count} {noun} {state} {verb} repair",
                "href": "#repair-heading",
            }
        )
    return pointers


def _recent_auto_approved(limit: int = 20) -> list[dict[str, Any]]:
    """The last bypasses the policy wrote; the audit block never fails the page."""
    try:
        events = get_factory_api().db.list_recent_events(
            limit=limit, event_type=GATE_BYPASS_EVENT
        )
    except Exception:  # noqa: BLE001 - a missing store shows the empty state
        return []
    rows = []
    for event in reversed(events):
        payload = event.payload if isinstance(event.payload, dict) else {}
        gate_type = str(payload.get("gate_type") or "")
        cls = str(payload.get("class") or "")
        decision = str(payload.get("decision") or "approved")
        recommendation = str(payload.get("recommendation") or "")
        if recommendation:
            decision = f"{decision} ({recommendation})"
        rows.append(
            {
                "at": _fmt_ts(event.ts),
                "class_label": DECISION_CLASSES.get(cls, {}).get("label") or cls or "-",
                "gate_label": GATE_TYPE_ROWS.get(gate_type, {}).get("label")
                or gate_type
                or "-",
                "item_id": event.entity_id,
                "decision": decision,
            }
        )
    return rows


def _gates_context(
    buckets: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    if buckets is None:
        buckets = _awaiting_buckets()
    owner_gates = [entry["gate"] for entry in _waiting_entries(buckets)]
    handled_gates = [entry["gate"] for entry in _handled_entries(buckets)]
    repair_items = _repair_rows(_repair_entries(buckets))
    summary = (
        f"{len(owner_gates)} decision(s) waiting for you · "
        f"{len(handled_gates)} being handled by the factory · "
        f"{len(repair_items)} need a state repair"
    )
    return {
        "owner_gates": _gate_entries(owner_gates),
        "handled_gates": _gate_entries(handled_gates),
        "repair_items": repair_items,
        "inbox_pointers": _inbox_pointers(buckets),
        "gate_summary": summary,
        "autonomy_panel": _autonomy_panel(),
        "auto_approved": _recent_auto_approved(),
    }


def _render_gates(
    request: HttpRequest,
    *,
    status: int = 200,
    form=None,
    api_error: str = "",
    autonomy_error: str = "",
) -> HttpResponse:
    buckets = _awaiting_buckets()
    return _render(
        request,
        "gates.html",
        "gates",
        status=status,
        form=form,
        api_error=api_error,
        autonomy_error=autonomy_error,
        buckets=buckets,
        **_gates_context(buckets),
    )


def gates_page(request):
    return _render_gates(request)


SPEND_STATUS_WORDS = {
    "unconfigured": "no budget set",
    "within": "within budget",
    "warn": "near the budget",
    "pause": "over budget — spend approvals paused",
    "stop": "over budget — new work stopped",
}


def _budget_source_label(source: str) -> str:
    if source.startswith("step:"):
        return f"the {rolepage.step_label(source[5:])} step row"
    if source.startswith("stream:"):
        return f"the {source[7:]} stream row"
    if source == "factory":
        return "the factory row"
    if source == "default":
        return "the shipped default"
    if source == "watch":
        return "the watch row"
    if source == "budget":
        return "the budget document"
    return source or "no level"


def _budget_note(section: str, row: dict[str, str]) -> str:
    """One plain sentence for a row that inherits its effective value."""
    if section == "per-stream" and not row["value"]:
        return (
            f"No stream override: every card of this stream inherits "
            f"{row['effective']} from {_budget_source_label(row['source'])}."
        )
    if section == "per-step" and not row["source"].startswith("step:"):
        return (
            f"This step inherits {row['effective']} from "
            f"{_budget_source_label(row['source'])}."
        )
    return ""


def _budget_sections(report: dict[str, Any]) -> list[dict[str, Any]]:
    sections = budgetpage.rows(report)
    for section in sections:
        for row in section["rows"]:
            # A row model that already carries a note (a time row's cost
            # equivalent) keeps it; the inheritance sentence only fills blanks.
            row["note"] = row.get("note") or _budget_note(section["key"], row)
    return sections


def _budget_context(
    report: dict[str, Any] | None = None, *, error: str = "", range_name: str = "day"
) -> dict[str, Any]:
    if report is None:
        report = _call("GET", "/api/budget")
    spend_report = _call("GET", "/api/spend")
    observed = spend_report.get("attribution") or {}
    scope_choices = (
        [f"track:{name}" for name in ("production", "support")]
        + [f"class:{name}" for name in DECISION_CLASSES]
        + [f"model:{name}" for name in (observed.get("models") or {})]
        + [f"provider:{name}" for name in (observed.get("providers") or {})]
    )
    if range_name not in HISTORY_RANGES:
        range_name = "day"
    try:
        history = _call("GET", f"/api/spend/history?range={range_name}")
    except BoardAPIError:
        history = None
    points = (history or {}).get("points") or []
    return {
        "budget_report": report,
        "budget_sections": _budget_sections(report),
        "budget_file_error": report.get("file_error"),
        "spend": spend_report,
        "spend_status_word": SPEND_STATUS_WORDS.get(
            str(spend_report.get("status") or ""),
            str(spend_report.get("status") or ""),
        ),
        "scope_choices": scope_choices,
        "autonomy_panel": _autonomy_panel(),
        "history": history,
        "history_graph": history_plot(points) if history else None,
        "history_range": range_name,
        "history_ranges": [
            {"name": name, "label": spec["label"], "on": name == range_name}
            for name, spec in HISTORY_RANGES.items()
        ],
        "history_empty": bool(history)
        and not any(float(point.get("spend_usd") or 0.0) for point in points),
        "budget_error": error,
    }


def _budget_notice(status: dict[str, Any]) -> dict[str, Any]:
    if status.get("budgets_configured"):
        return {"show": False, "text": ""}
    return {
        "show": True,
        "text": (
            "Steps run on the factory's shipped ceilings — finite, not unlimited. "
            "Set your own per-step money and wall clock on the Budget page; "
            "the live budget document is the one source."
        ),
    }


def _see_other(name: str) -> HttpResponse:
    """303 after a POST, so the browser re-fetches the page it just wrote."""
    response = redirect(name)
    response.status_code = 303
    return response


def _roles_context(
    *, api_error: str = "", submitted: dict[str, str] | None = None
) -> dict[str, Any]:
    roles_report = _call("GET", "/api/roles")
    sections = rolepage.sections(roles_report)
    options = rolepage.options(roles_report)
    if submitted:
        known = {option["value"] for option in options}
        for section in sections:
            for row in section["rows"]:
                if row["field"] not in submitted:
                    continue
                row["value"] = submitted[row["field"]] or rolepage.INHERIT
                if row["value"] not in known:
                    row["error"] = "not a listed slot; pick one or inherit"
                    options.append(
                        {"value": row["value"], "label": f"{row['value']} — entered"}
                    )
                    known.add(row["value"])
    catalog = roles_report.get("catalog") or {}
    settings = rolepage.settings_row(roles_report)
    if submitted and "conversation_max_bytes" in submitted:
        settings["value"] = str(submitted["conversation_max_bytes"] or settings["value"])
    context = {
        "roles_report": roles_report,
        "sections": sections,
        "options": options,
        "settings": settings,
        "file_error": roles_report.get("file_error"),
        "catalog_error": catalog.get("error"),
        "catalog_checked_at": str(catalog.get("fetched_at") or ""),
        "budget_notice": _budget_notice(_call("GET", "/api/status")),
    }
    if api_error:
        context["api_error"] = api_error
    return context


def roles_page(request):
    return _render(request, "roles.html", "roles", **_roles_context())


def roles_save(request):
    if request.method != "POST":
        return _see_other("board_roles")
    fields = {
        key[5:]: value for key, value in request.POST.items() if key.startswith("role.")
    }
    try:
        document = rolepage.document(fields)
        _call("PUT", "/api/roles", {"roles": document, "actor": "operator"})
    except (BoardAPIError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, BoardAPIError) else str(exc)
        return _render(
            request,
            "roles.html",
            "roles",
            status=400,
            **_roles_context(api_error=detail, submitted=fields),
        )
    return _see_other("board_roles")


def roles_refresh(request):
    if request.method != "POST":
        return _see_other("board_roles")
    try:
        _call("POST", "/api/roles/refresh", {"actor": "operator"})
    except BoardAPIError:
        pass
    return _see_other("board_roles")


def budget_page(request):
    range_name = str(request.GET.get("range") or "day")
    return _render(
        request, "budget.html", "budget", **_budget_context(range_name=range_name)
    )


def storage_page(request):
    """The pool cap, its ledger and the warden's per-node findings."""
    try:
        report = _call("GET", "/api/storage")
    except BoardAPIError as exc:
        return _render(
            request, "storage.html", "storage", status=exc.status, api_error=exc.detail
        )

    def gb(value: Any) -> str:
        try:
            return f"{float(value) / 1e9:.1f}"
        except (TypeError, ValueError):
            return ""

    for node in report.get("nodes") or []:
        node["free_gb"] = gb(node.get("free_bytes"))
        node["floor_gb"] = gb(node.get("floor_bytes"))
    for entry in report.get("ledger") or []:
        entry["gb"] = gb(entry.get("bytes"))
    for finding in report.get("findings") or []:
        finding["evidence_json"] = json.dumps(
            finding.get("evidence") or {}, sort_keys=True
        )[:400]
    report["used_gb"] = gb(report.get("measured_used") or report.get("last_measured"))
    report["target_gb"] = gb(report.get("target_bytes"))
    report["cap_gb"] = gb(report.get("cap_bytes"))
    report["unpaired_gb"] = gb((report.get("unpaired") or {}).get("bytes"))
    return _render(request, "storage.html", "storage", report=report)


def daily_page(request):
    """One UTC day of factory work; a bad or future date is a 400, not a guess."""
    try:
        day = daily.parse_day(request.GET.get("date"))
    except ValueError as exc:
        return _render(request, "daily.html", "daily", status=400, api_error=str(exc))
    try:
        report = _call("GET", f"/api/report/daily?date={day.isoformat()}")
    except BoardAPIError as exc:
        return _render(request, "daily.html", "daily", status=exc.status, api_error=exc.detail)
    return _render(request, "daily.html", "daily", report=report)


def _budget_fields(request: HttpRequest, report: dict[str, Any]) -> dict[str, Any]:
    """Submitted row values, completed from the stored rows.

    ``budgetpage.document`` replaces ``levels.stream`` wholesale, so a form that
    omitted a row would clear it; every row is rendered and this fills any
    missing one from the live document.
    """
    fields = {
        key[len("budget."):]: value
        for key, value in request.POST.items()
        if key.startswith("budget.")
    }
    for section in budgetpage.rows(report):
        for row in section["rows"]:
            if row["field"]:
                fields.setdefault(row["field"], row["value"])
    for scope, amount in zip(
        request.POST.getlist("limit_scope"), request.POST.getlist("limit_usd")
    ):
        name = str(scope or "").strip()
        if name:
            fields[f"limit.{name}"] = amount
    return fields


def budget_update(request):
    """Persist the operator's budget rows through the one document write route."""
    if request.method != "POST":
        return redirect("board_budget")
    try:
        report = _call("GET", "/api/budget")
        document = budgetpage.document(_budget_fields(request, report))
        _call("PUT", "/api/budget", {**document, "actor": "operator"})
    except (BoardAPIError, ValueError) as exc:
        detail = exc.detail if isinstance(exc, BoardAPIError) else str(exc)
        return _render(
            request, "budget.html", "budget", status=400, **_budget_context(error=detail)
        )
    return _see_other("board_budget")


SUPPORT_FORMS = {
    "clarify": forms.SupportClarifyForm,
    "cancel": forms.SupportCancelForm,
    "escalate": forms.SupportEscalateForm,
}


def _support_entries(
    buckets: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Every support-track item, plus any technical gate that has no support task."""
    items = _call("GET", "/api/items?track=support").get("items", [])
    gates = _call("GET", "/api/gates?active=1").get("gates", [])
    by_support: dict[str, dict[str, Any]] = {}
    by_item: dict[str, list[dict[str, Any]]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for gate in gates:
        if not isinstance(gate, dict):
            continue
        gate_id = str(gate.get("id") or "")
        by_id[gate_id] = gate
        item_id = str(gate.get("item_id") or "")
        if item_id:
            by_item.setdefault(item_id, []).append(gate)
        support_id = str(gate.get("support_item_id") or "")
        if support_id:
            by_support[support_id] = gate
    entries: list[dict[str, Any]] = []
    used: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "")
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        delegation = spec.get("delegation") if isinstance(spec.get("delegation"), dict) else {}
        delegated_gate = by_support.get(item_id)
        source_gate = by_id.get(str(delegation.get("source_gate_id") or ""))
        # A gate opened on the support item itself is keyed by the gate's
        # item_id, not by support_item_id. Dedupe and prefer the owner gate
        # the operator can actually answer.
        candidates: list[dict[str, Any]] = []
        for candidate in (delegated_gate, source_gate, *by_item.get(item_id, [])):
            if candidate is None:
                continue
            # Owner decisions live on the Inbox; a support card must not carry
            # the parent item's awaiting decision as well.
            if _gate_class(candidate) == "owner":
                continue
            if all(str(candidate.get("id") or "") != str(seen.get("id") or "") for seen in candidates):
                candidates.append(candidate)
        gate = next(
            (c for c in candidates if cards.actionable_owner_gate(c)), None
        )
        if (
            gate is None
            and delegated_gate is not None
            and _gate_class(delegated_gate) != "owner"
        ):
            gate = delegated_gate
        if gate is None and source_gate is not None:
            gate = source_gate
        if gate is None and candidates:
            gate = candidates[0]
        bucket = cards.support_bucket(item, gate, candidates)
        if bucket == "retired":
            # Finished support work lives on the Shipped page, not here.
            continue
        if gate is not None:
            used.add(str(gate.get("id") or ""))
        totals = _item_totals(item_id)
        item = {
            **item,
            **{
                key: totals[key]
                for key in (
                    "recorded_h",
                    "recorded_usd",
                    "budget_usd",
                    "allowed_h",
                    "remaining_budget_usd",
                )
                if totals.get(key) is not None
            },
        }
        entries.append(
            {
                "item": item,
                "gate": gate,
                "bucket": bucket,
                "card": cards.support_item_card(
                    item,
                    gate=gate,
                    gates=candidates,
                    resolver=_attach_resolver(gate, item),
                ),
            }
        )
    for entry in _technical_entries(
        _awaiting_buckets() if buckets is None else buckets
    ):
        gate = entry.get("gate")
        if not isinstance(gate, dict):
            continue
        gate_id = str(gate.get("id") or "")
        if gate_id in used:
            continue
        used.add(gate_id)
        tier3 = cards.is_tier3_escalation(gate)
        state = _gate_state(gate)
        bucket = (
            "technical-escalations"
            if tier3
            else "awaiting-owner"
            if state == "escalated"
            else "blocked"
            if state == "blocked"
            else "waiting-on-agent"
        )
        entries.append(
            {
                "item": None,
                "gate": gate,
                "bucket": bucket,
                "card": _gate_card(gate, "technical"),
            }
        )
    order = {name: index for index, name in enumerate(cards.SUPPORT_BUCKETS)}
    entries.sort(
        key=lambda entry: (
            order.get(str(entry["bucket"]), 99),
            str((entry["item"] or {}).get("created_at") or ""),
            str((entry["item"] or {}).get("id") or (entry["gate"] or {}).get("id") or ""),
        )
    )
    return entries


def _render_support(request, *, status: int = 200, form=None, api_error: str = ""):
    buckets = _awaiting_buckets()
    entries = _support_entries(buckets)
    groups = []
    for bucket in cards.SUPPORT_BUCKETS:
        rows = [entry for entry in entries if entry["bucket"] == bucket]
        if rows:
            groups.append(
                {"label": cards.SUPPORT_BUCKET_LABELS[bucket], "entries": rows}
            )
    counts = [
        (cards.SUPPORT_BUCKET_LABELS[bucket].lower(), sum(1 for e in entries if e["bucket"] == bucket))
        for bucket in cards.SUPPORT_BUCKETS
    ]
    counts = [f"{count} {label}" for label, count in counts if count]
    summary = f"{len(entries)} support item(s): " + ", ".join(counts)
    return _render(
        request,
        "technical.html",
        "support",
        status=status,
        form=form,
        api_error=api_error,
        buckets=buckets,
        support_groups=groups,
        support_summary=summary,
    )


def technical_page(request):
    return _render_support(request)


def support_item_action(request, item_id: str, action: str):
    if request.method != "POST":
        return redirect("board_support")
    body: dict[str, Any] = {"actor": "operator"}
    form = None
    if action == "retry":
        body["reason"] = "operator asked for a retry"
    elif action == "cancel":
        form = forms.SupportCancelForm(request.POST)
        if not form.is_valid():
            return _render_support(
                request, status=400, form=form, api_error=_form_error(form)
            )
        body["reason"] = form.cleaned_data["reason"]
    else:
        return redirect("board_support")
    try:
        _call("POST", f"/api/items/{quote(item_id)}/{action}", body)
    except BoardAPIError as exc:
        return _render_support(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_support"))


def support_action(request, gate_id: str, action: str):
    if request.method != "POST":
        return redirect("board_support")
    body: dict[str, Any] = {"actor": "operator"}
    form = None
    if action == "retry":
        body["reason"] = "operator asked for a retry"
    elif action in SUPPORT_FORMS:
        form = SUPPORT_FORMS[action](request.POST)
        if not form.is_valid():
            return _render_support(
                request, status=400, form=form, api_error=_form_error(form)
            )
        body.update(dict(form.cleaned_data))
    else:
        return redirect("board_support")
    try:
        _call("POST", f"/api/gates/{quote(gate_id)}/support/{action}", body)
    except BoardAPIError as exc:
        return _render_support(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_support"))


_FENCE_MESSAGES = {
    "edited": "Fence workload saved; the hold is unchanged.",
}


def fleet_page(request):
    message = _FENCE_MESSAGES.get(str(request.GET.get("fence_msg") or ""), "")
    return _render_fleet(request, message=message)


def shipped_page(request):
    items = _call("GET", "/api/shipped").get("items", [])
    for item in items:
        spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
        # Prefer the cached GitHub merge time; shipped_at is the inclusion
        # transition, which fires when the PR is opened, not when it merges.
        item["shipped_effective"] = str(spec.get("pr_merged_at") or item.get("shipped_at") or "")
        item["shipped_source"] = "PR merge" if spec.get("pr_merged_at") else "inclusion"
        item["shipped_display"] = _fmt_ts(item["shipped_effective"])
    items.sort(key=lambda item: item.get("shipped_effective") or "", reverse=True)
    support_items = _call("GET", "/api/items?track=support").get("items", [])
    completed_support = [
        item
        for item in support_items
        if isinstance(item, dict) and cards.support_bucket(item) == "retired"
    ]
    completed_support.sort(
        key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
        reverse=True,
    )
    return _render(
        request,
        "shipped.html",
        "shipped",
        items=items,
        shipped_cards=[
            cards.shipped_card(item, totals=_item_totals(str(item.get("id") or "")))
            for item in items
        ],
        completed_support_cards=[
            cards.completed_support_card(item) for item in completed_support
        ],
    )


_SOURCE_MESSAGES = {
    "added": "Source added; the next sweep will mine it.",
    "removed": "Source removed.",
}

_REVIEW_MESSAGES = {
    "requested": "Review requested; the card updates when the agent finishes.",
}


def _render_discovery(
    request,
    *,
    status: int = 200,
    form=None,
    api_error: str = "",
    source_error: str = "",
    source_message: str = "",
    review_message: str = "",
    source_kind: str = "url",
    source_value: str = "",
):
    try:
        payload = _call("GET", "/api/discovery/sources")
    except BoardAPIError as exc:
        payload = {"sources": [], "file_error": str(exc.detail)}
    sources = [
        {**source, "added_display": _fmt_ts(source.get("added_at"))}
        for source in payload.get("sources", [])
        if isinstance(source, dict)
    ]
    try:
        track = _discovery_track_view(_call("GET", "/api/discovery/track"))
    except BoardAPIError as exc:
        track = {
            "stages": [],
            "file": "",
            "file_error": str(exc.detail),
            "screened_out": 0,
            "refused": [],
        }
    return _render(
        request,
        "discovery.html",
        "discovery",
        status=status,
        form=form,
        api_error=api_error,
        track=track,
        discovery_sources=sources,
        source_cap=discovery_sources.MAX_SOURCES,
        source_file_error=str(payload.get("file_error") or ""),
        source_error=source_error,
        source_message=source_message,
        review_message=review_message,
        source_kind=source_kind if source_kind in discovery_sources.KINDS else "url",
        source_value=source_value,
    )


_TRACK_LABELS = {
    "scout": "Scout · discovery sweep",
    "intake_new": "Intake · new candidates",
    "intake_repin": "Intake · re-pins",
}


def _discovery_track_view(payload: dict[str, Any]) -> dict[str, Any]:
    """The three stage cards: cadence, last pass, depth, and the refusal log."""
    stages = []
    for stage in payload.get("stages") or []:
        outcome = str(stage.get("last_outcome") or "")
        word, tone = OUTCOME_WORDS.get(
            outcome, (outcome.replace("_", " ").title() or "Not run yet", "")
        )
        if stage.get("driver") == "scheduled":
            cadence = (
                f"daily at {stage.get('at_hour')} local"
                if stage.get("at_hour")
                else _scheduled_cadence(stage.get("interval_s") or 0)
            )
            next_run = _scheduled_next_run(float(stage.get("next_run_at") or 0))
        else:
            every = float(stage.get("min_interval_s") or 0)
            cadence = (
                "every scheduler tick"
                if every <= 0
                else _scheduled_cadence(int(every))
            )
            next_run = "on the next due tick"
        stages.append(
            {
                **stage,
                "label": _TRACK_LABELS.get(str(stage.get("stage")), stage.get("stage")),
                "cadence": cadence,
                "next_run": next_run,
                "last_run": _scheduled_stamp(
                    stage.get("last_finished_at") or stage.get("last_started_at")
                ),
                "outcome_word": word,
                "outcome_tone": tone,
                "detail": str(stage.get("last_detail") or ""),
                "kinds": list(stage.get("kinds") or []),
            }
        )
    refused = [
        {**row, "at_display": _fmt_ts(row.get("at"))}
        for row in payload.get("refused") or []
        if isinstance(row, dict)
    ]
    return {
        "stages": stages,
        "file": str(payload.get("file") or ""),
        "file_error": str(payload.get("file_error") or ""),
        "screened_out": int(payload.get("screened_out") or 0),
        "refused": refused,
    }


def discovery_track_update(request):
    """Save one intake stage's policy through the one API the three surfaces share."""
    if request.method != "POST":
        return redirect("board_discovery")
    form = forms.DiscoveryTrackForm(request.POST)
    if not form.is_valid():
        return _render_discovery(request, status=400, api_error=_form_error(form))
    body = {
        "actor": "web-ui",
        "stage": form.cleaned_data["stage"],
        "policy": form.policy(),
    }
    try:
        _call("PUT", "/api/discovery/track", body)
    except BoardAPIError as exc:
        return _render_discovery(request, status=exc.status, api_error=exc.detail)
    return redirect("board_discovery")


def discovery_page(request):
    message = _SOURCE_MESSAGES.get(str(request.GET.get("source_msg") or ""), "")
    review_message = _REVIEW_MESSAGES.get(str(request.GET.get("review_msg") or ""), "")
    return _render_discovery(request, source_message=message, review_message=review_message)


def _request_discovery_review(request, item_id: str):
    """One operator click: hand this card's review to the daemon's review trigger."""
    form = forms.DiscoveryReviewForm(request.POST)
    if not form.is_valid():
        return _render_discovery(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call("POST", f"/api/items/{quote(item_id)}/review", {"context": form.cleaned_data["context"]})
    except BoardAPIError as exc:
        # Re-render Discovery so the nav count and page stay put; the refusal is
        # the page-level alert, not a page of its own.
        return _render_discovery(request, api_error=exc.detail)
    target = _next_target(request, "board_discovery")
    separator = "&" if "?" in target else "?"
    return redirect(f"{target}{separator}review_msg=requested")


def discovery_source_add(request):
    if request.method != "POST":
        return redirect("board_discovery")
    kind = str(request.POST.get("kind") or "").strip()
    value = str(request.POST.get("value") or "").strip()
    try:
        _call(
            "POST",
            "/api/discovery/sources",
            {"kind": kind, "value": value, "actor": "operator"},
        )
    except BoardAPIError as exc:
        return _render_discovery(
            request,
            status=400,
            source_error=str(exc.detail),
            source_kind=kind,
            source_value=value,
        )
    return redirect("/board/discovery/?source_msg=added")


def discovery_source_remove(request, source_id: str):
    if request.method != "POST":
        return redirect("board_discovery")
    try:
        _call(
            "DELETE",
            "/api/discovery/sources",
            {"id": source_id, "actor": "operator"},
        )
    except BoardAPIError as exc:
        return _render_discovery(request, status=400, source_error=str(exc.detail))
    return redirect("/board/discovery/?source_msg=removed")


def receipts_page(request):
    return _render_receipts(request)


def pull_requests_page(request):
    return _render_pull_requests(request)


def _item_titles(
    ids: Iterable[str], *, include_dismissed: bool = False
) -> dict[str, str]:
    """Titles for exactly the cards a page renders, never the whole queue."""
    wanted = sorted({str(item_id) for item_id in ids if item_id})
    if not wanted:
        return {}
    path = "/api/item-titles?" + ("dismissed=1&" if include_dismissed else "")
    path += "ids=" + quote(",".join(wanted), safe=",")
    return {
        str(item_id): str(title or "")
        for item_id, title in _call("GET", path).get("titles", {}).items()
    }


def _checked_ago(value: str) -> str:
    if not value:
        return "last check time unknown"
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return "last check time unknown"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    minutes = int((datetime.now(timezone.utc) - moment).total_seconds() // 60)
    if minutes < 1:
        return "checked just now"
    if minutes < 120:
        return f"checked {minutes} min ago"
    return f"checked {minutes // 60} h ago"


def _render_receipts(request, *, status: int = 200, api_error: str = ""):
    include_drained = request.GET.get("include_drained", "0") in {"1", "true", "yes"}
    query = "/api/receipts?include_drained=" + ("1" if include_drained else "0")
    payload = _call("GET", query)
    receipts = payload.get("receipts", [])
    counts = {"measured": 0, "failed": 0, "unmeasured": 0}
    for receipt in receipts:
        receipt["display_state"], receipt["badge_class"] = cards.receipt_display_state(receipt)
        counts[receipt["display_state"]] += 1
    item_titles = _item_titles(
        (receipt.get("item_id") for receipt in receipts),
        include_dismissed=include_drained,
    )
    return _render(
        request,
        "receipts.html",
        "receipts",
        status=status,
        api_error=api_error,
        receipt_cards=[
            cards.receipt_card(receipt, item_title=item_titles.get(receipt.get("item_id"), ""))
            for receipt in receipts
        ],
        receipt_summary=(
            f"{len(receipts)} receipts ({counts['measured']} measured, "
            f"{counts['failed']} failed, {counts['unmeasured']} unmeasured)"
        ),
        hidden_drained=int(payload.get("hidden_drained") or 0),
        include_drained=include_drained,
    )


def _render_pull_requests(request, *, status: int = 200, api_error: str = ""):
    prs = _call("GET", "/api/prs").get("prs", [])
    real_prs = [pr for pr in prs if pr.get("pr_url")]
    # A work bundle that changed no files is not PR material: its evidence is
    # the receipt, so it never reaches the PR panel.
    branches = [
        pr
        for pr in prs
        if not pr.get("pr_url") and int(pr.get("changed_files") or 0) > 0
    ]
    no_change = [
        pr
        for pr in prs
        if not pr.get("pr_url") and int(pr.get("changed_files") or 0) == 0
    ]
    sync_enabled = os.environ.get("AUTOFACTORY_PR_SYNC", "1").strip() != "0"
    live: dict[str, dict[str, Any]] = {}
    pr_sync_error = ""
    if sync_enabled and real_prs:
        try:
            payload = _call("GET", "/api/prs/live?persist=1")
        except BoardAPIError as exc:
            pr_sync_error = str(exc.detail)
        else:
            for row in payload.get("rows", []):
                if not isinstance(row, dict) or not row.get("pr_url"):
                    continue
                live[str(row["pr_url"])] = row
                if row.get("error") and not pr_sync_error:
                    pr_sync_error = str(row["error"])

    def _live_state(pr: dict[str, Any]) -> tuple[str, str, str, bool, str]:
        """(state, merged_at, error, stale, checked_at).

        With sync off, trust the item cache. Only a real gh failure is an
        error; a budget timeout keeps the last confirmed state as stale.
        """
        if not sync_enabled:
            return (
                str(pr.get("pr_state") or "").upper(),
                cards.human_time(pr.get("merged_at") or ""),
                "",
                False,
                "",
            )
        row = live.get(str(pr.get("pr_url") or ""))
        if pr_sync_error:
            return "", "", pr_sync_error, False, ""
        if row is None:
            return "", "", "GitHub state was not confirmed", False, ""
        if row.get("error"):
            return "", "", str(row["error"]), False, ""
        return (
            str(row.get("state") or "").upper(),
            cards.human_time(row.get("merged_at") or ""),
            "",
            bool(row.get("stale")),
            str(row.get("checked_at") or ""),
        )

    states = [_live_state(pr)[0] for pr in real_prs]
    open_count = states.count("OPEN")
    merged_count = states.count("MERGED")
    unconfirmed = sum(1 for state in states if not state)
    pr_summary = (
        f"{len(real_prs)} pull request{'s' if len(real_prs) != 1 else ''} "
        f"({open_count} open, {merged_count} merged), "
        f"{len(branches)} branch{'es' if len(branches) != 1 else ''} "
        f"awaiting a pull request"
    )
    if no_change:
        pr_summary += (
            f", {len(no_change)} branch{'es' if len(no_change) != 1 else ''} with no "
            "repository change (see their receipts)"
        )
    if unconfirmed:
        pr_summary += f", {unconfirmed} unconfirmed"
    item_titles = _item_titles(pr.get("item_id") for pr in branches)
    branch_rows = [
        {
            "item_id": str(pr.get("item_id") or ""),
            "budget_editor": _budget_editor_for(str(pr.get("item_id") or "")),
            "title": str(
                pr.get("pr_title") or item_titles.get(pr.get("item_id")) or pr.get("title") or ""
            ),
            "branch": str(pr.get("pr_branch") or ""),
            "reason": str(pr.get("no_pr_reason") or ""),
        }
        for pr in branches
    ]
    return _render(
        request,
        "pull_requests.html",
        "pull_requests",
        status=status,
        api_error=api_error,
        pr_rows=[
            {
                "item_id": str(pr.get("item_id") or ""),
                "budget_editor": _budget_editor_for(str(pr.get("item_id") or "")),
                "title": str(pr.get("pr_title") or pr.get("title") or ""),
                "url": str(pr.get("pr_url") or ""),
                "number": pr.get("pr_number") or "",
                "state": _live_state(pr)[0],
                "state_error": _live_state(pr)[2],
                "merged_at": _live_state(pr)[1],
                "stale": _live_state(pr)[3],
                "checked_ago": _checked_ago(_live_state(pr)[4]),
                "merge": pr.get("merge") if isinstance(pr.get("merge"), dict) else {},
                "queue": pr.get("queue") if isinstance(pr.get("queue"), dict) else {},
            }
            for pr in real_prs
        ],
        branch_rows=branch_rows,
        no_change_count=len(no_change),
        pr_sync_error=pr_sync_error,
        pr_summary=pr_summary,
    )


def _days_since(now: str, then: str) -> int | None:
    """Whole days from ``then`` to ``now``; None when either side is unusable."""
    if not now or not then:
        return None
    try:
        end = datetime.fromisoformat(now.replace("Z", "+00:00"))
        start = datetime.fromisoformat(then.replace("Z", "+00:00"))
    except ValueError:
        return None
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return max(0, (end - start).days)


def _render_lanes(request, *, api_error: str = ""):
    payload: dict[str, Any] = {}
    if not api_error:
        try:
            payload = _call("GET", "/api/lanes/arms")
        except BoardAPIError as exc:
            api_error = str(exc.detail)
    now = str(payload.get("now") or "")
    lanes = payload.get("lanes") or []
    arms = payload.get("arms") or []
    # One table holds both kinds of row, so an arm row is placed under its lane
    # row and a lane row's last activity is the newest receipt among its arms.
    newest: dict[str, str] = {}
    by_lane: dict[str, list[dict[str, Any]]] = {}
    for arm in arms:
        name = str(arm.get("lane") or "")
        by_lane.setdefault(name, []).append(arm)
        at = str(arm.get("last_receipt") or "")
        if at > newest.get(name, ""):
            newest[name] = at

    def arm_row(arm: dict[str, Any]) -> dict[str, Any]:
        activity = str(arm.get("last_receipt") or "")
        return {
            "kind": "arm",
            "lane": str(arm.get("lane") or ""),
            "target": str(arm.get("path") or ""),
            "verdict": str(arm.get("verdict") or ""),
            "activity": activity,
            "age_days": _days_since(now, activity),
            "gb": arm.get("model_gb"),
            "score": arm.get("score"),
            "detail": str(arm.get("family") or ""),
            "hold": bool(arm.get("hold")),
            "selected": bool(arm.get("selected")),
            "batch_id": str(arm.get("batch_id") or ""),
            "selectable": not (arm.get("hold") and not arm.get("selected")),
            "summary": "",
            "whole": False,
            "partial": False,
        }

    rows: list[dict[str, Any]] = []
    for lane in lanes:
        name = str(lane.get("lane") or "")
        retires = len(lane.get("retires") or ())
        skipped = len(lane.get("skipped") or ())
        hold = bool(lane.get("hold"))
        activity = newest.get(name, "")
        rows.append(
            {
                "kind": "lane",
                "lane": name,
                "target": name,
                "verdict": "",
                "activity": activity,
                "age_days": _days_since(now, activity),
                "gb": lane.get("reclaimable_gb"),
                "score": lane.get("score"),
                "detail": (
                    f"{int(lane.get('arms') or 0)} "
                    f"{'arm' if int(lane.get('arms') or 0) == 1 else 'arms'}, "
                    f"{int(lane.get('scored') or 0)} scored · {retires} retire · "
                    f"{skipped} held/skipped"
                ),
                "hold": hold,
                "selected": bool(lane.get("selected")),
                "batch_id": str(lane.get("batch_id") or ""),
                # A lane-level hold blocks the move; a lane with nothing eligible
                # (a one-arm lane whose arm is held) has no move to offer.
                "selectable": bool(lane.get("whole") or lane.get("partial")) and not hold,
                "summary": f"{retires} of {int(lane.get('arms') or 0)} arms, {skipped} held/skipped",
                "whole": bool(lane.get("whole")),
                "partial": bool(lane.get("partial")),
            }
        )
        rows.extend(arm_row(arm) for arm in by_lane.pop(name, []))
    for leftover in by_lane.values():
        rows.extend(arm_row(arm) for arm in leftover)
    for row in rows:
        row["status"] = "2" if row["hold"] else ("1" if row["selected"] else "0")
        row["search"] = " ".join(
            [row["lane"], row["target"], row["verdict"]]
            + (["held"] if row["hold"] else [])
            + (["selected"] if row["selected"] else [])
        ).lower()
    return _render(
        request,
        "lanes.html",
        "lanes",
        api_error=api_error,
        rows=rows,
    )


def lanes_page(request):
    return _render_lanes(request)


def board_pr_merge(request, number: str):
    """Queue the merge job for a freshly confirmed open PR.

    Fail closed: an unreachable GitHub or a non-open state refuses before a
    job is queued, so the button can never merge a stale row.
    """
    if request.method != "POST":
        return redirect("board_shipped")
    try:
        payload = _call("GET", "/api/prs/live?persist=1")
    except BoardAPIError as exc:
        return _render_pull_requests(
            request, status=400, api_error=f"GitHub state check failed: {exc.detail}"
        )
    row = next(
        (
            entry
            for entry in payload.get("rows", [])
            if isinstance(entry, dict) and str(entry.get("number") or "") == str(number)
        ),
        None,
    )
    if row is None:
        return _render_pull_requests(
            request, status=400, api_error=f"PR #{number} is not recorded on an item"
        )
    if row.get("error"):
        return _render_pull_requests(
            request,
            status=400,
            api_error=f"GitHub state check failed: {row['error']}",
        )
    state = str(row.get("state") or "").upper()
    if state != "OPEN":
        return _render_pull_requests(
            request,
            status=400,
            api_error=f"PR #{number} is {state or 'unknown'}; nothing to merge",
        )
    try:
        _call("POST", f"/api/prs/{quote(number)}/merge", {"requester": "operator"})
    except BoardAPIError as exc:
        return _render_pull_requests(request, status=400, api_error=exc.detail)
    return redirect(_next_target(request, "/board/pull-requests/"))


def receipts_refresh(request):
    return JsonResponse(_call("GET", "/api/prs/live"))


def export_view(request):
    fmt = (request.GET.get("format") or "json").lower()
    if fmt not in {"md", "json"}:
        fmt = "json"
    body = _call("GET", f"/api/export?format={fmt}", text=True)
    content_type = (
        "text/markdown; charset=utf-8" if fmt == "md" else "application/json; charset=utf-8"
    )
    return HttpResponse(body, content_type=content_type)


# ---------------------------------------------------------------------------
# Temporary board-scoped JSON/SSE endpoints (t10 deletes these)
# ---------------------------------------------------------------------------


def board_graph(request):
    return JsonResponse(_decorate_graph(_call("GET", "/api/graph")))


def item_detail(request, item_id: str, *, api_error: str = ""):
    data = _call("GET", f"/api/items/{quote(item_id)}")
    item = data.get("item") if isinstance(data.get("item"), dict) else {}
    receipts = data.get("receipts") if isinstance(data.get("receipts"), list) else []
    blockers = data.get("unresolved_blockers") if isinstance(data.get("unresolved_blockers"), list) else []
    gates = data.get("gates") if isinstance(data.get("gates"), list) else []
    db = get_factory_api().db
    blocker_rows = []
    for blocker_id in blockers:
        blocker = db.get_item(str(blocker_id))
        blocker_rows.append(
            {
                "id": str(blocker_id),
                "title": blocker.title if blocker is not None else str(blocker_id),
                "stage": blocker.stage.value if blocker is not None else "",
                "status": blocker.status.value if blocker is not None else "",
            }
        )
    data["card"] = cards.item_card(
        item,
        receipts=receipts,
        blockers=blocker_rows,
        gates=[gate for gate in gates if isinstance(gate, dict)],
        refs=_item_resolver_refs(item),
        totals={
            **_item_totals(str(item.get("id") or "")),
            **{
                key: item.get(key)
                for key in (
                    "estimate_h",
                    "recorded_h",
                    "recorded_usd",
                    "budget_usd",
                    "remaining_budget_usd",
                )
                if item.get(key) is not None
            },
        },
    )
    data["gate_cards"] = [
        _gate_card(gate) for gate in gates if isinstance(gate, dict)
    ]
    # A browser gets the plain-language page; the drawer asks for JSON.
    if "application/json" not in (request.headers.get("Accept") or ""):
        return _render(
            request,
            "item_detail.html",
            "support" if str(item.get("track") or "") == "support" else "board",
            card=data["card"],
            gate_cards=data["gate_cards"],
            api_error=api_error,
        )
    return JsonResponse(data)


def board_resolver_conversation(request, item_id: str) -> HttpResponse:
    """One resolver case's append-only conversation, read-only."""
    item = api.db.get_item(item_id)
    path_text = str(resolver.case_spec(item).get("conversation_path") or "") if item else ""
    path = Path(path_text) if path_text else None
    # The spec is daemon-written data; still, only this case's own file is served.
    if (
        path is None
        or path.parent.name != item_id
        or path.parent.parent.name != "resolver"
        or not path.is_file()
    ):
        raise Http404("no conversation for this item")
    return HttpResponse(path.read_text(encoding="utf-8"), content_type="text/plain; charset=utf-8")


async def board_events(request):
    # A fresh page sends no cursor; replaying the whole log made every navigation
    # re-fetch the page and graph for events it discards, so start at the tip.
    cursor = request.GET.get("after_id") or request.headers.get("Last-Event-ID")
    once = (request.GET.get("once") or "").lower() in {"1", "true", "yes"}
    deadline = time.monotonic() + 300.0
    db = get_factory_api().db

    async def stream():
        worker = _StreamWorker(db)
        try:
            # Data-only frames: the old UI's ``onmessage`` ignores named SSE events.
            yield b": connected\n\n"
            try:
                after_id = int(cursor) if cursor else await worker.run(db.latest_event_id)
            except (TypeError, ValueError):
                after_id = 0
            last_id = after_id
            while True:
                events = await worker.run(db.list_events, after_id=last_id, limit=50)
                for event in events:
                    last_id = event.id
                    yield f"id: {event.id}\ndata: {json.dumps(event.to_dict())}\n\n".encode()
                if once or time.monotonic() >= deadline:
                    return
                await asyncio.sleep(1.0)
        finally:
            worker.close()

    response = StreamingHttpResponse(stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    return response


# ---------------------------------------------------------------------------
# Form actions
# ---------------------------------------------------------------------------


def item_create(request):
    if request.method != "POST":
        return redirect("board")
    form = forms.ItemCreateForm(request.POST)
    if not form.is_valid():
        return _render_board(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call("POST", "/api/items", dict(form.cleaned_data))
    except BoardAPIError as exc:
        return _render_board(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board"))


def lane_create(request):
    if request.method != "POST":
        return redirect("board")
    form = forms.LaneCreateForm(request.POST)
    if not form.is_valid():
        return _render_board(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call("POST", "/api/lanes", {"name": form.cleaned_data["lane_name"]})
    except BoardAPIError as exc:
        return _render_board(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board"))


def dependency_create(request):
    if request.method != "POST":
        return redirect("board")
    form = forms.DependencyForm(request.POST)
    if not form.is_valid():
        return _render_board(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call(
            "POST",
            "/api/dependencies",
            {
                "blocker_id": form.cleaned_data["blocker_id"],
                "blocked_id": form.cleaned_data["blocked_id"],
            },
        )
    except BoardAPIError as exc:
        return _render_board(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board"))


def _budget_editor_for(item_id: str) -> dict[str, Any] | None:
    """The budget handle for one item, or None when it is terminal or absent."""
    ident = str(item_id or "").strip()
    if not ident:
        return None
    try:
        db = get_factory_api().db
        item = db.get_item(ident)
        if item is None:
            return None
        ceiling = estimates.item_budget(item)
        return cards.budget_editor(
            item.id,
            ceiling["allowed_h"],
            ceiling["allowed_usd"],
            stage=item.stage.value,
            status=item.status.value,
        )
    except Exception:  # noqa: BLE001 - a stale sidecar must not hide the page
        return None


def board_item_budget(request, item_id: str):
    """Persist one card's ceiling through the API and show the refreshed item card."""
    if request.method != "POST":
        return redirect("board")
    body = {
        "actor": "operator",
        "note": (request.POST.get("note") or "").strip(),
    }
    for name in ("allowed_h", "allowed_usd"):
        raw = (request.POST.get(name) or "").strip()
        try:
            body[name] = float(raw)
        except ValueError:
            return item_detail(request, item_id, api_error=f"{name} must be a number")
    try:
        _call("POST", f"/api/items/{quote(item_id)}/budget", body)
    except BoardAPIError as exc:
        return item_detail(request, item_id, api_error=str(exc.detail))
    return item_detail(request, item_id)


def item_action(request, item_id: str):
    if request.method != "POST":
        return redirect("board")
    if str(request.POST.get("action") or "").strip() == "review":
        return _request_discovery_review(request, item_id)
    form = forms.ItemActionForm(request.POST)
    if not form.is_valid():
        return _render_board(request, status=400, form=form, api_error=_form_error(form))
    action = form.cleaned_data["action"]
    reason = form.cleaned_data.get("reason") or f"web-ui:{action}"
    wants_json = "application/json" in (request.headers.get("Accept") or "")
    try:
        reply = _call("POST", f"/api/items/{quote(item_id)}/{action}", {"reason": reason})
    except BoardAPIError as exc:
        block = _gated_block(exc)
        if block is not None:
            if wants_json:
                return JsonResponse({"ok": False, "block": block}, status=exc.status)
            return _render_board(request, status=exc.status, transition_block=block)
        if wants_json:
            return JsonResponse({"ok": False, "detail": exc.detail}, status=exc.status)
        return _render_board(request, status=400, form=form, api_error=exc.detail)
    warning = str(reply.get("warning") or "") if isinstance(reply, dict) else ""
    if wants_json:
        return JsonResponse(
            {"ok": True, **({"warning": warning} if warning else {})}
        )
    if warning:
        return _render_board(request, message=warning)
    return redirect(_next_target(request, "board"))


def gate_decide(request, gate_id: str):
    if request.method != "POST":
        return redirect("board_gates")
    form = forms.GateDecisionForm(request.POST)
    if not form.is_valid():
        return _render_gates(request, status=400, form=form, api_error=_form_error(form))
    decision = form.cleaned_data["decision"]
    body: dict[str, Any] = {
        "actor": "operator",
        "note": form.cleaned_data.get("note", ""),
    }
    if decision == "other":
        body["instruction"] = str(form.cleaned_data.get("instruction") or "").strip()
    try:
        _call("POST", f"/api/gates/{quote(gate_id)}/{decision}", body)
    except BoardAPIError as exc:
        return _render_gates(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_gates"))


def gate_technical(request, gate_id: str):
    """Answer a tier-3 technical escalation: retry, park or retire."""
    if request.method != "POST":
        return redirect("board_gates")
    form = forms.TechnicalActionForm(request.POST)
    if not form.is_valid():
        return _render_gates(request, status=400, form=form, api_error=_form_error(form))
    action = str(form.cleaned_data["action"])
    body: dict[str, Any] = {"actor": "operator", "action": action}
    if action == "retry":
        body["instruction"] = str(form.cleaned_data.get("instruction") or "").strip()
    else:
        body["reason"] = str(form.cleaned_data.get("reason") or "").strip()
    try:
        _call("POST", f"/api/gates/{quote(gate_id)}/technical", body)
    except BoardAPIError as exc:
        return _render_gates(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_gates"))


def board_gate_autonomy(request):
    """Flip one owner gate type's policy switch straight on the live store.

    Deliberately not an HTTP round trip: the store lives in this process, and
    ``update_autonomy`` persists the file and audits ``gate.autonomy_updated``.
    """
    if request.method != "POST":
        return redirect("board_gates")
    decision_class = str(request.POST.get("decision_class") or "").strip()
    gate_type = str(request.POST.get("gate_type") or "").strip()
    wanted = str(request.POST.get("auto_approve") or "").strip().lower()
    try:
        if wanted not in {"true", "false"}:
            raise ValueError("auto_approve must be true or false")
        try:
            scheduler = services.get_api().scheduler
        except RuntimeError:
            scheduler = None
        if scheduler is None or scheduler.autonomy is None:
            raise ValueError("gate autonomy is not configured in this process")
        if decision_class:
            scheduler.update_autonomy_class(
                decision_class, wanted == "true", actor="operator"
            )
        else:
            scheduler.update_autonomy(gate_type, wanted == "true", actor="operator")
    except ValueError as exc:  # AutonomyError is a ValueError
        return _render_gates(request, status=400, autonomy_error=str(exc))
    return redirect(_next_target(request, "board_gates"))


def lease_create(request):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.LeaseReserveForm(request.POST, nodes=_fleet_node_choices())
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    try:
        token = get_factory_api().db.mint_operator_token(
            actor="operator", source="web"
        )["token"]
        _call(
            "POST",
            "/api/leases",
            {
                "node_ids": form.cleaned_data["node_ids"],
                "holder": form.cleaned_data["holder"],
                "ttl_s": form.cleaned_data["ttl_s"],
                "reason": form.cleaned_data["reason"],
                "origin": "operator",
            },
            headers={"X-Autofactory-Operator": str(token)},
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def lease_release(request, lease_id: str):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.ReleaseForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    reason = form.cleaned_data.get("reason") or "web-ui release"
    try:
        _call("DELETE", f"/api/leases/{quote(lease_id)}", {"reason": reason})
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def lease_kill(request, lease_id: str):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.AxeForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    try:
        reply = _call(
            "POST",
            f"/api/leases/{quote(lease_id)}/kill",
            {"reason": form.cleaned_data["reason"], "actor": "operator"},
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    warning = str(reply.get("warning") or "") if isinstance(reply, dict) else ""
    if warning:
        return _render_fleet(request, message=warning)
    return redirect(_next_target(request, "board_fleet"))


def fence_create(request):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.FenceForm(request.POST, nodes=_fleet_node_choices())
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    recipe = str(form.cleaned_data.get("recipe") or "").strip()
    body: dict[str, object] = {
        "node_ids": form.cleaned_data["node_ids"],
        "reason": form.cleaned_data["reason"],
    }
    if recipe:
        if form.workload_spec() is not None:
            return _render_fleet(
                request,
                status=400,
                form=form,
                api_error="a recipe fence derives its workload; drop the typed record",
            )
        body["recipe"] = recipe
        body["cluster"] = str(form.cleaned_data.get("cluster") or "").strip()
    else:
        body["workload"] = form.cleaned_data["workload"]
        spec = form.workload_spec()
        if spec is not None:
            body["workload_spec"] = spec
    body["origin"] = "operator"
    try:
        token = get_factory_api().db.mint_operator_token(
            actor="operator", source="web"
        )["token"]
        _call(
            "POST",
            "/api/fences",
            body,
            headers={"X-Autofactory-Operator": str(token)},
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def fence_unfence(request, lease_id: str):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.ReleaseForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    reason = form.cleaned_data.get("reason") or "web-ui unfence"
    try:
        _call(
            "DELETE",
            "/api/fences",
            {
                "lease_id": lease_id,
                "reason": reason,
                "force": bool(form.cleaned_data.get("confirm")),
            },
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def fence_cutover(request, lease_id: str):
    """Record a shipped recipe replacement, then apply it now or at the next gap."""
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.FenceCutoverForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call(
            "PATCH",
            f"/api/fences/{quote(lease_id)}",
            {
                "recipe": form.cleaned_data["recipe"],
                "cluster": form.cleaned_data["cluster"],
                "apply": form.cleaned_data["apply"],
                "reason": form.cleaned_data["reason"],
                "actor": "operator",
            },
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def fence_edit(request, lease_id: str):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.FenceEditForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call(
            "PATCH",
            f"/api/fences/{quote(lease_id)}",
            {
                "name": form.cleaned_data["name"],
                "start_command": form.cleaned_data["start_command"],
                "stop_command": form.cleaned_data["stop_command"],
                "gone_check": form.cleaned_data["gone_check"],
                "healthy_check": form.cleaned_data["healthy_check"],
                "reason": form.cleaned_data["reason"],
                "actor": "operator",
            },
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    target = _next_target(request, "board_fleet")
    separator = "&" if "?" in target else "?"
    return redirect(f"{target}{separator}fence_msg=edited")


def gap_create(request):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.GapForm(request.POST)
    preview = request.POST.get("action") == "preview"
    # A preview re-renders the same values without writing, so the operator can
    # confirm the plain-English line before scheduling.
    valid = form.is_valid()
    if not valid or preview:
        return _render_fleet(
            request, status=200 if preview and valid else 400, gap_form=form
        )
    try:
        _call("POST", "/api/gaps", form.body)
    except BoardAPIError as exc:
        field = forms.GAP_API_ERROR_FIELDS.get(exc.detail)
        if field:
            form.add_error(field, f"the server refused this: {exc.detail}")
            return _render_fleet(request, status=400, gap_form=form)
        return _render_fleet(request, status=400, gap_form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def gap_cancel(request, gap_id: str):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.GapCancelForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call(
            "DELETE",
            f"/api/gaps/{quote(gap_id)}",
            {"reason": form.cleaned_data["reason"], "actor": "web-ui"},
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def _mint_resume_intent(*, actor: str, source: str) -> str:
    """Mint the one-time resume token here, as the authenticated local board user.

    The token is written straight to the daemon's database; no API route mints
    one, so a worker's HTTP request can never obtain the token it would need.
    """
    return str(
        get_factory_api().db.mint_resume_intent(actor=actor, source=source)["token"]
    )


def scheduler_toggle(request):
    if request.method != "POST":
        return redirect("board")
    form = forms.SchedulerToggleForm(request.POST)
    if not form.is_valid():
        return _render_board(request, status=400, api_error=_form_error(form))
    reason = form.cleaned_data["reason"]
    client = {
        "remote_addr": request.META.get("REMOTE_ADDR", ""),
        "user_agent": request.META.get("HTTP_USER_AGENT", ""),
        "user": request.user.get_username() if request.user.is_authenticated else "",
    }
    try:
        status = _call("GET", "/api/status")
        if status.get("scheduler_paused"):
            try:
                token = _mint_resume_intent(actor="web-ui", source="web")
            except Exception as exc:  # noqa: BLE001 - render the failure on the board
                return _render_board(
                    request,
                    status=503,
                    api_error=f"cannot mint a resume intent: {exc}",
                )
            path = "/api/scheduler/resume"
            body = {"intent": token, "reason": reason, "client": client}
        else:
            path = "/api/scheduler/pause"
            body = {"actor": "web-ui", "source": "web", "reason": reason, "client": client}
        _call("POST", path, body)
    except BoardAPIError as exc:
        return _render_board(request, status=400, api_error=exc.detail)
    return redirect(_next_target(request, "board"))


OUTCOME_WORDS = {
    "ok": ("OK", "ok"),
    "in_sync": ("OK", "ok"),
    "behind": ("Behind · deploy pending", "warn"),
    "unknown": ("Unknown", "warn"),
    "failed": ("Failed", "err"),
    "timed_out": ("Timed out", "err"),
    "refused": ("Refused", "warn"),
}


def _scheduled_cadence(interval_s: int) -> str:
    seconds = int(interval_s)
    if seconds >= 3600 and seconds % 3600 == 0:
        hours = seconds // 3600
        return "hourly" if hours == 1 else f"every {hours} hours"
    minutes = max(1, seconds // 60)
    return "every minute" if minutes == 1 else f"every {minutes} minutes"


def _scheduled_stamp(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "never"
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _scheduled_next_run(epoch: float) -> str:
    if epoch <= 0:
        return "due on the next pass"
    return _scheduled_stamp(datetime.fromtimestamp(epoch, timezone.utc).isoformat())


def _scheduled_minutes(seconds: Any) -> str:
    minutes = max(1, int(seconds or 0) // 60)
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def _scheduled_deploy(deploy: Any) -> dict[str, str] | None:
    if not isinstance(deploy, dict) or not deploy.get("pending"):
        return None
    return {
        "error": str(deploy.get("error") or ""),
        "deployed": str(deploy.get("deployed_head") or "")[:12],
        "main": str(deploy.get("main_head") or "")[:12],
        "detected_at": _scheduled_stamp(deploy.get("detected_at")),
    }


def _render_scheduled(request: HttpRequest, *, status: int = 200, api_error: str = ""):
    payload = _call("GET", "/api/scheduled-tasks")
    tasks = []
    for task in payload.get("tasks", []):
        outcome = str(task.get("last_outcome") or "")
        word, tone = OUTCOME_WORDS.get(
            outcome, (outcome.replace("_", " ").title() or "Not run yet", "")
        )
        tasks.append(
            {
                "name": task.get("name"),
                "title": task.get("title"),
                "owner": task.get("owner"),
                "enabled": bool(task.get("enabled")),
                "cadence": (
                    f"daily at {task.get('at_hour')} local"
                    if task.get("at_hour")
                    else _scheduled_cadence(task.get("interval_s") or 0)
                ),
                "interval_s": int(task.get("interval_s") or 0),
                "at_hour": str(task.get("at_hour") or ""),
                "timeout": _scheduled_minutes(task.get("timeout_s")),
                "last_run": _scheduled_stamp(
                    task.get("last_finished_at") or task.get("last_started_at")
                ),
                "next_run": _scheduled_next_run(float(task.get("next_run_at") or 0)),
                "outcome_word": word,
                "outcome_tone": tone,
                "detail": str(task.get("last_detail") or ""),
                "scout": task.get("name") == "discovery",
            }
        )
    return _render(
        request,
        "scheduled.html",
        "scheduled",
        status=status,
        api_error=api_error,
        tasks=tasks,
        time_zone=str(payload.get("time_zone") or ""),
        deploy=_scheduled_deploy(payload.get("deploy")),
    )


def scheduled_page(request):
    return _render_scheduled(request)


def scheduled_run(request, name: str):
    if request.method != "POST":
        return redirect("board_scheduled")
    try:
        _call("POST", "/api/scheduled-tasks/run", {"name": name, "actor": "web-ui"})
    except BoardAPIError as exc:
        return _render_scheduled(request, status=exc.status, api_error=exc.detail)
    return redirect("board_scheduled")


def scheduled_schedule(request, name: str):
    """Save one task's schedule: the page posts the same partial body the API takes."""
    if request.method != "POST":
        return redirect("board_scheduled")
    body: dict[str, Any] = {"name": name, "actor": "web-ui", "enabled": "enabled" in request.POST}
    if "at_hour" in request.POST:
        body["at_hour"] = str(request.POST.get("at_hour") or "").strip()
    elif "interval_s" in request.POST:
        try:
            body["interval_s"] = int(str(request.POST.get("interval_s") or "").strip())
        except ValueError:
            return _render_scheduled(
                request, status=400, api_error="interval_s must be a whole number of seconds"
            )
    try:
        _call("POST", "/api/scheduled-tasks/update", body)
    except BoardAPIError as exc:
        return _render_scheduled(request, status=exc.status, api_error=exc.detail)
    return redirect("board_scheduled")


def scheduled_toggle(request, name: str):
    if request.method != "POST":
        return redirect("board_scheduled")
    payload = _call("GET", "/api/scheduled-tasks")
    current = next(
        (t for t in payload.get("tasks", []) if t.get("name") == name), None
    )
    if current is None:
        return _render_scheduled(request, status=404, api_error=f"unknown task {name}")
    try:
        _call(
            "POST",
            "/api/scheduled-tasks/update",
            {"name": name, "enabled": not bool(current.get("enabled")), "actor": "web-ui"},
        )
    except BoardAPIError as exc:
        return _render_scheduled(request, status=exc.status, api_error=exc.detail)
    return redirect("board_scheduled")


WATCH_PAGE_STATES = ("open", "quiet", "escalated", "repaired", "closed", "all")


def _watch_rows(findings: Any) -> list[dict[str, Any]]:
    rows = []
    for row in findings if isinstance(findings, list) else []:
        if not isinstance(row, dict):
            continue
        evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
        rows.append(
            {
                "key": row.get("key"),
                "severity": row.get("severity"),
                "detector": row.get("detector"),
                "subject": row.get("subject"),
                "state": row.get("state"),
                "first_seen": _scheduled_stamp(row.get("first_seen")),
                "last_seen": _scheduled_stamp(row.get("last_seen")),
                "action": row.get("action"),
                "action_at": _scheduled_stamp(row.get("action_at")),
                "agent_run_id": row.get("agent_run_id"),
                "reason": str(evidence.get("reason") or evidence.get("summary") or ""),
                "evidence": json.dumps(evidence, indent=2, sort_keys=True)[:4000],
            }
        )
    return rows


def _render_watch(request: HttpRequest, *, status: int = 200, api_error: str = ""):
    state = str(request.GET.get("state") or "open")
    if state not in WATCH_PAGE_STATES:
        state = "open"
    payload = _call("GET", f"/api/watch?state={quote(state)}")
    return _render(
        request,
        "watch.html",
        "watch",
        status=status,
        api_error=api_error,
        state=state,
        states=WATCH_PAGE_STATES,
        counts=payload.get("counts") if isinstance(payload, dict) else {},
        findings=_watch_rows(payload.get("findings") if isinstance(payload, dict) else []),
        detectors=list(WATCH_DETECTORS),
    )


def watch_page(request):
    return _render_watch(request)


def watch_run(request):
    if request.method != "POST":
        return redirect("board_watch")
    try:
        _call("POST", "/api/watch/run", {"dry_run": False, "apply": False, "actor": "web-ui"})
    except BoardAPIError as exc:
        return _render_watch(request, status=exc.status, api_error=exc.detail)
    return redirect("board_watch")


def watch_escalate(request, key: str):
    if request.method != "POST":
        return redirect("board_watch")
    try:
        _call("POST", "/api/watch/escalate", {"key": key, "actor": "web-ui"})
    except BoardAPIError as exc:
        return _render_watch(request, status=exc.status, api_error=exc.detail)
    return redirect("board_watch")


def fleet_probe(request):
    if request.method != "POST":
        return redirect("board_fleet")
    try:
        _call("POST", "/api/fleet/probe", {})
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def discovery_run(request):
    if request.method != "POST":
        return redirect("board_discovery")
    form = forms.DiscoveryRunForm(request.POST)
    if not form.is_valid():
        return _render_discovery(request, status=400, form=form, api_error=_form_error(form))
    text = str(form.cleaned_data.get("context") or "").strip()
    if not text:
        return _render_discovery(
            request, status=400, form=form, api_error="a Discovery run needs a prompt or a URL"
        )
    try:
        _call("POST", "/api/discovery/run", {"mode": "targeted", "context": text})
    except BoardAPIError as exc:
        return _render_discovery(request, status=exc.status, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_discovery"))


# ---------------------------------------------------------------------------
# REST + SSE transport (t10)
# ---------------------------------------------------------------------------


@csrf_exempt
def api_view(request: HttpRequest) -> HttpResponse:
    """Every ``/api/`` JSON endpoint, exactly as the stdlib transport framed it."""
    body: dict[str, Any] = {}
    if request.method in {"POST", "PATCH", "PUT", "DELETE"}:
        raw = request.body
        if raw.strip():
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON request body must be an object")
                body = parsed
            except ValueError as exc:
                payload = json.dumps({"error": "bad_request", "detail": str(exc)}).encode("utf-8")
                response = HttpResponse(
                    payload, status=400, content_type="application/json; charset=utf-8"
                )
                response["Cache-Control"] = "no-store"
                return response
    resp = services.get_api().handle(
        request.method, request.get_full_path(), body, dict(request.headers)
    )
    response = HttpResponse(resp.encode(), status=resp.status, content_type=resp.content_type)
    response["Cache-Control"] = "no-store"
    return response


async def sse_events(request: HttpRequest) -> StreamingHttpResponse:
    """``GET /api/events``: named frames plus the default ``message`` tick the board listens to."""
    api = services.get_api()
    try:
        last_id = int(request.GET.get("after_id") or request.headers.get("Last-Event-ID") or 0)
    except (TypeError, ValueError):
        last_id = 0
    once = request.GET.get("once", "0") in {"1", "true", "yes"}
    entity_type = request.GET.get("entity_type") or None
    entity_id = request.GET.get("entity_id") or None

    async def stream():
        worker = _StreamWorker(api.db)
        try:
            yield b": connected\n\n"
            cursor = last_id
            while True:
                events = await worker.run(
                    api.db.list_events,
                    after_id=cursor,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    limit=50,
                )
                for event in events:
                    cursor = event.id
                    yield (
                        f"id: {event.id}\n"
                        f"event: {event.event_type}\n"
                        f"data: {json.dumps(event.to_dict())}\n\n"
                    ).encode("utf-8")
                    yield (
                        "event: message\n"
                        f"data: {json.dumps({'id': event.id, 'type': event.event_type})}\n\n"
                    ).encode("utf-8")
                if once:
                    return
                # A client disconnect cancels this task through Django's ASGI TaskGroup.
                await asyncio.sleep(0.25)
        finally:
            worker.close()

    response = StreamingHttpResponse(stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    return response


async def logs_sse(request: HttpRequest) -> StreamingHttpResponse:
    """``GET /api/logs/stream``: named ``log`` frames only, so ``logs --follow`` stays byte-clean."""
    api = services.get_api()
    try:
        wanted = int(request.GET.get("lines") or 300)
    except (TypeError, ValueError):
        wanted = 300
    wanted = max(1, min(MAX_LINES, wanted))
    once = request.GET.get("once", "0") in {"1", "true", "yes"}
    follower = LogFollower(api.log_path)

    async def stream():
        worker = _StreamWorker(api.db)
        try:
            yield b": connected\n\n"
            for line in await worker.run(follower.start, wanted):
                yield f"event: log\ndata: {json.dumps({'line': line})}\n\n".encode("utf-8")
            while not once:
                for line in await worker.run(follower.poll):
                    yield f"event: log\ndata: {json.dumps({'line': line})}\n\n".encode("utf-8")
                await asyncio.sleep(0.25)
        finally:
            worker.close()

    response = StreamingHttpResponse(stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    return response

# ---------------------------------------------------------------------------
# Build stamp and JSON answers for unresolved board/API routes
# ---------------------------------------------------------------------------

_BUILD_STAMP = ""


def board_build_stamp() -> str:
    """The deployed build's short head, read once; "" when it cannot be read."""
    global _BUILD_STAMP
    if not _BUILD_STAMP:
        try:
            from autofactory.identity import code_identity

            _BUILD_STAMP = (code_identity() or "")[:12]
        except Exception:  # noqa: BLE001 - a missing identity must not break a page
            _BUILD_STAMP = ""
    return _BUILD_STAMP


def board_build_context(request: HttpRequest) -> dict[str, Any]:
    server = board_build_stamp()
    page = str(request.headers.get("X-Board-Build") or "").strip()
    return {
        "board_build": server,
        "board_build_page": page or server,
        "board_build_mismatch": bool(page) and bool(server) and page != server,
    }


class BoardBuildMiddleware:
    """Stamp every response with the build that served it."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        stamp = board_build_stamp()
        if stamp:
            response["X-Board-Build"] = stamp
        return response


def _board_json_scope(request: HttpRequest) -> bool:
    return request.path.startswith(("/board/", "/api/"))


class BoardControlUrlGuardMiddleware:
    """Refuse a request whose URL a DOM element leaked into, e.g. ``[object RadioNodeList]``.

    ``form.action`` resolves a control named "action" before the form's own IDL
    action, so a card button named "action" once posted the whole button group to
    ``/board/discovery/[object RadioNodeList]``. Naming the button turns the next
    regression into a legible 400 instead of a bare 404.
    """

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if "[object " not in request.path:
            return self.get_response(request)
        control = ""
        if request.method == "POST":
            control = str(request.POST.get("action") or "").strip()
        detail = (
            f"refused {request.method} {request.path}: the URL was built from a DOM "
            "element, not a string, so the browser stringified it"
        )
        if control:
            detail += f'. The "{control}" button sent it; read the endpoint from a server-rendered attribute.'
        else:
            detail += ". A control sent it; read the endpoint from a server-rendered attribute."
        return JsonResponse(
            {"error": "control_url_not_a_string", "detail": detail}, status=400
        )


def board_route_not_found(request: HttpRequest, exception: Any = None) -> HttpResponse:
    """A JSON 404 for board/API paths; Django's own page everywhere else."""
    if not _board_json_scope(request):
        from django.views.defaults import page_not_found

        return page_not_found(request, exception)
    stamp = board_build_stamp()
    response = JsonResponse(
        {
            "error": "route_not_found",
            "detail": f"no route for {request.method} {request.path} on this build",
            "deployed_head": stamp,
            "hint": "reload the board; this tab is from a different build",
        },
        status=404,
    )
    if stamp:
        response["X-Board-Build"] = stamp
    response["Cache-Control"] = "no-store"
    return response


def board_server_error(request: HttpRequest) -> HttpResponse:
    """A JSON 500 for board/API paths; Django's own page everywhere else."""
    if not _board_json_scope(request):
        from django.views.defaults import server_error

        return server_error(request)
    stamp = board_build_stamp()
    response = JsonResponse(
        {
            "error": "server_error",
            "detail": f"{request.method} {request.path} failed on this build",
            "deployed_head": stamp,
            "hint": "reload the board; this tab is from a different build",
        },
        status=500,
    )
    if stamp:
        response["X-Board-Build"] = stamp
    response["Cache-Control"] = "no-store"
    return response


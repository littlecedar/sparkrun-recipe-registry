"""Index redirect, health probe, and the t9 board pages backed by ``FactoryAPI``.

``_call`` proxies every read and write through ``AUTOFACTORY_BOARD_API_URL`` when
set (the live daemon owns scheduler and lease state); without it the sidecar
falls back to t8's in-process API. t10 flips this seam to the in-process API and
deletes the temporary graph/events/detail endpoints.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import functools
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.request
from urllib.parse import quote

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_exempt

from autofactory.api import FactoryAPI
from autofactory.cli import CLIError, FactoryClient
from autofactory.db import FactoryDB
from autofactory.logs import MAX_LINES, LogFollower
from autofactory.models import http_urls, model_card_url
from autofactory.webdjango import forms, services


@functools.lru_cache(maxsize=4)
def _factory_api_for(path_text: str) -> FactoryAPI:
    path = Path(path_text)
    if not path.is_file():
        raise ImproperlyConfigured(f"factory.db not found at {path}")
    return FactoryAPI(FactoryDB(path))


def get_factory_api() -> FactoryAPI:
    """One in-process API per configured factory database (read connections only)."""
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
    dbs = []
    try:
        dbs.append(get_factory_api().db)
    except Exception:  # noqa: BLE001 - optional during startup
        pass
    try:
        dbs.append(services.get_api().db)
    except Exception:  # noqa: BLE001 - sidecar mode may be unconfigured
        pass
    for db in dbs:
        try:
            db.close_thread_connection()
        except Exception:  # noqa: BLE001
            pass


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

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _api_detail(body: Any) -> str:
    if isinstance(body, dict):
        return str(body.get("detail") or body.get("error") or body)
    return str(body)


def _proxy_error(exc: CLIError) -> BoardAPIError:
    message = str(exc)
    status = 502
    detail = message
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
    return BoardAPIError(status, detail)


def _call(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    text: bool = False,
) -> Any:
    base_url = os.environ.get("AUTOFACTORY_BOARD_API_URL", "").strip()
    if base_url:
        try:
            return FactoryClient(base_url).request(method, path, body=body, expect_text=text)
        except CLIError as exc:
            raise _proxy_error(exc) from exc
    try:
        api = services.get_api()
    except RuntimeError:  # standalone sidecar: no daemon API configured
        api = get_factory_api()
    response = api.handle(method, path, body)
    if response.status >= 400:
        raise BoardAPIError(response.status, _api_detail(response.body))
    return response.encode().decode("utf-8", "replace") if text else response.body


# ---------------------------------------------------------------------------
# Page context
# ---------------------------------------------------------------------------


def _source_url(item: dict[str, Any]) -> str:
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    recorded = spec.get("source_urls") if isinstance(spec.get("source_urls"), list) else []
    fallback = model_card_url(str(item.get("model_repo") or ""))
    urls = http_urls([*recorded, fallback]) if fallback else http_urls(recorded)
    return urls[0] if urls else ""


def _gate_model(gate: dict[str, Any]) -> dict[str, Any]:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
    hf = (
        details.get("hf_checkpoint")
        if isinstance(details.get("hf_checkpoint"), dict)
        else {}
    )
    repo = str(details.get("model_repo") or item.get("model_repo") or hf.get("model_repo") or "")
    revision = str(
        details.get("model_revision")
        or item.get("model_revision")
        or hf.get("revision")
        or ""
    )
    title = str(details.get("model_title") or item.get("title") or "")
    license_name = str(
        details.get("license_name")
        or hf.get("license_name")
        or item.get("license_name")
        or ""
    )
    license_status = str(
        details.get("license_status")
        or item.get("license_status")
        or hf.get("license_status")
        or ""
    )
    card_urls = http_urls([details.get("model_card_url")]) if details.get("model_card_url") else ()
    card_url = card_urls[0] if card_urls else model_card_url(repo)
    source_urls = http_urls(details.get("source_urls")) or http_urls(
        item.get("source_urls")
    )
    return {
        "title": title,
        "repo": repo,
        "revision": revision,
        "license_name": license_name,
        "license_status": license_status,
        "card_url": card_url,
        "source_links": [url for url in source_urls if url != card_url],
    }


def _fmt_ts(value: Any) -> str:
    text = str(value or "")
    if not text:
        return "unknown"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return parsed.strftime("%Y-%m-%d %H:%M")


def _base_context(request: HttpRequest, page: str) -> dict[str, Any]:
    status = _call("GET", "/api/status")
    gates = _call("GET", "/api/gates?status=pending").get("gates", [])
    discovery = _call("GET", "/api/items?stage=discovery").get("items", [])
    for gate in gates:
        details = gate.get("details")
        gate["details_text"] = (
            json.dumps(details, indent=2, sort_keys=True)
            if isinstance(details, dict) and details
            else ""
        )
        gate["model"] = _gate_model(gate)
        gate["model_card_url"] = gate["model"]["card_url"]
    for item in discovery:
        item["source_url"] = _source_url(item)
    return {
        "page": page,
        "status": status,
        "scheduler_paused": bool(status.get("scheduler_paused")),
        "pending_gates": gates,
        "gate_count": len(gates),
        "discovery_items": discovery,
        "discovery_count": len(discovery),
    }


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
    **extra: Any,
) -> HttpResponse:
    context = _base_context(request, page)
    context.update(extra)
    if form is not None:
        context["form"] = form
    if api_error:
        context["api_error"] = api_error
    return render(request, template, context, status=status)


def _next_target(request: HttpRequest, fallback: str) -> str:
    target = request.POST.get("next", "")
    return target if target.startswith("/board/") else fallback


# ---------------------------------------------------------------------------
# Read-only pages
# ---------------------------------------------------------------------------


def _render_board(
    request: HttpRequest, *, status: int = 200, form=None, api_error: str = ""
) -> HttpResponse:
    return _render(
        request,
        "board.html",
        "board",
        status=status,
        form=form,
        api_error=api_error,
        lanes=_call("GET", "/api/lanes").get("lanes", []),
        graph=_call("GET", "/api/graph"),
    )


def _render_fleet(
    request: HttpRequest, *, status: int = 200, form=None, api_error: str = ""
) -> HttpResponse:
    return _render(
        request,
        "fleet.html",
        "fleet",
        status=status,
        form=form,
        api_error=api_error,
        fleet=_call("GET", "/api/fleet"),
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


def gates_page(request):
    return _render(request, "gates.html", "gates")


def fleet_page(request):
    return _render_fleet(request)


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
    return _render(request, "shipped.html", "shipped", items=items)


def _receipt_display_state(receipt: dict[str, Any]) -> tuple[str, str]:
    if bool(receipt.get("measured")):
        return "measured", "ok"
    verdicts = f"{receipt.get('boot_verdict', '')} {receipt.get('oom_verdict', '')}".lower()
    if "fail" in verdicts:
        return "failed", "err"
    return "unmeasured", "warn"


def _pr_display_state(pr: dict[str, Any]) -> tuple[str, str]:
    if not pr.get("has_pr"):
        return "branch only", "warn"
    state = str(pr.get("pr_state") or "").strip().upper()
    if not state:
        return "state not cached", "warn"
    if state == "MERGED":
        return "merged", "ok"
    if state == "CLOSED":
        return "closed", "err"
    return state.lower(), "warn"


def receipts_page(request):
    receipts = _call("GET", "/api/receipts").get("receipts", [])
    counts = {"measured": 0, "failed": 0, "unmeasured": 0}
    for receipt in receipts:
        receipt["display_state"], receipt["badge_class"] = _receipt_display_state(receipt)
        counts[receipt["display_state"]] += 1
    prs = _call("GET", "/api/prs").get("prs", [])
    pr_counts = {"merged": 0, "branch only": 0, "state not cached": 0, "other": 0}
    for pr in prs:
        pr["display_state"], pr["badge_class"] = _pr_display_state(pr)
        pr_counts[pr["display_state"] if pr["display_state"] in pr_counts else "other"] += 1
    summary = (
        f"{len(receipts)} receipts ({counts['measured']} measured, "
        f"{counts['failed']} failed, {counts['unmeasured']} unmeasured) · "
        f"{len(prs)} PR rows ({pr_counts['merged']} merged, "
        f"{pr_counts['branch only']} branch only, "
        f"{pr_counts['state not cached']} state not cached, "
        f"{pr_counts['other']} other)"
    )
    return _render(
        request,
        "receipts.html",
        "receipts",
        receipts=receipts,
        prs=prs,
        summary=summary,
    )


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
    return JsonResponse(_call("GET", "/api/graph"))


def item_detail(request, item_id: str):
    return JsonResponse(_call("GET", f"/api/items/{quote(item_id)}"))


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


def item_action(request, item_id: str):
    if request.method != "POST":
        return redirect("board")
    form = forms.ItemActionForm(request.POST)
    if not form.is_valid():
        return _render_board(request, status=400, form=form, api_error=_form_error(form))
    action = form.cleaned_data["action"]
    reason = form.cleaned_data.get("reason") or f"web-ui:{action}"
    try:
        _call("POST", f"/api/items/{quote(item_id)}/{action}", {"reason": reason})
    except BoardAPIError as exc:
        return _render_board(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board"))


def gate_decide(request, gate_id: str):
    if request.method != "POST":
        return redirect("board_gates")
    form = forms.GateDecisionForm(request.POST)
    if not form.is_valid():
        return _render(
            request, "gates.html", "gates", status=400, form=form, api_error=_form_error(form)
        )
    decision = form.cleaned_data["decision"]
    try:
        _call(
            "POST",
            f"/api/gates/{quote(gate_id)}/{decision}",
            {"actor": "operator", "note": form.cleaned_data.get("note", "")},
        )
    except BoardAPIError as exc:
        return _render(
            request, "gates.html", "gates", status=400, form=form, api_error=exc.detail
        )
    return redirect(_next_target(request, "board_gates"))


def lease_create(request):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.LeaseReserveForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call(
            "POST",
            "/api/leases",
            {
                "node_ids": form.cleaned_data["node_ids"],
                "holder": form.cleaned_data["holder"],
                "ttl_s": form.cleaned_data["ttl_s"],
                "reason": form.cleaned_data["reason"],
            },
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


def fence_create(request):
    if request.method != "POST":
        return redirect("board_fleet")
    form = forms.FenceForm(request.POST)
    if not form.is_valid():
        return _render_fleet(request, status=400, form=form, api_error=_form_error(form))
    try:
        _call(
            "POST",
            "/api/fences",
            {
                "node_ids": form.cleaned_data["node_ids"],
                "workload": form.cleaned_data["workload"],
                "reason": form.cleaned_data["reason"],
            },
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
            {"lease_id": lease_id, "reason": reason, "force": True},
        )
    except BoardAPIError as exc:
        return _render_fleet(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board_fleet"))


def scheduler_toggle(request):
    if request.method != "POST":
        return redirect("board")
    try:
        status = _call("GET", "/api/status")
        path = (
            "/api/scheduler/resume"
            if status.get("scheduler_paused")
            else "/api/scheduler/pause"
        )
        _call("POST", path, {"actor": "operator"})
    except BoardAPIError as exc:
        return _render_board(request, status=400, api_error=exc.detail)
    return redirect(_next_target(request, "board"))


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
        return redirect("board")
    form = forms.DiscoveryRunForm(request.POST)
    if not form.is_valid():
        return _render_board(request, status=400, form=form, api_error=_form_error(form))
    hint = (form.cleaned_data.get("focus_hint") or "").strip()
    try:
        _call("POST", "/api/discovery/run", {"focus_hint": hint} if hint else {})
    except BoardAPIError as exc:
        return _render_board(request, status=400, form=form, api_error=exc.detail)
    return redirect(_next_target(request, "board"))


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
    resp = services.get_api().handle(request.method, request.get_full_path(), body)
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

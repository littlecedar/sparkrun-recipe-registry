"""URL routes: admin, health probe, index redirect, and the t9 board pages."""

from __future__ import annotations

from django.contrib import admin
from django.urls import path, re_path

from autofactory.webdjango import views

urlpatterns = [
    path("api/events", views.sse_events, name="api_events"),
    path("api/logs/stream", views.logs_sse, name="api_logs_stream"),
    path("api/logs/channels", views.logs_channel, name="api_logs_channels"),
    path("api/logs/health", views.logs_health, name="api_logs_health"),
    re_path(r"^api/", views.api_view, name="api"),
    path("", views.index, name="index"),
    path("healthz", views.healthz, name="healthz"),
    path("admin/", admin.site.urls),
    path("board/", views.board, name="board"),
    path("board/live/", views.board_live, name="board_live"),
    path("board/activity/", views.activity_page, name="board_activity"),
    path("board/gates/", views.gates_page, name="board_gates"),
    path("board/budget/", views.budget_page, name="board_budget"),
    path("board/storage/", views.storage_page, name="board_storage"),
    path("board/spend/daily/", views.daily_page, name="board_daily"),
    path("board/roles/", views.roles_page, name="board_roles"),
    path("board/roles/save/", views.roles_save, name="board_roles_save"),
    path("board/roles/refresh/", views.roles_refresh, name="board_roles_refresh"),
    path("board/budget/update/", views.budget_update, name="board_budget_update"),
    path("board/support/", views.technical_page, name="board_support"),
    path(
        "board/support/<str:gate_id>/<str:action>/",
        views.support_action,
        name="board_support_action",
    ),
    path(
        "board/support/items/<str:item_id>/<str:action>/",
        views.support_item_action,
        name="board_support_item_action",
    ),
    path("board/fleet/", views.fleet_page, name="board_fleet"),
    path("board/shipped/", views.shipped_page, name="board_shipped"),
    path("board/discovery/", views.discovery_page, name="board_discovery"),
    path(
        "board/discovery/track/",
        views.discovery_track_update,
        name="board_discovery_track_update",
    ),
    path(
        "board/discovery/sources/add/",
        views.discovery_source_add,
        name="board_discovery_source_add",
    ),
    path(
        "board/discovery/sources/<str:source_id>/remove/",
        views.discovery_source_remove,
        name="board_discovery_source_remove",
    ),
    path("board/receipts/", views.receipts_page, name="board_receipts"),
    path(
        "board/pull-requests/",
        views.pull_requests_page,
        name="board_pull_requests",
    ),
    path("board/scheduled/", views.scheduled_page, name="board_scheduled"),
    path("board/watch/", views.watch_page, name="board_watch"),
    path("board/watch/run/", views.watch_run, name="board_watch_run"),
    path(
        "board/watch/<path:key>/escalate/",
        views.watch_escalate,
        name="board_watch_escalate",
    ),
    path(
        "board/scheduled/<str:name>/run/",
        views.scheduled_run,
        name="board_scheduled_run",
    ),
    path(
        "board/scheduled/<str:name>/toggle/",
        views.scheduled_toggle,
        name="board_scheduled_toggle",
    ),
    path(
        "board/scheduled/<str:name>/update/",
        views.scheduled_schedule,
        name="board_scheduled_update",
    ),
    path("board/receipts/refresh/", views.receipts_refresh, name="receipts-refresh"),
    path("board/prs/<str:number>/merge/", views.board_pr_merge, name="board_pr_merge"),
    path("board/graph/", views.board_graph, name="board_graph"),
    path("board/events/", views.board_events, name="board_events"),
    path("board/export/", views.export_view, name="board_export"),
    path("board/items/create/", views.item_create, name="board_item_create"),
    path("board/items/<str:item_id>/detail/", views.item_detail, name="board_item_detail"),
    path(
        "board/items/<str:item_id>/conversation/",
        views.board_resolver_conversation,
        name="board_resolver_conversation",
    ),
    path("board/items/<str:item_id>/action/", views.item_action, name="board_item_action"),
    path("board/items/<str:item_id>/budget/", views.board_item_budget, name="board_item_budget"),
    path("board/lanes/", views.lanes_page, name="board_lanes"),
    path("board/lanes/create/", views.lane_create, name="board_lane_create"),
    path(
        "board/dependencies/create/",
        views.dependency_create,
        name="board_dependency_create",
    ),
    path("board/gates/<str:gate_id>/decide/", views.gate_decide, name="board_gate_decide"),
    path(
        "board/gates/<str:gate_id>/technical/",
        views.gate_technical,
        name="board_gate_technical",
    ),
    path(
        "board/gates/autonomy/",
        views.board_gate_autonomy,
        name="board_gate_autonomy",
    ),
    path("board/leases/create/", views.lease_create, name="board_lease_create"),
    path(
        "board/leases/<str:lease_id>/release/",
        views.lease_release,
        name="board_lease_release",
    ),
    path(
        "board/leases/<str:lease_id>/kill/",
        views.lease_kill,
        name="board_lease_kill",
    ),
    path("board/fences/create/", views.fence_create, name="board_fence_create"),
    path(
        "board/fences/<str:lease_id>/unfence/",
        views.fence_unfence,
        name="board_fence_unfence",
    ),
    path(
        "board/fences/<str:lease_id>/edit/",
        views.fence_edit,
        name="board_fence_edit",
    ),
    path(
        "board/fences/<str:lease_id>/cutover/",
        views.fence_cutover,
        name="board_fence_cutover",
    ),
    path("board/gaps/create/", views.gap_create, name="board_gap_create"),
    path(
        "board/gaps/<str:gap_id>/cancel/",
        views.gap_cancel,
        name="board_gap_cancel",
    ),
    path("board/scheduler/toggle/", views.scheduler_toggle, name="board_scheduler_toggle"),
    path("board/fleet/probe/", views.fleet_probe, name="board_fleet_probe"),
    path("board/discovery/run/", views.discovery_run, name="board_discovery_run"),
]

handler404 = "autofactory.webdjango.views.board_route_not_found"
handler500 = "autofactory.webdjango.views.board_server_error"

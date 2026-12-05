"""Read-only admin; gate decisions go through ``FactoryAPI`` and nothing else."""

from __future__ import annotations

from django.contrib import admin, messages

from autofactory.webdjango.models import Gate, Item, Lease, Node, Receipt
from autofactory.webdjango.views import get_factory_api


class ReadOnlyAdmin(admin.ModelAdmin):
    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        raise NotImplementedError("factory.db is written only through FactoryDB")

    def delete_model(self, request, obj):
        raise NotImplementedError("factory.db is written only through FactoryDB")

    def delete_queryset(self, request, queryset):
        raise NotImplementedError("factory.db is written only through FactoryDB")


@admin.register(Item)
class ItemAdmin(ReadOnlyAdmin):
    list_display = ("id", "kind", "title", "stage", "status", "updated_at")
    list_filter = ("track", "kind", "stage", "status", "license_status")
    search_fields = ("id", "title", "model_repo", "target_lane")


@admin.register(Node)
class NodeAdmin(ReadOnlyAdmin):
    list_display = ("node_id", "role", "health", "mem_avail_pct", "beegfs_ok", "last_probed_at")
    list_filter = ("role", "health")
    search_fields = ("node_id",)


@admin.register(Lease)
class LeaseAdmin(ReadOnlyAdmin):
    list_display = ("id", "item_id", "holder", "purpose", "permanent", "acquired_at", "released_at")
    list_filter = ("purpose", "permanent")
    search_fields = ("id", "item_id", "holder", "window_name")


@admin.register(Receipt)
class ReceiptAdmin(ReadOnlyAdmin):
    list_display = ("id", "item_id", "recipe_path", "boot_verdict", "measured", "created_at")
    list_filter = ("boot_verdict", "oom_verdict", "measured")
    search_fields = ("id", "item_id", "recipe_path", "sparkrun_task_id")


_DECISIONS = {"approve": "approved", "reject": "rejected", "defer": "deferred"}


@admin.register(Gate)
class GateAdmin(ReadOnlyAdmin):
    list_display = ("id", "item_id", "gate_type", "status", "requested_at", "resolved_by")
    list_filter = ("gate_type", "status")
    search_fields = ("id", "item_id", "summary")
    actions = ("approve_gate", "reject_gate", "defer_gate")

    def _decide(self, request, queryset, decision):
        api = get_factory_api()
        actor = request.user.get_username()
        for gate in queryset:
            resp = api.handle(
                "POST",
                f"/api/gates/{gate.pk}/{decision}",
                {"actor": actor, "note": ""},
            )
            if resp.status == 200:
                messages.success(request, f"Gate {gate.pk} {_DECISIONS[decision]}.")
            else:
                detail = resp.body.get("detail") if isinstance(resp.body, dict) else resp.body
                messages.error(request, f"Gate {gate.pk}: {detail}")

    @admin.action(description="Approve selected gates")
    def approve_gate(self, request, queryset):
        self._decide(request, queryset, "approve")

    @admin.action(description="Reject selected gates")
    def reject_gate(self, request, queryset):
        self._decide(request, queryset, "reject")

    @admin.action(description="Defer selected gates")
    def defer_gate(self, request, queryset):
        self._decide(request, queryset, "defer")

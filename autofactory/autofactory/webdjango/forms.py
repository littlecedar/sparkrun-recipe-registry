"""Plain Django forms for the operator board; validation mirrors the JSON API."""

from __future__ import annotations

from django import forms

from autofactory import gates
from autofactory.db import validate_lane_name


class _NodePicksForm(forms.Form):
    """One checkbox per live fleet node; choices are supplied per request.

    The JSON API still refuses unknown, duplicate, and held nodes on its own,
    so this form stays a strict client of the same node list.
    """

    node_ids = forms.MultipleChoiceField(widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, nodes=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["node_ids"].choices = list(nodes or [])

    def clean_node_ids(self) -> list[str]:
        node_ids = self.cleaned_data["node_ids"]
        if len(set(node_ids)) != len(node_ids):
            raise forms.ValidationError("node ids must not repeat")
        return node_ids


class SchedulerToggleForm(forms.Form):
    reason = forms.CharField(max_length=500, strip=True)


class ItemCreateForm(forms.Form):
    title = forms.CharField(max_length=200)
    model_repo = forms.CharField(max_length=200, required=False)
    track = forms.ChoiceField(choices=(("production", "production"), ("support", "support")))
    source = forms.ChoiceField(choices=(("operator", "operator"), ("maintenance", "maintenance")))
    target_lane = forms.CharField(max_length=64, required=False)
    node_cost = forms.IntegerField(min_value=1, max_value=6, initial=1)
    priority_tier = forms.IntegerField(min_value=1, max_value=99, initial=10)

    def clean_title(self) -> str:
        title = self.cleaned_data["title"].strip()
        if not title:
            raise forms.ValidationError("item title must be non-empty")
        return title


class LaneCreateForm(forms.Form):
    lane_name = forms.CharField(max_length=64)

    def clean_lane_name(self) -> str:
        try:
            return validate_lane_name(self.cleaned_data["lane_name"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


class DependencyForm(forms.Form):
    blocker_id = forms.CharField(max_length=200)
    blocked_id = forms.CharField(max_length=200)


class GateDecisionForm(forms.Form):
    decision = forms.ChoiceField(
        choices=(
            ("approve", "approve"),
            ("reject", "reject"),
            ("defer", "defer"),
            ("ship", "ship"),
            ("retire", "retire"),
            ("other", "other"),
        )
    )
    note = forms.CharField(max_length=2000, required=False)
    instruction = forms.CharField(max_length=4000, required=False)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("decision") == "other" and not str(cleaned.get("instruction") or "").strip():
            self.add_error("instruction", "an instruction is required when delegating with other")
        return cleaned


class LeaseReserveForm(_NodePicksForm):
    holder = forms.CharField(max_length=100, initial="operator")
    ttl_s = forms.IntegerField(min_value=60, initial=3600)
    reason = forms.CharField(max_length=500, initial="manual reservation")


class ReleaseForm(forms.Form):
    reason = forms.CharField(max_length=500, required=False)


class FenceForm(_NodePicksForm):
    workload = forms.CharField(max_length=200)
    reason = forms.CharField(max_length=500)
    # Optional typed workload record: what a gap must stop and restart.
    workload_kind = forms.ChoiceField(
        choices=(("", "none"), ("sparkrun", "sparkrun"), ("systemd", "systemd"),
                 ("container", "container")),
        required=False,
    )
    workload_name = forms.CharField(max_length=200, required=False)
    workload_stop = forms.CharField(max_length=500, required=False)
    workload_gone_check = forms.CharField(max_length=500, required=False)
    workload_start = forms.CharField(max_length=500, required=False)
    workload_healthy_check = forms.CharField(max_length=500, required=False)
    workload_port = forms.IntegerField(required=False, min_value=1, max_value=65535)

    def workload_spec(self) -> dict[str, object] | None:
        kind = str(self.cleaned_data.get("workload_kind") or "").strip()
        if not kind:
            return None
        return {
            "kind": kind,
            "name": str(self.cleaned_data.get("workload_name") or "").strip(),
            "stop": str(self.cleaned_data.get("workload_stop") or "").strip(),
            "gone_check": str(self.cleaned_data.get("workload_gone_check") or "").strip(),
            "start": str(self.cleaned_data.get("workload_start") or "").strip(),
            "healthy_check": str(
                self.cleaned_data.get("workload_healthy_check") or ""
            ).strip(),
            **(
                {"port": self.cleaned_data["workload_port"]}
                if self.cleaned_data.get("workload_port")
                else {}
            ),
        }


class GapForm(forms.Form):
    """Schedule a window on one fence; the API re-validates everything fail-closed."""

    fence_lease_id = forms.CharField(max_length=200)
    start = forms.CharField(max_length=40)
    end = forms.CharField(max_length=40)
    days = forms.CharField(max_length=40, required=False)
    recur_start = forms.CharField(max_length=5, required=False)
    recur_end = forms.CharField(max_length=5, required=False)
    timezone = forms.CharField(max_length=64, required=False)
    until = forms.CharField(max_length=40, required=False)
    reason = forms.CharField(max_length=500)


class GapCancelForm(forms.Form):
    reason = forms.CharField(max_length=500)


class DiscoveryRunForm(forms.Form):
    focus_hint = forms.CharField(max_length=200, required=False)


class ItemActionForm(forms.Form):
    action = forms.ChoiceField(
        choices=(
            ("promote", "promote"),
            ("advance", "advance"),
            ("retry", "retry"),
            ("park", "park"),
            ("cancel", "cancel"),
            ("stop-troubleshooting", "stop-troubleshooting"),
        )
    )
    reason = forms.CharField(max_length=500, required=False)


class SupportClarifyForm(forms.Form):
    text = forms.CharField(max_length=4000, required=False)

    def clean_text(self) -> str:
        text = self.cleaned_data["text"].strip()
        if not text:
            raise forms.ValidationError("clarification text must be non-empty")
        return text


class SupportCancelForm(forms.Form):
    reason = forms.CharField(max_length=500, required=False)

    def clean_reason(self) -> str:
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("a one-line reason is required to cancel support")
        return reason


class TechnicalActionForm(forms.Form):
    """The tier-3 technical form; choices come from the one action model."""

    action = forms.ChoiceField(
        choices=tuple((action["id"], action["label"]) for action in gates.TECHNICAL_ACTIONS)
    )
    instruction = forms.CharField(max_length=4000, required=False)
    reason = forms.CharField(max_length=500, required=False)

    def clean(self):
        cleaned = super().clean()
        action = cleaned.get("action")
        if action == "retry" and not str(cleaned.get("instruction") or "").strip():
            self.add_error("instruction", "retry needs an instruction for the next turn")
        if action in {"park", "retire"} and not str(cleaned.get("reason") or "").strip():
            self.add_error("reason", f"{action} needs a reason")
        return cleaned


class SupportEscalateForm(forms.Form):
    reason = forms.CharField(max_length=2000, required=False)

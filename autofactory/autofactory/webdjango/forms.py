"""Plain Django forms for the operator board; validation mirrors the JSON API."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms

from autofactory import gates
from autofactory.db import validate_lane_name
from autofactory.gaps import GAP_MIN_WINDOW_S

# The gap store takes absolute instants; the browser's pickers have no zone, so
# every naive value is read in this one and the page says so.
GAP_DEFAULT_TZ = "America/Detroit"
GAP_WEEKDAYS = (
    ("0", "Mon"),
    ("1", "Tue"),
    ("2", "Wed"),
    ("3", "Thu"),
    ("4", "Fri"),
    ("5", "Sat"),
    ("6", "Sun"),
)
_GAP_WEEKDAY_NAMES = dict(GAP_WEEKDAYS)
GAP_TZ_COMMON = (
    "America/Detroit",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "UTC",
    "Europe/London",
    "Europe/Berlin",
    "Asia/Tokyo",
    "Australia/Sydney",
)
# A refused API write names a stable reason; put it back on the field it came
# from.  Anything unmapped stays a page-level message.
GAP_API_ERROR_FIELDS = {
    "window-too-short": "end",
    "end-not-after-start": "end",
    "anchor-mismatch": "first_date",
    "bad-timezone": "timezone",
    "incomplete-recurrence": "days",
    "bad-weekday": "days",
    "bad-time": "start_time",
    "bad-window": "start",
    "missing-window": "start",
    "bad-until": "until",
    "no-reason": "reason",
}


def _gap_zone(name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def gap_hhmm(value: str) -> int | None:
    parts = (value or "").strip().split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _gap_clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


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
            ("retest", "retest"),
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
    # The daemon decides whether removal needs it; the board only renders it.
    confirm = forms.BooleanField(required=False)


class AxeForm(forms.Form):
    """One required reason for the operator's Axe action."""

    reason = forms.CharField(max_length=500)

    def clean_reason(self) -> str:
        reason = str(self.cleaned_data["reason"] or "").strip()
        if not reason:
            raise forms.ValidationError("a reason is required to axe this target")
        return reason


class FenceForm(_NodePicksForm):
    workload = forms.CharField(max_length=200, required=False)
    # A shipped recipe from sparkrun's catalog; the daemon derives the record.
    recipe = forms.CharField(max_length=300, required=False)
    # The sparkrun cluster the derived launch must name; required with a recipe.
    cluster = forms.CharField(max_length=100, required=False)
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

    def clean(self):
        cleaned = super().clean()
        recipe = str(cleaned.get("recipe") or "").strip()
        if not str(cleaned.get("workload") or "").strip() and not recipe:
            self.add_error("workload", "name the workload or pick a shipped recipe")
        if recipe and not str(cleaned.get("cluster") or "").strip():
            self.add_error(
                "cluster",
                "a recipe fence must name its sparkrun cluster, or the launch "
                "would fan out on an anonymous cluster",
            )
        return cleaned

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


class FenceCutoverForm(forms.Form):
    """Record a shipped recipe replacement, then apply it now or at the next gap."""

    recipe = forms.CharField(max_length=300)
    cluster = forms.CharField(max_length=100)
    apply = forms.ChoiceField(choices=(("next_gap", "Next Gap"), ("now", "Now")))
    reason = forms.CharField(max_length=500, initial="record a recipe replacement")


class FenceEditForm(forms.Form):
    """Amend a fence's recorded workload name and commands; the hold is not a field."""

    name = forms.CharField(max_length=200)
    start_command = forms.CharField(max_length=2000)
    stop_command = forms.CharField(max_length=2000)
    gone_check = forms.CharField(max_length=2000)
    healthy_check = forms.CharField(max_length=2000)
    reason = forms.CharField(max_length=500, initial="amend recorded workload")


class GapForm(forms.Form):
    """Book a window on one fence from pickers; the API re-validates fail-closed.

    ``clean()`` turns the human fields into the store's absolute contract
    (``start_at``/``end_at`` plus optional recurrence) in ``self.body``, and the
    plain-English preview in ``self.preview_text`` comes from those same values.
    """

    fence_lease_id = forms.CharField(max_length=200)
    mode = forms.ChoiceField(
        choices=(("once", "One window"), ("weekly", "Repeats weekly")),
        required=False,
    )
    start = forms.CharField(max_length=40, required=False)  # datetime-local
    end = forms.CharField(max_length=40, required=False)
    days = forms.MultipleChoiceField(choices=GAP_WEEKDAYS, required=False)
    start_time = forms.CharField(max_length=5, required=False)
    end_time = forms.CharField(max_length=5, required=False)
    timezone = forms.CharField(max_length=64, required=False)
    first_date = forms.CharField(max_length=10, required=False)
    until = forms.CharField(max_length=10, required=False)
    reason = forms.CharField(max_length=120)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.start_at: float = 0.0
        self.end_at: float = 0.0
        self.preview_text = ""
        self.body: dict[str, object] = {}

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("mode") or "once"
        cleaned["mode"] = mode
        if cleaned.get("reason"):
            cleaned["reason"] = cleaned["reason"].strip()
        if mode == "once":
            self._clean_once(cleaned)
        else:
            self._clean_weekly(cleaned)
        return cleaned

    def _clean_once(self, cleaned) -> None:
        tz = ZoneInfo(GAP_DEFAULT_TZ)
        start = self._parse_local("start", cleaned.get("start"), tz)
        end = self._parse_local("end", cleaned.get("end"), tz)
        if start is None or end is None:
            return
        self.start_at, self.end_at = start.timestamp(), end.timestamp()
        if not self._window_ok("end", self.start_at, self.end_at):
            return
        finish = (
            end.strftime("%H:%M")
            if end.date() == start.date()
            else end.strftime("%a %d %b %H:%M")
        )
        self.preview_text = (
            f"One window, {start.strftime('%a %d %b %H:%M')}–{finish} {GAP_DEFAULT_TZ}"
        )
        self.body = self._base_body(cleaned)

    def _clean_weekly(self, cleaned) -> None:
        tz_name = str(cleaned.get("timezone") or "").strip() or GAP_DEFAULT_TZ
        tz = _gap_zone(tz_name)
        if tz is None:
            self.add_error("timezone", "pick a timezone from the list")
            return
        cleaned["timezone"] = tz_name

        days: list[int] = []
        for raw in cleaned.get("days") or []:
            day = int(raw) if str(raw).isdigit() else -1
            if 0 <= day <= 6 and day not in days:
                days.append(day)
        days.sort()
        if not days:
            self.add_error("days", "pick at least one weekday")
        cleaned["days"] = days

        start_min = gap_hhmm(str(cleaned.get("start_time") or ""))
        end_min = gap_hhmm(str(cleaned.get("end_time") or ""))
        if start_min is None:
            self.add_error("start_time", "use HH:MM, e.g. 18:00")
        if end_min is None:
            self.add_error("end_time", "use HH:MM, e.g. 19:00")

        first = self._parse_date("first_date", cleaned.get("first_date"))
        until = self._parse_date("until", cleaned.get("until"))
        if not days or first is None or start_min is None or end_min is None:
            return
        day = next(
            (first + timedelta(days=offset) for offset in range(7)
             if (first + timedelta(days=offset)).weekday() in days),
            None,
        )
        if day is None:
            self.add_error("days", "pick at least one weekday")
            return
        if until is not None and until < day:
            self.add_error("until", "the last date must be on or after the first window")
            return
        start = datetime.combine(day, time(start_min // 60, start_min % 60, tzinfo=tz))
        end_day = day + timedelta(days=1) if end_min <= start_min else day
        end = datetime.combine(end_day, time(end_min // 60, end_min % 60, tzinfo=tz))
        self.start_at, self.end_at = start.timestamp(), end.timestamp()
        if not self._window_ok("end_time", self.start_at, self.end_at):
            return
        body = self._base_body(cleaned)
        body.update(
            {
                "weekdays": days,
                "recur_start": _gap_clock(start_min),
                "recur_end": _gap_clock(end_min),
                "timezone": tz_name,
            }
        )
        if until is not None:
            body["recur_until"] = datetime.combine(
                until, time(23, 59, 59, tzinfo=tz)
            ).timestamp()
        self.body = body
        span = f"{_gap_clock(start_min)}–{_gap_clock(end_min)}"
        if end_min <= start_min:
            span += " (ends next day)"
        preview = (
            f"Every {', '.join(_GAP_WEEKDAY_NAMES[str(day)] for day in days)} "
            f"{span} {tz_name}, first on {day.strftime('%d %b')}"
        )
        if until is not None:
            preview += f", until {until.strftime('%d %b')}"
        self.preview_text = preview

    def _parse_local(self, field: str, value: object, tz: ZoneInfo) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            self.add_error(field, "pick a date and time")
            return None
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            self.add_error(field, "use the date/time picker, e.g. 2030-01-01T18:00")
            return None
        return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=tz)

    def _parse_date(self, field: str, value: object) -> date | None:
        text = str(value or "").strip()
        if not text:
            if field == "until":
                return None
            self.add_error(field, "pick the first window date")
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            self.add_error(field, "use the date picker, e.g. 2030-01-15")
            return None

    def _window_ok(self, field: str, start_at: float, end_at: float) -> bool:
        if end_at <= start_at:
            self.add_error(field, "the end must be after the start")
            return False
        if end_at - start_at < GAP_MIN_WINDOW_S:
            self.add_error(field, "a window must be at least 5 minutes")
            return False
        return True

    def _base_body(self, cleaned) -> dict[str, object]:
        return {
            "fence_lease_id": str(cleaned.get("fence_lease_id") or "").strip(),
            "start_at": self.start_at,
            "end_at": self.end_at,
            "reason": str(cleaned.get("reason") or "").strip(),
            "creator": "web-ui",
        }



class GapCancelForm(forms.Form):
    reason = forms.CharField(max_length=500)


class DiscoveryRunForm(forms.Form):
    """One box: a prompt, URLs, or both. The runtime extracts the URLs."""

    context = forms.CharField(max_length=4000, required=True, strip=True)


REVIEW_CONTEXT_MAX = 2000


class DiscoveryReviewForm(forms.Form):
    """The card's review request: the operator's context, capped rather than refused."""

    context = forms.CharField(required=False)

    def clean_context(self) -> str:
        return str(self.cleaned_data.get("context") or "")[:REVIEW_CONTEXT_MAX]


TRACK_STAGE_CHOICES = (("intake_new", "intake_new"), ("intake_repin", "intake_repin"))
TRACK_KINDS = ("model", "runtime", "combo")


class DiscoveryTrackForm(forms.Form):
    """One intake stage's policy: the same body ``PUT /api/discovery/track`` takes.

    Every field posts on submit, so the form is a full policy for the stage, not
    a partial patch; the API still validates each value with its own bounds.
    """

    stage = forms.ChoiceField(choices=TRACK_STAGE_CHOICES)
    enabled = forms.BooleanField(required=False)
    min_interval_s = forms.FloatField(required=False, min_value=0)
    per_tick = forms.IntegerField(required=False, min_value=0)
    per_day = forms.IntegerField(required=False, min_value=0)
    max_in_flight = forms.IntegerField(required=False, min_value=0)
    min_age_s = forms.FloatField(required=False, min_value=0)
    kinds = forms.MultipleChoiceField(
        required=False, choices=[(kind, kind) for kind in TRACK_KINDS]
    )

    def policy(self) -> dict[str, Any]:
        data = self.cleaned_data
        policy: dict[str, Any] = {"enabled": bool(data.get("enabled"))}
        for key in ("min_interval_s", "per_tick", "per_day", "max_in_flight", "min_age_s"):
            if data.get(key) is not None:
                policy[key] = data[key]
        if data["stage"] == "intake_new":
            policy["kinds"] = list(data.get("kinds") or [])
        return policy



class ItemActionForm(forms.Form):
    action = forms.ChoiceField(
        choices=(
            ("promote", "promote"),
            ("advance", "advance"),
            ("retry", "retry"),
            ("park", "park"),
            ("cancel", "cancel"),
            ("kill", "kill"),
            ("stop-troubleshooting", "stop-troubleshooting"),
        )
    )
    reason = forms.CharField(max_length=500, required=False)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("action") == "kill" and not str(
            cleaned.get("reason") or ""
        ).strip():
            self.add_error("reason", "a reason is required to axe/retire this item")
        return cleaned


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

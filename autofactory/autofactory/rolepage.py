"""Rows and option lists shared by the roles web page and the terminal screen.

Both surfaces read one ``/api/roles`` report; only the widget differs. The page
offers the non-empty ``inherit`` sentinel first, then ``@slot`` options labelled
with the concrete model, then any value already chosen but absent from the slot
list (so a save still works on an unreadable list). ``document`` drops the
sentinel, so the API still sees an absent key for an inherited row.
"""

from __future__ import annotations

from typing import Any

from autofactory.roles import (
    CONVERSATION_DEFAULT_MAX_BYTES,
    CONVERSATION_MAX_BYTES,
    CONVERSATION_MIN_BYTES,
    GLOBAL_ONLY,
    ROLE_TRACKS,
)

TRACK_LABELS = {"production": "production", "support": "technical support"}

# A non-empty value for the "inherit" choice: a required <select> rejects "".
INHERIT = "inherit"


def step_label(step: str) -> str:
    return step.replace("_", " ").capitalize()


def configured_values(report: dict[str, Any]) -> list[str]:
    choices = report.get("choices") or {}
    values = [str(choices.get("default") or "")]
    for name in ROLE_TRACKS:
        values.append(str((choices.get("track") or {}).get(name) or ""))
    for step in [*sum(ROLE_TRACKS.values(), ()), *GLOBAL_ONLY]:
        values.append(str((choices.get("stage") or {}).get(step) or ""))
    return [value for value in values if value]


def choice(value: Any) -> str:
    """A stored choice, or the sentinel when the row inherits."""
    return str(value or "") or INHERIT


def options(report: dict[str, Any]) -> list[dict[str, str]]:
    catalog = (report.get("catalog") or {}).get("slots") or []
    known: set[str] = set()
    out = [{"value": INHERIT, "label": "inherit"}]
    for slot in sorted(
        (str(raw.get("slot") or ""), str(raw.get("model") or ""))
        for raw in catalog
        if isinstance(raw, dict) and raw.get("slot")
    ):
        known.add(slot[0])
        out.append({"value": slot[0], "label": f"{slot[0]} — {slot[1]}" if slot[1] else slot[0]})
    for value in configured_values(report):
        if value not in known:
            known.add(value)
            out.append({"value": value, "label": f"{value} — configured"})
    return out


def sections(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Three sections; one stream-default row ahead of each stream's steps."""
    choices = report.get("choices") or {}
    resolved = report.get("stages") or {}
    file_track = choices.get("track") or {}
    file_stage = choices.get("stage") or {}

    def step_row(step: str, label: str = "") -> dict[str, str]:
        row = resolved.get(step) or {}
        return {
            "field": f"stage.{step}",
            "label": label or step_label(step),
            "value": choice(file_stage.get(step)),
            "effective": str(row.get("slot") or ""),
            "source": str(row.get("source") or ""),
        }

    out: list[dict[str, Any]] = []
    for name, steps in ROLE_TRACKS.items():
        rows = [
            {
                "field": f"track.{name}",
                "label": f"{TRACK_LABELS[name]} default",
                "value": choice(file_track.get(name)),
                "effective": "",
                "source": "",
            }
        ]
        rows += [step_row(step) for step in steps]
        out.append({"label": f"{TRACK_LABELS[name]} stream", "rows": rows})
    shared = [
        {
            "field": "default",
            "label": "Global default",
            "value": choice(choices.get("default")),
            "effective": "",
            "source": "",
        }
    ]
    shared += [step_row(step) for step in GLOBAL_ONLY]
    out.append({"label": "Shared, no stream", "rows": shared})
    return out


def settings_row(report: dict[str, Any]) -> dict[str, Any]:
    """The resolver conversation cap row: stored bytes, or the shipped default."""
    return {
        "field": "conversation_max_bytes",
        "label": "Resolver conversation cap (bytes)",
        "value": str(
            report.get("conversation_max_bytes") or CONVERSATION_DEFAULT_MAX_BYTES
        ),
        "min": CONVERSATION_MIN_BYTES,
        "max": CONVERSATION_MAX_BYTES,
    }


def document(fields: dict[str, Any]) -> dict[str, Any]:
    """Turn submitted ``field -> selection`` pairs into a roles document."""
    doc: dict[str, Any] = {}
    for field, raw in fields.items():
        value = str(raw or "").strip()
        if not value or value == INHERIT:
            continue
        if field == "conversation_max_bytes":
            doc[field] = int(value)
            continue
        if field == "default":
            doc["default"] = value
            continue
        key, _, name = field.partition(".")
        if key in {"track", "stage"} and name:
            doc.setdefault(key, {})[name] = value
    return doc

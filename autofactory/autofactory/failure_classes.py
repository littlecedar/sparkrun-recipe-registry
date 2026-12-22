"""The technical failure classes and the instruction each one carries.

One table is shared by gate creation, support escalation, runtime triage and the
watch pass, so a class name and its repair instruction never drift between the
producer that names a failure and the turn that fixes it.  ``CLASSES`` order is
the match order: a truncated payload that also mentions a rebase is a truncation
first, because repairing the workspace is what makes the rebase readable.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


@dataclass(frozen=True)
class FailureClass:
    """One named technical failure and the stored-state repair it needs."""

    name: str
    patterns: tuple[str, ...]
    instruction: str
    reset_workspace: bool = False
    clear_merge_fix_head: bool = False
    backoff_s: float = 0.0


CLASSES: tuple[FailureClass, ...] = (
    FailureClass(
        "truncated_finish_payload",
        (
            r"truncat",
            r"unterminated (json|string|payload)",
            r"finish payload",
            r"incomplete (json|payload)",
        ),
        "Start from a fresh workspace and emit one complete JSON object.",
        reset_workspace=True,
    ),
    FailureClass(
        "stale_pr_head",
        (
            r"stale_pr_head",
            r"stale (pr )?head",
            r"expected head",
            r"remote head",
            r"head .*does not match",
        ),
        "Clear the stored PR head and fetch the live head before re-emitting.",
        clear_merge_fix_head=True,
    ),
    FailureClass(
        "sqlite_write_lock",
        (
            r"sqlite_write_lock",
            r"database is locked",
            r"sqlite.*\block\b",
            r"write lock",
        ),
        "Back off 120s, then fix the BEGIN IMMEDIATE contention before retrying.",
        backoff_s=120.0,
    ),
    FailureClass(
        "benchmark_instrument_mismatch",
        (
            r"benchmark_instrument_mismatch",
            r"instrument.*mismatch",
            r"mismatch.*instrument",
            r"recipe model",
        ),
        "Read the recipe's model and revision, then rebind the benchmark instrument to them.",
    ),
    FailureClass(
        "benchmark_timeout",
        (
            r"benchmark_timeout",
            r"ssh (?:command|transfer) timed out after",
            r"benchmark timeout",
            r"remote cleanup[=: ]+(?:alive|unverified|no_probe)\b",
            r"remote cleanup (?:alive|unverified|no_probe)\b",
        ),
        "Verify the remote benchmark process group is dead from its marker "
        "directory, boot id and starttime (TERM -> KILL, confirmed cleanup state), "
        "then inspect the timeout/transport error and stderr tail; retry only "
        "after cleanup is confirmed and the sparkrun benchmark lock is free.",
    ),
    FailureClass(
        "quality_transport_error",
        (
            r"transport/HTTP error",
            r"\bHTTP 4\d\d\b",
            r"transport error",
        ),
        "Re-run the tools leg against the live endpoint; an HTTP 400 there is a "
        "client flag mismatch (--enable-auto-tool-choice / --tool-call-parser), "
        "not a model failure.",
    ),
    FailureClass(
        "bad_stored_ref",
        (
            r"bad_stored_ref",
            r"bad (stored )?ref",
            r"invalid ref",
            r"unknown ref",
            r"could not resolve (ref|revision)",
        ),
        "Replace the stored value with the bare package or ref.",
    ),
    FailureClass(
        "rebase_conflict",
        (
            r"rebase_conflict",
            r"base_sync_conflict",
            r"rebase.*conflict",
            r"conflict.*rebase",
            r"conflict \(content\)",
        ),
        "Write the resolution into the workspace and re-emit the payload.",
    ),
    FailureClass(
        "probe_in_attention_path",
        (
            r"probe_in_attention_path",
            r"probe.*attention",
            r"attention.*probe",
        ),
        "Remove the probe from the attention path.",
    ),
    FailureClass(
        "dependency_version",
        (
            r"dependency_version",
            r"dependency.*version",
            r"version conflict",
            r"incompatible version",
        ),
        "Pin the working dependency version.",
    ),
    FailureClass(
        "triage_turn_timeout",
        (
            r"triage_turn_timeout",
            r"triage turn failed",
            r"triage turn timed out",
        ),
        "Back off, then re-run the stage without triage: the triage turn itself "
        "timed out or could not run.",
        backoff_s=300.0,
    ),
    FailureClass(
        "loop_bound",
        (
            r"loop_bound",
            r"episode bound",
            r"loop bound",
            r"bound reached",
        ),
        "Retry with a narrower plan, park, or retire; the episode bound is spent.",
    ),
    FailureClass(
        "storage_pool",
        (
            r"storage_pool",
            r"storage-refused",
            r"pool is over",
            r"over-budget",
            r"unpaired-bytes",
            r"unpaired-models",
            r"size-unknown",
            r"unmeasurable",
            r"policy-invalid",
            r"storage-blocked",
        ),
        "Free pool bytes before retrying: `autofactory storage status` shows the "
        "pool, the sentinel and the node floors, and the retirement batch records "
        "each removal (`autofactory storage free --receipt retire:<arm>@<sha>`); "
        "if the pool must grow, raise the cap deliberately in storage-budget.json. "
        "This is an environment condition, never a code repair.",
    ),
)

_COMPILED: dict[str, tuple[re.Pattern[str], ...]] = {
    cls.name: tuple(re.compile(pattern, re.IGNORECASE) for pattern in cls.patterns)
    for cls in CLASSES
}

_BY_NAME: dict[str, FailureClass] = {cls.name: cls for cls in CLASSES}
_STACK_RE = re.compile(r"Traceback \(most recent call last\):.*", re.DOTALL)


def classify(*texts: Any) -> FailureClass | None:
    """The first class whose pattern matches any of the failure texts."""
    haystack = " ".join(str(text or "") for text in texts).strip()
    if not haystack:
        return None
    for cls in CLASSES:
        if any(pattern.search(haystack) for pattern in _COMPILED[cls.name]):
            return cls
    return None


def by_name(name: str) -> FailureClass | None:
    return _BY_NAME.get(str(name or "").strip())


def instruction_for(*texts: Any) -> str:
    """The repair instruction for the matching class; empty when unknown."""
    cls = classify(*texts)
    return cls.instruction if cls is not None else ""


def _sentence(text: Any) -> str:
    """One plain sentence: no JSON, no stack trace, no SQLite module name."""
    clean = _STACK_RE.sub("", str(text or ""))
    clean = clean.replace("{", "").replace("}", "").replace("`", "")
    clean = re.sub(r"sqlite3?", "the database", clean, flags=re.IGNORECASE)
    clean = re.sub(r"Traceback", "error", clean, flags=re.IGNORECASE)
    clean = " ".join(clean.split())
    if not clean:
        return ""
    return clean if clean.endswith((".", "!", "?")) else f"{clean}."


def owner_story(*, what: str, tried: str = "", decide: str = "") -> str:
    """Three plain sentences for an owner card: failure, attempts, the decision."""
    return " ".join(
        part for part in (_sentence(what), _sentence(tried), _sentence(decide)) if part
    )[:1200]

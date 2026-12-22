"""Structured merge-blocker evidence: one classifier for every merge failure.

Merge jobs must never close a pull request because a clock expired. Every block
carries a normalized evidence record persisted at ``spec["merge"]["blocker"]``:

    {class, source, reason, paths, head_sha, base_sha, signature,
     checks, tests, attempts}

The classifier fails closed: an ambiguous or unreadable failure is ``unknown``,
which can escalate to the owner but never qualifies for an automatic close.
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Callable, Mapping, Sequence

BLOCKER_CLASSES = (
    "conflict",
    "flake",
    "infra",
    "gate_policy",
    "code_red",
    "unknown",
)
BLOCKER_SOURCES = ("rebase", "local_gate", "ci", "merge_queue", "wait")

_FLAKE_CONCLUSIONS = frozenset(
    {"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "STALE"}
)
_HARD_CONCLUSIONS = frozenset({"FAILURE", "ACTION_REQUIRED", "ERROR"})

_INFRA_PATTERNS = (
    re.compile(r"no space left on device", re.IGNORECASE),
    re.compile(r"\benospc\b", re.IGNORECASE),
    re.compile(r"input/output error", re.IGNORECASE),
    re.compile(r"\bstorage[_-]?pool\b", re.IGNORECASE),
    re.compile(r"disk i/o error", re.IGNORECASE),
    re.compile(r"\brunner (?:was )?lost\b", re.IGNORECASE),
    re.compile(r"\b(?:http|status|code|rc=)\s*5\d\d\b", re.IGNORECASE),
    re.compile(
        r"\b5\d\d\s+(?:bad gateway|internal server error|service unavailable|gateway timeout)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:502|503|504)\b.*\b(?:bad gateway|unavailable|timeout)\b", re.IGNORECASE),
)

# Deterministic checks/policies that an agent must fix in the repo, never by
# rerunning the same tool. The matched phrase is kept in the blocker evidence.
_POLICY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"recipe conservation|conservation", re.IGNORECASE), "recipe conservation"),
    (re.compile(r"stale census|recipe-census|doc-census", re.IGNORECASE), "census"),
    (re.compile(r"stale (?:suite )?total|doc counts?|stated count", re.IGNORECASE), "doc counts"),
    (re.compile(r"commit[- ]msg|commit subject|commit message", re.IGNORECASE), "commit subject"),
    (re.compile(r"pull[- ]request body|pr[- ]body|check-pr-body", re.IGNORECASE), "PR body"),
    (re.compile(r"hygiene|tracked address|rfc1918", re.IGNORECASE), "hygiene"),
    (re.compile(r"\blint(?:er)?\b|ruff|shellcheck|actionlint", re.IGNORECASE), "lint"),
    (re.compile(r"recipe-updates-accepted|accepted list", re.IGNORECASE), "recipe updates"),
)

_PATH_LINE = re.compile(r"paths?:\s*([^\n]+)", re.IGNORECASE)
_TEST_LINE = re.compile(
    r"^(?:FAIL|ERROR):\s+(\S+)|^(?:FAILED|ERROR)\s+(\S+::\S+)", re.MULTILINE
)


def _text(value: Any) -> str:
    return str(value or "")


def is_infra_text(text: str) -> bool:
    raw = _text(text)
    return bool(raw) and any(pattern.search(raw) for pattern in _INFRA_PATTERNS)


def policy_marker(text: str) -> str:
    """The deterministic policy phrase matched in ``text``, or ``""``."""
    raw = _text(text)
    if not raw:
        return ""
    for pattern, marker in _POLICY_PATTERNS:
        if pattern.search(raw):
            return marker
    return ""


def is_policy_text(text: str) -> bool:
    return bool(policy_marker(text))


def live_conflict(view: Mapping[str, Any] | None) -> bool:
    """True only when GitHub itself reports a conflicting/dirty PR."""
    if not isinstance(view, Mapping):
        return False
    state = _text(view.get("state")).upper()
    if state in {"CLOSED", "MERGED"}:
        return False
    return (
        _text(view.get("mergeable")).upper() == "CONFLICTING"
        or _text(view.get("mergeStateStatus")).upper() == "DIRTY"
    )


def paths_from_reason(reason: str) -> list[str]:
    """Extract the conflicted paths a blocked reason names, if it names any."""
    match = _PATH_LINE.search(_text(reason))
    if not match:
        return []
    chunk = match.group(1).strip()
    if not chunk or chunk.lower() == "unknown":
        return []
    return [part.strip() for part in chunk.split(",") if part.strip()]


def normalize_paths(paths: Sequence[str] | None) -> list[str]:
    return sorted({str(path).strip() for path in paths or () if str(path).strip()})


def blocker_signature(paths: Sequence[str] | None) -> str:
    clean = normalize_paths(paths)
    if not clean:
        return ""
    return hashlib.sha1("\n".join(clean).encode("utf-8")).hexdigest()


def failed_checks(rollup: Any) -> list[dict[str, Any]]:
    """Failed checks from a ``statusCheckRollup`` with stable evidence fields."""
    found: list[dict[str, Any]] = []
    for check in rollup if isinstance(rollup, list) else []:
        if not isinstance(check, Mapping):
            continue
        name = _text(check.get("name") or check.get("context") or "check")
        conclusion = _text(check.get("conclusion") or check.get("state")).upper()
        if conclusion not in _HARD_CONCLUSIONS and conclusion not in _FLAKE_CONCLUSIONS:
            continue
        url = ""
        for key in ("detailsUrl", "targetUrl", "url", "link"):
            url = _text(check.get(key)).strip()
            if url:
                break
        run = check.get("workflowRun") if isinstance(check.get("workflowRun"), Mapping) else {}
        entry: dict[str, Any] = {
            "name": name,
            "conclusion": conclusion,
            "id": str(
                check.get("databaseId")
                or check.get("id")
                or run.get("databaseId")
                or ""
            ),
            "url": url,
        }
        found.append(entry)
    return found


def tests_from_output(text: str) -> list[str]:
    """Named failing tests extracted from unittest/pytest output."""
    names: list[str] = []
    for match in _TEST_LINE.finditer(_text(text)):
        name = match.group(1) or match.group(2) or ""
        if name and name not in names:
            names.append(name)
    return names[:40]


def conclusion_class(checks: Sequence[Mapping[str, Any]] | None) -> str:
    """Classify a set of failed checks: flake, code_red or unknown."""
    conclusions = {
        _text(check.get("conclusion")).upper()
        for check in checks or ()
        if isinstance(check, Mapping)
    }
    if not conclusions:
        return "unknown"
    if conclusions & _HARD_CONCLUSIONS:
        return "code_red"
    if conclusions <= _FLAKE_CONCLUSIONS:
        return "flake"
    return "code_red"


def make_blocker(
    *,
    cls: str,
    source: str,
    reason: str = "",
    paths: Sequence[str] | None = None,
    head_sha: str = "",
    base_sha: str = "",
    signature: str = "",
    checks: Sequence[Mapping[str, Any]] | None = None,
    tests: Sequence[str] | None = None,
    attempts: int = 0,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize one blocker evidence record; unknown inputs fail closed."""
    klass = cls if cls in BLOCKER_CLASSES else "unknown"
    origin = source if source in BLOCKER_SOURCES else "wait"
    clean_paths = normalize_paths(paths)
    clean_checks = [dict(check) for check in checks or () if isinstance(check, Mapping)]
    clean_tests = [str(name) for name in tests or () if str(name).strip()]
    blocker: dict[str, Any] = {
        "class": klass,
        "source": origin,
        "reason": _text(reason)[:2000],
        "paths": clean_paths,
        "head_sha": _text(head_sha),
        "base_sha": _text(base_sha),
        "signature": signature or blocker_signature(clean_paths),
        "checks": clean_checks[:40],
        "tests": clean_tests[:40],
        "attempts": max(0, int(attempts or 0)),
    }
    if extra:
        blocker.update({k: v for k, v in extra.items() if k not in blocker})
    return blocker


def classify(
    reason: str,
    *,
    source: str = "wait",
    paths: Sequence[str] | None = None,
    live_view: Mapping[str, Any] | None = None,
    checks: Sequence[Mapping[str, Any]] | None = None,
    tests: Sequence[str] | None = None,
    rerun: Mapping[str, Any] | None = None,
    head_sha: str = "",
    base_sha: str = "",
    attempts: int = 0,
) -> dict[str, Any]:
    """Classify one failure into the blocker evidence contract.

    Rules (fail closed):
    * ``conflict`` needs a rebase failure with non-empty paths, or a live PR
      that is CONFLICTING/DIRTY.
    * ``infra`` matches storage/pool/runner/5xx text anywhere in the evidence.
    * ``gate_policy`` matches deterministic policy/tool text and is never a
      rerun candidate.
    * ``flake`` is a flaky check conclusion or a bounded rerun that went green.
    * ``code_red`` is deterministic red; ``unknown`` never closes.
    """
    clean_paths = normalize_paths(paths or paths_from_reason(reason))
    run = rerun if isinstance(rerun, Mapping) else {}
    rerun_status = _text(run.get("status")).lower()
    rerun_detail = _text(run.get("detail"))
    evidence_text = "\n".join(part for part in (reason, rerun_detail) if part)
    clean_checks = [
        dict(check) for check in checks or () if isinstance(check, Mapping)
    ]
    if not clean_checks:
        clean_checks = failed_checks(run.get("checks")) if run.get("checks") else []
    clean_tests = list(tests or ()) or tests_from_output(evidence_text)
    if not clean_tests and run.get("tests"):
        clean_tests = [str(name) for name in run.get("tests") or () if str(name).strip()]

    klass = "unknown"
    if is_infra_text(evidence_text) or rerun_status == "infra":
        klass = "infra"
    elif (
        (source == "rebase" and clean_paths)
        or (live_conflict(live_view) and source in {"rebase", "merge_queue", "wait", "ci"})
    ):
        klass = "conflict"
    elif is_policy_text(evidence_text):
        klass = "gate_policy"
    elif rerun_status == "green":
        klass = "flake"
    elif rerun_status == "api_failure":
        klass = "unknown"
    elif rerun_status == "red":
        klass = "code_red"
    elif source in {"local_gate", "ci", "merge_queue"}:
        check_class = conclusion_class(clean_checks)
        if check_class == "flake":
            klass = "flake"
        elif check_class in {"code_red"}:
            klass = "code_red"
        elif reason:
            klass = "code_red"
    return make_blocker(
        cls=klass,
        source=source,
        reason=reason,
        paths=clean_paths,
        head_sha=head_sha,
        base_sha=base_sha,
        checks=clean_checks,
        tests=clean_tests,
        attempts=attempts,
    )


def classify_local_gate(
    detail: str,
    *,
    paths: Sequence[str] | None = None,
    rerun: Mapping[str, Any] | None = None,
    head_sha: str = "",
    base_sha: str = "",
    attempts: int = 0,
) -> dict[str, Any]:
    return classify(
        detail,
        source="local_gate",
        paths=paths,
        rerun=rerun,
        head_sha=head_sha,
        base_sha=base_sha,
        attempts=attempts,
    )


def classify_ci_failure(
    detail: str,
    *,
    checks: Sequence[Mapping[str, Any]] | None = None,
    tests: Sequence[str] | None = None,
    rerun: Mapping[str, Any] | None = None,
    live_view: Mapping[str, Any] | None = None,
    head_sha: str = "",
    base_sha: str = "",
    attempts: int = 0,
    reason: str = "",
) -> dict[str, Any]:
    return classify(
        reason or detail,
        source="ci",
        live_view=live_view,
        checks=checks,
        tests=tests,
        rerun=rerun,
        head_sha=head_sha,
        base_sha=base_sha,
        attempts=attempts,
    )


def map_ejection_evidence(
    evidence: Mapping[str, Any],
    *,
    live_view: Mapping[str, Any] | None = None,
    head_sha: str = "",
    base_sha: str = "",
) -> dict[str, Any]:
    """Map merge-queue ejection evidence into the blocker contract.

    A conflict ejection is accepted only when the live PR is CONFLICTING/DIRTY;
    otherwise it stays ``unknown`` (never a close).
    """
    raw_class = _text(evidence.get("class")).lower()
    reason = _text(evidence.get("reason"))
    detail = evidence.get("evidence") if isinstance(evidence.get("evidence"), Mapping) else {}
    checks: list[dict[str, Any]] = []
    for run in detail.get("check_runs") or []:
        if isinstance(run, Mapping):
            checks.append(
                {
                    "name": str(run.get("name") or "check"),
                    "conclusion": str(run.get("conclusion") or "").upper(),
                    "id": str(run.get("id") or ""),
                    "url": str(run.get("url") or ""),
                }
            )
    if raw_class == "conflict":
        cls = "conflict" if live_conflict(live_view) else "unknown"
    elif raw_class == "flake":
        cls = "flake"
    elif raw_class == "red":
        cls = "gate_policy" if is_policy_text(reason) else "code_red"
    else:
        cls = "unknown"
    if is_infra_text(reason):
        cls = "infra"
    return make_blocker(
        cls=cls,
        source="merge_queue",
        reason=reason,
        paths=paths_from_reason(reason),
        head_sha=head_sha,
        base_sha=base_sha,
        checks=checks,
        tests=tests_from_output(reason),
        attempts=int(detail.get("attempts") or 0),
    )


def blocker_from_reason(
    reason: str,
    *,
    step: str,
    paths: Sequence[str] | None = None,
    head_sha: str = "",
    base_sha: str = "",
    checks: Sequence[Mapping[str, Any]] | None = None,
    tests: Sequence[str] | None = None,
    rerun: Mapping[str, Any] | None = None,
    live_view: Mapping[str, Any] | None = None,
    attempts: int = 0,
) -> dict[str, Any]:
    """Fallback builder for blocking call sites that lack rich evidence."""
    source = {
        "rebase": "rebase",
        "local_gate": "local_gate",
        "ci": "ci",
        "armed": "merge_queue",
        "merge_queue": "merge_queue",
    }.get(str(step or ""), "wait")
    return classify(
        reason,
        source=source,
        paths=paths,
        live_view=live_view,
        checks=checks,
        tests=tests,
        rerun=rerun,
        head_sha=head_sha,
        base_sha=base_sha,
        attempts=attempts,
    )


def is_close_eligible(
    merge: Mapping[str, Any],
    live_view: Mapping[str, Any] | None,
    *,
    active_repair: bool = False,
    owner_active: bool = False,
) -> bool:
    """True only for a verified live conflict with no active progress left.

    The clock never qualifies a close. A conflict blocker with real paths, a
    live PR that GitHub reports CONFLICTING/DIRTY, and no active repair,
    retry, escalation or owner work are all required.
    """
    blocker = merge.get("blocker") if isinstance(merge.get("blocker"), Mapping) else {}
    if str(blocker.get("class") or "") != "conflict":
        return False
    if str(live_view.get("state") or "").upper() not in {"", "OPEN"}:
        return False
    if not live_conflict(live_view):
        return False
    paths = [
        str(path).strip()
        for path in (blocker.get("paths") or merge.get("conflict_paths") or [])
        if str(path).strip()
    ]
    if not paths:
        return False
    if active_repair or owner_active:
        return False
    for flag in (
        "escalated",
        "repair_active",
        "owner_active",
        "retry_in_progress",
        "queue_resolver_case",
    ):
        if merge.get(flag):
            return False
    return True


def probe_pr_mergeability(
    probe: Callable[[], Mapping[str, Any] | None],
    *,
    attempts: int = 3,
    delay_s: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Mapping[str, Any] | None:
    """Probe a PR view, retrying bounded times while GitHub reports UNKNOWN."""
    tries = max(1, int(attempts))
    view: Mapping[str, Any] | None = None
    for attempt in range(tries):
        try:
            view = probe()
        except Exception:  # noqa: BLE001 - probe failure leaves the view unknown
            view = None
        if view is None:
            return None
        mergeable = _text(view.get("mergeable")).upper()
        if mergeable and mergeable != "UNKNOWN":
            return view
        if attempt < tries - 1 and delay_s > 0:
            sleep(delay_s)
    return view


def blocker_summary(blocker: Mapping[str, Any] | None) -> str:
    """A one-line, operator-readable summary that names the real blocker."""
    if not isinstance(blocker, Mapping):
        return "blocked"
    klass = str(blocker.get("class") or "unknown")
    source = str(blocker.get("source") or "wait")
    reason = " ".join(str(blocker.get("reason") or "").split())
    paths = [str(path) for path in blocker.get("paths") or [] if str(path).strip()]
    tail = f" paths: {', '.join(paths)}" if paths else ""
    return f"{klass} ({source}): {reason[:240]}{tail}"[:500]

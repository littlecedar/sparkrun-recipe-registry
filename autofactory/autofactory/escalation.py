"""Technical-escalation evidence: the real failure, not a paraphrase of the title.

A tier-3 technical card is built from the item's own stage runs and run logs:
the failing class and exit code, the command the turn was running, verbatim
tail lines (ANSI stripped), a compact deduped attempt list, what was tried, why
a repeat turn cannot correct it, and the one thing the next turn needs.  The
card renders these fields; nothing here paraphrases the item title.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
EXIT_RE = re.compile(r"omp exited (\d+)")
LIMIT_RE = re.compile(r"exceeds (\d+) characters?")
OPTIONS = ("retry_instruction", "park", "retire")
_LOG_WINDOW = 256 * 1024


def clean_line(text: Any, limit: int = 200) -> str:
    """ANSI-stripped, control-free, single-line verbatim text."""
    value = ANSI_RE.sub("", str(text or ""))
    value = CTRL_RE.sub("", value)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


FAIL_RE = re.compile(
    r"sigterm|sigint|killed|stopped|error|fail|denied|refused|missing|invalid|exceeded|timeout",
    re.IGNORECASE,
)


def _meaningful(text: str) -> bool:
    """A human status line, not a JSON fragment or tool dump."""
    if not text or len(text) > 400:
        return False
    if any(char in text for char in '{}"'):
        return False
    return True


def _read_log(path_text: str) -> tuple[list[str], str]:
    """Last verbatim non-JSON lines and the last command a run log records."""
    if not path_text:
        return [], ""
    path = Path(path_text)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _LOG_WINDOW:
                handle.seek(size - _LOG_WINDOW)
            data = handle.read()
    except OSError:
        return [], ""
    lines = data.decode("utf-8", errors="replace").splitlines()
    tail: list[str] = []
    last_command = ""
    for raw in lines[-400:]:
        stripped = raw.strip()
        if stripped.startswith("#"):
            continue  # the runner's own boundary/allowance lines, not the child's words
        if not stripped.startswith("{"):
            text = clean_line(stripped)
            if _meaningful(text):
                tail.append(text)
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if str(event.get("type") or "") != "tool_execution_start":
            continue
        args = event.get("args") if isinstance(event.get("args"), dict) else {}
        command = args.get("command") or args.get("cmd")
        if isinstance(command, str) and command.strip():
            last_command = clean_line(command, 300)
        elif args.get("path"):
            last_command = clean_line(
                f"{event.get('toolName') or 'tool'} {args.get('path')}", 300
            )
    return tail[-6:], last_command


def _error_line(lines: list[str]) -> str:
    for line in lines:
        if FAIL_RE.search(line):
            return line
    return lines[-1] if lines else ""


def _exit_code(attempt: Mapping[str, Any]) -> int | None:
    raw = attempt.get("exit_code")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    match = EXIT_RE.search(str(attempt.get("detail") or attempt.get("error") or ""))
    if match:
        return int(match.group(1))
    kind = str(attempt.get("error_class") or "")
    if kind == "timeout":
        return 124
    if kind == "budget_exceeded":
        return 3
    return None


def _attempts_from_runs(runs: Iterable[Any]) -> tuple[list[dict[str, Any]], Any | None]:
    failed = [run for run in runs if str(getattr(run, "status", "")) == "failed"]
    last = failed[-1] if failed else None
    attempts: list[dict[str, Any]] = []
    if last is not None:
        output = last.output if isinstance(getattr(last, "output", None), dict) else {}
        raw = output.get("attempts") if isinstance(output, dict) else None
        if isinstance(raw, list):
            attempts = [dict(a) for a in raw if isinstance(a, Mapping)]
        if attempts:
            attempts[-1].setdefault("log_path", str(last.log_path or ""))
    return attempts, last


def _key_line(attempt: Mapping[str, Any], tail: list[str]) -> str:
    own_log = str(attempt.get("log_path") or "")
    runner = str(attempt.get("runner") or "omp")
    if own_log and runner == "omp":
        own_tail, _cmd = _read_log(own_log)
        if own_tail:
            return _error_line(own_tail)
    error = str(attempt.get("error") or "").strip()
    detail = str(attempt.get("detail") or "").strip()
    # An apply failure's `error` is a generic verdict ("recipe validation
    # failed"); the detail carries the checks that actually failed.
    text = detail if len(detail) > max(40, int(len(error) * 1.5)) else error or detail
    if not text:
        return ""
    flat = clean_line(text, 300)
    if tail and flat.endswith(tail[-1]):
        flat = flat[: -len(tail[-1])].strip(" :")
    return clean_line(flat, 160)


def _grouped_attempts(attempts: list[dict[str, Any]], tail: list[str]) -> list[dict[str, Any]]:
    grouped: list[dict[str, Any]] = []
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for position, attempt in enumerate(attempts, start=1):
        number = attempt.get("attempt") or position
        key_line = _key_line(attempt, tail if position == len(attempts) else [])
        error_class = str(attempt.get("error_class") or "failure")
        key = (error_class, key_line)
        if key in index:
            index[key]["n"].append(int(number))
            continue
        entry = {
            "n": [int(number)],
            "class": error_class,
            "key_line": key_line,
            "exit_code": _exit_code(attempt),
        }
        index[key] = entry
        grouped.append(entry)
    return grouped


def _tried(db: Any, item: Any, gate: Mapping[str, Any] | None, runs: list[Any]) -> list[str]:
    details = gate.get("details") if isinstance(gate, Mapping) and isinstance(gate.get("details"), dict) else {}
    bullets: list[str] = []
    updates = details.get("agent_updates")
    if isinstance(updates, list):
        for update in updates:
            text = update.get("text") if isinstance(update, Mapping) else str(update or "")
            if text:
                bullets.append(clean_line(str(text).rstrip("."), 140))
    if not bullets:
        spec = item.spec if isinstance(getattr(item, "spec", None), dict) else {}
        support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
        plan = support.get("plan") if isinstance(support.get("plan"), dict) else {}
        text = str(plan.get("text") or "")
        if text:
            first = re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]
            bullets.append(clean_line(f"planned: {first}", 160))
        else:
            for run in runs:
                if str(getattr(run, "status", "")) != "succeeded":
                    continue
                stage = str(getattr(getattr(run, "stage", ""), "value", getattr(run, "stage", "")))
                bullets.append(clean_line(f"{stage} turn succeeded", 80))
    unique: list[str] = []
    for bullet in bullets:
        if bullet and bullet not in unique:
            unique.append(bullet)
        if len(unique) == 3:
            break
    return unique


def _first_sentence(text: str, limit: int = 240) -> str:
    flat = " ".join(str(text or "").split())
    return clean_line(re.split(r"(?<=[.!?])\s", flat, maxsplit=1)[0], limit)


def _limit_hint(attempts: list[dict[str, Any]]) -> str:
    if not attempts:
        return ""
    last = attempts[-1]
    if str(last.get("error_class") or "") != "schema_error":
        return ""
    text = " ".join(str(last.get(key) or "") for key in ("error", "detail"))
    match = LIMIT_RE.search(text)
    return f"cap the payload at {match.group(1)} characters" if match else ""


def _validation_errors(attempts: list[dict[str, Any]]) -> list[str]:
    for attempt in reversed(attempts):
        text = str(attempt.get("detail") or attempt.get("error") or "")
        parts = [clean_line(part, 120) for part in text.split(";") if part.strip()]
        if len(parts) > 1:
            return parts
    return []


INTERRUPTION_CLASSES = {
    "interrupted": "daemon_shutdown",
    "daemon_shutdown": "daemon_shutdown",
    "daemon_restart": "daemon_shutdown",
    "oom_killed": "host_oom",
    "earlyoom": "host_oom",
    "host_oom": "host_oom",
    "storage_unavailable": "storage_outage",
    "storage_outage": "storage_outage",
    "pool_outage": "storage_outage",
}
_ENV_MARKERS = (":8010", "already in use", "beegfs", "pool outage", "storage unavailable")


def interruption_cause(
    error_class: str = "",
    exit_code: int | None = None,
    detail: str = "",
) -> str:
    """Why a turn ended for reasons outside the item, or ``""`` for a real failure.

    A daemon reload/shutdown (SIGTERM, exit 143), a host OOM kill, a storage/pool
    outage, or a known external preflight conflict is force majeure: it must not
    consume the attempt budget or escalate.
    """
    if exit_code is None:
        match = EXIT_RE.search(str(detail or ""))
        if match:
            exit_code = int(match.group(1))
    if exit_code == 143:
        return "daemon_shutdown"
    known = INTERRUPTION_CLASSES.get(str(error_class or "").strip())
    if known:
        return known
    lowered = " ".join(str(detail or "").lower().split())
    if "preflight_failed" in lowered or "preflight failed" in lowered:
        if any(marker in lowered for marker in _ENV_MARKERS):
            return "environment_preflight"
    if exit_code == 137 and ("oom" in lowered or "killed" in lowered):
        return "host_oom"
    return ""


def interruption_entry(attempt: Mapping[str, Any], *, turn: int | None = None) -> dict[str, Any]:
    """One interruption record: cause, exit code and the verbatim ending."""
    error_class = str(attempt.get("error_class") or "")
    detail = str(attempt.get("detail") or attempt.get("error") or "")
    log_path = str(attempt.get("log_path") or "")
    lines: list[str] = []
    if log_path and str(attempt.get("runner") or "omp") == "omp":
        lines, _command = _read_log(log_path)
    key_line = _error_line(lines) if lines else clean_line(detail, 200)
    return {
        "turn": int(turn if turn is not None else attempt.get("turn") or attempt.get("attempt") or 0),
        "cause": interruption_cause(error_class, _exit_code(attempt), detail),
        "exit_code": _exit_code(attempt),
        "key_line": clean_line(key_line, 200),
        "log_path": log_path,
    }


def classify_interruptions(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Split force-majeure terminations out of an attempt list."""
    interruptions: list[dict[str, Any]] = []
    for position, attempt in enumerate(attempts, start=1):
        entry = interruption_entry(attempt, turn=int(attempt.get("turn") or attempt.get("attempt") or position))
        if entry["cause"]:
            interruptions.append(entry)
    return interruptions


def run_interruption(run: Any) -> dict[str, Any]:
    """Classify one stage run as an interruption (empty ``cause`` when it is a failure)."""
    detail = str(getattr(run, "error_detail", "") or "")
    entry = interruption_entry(
        {
            "error_class": str(getattr(run, "error_class", "") or ""),
            "detail": detail,
            "log_path": str(getattr(run, "log_path", "") or ""),
            "exit_code": _exit_code({"detail": detail}),
            "runner": "omp",
            "turn": 0,
        }
    )
    entry["run_id"] = str(getattr(run, "id", "") or "")
    return entry


def record_interruption(
    db: Any, item: Any, entry: Mapping[str, Any], *, actor: str = "support"
) -> bool:
    """Record an interruption on the item, never as a failed attempt.

    Returns ``False`` when the same interruption is already recorded.
    """
    spec = dict(item.spec) if isinstance(getattr(item, "spec", None), dict) else {}
    entries = list(spec.get("interruptions") or [])[-9:]
    key = (
        str(entry.get("cause") or ""),
        int(entry.get("turn") or 0),
        str(entry.get("key_line") or "")[:120],
    )
    if any(
        (
            str(existing.get("cause") or ""),
            int(existing.get("turn") or 0),
            str(existing.get("key_line") or "")[:120],
        )
        == key
        for existing in entries
        if isinstance(existing, Mapping)
    ):
        return False
    entries.append({**dict(entry), "at": entry.get("at") or _now()})
    spec["interruptions"] = entries
    db.update_item(item.id, spec=spec, actor=actor)
    db.append_event(
        "item",
        item.id,
        "support.interrupted",
        actor=actor,
        payload={
            "cause": str(entry.get("cause") or ""),
            "turn": entry.get("turn"),
            "exit_code": entry.get("exit_code"),
            "evidence": str(entry.get("key_line") or "")[:500],
            "retried_free": True,
        },
    )
    return True


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _cause(failure_class: str, exit_code: int | None, limit_hint: str) -> str:
    if exit_code == 124 or failure_class == "timeout":
        return "wall_clock"
    if limit_hint:
        return "schema_limit"
    if failure_class in {"validation_failed", "support_stage_error", "workspace_error"}:
        return "validation"
    if failure_class == "empty_response":
        return "empty_response"
    return failure_class or "failure"


def build_escalation(
    db: Any,
    item: Any,
    *,
    gate: Mapping[str, Any] | None = None,
    attempts: list[dict[str, Any]] | None = None,
    evidence: str = "",
    question: str = "",
    run_id: str = "",
) -> dict[str, Any]:
    """The structured tier-3 payload, built from stage runs and the failing run log."""
    runs = db.list_stage_runs(item_id=item.id)
    stored_attempts, last_failed = _attempts_from_runs(runs)
    attempt_rows = list(attempts if attempts is not None else stored_attempts)
    if (
        attempts is not None
        and attempt_rows
        and last_failed is not None
        and run_id
        and str(getattr(last_failed, "id", "")) == run_id
    ):
        attempt_rows[-1].setdefault("log_path", str(last_failed.log_path or ""))
    log_path = str(
        (attempt_rows[-1].get("log_path") if attempt_rows else "")
        or getattr(last_failed, "log_path", "")
        or ""
    )
    final_runner = str((attempt_rows[-1].get("runner") if attempt_rows else "") or "omp")
    tail, last_command = _read_log(log_path) if final_runner == "omp" else ([], "")

    stage = str(getattr(item.stage, "value", item.stage))
    interruptions = classify_interruptions(attempt_rows)
    real_attempts = [
        attempt
        for attempt in attempt_rows
        if not interruption_cause(
            str(attempt.get("error_class") or ""),
            _exit_code(attempt),
            str(attempt.get("detail") or attempt.get("error") or ""),
        )
    ]
    final_is_real = bool(real_attempts) and real_attempts[-1] is attempt_rows[-1]
    grouped = _grouped_attempts(real_attempts, tail if final_is_real else [])
    last_attempt = real_attempts[-1] if real_attempts else {}
    failure_class = str(last_attempt.get("error_class") or "")
    if not failure_class and not real_attempts and interruptions:
        failure_class = "interrupted"
    if not failure_class and last_failed is not None:
        failure_class = str(getattr(last_failed, "error_class", "") or "")
    failure_class = failure_class or "capability_failed"
    exit_code = _exit_code(last_attempt) if real_attempts else (
        interruptions[-1].get("exit_code") if interruptions else None
    )
    if exit_code is None and (not real_attempts or final_is_real) and last_failed is not None:
        exit_code = _exit_code({"detail": str(getattr(last_failed, "error_detail", "") or "")})
    last_error_lines: list[str] = []
    if final_is_real and tail:
        last_error_lines = list(tail)
    if not last_error_lines:
        for attempt in real_attempts:
            line = _key_line(attempt, [])
            if line:
                last_error_lines.append(line)
        last_error_lines = last_error_lines[-6:]
    if not last_error_lines and interruptions:
        last_error_lines = [
            str(entry.get("key_line")) for entry in interruptions if entry.get("key_line")
        ][-6:]
    key_line = last_error_lines[-1] if last_error_lines else ""
    if not key_line and real_attempts:
        key_line = _key_line(real_attempts[-1], [])

    limit_hint = _limit_hint(real_attempts)
    validation = _validation_errors(real_attempts)
    cause = _cause(failure_class, exit_code, limit_hint) if real_attempts else (
        interruptions[-1]["cause"] if interruptions else _cause(failure_class, exit_code, limit_hint)
    )
    last_detail = key_line or failure_class

    if not real_attempts and interruptions:
        cause_word = {
            "daemon_shutdown": "a daemon restart",
            "host_oom": "a host OOM kill",
            "storage_outage": "a storage/pool outage",
            "environment_preflight": "a known environment conflict",
        }.get(cause, "an external interruption")
        not_correctable = (
            f"The {stage} turn was interrupted by {cause_word} and retried free; "
            "no payload of its own failed, so there is nothing to correct."
        )
        need_sentence = (
            f"Nothing to correct: requeue the {stage} turn unchanged. The interruption "
            "consumed no attempt."
        )
    elif cause == "wall_clock":
        not_correctable = (
            f"The {stage} turn used its whole wall clock (exit 124) before emitting a "
            "payload, so an unchanged repeat runs out again."
        )
        need_sentence = (
            f"The {stage} turn needs an instruction that stops research earlier and "
            "emits the payload before the wall clock."
        )
    elif cause == "schema_limit":
        not_correctable = (
            f"The {stage} payload was rejected for length ({last_detail}), so the same "
            "answer cannot pass without a shorter one."
        )
        need_sentence = (
            f"An instruction that caps the answer at the schema limit ({last_detail}) "
            "would change the outcome; unchanged, it repeats the rejection."
        )
    elif cause == "validation":
        first = validation[0] if validation else last_detail
        count = len(validation)
        not_correctable = (
            f"The last {stage} turn produced a payload the stage rejected on its own "
            f"checks ({count or 1} error(s), first: {first}), so an unchanged repeat "
            "hits the same checks."
        )
        need_sentence = (
            f"The next turn needs to fix the {count or 'flagged'} validation error(s) "
            f"the last attempt produced ({first}) and re-emit the payload."
        )
    elif cause == "empty_response":
        not_correctable = (
            f"The {stage} turn ended without an assistant answer, so there is no "
            "payload to correct."
        )
        need_sentence = (
            f"The {stage} turn needs an instruction that makes it answer at all; the "
            "last attempt returned nothing."
        )
    elif real_attempts:
        not_correctable = (
            f"Every {stage} turn ended before the payload passed the stage contract "
            f"({failure_class}: {last_detail}), so an unchanged retry repeats it."
        )
        need_sentence = (
            f"The {stage} turn needs an instruction that changes its approach; nothing "
            f"in {len(real_attempts)} attempt(s) produced a payload the stage accepts."
        )
    elif evidence:
        not_correctable = (
            "Nothing the agent can do inside its authority resolves this: "
            f"{_first_sentence(evidence)}"
        )
        need_sentence = _first_sentence(question or evidence, 300)
    else:
        not_correctable = "No turn produced a payload the stage accepts, so there is nothing to correct."
        need_sentence = (
            f"The {stage} turn needs an instruction that changes its approach."
        )
    if question and cause in {"validation", "empty_response"}:
        need_sentence = f"{need_sentence} The agent's own question: {_first_sentence(question, 200)}"
    need = {"kind": "instruction", "sentence": need_sentence, "options": list(OPTIONS)}

    return {
        "failure": {
            "class": failure_class,
            "cause": cause,
            "exit_code": exit_code,
            "last_command": last_command,
            "last_error_lines": last_error_lines,
            "signature": f"{stage}:{failure_class}"
            + (f":{exit_code}" if exit_code is not None else ""),
        },
        "attempts": grouped,
        "interruptions": interruptions,
        "tried": _tried(db, item, gate, runs),
        "not_correctable_because": not_correctable,
        "need": need,
        "evidence": {
            "run_id": run_id or str(getattr(last_failed, "id", "") or ""),
            "log_path": log_path,
        },
    }


_PROBLEMS = {
    "daemon_shutdown": "turn interrupted by a daemon restart",
    "host_oom": "turn interrupted by a host OOM kill",
    "storage_outage": "turn interrupted by a storage outage",
    "environment_preflight": "turn blocked by an environment conflict",
    "wall_clock": "turn timed out at the wall clock (exit 124)",
    "schema_limit": "payload rejected for length",
    "validation": "payload failed validation",
    "empty_response": "turn returned no answer",
}


def problem(escalation: Mapping[str, Any], limit_words: int = 8) -> str:
    """A short problem phrase for the card title (never the item title)."""
    failure = escalation.get("failure") if isinstance(escalation.get("failure"), Mapping) else {}
    cause = str(failure.get("cause") or failure.get("class") or "")
    stage = str(failure.get("signature") or "").split(":", 1)[0]
    if cause in {"failure", "unstructured", ""} and not stage:
        return "unstructured technical failure"
    phrase = _PROBLEMS.get(cause) or f"turn failed: {cause or 'unknown'}".replace("_", " ")
    if stage:
        phrase = f"{stage} {phrase}"
    return " ".join(phrase.split()[:limit_words]).rstrip(" —,:;") or "unstructured technical failure"


def summary_for(escalation: Mapping[str, Any]) -> str:
    """The gate summary a technical escalation carries: the diagnosis, not a title echo."""
    return f"Technical escalation: {problem(escalation)}"[:300]
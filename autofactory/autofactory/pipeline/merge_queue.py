"""Shared GitHub merge-queue probes, event folding and adaptive drain math.

One module owns every GraphQL read and every ``pr.merge_queue_*`` event so the
merge-job path (armed polling, recovery) and the reconcile/fill pass agree on
what GitHub reports.  Probes fail closed: an unreadable GraphQL response raises
``PullRequestListError`` and callers defer rather than infer an ejection.
"""

from __future__ import annotations

from datetime import datetime
import json
import re
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

_MERGE_QUEUE_EVENT_PREFIX = "pr.merge_queue_"
DEFAULT_MERGE_GROUP_SECONDS = 120.0
_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_FAILED_CONCLUSIONS = frozenset(
    {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STALE", "STARTUP_FAILURE"}
)
_FLAKE_CONCLUSIONS = frozenset({"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE"})
_PASSED_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_FAILED_STATES = frozenset({"FAILURE", "ERROR"})


class PullRequestListError(RuntimeError):
    """The live GitHub state could not be read; the pass skips, never guesses."""


def _run_gh(
    gh_bin: str,
    args: Sequence[str],
    *,
    cwd: Any = None,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    timeout: float = 120.0,
) -> tuple[int, str, str]:
    if gh_run is not None:
        return gh_run([gh_bin, *args])
    proc = subprocess.run(
        [gh_bin, *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def slug_valid(slug: str) -> bool:
    return bool(slug and _SLUG_RE.match(slug))


def _graphql(
    gh_bin: str,
    query: str,
    *,
    cwd: Any = None,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    require_repo: bool = True,
) -> dict[str, Any]:
    rc, out, err = _run_gh(
        gh_bin, ["api", "graphql", "-f", f"query={query}"], cwd=cwd, gh_run=gh_run
    )
    if rc != 0:
        raise PullRequestListError(
            f"merge queue probe failed (rc={rc}): {(err or out).strip()[:300]}"
        )
    try:
        data = json.loads(out or "{}")
    except ValueError as exc:
        raise PullRequestListError(f"merge queue probe returned non-JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PullRequestListError("merge queue probe returned a non-object")
    if data.get("errors"):
        raise PullRequestListError(
            f"merge queue probe returned GraphQL errors: {str(data['errors'])[:300]}"
        )
    if not require_repo:
        payload = data.get("data")
        if not isinstance(payload, dict):
            raise PullRequestListError("merge queue probe returned no data")
        return payload
    repo = data.get("data", {}).get("repository") if isinstance(data.get("data"), dict) else None
    if not isinstance(repo, dict):
        raise PullRequestListError("merge queue probe returned no repository")
    return repo


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _commit_oid(node: Any) -> str:
    return str(node.get("oid") or "") if isinstance(node, dict) else ""


def parse_entry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        "state": str(raw.get("state") or ""),
        "position": _int_or_none(raw.get("position")),
        "enqueued_at": str(raw.get("enqueuedAt") or ""),
        "estimated_time_to_merge": _int_or_none(raw.get("estimatedTimeToMerge")),
        "solo": raw.get("solo") if isinstance(raw.get("solo"), bool) else None,
        "head_sha": _commit_oid(raw.get("headCommit")),
        "base_sha": _commit_oid(raw.get("baseCommit")),
    }


def parse_configuration(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    def pick(*names: str) -> Any:
        for name in names:
            if raw.get(name) is not None:
                return raw.get(name)
        return None
    max_entries = _int_or_none(pick("maximumEntriesToMerge", "max_entries_to_merge"))
    min_entries = _int_or_none(pick("minimumEntriesToMerge", "min_entries_to_merge"))
    min_wait = _int_or_none(
        pick(
            "minimumEntriesToMergeWaitTime",
            "minimum_entries_to_merge_wait_minutes",
            "min_entries_to_merge_wait_minutes",
        )
    )
    max_build = _int_or_none(pick("maximumEntriesToBuild", "max_entries_to_build"))
    timeout = _int_or_none(
        pick("checkResponseTimeout", "check_response_timeout_minutes")
    )
    strategy = pick("mergingStrategy", "grouping_strategy", "groupingStrategy")
    merge_method = pick("mergeMethod", "merge_method")
    out: dict[str, Any] = {}
    if max_entries is not None:
        out["maximum_entries_to_merge"] = max_entries
    if min_entries is not None:
        out["minimum_entries_to_merge"] = min_entries
    if min_wait is not None:
        out["minimum_entries_to_merge_wait_minutes"] = min_wait
    if max_build is not None:
        out["maximum_entries_to_build"] = max_build
    if timeout is not None:
        out["check_response_timeout_minutes"] = timeout
    if strategy:
        out["strategy"] = str(strategy)
    if merge_method:
        out["merge_method"] = str(merge_method)
    return out


def queue_config_from_rules(rules: Sequence[Mapping[str, Any]] | None) -> dict[str, Any]:
    """Normalize the REST branch rules' ``merge_queue`` parameters."""
    for rule in rules or []:
        if not isinstance(rule, Mapping) or str(rule.get("type") or "") != "merge_queue":
            continue
        params = rule.get("parameters")
        if isinstance(params, Mapping):
            return parse_configuration(params)
        return {}
    return {}


def queue_snapshot(
    gh_bin: str,
    slug: str,
    *,
    base: str = "main",
    cwd: Any = None,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Open-PR membership plus the queue's configuration and entries.

    The full query asks for ``mergeQueue``; an older server (or a fixture) that
    does not carry it falls back to the open-PR membership page only.
    """
    if not slug_valid(slug):
        raise PullRequestListError(
            "no repository slug on any open PR; the queue depth is unknown"
        )
    owner, name = slug.split("/", 1)
    safe_base = str(base or "main").replace('"', "")
    full = (
        'query{repository(owner:"%s",name:"%s"){'
        "pullRequests(first:100,states:OPEN){nodes{number isInMergeQueue "
        "headRefOid autoMergeRequest{enabledAt}}}"
        'mergeQueue(branch:"%s"){configuration{maximumEntriesToMerge '
        "maximumEntriesToBuild minimumEntriesToMerge mergingStrategy mergeMethod} "
        "entries(first:100){nodes{position state enqueuedAt solo "
        "headCommit{oid} baseCommit{oid} pullRequest{number}}}}}}"
        % (owner, name, safe_base)
    )
    try:
        repo = _graphql(gh_bin, full, cwd=cwd, gh_run=gh_run)
    except PullRequestListError:
        simple = (
            'query{repository(owner:"%s",name:"%s")'
            "{pullRequests(first:100,states:OPEN){nodes{number isInMergeQueue}}}}"
            % (owner, name)
        )
        repo = _graphql(gh_bin, simple, cwd=cwd, gh_run=gh_run)
    page = repo.get("pullRequests") if isinstance(repo.get("pullRequests"), dict) else {}
    nodes = page.get("nodes") if isinstance(page.get("nodes"), list) else []
    queued: set[int] = set()
    armed: set[int] = set()
    open_nodes: dict[int, dict[str, Any]] = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        number = _int_or_none(node.get("number"))
        if number is None or number <= 0:
            continue
        open_nodes[number] = node
        if node.get("isInMergeQueue") is True:
            queued.add(number)
        elif node.get("autoMergeRequest") is not None:
            armed.add(number)
    queue = repo.get("mergeQueue") if isinstance(repo.get("mergeQueue"), dict) else {}
    configuration = parse_configuration(queue.get("configuration"))
    raw_entries = (
        queue.get("entries", {}).get("nodes", [])
        if isinstance(queue.get("entries"), dict)
        else []
    )
    entries: list[dict[str, Any]] = []
    for raw in raw_entries if isinstance(raw_entries, list) else []:
        if not isinstance(raw, dict):
            continue
        entry = parse_entry(raw)
        pr = raw.get("pullRequest") if isinstance(raw.get("pullRequest"), dict) else {}
        number = _int_or_none(pr.get("number"))
        entry["pr_number"] = number
        entries.append(entry)
        if number is not None and number > 0:
            queued.add(number)
    return {
        "queued": queued,
        "armed_pending": armed,
        "entries": entries,
        "configuration": configuration,
        "open_nodes": open_nodes,
    }


def probe_pr_queue(
    gh_bin: str,
    slug: str,
    pr_number: int,
    *,
    cwd: Any = None,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    base: str = "main",
) -> dict[str, Any]:
    """One PR's queue membership/entry plus the repository queue configuration."""
    if not slug_valid(slug):
        raise PullRequestListError("the merge job carries no usable repository slug")
    owner, name = slug.split("/", 1)
    number = int(pr_number)
    safe_base = str(base or "main").replace('"', "")
    full = (
        'query{repository(owner:"%s",name:"%s"){'
        "pullRequest(number:%d){id isInMergeQueue headRefOid "
        "autoMergeRequest{enabledAt} mergeQueueEntry{state position enqueuedAt "
        "estimatedTimeToMerge solo headCommit{oid} baseCommit{oid}}}"
        'mergeQueue(branch:"%s"){configuration{maximumEntriesToMerge '
        "maximumEntriesToBuild minimumEntriesToMerge mergingStrategy mergeMethod} "
        "entries(first:100){nodes{position state headCommit{oid} baseCommit{oid} "
        "pullRequest{number}}}}}}"
        % (owner, name, number, safe_base)
    )
    try:
        repo = _graphql(gh_bin, full, cwd=cwd, gh_run=gh_run)
    except PullRequestListError:
        simple = (
            'query{repository(owner:"%s",name:"%s"){'
            "pullRequest(number:%d){id isInMergeQueue headRefOid "
            "autoMergeRequest{enabledAt}}}}" % (owner, name, number)
        )
        repo = _graphql(gh_bin, simple, cwd=cwd, gh_run=gh_run)
    pr = repo.get("pullRequest")
    if not isinstance(pr, dict):
        raise PullRequestListError(
            f"merge queue probe returned no pull request #{number}"
        )
    entry = parse_entry(pr.get("mergeQueueEntry"))
    in_queue = pr.get("isInMergeQueue") is True or bool(entry)
    queue = repo.get("mergeQueue") if isinstance(repo.get("mergeQueue"), dict) else {}
    raw_entries = (
        queue.get("entries", {}).get("nodes", [])
        if isinstance(queue.get("entries"), dict)
        else []
    )
    entries: list[dict[str, Any]] = []
    matching: dict[str, Any] | None = None
    for raw in raw_entries if isinstance(raw_entries, list) else []:
        if isinstance(raw, dict):
            parsed = parse_entry(raw)
            pr_node = raw.get("pullRequest") if isinstance(raw.get("pullRequest"), dict) else {}
            parsed["pr_number"] = _int_or_none(pr_node.get("number"))
            entries.append(parsed)
            if parsed["pr_number"] == number:
                matching = parsed
    if matching is not None:
        # The queue's entry list is authoritative even while the PR node's
        # membership flags lag; without this a queued PR can read as absent.
        in_queue = True
        if not entry:
            entry = matching
    return {
        "pr_number": number,
        "pr_id": str(pr.get("id") or ""),
        "in_queue": in_queue,
        "auto_merge": pr.get("autoMergeRequest") is not None,
        "head_sha": str(pr.get("headRefOid") or ""),
        "entry_state": entry.get("state", ""),
        "position": entry.get("position"),
        "group_head": entry.get("head_sha", ""),
        "base_sha": entry.get("base_sha", ""),
        "enqueued_at": entry.get("enqueued_at", ""),
        "solo": entry.get("solo"),
        "estimated_time_to_merge": entry.get("estimated_time_to_merge"),
        "configuration": parse_configuration(queue.get("configuration")),
        "entries": entries,
    }


def dequeue_pull_request(
    gh_bin: str,
    pr_id: str,
    *,
    cwd: Any = None,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
) -> str:
    """Remove a queued PR by node id; '' on success, failure text otherwise."""
    node_id = str(pr_id or "").strip()
    if not node_id:
        return "no pull-request node id to dequeue"
    mutation = (
        'mutation{dequeuePullRequest(input:{id:"%s"}){mergeQueueEntry{id}}}'
        % node_id.replace('"', "")
    )
    try:
        _graphql(gh_bin, mutation, cwd=cwd, gh_run=gh_run, require_repo=False)
    except PullRequestListError as exc:
        return str(exc)[:300]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"dequeue failed: {type(exc).__name__}: {exc}"[:300]
    return ""


def _rollup_failures(rollup: Any) -> list[tuple[str, str]]:
    failed: list[tuple[str, str]] = []
    if not isinstance(rollup, list):
        return failed
    for check in rollup:
        if not isinstance(check, dict):
            continue
        name = str(check.get("name") or check.get("context") or "check")
        if str(check.get("__typename") or "") == "StatusContext":
            state = str(check.get("state") or "").upper()
            if state in _FAILED_STATES:
                failed.append((name, state))
            continue
        status = str(check.get("status") or "").upper()
        conclusion = str(check.get("conclusion") or "").upper()
        if status == "COMPLETED" and conclusion in _FAILED_CONCLUSIONS:
            failed.append((name, conclusion))
    return failed


def _classify_failures(failures: Sequence[tuple[str, str]]) -> tuple[str, str]:
    if not failures:
        return "", ""
    names = ", ".join(
        f"{name} ({conclusion or 'FAILURE'})" for name, conclusion in failures[:6]
    )
    hard = [
        item for item in failures
        if str(item[1]).upper() not in _FLAKE_CONCLUSIONS
    ]
    if hard:
        return "red", f"merge queue check failed: {names}"
    return "flake", f"merge queue check flaked: {names}"


def probe_ejection_evidence(
    gh_bin: str,
    slug: str,
    pr_number: int,
    *,
    group_head: str = "",
    pr_head: str = "",
    rollup: Any = None,
    merge_state: str = "",
    cwd: Any = None,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Best-effort classification of why GitHub removed a PR from its queue."""
    evidence: dict[str, Any] = {
        "pr_number": int(pr_number),
        "group_head": group_head,
        "pr_head": pr_head,
        "merge_state": merge_state,
        "check_runs": [],
        "timeline_reason": "",
    }
    state_upper = str(merge_state or "").upper()
    if state_upper in {"DIRTY", "BEHIND"}:
        return {
            "class": "conflict",
            "reason": f"merge state {state_upper}",
            "evidence": evidence,
        }
    if slug_valid(slug):
        sha = group_head or pr_head
        if sha:
            rc, out, _err = _run_gh(
                gh_bin,
                ["api", f"repos/{slug}/commits/{sha}/check-runs"],
                cwd=cwd,
                gh_run=gh_run,
            )
            if rc == 0:
                try:
                    payload = json.loads(out or "{}")
                except ValueError:
                    payload = {}
                runs = payload.get("check_runs") if isinstance(payload, dict) else []
                failures: list[tuple[str, str]] = []
                for run in runs if isinstance(runs, list) else []:
                    if not isinstance(run, dict):
                        continue
                    name = str(run.get("name") or "check")
                    status = str(run.get("status") or "").upper()
                    conclusion = str(run.get("conclusion") or "").upper()
                    evidence["check_runs"].append(
                        {
                            "name": name,
                            "status": status,
                            "conclusion": conclusion,
                            "url": str(run.get("html_url") or run.get("details_url") or ""),
                        }
                    )
                    if status == "COMPLETED" and conclusion in _FAILED_CONCLUSIONS:
                        failures.append((name, conclusion))
                if failures:
                    klass, reason = _classify_failures(failures)
                    return {"class": klass, "reason": reason, "evidence": evidence}
        rc, out, _err = _run_gh(
            gh_bin,
            ["api", f"repos/{slug}/issues/{int(pr_number)}/timeline"],
            cwd=cwd,
            gh_run=gh_run,
        )
        if rc == 0:
            try:
                events = json.loads(out or "[]")
            except ValueError:
                events = []
            for event in events if isinstance(events, list) else []:
                if not isinstance(event, dict):
                    continue
                name = str(event.get("event") or "")
                if "removed_from_merge_queue" not in name:
                    continue
                reason = str(
                    event.get("reason")
                    or event.get("removed_from_merge_queue_reason")
                    or event.get("detail")
                    or ""
                )
                if reason:
                    evidence["timeline_reason"] = reason
    rollup_failures = _rollup_failures(rollup)
    if rollup_failures:
        klass, reason = _classify_failures(rollup_failures)
        if evidence["timeline_reason"]:
            reason = f"{reason}; removed: {evidence['timeline_reason']}"
        return {"class": klass, "reason": reason, "evidence": evidence}
    timeline = str(evidence["timeline_reason"]).lower()
    if timeline:
        if any(token in timeline for token in ("conflict", "branch", "behind", "dirty")):
            return {
                "class": "conflict",
                "reason": f"merge queue removed the PR: {evidence['timeline_reason']}",
                "evidence": evidence,
            }
        if any(token in timeline for token in ("cancel", "timeout", "timed out", "runner", "infra")):
            return {
                "class": "flake",
                "reason": f"merge queue flake: {evidence['timeline_reason']}",
                "evidence": evidence,
            }
        if any(token in timeline for token in ("fail", "check", "gate")):
            return {
                "class": "red",
                "reason": f"merge queue removed the PR: {evidence['timeline_reason']}",
                "evidence": evidence,
            }
    reason = f"merge state {state_upper or 'unknown'}"
    if timeline:
        reason = f"{reason}; removed: {evidence['timeline_reason']}"
    return {"class": "unknown", "reason": reason, "evidence": evidence}


def measure_merge_group_seconds(
    gh_bin: str,
    slug: str,
    *,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    cwd: Any = None,
    sample: int = 5,
) -> tuple[int | None, list[int]]:
    """Median duration of recent completed merge-group runs, plus the samples."""
    if not slug_valid(slug):
        return None, []
    size = max(1, min(int(sample or 5), 10))
    rc, out, _err = _run_gh(
        gh_bin,
        [
            "api",
            f"repos/{slug}/actions/runs?event=merge_group&status=completed&per_page={size}",
        ],
        cwd=cwd,
        gh_run=gh_run,
    )
    if rc != 0:
        return None, []
    try:
        data = json.loads(out or "{}")
    except ValueError:
        return None, []
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    durations: list[int] = []
    for run in runs if isinstance(runs, list) else []:
        if not isinstance(run, dict):
            continue
        start = str(run.get("run_started_at") or run.get("created_at") or "")
        end = str(run.get("updated_at") or "")
        try:
            seconds = (
                datetime.fromisoformat(end.replace("Z", "+00:00")).timestamp()
                - datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp()
            )
        except ValueError:
            continue
        if seconds >= 0:
            durations.append(int(seconds))
    if not durations:
        return None, []
    ordered = sorted(durations)
    median = ordered[len(ordered) // 2] if len(ordered) % 2 else (
        ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]
    ) // 2
    return int(median), durations


def last_merge_group_seconds(
    gh_bin: str,
    slug: str,
    gh_run: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    *,
    sample: int = 5,
) -> int | None:
    median, _samples = measure_merge_group_seconds(
        gh_bin, slug, gh_run=gh_run, sample=sample
    )
    return median


def adaptive_wait_budget(
    depth: int,
    group_seconds: int | float | None,
    *,
    drift_ratio: float = 0.5,
    previous_budget: float | None = None,
    previous_depth: int | None = None,
    current_depth: int | None = None,
) -> tuple[int, bool]:
    """Queue drain budget from depth x measured merge-group duration.

    No fixed wall-clock timeout: a slower queue raises the budget and a faster
    one lowers it.  ``rebased`` is true when the new budget drifted more than
    ``drift_ratio`` (or the observed depth changed), so the caller rebases the
    stored deadline and records the fact.
    """
    group = float(group_seconds) if group_seconds and group_seconds > 0 else DEFAULT_MERGE_GROUP_SECONDS
    depth_now = max(1, int(depth))
    budget = int(max(group, depth_now * group * 1.5 + group))
    rebased = False
    if previous_budget and previous_budget > 0:
        delta = abs(budget - float(previous_budget)) / float(previous_budget)
        if delta > max(0.0, float(drift_ratio)):
            rebased = True
    if (
        previous_depth is not None
        and current_depth is not None
        and int(previous_depth) != int(current_depth)
    ):
        rebased = True
    return budget, rebased


def merge_group_record(row: Any) -> dict[str, Any]:
    """Test helper seam: a workflow-run mapping's measured duration."""
    return row if isinstance(row, dict) else {}


def emit_queue_event(
    db: Any,
    pr_number: int,
    event_type: str,
    payload: Mapping[str, Any],
    *,
    actor: str = "runtime",
) -> None:
    body = {"pr_number": int(pr_number), "at": time.time(), **dict(payload)}
    db.append_event("pr", str(int(pr_number)), event_type, actor=actor, payload=body)


def merge_queue_states(
    db: Any, numbers: Sequence[int] | None = None, *, now: float | None = None
) -> dict[int, dict[str, Any]]:
    """Per-PR merge-queue state folded from the append-only ``pr.merge_queue_*`` events."""
    wanted = {int(number) for number in numbers} if numbers is not None else None
    moment = time.time() if now is None else float(now)
    states: dict[int, dict[str, Any]] = {}
    for event in db.list_recent_events(
        entity_type="pr", search=_MERGE_QUEUE_EVENT_PREFIX, limit=1000
    ):
        if not str(event.event_type).startswith(_MERGE_QUEUE_EVENT_PREFIX):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        try:
            number = int(payload.get("pr_number") or event.entity_id)
        except (TypeError, ValueError):
            continue
        if wanted is not None and number not in wanted:
            continue
        record = states.setdefault(
            number,
            {
                "state": "",
                "head_sha": "",
                "entered_head": "",
                "ejection_head": "",
                "ejections": 0,
                "ejection_reason": "",
                "enqueued_at": 0.0,
                "waited_s": 0,
                "group_head": "",
                "position": None,
                "batch_id": "",
            },
        )
        at = float(payload.get("at") or 0.0)
        head = str(payload.get("head_sha") or "")
        if event.event_type == "pr.merge_queue_enqueued":
            record.update(
                state="armed",
                head_sha=head,
                enqueued_at=at,
                entered_head="",
                batch_id=str(payload.get("batch_id") or ""),
                position=payload.get("position"),
            )
        elif event.event_type == "pr.merge_queue_entered":
            record.update(
                state="queued",
                entered_head=head or record["head_sha"],
                group_head=str(payload.get("group_head") or ""),
                position=payload.get("position"),
            )
        elif event.event_type == "pr.merge_queue_ejected":
            record.update(
                state="ejected",
                ejections=record["ejections"] + 1,
                ejection_head=head,
                ejection_reason=str(payload.get("reason") or ""),
                group_head=str(payload.get("group_head") or record.get("group_head") or ""),
            )
        elif event.event_type == "pr.merge_queue_rearmed":
            record.update(
                state="armed",
                head_sha=head,
                enqueued_at=at,
                entered_head="",
                batch_id=str(payload.get("batch_id") or ""),
            )
    for record in states.values():
        record["waited_s"] = int(max(0.0, moment - float(record["enqueued_at"] or 0.0)))
    return states

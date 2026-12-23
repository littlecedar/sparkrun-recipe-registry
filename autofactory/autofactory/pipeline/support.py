"""Stage handlers for the support track: backlog, research, authoring, verification.

Support work uses the same bounded ``omp`` runner and isolated workspace as the
production pipeline, but it never advances a recipe through the production
gates and it leases nodes only for an explicitly requested verification boot.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re
import secrets
import shlex
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from autofactory import escalation as escalation_evidence
from autofactory import gates
from autofactory import readme_index
from autofactory import support_context
from autofactory.commit_message import support_commit, support_pr_body
from autofactory.config import FactoryConfig
from autofactory.db import FactoryDB
from autofactory.executor import ArmExecutor, ExecutionRequest, parse_recipe_meta
from autofactory.fleet import check_port_conflicts, snapshot_dir_for_model
from autofactory.identity import code_identity
from autofactory.leases import LeaseManager
from autofactory.models import (
    ConflictError,
    Gate,
    GateStatus,
    GateType,
    InvalidTransitionError,
    Item,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    RunnerKind,
    Stage,
    TRACK_TRANSITIONS,
    Track,
    utc_now_iso,
)
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline import stage_run_progress
from autofactory.pipeline.asset import (
    MissingAssetIdentity,
    ensure_asset_for_consumer,
    normalize_model_repo,
    requeue_consumer_for_asset,
)
from autofactory.pipeline.merge import (
    ensure_merge_fix_item,
    is_batch_repair,
    linked_pr_number,
    merge_fix,
    note_repair_completed,
    pr_input_state,
    probe_pr_state,
    repair_batch_effectiveness,
    repair_batch_members,
    repair_class,
    repair_effectiveness,
    seed_repair_head,
    repair_member_numbers,
    repair_supersession,
    run_merge_stage,
    set_repair_member_outcome,
)
from autofactory.watchdog import read_node_mem_avail_gib
from autofactory.workspace import (
    IsolatedWorkspace,
    PublishedPR,
    WorkspaceError,
    autofix_mechanical_findings,
    validation_finding_evidence,
)


SUPPORT_BOOT_BACKOFF_S = 60.0
# A merge-repair verification that is only waiting on pending GitHub checks
# requeues with backoff instead of failing and escalating.
REPAIR_CHECK_WAIT_S = 60.0
# The assembled support prompt (template plus stage input) refuses above this
# size with ``prompt_over_budget`` instead of sending a turn the model cannot
# read; the prompt rides the child's stdin, never its argv.
SUPPORT_PROMPT_BUDGET_CHARS = 180_000
# A support turn that fails validation or cannot be applied is retried in place
# with the exact failure and prior payload injected; only then does a tier-3
# technical card open (the owner ruling: no silent or opaque support failure).
SUPPORT_TURN_ATTEMPTS = 3
# A daemon restart, host OOM or storage outage is force majeure: free retries,
# never a consumed attempt.  The cap only stops a flapping daemon from looping.
SUPPORT_INTERRUPTIONS = 3
# A turn stopped because the operator paused the scheduler mid-retry returns to
# the same stage; it is neither a failure nor an episode boundary.
PAUSE_REQUEUE_REASON = "scheduler paused mid-retry; requeued"

# Pre-registered Picom memory-growth measurement (family #27, census §4f). The
# values are module constants, not item state: the authoring payload schema has
# no `measure` key, so a measurement spec must survive as code the verifying
# daemon actually runs.
MEMORY_GROWTH_RECIPE = "attic/ds4/zz-ds4-1017-picom-memory-growth.yaml"
MEMORY_GROWTH_MEASURE: dict[str, Any] = {
    # 983,040 tokens: the proven ~1M prefill that leaves reply headroom on the
    # 1,048,576-position slot.
    "prompt_tokens": 983040,
    "repeats": 10,
    "max_tokens": 16,
    "sample_interval_s": 5.0,
    "settle_s": 30.0,
    "cap_gib_per_rank": 4.0,
    "prompt_token_tolerance": 0.01,
    "request_timeout_s": 900.0,
}
# One repeated unit is ~10 tokens for the checkpoint's tokenizer; the calibration
# request measures the real ratio before the ~1M-token prompt is sent.
MEMORY_GROWTH_FILLER = "the quick brown fox jumps over the lazy dog. "
MEMORY_GROWTH_CALIBRATION_UNITS = 2048
# A repeat the serve answers from its prefix cache admits no new n-grams, so a
# flat memory series proves nothing about the n-gram cache. Every request ends
# with a unique nonce (fresh n-grams) and the serve log's `cached` count must
# show at least one repeat with a real miss: cached < prompt - this tolerance.
MEMORY_GROWTH_CACHE_TOLERANCE = 32
MEMORY_GROWTH_NONCE_WORDS = 96
# Upstream's own row-store measurement (Picom docs/engram.md §Cache): the
# 4.2M-token code+prose+golden corpus leaves 1.5/3.0/4.3/5.5 GiB of distinct
# 264-byte rows on ranks 0-3, so about 383/767/1099/1406 B of admitted cache
# per new token. The worst rank bounds a "cap not reached" verdict.
MEMORY_GROWTH_ENGRAM_BYTES_PER_TOKEN = (383, 767, 1099, 1406)
_MEMORY_GROWTH_WORDS = (
    "amber", "basil", "cedar", "daisy", "ember", "fable", "garnet", "hazel",
    "indigo", "juniper", "kelp", "lilac", "maple", "nectar", "olive", "pepper",
    "quartz", "rowan", "saffron", "thyme", "umber", "violet", "willow", "yarrow",
    "zephyr", "acorn", "birch", "cobalt", "dune", "elm", "fern", "glade",
    "harbor", "iris", "jade", "kite", "lantern", "meadow", "nimbus", "orchid",
    "pebble", "quill", "reed", "stone", "tulip", "urchin", "valley", "wren",
    "aspen", "bramble", "clover", "drift", "echo", "flint", "grove", "hollow",
    "inlet", "jasper", "kestrel", "lark", "moss", "nutmeg", "otter", "pine",
)
# The engine's own request line, e.g.
#   req 3 session 1883884883017730: prompt 982805 (cached 20482), completion 11, stop
_MEMORY_GROWTH_SERVE_RE = re.compile(
    r"req \d+ session \d+: prompt (\d+) \(cached (\d+)\)"
)


def _memory_growth_nonce() -> str:
    """A fresh tail for one request: new n-grams the prefix cache cannot hold."""
    return " ".join(
        secrets.choice(_MEMORY_GROWTH_WORDS) for _ in range(MEMORY_GROWTH_NONCE_WORDS)
    )


def _memory_growth_serve_cached(log_text: str) -> list[tuple[int, int]]:
    """(prompt_tokens, cached_tokens) per served request, in request order."""
    return [
        (int(match.group(1)), int(match.group(2)))
        for match in _MEMORY_GROWTH_SERVE_RE.finditer(log_text)
    ]


# The engine and front-end write their request lines here; the executor's own
# serve-log harvest reads the same file, so the validity gate and the harvested
# evidence cannot disagree about which lines existed.
MEMORY_GROWTH_SERVE_LOG = "/tmp/sparkrun_serve.log"


def _memory_growth_serve_log(rank: Any, transport: Any) -> str:
    """The rank's serve log (the harvest's own source), or ``""`` when unreadable."""
    try:
        res = transport.run(
            rank.node,
            f"docker exec -i {shlex.quote(rank.container)} cat {MEMORY_GROWTH_SERVE_LOG}",
            timeout=60.0,
        )
    except Exception:  # noqa: BLE001 - an unreadable log makes the series invalid, not the boot
        return ""
    return res.stdout if res.ok else ""


def _memory_growth_validity(
    entries: list[tuple[int, int]],
    repeats: int,
    tolerance: int = MEMORY_GROWTH_CACHE_TOLERANCE,
) -> dict[str, Any]:
    """Judge whether the repeats could have grown an n-gram cache at all.

    ``entries`` are ``(prompt_tokens, cached_tokens)`` in request order: the
    cold prefill first, then the repeats. A repeat served entirely from the
    prefix cache admits no new n-grams, so a series whose repeats are all
    (nearly) fully cached is vacuous however flat its memory samples are.
    """
    rows = [
        {"prompt_tokens": prompt, "cached_tokens": cached, "new_tokens": prompt - cached}
        for prompt, cached in entries
    ]
    observed = entries[1:]
    if len(entries) < repeats + 1:
        valid = False
        reason = (
            f"the serve log exposed {len(entries)} of {repeats + 1} measurement "
            "requests; cache misses cannot be proven"
        )
    elif not observed:
        valid = False
        reason = "no repeat request reached the serve"
    else:
        vacuous = [prompt - cached <= tolerance for prompt, cached in observed]
        valid = not all(vacuous)
        reason = (
            ""
            if valid
            else "every repeat was a prefix-cache hit "
            f"(cached >= prompt - {tolerance} tokens); the series is vacuous"
        )
    return {
        "valid": valid,
        "rule": f"invalid when every repeat has cached >= prompt - {tolerance}",
        "tolerance_tokens": tolerance,
        "repeats": len(observed),
        "requests": rows,
        "reason": reason,
    }


def _memory_growth_prompt_units(
    endpoint: str,
    measure: dict[str, Any],
) -> tuple[str, int]:
    """Calibrate the filler's tokens-per-unit, then size the ~1M-token prompt."""
    target = int(measure["prompt_tokens"])
    tolerance = float(measure["prompt_token_tolerance"])
    timeout = float(measure["request_timeout_s"])
    max_tokens = int(measure["max_tokens"])
    calib_text = MEMORY_GROWTH_FILLER * MEMORY_GROWTH_CALIBRATION_UNITS
    calib_tokens = _memory_growth_request(endpoint, calib_text, max_tokens, timeout)
    if calib_tokens <= 0:
        raise RuntimeError("memory-growth calibration returned no prompt_tokens")
    tokens_per_unit = calib_tokens / MEMORY_GROWTH_CALIBRATION_UNITS
    units = max(1, round(target / tokens_per_unit))
    prompt = MEMORY_GROWTH_FILLER * units
    # The exact count is confirmed on the first measured request; this guards
    # only against a filler that cannot reach the target at all.
    projected = units * tokens_per_unit
    if abs(projected - target) > target * tolerance:
        raise RuntimeError(
            f"memory-growth prompt projects {projected:.0f} tokens, target {target}"
        )
    return prompt, target


def _memory_growth_request(
    endpoint: str,
    prompt: str,
    max_tokens: int,
    timeout: float,
) -> int:
    """POST one chat completion; return ``usage.prompt_tokens``."""
    url = endpoint.rstrip("/") + "/v1/chat/completions"
    body = json.dumps(
        {
            "model": "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
            "stream": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode("utf-8", "replace")
        raise RuntimeError(
            f"memory-growth request failed: HTTP {exc.code}: {detail}"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError("memory-growth request returned a non-object payload")
    usage = payload.get("usage")
    tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    if not isinstance(tokens, int):
        raise RuntimeError(f"memory-growth request returned no usage.prompt_tokens: {payload!r}"[:500])
    return tokens


def _memory_growth_admission(
    requests: list[dict[str, Any]], cap_gib: float
) -> dict[str, Any]:
    """Admitted n-gram cache bytes per repeat, from the serve's new-token counts."""
    rate = max(MEMORY_GROWTH_ENGRAM_BYTES_PER_TOKEN)
    per_repeat = [
        {
            "request": index,
            "prompt_tokens": int(row.get("prompt_tokens") or 0),
            "cached_tokens": int(row.get("cached_tokens") or 0),
            "admitted_tokens": max(0, int(row.get("new_tokens") or 0)),
            "admitted_bytes": max(0, int(row.get("new_tokens") or 0)) * rate,
        }
        for index, row in enumerate(requests)
    ]
    tokens_total = sum(row["admitted_tokens"] for row in per_repeat)
    bytes_total = tokens_total * rate
    cap_bytes = int(round(cap_gib * 1024**3))
    return {
        "per_repeat": per_repeat,
        "admitted_tokens_total": tokens_total,
        "admitted_bytes_total": bytes_total,
        "bytes_per_token_worst_rank": rate,
        "bytes_per_token_by_rank": list(MEMORY_GROWTH_ENGRAM_BYTES_PER_TOKEN),
        "cap_bytes": cap_bytes,
        "cap_reached": bytes_total >= cap_bytes,
        "note": (
            "admitted bytes are estimated at the worst rank's upstream row-store "
            "rate; admitted below the cap there proves it below on every rank"
        ),
    }


def _memory_growth_cap_verdict(
    admission: dict[str, Any], rank_stats: dict[str, Any], cap_gib: float
) -> tuple[bool, str]:
    """(cap confirmed, one-sentence verdict) for the measured series."""
    peaks = [float(stats.get("peak_growth_gib") or 0.0) for stats in rank_stats.values()]
    warrants = [bool(stats.get("within_cap")) for stats in rank_stats.values()]
    bounded = admission["cap_reached"] and bool(warrants) and all(warrants)
    admitted_gib = admission["admitted_bytes_total"] / 1024**3
    max_peak = max(peaks) if peaks else 0.0
    if bounded:
        return True, (
            f"cap confirmed: admitted {admitted_gib:.2f} GiB >= {cap_gib:.1f} GiB and "
            f"every rank's growth stayed within it (peak {max_peak:.3f} GiB)"
        )
    if admission["cap_reached"]:
        over = sorted(nid for nid, s in rank_stats.items() if not s.get("within_cap"))
        return False, (
            f"cap exceeded: admitted {admitted_gib:.2f} GiB >= {cap_gib:.1f} GiB and "
            f"rank(s) {', '.join(over) or 'unknown'} grew past it"
        )
    return False, (
        f"growth ≤ {max_peak:.3f} GiB; cap not reached (admitted "
        f"{admitted_gib:.3f} GiB of the {cap_gib:.1f} GiB budget)"
    )


def _memory_growth_rank_stats(
    series: list[dict[str, Any]], baseline: float | None, cap_gib: float
) -> dict[str, Any]:
    values = [s["mem_available_gib"] for s in series if s["mem_available_gib"] is not None]
    if baseline is None or not values:
        return {"samples": len(series), "readable_samples": len(values)}
    tail = values[-3:] if len(values) >= 3 else values
    plateau_available = sum(tail) / len(tail)
    peak_growth = max(0.0, baseline - min(values))
    plateau_growth = max(0.0, baseline - plateau_available)
    return {
        "samples": len(series),
        "readable_samples": len(values),
        "baseline_gib": round(baseline, 3),
        "min_available_gib": round(min(values), 3),
        "peak_growth_gib": round(peak_growth, 3),
        "plateau_growth_gib": round(plateau_growth, 3),
        # A plateau is reached when the last samples sit within 0.25 GiB of the
        # peak consumption; a still-climbing series does not.
        "plateau_reached": (peak_growth - plateau_growth) <= 0.25,
        "cap_gib": cap_gib,
        "within_cap": peak_growth <= cap_gib,
        "series": series,
    }


def _measure_memory_growth(ctx: Any, measure: dict[str, Any]) -> dict[str, Any]:
    """Hold the live serve through a ~1M-token prompt plus repeats, sampling every rank."""
    transport = getattr(ctx, "transport", None)
    if transport is None:
        raise RuntimeError(
            "memory-growth measurement needs the executor's live SSH transport"
        )
    ranks = list(getattr(ctx, "rank_containers", ()) or ())
    if not ranks:
        raise RuntimeError("memory-growth measurement needs per-rank containers")
    endpoint = str(getattr(ctx, "endpoint", "") or "")
    if not endpoint:
        raise RuntimeError("memory-growth measurement needs a serving endpoint")
    interval = float(measure["sample_interval_s"])
    settle_s = float(measure["settle_s"])
    cap_gib = float(measure["cap_gib_per_rank"])
    target = int(measure["prompt_tokens"])
    tolerance = float(measure["prompt_token_tolerance"])
    max_tokens = int(measure["max_tokens"])
    timeout = float(measure["request_timeout_s"])

    started = time.time()
    started_mono = time.monotonic()
    samples: dict[str, list[dict[str, Any]]] = {rank.node.node_id: [] for rank in ranks}
    lock = threading.Lock()
    stop = threading.Event()

    def sample_once() -> None:
        at = time.monotonic() - started_mono
        for rank in ranks:
            gib = read_node_mem_avail_gib(rank.node, transport)
            with lock:
                samples[rank.node.node_id].append({"t_s": round(at, 1), "mem_available_gib": gib})

    def sampler() -> None:
        while not stop.wait(interval):
            sample_once()

    # Pre-prompt baseline, then one sample per rank per interval through the
    # requests and the settle window.
    sample_once()
    thread = threading.Thread(target=sampler, name="memory-growth-sampler", daemon=True)
    thread.start()
    prompt_tokens: list[int] = []
    try:
        base_prompt, _ = _memory_growth_prompt_units(endpoint, measure)
        for _ in range(1 + int(measure["repeats"])):
            # The unique tail is the experiment: without it every repeat is a
            # prefix-cache hit and the memory series says nothing.
            tokens = _memory_growth_request(
                endpoint,
                base_prompt + " " + _memory_growth_nonce(),
                max_tokens,
                timeout,
            )
            if abs(tokens - target) > target * tolerance:
                raise RuntimeError(
                    f"memory-growth prompt measured {tokens} tokens, outside "
                    f"1% of the pre-registered {target}"
                )
            prompt_tokens.append(tokens)
        stop.wait(settle_s)
    finally:
        stop.set()
        thread.join(timeout=max(30.0, interval * 2 + 20.0 * len(ranks)))

    # The serve's own request lines carry the cache verdict: a repeat with
    # cached ~= prompt never admitted a new n-gram. The log can lag a few
    # seconds behind the last request, so read it until every request shows.
    serve_log = ""
    entries: list[tuple[int, int]] = []
    repeats = int(measure["repeats"])
    head = ranks[0]
    deadline = time.monotonic() + 90.0
    while True:
        serve_log = _memory_growth_serve_log(head, transport)
        entries = [
            entry
            for entry in _memory_growth_serve_cached(serve_log)
            if entry[0] >= target * 0.9
        ][-(1 + repeats):]
        if len(entries) >= 1 + repeats or time.monotonic() >= deadline:
            break
        time.sleep(10.0)
    validity = _memory_growth_validity(entries, repeats)
    engram_lines = [line.strip() for line in serve_log.splitlines() if "Engram" in line]
    engram_cap = re.search(r"Engram cache's ([\d.]+)", "\n".join(engram_lines))
    engram = {
        "found": bool(engram_lines),
        "cap_gib": float(engram_cap.group(1)) if engram_cap else None,
        "evidence": engram_lines[:5],
    }

    with lock:
        series_by_rank = {nid: list(rows) for nid, rows in samples.items()}

    rank_stats: dict[str, Any] = {}
    for rank in ranks:
        nid = rank.node.node_id
        rows = series_by_rank.get(nid, [])
        baseline = next(
            (r["mem_available_gib"] for r in rows if r["mem_available_gib"] is not None),
            None,
        )
        rank_stats[nid] = _memory_growth_rank_stats(rows, baseline, cap_gib)
        rank_stats[nid]["rank_container"] = rank.container

    admission = _memory_growth_admission(validity.get("requests") or [], cap_gib)
    bounded, cap_verdict = _memory_growth_cap_verdict(admission, rank_stats, cap_gib)

    result = {
        "kind": "memory-growth",
        "ok": True,
        "recipe": MEMORY_GROWTH_RECIPE,
        "measure": dict(measure),
        "prompt_tokens_target": target,
        "prompt_tokens_confirmed": prompt_tokens,
        "requests": len(prompt_tokens),
        "sample_interval_s": interval,
        "settle_s": settle_s,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cap_gib_per_rank": cap_gib,
        "ranks": rank_stats,
        "validity": validity,
        "engram_preallocation": engram,
        "admission": admission,
        "cap_reached": admission["cap_reached"],
        # The cap is confirmed only when the harness actually admitted its
        # budget; a flat plateau below it proves nothing about the cap.
        "bounded": bounded,
        "cap_verdict": cap_verdict,
    }
    out_path = Path(ctx.local_receipt_dir) / "memory-growth.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    return result


def _memory_growth_on_ready(measure: dict[str, Any]):
    """Build the on_ready callback that runs the pre-registered measurement."""

    def _callback(ctx: Any) -> dict[str, Any]:
        return _measure_memory_growth(ctx, measure)

    return _callback


class SupportStageError(Exception):
    """A support stage cannot continue without operator repair or a retry."""


@dataclass(frozen=True)
class SupportStageResult:
    ok: bool
    item: Item
    deferred: bool = False
    gate: Gate | None = None
    receipt: Any = None
    error: str = ""
    error_class: str = ""
    detail: str = ""
    exec_status: str = ""
    findings: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class _BootOutcome:
    status: str  # "ok" | "deferred" | "failed"
    evidence: dict[str, Any] | None = None
    receipt: Any = None
    error: str = ""
    error_class: str = ""
    detail: str = ""
    exec_status: str = ""
    gate: Gate | None = None
    run_id: str = ""
    missing_asset: bool = False
    asset_item_id: str = ""
    # Pair bookkeeping: every leg's receipt, oldest first.  A one-leg boot leaves
    # it empty.
    receipts: tuple[Any, ...] = ()


def _support_state(item: Item) -> dict[str, Any]:
    support = item.spec.get("support") if isinstance(item.spec, dict) else None
    return dict(support) if isinstance(support, dict) else {}


def _repair_batch_context(
    item: Item, cfg: FactoryConfig, *, probe: bool
) -> dict[str, Any]:
    """The batch's class and members for the stage input; live PR state when verifying."""
    members: list[dict[str, Any]] = []
    for member in repair_batch_members(item):
        entry = {
            key: member.get(key)
            for key in (
                "pr_number",
                "pr_url",
                "head_branch",
                "head_sha",
                "outcome",
                "reason",
                "evidence",
                "card_id",
            )
        }
        if probe:
            number = int(member.get("pr_number") or 0)
            state = pr_input_state(probe_pr_state(cfg, number)) if number > 0 else None
            entry.update(
                {
                    "state": str((state or {}).get("state") or ""),
                    "live_head": str((state or {}).get("head_sha") or ""),
                    "check_verdict": str((state or {}).get("check_verdict") or ""),
                }
            )
        members.append(entry)
    return {"class": repair_class(item), "members": members}


def _single_repair_pending_detail(
    item: Item, pr_state: dict[str, Any] | None
) -> str:
    """The wait detail when a single-PR repair's pushed head is awaiting CI."""
    if not isinstance(pr_state, dict) or not pr_state:
        return ""
    effective, reason, evidence = repair_effectiveness(item, None, pr_state=pr_state)
    if effective or reason != "repair_check_pending":
        return ""
    number = int(evidence.get("pr_number") or 0)
    head = str(evidence.get("new_head") or "")[:12]
    return (
        f"repair PR #{number} head {head} checks are still pending; "
        "re-verify once CI concludes"
    )


def _batch_repair_pending_detail(
    batch_context: dict[str, Any] | None, db: FactoryDB
) -> str:
    """The wait detail when every live batch member is only awaiting pending CI."""
    if not isinstance(batch_context, dict):
        return ""
    pending: list[str] = []
    for member in batch_context.get("members") or []:
        if not isinstance(member, dict):
            return ""
        outcome = str(member.get("outcome") or "")
        if outcome == "dropped":
            card = db.get_item(str(member.get("card_id") or ""))
            if card is None or card.stage is Stage.RETIRED:
                return ""
            continue
        state = str(member.get("state") or "").upper()
        if outcome == "skipped":
            if state in {"MERGED", "CLOSED"}:
                continue
            return ""
        if outcome != "fixed":
            return ""
        if state == "MERGED":
            continue
        old_head = str(member.get("head_sha") or "").strip()
        live_head = str(member.get("live_head") or "").strip()
        if state != "OPEN" or not old_head or not live_head or live_head == old_head:
            return ""
        verdict = str(member.get("check_verdict") or "")
        if verdict == "green":
            continue
        if verdict == "pending":
            pending.append(f"#{int(member.get('pr_number') or 0)}")
            continue
        return ""
    if not pending:
        return ""
    return (
        f"repair checks are still pending on {', '.join(pending)}; "
        "re-verify once CI concludes"
    )


def _support_spec(
    item: Item, updates: dict[str, Any], *, remove: tuple[str, ...] = ()
) -> dict[str, Any]:
    support = _support_state(item)
    for key in remove:
        support.pop(key, None)
    support.update(updates)
    return {**item.spec, "support": support}


def _repair_pr_checks_pending(item: Item, pr_state: Any) -> bool:
    """Whether a single repair PR's moved head is still waiting on GitHub checks."""
    if is_batch_repair(item):
        return False
    fix = merge_fix(item)
    if not fix:
        return False
    recorded = pr_state if isinstance(pr_state, dict) else {}
    if str(recorded.get("state") or "").upper() != "OPEN":
        return False
    old_head = str(fix.get("head_sha") or "").strip()
    new_head = str(recorded.get("head_sha") or "").strip()
    if not old_head or not new_head or new_head == old_head:
        return False
    return str(recorded.get("check_verdict") or "") == "pending"


def _defer_pending_repair(
    db: FactoryDB, item: Item, pr_state: Any, *, actor: str
) -> SupportStageResult | None:
    """Wait on a repair PR's pending checks instead of failing the turn."""
    if not _repair_pr_checks_pending(item, pr_state):
        return None
    current = db.get_item(item.id) or item
    number = int(merge_fix(current).get("pr_number") or 0)
    head = str(pr_state.get("head_sha") or "")
    detail = (
        f"PR #{number} checks are still pending on {head[:12]}; "
        "verification waits for CI to settle"
    )
    return SupportStageResult(
        ok=True,
        item=current,
        deferred=True,
        error=detail[:280],
        error_class="repair_checks_pending",
        detail=detail[:2000],
        exec_status="deferred",
    )


def requeue_paused_item(db: FactoryDB, item: Item, *, actor: str) -> Item:
    """Return a turn stopped by a scheduler pause to its stage without a gate."""
    current = db.get_item(item.id) or item
    if current.status not in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
        return current
    updated = db.transition_item(
        current.id,
        to_status=ItemStatus.QUEUED,
        expected_status=current.status,
        updates={"next_retry_at": 0.0},
        actor=actor,
        reason=PAUSE_REQUEUE_REASON,
    )
    db.append_event(
        "item",
        current.id,
        "support.paused",
        actor=actor,
        payload={"reason": PAUSE_REQUEUE_REASON, "stage": current.stage.value},
    )
    return updated


def _number_sum(*values: Any) -> float | None:
    numbers = [
        float(v)
        for v in values
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    return sum(numbers) if numbers else None


def _open_owner_card(
    db: FactoryDB,
    item: Item,
    gate_type: GateType,
    summary: str,
    *,
    details: dict[str, Any],
    actor: str,
) -> Gate | None:
    """Open an owner card, or merge the need into the item's one open owner card.

    ``None`` means creation-time autonomy resolved the need: the item advanced
    (or holds a recorded decision) and no card exists to merge into.

    Every card asks one short sentence naming the concrete spend; the rationale
    goes to ``why`` and operational instructions never appear as owner text.
    """
    details = dict(details)
    requirements = [
        dict(req)
        for req in list(details.get("requirements") or [])[:10]
        if isinstance(req, dict)
    ]
    kind = str(details.get("decision_kind") or details.get("boundary") or "").strip()
    raw_question = str(details.get("question") or "").strip()
    question = gates.owner_question(
        kind=kind,
        question=raw_question,
        requirements=requirements,
        cost_usd=details.get("cost_usd"),
        duration_h=details.get("duration_h"),
    )
    if raw_question and " ".join(raw_question.split()) != question:
        why = str(details.get("why") or details.get("evidence") or "").strip()
        details["why"] = (f"{why}\n\n{raw_question}" if why else raw_question)[:2000]
    details["question"] = question
    details["items"] = [
        {
            "kind": str(req.get("kind") or "item")[:40],
            "summary": str(req.get("summary") or "")[:300],
        }
        for req in requirements
    ]
    details.setdefault(
        "on_approval", "The item resumes at its current stage with the decision recorded."
    )
    details.setdefault("on_decline", "Declining leaves the work unstarted.")
    for gate in db.list_gates(item_id=item.id):
        if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
            continue
        if gates.classify_gate(gate) != "owner":
            continue
        options = list(details.get("agent_options") or details.get("options") or [])
        merged = list(gate.details.get("merged_needs") or [])
        merged.append(
            {
                "summary": str(summary)[:300],
                "question": raw_question[:2000],
                "requirements": requirements[:10],
                "items": details["items"],
                "options": options[:10],
                "at": utc_now_iso(),
            }
        )
        db.annotate_gate(gate.id, "merged_needs", merged[-5:], actor=actor)
        known_items = [
            dict(item_)
            for item_ in list(gate.details.get("items") or [])
            if isinstance(item_, dict)
        ] or [
            {
                "kind": str(req.get("kind") or "item"),
                "summary": str(req.get("summary") or "")[:300],
            }
            for req in gate.details.get("requirements") or []
            if isinstance(req, dict)
        ]
        merged_items = (known_items + details["items"])[:10]
        cost = _number_sum(gate.details.get("cost_usd"), details.get("cost_usd"))
        hours = _number_sum(gate.details.get("duration_h"), details.get("duration_h"))
        db.annotate_gate(
            gate.id,
            "question",
            gates.owner_question(
                kind=str(
                    gate.details.get("decision_kind")
                    or gate.details.get("boundary")
                    or kind
                ),
                requirements=merged_items,
                cost_usd=cost,
                duration_h=hours,
            ),
            actor=actor,
        )
        if merged_items:
            db.annotate_gate(gate.id, "items", merged_items, actor=actor)
        if options:
            known = list(gate.details.get("agent_options") or [])
            db.annotate_gate(
                gate.id, "agent_options", (known + options)[:20], actor=actor
            )
        if item.status is ItemStatus.RUNNING:
            try:
                db.transition_item(
                    item.id,
                    to_status=ItemStatus.AWAITING_APPROVAL,
                    expected_status=ItemStatus.RUNNING,
                    expected_version=item.version,
                    actor=actor,
                    reason=f"merged need into owner card {gate.id}"[:300],
                )
            except (ConflictError, InvalidTransitionError):
                pass
        return db.get_gate(gate.id) or gate
    return gates.open_gate(db, item.id, gate_type, summary, details=details, actor=actor)


# A deploy prerequisite (the daemon must run the authored code) is operational,
# never a spend boundary: record it and let the item wait for the next daemon start.
DEPLOY_REQUIREMENT_KINDS: frozenset[str] = frozenset({"deploy", "operational"})
# A concrete asset, failure or money kind must not be relabelled as deploy just
# because its prose happens to mention the daemon.
_EXPLICIT_NON_DEPLOY_KINDS: frozenset[str] = frozenset(
    (
        *gates.ASSET_REQUIREMENT_KINDS,
        *gates.FAILURE_REQUIREMENT_KINDS,
        *gates.MONEY_REQUIREMENT_KINDS,
    )
)
DEPLOY_HINTS: tuple[str, ...] = (
    "daemon",
    "autofactory.service",
    "systemctl --user restart",
    "restart autofactory",
    "merge the support branch",
)


def _is_deploy_requirement(requirement: dict[str, Any]) -> bool:
    kind = str(requirement.get("kind") or "").strip().lower()
    if kind in DEPLOY_REQUIREMENT_KINDS:
        return True
    if kind in _EXPLICIT_NON_DEPLOY_KINDS:
        return False
    text = str(requirement.get("summary") or "").lower()
    return any(hint in text for hint in DEPLOY_HINTS)


def _is_deploy_escalation(escalation: dict[str, Any]) -> bool:
    kind = str(escalation.get("kind") or "").strip().lower()
    if kind in DEPLOY_REQUIREMENT_KINDS:
        return True
    requirements = [
        req
        for req in list(escalation.get("requirements") or [])
        if isinstance(req, Mapping)
    ]
    if requirements:
        return all(_is_deploy_requirement(req) for req in requirements)
    if kind in _EXPLICIT_NON_DEPLOY_KINDS:
        return False
    text = str(escalation.get("question") or "").lower()
    return any(hint in text for hint in DEPLOY_HINTS)


def _wait_for_deploy(
    db: FactoryDB,
    item: Item,
    *,
    summary: str,
    requirements: list[dict[str, Any]] | None = None,
    to_stage: Stage | None = None,
    actor: str,
) -> Item:
    """Record the daemon deploy this item waits for; no owner card, no retirement."""
    support = _support_state(item)
    deploy = support.get("deploy_required")
    deploy = dict(deploy) if isinstance(deploy, dict) else {}
    target = to_stage or item.stage
    deploy.update(
        {
            "summary": str(summary or "")[:4000],
            "requirements": [dict(req) for req in (requirements or [])][:10],
            "stage": target.value,
            "requested_at": utc_now_iso(),
            "deploy_head": code_identity(),
        }
    )
    deploy.pop("landed_at", None)
    spec = _spec_with(item, {"deploy_required": deploy}, tier=_delegation_tier(item))
    try:
        updated = db.transition_item(
            item.id,
            to_stage=target,
            to_status=ItemStatus.QUEUED,
            expected_stage=item.stage,
            expected_status=ItemStatus.RUNNING,
            expected_version=item.version,
            updates={"spec": spec, "next_retry_at": 0.0},
            actor=actor,
            reason="deploy prerequisite recorded; waiting for the next daemon start"[:300],
        )
    except (ConflictError, InvalidTransitionError):
        updated = db.get_item(item.id) or item
    if _delegation_state(item):
        _annotate_source(
            db,
            item,
            {
                "tier": _delegation_tier(item),
                "state": "active",
                "stage": target.value,
                "text": f"waiting for the daemon deploy: {str(summary)[:500]}",
            },
            actor=actor,
        )
    return updated


def _last_deploy_note(gate: Gate) -> tuple[str, str]:
    """The deploy note a waiting gate carries: (text, recorded_at)."""
    details = gate.details if isinstance(gate.details, dict) else {}
    handling = details.get("agent_handling")
    handling = handling if isinstance(handling, dict) else {}
    candidates: list[tuple[str, str]] = [
        (str(handling.get("waiting_reason") or ""), str(handling.get("started_at") or ""))
    ]
    updates = details.get("agent_updates")
    if isinstance(updates, list) and updates and isinstance(updates[-1], dict):
        last = updates[-1]
        candidates.append((str(last.get("text") or ""), str(last.get("at") or "")))
    hints = DEPLOY_HINTS + ("daemon deploy",)
    for text, at in candidates:
        lowered = text.lower()
        if text.strip() and any(hint in lowered for hint in hints):
            return text.strip(), at
    return "", ""


def deploy_wait_records(db: FactoryDB) -> list[dict[str, Any]]:
    """Support items still waiting on a code deploy, with their recorded build.

    A landed wait is done. A gate whose live handling note names the deploy is
    the legacy shape written before the identity stamp existed.
    """
    records: list[dict[str, Any]] = []
    for item in db.list_items(track=Track.SUPPORT):
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        if not isinstance(support, dict):
            continue
        deploy = support.get("deploy_required")
        if isinstance(deploy, dict):
            if deploy.get("landed_at"):
                continue
            records.append(
                {
                    "item": item,
                    "kind": "prerequisite",
                    "wait": dict(deploy),
                    "stage": str(deploy.get("stage") or item.stage.value),
                    "waited_head": str(deploy.get("deploy_head") or ""),
                    "reason": str(deploy.get("summary") or "")[:400],
                    "gate_id": "",
                }
            )
            continue
        for gate in db.list_gates(item_id=item.id):
            details = gate.details if isinstance(gate.details, dict) else {}
            handling = details.get("agent_handling")
            handling = handling if isinstance(handling, dict) else {}
            if str(handling.get("state") or "") != "waiting":
                continue
            note, at = _last_deploy_note(gate)
            if not note:
                continue
            records.append(
                {
                    "item": item,
                    "kind": "gate_note",
                    "wait": {"summary": note, "stage": item.stage.value, "requested_at": at},
                    "stage": item.stage.value,
                    "waited_head": "",
                    "reason": note[:400],
                    "gate_id": gate.id,
                }
            )
            break
    return records


def _handling_holder_live(db: FactoryDB, handling: Mapping[str, Any]) -> bool:
    """Whether the handling record's holder support item is still live work."""
    holder_id = str(handling.get("support_item_id") or "").strip()
    if not holder_id:
        return False
    holder = db.get_item(holder_id)
    return holder is not None and holder.status not in (ItemStatus.DONE, ItemStatus.RETIRED)


def correct_deploy_handling(
    db: FactoryDB,
    item: Item,
    *,
    actor: str = "startup-deploy",
    gate_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Clear a satisfied deploy wait out of the gates' handling records.

    The stored handling state is what the board renders, so a cleared wait must
    also leave it: the state becomes the item's real status (never ``waiting``),
    the waiting reason loses the deploy prerequisite, and the holder stays only
    while it is still live work.
    """
    corrected: list[dict[str, Any]] = []
    for gate in db.list_gates(item_id=item.id):
        if gate_ids is not None and gate.id not in gate_ids:
            continue
        details = gate.details if isinstance(gate.details, dict) else {}
        handling = details.get("agent_handling")
        if not isinstance(handling, dict) or str(handling.get("state") or "") != "waiting":
            continue
        note, _ = _last_deploy_note(gate)
        if not note:
            continue
        old = {
            "state": str(handling.get("state") or ""),
            "waiting_reason": str(handling.get("waiting_reason") or ""),
            "support_item_id": str(handling.get("support_item_id") or ""),
        }
        holder_live = _handling_holder_live(db, handling)
        db.annotate_gate(
            gate.id,
            "agent_handling",
            {
                "state": item.status.value,
                "waiting_reason": "",
                "support_item_id": old["support_item_id"] if holder_live else "",
                "updated_at": utc_now_iso(),
            },
            actor=actor,
        )
        corrected.append(
            {
                "gate_id": gate.id,
                "old": old,
                "state": item.status.value,
                "holder_kept": holder_live,
                "note": note[:400],
            }
        )
    return corrected


def _correct_satisfied_deploy_handling(
    db: FactoryDB, *, actor: str
) -> list[str]:
    """Correct stale waiting handling left by a deploy wait that already landed."""
    corrected_items: list[str] = []
    for item in db.list_items(track=Track.SUPPORT):
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        deploy = support.get("deploy_required") if isinstance(support, dict) else None
        if not isinstance(deploy, dict) or not deploy.get("landed_at"):
            continue
        corrections = correct_deploy_handling(db, item, actor=actor)
        if not corrections:
            continue
        db.append_event(
            "item",
            item.id,
            "item.deploy_wait_state_corrected",
            actor=actor,
            payload={
                "free": True,
                "counted_as_attempt": False,
                "deployed_head": str(deploy.get("deploy_head") or ""),
                "corrections": corrections,
            },
        )
        corrected_items.append(item.id)
    return corrected_items


def clear_deploy_prerequisites(
    db: FactoryDB,
    *,
    actor: str = "startup-deploy",
    deployed_head: str | None = None,
) -> list[str]:
    """Clear deploy waits the running build satisfies and wake their items.

    A wait recorded under another build (or a legacy wait with no identity) is
    satisfied by this startup: the stamp lands, an ``item.deploy_wait_cleared``
    event records it as free, and the item returns to ``queued`` — or lands on
    the owner boundary holding it (a pending owner gate). A wait recorded under
    the deployed head is left alone.
    """
    head = code_identity() if deployed_head is None else str(deployed_head)
    cleared: list[str] = []
    if not head:
        # An unknown identity cannot prove a different build is running, but a
        # wait that already landed is satisfied whatever the identity is.
        _correct_satisfied_deploy_handling(db, actor=actor)
        return cleared
    for row in deploy_wait_records(db):
        item: Item = row["item"]
        if row["waited_head"] and row["waited_head"] == head:
            continue
        spec = _spec_with(
            item,
            {
                "deploy_required": {
                    **row["wait"],
                    "landed_at": utc_now_iso(),
                    "landed_by": actor,
                    "deploy_head": head,
                }
            },
            tier=_delegation_tier(item),
        )
        outcome = "queued"
        try:
            if gates.has_pending_owner_gate(db, item.id):
                db.transition_item(
                    item.id,
                    to_status=ItemStatus.AWAITING_APPROVAL,
                    expected_version=item.version,
                    updates={"spec": spec, "next_retry_at": 0.0},
                    actor=actor,
                    reason="deploy landed; the owner boundary holds this item"[:300],
                )
                outcome = "owner_gate"
            else:
                db.transition_item(
                    item.id,
                    to_stage=Stage(row["stage"]),
                    to_status=ItemStatus.QUEUED,
                    expected_stage=item.stage,
                    expected_version=item.version,
                    updates={"spec": spec, "next_retry_at": 0.0},
                    actor=actor,
                    reason="deploy landed; cleared the deploy wait, free"[:300],
                    allow_pending_gates=True,
                )
        except (ConflictError, InvalidTransitionError, ValueError):
            continue
        live_item = db.get_item(item.id) or item
        corrections = correct_deploy_handling(
            db,
            live_item,
            actor=actor,
            gate_ids=[row["gate_id"]] if row["gate_id"] else None,
        )
        db.append_event(
            "item",
            item.id,
            "item.deploy_wait_cleared",
            actor=actor,
            payload={
                "outcome": outcome,
                "kind": row["kind"],
                "stage": row["stage"],
                "waited_head": row["waited_head"],
                "deployed_head": head,
                "gate_id": row["gate_id"],
                "free": True,
                "counted_as_attempt": False,
                "reason": row["reason"],
                "handling_corrections": corrections,
            },
        )
        cleared.append(item.id)
    _correct_satisfied_deploy_handling(db, actor=actor)
    return cleared


def _delegation_state(item: Item) -> dict[str, Any]:
    delegation = item.spec.get("delegation") if isinstance(item.spec, dict) else None
    return dict(delegation) if isinstance(delegation, dict) else {}


_DELEGATION_STAGE_TIERS: dict[Stage, int] = {
    Stage.BACKLOG: 1,
    Stage.RESEARCHING: 2,
    Stage.AUTHORING: 2,
    Stage.VERIFYING: 2,
}


def _delegation_tier(item: Item) -> int:
    delegation = _delegation_state(item)
    try:
        stored = int(delegation.get("tier") or 1)
    except (TypeError, ValueError):
        stored = 1
    return max(1, min(3, max(stored, _DELEGATION_STAGE_TIERS.get(item.stage, 1))))


def _spec_with(
    item: Item,
    updates: dict[str, Any],
    *,
    tier: int | None = None,
    remove: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Support-state updates that also advance the delegated tier for this turn."""
    spec = _support_spec(item, updates, remove=remove)
    delegation = _delegation_state(item)
    if delegation:
        delegation["tier"] = max(int(delegation.get("tier") or 1), tier or 1)
        delegation["updated_at"] = utc_now_iso()
        spec["delegation"] = delegation
    return spec


def _no_pr_reason(item: Item, boot: dict[str, Any] | None) -> str:
    """A precise reason for a done item that carries no PR (never a bare blank)."""
    support = _support_state(item)
    parts: list[str] = []
    error = support.get("pr_error")
    if isinstance(error, dict) and error.get("error"):
        parts.append(f"PR open failed: {error['error']}"[:600])
    artifacts = support.get("artifacts")
    sha = str(artifacts.get("commit_sha") or "") if isinstance(artifacts, dict) else ""
    if sha:
        branch = str(artifacts.get("branch") or "a branch")
        parts.append(f"authored commit {sha[:12]} on {branch} without a PR")
    receipt = str(
        (boot or {}).get("receipt_id")
        or (artifacts.get("receipt_id") if isinstance(artifacts, dict) else "")
    )
    if receipt:
        parts.append(f"receipt {receipt}")
    if not parts:
        parts.append("no repository change was published")
    prefix = "no PR: " if sha else "measurement-only: "
    return prefix + "; ".join(parts)


def _no_pr_reason_update(item: Item, boot: dict[str, Any] | None) -> dict[str, str]:
    if str(item.pr_url or "").strip():
        return {}
    recorded = str(_support_state(item).get("no_pr_reason") or "").strip()
    if recorded:
        return {"no_pr_reason": recorded}
    return {"no_pr_reason": _no_pr_reason(item, boot)}


def _source_gate(db: FactoryDB, item: Item) -> Gate | None:
    gate_id = str(_delegation_state(item).get("source_gate_id") or "")
    return db.get_gate(gate_id) if gate_id else None


def _origin_context(db: FactoryDB, item: Item, gate: Gate | None) -> dict[str, Any] | None:
    """The originating task and its failure, carried into a delegated turn's brief."""
    delegation = _delegation_state(item)
    source_id = str(delegation.get("source_item_id") or (gate.item_id if gate else ""))
    source = db.get_item(source_id) if source_id else None
    if source is None:
        return None
    notes = ""
    if isinstance(source.spec, dict):
        for key in ("legacy_notes", "notes"):
            value = source.spec.get(key)
            if isinstance(value, str) and value.strip():
                notes = value.strip()[:4000]
                break
    failure: dict[str, Any] = {}
    if gate is not None:
        failure["summary"] = gate.summary
        for key in ("error", "exec_detail", "detail", "agent_reason"):
            value = str(gate.details.get(key) or "").strip()
            if value:
                failure[key] = value[:4000]
    return {
        "item_id": source.id,
        "title": source.title,
        "track": source.track.value,
        "stage": source.stage.value,
        "recipe_path": source.recipe_path,
        "target_lane": source.target_lane,
        "node_cost": source.node_cost,
        "model_repo": source.model_repo,
        "model_revision": source.model_revision,
        "notes": notes,
        "failure": failure,
    }


def _annotate_source(
    db: FactoryDB, item: Item, value: dict[str, Any], *, actor: str
) -> None:
    gate = _source_gate(db, item)
    if gate is None:
        return
    db.annotate_gate(gate.id, "agent_updates", {**value, "at": utc_now_iso()}, actor=actor)
    handling = gate.details.get("agent_handling")
    handling = handling if isinstance(handling, dict) else {}
    tier = value.get("tier")
    if tier is not None and handling.get("tier") != tier:
        db.annotate_gate(gate.id, "agent_handling", {"tier": tier}, actor=actor)


def _resolve_delegation(
    db: FactoryDB,
    item: Item,
    *,
    decision: GateStatus,
    outcome: str,
    note: str,
    actor: str,
    recommendation: str | None = None,
) -> Gate | None:
    gate = _source_gate(db, item)
    if gate is None or gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
        return None
    delegation = _delegation_state(item)
    return db.resolve_from_agent(
        gate.id,
        decision,
        actor=actor,
        note=note[:300],
        outcome=outcome,
        instruction=str(delegation.get("instruction") or ""),
        recommendation=recommendation,
    )


def _escalate_delegation(
    db: FactoryDB,
    item: Item,
    *,
    kind: str,
    question: str,
    options: list[Any] | None,
    reason: str,
    actor: str,
    extra: dict[str, Any] | None = None,
    cfg: FactoryConfig | None = None,
) -> Gate | None:
    gate = _source_gate(db, item)
    if gate is None or gate.status is not GateStatus.DEFERRED:
        return None
    extra = dict(extra or {})
    requirements = [
        dict(req)
        for req in list(extra.get("requirements") or [])
        if isinstance(req, Mapping)
    ]
    decision = gates.requirement_decision(requirements, requested_kind=kind)
    if decision is not None:
        kind = decision.decision_kind
        extra["requirements"] = requirements[:10]
    if not gates.escalation_is_owner(requirements, requested_kind=kind):
        # A download, build or retry is a class the factory decides: the failure
        # pipeline owns it, so no approval card is written for it.
        source = db.get_item(gate.item_id) or item
        now = utc_now_iso()
        history = gate.details.get("tier_history") if isinstance(gate.details, dict) else None
        history = list(history) if isinstance(history, list) else []
        history = (
            history
            + [
                {
                    "tier": 3,
                    "state": "escalated",
                    "kind": kind,
                    "at": now,
                    "question": str(question or "")[:2000],
                }
            ]
        )[-10:]
        return gates.route_technical_escalation(
            db,
            gate,
            source,
            signature=str(reason or question or gate.summary),
            evidence={
                "escalation_kind": kind,
                "question": question,
                "evidence": str(reason or "")[:4000],
            },
            details={
                **extra,
                "decision_kind": kind,
                "agent_reason": str(reason or "")[:2000],
                "agent_options": [str(opt)[:500] for opt in list(options or [])[:10]],
                "question": str(question or "")[:4000],
                "tier_history": history,
            },
            cfg=cfg,
            actor=actor,
        )
    if decision is not None or kind in gates.OWNER_BOUNDARIES:
        raw = " ".join(str(question or "").split())
        crisp = gates.owner_question(
            kind=kind,
            question=question,
            requirements=requirements,
            cost_usd=extra.get("cost_usd"),
            duration_h=extra.get("duration_h"),
        )
        if raw and raw != crisp:
            why = str(extra.get("why") or "").strip()
            extra["why"] = (f"{why}\n\n{raw}" if why else raw)[:2000]
        extra["question"] = crisp
        extra["items"] = [
            {
                "kind": str(req.get("kind") or "item")[:40],
                "summary": str(req.get("summary") or "")[:300],
            }
            for req in requirements
        ]
        extra.setdefault("on_approval", "The item resumes at its current stage with the decision recorded.")
        extra.setdefault("on_decline", "Declining leaves the work unstarted.")
        question = crisp
    try:
        return db.escalate_gate(
            gate.id,
            kind=kind,
            question=question,
            options=list(options or []),
            reason=reason,
            tiers_tried=list(range(1, _delegation_tier(item) + 1)),
            actor=actor,
            extra=extra,
        )
    except ConflictError:
        return None


def _retire_delegated(db: FactoryDB, item: Item, *, actor: str, reason: str) -> Item:
    """The delegated turn is over; retire its support item so it cannot re-run."""
    try:
        return db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_status=ItemStatus.RUNNING,
            actor=actor,
            reason=reason[:300],
        )
    except (ConflictError, InvalidTransitionError):
        return db.get_item(item.id) or item


def _repair_supersession_detail(evidence: dict[str, Any]) -> str:
    number = int(evidence.get("pr_number") or 0)
    state = str(evidence.get("state") or "closed").upper()
    merged = str(evidence.get("superseded_by_pr") or "")
    detail = f"repair PR #{number} is {state}"
    if merged and merged != str(number):
        detail += f", superseded by merged PR #{merged}"
    elif merged:
        detail += " and merged"
    return detail


def _retire_superseded_repair(
    db: FactoryDB, item: Item, evidence: dict[str, Any], *, actor: str
) -> Item:
    """A repair whose PR closed or merged is moot: record the evidence, retire the card."""
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    merged = str(evidence.get("superseded_by_pr") or "")
    fix = dict(spec.get("merge_fix") or {})
    fix.update(
        {
            "superseded_by_pr": merged,
            "superseded_state": str(evidence.get("state") or ""),
            "superseded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    )
    spec["merge_fix"] = fix
    spec["superseded_by_pr"] = merged
    db.append_event("item", item.id, "item.repair_superseded", actor=actor, payload=evidence)
    try:
        retired = db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_stage=item.stage,
            expected_status=ItemStatus.RUNNING,
            expected_version=item.version,
            updates={"spec": spec},
            actor=actor,
            reason=f"repair superseded: {_repair_supersession_detail(evidence)}"[:300],
        )
    except (ConflictError, InvalidTransitionError):
        retired = db.get_item(item.id) or item
    try:
        note_repair_completed(
            db,
            retired,
            actor=actor,
            effective=bool(merged),
            evidence=evidence,
        )
    except Exception:  # noqa: BLE001 - completion audit must not fail supersession
        pass
    return retired


def _resolved_gates(db: FactoryDB, item: Item) -> list[dict[str, Any]]:
    resolved = [
        gate
        for gate in db.list_gates(item_id=item.id)
        if gate.status in (GateStatus.APPROVED, GateStatus.REJECTED)
    ]
    resolved.sort(key=lambda gate: gate.resolved_at or gate.requested_at)
    return [
        {
            "gate_type": gate.gate_type.value,
            "status": gate.status.value,
            "resolved_by": gate.resolved_by,
            "resolved_at": gate.resolved_at,
            "note": gate.decision_note,
            "details": gate.details,
        }
        for gate in resolved[-5:]
    ]


def _operator_actor(actor: Any) -> bool:
    """A human's own action, never an agent's or the runtime's."""
    value = str(actor or "")
    return value == "operator" or value.startswith("operator:")


def _episode_boundary_ts(db: FactoryDB, item: Item) -> str:
    """When a human last restarted the item's cost episode.

    Only an explicit episode reset, an operator transition, or an operator's
    approved gate restarts it.  Support's own advances, the runtime's requeues,
    and a ``self-repair: ...`` operator transition or gate close never do, so
    ``support_max_episode_cost_usd`` accumulates over the item's whole life
    instead of resetting every turn.
    """
    boundary = ""
    for event in db.list_recent_events(entity_type="item", entity_id=item.id, limit=2000):
        if event.event_type == "troubleshooting.episode_reset":
            boundary = max(boundary, event.ts)
        elif event.event_type == "item.transitioned" and _operator_actor(event.actor):
            if not str((event.payload or {}).get("reason") or "").startswith("self-repair:"):
                boundary = max(boundary, event.ts)
    for event in db.list_recent_events(entity_type="gate", limit=2000):
        if (
            event.event_type == "gate.resolved"
            and str(event.payload.get("item_id") or "") == item.id
            and str(event.payload.get("decision") or "") == "approved"
            and _operator_actor(event.actor)
            and not str(event.payload.get("note") or "").startswith("self-repair:")
        ):
            boundary = max(boundary, event.ts)
    return boundary


def _pass_boundary_ts(db: FactoryDB, item: Item, triage_actor: str) -> str:
    """When the item last advanced, for the verification boot's own pass id.

    A boot's leg receipts belong to one pass: a stage success (or an operator
    action) starts a new one, so receipts of a superseded pass are ignored.  A
    paused turn keeps its pass.  This is deliberately wider than the cost
    episode above; the two only shared a function by accident.
    """
    boundary = ""
    for event in db.list_recent_events(entity_type="item", entity_id=item.id, limit=2000):
        if event.event_type == "troubleshooting.episode_reset":
            boundary = max(boundary, event.ts)
            continue
        if event.event_type != "item.transitioned":
            continue
        payload = event.payload
        if payload.get("to_status") not in {"queued", "awaiting_approval", "done"}:
            continue
        if event.actor == triage_actor:
            continue
        if str(payload.get("reason") or "") == PAUSE_REQUEUE_REASON:
            continue
        if str(payload.get("reason") or "").startswith("deferred"):
            continue
        boundary = max(boundary, event.ts)
    for event in db.list_recent_events(entity_type="gate", limit=2000):
        if (
            event.event_type == "gate.resolved"
            and str(event.payload.get("item_id") or "") == item.id
            and str(event.payload.get("decision") or "") == "approved"
        ):
            boundary = max(boundary, event.ts)
    return boundary


def _episode_runs(db: FactoryDB, item: Item, boundary_ts: str) -> list[Any]:
    return [
        run
        for run in db.list_stage_runs(item_id=item.id)
        if run.run_kind == "stage"
        and run.status != "paused"
        and run.status != "interrupted"
        and (not boundary_ts or run.started_at > boundary_ts)
    ]


def _loop_gate(
    db: FactoryDB,
    item: Item,
    *,
    runs: list[Any],
    actor: str,
    limit_usd: float,
) -> Gate | None:
    """Retire the item on the episode cost bound with its class and verdict."""
    spent = sum(float(run.cost_usd) for run in runs)
    stages = ", ".join(sorted({run.stage.value for run in runs})) or "none"
    summary = (
        f"Support episode bound reached for {item.title}: "
        f"{len(runs)} stage runs over {stages}, ${spent:.2f} of ${limit_usd:.2f} spent"
    )[:300]
    question = (
        "The support episode hit its cost bound without finishing. "
        "Retry with a narrower plan, park it, or retire it."
    )
    gates.retire_budget_exhausted(
        db,
        item,
        code_class="loop_bound",
        reason=f"{summary} {question}",
        actor=actor,
        evidence={
            "spent_usd": round(spent, 6),
            "limit_usd": float(limit_usd),
            "runs": len(runs),
            "stages": stages,
        },
    )
    rows = db.list_gates(item_id=item.id)
    return rows[-1] if rows else None


def _owner_ask_fields(escalation: dict[str, Any]) -> dict[str, Any]:
    """The owner-facing half of an ask: why, what happens on approval, cost, duration."""
    fields: dict[str, Any] = {}
    for key in ("why", "on_approval", "on_decline"):
        value = str(escalation.get(key) or "").strip()
        if value:
            fields[key] = value[:2000]
    for key in ("cost_usd", "duration_h"):
        value = escalation.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            fields[key] = float(value)
    return fields


def _gate_for_escalation(
    db: FactoryDB,
    item: Item,
    escalation: dict[str, Any],
    *,
    evidence: str,
    actor: str,
    extra: dict[str, Any] | None = None,
) -> Gate | None:
    """Owner gate for a real boundary; a technical failure self-repairs on the item."""
    kind = str(escalation.get("kind") or "").strip().lower()
    question = str(escalation.get("question") or "").strip()
    if _is_deploy_escalation(escalation):
        _wait_for_deploy(
            db,
            item,
            summary=question or evidence,
            requirements=list(escalation.get("requirements") or []),
            actor=actor,
        )
        return None
    options = [str(opt) for opt in list(escalation.get("options") or [])]
    requirements = [
        dict(req)
        for req in list(escalation.get("requirements") or [])
        if isinstance(req, Mapping)
    ]
    decision = gates.requirement_decision(requirements, requested_kind=kind)
    if decision is not None:
        kind = decision.decision_kind
    boundary = (
        decision.boundary
        if decision is not None
        else (kind if kind in gates.OWNER_BOUNDARIES else "")
    )
    is_owner = gates.escalation_is_owner(requirements, requested_kind=kind)
    carried = (extra or {}).get("escalation")
    carried = carried if isinstance(carried, Mapping) else None
    if kind in {"license", "license"}:
        summary_kind = "License"
    elif is_owner:
        summary_kind = "Owner"
    else:
        summary_kind = "Technical escalation"
    if carried is not None and not is_owner:
        summary = escalation_evidence.summary_for(carried)
        question = str(carried["need"]["sentence"])
        options = list(carried["need"]["options"])
    else:
        summary = f"{summary_kind} ({kind}) for {item.title}: {question}"[:300]
    details = {
        "stage": item.stage.value,
        "origin": "support_agent",
        "decision_kind": kind,
        "question": question[:4000],
        "options": options[:10],
        "evidence": evidence[:4000],
        "license_status": item.license_status.value,
    }
    details.update(_owner_ask_fields(escalation))
    if requirements:
        details["requirements"] = requirements[:10]
    if extra:
        details.update(extra)
    if is_owner:
        gate_type = (
            decision.gate_type
            if decision is not None
            else (
                GateType.LICENSE_UNLOCK
                if kind in {"license", "license"}
                else GateType.FAILURE_TRIAGE
            )
        )
        details["support_class"] = "owner"
        if boundary:
            details["boundary"] = boundary
            details["requires_owner_authority"] = True
        else:
            details.pop("boundary", None)
            details.pop("requires_owner_authority", None)
        details["agent_options"] = options[:10]
        return _open_owner_card(
            db, item, gate_type, summary, details=details, actor=actor
        )
    gate = gates.open_technical_gate(
        db,
        item,
        GateType.FAILURE_TRIAGE,
        summary,
        details=details,
        actor=actor,
    )
    return gate


def _workspace_for(
    item: Item,
    cfg: FactoryConfig,
    repo_dir: Path,
    run_id: str,
) -> tuple[Path, IsolatedWorkspace | None]:
    support = _support_state(item)
    if item.stage not in (Stage.AUTHORING, Stage.VERIFYING):
        return repo_dir, None
    # A merge-fix item repairs the PR it belongs to: its workspace binds to that
    # PR's branch so the commit lands there instead of opening a second PR.
    merge_fix = item.spec.get("merge_fix") if isinstance(item.spec, dict) else None
    repair_branch = (
        str(merge_fix.get("head_branch") or "").strip()
        if isinstance(merge_fix, dict)
        else ""
    )
    existing = str(support.get("workspace_path") or "").strip()
    if existing and Path(existing).is_dir():
        # A verifying fail sends the item back to authoring: rebind the retained
        # clone so the retry commits the uncommitted correction instead of
        # raising "authoring requires an isolated workspace".
        if item.stage is Stage.AUTHORING:
            ws = IsolatedWorkspace(
                source_repo=repo_dir,
                workspaces_root=cfg.app.paths.workspaces_dir,
                item_id=item.id,
                run_id=run_id,
                path=Path(existing),
                branch_name=repair_branch,
                resume_branch=bool(repair_branch),
                sparkrun_bin=cfg.app.sparkrun.binary,
                gh_bin=cfg.app.github.gh_binary,
                sparkrun_home=cfg.app.sparkrun.home_override,
            )
            return ws.path, ws
        return Path(existing), None
    if item.stage is Stage.VERIFYING:
        artifacts = support.get("artifacts") if isinstance(support.get("artifacts"), dict) else {}
        if artifacts.get("commit_sha"):
            raise SupportStageError(
                "the authored workspace is missing; reassess this item to authoring"
            )
    ws = IsolatedWorkspace(
        source_repo=repo_dir,
        workspaces_root=cfg.app.paths.workspaces_dir,
        item_id=item.id,
        run_id=run_id,
        branch_name=repair_branch,
        resume_branch=bool(repair_branch),
        sparkrun_bin=cfg.app.sparkrun.binary,
        gh_bin=cfg.app.github.gh_binary,
        sparkrun_home=cfg.app.sparkrun.home_override,
    )
    ws.clone()
    return ws.path, ws


def _delegation_escalation(
    db: FactoryDB,
    item: Item,
    escalation: dict[str, Any],
    *,
    evidence: str,
    actor: str,
    extra: dict[str, Any] | None = None,
    cfg: FactoryConfig | None = None,
) -> Gate | None:
    """Escalate a delegated item's source gate, or the item's own gate when not delegated."""
    if _is_deploy_escalation(escalation):
        _wait_for_deploy(
            db,
            item,
            summary=str(escalation.get("question") or evidence),
            requirements=list(escalation.get("requirements") or []),
            actor=actor,
        )
        return None
    if not _delegation_state(item):
        return _gate_for_escalation(
            db, item, escalation, evidence=evidence, actor=actor, extra=extra
        )
    gate = _escalate_delegation(
        db,
        item,
        kind=str(escalation.get("kind") or "strategy").strip().lower(),
        question=str(escalation.get("question") or "").strip(),
        options=list(escalation.get("options") or []),
        reason=evidence,
        actor=actor,
        extra={**_owner_ask_fields(escalation), **(extra or {})},
        cfg=cfg,
    )
    _retire_delegated(
        db,
        item,
        actor=actor,
        reason=f"delegation escalated: {escalation.get('kind') or 'strategy'}"[:300],
    )
    return gate


def _capability_gate(
    db: FactoryDB,
    item: Item,
    *,
    attempts: list[dict[str, Any]],
    actor: str,
    run_id: str = "",
    cfg: FactoryConfig | None = None,
) -> Gate | None:
    """Tier 3 after bounded auto-retries: carry the exact failure, never a paraphrase."""
    last = attempts[-1] if attempts else {}
    error_class = str(last.get("error_class") or "capability_failed")
    error = str(last.get("error") or "")
    detail = str(last.get("detail") or "")
    payload = escalation_evidence.build_escalation(
        db, item, attempts=attempts, run_id=run_id
    )
    gate = _delegation_escalation(
        db,
        item,
        {
            "kind": "capability",
            "question": payload["need"]["sentence"],
            "options": list(payload["need"]["options"]),
        },
        evidence=payload["not_correctable_because"],
        actor=actor,
        extra={
            "error_class": error_class,
            "error": error[:4000],
            "failure_detail": detail[:4000],
            "attempts": attempts[-3:],
            "escalation": payload,
        },
        cfg=cfg,
    )
    return gate


def _agent_next_stage(item: Item, raw: Any, *, default: Stage | None = None) -> Stage:
    """Validate an agent-proposed next stage before any transition is attempted.

    The proposal is untrusted input: refuse an unlisted edge here with the
    allowed set instead of letting ``db.transition_item`` raise an unhandled
    ``InvalidTransitionError`` deep inside the DB layer.
    """
    name = raw if raw not in (None, "") else (
        default.value if default is not None else None
    )
    allowed = TRACK_TRANSITIONS.get(item.track, {}).get(item.stage, frozenset())
    try:
        proposed = Stage(name)
    except (TypeError, ValueError):
        proposed = None
    if proposed is None or proposed not in allowed:
        allowed_text = ", ".join(sorted(stage.value for stage in allowed)) or "none"
        proposal = (
            proposed.value
            if proposed is not None
            else ("missing" if name is None else repr(name))
        )
        raise SupportStageError(
            f"agent proposed next stage {proposal} from {item.stage.value} for "
            f"{item.id} on the {item.track.value} track; allowed: {allowed_text}"
        )
    return proposed


def _apply_backlog(
    db: FactoryDB,
    item: Item,
    payload: dict[str, Any],
    *,
    actor: str,
    cfg: FactoryConfig | None = None,
) -> SupportStageResult:
    plan = {
        "text": payload["plan"],
        "acceptance": list(payload["acceptance"]),
        "reason": payload["reason"],
        "planned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    delegation = _delegation_state(item)
    tier = _delegation_tier(item)
    escalation = payload.get("escalation")
    if isinstance(escalation, dict):
        spec = _spec_with(item, {"plan": plan, "escalation": escalation}, tier=tier)
        db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
        item = db.get_item(item.id) or item
        gate = _delegation_escalation(
            db, item, escalation, evidence=payload["reason"], actor=actor, cfg=cfg
        )
        return SupportStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)

    action = payload["action"]
    if delegation and action == "retry_source":
        if tier > 1:
            raise SupportStageError("retry_source is only allowed at tier 1")
        gate = _resolve_delegation(
            db,
            item,
            decision=GateStatus.APPROVED,
            outcome="retry",
            note=payload["plan"],
            actor=actor,
        )
        retired = _retire_delegated(
            db,
            item,
            actor=actor,
            reason=f"retry_source: {payload['reason']}"[:300],
        )
        return SupportStageResult(ok=True, item=retired, gate=gate)
    if action == "ask_owner":
        boundary = str(payload.get("boundary") or "").strip().lower()
        requirements = [
            dict(req)
            for req in list(payload.get("requirements") or [])
            if isinstance(req, Mapping)
        ]
        decision = gates.requirement_decision(requirements, requested_kind=boundary)
        if not gates.escalation_is_owner(requirements, requested_kind=boundary):
            raise SupportStageError(
                f"ask_owner boundary {boundary!r} is not an owner authority boundary"
            )
        kind = decision.decision_kind if decision is not None else boundary
        recorded_boundary = decision.boundary if decision is not None else boundary
        question = str(payload.get("question") or payload["plan"]).strip()
        owner_ask = {
            "question": question,
            "why": str(payload.get("why") or ""),
            "boundary": recorded_boundary,
            "requirements": requirements[:10],
            "options": list(payload["acceptance"]),
            "on_approval": str(payload.get("on_approval") or ""),
            "cost_usd": payload.get("cost_usd"),
            "duration_h": payload.get("duration_h"),
            "asked_at": plan["planned_at"],
        }
        spec = _spec_with(item, {"plan": plan, "owner_ask": owner_ask}, tier=tier)
        db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
        gate = _delegation_escalation(
            db,
            item,
            {
                "kind": kind,
                "requirements": requirements[:10],
                "question": question,
                "options": list(payload.get("acceptance") or []),
                "why": owner_ask["why"],
                "on_approval": owner_ask["on_approval"],
                "cost_usd": owner_ask["cost_usd"],
                "duration_h": owner_ask["duration_h"],
            },
            evidence=payload["reason"],
            actor=actor,
        )
        return SupportStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)

    if delegation and tier >= 3:
        raise SupportStageError(
            "a tier-3 delegated gate must escalate with a boundary question, not plan another turn"
        )

    next_stage = _agent_next_stage(item, payload.get("next_stage"))
    next_tier = max(tier, _DELEGATION_STAGE_TIERS.get(next_stage, tier))
    updated = db.transition_item(
        item.id,
        to_stage=next_stage,
        to_status=ItemStatus.QUEUED,
        expected_stage=item.stage,
        expected_status=ItemStatus.RUNNING,
        expected_version=item.version,
        updates={
            "retry_count": 0,
            "last_error_sig": "",
            "next_retry_at": 0.0,
            "spec": _spec_with(item, {"plan": plan}, tier=next_tier),
        },
        actor=actor,
        reason=f"support backlog planned {next_stage.value}: {payload['reason']}"[:300],
    )
    if delegation:
        _annotate_source(
            db,
            item,
            {
                "tier": next_tier,
                "state": "active",
                "stage": next_stage.value,
                "text": f"agent planned {next_stage.value}",
            },
            actor=actor,
        )
    return SupportStageResult(ok=True, item=updated)


def _apply_research(
    db: FactoryDB,
    item: Item,
    payload: dict[str, Any],
    *,
    actor: str,
    cfg: FactoryConfig | None = None,
) -> SupportStageResult:
    research = {
        "findings": payload["findings"],
        "sources": list(payload["sources"]),
        "conclusion": payload["conclusion"],
        "reason": payload["reason"],
        "researched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    escalation = payload.get("escalation")
    if escalation:
        spec = _spec_with(
            item,
            {"research": research, "escalation": escalation},
            tier=_delegation_tier(item),
        )
        db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
        item = db.get_item(item.id) or item
        gate = _delegation_escalation(
            db, item, escalation, evidence=payload["findings"], actor=actor, cfg=cfg
        )
        return SupportStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)

    next_stage = _agent_next_stage(item, payload.get("next_stage"))
    updated = db.transition_item(
        item.id,
        to_stage=next_stage,
        to_status=ItemStatus.QUEUED,
        expected_stage=item.stage,
        expected_status=ItemStatus.RUNNING,
        expected_version=item.version,
        updates={
            "retry_count": 0,
            "last_error_sig": "",
            "next_retry_at": 0.0,
            "spec": _spec_with(
                item,
                {"research": research},
                tier=max(_delegation_tier(item), _DELEGATION_STAGE_TIERS.get(next_stage, 1)),
            ),
        },
        actor=actor,
        reason=f"support research -> {next_stage.value}: {payload['reason']}"[:300],
    )
    return SupportStageResult(ok=True, item=updated)


def _validation_brief(evidence: list[dict[str, Any]]) -> str:
    """Exact file:line + offending text + suggestion, never just a count."""
    lines: list[str] = []
    for finding in evidence:
        where = (
            f"{finding['path']}:{finding['line']}"
            if finding.get("line")
            else str(finding.get("path") or "")
        )
        body = f"{where}: {finding['text']}" if finding.get("text") else where
        lines.append(
            f"{body} [{finding['code']}] {finding['message']} -> {finding['fix']}"
        )
    return "\n".join(lines)[:4000]


def _record_payload_truncation(
    db: FactoryDB,
    item: Item,
    run_id: str,
    records: list[dict[str, Any]],
    *,
    actor: str,
    stage: str = "",
) -> None:
    """Record the shortening on both the run and the item, then keep going."""
    payload = {"stage": stage or item.stage.value, "run_id": run_id, "fields": records}
    db.append_event(
        "stage_run",
        run_id,
        "payload_truncated",
        actor=actor,
        payload={"item_id": item.id, **payload},
    )
    db.append_event("item", item.id, "payload_truncated", actor=actor, payload=payload)


def _record_guard_autofix(
    db: FactoryDB,
    item: Item,
    run_id: str,
    fixes: list[dict[str, Any]],
    *,
    actor: str,
) -> None:
    payload = {"stage": item.stage.value, "files": fixes}
    if run_id:
        db.append_event(
            "stage_run",
            run_id,
            "guard_autofix",
            actor=actor,
            payload={"item_id": item.id, **payload},
        )
    db.append_event(
        "item",
        item.id,
        "guard_autofix",
        actor=actor,
        payload={"run_id": run_id, **payload},
    )


def _recipe_min_nodes(root: Path, rel: str) -> int:
    """Top-level ``min_nodes`` from an authored recipe, 1 when absent or unreadable."""
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return 1
    if not target.is_file():
        return 1
    try:
        return max(1, parse_recipe_meta(target.read_text(encoding="utf-8")).min_nodes)
    except OSError:
        return 1


def _dropped_repair_card(
    db: FactoryDB,
    item: Item,
    member: dict[str, Any],
    result: dict[str, Any],
    *,
    actor: str,
) -> str:
    """A member that needs judgement gets its own card, never a forced fix."""
    number = int(member.get("pr_number") or 0)
    klass = str(merge_fix(item).get("repair_class") or "other")
    reason = str(result.get("reason") or "")
    return ensure_merge_fix_item(
        db,
        item,
        {
            "pr_number": number,
            "pr_url": str(member.get("pr_url") or ""),
            "merge_item_id": str(member.get("merge_item_id") or ""),
            "head_branch": str(member.get("head_branch") or ""),
            "head_sha": str(member.get("head_sha") or ""),
        },
        title=f"Repair PR #{number} ({klass})",
        output=reason,
        actor=actor,
        reason=reason,
        batch=None,
        force_new=True,
    )


def _apply_authoring_batch(
    db: FactoryDB,
    item: Item,
    payload: dict[str, Any],
    *,
    actor: str,
    run_id: str = "",
) -> SupportStageResult:
    """Apply one batch repair turn: one commit and push per member branch.

    The turn does its own git work, so the daemon commits nothing here. Every
    member must carry an outcome: fixed (with evidence), dropped (with a reason
    and its own card) or skipped (already merged). The card closes after
    verifying proves each member.
    """
    if payload.get("requires"):
        raise SupportStageError("a repair batch takes no requires entries")
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    batch = dict(spec.get("merge_fix_batch") or {})
    members = [dict(m) for m in batch.get("members") or [] if isinstance(m, dict)]
    expected = {int(member.get("pr_number") or 0) for member in members}
    reported = {int(m["pr_number"]): m for m in payload.get("members") or []}
    if set(reported) != expected:
        raise SupportStageError(
            "authoring payload members must name exactly the batch's PRs: "
            + ", ".join(f"#{number}" for number in sorted(expected))
        )
    for member in members:
        number = int(member.get("pr_number") or 0)
        result = reported[number]
        outcome = str(result["outcome"])
        card_id = ""
        if outcome == "dropped":
            card_id = _dropped_repair_card(db, item, member, result, actor=actor)
            db.append_event(
                "item",
                item.id,
                "item.repair_member_dropped",
                actor=actor,
                payload={
                    "pr_number": number,
                    "reason": str(result.get("reason") or ""),
                    "card_id": card_id,
                },
            )
        spec = set_repair_member_outcome(
            spec,
            number,
            outcome,
            reason=str(result.get("reason") or ""),
            evidence=str(result.get("evidence") or ""),
            commit_sha=str(result.get("commit_sha") or ""),
            card_id=card_id,
        )
    recorded = [
        dict(member)
        for member in (spec.get("merge_fix_batch") or {}).get("members") or []
        if isinstance(member, dict)
    ]
    support = dict(spec.get("support") or {})
    artifacts = dict(support.get("artifacts") or {})
    artifacts.update(
        {
            "summary": str(payload.get("summary") or ""),
            "authored_at": utc_now_iso(),
            "run": run_id,
            "members": [
                {
                    key: member.get(key)
                    for key in (
                        "pr_number",
                        "outcome",
                        "reason",
                        "evidence",
                        "commit_sha",
                        "card_id",
                    )
                }
                for member in recorded
            ],
        }
    )
    support["artifacts"] = artifacts
    spec["support"] = support
    updated = db.transition_item(
        item.id,
        to_stage=Stage.VERIFYING,
        to_status=ItemStatus.QUEUED,
        expected_stage=item.stage,
        expected_status=ItemStatus.RUNNING,
        expected_version=item.version,
        updates={
            "retry_count": 0,
            "last_error_sig": "",
            "next_retry_at": 0.0,
            "spec": spec,
        },
        actor=actor,
        reason=f"repair batch authored {len(members)} PRs: {payload['reason']}"[:300],
    )
    return SupportStageResult(ok=True, item=updated)


def _updates_pinned_model(item: Item) -> str:
    """The pinned base repo a census finding compares its observed candidate against."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    updates = spec.get("updates")
    if not isinstance(updates, Mapping):
        return ""
    evidence = updates.get("evidence")
    if isinstance(evidence, list):
        for entry in evidence:
            if isinstance(entry, Mapping) and str(entry.get("pinned") or "").strip():
                return str(entry["pinned"]).strip()
    deterministic = updates.get("deterministic")
    if isinstance(deterministic, Mapping):
        entry = deterministic.get("evidence")
        if isinstance(entry, Mapping):
            return str(entry.get("pinned") or "").strip()
    return ""


def _apply_authoring(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    payload: dict[str, Any],
    ws: IsolatedWorkspace | None,
    *,
    actor: str,
    run_id: str = "",
) -> SupportStageResult:
    if ws is None:
        raise SupportStageError("authoring requires an isolated workspace")
    if is_batch_repair(item):
        return _apply_authoring_batch(db, item, payload, actor=actor, run_id=run_id)
    root = ws.path.resolve()
    for rel in payload["paths"]:
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise SupportStageError(f"path escapes workspace: {rel!r}") from exc
        if not target.is_file() and not ws.tracked_at_base(rel):
            raise SupportStageError(f"declared path does not exist: {rel!r}")

    declared_paths = list(payload["paths"])

    def _live_declared_recipe() -> str:
        # A retirement moves recipes into attic/ and deletes the shipped copy;
        # an attic file or a declared deletion is not a live recipe to validate.
        for candidate in declared_paths:
            if (
                candidate.endswith((".yaml", ".yml"))
                and not candidate.startswith("attic/")
                and (root / candidate).is_file()
            ):
                return candidate
        return ""

    explicit_recipe = str(payload.get("verification_recipe") or "").strip()
    recorded_recipe = str(item.recipe_path or "").strip()
    recipe_path = explicit_recipe or recorded_recipe or _live_declared_recipe()
    if (
        recipe_path
        and recipe_path not in declared_paths
        and not (root / recipe_path).is_file()
    ):
        # The item's recorded recipe_path may have moved or been retired since the
        # card was created; an unrelated support edit must not fail on it.
        recipe_path = _live_declared_recipe()
    elif (
        recipe_path != explicit_recipe
        and recipe_path in declared_paths
        and not (root / recipe_path).is_file()
    ):
        recipe_path = _live_declared_recipe()
    validation_autofix: list[dict[str, Any]] = []
    validation_note = (
        "Only the declared paths were checked to exist inside the clone; the payload names "
        "no recipe, so no recipe validation applied."
    )
    if recipe_path:
        mod_paths = tuple(p for p in declared_paths if p.endswith((".sh", ".py")))
        # A runtime item has no checkpoint identity: its model_repo is the engine
        # code repo, and its node_cost is the runtime floor, not the arm's shape.
        # A support maintenance card likewise keeps its intake default 1 even
        # when the live recipe it maintains declares a larger min_nodes.
        # Validate and render the recipe on its own shape instead.
        runtime_item = item.kind is ItemKind.RUNTIME
        recipe_authored = recipe_path in declared_paths
        expected_model_repo = (
            "" if runtime_item or not recipe_authored else item.model_repo
        )
        expected_model_revision = (
            "" if runtime_item or not recipe_authored else item.model_revision
        )
        if not runtime_item and recipe_authored:
            # A census finding's model_repo is the observed candidate, not the
            # recipe's target: a decline plan keeps or restores the pinned base
            # model instead of adopting the candidate.
            pinned_repo = _updates_pinned_model(item)
            recipe_file = root / recipe_path
            if pinned_repo and recipe_file.is_file():
                try:
                    meta = parse_recipe_meta(recipe_file.read_text(encoding="utf-8"))
                except OSError:
                    meta = None
                if (
                    meta is not None
                    and meta.model.partition(":")[0]
                    == pinned_repo.partition(":")[0]
                ):
                    expected_model_repo = ""
                    expected_model_revision = ""
        render_nodes = max(item.node_cost, _recipe_min_nodes(root, recipe_path))

        def _validate() -> Any:
            return ws.validate_artifacts(
                recipe_rel_path=recipe_path,
                expected_model_repo=expected_model_repo,
                expected_model_revision=expected_model_revision,
                mod_rel_paths=mod_paths,
                render_nodes=render_nodes,
            )

        val = _validate()
        if not val.ok:
            # A known mechanical guard gets its own deterministic correction in
            # the turn's authored files, then the gate is re-run. Remaining or
            # unknown findings still fail the attempt, with exact lines below.
            validation_autofix = autofix_mechanical_findings(
                ws.path, val.errors, payload["paths"]
            )
            if validation_autofix:
                _record_guard_autofix(db, item, run_id, validation_autofix, actor=actor)
                val = _validate()
        if not val.ok:
            evidence = validation_finding_evidence(ws.path, val.errors)
            detail = _validation_brief(evidence) or "; ".join(
                f"{f.code}: {f.summary}" for f in val.errors
            )
            last_validation: dict[str, Any] = {
                "ok": False,
                "errors": [f.to_dict() for f in val.errors],
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            if validation_autofix:
                last_validation["autofix"] = validation_autofix
            db.update_item(
                item.id,
                expected_version=item.version,
                spec=_support_spec(
                    item,
                    {
                        "workspace_path": str(ws.path),
                        "last_validation": last_validation,
                    },
                ),
                actor=actor,
            )
            first = evidence[0] if evidence else None
            return SupportStageResult(
                ok=False,
                item=db.get_item(item.id) or item,
                error=(
                    f"recipe validation failed: {first['message']}"
                    if first
                    else "recipe validation failed"
                )[:2000],
                error_class="validation_failed",
                detail=detail,
                exec_status="validation_failed",
                findings=tuple(evidence),
            )

        validation_note = (
            f"`validate_artifacts` passed on the authored tree "
            f"({len(val.warnings)} warnings, {len(val.suggestions)} suggestions)"
            + (
                f", after {len(validation_autofix)} mechanical autofix(es) were re-gated"
                if validation_autofix
                else ""
            )
            + ": spec match, `sparkrun recipe validate --json`, `run -n` render, `bash -n`, "
            "`py_compile` and the tracked-text hygiene scan."
        )

    # A retirement (single support card or operator batch) moves recipes from
    # recipes/ to attic/.  The root README index is customer-facing: remove
    # those rows/footnotes/links automatically even when the authoring turn
    # forgot them, and carry README.md in the same commit.
    retirement_candidates = list(declared_paths)
    if item.recipe_path:
        retirement_candidates.append(str(item.recipe_path))
    batch_block = (
        item.spec.get("retirement_batch")
        if isinstance(item.spec, dict)
        else None
    )
    if isinstance(batch_block, dict):
        for row in batch_block.get("targets") or []:
            if isinstance(row, dict) and row.get("path"):
                retirement_candidates.append(str(row["path"]))
    retired_paths = readme_index.retired_recipe_paths(root, retirement_candidates)
    if retired_paths:
        readme_changed, _removed = readme_index.remove_retired_recipes_from_root_readme(
            root, retired_paths
        )
        if readme_changed:
            paths = list(payload["paths"])
            if "README.md" not in paths:
                paths.append("README.md")
                payload["paths"] = paths
            validation_note = (
                f"{validation_note} Root README entries removed for retired recipe(s): "
                + ", ".join(f"`{path}`" for path in retired_paths)
                + "."
            )

    changed_files = ws.changed_paths(payload["paths"])
    commit_sha = ""
    pr: PublishedPR | None = None
    pr_error = ""
    receipt_id = ""
    if changed_files:
        support_message = support_commit(
            item_id=item.id,
            summary=str(payload["summary"]),
            paths=payload["paths"],
            validation=validation_note,
            evidence=f"run `{run_id}`" if run_id else "",
        )
        try:
            commit_sha = ws.commit_and_push(
                paths=payload["paths"],
                message=support_message,
                push=True,
            )
        except WorkspaceError as exc:
            return SupportStageResult(
                ok=False,
                item=item,
                error="support authoring commit failed",
                error_class="workspace_error",
                detail=str(exc)[:2000],
                exec_status="workspace_error",
            )
        try:
            pr = ws.open_or_update_pr(
                title=support_message.splitlines()[0],
                body=support_pr_body(
                    item_id=item.id,
                    summary=str(payload["summary"]),
                    paths=payload["paths"],
                    validation=validation_note,
                    evidence=f"run `{run_id}`" if run_id else "",
                ),
                commit_sha=commit_sha,
            )
        except WorkspaceError as exc:
            # Never leave a pushed branch without saying why no PR exists.
            pr_error = str(exc)[:2000]
        if pr is not None:
            db.record_published_pr(
                item.id,
                pr.pr_url,
                branch=ws.branch_name,
                commit_sha=commit_sha,
                base=ws.base_branch,
            )
    else:
        # Only a non-empty diff may create a branch; an empty one gets a receipt.
        receipt = db.create_receipt(
            item_id=item.id,
            recipe_path=recipe_path or (payload["paths"][0] if payload["paths"] else item.id),
            hosts=[],
            boot_verdict="no_repository_change",
            receipt_dir="",
            actor=actor,
        )
        receipt_id = receipt.id

    artifacts = {
        "paths": list(payload["paths"]),
        "changed_files": changed_files,
        "commit_sha": commit_sha,
        "branch": ws.branch_name if changed_files else "",
        "summary": payload["summary"],
        "authored_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if receipt_id:
        artifacts["receipt_id"] = receipt_id
    if pr is not None:
        artifacts["pr_url"] = pr.pr_url
    last_validation: dict[str, Any] = {
        "ok": True,
        "errors": [],
        "at": artifacts["authored_at"],
    }
    if validation_autofix:
        last_validation["autofix"] = validation_autofix
    support_updates: dict[str, Any] = {
        "workspace_path": str(ws.path),
        "artifacts": artifacts,
        "last_validation": last_validation,
    }
    if receipt_id:
        support_updates["no_pr_reason"] = f"no repository change; receipt {receipt_id}"
    if pr_error:
        support_updates["pr_error"] = {"error": pr_error, "at": artifacts["authored_at"]}
    published: dict[str, Any] = {"pr_branch": ws.branch_name} if changed_files else {}
    if pr is not None and pr.pr_url:
        published["pr_url"] = pr.pr_url
    boot_removals: tuple[str, ...] = ()
    if payload["request_boot"]:
        boot_nodes = max(
            item.node_cost,
            _recipe_min_nodes(root, payload["verification_recipe"]),
        )
        support_updates["verification_boot"] = {
            "recipe_path": payload["verification_recipe"],
            "node_cost": boot_nodes,
            "requested_at": artifacts["authored_at"],
            "requested_by": actor,
        }
        boot_removals = ("verification_boot_progress",)
    else:
        # _spec_with merges into the prior support state; a re-authored decline
        # must drop the old boot request instead of re-arming it in verifying.
        boot_removals = ("verification_boot", "verification_boot_progress")
    spec = _spec_with(
        item, support_updates, tier=_delegation_tier(item), remove=boot_removals
    )

    if payload["requires"]:
        requirements = list(payload["requires"])
        deploy = [req for req in requirements if _is_deploy_requirement(req)]
        rest = [req for req in requirements if req not in deploy]
        boundary_reqs: list[dict[str, Any]] = []
        asset_reqs: list[dict[str, Any]] = []
        failure_reqs: list[dict[str, Any]] = []
        for req in rest:
            req_kind = str(req.get("kind") or "").strip().lower()
            req_decision = gates.requirement_decision([req], requested_kind=req_kind)
            if req_decision is None:
                raise SupportStageError(
                    "requires entries must name an actionable kind "
                    "(download, build, verify, retry or spend)"
                )
            if (
                req_decision.gate_type is GateType.ASSET_ACQUISITION
                and not req_decision.boundary
            ):
                asset_reqs.append(req)
            elif req_decision.boundary in gates.OWNER_DECISION_KINDS:
                boundary_reqs.append(req)
            elif req_kind == "verify":
                # Authoring already hands off to the verifying stage below;
                # treating verify as a retry requirement would requeue
                # authoring instead of checking the pushed change.
                continue
            else:
                failure_reqs.append(req)
        if deploy:
            support_updates["deploy_required"] = {
                "summary": "; ".join(str(req.get("summary") or "") for req in deploy)[
                    :4000
                ],
                "requirements": deploy[:10],
                "stage": Stage.VERIFYING.value,
                "requested_at": utc_now_iso(),
                "deploy_head": code_identity(),
            }
        spec = _spec_with(
            item, support_updates, tier=_delegation_tier(item), remove=boot_removals
        )
        if asset_reqs:
            item = db.update_item(
                item.id, expected_version=item.version, spec=spec, actor=actor
            )
            results = []
            for req in asset_reqs:
                req_kind = str(req.get("kind") or "").strip().lower()
                if req_kind == "download":
                    repo, revision = _support_download_identity_for_authoring(
                        item, root, recipe_path, payload, req
                    )
                    snapshot_path = snapshot_dir_for_model(
                        cfg.fleet.cluster.beegfs_hf_hub, repo, revision
                    )
                    results.append(
                        ensure_asset_for_consumer(
                            db,
                            item,
                            kind="download",
                            model_repo=repo,
                            model_revision=revision,
                            snapshot_path=snapshot_path,
                            requirements=[dict(req)],
                            actor=actor,
                        )
                    )
                elif req_kind == "build":
                    if not _executable_build(req):
                        raise SupportStageError(
                            "build requirement is not executable; name package, "
                            "dockerfile, tag and recipe_path"
                        )
                    from autofactory.containerbuild import ContainerBuildError

                    try:
                        results.append(
                            ensure_asset_for_consumer(
                                db,
                                item,
                                kind="build",
                                requirements=[dict(req)],
                                extra_spec={
                                    "asset": {
                                        "consumer_workspace": str(ws.path),
                                        "consumer_branch": ws.branch_name,
                                    }
                                },
                                actor=actor,
                                repo_dir=root,
                            )
                        )
                    except ContainerBuildError as exc:
                        raise SupportStageError(
                            f"build requirement invalid: {exc}"
                        ) from exc
                else:
                    raise SupportStageError(
                        f"asset requirement kind {req_kind!r} is not handled here"
                    )
            fresh = db.get_item(item.id) or item
            rejected = [res for res in results if res.rejected]
            if rejected:
                return SupportStageResult(
                    ok=True, item=fresh, gate=rejected[0].gate
                )
            item = fresh
            spec = dict(item.spec) if isinstance(item.spec, dict) else spec
        if boundary_reqs:
            decision = gates.requirement_decision(boundary_reqs)
            if decision is None:
                raise SupportStageError(
                    "requires entries must name an actionable kind "
                    "(download, build, verify, retry or spend)"
                )
            question = gates.owner_question(
                kind=decision.decision_kind,
                requirements=boundary_reqs,
                cost_usd=payload.get("cost_usd"),
                duration_h=payload.get("duration_h"),
            )
            on_approval = "Run: " + "; ".join(
                str(req.get("summary") or "") for req in boundary_reqs
            )[:1500]
            why = (
                "This work needs an authority boundary only you can authorize; "
                "the gate names the exact step."
            )
            db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
            item = db.get_item(item.id) or item
            if _delegation_state(item):
                gate = _delegation_escalation(
                    db,
                    item,
                    {
                        "kind": decision.decision_kind,
                        "question": question,
                        "options": [
                            str(req.get("summary") or "") for req in boundary_reqs
                        ],
                        "requirements": boundary_reqs[:10],
                        "why": why,
                        "on_approval": on_approval,
                        "cost_usd": payload.get("cost_usd"),
                        "duration_h": payload.get("duration_h"),
                    },
                    evidence=payload["summary"],
                    actor=actor,
                    cfg=cfg,
                )
                return SupportStageResult(
                    ok=True, item=db.get_item(item.id) or item, gate=gate
                )
            details: dict[str, Any] = {
                "stage": item.stage.value,
                "origin": "support_agent",
                "decision_kind": decision.decision_kind,
                "support_class": "owner",
                "requirements": boundary_reqs[:10],
                "commit_sha": commit_sha,
                "paths": list(payload["paths"]),
                "question": question,
                "why": why,
                "on_approval": on_approval,
                "summary": payload["summary"][:4000],
                "cost_usd": payload.get("cost_usd"),
                "duration_h": payload.get("duration_h"),
            }
            if decision.boundary:
                details["boundary"] = decision.boundary
                details["requires_owner_authority"] = True
            gate = _open_owner_card(
                db,
                item,
                decision.gate_type,
                summary=(
                    f"Approve support boundary work for {item.title}: "
                    + "; ".join(str(req.get("summary") or "") for req in boundary_reqs)
                )[:300],
                details=details,
                actor=actor,
            )
            return SupportStageResult(
                ok=True, item=db.get_item(item.id) or item, gate=gate
            )
        if failure_reqs:
            decision = gates.requirement_decision(failure_reqs)
            if decision is None:
                raise SupportStageError(
                    "requires entries must name an actionable kind "
                    "(download, build, verify, retry or spend)"
                )
            item = db.update_item(
                item.id, expected_version=item.version, spec=spec, actor=actor
            )
            db.append_event(
                "item",
                item.id,
                "support.retry_required",
                actor=actor,
                payload={
                    "decision_kind": decision.decision_kind,
                    "requirements": failure_reqs[:10],
                },
            )
            updated = db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                expected_version=item.version,
                actor=actor,
                reason="support retry requirement recorded in budget"[:300],
            )
            return SupportStageResult(ok=True, item=updated, gate=None)
        if deploy:
            updates = {
                "retry_count": 0,
                "last_error_sig": "",
                "next_retry_at": 0.0,
                "spec": spec,
            }
            if recipe_path:
                updates["recipe_path"] = recipe_path
            updates.update(published)
            updated = db.transition_item(
                item.id,
                to_stage=Stage.VERIFYING,
                to_status=ItemStatus.QUEUED,
                expected_stage=item.stage,
                expected_status=ItemStatus.RUNNING,
                expected_version=item.version,
                updates=updates,
                actor=actor,
                reason="deploy prerequisite recorded; waiting for the next daemon start"[:300],
            )
            if _delegation_state(item):
                _annotate_source(
                    db,
                    item,
                    {
                        "tier": _delegation_tier(item),
                        "state": "active",
                        "stage": Stage.VERIFYING.value,
                        "text": "waiting for the daemon deploy",
                    },
                    actor=actor,
                )
            return SupportStageResult(ok=True, item=updated)
        live_gates = [
            gate
            for gate in db.list_gates(item_id=item.id)
            if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
        ]
        if live_gates:
            updated = db.update_item(
                item.id, expected_version=item.version, spec=spec, actor=actor
            )
            if updated.status is ItemStatus.RUNNING:
                target = (
                    ItemStatus.AWAITING_APPROVAL
                    if any(gates.classify_gate(gate) == "owner" for gate in live_gates)
                    else ItemStatus.BLOCKED
                )
                try:
                    updated = db.transition_item(
                        updated.id,
                        to_status=target,
                        expected_status=ItemStatus.RUNNING,
                        expected_version=updated.version,
                        actor=actor,
                        reason=f"existing gate still holds the item; asset acquired in budget"[:300],
                    )
                except (ConflictError, InvalidTransitionError):
                    updated = db.get_item(updated.id) or updated
            return SupportStageResult(ok=True, item=updated, gate=live_gates[0])

    updates: dict[str, Any] = {
        "retry_count": 0,
        "last_error_sig": "",
        "next_retry_at": 0.0,
        "spec": spec,
    }
    if recipe_path:
        updates["recipe_path"] = recipe_path
    updates.update(published)
    reason = (
        f"support authoring committed {commit_sha[:10]}: {payload['reason']}"
        if commit_sha
        else f"support authoring published no change: {payload['reason']}"
    )
    updated = db.transition_item(
        item.id,
        to_stage=Stage.VERIFYING,
        to_status=ItemStatus.QUEUED,
        expected_stage=item.stage,
        expected_status=ItemStatus.RUNNING,
        expected_version=item.version,
        updates=updates,
        actor=actor,
        reason=reason[:300],
    )
    return SupportStageResult(ok=True, item=updated)


def _apply_verifying(
    db: FactoryDB,
    item: Item,
    payload: dict[str, Any],
    boot: dict[str, Any] | None,
    *,
    actor: str,
    cfg: FactoryConfig | None = None,
    pr_state: dict[str, Any] | None = None,
) -> SupportStageResult:
    verification = {
        "verdict": payload["verdict"],
        "checks": list(payload["checks"]),
        "reason": payload["reason"],
        "boot": boot,
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    verdict = payload["verdict"]
    if (
        verdict == "fail"
        and not is_batch_repair(item)
        and bool(merge_fix(item))
    ):
        # A pending-check PR is not broken yet; never route it to authoring.
        number = linked_pr_number(item)
        live_pr_state = (
            pr_input_state(probe_pr_state(cfg, number))
            if cfg is not None and number > 0
            else None
        )
        deferred = _defer_pending_repair(db, item, live_pr_state, actor=actor)
        if deferred is not None:
            return deferred
    delegation = _delegation_state(item)
    escalation = payload.get("escalation")
    if isinstance(escalation, dict):
        spec = _spec_with(
            item,
            {"verification": verification, "escalation": escalation},
            tier=_delegation_tier(item),
        )
        db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
        item = db.get_item(item.id) or item
        gate = _delegation_escalation(
            db, item, escalation, evidence=payload["reason"], actor=actor, cfg=cfg
        )
        return SupportStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)
    if verdict == "inconclusive" and delegation:
        spec = _spec_with(item, {"verification": verification}, tier=_delegation_tier(item))
        db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
        escalated = _escalate_delegation(
            db,
            item,
            kind="capability",
            question=(
                "Delegated verification was inconclusive and needs a decision: "
                + payload["reason"]
            )[:4000],
            options=[],
            reason=payload["reason"],
            actor=actor,
            cfg=cfg,
        )
        retired = _retire_delegated(
            db, item, actor=actor, reason="delegation verification inconclusive"[:300]
        )
        return SupportStageResult(ok=True, item=retired, gate=escalated)
    if verdict == "inconclusive":
        db.update_item(
            item.id,
            expected_version=item.version,
            spec=_support_spec(item, {"verification": verification}),
            actor=actor,
        )
        return SupportStageResult(
            ok=False,
            item=db.get_item(item.id) or item,
            error="support verification is inconclusive",
            error_class="inconclusive",
            detail=payload["reason"][:2000],
            exec_status="inconclusive",
        )
    if verdict == "pass":
        spec_now = item.spec if isinstance(item.spec, dict) else {}
        if isinstance(spec_now.get("merge_fix"), dict):
            live_pr_state: dict[str, Any] | None = None
            if is_batch_repair(item):
                # Every member is proved separately: fixed-and-pushed, dropped
                # with its own card, or skipped because it already landed.
                effective, repair_reason, repair_evidence = repair_batch_effectiveness(
                    item, cfg, db=db
                )
            else:
                # The PR may have closed during this very turn; re-resolve
                # before asking whether the repair was effective.
                superseded = repair_supersession(item, cfg)
                if superseded is not None:
                    retired = _retire_superseded_repair(db, item, superseded, actor=actor)
                    return SupportStageResult(
                        ok=True,
                        item=retired,
                        error_class="repair_superseded",
                        detail=_repair_supersession_detail(superseded),
                        exec_status="superseded",
                    )
                # Cards created while the PR was armed in the merge queue
                # recorded the baseline as merge.armed_head; backfill it from
                # the linked merge card before judging the repair.
                item = seed_repair_head(db, item, actor=actor)
                # Checks can finish while the verifying turn runs; re-probe
                # once at apply time so the guard judges live PR state, not
                # the dispatch-time snapshot. A missing probe fails closed.
                number = linked_pr_number(item)
                live_pr_state = (
                    pr_input_state(probe_pr_state(cfg, number))
                    if cfg is not None and number > 0
                    else None
                )
                effective, repair_reason, repair_evidence = repair_effectiveness(
                    item, cfg, pr_state=live_pr_state
                )
            if not effective:
                if repair_reason == "repair_check_pending":
                    deferred = _defer_pending_repair(
                        db, item, live_pr_state, actor=actor
                    )
                    if deferred is not None:
                        return deferred
                return SupportStageResult(
                    ok=False,
                    item=item,
                    error=f"merge repair is not effective: {repair_reason}",
                    error_class="repair_ineffective",
                    detail=json.dumps(repair_evidence)[:2000],
                    exec_status="ineffective",
                )
        if isinstance((item.spec or {}).get("merge_fix"), dict):
            try:
                current = db.get_item(item.id) or item
                note_repair_completed(
                    db,
                    current,
                    actor=actor,
                    effective=True,
                    evidence=repair_evidence,
                )
                item = db.get_item(item.id) or current
            except Exception:  # noqa: BLE001 - completion audit must not fail pass
                pass
        if delegation:
            outcome = payload.get("gate_outcome")
            outcome = outcome if isinstance(outcome, dict) else {}
            decision = str(outcome.get("decision") or "").strip().lower()
            recommendation = str(outcome.get("recommendation") or "").strip()
            source = db.get_gate(str(delegation.get("source_gate_id") or ""))
            needs_recommendation = (
                source is not None
                and source.gate_type is GateType.SHIP_OR_RETIRE
                and decision == "approve"
                and not recommendation
            )
            tier = _delegation_tier(item)
            spec = _spec_with(
                item,
                {
                    "verification": verification,
                    "gate_outcome": outcome,
                    **_no_pr_reason_update(item, boot),
                },
                tier=tier,
            )
            db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
            if decision in {"approve", "reject"} and not needs_recommendation:
                resolved = _resolve_delegation(
                    db,
                    item,
                    decision=(
                        GateStatus.APPROVED if decision == "approve" else GateStatus.REJECTED
                    ),
                    outcome=decision,
                    note=str(outcome.get("rationale") or payload["reason"]),
                    actor=actor,
                    recommendation=recommendation or None,
                )
                updated = db.transition_item(
                    item.id,
                    to_stage=Stage.DONE,
                    to_status=ItemStatus.DONE,
                    expected_stage=item.stage,
                    expected_status=ItemStatus.RUNNING,
                    updates={
                        "retry_count": 0,
                        "last_error_sig": "",
                        "next_retry_at": 0.0,
                        "spec": spec,
                    },
                    actor=actor,
                    reason=f"delegation resolved {decision}: {payload['reason']}"[:300],
                )
                return SupportStageResult(ok=True, item=updated, gate=resolved)
            escalated = _escalate_delegation(
                db,
                item,
                kind="capability",
                question=(
                    "Delegated verification passed but returned no authorised decision: "
                    + str(outcome.get("rationale") or payload["reason"])
                )[:4000],
                options=[{"decision": "approve"}, {"decision": "reject"}],
                reason=payload["reason"],
                actor=actor,
            )
            retired = _retire_delegated(
                db, item, actor=actor, reason="delegation returned no authorised decision"[:300]
            )
            return SupportStageResult(ok=True, item=retired, gate=escalated)
        passed_spec = _spec_with(
            item,
            {
                "verification": verification,
                **_no_pr_reason_update(item, boot),
            },
        )
        support_state = passed_spec.get("support") if isinstance(passed_spec.get("support"), dict) else {}
        artifacts = (
            support_state.get("artifacts")
            if isinstance(support_state.get("artifacts"), dict)
            else {}
        )
        fix_record = merge_fix(item)
        pr_url = str(
            item.pr_url or artifacts.get("pr_url") or fix_record.get("pr_url") or ""
        )
        published_pr = bool(pr_url and "/pull/" in pr_url)
        if published_pr:
            try:
                pr_number = int(pr_url.rstrip("/").rsplit("/", 1)[-1])
            except ValueError:
                pr_number = linked_pr_number(item)
            landing = dict(passed_spec.get("landing") or {}) if isinstance(passed_spec.get("landing"), dict) else {}
            landing.update(
                {
                    "state": "awaiting_merge",
                    "pr_url": pr_url,
                    "pr_number": pr_number or linked_pr_number(item),
                    "branch": str(item.pr_branch or fix_record.get("head_branch") or ""),
                    "head_sha": str(
                        artifacts.get("commit_sha")
                        or fix_record.get("head_sha")
                        or landing.get("head_sha")
                        or ""
                    ),
                    "base_sha": str(landing.get("base_sha") or ""),
                    "published_at": str(
                        landing.get("published_at")
                        or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    ),
                    "source": str(landing.get("source") or "support"),
                }
            )
            passed_spec["landing"] = landing
        updated = db.transition_item(
            item.id,
            to_stage=Stage.VERIFYING if published_pr else Stage.DONE,
            to_status=ItemStatus.AWAITING_MERGE if published_pr else ItemStatus.DONE,
            expected_stage=item.stage,
            expected_status=ItemStatus.RUNNING,
            expected_version=item.version,
            updates={
                "retry_count": 0,
                "last_error_sig": "",
                "next_retry_at": 0.0,
                "spec": passed_spec,
            },
            actor=actor,
            reason=(
                f"support verification passed; awaiting merge of PR: {payload['reason']}"
                if published_pr
                else f"support verification passed: {payload['reason']}"
            )[:300],
        )
        return SupportStageResult(ok=True, item=updated)

    next_stage = _agent_next_stage(
        item, payload.get("next_stage"), default=Stage.AUTHORING
    )
    updated = db.transition_item(
        item.id,
        to_stage=next_stage,
        to_status=ItemStatus.QUEUED,
        expected_stage=item.stage,
        expected_status=ItemStatus.RUNNING,
        expected_version=item.version,
        updates={
            "retry_count": 0,
            "last_error_sig": "",
            "next_retry_at": 0.0,
            "spec": _spec_with(
                item,
                {"verification": verification},
                tier=max(_delegation_tier(item), _DELEGATION_STAGE_TIERS.get(next_stage, 1)),
            ),
        },
        actor=actor,
        reason=f"support verification failed -> {next_stage.value}: {payload['reason']}"[:300],
    )
    return SupportStageResult(ok=True, item=updated)


# A support verification boot exists to observe the live serve. Pre_exec probes
# write their evidence into /tmp/sparkrun_serve.log, so keep the workload up
# briefly after readiness to let them finish before the harvest and teardown.
SUPPORT_BOOT_EVIDENCE_HOLD_S = 180.0


def _support_boot_on_ready(ctx: Any) -> dict[str, Any]:
    time.sleep(SUPPORT_BOOT_EVIDENCE_HOLD_S)
    return {"ready": True}


def _opts_from(overrides: Any) -> tuple[str, ...]:
    """Translate a leg's ``overrides`` into sparkrun argv tokens.

    A ``key=value`` entry becomes ``-o key=value`` (sparkrun's recipe-default
    override).  An entry starting with ``-`` is passed verbatim, split on shell
    quoting, so ``--image ref@sha256:…`` is one override too.  Order is
    preserved: two runs of the same leg must produce byte-identical argv.
    """
    tokens: list[str] = []
    for raw in overrides or ():
        entry = str(raw).strip()
        if not entry:
            continue
        if entry.startswith("-"):
            tokens.extend(shlex.split(entry))
        elif "=" in entry:
            tokens.extend(("-o", entry))
        else:
            raise ValueError(f"override {entry!r} is neither -flag nor key=value")
    return tuple(tokens)


PAIR_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _boot_legs(boot: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize ``verification_boot`` into one leg per boot.

    The plain dict form is the one-leg case and keeps its exact behaviour: no
    label, the boot's own ``recipe_path``/``node_cost``/``overrides``.  A
    ``legs`` list is an A/B pair: two boots, one lease, both on one host.
    """
    legs = boot.get("legs")
    if legs is None:
        overrides = tuple(boot.get("overrides") or ())
        return [
            {
                "label": "",
                "recipe_path": str(boot.get("recipe_path") or "").strip(),
                "node_cost": boot.get("node_cost"),
                "overrides": overrides,
                "opts": _opts_from(overrides),
            }
        ]
    if not isinstance(legs, list) or not legs:
        raise ValueError("verification_boot.legs must be a non-empty list")
    if len(legs) > 2:
        raise ValueError("a verification_boot pair has at most two legs")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for leg in legs:
        if not isinstance(leg, dict):
            raise ValueError("each verification_boot leg must be an object")
        label = str(leg.get("label") or "").strip()
        if not PAIR_LABEL_RE.match(label):
            raise ValueError(
                f"leg label {label!r} must be lowercase letters, digits, '-' or '_'"
            )
        if label in seen:
            raise ValueError(f"duplicate leg label {label!r}")
        seen.add(label)
        overrides = tuple(leg.get("overrides") or ())
        out.append(
            {
                "label": label,
                "recipe_path": str(leg.get("recipe_path") or "").strip(),
                "node_cost": boot.get("node_cost"),
                "overrides": overrides,
                "opts": _opts_from(overrides),
            }
        )
    if len(out) == 2:
        paths = [leg["recipe_path"] for leg in out]
        if paths[0] == paths[1] and out[0]["overrides"] == out[1]["overrides"]:
            raise ValueError("the two legs are identical; an A/B needs one differing knob")
        if any(not path for path in paths):
            raise ValueError("every verification_boot leg needs a recipe_path")
    return out


def _boot_signature(legs: list[dict[str, Any]], pin_nodes: tuple[str, ...]) -> str:
    """Identity of a boot request: a rewritten spec starts a fresh pass."""
    return json.dumps({"legs": legs, "pin": list(pin_nodes)}, sort_keys=True, default=str)


def _boot_progress(
    item: Item,
    legs: list[dict[str, Any]],
    pin_nodes: tuple[str, ...],
    *,
    pass_id: str,
) -> dict[str, Any]:
    """Leg receipts this boot request has already produced in this pass."""
    state = _support_state(item).get("verification_boot_progress")
    signature = _boot_signature(legs, pin_nodes)
    if (
        isinstance(state, dict)
        and state.get("pass_id") == pass_id
        and state.get("boot") == signature
    ):
        return {**state, "boot": signature}
    return {"pass_id": pass_id, "boot": signature, "leg_receipts": {}, "pinned_hosts": []}


def _persist_boot_progress(
    db: FactoryDB, item: Item, progress: dict[str, Any], *, actor: str
) -> Item:
    fresh = db.get_item(item.id) or item
    return db.update_item(
        fresh.id,
        spec=_support_spec(fresh, {"verification_boot_progress": progress}),
        actor=actor,
    )


def _consume_boot(
    db: FactoryDB,
    item: Item,
    boot: dict[str, Any],
    progress: dict[str, Any],
    *,
    actor: str,
) -> dict[str, Any]:
    """Mark a measured boot consumed so a requeue cannot re-arm it.

    The boot spec stays in place (turns and the no-PR reason read it); the
    ``consumed`` marker is what tells a later dispatch the work is done.
    """
    if isinstance(boot.get("consumed"), dict):
        return boot
    recorded = dict(progress.get("leg_receipts") or {})
    consumed = {
        **boot,
        "consumed": {
            "pass_id": str(progress.get("pass_id") or ""),
            "receipt_ids": [recorded[label] for label in sorted(recorded)],
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    }
    fresh = db.get_item(item.id) or item
    db.update_item(
        fresh.id, spec=_support_spec(fresh, {"verification_boot": consumed}), actor=actor
    )
    return consumed


def _measured_boot_outcome(
    db: FactoryDB,
    item: Item,
    boot: dict[str, Any],
    legs: list[dict[str, Any]],
    recorded: dict[str, str],
) -> _BootOutcome:
    """Report the receipts a consumed boot already produced instead of booting."""
    fallback = [str(r) for r in (boot.get("consumed") or {}).get("receipt_ids") or ()]
    ids = [
        recorded.get(leg["label"]) or (fallback[i] if i < len(fallback) else "")
        for i, leg in enumerate(legs)
    ]
    by_id = {r.id: r for r in db.list_receipts(item_id=item.id)}
    receipts = tuple(by_id[rid] for rid in ids if rid in by_id)
    evidence = {
        "pair": len(legs) > 1,
        "consumed": True,
        "receipt_ids": [r.id for r in receipts],
        "legs": [
            {"label": leg["label"], "receipt_id": recorded.get(leg["label"], "")}
            for leg in legs
        ],
    }
    return _BootOutcome(
        status="ok",
        evidence=evidence,
        receipts=receipts,
        receipt=receipts[-1] if receipts else None,
        exec_status="consumed",
    )


def _run_support_boot(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    *,
    lease_manager: LeaseManager,
    executor: ArmExecutor,
    repo_dir: Path,
    receipts_root: Path,
    logs_url: str,
    actor: str,
    asset_probe: Callable[[str, str], Any] | None = None,
) -> _BootOutcome:
    """Boot the item's ``verification_boot``: one leg, or a pinned pair on one lease."""
    support = _support_state(item)
    boot = support.get("verification_boot")
    if not isinstance(boot, dict):
        return _BootOutcome(status="failed", error_class="boot_refused", error="no verification boot was requested")
    if not bool(getattr(cfg.app.scheduler, "support_verification_boot", True)):
        return _BootOutcome(
            status="failed",
            error_class="boot_refused",
            error="support verification boots are disabled by [scheduler] support_verification_boot",
        )
    try:
        legs = _boot_legs(boot)
    except ValueError as exc:
        return _BootOutcome(status="failed", error_class="boot_refused", error=str(exc))
    pin_nodes = tuple(str(n) for n in (boot.get("pin_hosts") or ()))
    exclusive = bool(boot.get("exclusive"))
    triage_actor = getattr(getattr(cfg.app, "troubleshooting", None), "actor", "triage-agent")
    progress = _boot_progress(
        item, legs, pin_nodes, pass_id=_pass_boundary_ts(db, item, triage_actor)
    )
    recorded = {str(k): str(v) for k, v in (progress.get("leg_receipts") or {}).items()}
    if all(leg["label"] in recorded for leg in legs):
        # A paused or requeued item re-enters verifying: this pass already
        # measured every leg, so consume the boot instead of booting it again.
        _consume_boot(db, item, boot, progress, actor=actor)
        return _measured_boot_outcome(db, item, boot, legs, recorded)
    if isinstance(boot.get("consumed"), dict):
        return _measured_boot_outcome(db, item, boot, legs, recorded)
    labels = [leg["label"] for leg in legs]
    pair = len(legs) > 1
    pending = [leg for leg in legs if leg["label"] not in recorded]

    def _release_item_lease(reason: str) -> None:
        """Release whatever this item still holds; a no-op when a leg already did.

        Looking the lease up instead of remembering one keeps the pair abort path
        free of double-release guesses.
        """
        for active in db.list_active_leases():
            if active.item_id == item.id and not active.permanent:
                lease_manager.release(active.id, actor=actor, reason=reason[:300])

    leg_evidence: list[dict[str, Any]] = []
    outcome: _BootOutcome | None = None
    # After leg one the pair's host set IS the pin: if the lease is gone when a
    # later leg looks for it, that leg must refuse rather than land elsewhere.
    pinned_hosts: tuple[str, ...] = (
        tuple(str(n) for n in (progress.get("pinned_hosts") or ())) or pin_nodes
    )
    for leg in pending:
        index = labels.index(leg["label"])
        last = index == len(labels) - 1
        out = _run_support_boot_leg(
            db,
            cfg,
            item,
            lease_manager=lease_manager,
            executor=executor,
            repo_dir=repo_dir,
            receipts_root=receipts_root,
            logs_url=logs_url,
            actor=actor,
            boot=leg,
            leg_subdir=f"leg-{leg['label']}" if pair else "",
            # Leg one acquires; every later leg finds that live lease and boots on
            # it, so both boots share one host.  Only the last leg releases --
            # except an exclusive window, whose reservation re-acquires the node
            # between legs and is the only claim allowed on it.
            hold_lease=not last and not exclusive,
            pin_nodes=pinned_hosts,
            asset_probe=asset_probe,
        )
        if index == 0 and not pinned_hosts:
            # An exclusive leg released its lease above, so the evidence is the
            # only record of the host the second leg must return to.
            seen = tuple(str(n) for n in (out.evidence or {}).get("hosts") or ())
            if seen:
                pinned_hosts = seen
            else:
                for active in db.list_active_leases():
                    if active.item_id == item.id and not active.permanent:
                        pinned_hosts = tuple(active.node_ids)
                        break
        if out.receipt is not None:
            # Record each leg as it lands: a pause between legs resumes at the
            # leg still missing instead of re-booting the measured one.
            recorded[leg["label"]] = out.receipt.id
        leg_evidence.append({"label": leg["label"], **(out.evidence or {})})
        outcome = out
        if out.status != "ok":
            # A dirty teardown keeps the lease on purpose (survivor verification).
            if out.error_class != "teardown_dirty":
                _release_item_lease(f"boot aborted after {leg['label']}: {out.error_class}")
            break
        progress = {
            **progress,
            "leg_receipts": dict(recorded),
            "pinned_hosts": list(pinned_hosts),
        }
        item = _persist_boot_progress(db, item, progress, actor=actor)
    if outcome is None:  # defensive: legs is non-empty
        return _BootOutcome(status="failed", error_class="boot_refused", error="no legs to boot")
    if outcome.status == "ok" and all(label in recorded for label in labels):
        progress = {
            **progress,
            "leg_receipts": dict(recorded),
            "pinned_hosts": list(pinned_hosts),
        }
        _persist_boot_progress(db, item, progress, actor=actor)
        _consume_boot(db, item, boot, progress, actor=actor)
    if not pair:
        # One-leg boots keep their evidence shape; only the guard is new.
        return outcome
    by_id = {r.id: r for r in db.list_receipts(item_id=item.id)}
    all_receipts = tuple(
        by_id[recorded[label]] for label in labels if recorded.get(label) in by_id
    )
    aggregated = {
        **(outcome.evidence or {}),
        "pair": True,
        "legs": leg_evidence,
        "receipt_ids": [r.id for r in all_receipts],
    }
    return replace(
        outcome,
        evidence=aggregated,
        receipts=all_receipts,
        receipt=all_receipts[-1] if all_receipts else None,
    )


def _download_identity(
    item: Item,
    *,
    recipe_file: Path | None = None,
    requirement: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Resolve (repo, exact revision) from a requirement, recipe, or item."""
    req = requirement or {}
    repo = str(req.get("model_repo") or req.get("model") or "").strip()
    revision = str(req.get("model_revision") or req.get("revision") or "").strip()
    meta = None
    if recipe_file is not None and recipe_file.is_file():
        try:
            meta = parse_recipe_meta(recipe_file.read_text(encoding="utf-8"))
        except OSError:
            meta = None
    if meta is not None:
        if not repo:
            repo = str(meta.model or "").strip()
        if not revision:
            revision = str(meta.model_revision or "").strip()
    item_repo = normalize_model_repo(item.model_repo)
    if not repo:
        repo = item.model_repo
        if not revision:
            revision = str(item.model_revision or "").strip()
    elif (
        not revision
        and item_repo
        and normalize_model_repo(repo) == item_repo
    ):
        revision = str(item.model_revision or "").strip()
    repo = normalize_model_repo(repo)
    revision = revision.strip()
    if not repo or not revision:
        return None
    return repo, revision


def _support_download_identity_for_authoring(
    item: Item,
    root: Path,
    recipe_path: str,
    payload: Mapping[str, Any],
    requirement: Mapping[str, Any],
) -> tuple[str, str]:
    candidates: list[Path] = []
    verification = str(payload.get("verification_recipe") or "").strip()
    if verification:
        candidates.append(root / verification)
    if recipe_path:
        candidates.append(root / recipe_path)
    req = dict(requirement)
    repo = str(req.get("model_repo") or req.get("model") or "").strip()
    revision = str(req.get("model_revision") or req.get("revision") or "").strip()
    for path in candidates:
        if not path.is_file():
            continue
        try:
            meta = parse_recipe_meta(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if not repo:
            repo = str(meta.model or "").strip()
        if not revision:
            revision = str(meta.model_revision or "").strip()
        if repo and revision:
            break
    if not repo:
        repo = str(item.model_repo or "").strip()
    if not revision:
        revision = str(item.model_revision or "").strip()
    repo = normalize_model_repo(repo)
    revision = revision.strip()
    if not repo or not revision:
        raise SupportStageError(
            "download requirement needs model_repo and model_revision (or a verified "
            "recipe carrying a 40-char model_revision)"
        )
    return repo, revision


def _waiting_asset_outcome(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    *,
    recipe_file: Path,
    asset_probe: Callable[[str, str], Any] | None,
    actor: str,
    force_missing: bool = False,
) -> _BootOutcome | None:
    """Ensure the download asset card when this boot leg sees a missing snapshot."""
    if asset_probe is None:
        return None
    identity = _download_identity(item, recipe_file=recipe_file)
    if identity is None:
        return None
    repo, revision = identity
    if not force_missing:
        try:
            snap = asset_probe(repo, revision)
        except Exception:  # noqa: BLE001 - unprobeable keeps the environment path
            return None
        if getattr(snap, "ok", False):
            return None
        status = str(getattr(snap, "status", "") or "").strip()
        if status not in {"missing", "corrupt"}:
            return None
    snapshot_path = snapshot_dir_for_model(
        cfg.fleet.cluster.beegfs_hf_hub, repo, revision
    )
    requirement = {
        "kind": "download",
        "summary": f"download {repo}@{revision} into {snapshot_path}",
    }
    try:
        result = ensure_asset_for_consumer(
            db,
            item,
            kind="download",
            model_repo=repo,
            model_revision=revision,
            snapshot_path=snapshot_path,
            requirements=[requirement],
            actor=actor,
        )
    except MissingAssetIdentity:
        return None
    fresh = db.get_item(item.id) or item
    if result.rejected:
        return _BootOutcome(
            status="waiting_asset",
            gate=result.gate,
            asset_item_id=result.asset.id,
            detail=(
                f"asset acquisition {result.asset.id} was rejected; owner gate "
                f"{result.gate.id if result.gate else 'pending'}"
            ),
            error="asset_rejected",
        )
    if result.satisfied:
        return None
    requeued = requeue_consumer_for_asset(
        db, fresh, asset_id=result.asset.id, stage=fresh.stage, actor=actor
    )
    return _BootOutcome(
        status="waiting_asset",
        asset_item_id=result.asset.id,
        detail=f"waiting for asset acquisition {result.asset.id}",
        exec_status="waiting_asset",
    )


def _run_support_boot_leg(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    *,
    lease_manager: LeaseManager,
    executor: ArmExecutor,
    repo_dir: Path,
    receipts_root: Path,
    logs_url: str,
    actor: str,
    boot: dict[str, Any],
    leg_subdir: str,
    hold_lease: bool,
    pin_nodes: tuple[str, ...] = (),
    asset_probe: Callable[[str, str], Any] | None = None,
) -> _BootOutcome:
    support = _support_state(item)
    recipe_path = str(boot.get("recipe_path") or "").strip()
    if not recipe_path:
        return _BootOutcome(status="failed", error_class="boot_refused", error="boot request has no recipe_path")
    boot_nodes = boot.get("node_cost")
    effective_nodes = item.node_cost if boot_nodes is None else int(boot_nodes)
    if recipe_path.startswith("/") or "\\" in recipe_path or any(
        part in {"", ".", ".."} for part in recipe_path.split("/")
    ):
        return _BootOutcome(status="failed", error_class="boot_refused", error="boot recipe_path is not workspace-relative")

    effective_repo = Path(str(support.get("workspace_path") or repo_dir))
    if item.kind is ItemKind.RUNTIME:
        # A runtime pin verifies the authored arm, whose min_nodes can exceed the
        # runtime's own floor; the recorded boot shape is that arm's node count.
        if effective_nodes < item.node_cost:
            return _BootOutcome(
                status="failed",
                error_class="boot_refused",
                error=(
                    f"boot request asks for {effective_nodes} nodes but the item "
                    f"needs at least {item.node_cost}"
                ),
            )
    else:
        # A support maintenance card keeps its intake node_cost floor while the
        # live recipe it maintains can declare a larger min_nodes.
        shape_nodes = max(
            item.node_cost,
            _recipe_min_nodes(effective_repo.resolve(), recipe_path),
        )
        if effective_nodes != shape_nodes:
            return _BootOutcome(
                status="failed",
                error_class="boot_refused",
                error=(
                    f"boot request asks for {effective_nodes} nodes but the item shape is "
                    f"{shape_nodes}"
                ),
            )
    recipe_file = effective_repo / recipe_path
    transport = getattr(executor, "_transport", None)

    # Missing checkpoint resolved before any lease: wait on a deduped asset card.
    waiting = _waiting_asset_outcome(
        db,
        cfg,
        item,
        recipe_file=recipe_file,
        asset_probe=asset_probe,
        actor=actor,
    )
    if waiting is not None:
        return waiting

    # A live lease that already covers the shape is this item's reservation: boot
    # on it instead of competing. A pair's second leg lands here and reuses the
    # first leg's lease, so both boots share one host. An expired lease that never
    # recorded a launch never started a workload, so it is stale capacity to
    # release; the fresh acquisition below then re-creates the reservation.
    for stale in db.list_expired_unreleased_leases():
        if stale.item_id == item.id and not stale.permanent and not stale.launch_meta:
            lease_manager.release(
                stale.id, actor=actor, reason="expired unused reservation"
            )
    lease = next(
        (
            active
            for active in db.list_active_leases()
            if active.item_id == item.id
            and not active.permanent
            and len(active.node_ids) >= effective_nodes
        ),
        None,
    )
    if lease is None:
        # Exclude nodes whose serving port is already bound (e.g. an
        # infrastructure daemon on :8010) so placement cannot lease a host the
        # boot could never serve on.
        port = (
            parse_recipe_meta(recipe_file.read_text(encoding="utf-8")).port
            if recipe_file.is_file()
            else 8000
        )
        held_ids = {
            nid
            for active in db.list_leases(include_released=False)
            for nid in active.node_ids
        }
        probe_nodes = tuple(n for n in cfg.fleet.nodes if n.node_id not in held_ids)
        port_conflicts = (
            tuple(check_port_conflicts(probe_nodes, port, transport))
            if probe_nodes and transport is not None
            else ()
        )
        excluded_nodes = {conflict.node_id for conflict in port_conflicts}
        try:
            lease = lease_manager.acquire_for_shape(
                effective_nodes,
                holder=f"support:{item.id}",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=max(cfg.app.scheduler.lease_ttl_s, 7200.0),
                item_id=item.id,
                memory_risky=item.memory_risky,
                pin_nodes=pin_nodes,
                excluded_nodes=excluded_nodes,
                reason=f"support verification boot for {item.id}",
                actor=actor,
            )
        except ConflictError as exc:
            detail = str(exc)
            if port_conflicts:
                detail += "; port " + str(port) + " already bound on " + ", ".join(
                    f"{c.node_id} ({c.holder_kind}: {c.detail[:80]})"
                    for c in port_conflicts
                )
            db.note_deferral(
                item.id,
                item.stage.value,
                f"support boot found no free nodes ({detail})"[:280],
                db.active_blocker_nodes(),
            )
            db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                expected_version=item.version,
                updates={"next_retry_at": time.time() + SUPPORT_BOOT_BACKOFF_S},
                actor=actor,
                reason=f"deferred: support boot found no free nodes ({detail})"[:300],
            )
            return _BootOutcome(status="deferred", detail=detail)

    try:
        target_nodes = tuple(cfg.fleet.node_by_id(nid) for nid in lease.node_ids)
    except Exception as exc:
        lease_manager.release(lease.id, actor=actor, reason="support boot placement failed")
        return _BootOutcome(
            status="failed",
            error_class="placement_failed",
            error=f"lease names an unknown node: {exc}",
        )

    if not recipe_file.is_file():
        lease_manager.release(lease.id, actor=actor, reason="support boot recipe missing")
        return _BootOutcome(
            status="failed",
            error_class="missing_recipe",
            error=f"verification recipe not found: {recipe_path}",
        )

    run_id = db.new_run_id()
    receipt_dir = receipts_root / item.id / run_id
    if leg_subdir:
        # A pair writes one receipt per leg, so a citation names the leg it read.
        receipt_dir = receipt_dir / leg_subdir
    run = db.create_stage_run(
        item_id=item.id,
        stage=item.stage,
        attempt=item.retry_count + 1,
        runner_kind=RunnerKind.SSH_EXEC,
        run_id=run_id,
        log_path=str(receipt_dir / "run.log"),
        actor=actor,
    )
    exec_res = None
    measure: dict[str, Any] | None = None
    requested = support.get("measure")
    if isinstance(requested, dict):
        measure = {**MEMORY_GROWTH_MEASURE, **requested}
    elif recipe_path == MEMORY_GROWTH_RECIPE:
        # The wrapper is the pre-registered experiment: refuse rather than boot
        # a serve whose memory signal would never be sampled.
        if not getattr(executor, "supports_ready_transport", False):
            detail = (
                "the memory-growth measurement needs a daemon restart: this "
                "executor cannot hand the live transport to on_ready"
            )
            db.finish_stage_run(
                run.id,
                status="failed",
                error_class="daemon_restart_required",
                error_detail=detail,
                actor=actor,
            )
            lease_manager.release(lease.id, actor=actor, reason="support boot refused: daemon restart required")
            return _BootOutcome(
                status="failed",
                error_class="daemon_restart_required",
                error=detail,
                run_id=run.id,
            )
        measure = dict(MEMORY_GROWTH_MEASURE)
    on_ready = (
        _memory_growth_on_ready(measure)
        if measure is not None
        else _support_boot_on_ready
    )
    try:
        req = ExecutionRequest(
            run_id=run.id,
            repo_dir=effective_repo,
            recipe_rel_path=recipe_path,
            target_nodes=target_nodes,
            local_receipt_dir=receipt_dir,
            memory_risky=item.memory_risky,
            sparkrun_opts=boot.get("opts") or (),
            on_launch_recorded=lambda meta: lease_manager.record_launch(lease.id, meta, actor=actor),
            on_ready=on_ready,
            on_teardown=lambda: db.set_stage_run_finalizing(run.id, True, actor=actor),
            require_inference=True,
            logs_url=logs_url,
        )
        exec_res = executor.execute(req)
        if exec_res.log_channel_error:
            db.append_event(
                "stage_run",
                run.id,
                "stage_run.log_channel_missing",
                actor=actor,
                payload={"run_id": exec_res.run_id, "error": exec_res.log_channel_error},
            )
    except Exception as exc:
        tb = traceback.format_exc()
        db.finish_stage_run(
            run.id,
            status="failed",
            error_class=type(exc).__name__,
            error_detail=str(exc)[:2000],
            actor=actor,
        )
        if not db.stage_run_is_current(item.id, run.id):
            # The item moved on while this boot ran; its gate belongs to the old pass.
            return _BootOutcome(
                status="failed",
                error_class="superseded_turn",
                error=str(exc),
                detail=tb[-2000:],
                exec_status="superseded",
                run_id=run.id,
            )
        gate = gates.open_technical_gate(
            db,
            item,
            GateType.UNKNOWN_EXCEPTION,
            f"Unexpected support boot exception for {item.title}: {type(exc).__name__}: {exc}"[:300],
            details={
                "stage": item.stage.value,
                "lease_id": lease.id,
                "exception": type(exc).__name__,
                "traceback": tb[-2000:],
                "recommended_next_step": "inspect the lease and the staged arm before retrying",
            },
            actor=actor,
        )
        return _BootOutcome(
            status="failed",
            error_class=type(exc).__name__,
            error=str(exc),
            detail=tb[-2000:],
            exec_status="exception",
            gate=gate,
            run_id=run.id,
        )

    if not exec_res.teardown_clean:
        detail = "; ".join(exec_res.teardown_errors) or "survivor container remained after reap"
        db.finish_stage_run(
            run.id,
            status="failed",
            output={"teardown": exec_res.teardown_record()},
            error_class="teardown_dirty",
            error_detail=detail[:2000],
            actor=actor,
        )
        return _BootOutcome(
            status="failed",
            error_class="teardown_dirty",
            error="support verification boot teardown was not clean; lease retained",
            detail=detail,
            exec_status="teardown_dirty",
            run_id=run.id,
        )

    if not hold_lease:
        # A pair holds the lease until its last leg: both boots must share the host.
        lease_manager.release(
            lease.id, actor=actor, reason=f"support verification finished ({exec_res.status})"
        )

    if exec_res.status == "claim_busy":
        db.finish_stage_run(
            run.id, status="deferred", error_class="claim_busy", error_detail=exec_res.detail[:2000], actor=actor
        )
        return _BootOutcome(status="deferred", detail=exec_res.detail, exec_status="claim_busy", run_id=run.id)

    measurement: dict[str, Any] | None = None
    if measure is not None:
        callback = exec_res.callback_result
        if isinstance(callback, dict) and callback.get("kind") == "memory-growth":
            measurement = callback
        if measurement is None:
            detail = (
                "the pre-registered memory-growth measurement produced no result"
                + (f": {exec_res.detail}" if exec_res.detail else "")
            )
            db.finish_stage_run(
                run.id,
                status="failed",
                error_class="measurement_missing",
                error_detail=detail[:2000],
                actor=actor,
            )
            return _BootOutcome(
                status="failed",
                error_class="measurement_missing",
                error=detail,
                exec_status=exec_res.status,
                run_id=run.id,
            )

    boot_verdict = exec_res.watchdog.verdict if exec_res.watchdog is not None else exec_res.status
    validity = measurement.get("validity") if isinstance(measurement, dict) else None
    measurement_valid = bool(isinstance(validity, dict) and validity.get("valid"))
    ttr_s = exec_res.watchdog.elapsed_s if exec_res.watchdog is not None else None
    image_digest = ""
    try:
        image_digest = str(exec_res.bundle.recipe_meta.image or "")
    except (AttributeError, TypeError):
        pass
    receipt = db.create_receipt(
        item_id=item.id,
        recipe_path=recipe_path,
        hosts=lease.node_ids,
        boot_verdict=boot_verdict,
        oom_verdict=exec_res.oom_verdict,
        receipt_dir=str(receipt_dir),
        stage_run_id=run.id,
        sparkrun_task_id=exec_res.task_id,
        image_digest=image_digest,
        model_revision=item.model_revision,
        ttr_s=ttr_s,
        measured=measurement_valid,
        metrics_status={"measurement_validity": validity} if validity else None,
        serve_logs=exec_res.harvested_files,
        overrides=boot.get("overrides") or (),
        actor=actor,
    )
    evidence = {
        "boot_verdict": boot_verdict,
        "oom_verdict": exec_res.oom_verdict,
        "ttr_s": ttr_s,
        "status": exec_res.status,
        "receipt_id": receipt.id,
        "hosts": list(lease.node_ids),
        "harvested_files": list(exec_res.harvested_files),
    }
    if measurement is not None:
        evidence["measurement"] = measurement
    if measurement is not None and not measurement_valid:
        detail = str(
            (validity or {}).get("reason") or "the measurement series is invalid"
        )
        db.finish_stage_run(
            run.id,
            status="failed",
            output=evidence,
            log_path=str(receipt_dir / "receipt.json"),
            error_class="measurement_invalid",
            error_detail=detail[:2000],
            actor=actor,
        )
        return _BootOutcome(
            status="failed",
            evidence=evidence,
            receipt=receipt,
            error=f"support verification boot produced an invalid measurement: {detail}",
            error_class="measurement_invalid",
            detail=detail,
            exec_status=exec_res.status,
            run_id=run.id,
        )
    healthy = boot_verdict == "healthy" and exec_res.oom_verdict == "clean"
    evidence["teardown"] = exec_res.teardown_record()
    db.finish_stage_run(
        run.id,
        status="succeeded" if healthy else "failed",
        output=evidence,
        log_path=str(receipt_dir / "receipt.json"),
        error_class="" if healthy else "boot_failed",
        error_detail=(
            ""
            if healthy
            else f"boot_verdict={boot_verdict}, oom_verdict={exec_res.oom_verdict}: {exec_res.detail}"[:2000]
        ),
        actor=actor,
    )
    if not healthy:
        preflight = exec_res.preflight
        bad_snaps = tuple(
            snap for snap in (preflight.snapshots if preflight is not None else ()) if not snap.ok
        )
        missing_asset = bool(
            exec_res.status == "preflight_failed"
            and preflight is not None
            and preflight.status == "cache_unhealthy"
            and bad_snaps
            and all(snap.status in {"missing", "corrupt"} for snap in bad_snaps)
        )
        if missing_asset:
            waiting = _waiting_asset_outcome(
                db,
                cfg,
                db.get_item(item.id) or item,
                recipe_file=recipe_file,
                asset_probe=asset_probe,
                actor=actor,
                force_missing=True,
            )
            if waiting is not None:
                return replace(
                    waiting,
                    evidence=evidence,
                    receipt=receipt,
                    exec_status=exec_res.status,
                )
        return _BootOutcome(
            status="failed",
            evidence=evidence,
            receipt=receipt,
            error="support verification boot did not reach a healthy, clean state",
            error_class="boot_failed",
            # Keep the executor's detail: the shared interruption classifier needs
            # the preflight markers (port held, beegfs, pool outage) to requeue free.
            detail=f"boot_verdict={boot_verdict}, oom_verdict={exec_res.oom_verdict}: {exec_res.detail}"[:2000],
            exec_status=exec_res.status,
            run_id=run.id,
            missing_asset=missing_asset,
        )
    return _BootOutcome(status="ok", evidence=evidence, receipt=receipt, exec_status=exec_res.status, run_id=run.id)


def _apply_support_payload(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    payload: dict[str, Any],
    workspace: IsolatedWorkspace | None,
    boot_evidence: dict[str, Any] | None,
    *,
    actor: str,
    run_id: str = "",
    pr_state: dict[str, Any] | None = None,
) -> SupportStageResult:
    if item.stage is Stage.BACKLOG:
        return _apply_backlog(db, item, payload, actor=actor, cfg=cfg)
    if item.stage is Stage.RESEARCHING:
        return _apply_research(db, item, payload, actor=actor, cfg=cfg)
    if item.stage is Stage.AUTHORING:
        return _apply_authoring(db, cfg, item, payload, workspace, actor=actor, run_id=run_id)
    if item.stage is Stage.VERIFYING:
        return _apply_verifying(
            db, item, payload, boot_evidence, actor=actor, cfg=cfg, pr_state=pr_state
        )
    raise SupportStageError(f"unsupported support stage: {item.stage.value}")


def _executable_build(requirement: Mapping[str, Any]) -> bool:
    """Whether a ``kind: build`` requirement names a build the daemon can run.

    A requirement that only carries prose ("from a checkout, run docker build")
    is the operator's manual instruction: the builder rejects it as
    non-executable on every support turn, so the item can never advance past it.
    Structured builds keep the same hard failure they always had.
    """
    return bool(
        str(requirement.get("package") or requirement.get("image") or "").strip()
        and str(requirement.get("dockerfile") or "").strip()
        and str(requirement.get("tag") or "").strip()
    )


def _build_requirement_pairs(
    db: FactoryDB, item: Item
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Approved asset gates whose executable ``kind: build`` requirements have not run yet."""
    recorded = _support_state(item).get("container_builds")
    recorded = recorded if isinstance(recorded, dict) else {}
    pending: list[tuple[str, list[dict[str, Any]]]] = []
    for gate in db.list_gates(
        item_id=item.id,
        gate_type=GateType.ASSET_ACQUISITION,
        status=GateStatus.APPROVED,
    ):
        if gate.id in recorded:
            continue
        requirements: list[dict[str, Any]] = []
        sources = [gate.details.get("requirements") or []]
        for need in gate.details.get("merged_needs") or []:
            if isinstance(need, dict):
                sources.append(need.get("requirements") or [])
        for entries in sources:
            for entry in entries:
                if isinstance(entry, dict) and str(entry.get("kind") or "").strip().lower() == "build":
                    if _executable_build(entry):
                        requirements.append(dict(entry))
        if requirements:
            pending.append((gate.id, requirements))
    support = _support_state(item)
    for acquired in support.get("asset_acquisitions") or []:
        if not isinstance(acquired, dict):
            continue
        asset_id = str(acquired.get("id") or "").strip()
        if not asset_id or asset_id in recorded:
            continue
        requirements = [
            dict(entry)
            for entry in list(acquired.get("requirements") or [])
            if isinstance(entry, dict)
            and str(entry.get("kind") or "").strip().lower() == "build"
            and _executable_build(entry)
        ]
        if requirements:
            pending.append((asset_id, requirements))
    return pending


def _recorded_asset_build(
    item: Item, requirement: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Match a completed ``spec.assets.container_builds`` entry to a requirement.

    The builder records its asset before returning; a support ledger that lost
    that receipt to a stale CAS write can be reconciled from the asset record.
    """
    from autofactory.containerbuild import BuildSpec

    assets = item.spec.get("assets") if isinstance(item.spec, dict) else None
    builds = assets.get("container_builds") if isinstance(assets, dict) else None
    if not isinstance(builds, list):
        return None
    try:
        want = BuildSpec.from_requirement(requirement)
    except Exception:  # noqa: BLE001 - an unparseable requirement stays pending
        return None
    for entry in reversed(builds):
        if not isinstance(entry, dict):
            continue
        dockerfile = entry.get("dockerfile")
        path = dockerfile.get("path") if isinstance(dockerfile, dict) else dockerfile
        args = entry.get("build_args")
        args = {str(k): str(v) for k, v in args.items()} if isinstance(args, dict) else {}
        if (
            str(entry.get("digest") or "").strip()
            and str(entry.get("package") or "") == want.package
            and str(entry.get("image") or "") in ("", want.base)
            and str(entry.get("tag") or "") == want.tag
            and path == want.dockerfile
            and str(entry.get("context") or ".") == want.context
            and str(entry.get("platform") or want.platform) == want.platform
            and args == dict(want.build_args)
        ):
            return dict(entry)
    return None


def _persist_container_builds(
    db: FactoryDB,
    item: Item,
    recorded: dict[str, list[dict[str, Any]]],
    actor: str,
) -> Item:
    # A build records its asset on the item while it runs, bumping the item
    # version; merge into the latest row instead of CAS-updating from the
    # dispatch snapshot, which would drop the recorded builds and leave the
    # gate pending forever.
    for _attempt in range(3):
        current = db.get_item(item.id) or item
        current_support = _support_state(current)
        merged = current_support.get("container_builds")
        merged = dict(merged) if isinstance(merged, dict) else {}
        merged.update(recorded)
        spec = _support_spec(current, {"container_builds": merged})
        try:
            updated = db.update_item(
                current.id, expected_version=current.version, spec=spec, actor=actor
            )
            return updated
        except ConflictError:
            continue
        except Exception:  # noqa: BLE001 - a losing CAS race keeps the build receipt
            break
    return db.get_item(item.id) or item


def _materialize_approved_builds(
    db: FactoryDB,
    item: Item,
    *,
    asset_build: Callable[[Item, dict[str, Any], Any], dict[str, Any]] | None,
    workspace: IsolatedWorkspace | None,
    actor: str,
) -> tuple[Item, SupportStageResult | None]:
    pending = _build_requirement_pairs(db, item)
    if not pending:
        return item, None
    recorded = _support_state(item).get("container_builds")
    recorded = dict(recorded) if isinstance(recorded, dict) else {}
    if workspace is None:
        # No checkout means no build can run here (the verifying path): a
        # requirement already satisfied by a recorded asset receipt is
        # reconciled instead of refusing the item forever.
        reconciled: dict[str, list[dict[str, Any]]] = {}
        for gate_id, requirements in pending:
            matches = [
                _recorded_asset_build(item, requirement) for requirement in requirements
            ]
            if any(match is None for match in matches):
                break
            reconciled[gate_id] = [match for match in matches if match is not None]
        if len(reconciled) == len(pending):
            for gate_id, built in reconciled.items():
                recorded[gate_id] = built
                db.append_event(
                    "item",
                    item.id,
                    "support.container_build",
                    actor=actor,
                    payload={"gate_id": gate_id, "builds": built},
                )
            return _persist_container_builds(db, item, recorded, actor), None
    if asset_build is None:
        return item, SupportStageResult(
            ok=False,
            item=item,
            error="approved container build has no executor wired",
            error_class="build_refused",
            detail="the daemon must supply the container build executor for a kind: build requirement",
            exec_status="build_refused",
        )
    if workspace is None:
        return item, SupportStageResult(
            ok=False,
            item=item,
            error="approved container build has no branch checkout",
            error_class="build_refused",
            detail="a build runs from the item's authoring workspace; reassess this item to authoring",
            exec_status="build_refused",
        )
    for gate_id, requirements in pending:
        built: list[dict[str, Any]] = []
        for requirement in requirements:
            try:
                built.append(asset_build(item, requirement, workspace))
            except Exception as exc:  # noqa: BLE001 - one failed build fails the gate closed
                detail = str(getattr(exc, "detail", "") or exc)
                return item, SupportStageResult(
                    ok=False,
                    item=item,
                    error=f"container build failed: {str(exc)[:1800]}",
                    error_class="AssetAcquisitionError",
                    detail=detail[:4000],
                    exec_status="build_failed",
                )
        recorded[gate_id] = built
        db.append_event(
            "item",
            item.id,
            "support.container_build",
            actor=actor,
            payload={"gate_id": gate_id, "builds": built},
        )
    return _persist_container_builds(db, item, recorded, actor), None


def run_support_stage(
    db: FactoryDB,
    cfg: FactoryConfig,
    omp: OmpRunner,
    item: Item,
    *,
    lease_manager: LeaseManager | None = None,
    executor: ArmExecutor | None = None,
    transport: Any | None = None,
    repo_dir: Path,
    receipts_root: Path,
    transcript_dir: Path,
    logs_url: str = "",
    actor: str = "support",
    is_paused: Callable[[], bool] | None = None,
    pause_identity: Callable[[], Mapping[str, Any]] | None = None,
    asset_build: Callable[[Item, dict[str, Any], Any], dict[str, Any]] | None = None,
    asset_probe: Callable[[str, str], Any] | None = None,
) -> SupportStageResult:
    """Run one support stage turn and atomically apply its evidence and transition."""
    del transport  # reserved for future stage-specific transports; the executor owns SSH
    if item.track is not Track.SUPPORT:
        raise SupportStageError(f"support stage called for {item.track.value} item {item.id!r}")

    # The operator's Merge button queues a deterministic merge_pr job; it runs no
    # omp turn and owns its own clone, gates, CI wait and merge (pipeline/merge.py).
    if item.kind is ItemKind.MERGE_PR:
        outcome = run_merge_stage(db, cfg, item, actor=actor)
        return SupportStageResult(
            ok=outcome.ok,
            item=outcome.item,
            deferred=outcome.deferred,
            error=outcome.error,
            error_class=outcome.error_class,
            detail=outcome.detail,
            exec_status=outcome.exec_status,
        )

    # A resolver case item runs the iterating resolver pair instead of a
    # support stage turn.  It carries no stage change: the case record lives in
    # its spec and the daemon sweep owns apply/deploy/verify.
    from autofactory import resolver as resolver_mod

    if resolver_mod.is_case(item):
        return resolver_mod.run_case_turn(
            db,
            cfg,
            omp,
            item,
            repo_dir=repo_dir,
            transcript_dir=transcript_dir,
            actor=actor,
            is_paused=is_paused,
            pause_identity=pause_identity,
        )
    # One read of the linked PR feeds the verifying input and the repair
    # effectiveness guard; the agent and the daemon never probe the same PR
    # twice. An unreadable PR stays absent from the input and fails the guard
    # closed instead of passing on a guess. A batch card probes each member.
    pr_view: dict[str, Any] | None = None
    pr_state: dict[str, Any] | None = None
    repair_batch_context = (
        _repair_batch_context(item, cfg, probe=item.stage is Stage.VERIFYING)
        if is_batch_repair(item)
        else None
    )
    if item.stage is Stage.VERIFYING and repair_batch_context is None:
        pr_number = linked_pr_number(item)
        if pr_number > 0:
            pr_view = probe_pr_state(cfg, pr_number)
            pr_state = pr_input_state(pr_view)

    # A repair card's verifying turn exists only to prove a fix landed on an
    # open PR. Resolve the PR's fate before any turn or boot: a closed or
    # merged PR makes the card moot, and `repair_effectiveness` must never be
    # asked about a non-open PR. A batch card is judged member by member.
    fix_spec = item.spec if isinstance(item.spec, dict) else {}
    if (
        item.stage is Stage.VERIFYING
        and isinstance(fix_spec.get("merge_fix"), dict)
        and repair_batch_context is None
    ):
        view = pr_view
        if view is not None:
            superseded = repair_supersession(item, cfg, prober=lambda number: view)
        else:
            superseded = repair_supersession(item, cfg)
        if superseded is not None:
            retired = _retire_superseded_repair(db, item, superseded, actor=actor)
            return SupportStageResult(
                ok=True,
                item=retired,
                error_class="repair_superseded",
                detail=_repair_supersession_detail(superseded),
                exec_status="superseded",
            )

    # Multi-node capacity is reserved automatically at boot time (see
    # ``_run_support_boot``); idle nodes never wait on an owner approval.
    scheduler = cfg.app.scheduler
    max_episode_cost = float(getattr(scheduler, "support_max_episode_cost_usd", 10.0))
    episode_runs = _episode_runs(db, item, _episode_boundary_ts(db, item))
    spent = sum(float(run.cost_usd) for run in episode_runs)
    if spent > max_episode_cost:
        if _delegation_state(item):
            gate = _escalate_delegation(
                db,
                item,
                kind="capability",
                question=(
                    f"Support episode cost spent for {item.title}: {len(episode_runs)} turns, "
                    f"${spent:.2f} of ${max_episode_cost:.2f}. Decide whether to approve, "
                    "retry or retire."
                ),
                options=["approve", "retry", "retire"],
                reason=f"cost={spent:.2f} of ${max_episode_cost:.2f}"[:300],
                actor=actor,
            )
            if gate is not None:
                retired = _retire_delegated(
                    db, item, actor=actor, reason="delegated support bounds exhausted"[:300]
                )
                return SupportStageResult(ok=True, item=retired, gate=gate)
        gate = _loop_gate(
            db, item, runs=episode_runs, actor=actor, limit_usd=max_episode_cost
        )
        return SupportStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)

    run_id = db.new_run_id()
    try:
        cwd, workspace = _workspace_for(item, cfg, repo_dir, run_id)
    except (SupportStageError, WorkspaceError) as exc:
        return SupportStageResult(
            ok=False,
            item=item,
            error="support workspace unavailable",
            error_class="workspace_error",
            detail=str(exc)[:2000],
            exec_status="workspace_error",
        )
    if workspace is not None and item.stage is Stage.AUTHORING:
        # Record the clone before the turn runs: a crash, restart or free retry
        # must resume the uncommitted edit instead of cloning a fresh tree.
        spec = dict(item.spec) if isinstance(item.spec, dict) else {}
        support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
        if support.get("workspace_path") != str(workspace.path):
            spec["support"] = {**support, "workspace_path": str(workspace.path)}
            item = db.update_item(item.id, spec=spec, actor=actor)

    # An approved build executes before the turn: the deterministic mechanism owns
    # the node lease, digest, visibility gate and recipe pin; the agent never builds.
    item, build_failure = _materialize_approved_builds(
        db,
        item,
        asset_build=asset_build,
        workspace=workspace if workspace is not None else None,
        actor=actor,
    )
    if build_failure is not None:
        return build_failure

    boot_outcome: _BootOutcome | None = None
    if item.stage is Stage.VERIFYING and isinstance(_support_state(item).get("verification_boot"), dict):
        if lease_manager is None or executor is None:
            return SupportStageResult(
                ok=False,
                item=item,
                error="support boot requested without a lease manager/executor",
                error_class="boot_refused",
                detail="the verifying stage needs lease_manager and executor to boot",
                exec_status="boot_refused",
            )
        boot_outcome = _run_support_boot(
            db,
            cfg,
            item,
            lease_manager=lease_manager,
            executor=executor,
            repo_dir=repo_dir,
            receipts_root=receipts_root,
            logs_url=logs_url,
            actor=actor,
            asset_probe=asset_probe,
        )
        if boot_outcome.run_id and not db.stage_run_is_current(item.id, boot_outcome.run_id):
            # The item moved on while the support boot ran: its result belongs to
            # the old pass and must not requeue or gate the new run.
            return SupportStageResult(
                ok=True,
                item=db.get_item(item.id) or item,
                error_class="superseded_turn",
                detail="support boot superseded by a newer dispatch",
                exec_status="superseded",
            )
        if boot_outcome.status == "waiting_asset":
            return SupportStageResult(
                ok=True,
                item=db.get_item(item.id) or item,
                gate=boot_outcome.gate,
                receipt=boot_outcome.receipt,
                error="waiting_asset" if boot_outcome.gate is None else "asset_rejected",
                detail=boot_outcome.detail,
                exec_status=(
                    "waiting_asset" if boot_outcome.gate is None else "asset_rejected"
                ),
            )
        if boot_outcome.status == "deferred":
            return SupportStageResult(
                ok=True,
                item=db.get_item(item.id) or item,
                deferred=True,
                detail=boot_outcome.detail,
            )
        if boot_outcome.status == "failed":
            if boot_outcome.missing_asset:
                # A missing checkpoint is a deterministic asset miss, not an
                # environment blip: returning to authoring lets the turn fix the
                # pin or declare the download instead of requeueing the same boot
                # forever, and drops the stale boot request for the next pass.
                # A pair boot may have persisted leg progress, bumping the row's
                # version after this dispatch's snapshot was read.
                current = db.get_item(item.id) or item
                spec = _support_spec(
                    current,
                    {},
                    remove=("verification_boot", "verification_boot_progress"),
                )
                requeued = db.transition_item(
                    current.id,
                    to_stage=Stage.AUTHORING,
                    to_status=ItemStatus.QUEUED,
                    expected_stage=current.stage,
                    expected_status=current.status,
                    expected_version=current.version,
                    updates={
                        "retry_count": 0,
                        "last_error_sig": "",
                        "next_retry_at": 0.0,
                        "spec": spec,
                    },
                    actor=actor,
                    reason=(
                        "support boot preflight cache_unhealthy: checkpoint absent "
                        "from the BeeGFS hub"
                    ),
                )
                return SupportStageResult(
                    ok=True,
                    item=requeued,
                    receipt=boot_outcome.receipt,
                    error="cache_unhealthy",
                    detail=boot_outcome.detail,
                    exec_status=boot_outcome.exec_status,
                )
            return SupportStageResult(
                ok=False,
                item=db.get_item(item.id) or item,
                gate=boot_outcome.gate,
                receipt=boot_outcome.receipt,
                error=boot_outcome.error,
                error_class=boot_outcome.error_class,
                detail=boot_outcome.detail,
                exec_status=boot_outcome.exec_status,
            )

    transcript = omp.transcript_path(item.stage.value, run_id, transcript_dir)
    run = db.create_stage_run(
        item_id=item.id,
        stage=item.stage,
        attempt=item.retry_count + 1,
        runner_kind=RunnerKind.OMP,
        run_id=run_id,
        log_path=str(transcript),
        actor=actor,
    )
    delegation = _delegation_state(item)
    factory_api_url = _factory_api_url(cfg)
    history = support_context.build_support_history(db, item, exclude_run_id=run.id)
    context_runs = [str(entry["run_id"]) for entry in history["runs"] if "run_id" in entry]
    item = _record_context_runs(db, item, context_runs, actor=actor)
    context = {
        "item": item.to_dict(),
        "support": _support_state(item),
        "resolved_gates": _resolved_gates(db, item),
        "workspace": str(cwd),
        "boot_evidence": boot_outcome.evidence if boot_outcome is not None else None,
        "factory": {"api_url": factory_api_url},
        "rules": "Return only the JSON object for this support stage.",
        "support_history": history,
        "episode": {
            "runs": len(episode_runs),
            "spent_usd": round(spent, 2),
            "max_usd": max_episode_cost,
        },
    }
    if repair_batch_context is not None:
        context["repair_batch"] = repair_batch_context
    if pr_state is not None:
        context["pr"] = pr_state
    if delegation:
        tier = _delegation_tier(item)
        _annotate_source(
            db,
            item,
            {
                "tier": tier,
                "state": "active",
                "stage": item.stage.value,
                "text": f"agent started the {item.stage.value} turn",
            },
            actor=actor,
        )
        source = _source_gate(db, item)
        context["delegation"] = {
            **delegation,
            "tier": tier,
            "instruction": str(delegation.get("instruction") or ""),
            "gate": (
                {
                    "id": source.id,
                    "gate_type": source.gate_type.value,
                    "summary": source.summary,
                    "question": str(source.details.get("question") or ""),
                    "options": list(
                        source.details.get("agent_options")
                        or source.details.get("options")
                        or []
                    ),
                }
                if source is not None
                else None
            ),
            "origin": _origin_context(db, item, source),
        }

    attempts: list[dict[str, Any]] = []
    interruptions: list[dict[str, Any]] = []
    cost_usd = 0.0
    tokens_in = 0
    tokens_out = 0
    model = ""
    provider = ""
    payload: dict[str, Any] = {}
    result: SupportStageResult | None = None
    log_path = str(transcript)
    turn = 0

    def superseded() -> SupportStageResult:
        """Finish this run as superseded; its payload must not touch the item."""
        db.finish_stage_run(
            run.id,
            status="interrupted",
            cost_usd=cost_usd,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            output={
                "payload": payload,
                "attempts": attempts,
                "interruptions": interruptions,
                "turns": turn,
            },
            log_path=log_path,
            error_class="superseded_turn",
            error_detail=(
                f"item moved to run {db.latest_stage_run_id(item.id)} while this turn ran"
            )[:2000],
            actor=actor,
        )
        return SupportStageResult(
            ok=True,
            item=db.get_item(item.id) or item,
            error_class="superseded_turn",
            detail="stage run superseded by a newer dispatch; payload discarded",
            exec_status="superseded",
        )

    def defer_repair(wait_detail: str) -> SupportStageResult:
        """Queue a verifying item whose repair head is only awaiting CI."""
        current = db.get_item(item.id) or item
        db.note_deferral(
            current.id,
            current.stage.value,
            wait_detail[:280],
            db.active_blocker_nodes(),
        )
        try:
            updated = db.transition_item(
                current.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                expected_version=current.version,
                updates={"next_retry_at": time.time() + REPAIR_CHECK_WAIT_S},
                actor=actor,
                reason=f"deferred: {wait_detail}"[:300],
            )
        except (ConflictError, InvalidTransitionError):
            updated = db.get_item(current.id) or current
        db.finish_stage_run(
            run.id,
            status="deferred",
            cost_usd=cost_usd,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
            provider=provider,
            output={
                "payload": payload,
                "attempts": attempts,
                "interruptions": interruptions,
                "turns": turn,
                "context_runs": context_runs,
                "deferred_reason": wait_detail,
            },
            log_path=log_path,
            error_class="repair_checks_pending",
            error_detail=wait_detail[:2000],
            actor=actor,
        )
        return SupportStageResult(
            ok=True,
            item=updated,
            deferred=True,
            error=wait_detail[:280],
            error_class="repair_checks_pending",
            detail=wait_detail[:2000],
            exec_status="deferred",
        )

    while len(attempts) < SUPPORT_TURN_ATTEMPTS:
        if len(interruptions) >= SUPPORT_INTERRUPTIONS:
            break
        if not db.stage_run_is_current(item.id, run.id):
            # The item was requeued and re-dispatched while this turn ran.
            return superseded()
        if is_paused is not None and is_paused():
            # The operator paused the scheduler mid-turn: stop before spawning
            # another child, record the run as paused, and requeue the item.
            db.finish_stage_run(
                run.id,
                status="paused",
                cost_usd=cost_usd,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                output={"attempts": attempts, "interruptions": interruptions, "paused": True},
                log_path=log_path,
                error_class="paused",
                error_detail=PAUSE_REQUEUE_REASON,
                actor=actor,
            )
            try:
                requeued = requeue_paused_item(db, item, actor=actor)
            except (ConflictError, InvalidTransitionError):
                # Settle retries the requeue from a paused result instead of failing.
                requeued = db.get_item(item.id) or item
            return SupportStageResult(
                ok=True,
                item=requeued,
                error_class="paused",
                detail=PAUSE_REQUEUE_REASON,
                exec_status="paused",
            )
        turn += 1
        attempt_number = len(attempts) + 1
        if attempt_number > 1 and item.stage is Stage.VERIFYING:
            # A retry can outlive the dispatch-time probe (CI finishes while
            # the previous attempt ran). Refresh the linked PR once per retry
            # so the input and the apply-time guard share the current state.
            if repair_batch_context is not None:
                repair_batch_context = _repair_batch_context(item, cfg, probe=True)
                context["repair_batch"] = repair_batch_context
            else:
                pr_number = linked_pr_number(item)
                pr_state = (
                    pr_input_state(probe_pr_state(cfg, pr_number))
                    if pr_number > 0
                    else None
                )
                if pr_state is None:
                    context.pop("pr", None)
                else:
                    context["pr"] = pr_state
                # Only a verification that is waiting on CI is a deferral; a real
                # turn failure keeps its bounded retry budget.
                if attempts and str(attempts[-1].get("error_class") or "") in (
                    "inconclusive",
                    "repair_ineffective",
                ):
                    deferred = _defer_pending_repair(db, item, pr_state, actor=actor)
                    if deferred is not None:
                        result = deferred
                        break
        turn_context = dict(context)
        turn_context["attempt"] = attempt_number
        previous = attempts[-1] if attempts else (interruptions[-1] if interruptions else None)
        if previous is not None:
            turn_context["previous_attempt"] = {
                **previous,
                "instruction": (
                    "This turn repeats automatically. Correct exactly this failure "
                    "and return a payload this stage can apply; do not repeat it."
                ),
            }
        attempt_run_id = run_id if turn == 1 else f"{run_id}-r{turn}"
        omp_res = omp.run_stage(
            item.stage.value,
            context_block=json.dumps(turn_context, indent=2, sort_keys=True),
            cwd=cwd,
            transcript_dir=transcript_dir,
            run_id=attempt_run_id,
            prompt_vars={"factory.api_url": factory_api_url},
            item_id=item.id,
            on_output=stage_run_progress(db, run),
            max_prompt_chars=SUPPORT_PROMPT_BUDGET_CHARS,
        )
        cost_usd += float(omp_res.cost_usd)
        tokens_in += int(omp_res.tokens_in)
        tokens_out += int(omp_res.tokens_out)
        model = model or str(getattr(omp_res, "model", "") or "")
        provider = provider or str(getattr(omp_res, "provider", "") or "")
        log_path = omp_res.transcript_path or log_path
        if getattr(omp_res, "truncations", ()):
            _record_payload_truncation(
                db, item, run.id, list(omp_res.truncations), actor=actor
            )
        if not omp_res.ok:
            failure = {
                "attempt": attempt_number,
                "turn": turn,
                "runner": "omp",
                "error_class": omp_res.error_class or "omp_error",
                "error": (omp_res.error_detail or "omp stage failed")[:2000],
                "detail": (omp_res.error_detail or "")[:4000],
                "output": (omp_res.raw_text or "")[:4000],
                "exit_code": getattr(omp_res, "returncode", None),
                "log_path": str(omp_res.transcript_path or ""),
            }
            cause = escalation_evidence.interruption_cause(
                failure["error_class"], getattr(omp_res, "returncode", None), failure["detail"]
            )
            if cause:
                # Force majeure (a daemon reload/shutdown, host OOM, storage
                # outage): free retry, no attempt budget, never a tier-3 card.
                entry = escalation_evidence.interruption_entry(failure, turn=turn)
                interruptions.append(entry)
                escalation_evidence.record_interruption(
                    db, db.get_item(item.id) or item, entry, actor=actor
                )
                item = db.get_item(item.id) or item
                continue
            attempts.append(failure)
            continue
        payload = omp_res.payload
        item = db.get_item(item.id) or item
        if not db.stage_run_is_current(item.id, run.id):
            # The item was requeued and re-dispatched while this turn ran; the
            # payload belongs to the old run and must never touch the new one.
            return superseded()
        try:
            result = _apply_support_payload(
                db,
                cfg,
                item,
                payload,
                workspace,
                boot_outcome.evidence if boot_outcome is not None else None,
                actor=actor,
                run_id=run.id,
                pr_state=pr_state,
            )
        except (SupportStageError, WorkspaceError) as exc:
            attempts.append(
                {
                    "attempt": attempt_number,
                    "runner": "apply",
                    "error_class": "support_stage_error",
                    "error": str(exc)[:2000],
                    "detail": str(exc)[:4000],
                    "output": json.dumps(payload, sort_keys=True)[:4000],
                }
            )
            continue
        if result.ok:
            break
        failure = {
            "attempt": attempt_number,
            "runner": "apply",
            "error_class": result.error_class or "stage_error",
            "error": (result.error or "")[:2000],
            "detail": (result.detail or result.error or "")[:4000],
            "output": json.dumps(payload, sort_keys=True)[:4000],
        }
        if result.findings:
            failure["findings"] = list(result.findings)
        attempts.append(failure)
        result = None

    if result is not None and result.ok:
        if result.deferred:
            return defer_repair(
                str(result.detail or result.error or "repair checks are pending")
            )
        db.finish_stage_run(
            run.id,
            status="succeeded",
            cost_usd=cost_usd,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
            provider=provider,
            output={
                "payload": payload,
                "attempts": attempts,
                "interruptions": interruptions,
                "turns": turn,
                "context_runs": context_runs,
            },
            log_path=log_path,
            actor=actor,
        )
        return result

    failed = attempts[-1] if attempts else {}
    if (
        attempts
        and str(failed.get("error_class") or "") in {"inconclusive", "repair_ineffective"}
    ):
        current = db.get_item(item.id) or item
        if current.stage is Stage.VERIFYING:
            wait_detail = (
                _batch_repair_pending_detail(repair_batch_context, db)
                if repair_batch_context is not None
                else _single_repair_pending_detail(current, pr_state)
            )
            if wait_detail:
                # A push whose CI is still running is a normal wait, not a
                # capability failure: boundedly defer the verifying stage and
                # retry once GitHub can prove the checks green.
                return defer_repair(wait_detail)
    if not attempts and interruptions:
        cause = str(interruptions[-1].get("cause") or "interrupted")
        db.finish_stage_run(
            run.id,
            status="interrupted",
            cost_usd=cost_usd,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
            provider=provider,
            output={
                "attempts": [],
                "interruptions": interruptions,
                "turns": turn,
                "context_runs": context_runs,
            },
            log_path=log_path,
            error_class=cause,
            error_detail=(
                f"interrupted: {cause} ({interruptions[-1].get('key_line') or 'external termination'})"
            )[:2000],
            actor=actor,
        )
        return SupportStageResult(
            ok=True,
            item=db.get_item(item.id) or item,
            error_class="interrupted",
            detail=f"interrupted by {cause}; requeued free with the attempt budget untouched",
            exec_status="interrupted",
        )
    gate = _capability_gate(
        db,
        db.get_item(item.id) or item,
        attempts=attempts,
        actor=actor,
        run_id=run.id,
        cfg=cfg,
    )
    db.finish_stage_run(
        run.id,
        status="failed",
        cost_usd=cost_usd,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        output={
            "attempts": attempts,
            "interruptions": interruptions,
            "turns": turn,
            "context_runs": context_runs,
        },
        log_path=log_path,
        error_class=str(failed.get("error_class") or "capability_failed"),
        error_detail=str(failed.get("detail") or failed.get("error") or "support turn failed")[:2000],
        actor=actor,
    )
    return SupportStageResult(
        ok=gate is not None,
        item=db.get_item(item.id) or item,
        gate=gate,
        error=f"support {item.stage.value} turn failed {len(attempts)} attempts",
        error_class=str(failed.get("error_class") or "capability_failed"),
        detail=str(failed.get("detail") or failed.get("error") or "")[:2000],
        exec_status="capability_failed",
    )


def _record_context_runs(
    db: FactoryDB, item: Item, run_ids: list[str], *, actor: str
) -> Item:
    """Mirror the turns this turn was handed onto the card's support state."""
    item = db.get_item(item.id) or item
    support = _support_state(item)
    if support.get("last_context_runs") == run_ids:
        return item
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    spec["support"] = {**support, "last_context_runs": run_ids}
    try:
        return db.update_item(item.id, spec=spec, actor=actor)
    except Exception:  # noqa: BLE001 - lineage is evidence, never a turn blocker
        return item


def _factory_api_url(cfg: FactoryConfig) -> str:
    """Loopback URL for the factory API, derived from the configured bind."""
    from autofactory.config import ServerConfig

    server = getattr(cfg.app, "server", None)
    host = str(getattr(server, "host", "") or ServerConfig.host)
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    port = getattr(server, "port", None)
    if port is None:
        port = ServerConfig.port
    return f"http://{host}:{int(port)}"


_RECENT_RUNS_LIMIT = 8
_RECENT_RUN_ERROR_CAP = 400
_RECENT_RUN_OUTPUT_CAP = 800
_RECENT_RUNS_CHAR_CAP = 6000


def _clip_run_text(text: str, cap: int) -> tuple[str, bool]:
    if len(text) <= cap:
        return text, False
    return text[: cap - 3] + "...", True


def _recent_runs(
    db: FactoryDB, item_id: str, *, exclude_run_id: str | None
) -> dict[str, Any]:
    """Bounded newest-first stage-run history for the triage turn's input.

    Support turns read ``support_context.build_support_history`` instead;
    ``FactoryDB.list_stage_runs`` is oldest-first, so the reversal happens here,
    once, before the slice.
    """
    runs = [
        run
        for run in reversed(db.list_stage_runs(item_id=item_id))
        if exclude_run_id is None or run.id != exclude_run_id
    ]
    total = len(runs)
    kept: list[dict[str, Any]] = []
    clipped = False
    for run in runs[:_RECENT_RUNS_LIMIT]:
        error_detail, err_clipped = _clip_run_text(
            str(run.error_detail or ""), _RECENT_RUN_ERROR_CAP
        )
        output_excerpt, out_clipped = _clip_run_text(
            json.dumps(run.output, sort_keys=True), _RECENT_RUN_OUTPUT_CAP
        )
        clipped = clipped or err_clipped or out_clipped
        kept.append(
            {
                "id": run.id,
                "stage": run.stage.value,
                "attempt": run.attempt,
                "status": run.status,
                "error_class": run.error_class,
                "error_detail": error_detail,
                "output_excerpt": output_excerpt,
                "started_at": run.started_at,
            }
        )
    truncated = clipped or len(kept) < total
    block: dict[str, Any] = {
        "count": len(kept),
        "total": total,
        "truncated": truncated,
        "runs": kept,
    }
    while kept and len(json.dumps(block)) > _RECENT_RUNS_CHAR_CAP:
        kept.pop()
        block["count"] = len(kept)
        block["truncated"] = True
    return block

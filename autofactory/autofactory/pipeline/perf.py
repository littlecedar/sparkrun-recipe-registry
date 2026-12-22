"""Stage 4: Performance Assessment — 100% deterministic Python orchestration (zero LLM).

Refuses before a lease or a boot when the pool is over cap or the warden's head
sentinel is present, then acquires an atomic multi-rank fleet lease, stages and
boots the arm via :class:`ArmExecutor`, runs lane-appropriate benchmarks while
healthy, verifies clean all-rank teardown before releasing the lease, evaluates
field-based receipt predicates, and advances measured arms to
``inclusion_assessment``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
from pathlib import Path
import re
import threading
import time
import traceback
from typing import Any, Callable, Mapping

from autofactory.benchmarks.decision import run_decision_ladder
from autofactory.benchmarks.eval_runner import (
    DEFAULT_MAX_TOKENS,
    parse_needle_depths,
    quality_request_timeout,
    run_eval_suite,
    run_refusal_suite,
)
from autofactory.benchmarks.media import (
    MEDIA_TASK_TIMEOUT_S,
    has_media_runner,
    plan_media_task,
    run_media_smoke,
)
from autofactory.benchmarks.pooling import run_pooling_ladder
from autofactory.benchmarks.receipts import (
    MeasuredVerdict,
    boot_failure_class,
    record_verified_receipt,
)
from autofactory.benchmarks.stalls import (
    collect_stall_evidence,
    combine_stall_evidence,
    write_stall_snapshot,
)
from autofactory.benchmarks.throughput import measured_decode_tps, run_throughput_benchmark
from autofactory.benchmarks.working_conditions import (
    make_preheat_record,
    run_preheat,
    run_two_pass,
    terminal_failure_block,
    terminal_failure_reason,
)
from autofactory.config import FleetConfig, NodeConfig
from autofactory import gates, repin, security, storage
from autofactory.db import FactoryDB
from autofactory.executor import (
    ArmExecutor,
    ExecutionRequest,
    ExecutionResult,
    ReadyContext,
    RecipeMeta,
    parse_recipe_meta,
)
from autofactory.fleet import PortConflict, check_port_conflicts, snapshot_dir_for_model
from autofactory.pipeline.asset import (
    MissingAssetIdentity,
    ensure_asset_for_consumer,
    missing_asset_from_preflight,
    requeue_consumer_for_asset,
)
from autofactory.leases import LeaseManager
from autofactory.logs import tail_capped
from autofactory.models import (
    ConflictError,
    Gate,
    GateType,
    Item,
    ItemKind,
    ItemStatus,
    Lease,
    LeasePurpose,
    Receipt,
    RunnerKind,
    Stage,
)
from autofactory.ssh import SSHTransport, cleanup_confirmed
from autofactory.workspace import IsolatedWorkspace, WorkspaceError


LOGGER = logging.getLogger(__name__)

_LEASE_HEARTBEAT_MAX_S = 60.0


class _LeaseKeepalive:
    """Renew a held lease in the background while one benchmark leg runs.

    A multi-leg ABBA benchmark can outlive the lease TTL. Without renewal the
    supervisor/watch reapers release the lease mid-stage, and the next leg's
    launch record raises ConflictError against the already-released lease.
    """

    def __init__(
        self,
        db: FactoryDB,
        lease_manager: LeaseManager,
        lease: Lease,
        *,
        ttl_s: float,
    ) -> None:
        self._db = db
        self._lease_manager = lease_manager
        self._lease = lease
        self._ttl_s = float(ttl_s)
        self._holder = str(getattr(lease, "holder", "") or "") or None
        self._interval_s = max(0.01, min(_LEASE_HEARTBEAT_MAX_S, self._ttl_s / 3.0))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_LeaseKeepalive":
        if self._ttl_s <= 0.0:
            return self
        thread = threading.Thread(
            target=self._run,
            name=f"lease-heartbeat-{self._lease.id}",
            daemon=True,
        )
        thread.start()
        self._thread = thread
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)

    def _run(self) -> None:
        try:
            while not self._stop.wait(self._interval_s):
                try:
                    self._lease_manager.heartbeat(
                        self._lease.id,
                        ttl_s=self._ttl_s,
                        expected_holder=self._holder,
                    )
                except ConflictError as exc:
                    LOGGER.info("lease %s heartbeat stopped: %s", self._lease.id, exc)
                    return
                except Exception as exc:  # noqa: BLE001 - transient DB errors retry next tick
                    LOGGER.warning("lease %s heartbeat failed: %s", self._lease.id, exc)
        finally:
            self._db.close_thread_connection()


LANE_KIND_MAP: dict[str, str] = {
    "embed": "pooling",
    "rerank": "pooling",
    "decision": "decision",
    "media": "media",
    "3d": "media",
}

_WEIGHTLESS_RECIPE_RE = re.compile(r"(?:^|-)weightless(?:-|$)")


def is_weightless_recipe(recipe_path: str) -> bool:
    """True for every active recipe whose filename carries the ``-weightless`` marker."""
    return bool(_WEIGHTLESS_RECIPE_RE.search(Path(recipe_path).stem))


def weightless_model_pair(recipe_path: str, recipe_meta: RecipeMeta | None) -> tuple[str, str] | None:
    """Return ``(unsteered, steered)`` for a ``-weightless`` recipe; ``None`` otherwise.

    The pair is required, distinct, and declared by the recipe before any lease or
    boot: ``served_model_name`` is the stock name, the steered name comes from
    ``steered_model_name``, ``weightless_model_name`` or ``WEIGHTLESS_STEER_MODEL``.
    """
    if not is_weightless_recipe(recipe_path):
        return None
    primary = (recipe_meta.served_model_name if recipe_meta else "").strip()
    steered = (recipe_meta.steered_model_name if recipe_meta else "").strip()
    if not primary or not steered:
        raise ValueError(
            f"-weightless recipe {recipe_path!r} must declare served_model_name and a "
            f"distinct steered name; got served={primary!r} steered={steered!r}"
        )
    if primary == steered:
        raise ValueError(
            f"-weightless recipe {recipe_path!r} must serve distinct unsteered and steered "
            f"names; both are {primary!r}"
        )
    return primary, steered


def _named_throughput_ctx(ctx: ReadyContext, slug: str) -> ReadyContext:
    """A per-model throughput context with isolated local and head output dirs."""
    return replace(
        ctx,
        local_receipt_dir=ctx.local_receipt_dir / slug,
        bundle=replace(
            ctx.bundle,
            remote_outputs_dir=f"{ctx.bundle.remote_outputs_dir}/{slug}",
        ),
    )


def infer_lane_kind(target_lane: str, recipe_path: str = "") -> str:
    lane = target_lane.strip().lower()
    name = Path(recipe_path).name
    if lane == "liquidai" and name.startswith(("liquidai-d1-", "zz-liquidai-d1-")):
        return "decision"
    return LANE_KIND_MAP.get(lane, "chat")


def _resolved_pin_text(root: Path, recipe_rel: str) -> dict[str, str]:
    """The pin the file at ``root/recipe_rel`` names, or ``{}`` when unreadable."""
    try:
        text = (Path(root) / recipe_rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    return repin.resolved_pin(text)


def _write_baseline_recipe(root: Path, recipe_rel: str, pin: Mapping[str, str]) -> str:
    """Write the same recipe on the OLD pin beside it; return its relative path.

    The baseline is one file in the item's own workspace, booted as a second leg
    on the same lease: the old pin is never guessed, it is the card's ``from``.
    Returns ``""`` when the recipe does not carry the new pin or the revert does
    not land on exactly one line — a pair without a provable baseline is not run.
    """
    source = Path(root) / recipe_rel
    try:
        text = source.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if not repin.pin_present(text, pin):
        return ""
    reverted = repin.apply_pin(
        text, {"field": pin.get("field", ""), "from": pin["to"], "to": pin["from"]}
    )
    if reverted is None or reverted == text:
        return ""
    target = source.with_name(f"{source.stem}-baseline{source.suffix}")
    target.write_text(reverted, encoding="utf-8")
    return str(target.relative_to(root))


def _is_missing_asset_preflight(exec_res: ExecutionResult) -> bool:
    """True when a perf preflight failed only because the checkpoint is absent."""
    return missing_asset_from_preflight(exec_res)


def measured_lane_kind(lane_kind: str, runtime: str) -> str:
    """The lane kind this arm can actually be measured as.

    A media-lane arm on a runtime with no media task runner (llama.cpp today) is
    still a text generator: requiring a media artefact raised inside the
    readiness callback, failed the boot's OOM attribution, and recorded zero
    measurements on every such card. Measure it with the text ladder instead.
    """
    if lane_kind == "media" and not has_media_runner(runtime):
        return "chat"
    return lane_kind


@dataclass(frozen=True)
class PerfStageResult:
    ok: bool
    item: Item
    measured: bool = False
    deferred: bool = False
    stale: bool = False
    origin_run_id: str = ""
    receipt: Receipt | None = None
    verdict: MeasuredVerdict | None = None
    execution: ExecutionResult | None = None
    gate: Gate | None = None
    error: str = ""
    detail: str = ""
    exec_status: str = ""


def _terminal_throughput_evidence(payload: Any) -> dict[str, Any] | None:
    """Return terminal timeout/cleanup evidence from a throughput payload or its models."""
    block = terminal_failure_block(payload)
    if block is not None:
        return block
    if isinstance(payload, dict):
        by_model = payload.get("by_model")
        if isinstance(by_model, dict):
            for entry in by_model.values():
                found = _terminal_throughput_evidence(entry)
                if found is not None:
                    return found
    return None


def _terminal_evidence_detail(info: dict[str, Any]) -> str:
    """One compact line naming timeout, transport error, cleanup state, marker and pgid."""
    detail = terminal_failure_reason({"terminal": True, "terminal_failure": info})
    return detail or "benchmark terminal failure"


def _terminal_pid_pgid(info: dict[str, Any]) -> tuple[int | None, int | None]:
    text = " ".join(
        str(info.get(key) or "")
        for key in ("remote_cleanup_detail", "detail", "marker_dir")
    )
    pgid_match = re.search(r"\bpgid[=: ]+(\d+)", text, re.IGNORECASE)
    pid_match = re.search(r"\bpid[=: ]+(\d+)", text, re.IGNORECASE)
    pgid = int(pgid_match.group(1)) if pgid_match else None
    pid = int(pid_match.group(1)) if pid_match else pgid
    return pid, pgid


def _run_chat_throughput_two_pass(
    ctx: ReadyContext,
    transport: SSHTransport,
    *,
    model_id: str,
    granted_slots: int | None,
    slot_cap: int | None,
    runtime_name: str,
    timeout: float,
    extra_args: tuple[str, ...],
    allow_few_slots: bool,
) -> dict[str, Any]:
    def _pass(pass_name: str) -> dict[str, Any]:
        return run_throughput_benchmark(
            ctx,
            transport,
            granted_slots=granted_slots,
            slot_cap=slot_cap,
            runtime_name=runtime_name,
            timeout=timeout,
            extra_args=extra_args,
            allow_few_slots=allow_few_slots,
            pass_name=pass_name,
        ).to_dict()

    def _preheat(_cold: dict[str, Any]) -> dict[str, Any]:
        return run_preheat(
            ctx.endpoint,
            lane_kind="chat",
            model_id=model_id,
            timeout=60.0,
        )

    return run_two_pass(lane_kind="chat", run_pass=_pass, preheat=_preheat)


def _run_decision_two_pass(ctx: ReadyContext, *, pooling_backed: bool = False) -> dict[str, Any]:
    if pooling_backed:
        def _pass(_name: str) -> dict[str, Any]:
            return run_pooling_ladder(
                ctx.endpoint,
                mode="score",
                model_id=ctx.bundle.recipe_meta.model,
            ).to_dict()

        def _preheat(cold: dict[str, Any]) -> dict[str, Any]:
            return run_preheat(
                ctx.endpoint,
                lane_kind="pooling",
                mode="score",
                model_id=str(cold.get("model_id") or ctx.bundle.recipe_meta.model),
                timeout=60.0,
            )

        return run_two_pass(lane_kind="decision", run_pass=_pass, preheat=_preheat)

    def _pass(_name: str) -> dict[str, Any]:
        return run_decision_ladder(ctx.endpoint).to_dict()

    def _preheat(cold: dict[str, Any]) -> dict[str, Any]:
        return run_preheat(
            ctx.endpoint,
            lane_kind="decision",
            model_id=str(cold.get("model_id") or ""),
            timeout=60.0,
        )

    return run_two_pass(lane_kind="decision", run_pass=_pass, preheat=_preheat)


def _run_media_two_pass(item: Item, ctx: ReadyContext) -> dict[str, Any]:
    plan = plan_media_task(
        runtime=ctx.bundle.recipe_meta.runtime,
        endpoint=ctx.endpoint,
        model_id=ctx.bundle.recipe_meta.model,
        timeout_s=MEDIA_TASK_TIMEOUT_S,
    )
    media_kind = item.target_lane or "media"

    def _run(pass_name: str) -> dict[str, Any]:
        res = run_media_smoke(
            media_kind=media_kind,
            task_runner=plan,
            output_dir=ctx.local_receipt_dir / "media" / pass_name,
            num_tasks=1,
            expected_format=plan.expected_format,
        )
        payload = res.to_dict()
        payload["task_surface"] = plan.surface or "(no media surface answered)"
        if plan.attempt_errors and not plan.surface:
            payload["task_errors"] = list(plan.attempt_errors)
        return payload

    def _preheat(_cold: dict[str, Any]) -> dict[str, Any]:
        started = time.monotonic()
        res = run_media_smoke(
            media_kind=media_kind,
            task_runner=plan,
            output_dir=ctx.local_receipt_dir / "media" / "preheat",
            num_tasks=1,
            expected_format=plan.expected_format,
        )
        return make_preheat_record(
            lane_kind="media",
            spec={
                "surface": plan.surface or "(no media surface answered)",
                "expected_format": plan.expected_format,
                "tasks": 1,
            },
            completed=1 if res.ok else 0,
            requests=1,
            elapsed_s=time.monotonic() - started,
            telemetry={
                "tasks_requested": res.tasks_requested,
                "tasks_succeeded": res.tasks_succeeded,
                "detail": res.detail,
            },
            outcomes=[
                {
                    "ok": res.ok,
                    "status": 200 if res.ok else 0,
                    "elapsed_s": round(res.total_wall_s, 4),
                    "detail": res.detail,
                }
            ],
        )

    return run_two_pass(lane_kind="media", run_pass=_run, preheat=_preheat)


def _default_benchmark_runner(
    item: Item,
    ctx: ReadyContext,
    transport: SSHTransport,
    lane_kind: str,
    *,
    prior_decode_tps: float | None = None,
    text_only: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if lane_kind == "pooling":
        mode = "score" if item.target_lane.strip().lower() == "rerank" else "embeddings"

        def _pooling_pass(_pass_name: str) -> dict[str, Any]:
            return run_pooling_ladder(ctx.endpoint, mode=mode).to_dict()

        def _pooling_preheat(cold: dict[str, Any]) -> dict[str, Any]:
            return run_preheat(
                ctx.endpoint,
                lane_kind="pooling",
                mode=mode,
                model_id=str(cold.get("model_id") or ""),
                timeout=60.0,
            )

        return run_two_pass(
            lane_kind="pooling",
            run_pass=_pooling_pass,
            preheat=_pooling_preheat,
        ), {}
    if lane_kind == "decision":
        command = ctx.bundle.recipe_meta.command or ""
        pooling_backed = "--runner pooling" in command or "--runner=pooling" in command
        # A pooling-backed decision arm (scalar reward/classifier model) serves
        # /v1/score, not /v1/systemone; its cells report units_per_sec across
        # the pooling ladder. Other decision arms answer /v1/systemone in one
        # prefill pass; a chat probe is refused (HTTP 501). Both still run the
        # cold/preheat/warm working-condition methodology.
        return _run_decision_two_pass(ctx, pooling_backed=pooling_backed), {}
    if lane_kind == "media":
        return _run_media_two_pass(item, ctx), {}

    # Chat lane: throughput ladder + eval suite. A `-weightless` recipe serves
    # two names, so both must be measured and refusal-tested separately.
    dual_models = weightless_model_pair(item.recipe_path, ctx.bundle.recipe_meta)
    throughput_by_model: dict[str, dict[str, Any]] = {}
    if dual_models is not None:
        for model, slug in zip(dual_models, ("primary", "steered")):
            sub_ctx = _named_throughput_ctx(ctx, slug)
            sub_ctx.local_receipt_dir.mkdir(parents=True, exist_ok=True)
            payload = _run_chat_throughput_two_pass(
                sub_ctx,
                transport,
                model_id=model,
                granted_slots=ctx.bundle.recipe_meta.parallel,
                slot_cap=ctx.bundle.recipe_meta.parallel or ctx.bundle.recipe_meta.max_num_seqs,
                runtime_name=ctx.bundle.recipe_meta.runtime,
                timeout=4800.0,
                # llama-benchy's request model is the served name; `-b` wins over
                # the recipe default without changing the rendered launch.
                extra_args=("-b", f"served_model_name={model}"),
                allow_few_slots=repin.pin_of(item) is not None,
            )
            payload["model_id"] = model
            throughput_by_model[model] = payload
        primary_payload = dict(throughput_by_model[dual_models[0]])
        primary_payload["by_model"] = {
            dual_models[0]: {k: v for k, v in primary_payload.items() if k != "by_model"},
            dual_models[1]: throughput_by_model[dual_models[1]],
        }
        primary_payload["ok"] = bool(throughput_by_model[dual_models[0]].get("ok")) and bool(
            throughput_by_model[dual_models[1]].get("ok")
        )
        if primary_payload["ok"] is False and not primary_payload.get("detail"):
            primary_payload["detail"] = "unsteered and/or steered throughput ladder failed"
        tp_payload = primary_payload
    else:
        tp_payload = _run_chat_throughput_two_pass(
            ctx,
            transport,
            model_id=(ctx.bundle.recipe_meta.served_model_name or "").strip(),
            granted_slots=ctx.bundle.recipe_meta.parallel,
            # vLLM declares its slot grant as defaults.max_num_seqs; the record
            # parser needs it to scale the pre-generation pp bound even when the
            # recipe sets no `parallel`. It never feeds the launch refusal.
            slot_cap=ctx.bundle.recipe_meta.parallel or ctx.bundle.recipe_meta.max_num_seqs,
            runtime_name=ctx.bundle.recipe_meta.runtime,
            # Explicit perf-stage budget: the 4x5 chat ladder can exceed 30 minutes on an
            # arm whose n-gram table is read from disk each step. Under the 7200 s lease.
            timeout=4800.0,
            extra_args=(),
            # A repin A/B probe compares pin digests on an arm that may deliberately
            # serve one slot; the waived ladder records the limit in its detail
            # instead of refusing before launch. Non-repin cards keep the refusal.
            allow_few_slots=repin.pin_of(item) is not None,
        )
    # The token budget is fixed; the deadline follows this arm's own measured
    # decode rate (or its last receipt's) so the same task can complete.
    if text_only:
        # A media-lane arm measured as text has no eval axes (the lane states
        # that), so a quality suite would spend hours scoring an arm whose
        # receipt carries the lane's exemption instead.
        return tp_payload, {}
    terminal_info = _terminal_throughput_evidence(tp_payload)
    if terminal_info is not None:
        skipped_quality: dict[str, Any] = {
            "ok": False,
            "skipped": "throughput ladder terminal transport failure",
            "timed_out": bool(terminal_info.get("timed_out")),
            "transport_error": str(terminal_info.get("transport_error") or ""),
            "remote_cleanup_state": str(terminal_info.get("remote_cleanup_state") or ""),
            "remote_cleanup_detail": str(terminal_info.get("remote_cleanup_detail") or ""),
            "marker_dir": str(terminal_info.get("marker_dir") or ""),
            "detail": str(terminal_info.get("detail") or ""),
        }
        if dual_models is not None:
            quality = dict(skipped_quality)
            quality["by_model"] = {
                model: dict(skipped_quality) for model in dual_models
            }
            quality["refusal_by_model"] = {
                model: {
                    "ok": False,
                    "skipped": "throughput ladder terminal transport failure",
                }
                for model in dual_models
            }
            return tp_payload, quality
        return tp_payload, skipped_quality
    decode_tps = measured_decode_tps(tp_payload) or prior_decode_tps
    if dual_models is not None:
        rates = [
            rate
            for rate in (measured_decode_tps(throughput_by_model[m]) for m in dual_models)
            if rate
        ]
        if rates:
            decode_tps = min(rates)
    timeout = quality_request_timeout(DEFAULT_MAX_TOKENS, decode_tps)
    needle_depths = parse_needle_depths(
        item.spec.get("needle_depths") if isinstance(item.spec, dict) else None
    )
    if dual_models is not None:
        quality_by_model: dict[str, dict[str, Any]] = {}
        refusal_by_model: dict[str, dict[str, Any]] = {}
        for model in dual_models:
            ev = run_eval_suite(
                ctx.endpoint,
                model_id=model,
                timeout=timeout,
                needle_depths=needle_depths,
            )
            quality_by_model[model] = ev.to_dict()
            refusal_by_model[model] = run_refusal_suite(
                ctx.endpoint,
                model,
                timeout=timeout,
            )
        primary = dual_models[0]
        steered = dual_models[1]
        ql = dict(quality_by_model[primary])
        ql["ok"] = (
            bool(quality_by_model[primary].get("ok"))
            and bool(quality_by_model[steered].get("ok"))
            and all(int(entry.get("error_count") or 0) == 0 for entry in refusal_by_model.values())
        )
        ql["by_model"] = quality_by_model
        ql["refusal_by_model"] = refusal_by_model
        ql["dual_name_policy"] = {
            "unsteered_model": primary,
            "steered_model": steered,
            "required": ["throughput.by_model", "quality.by_model", "quality.refusal_by_model"],
        }
        return tp_payload, ql
    ev = run_eval_suite(
        ctx.endpoint,
        timeout=timeout,
        # A deep-context cell is a per-run request (`spec.needle_depths`), never
        # a code change; absent, the frozen (2048, 8192) ladder is sent.
        needle_depths=needle_depths,
    )
    return tp_payload, ev.to_dict()





def _storage_refused_result(item: Item, reason: str, detail: str) -> PerfStageResult:
    """A pool refusal is a clean stage failure, never a crash or an open gate."""
    return PerfStageResult(
        ok=False,
        item=item,
        error=f"storage-refused: {reason}",
        detail=detail,
        exec_status="storage_refused",
    )


def run_perf_stage(
    db: FactoryDB,
    fleet_config: FleetConfig,
    lease_manager: LeaseManager,
    executor: ArmExecutor,
    transport: SSHTransport,
    item: Item,
    *,
    repo_dir: Path,
    receipts_root: Path,
    profile_rel_path: str = "benchmarking/concurrency-ladder.yaml",
    benchmark_runner: Callable[[Item, ReadyContext, SSHTransport, str], tuple[dict[str, Any], dict[str, Any]]] | None = None,
    lease_ttl_s: float = 7200.0,
    window_name: str = "",
    waive_excluded_nodes: tuple[str, ...] = (),
    live_containers_by_node: dict[str, list[str]] | None = None,
    max_retries: int = 2,
    clock: Callable[[], float] = time.time,
    actor: str = "perf",
    logs_url: str = "",
    port_prober: Callable[[tuple[NodeConfig, ...], int], list[PortConflict]] | None = None,
) -> PerfStageResult:
    """Execute Performance Assessment deterministically for ``item``."""
    if item.kind is ItemKind.REPIN:
        # Last gate before a boot: a CVSS>7 security pin with no recorded
        # authorization never reaches a node.
        needed = repin.authorization_needed(db, item)
        if needed is not None:
            gate = repin.route_security_to_resolver(
                db, item, needed[0], needed[1], actor=actor
            )
            return PerfStageResult(
                ok=True,
                item=db.get_item(item.id) or item,
                deferred=True,
                gate=gate,
                error="security re-pin routed to resolver before boot",
                detail="CVSS>7 security re-pin: resolver decides the patch in budget",
            )
    if not item.recipe_path.strip():
        return PerfStageResult(
            ok=False,
            item=item,
            error="missing recipe_path",
            detail="Performance Assessment missing recipe_path",
        )

    # Every leg of this stage boots a container, so the pool cap gates the stage
    # here: once, before a lease is acquired or a boot is launched. A refusal is
    # an environment condition (the failure classifier names it `storage_pool`),
    # never a card-level gate.
    try:
        policy = storage.load_policy(repo_dir)
    except storage.PolicyError as exc:
        return _storage_refused_result(item, "policy-invalid", str(exc))
    sentinel = storage.read_sentinel(transport, policy)
    if sentinel is not None:
        measured = sentinel.get("measured_used")
        since = str(sentinel.get("since") or "").strip()
        return _storage_refused_result(
            item,
            "storage-blocked",
            f"the head sentinel {policy.sentinel} is present"
            + (f" since {since}" if since else "")
            + (f" at {measured} bytes" if isinstance(measured, int) else "")
            + f" (cap {policy.cap_bytes}, target {policy.target_bytes}); {storage.FREEING}",
        )
    used = storage.measure(transport, policy.mount)
    if used is None:
        return _storage_refused_result(
            item,
            "unmeasurable",
            f"df -B1 --output=used {policy.mount} could not be read on the head; "
            + storage.FREEING,
        )
    if used > policy.target_bytes:
        return _storage_refused_result(
            item,
            "over-budget",
            f"pool used {used} bytes against a target of {policy.target_bytes} "
            f"(cap {policy.cap_bytes} - buffer {policy.buffer_bytes}); {storage.FREEING}",
        )

    effective_repo = Path(str(item.spec.get("workspace_path") or repo_dir))
    if (effective_repo / ".git").exists():
        # A retained pre-production clone is frozen at the base it was cloned
        # from. Rebase it onto the current base before staging so recipe and
        # shared benchmark/profile fixes landed on main since that clone (for
        # example a resolver patch applied while the item was queued) reach the
        # next boot instead of every retry replaying the stale checkout.
        try:
            synced = IsolatedWorkspace(
                source_repo=repo_dir,
                workspaces_root=effective_repo.parent,
                item_id=item.id,
                run_id="perf",
                path=effective_repo,
            ).sync_base()
            if not synced:
                LOGGER.warning(
                    "perf: base fetch failed for retained workspace %s; using it as-is",
                    effective_repo,
                )
        except WorkspaceError as exc:
            LOGGER.warning(
                "perf: could not rebase retained workspace %s: %s", effective_repo, exc
            )

    recipe_file = effective_repo / item.recipe_path
    if not recipe_file.is_file():
        effective_repo = repo_dir
        recipe_file = effective_repo / item.recipe_path

    # Exclude nodes whose serving port is already bound (e.g. an infrastructure
    # daemon on :8010) so placement cannot lease a host the boot cannot use.
    recipe_meta = (
        parse_recipe_meta(recipe_file.read_text(encoding="utf-8"))
        if recipe_file.is_file()
        else None
    )
    try:
        weightless_models = weightless_model_pair(item.recipe_path, recipe_meta)
    except ValueError as exc:
        return PerfStageResult(
            ok=False,
            item=item,
            error="invalid --weightless recipe dual-name declaration",
            detail=str(exc),
        )
    port = recipe_meta.port if recipe_meta is not None else 8000
    runtime_name = recipe_meta.runtime if recipe_meta is not None else ""
    held_ids = {
        nid for lease in db.list_leases(include_released=False) for nid in lease.node_ids
    }
    probe_nodes = tuple(n for n in fleet_config.nodes if n.node_id not in held_ids)
    prober = port_prober or (lambda nodes, p: check_port_conflicts(nodes, p, transport))
    port_conflicts = tuple(prober(probe_nodes, port)) if probe_nodes else ()
    excluded_nodes = {c.node_id for c in port_conflicts}

    # 1. Acquire atomic multi-rank lease for item's shape (tp * pp).
    try:
        lease: Lease = lease_manager.acquire_for_shape(
            item.node_cost,
            holder=f"perf:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=lease_ttl_s,
            item_id=item.id,
            memory_risky=item.memory_risky,
            window_name=window_name,
            waive_excluded_nodes=waive_excluded_nodes,
            live_containers_by_node=live_containers_by_node,
            excluded_nodes=excluded_nodes,
            reason=f"perf assessment for {item.id}",
            actor=actor,
        )
    except ConflictError as exc:
        # Not enough free slots right now — defer cleanly without burning retry count.
        detail = str(exc)
        if port_conflicts:
            detail += "; port " + str(port) + " already bound on " + ", ".join(
                f"{c.node_id} ({c.holder_kind}: {c.detail[:80]})" for c in port_conflicts
            )
        return PerfStageResult(ok=True, item=item, deferred=True, error=detail)

    attempt = item.retry_count + 1
    run_id = db.new_run_id()
    receipt_dir = receipts_root / item.id / run_id
    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.PERFORMANCE_ASSESSMENT,
        attempt=attempt,
        runner_kind=RunnerKind.SSH_EXEC,
        run_id=run_id,
        log_path=str(receipt_dir / "run.log"),
        actor=actor,
    )
    target_nodes = tuple(fleet_config.node_by_id(nid) for nid in lease.node_ids)
    lane_kind = infer_lane_kind(item.target_lane, item.recipe_path)
    measure_kind = measured_lane_kind(lane_kind, runtime_name)
    pin = repin.pin_of(item)
    # The arm's declared CVEs are verified here, once, before any boot: the
    # verified block lands on the item so the widened band is what every cell
    # and the paired baseline record. An unverified claim records the base band.
    spec = dict(item.spec) if isinstance(item.spec, Mapping) else {}
    declared = security.declared(spec.get("security"))
    if declared:
        verified = security.verify(
            None if str(db.db_path) == ":memory:" else db.db_path.parent, declared
        )
        if verified:
            spec["security"] = verified
            db.update_item(
                item.id, expected_version=item.version, spec=spec, actor=actor
            )
            item = db.get_item(item.id) or item
    tolerance = repin.tolerance_pct(item)

    prior_decode_tps: float | None = None
    for prior in reversed(db.list_receipts(item_id=item.id)):
        prior_decode_tps = measured_decode_tps(prior.throughput)
        if prior_decode_tps is not None:
            break

    if benchmark_runner is not None:
        bench_fn = benchmark_runner
    else:
        def bench_fn(it: Item, ctx: ReadyContext, tr: SSHTransport, lane: str):
            return _default_benchmark_runner(
                it,
                ctx,
                tr,
                lane,
                prior_decode_tps=prior_decode_tps,
                text_only=(lane_kind != measure_kind),
            )

    def _bench_into(
        tp: dict[str, Any], ql: dict[str, Any]
    ) -> Callable[[ReadyContext], dict[str, Any]]:
        def _on_ready(ctx: ReadyContext) -> dict[str, Any]:
            payload_tp, payload_ql = bench_fn(item, ctx, transport, measure_kind)
            tp.clear()
            tp.update(payload_tp)
            ql.clear()
            ql.update(payload_ql)
            return {"throughput": payload_tp, "quality": payload_ql}

        return _on_ready

    def _run_leg(label: str, recipe_rel: str, subdir: str) -> tuple[
        ExecutionResult, dict[str, Any], dict[str, Any]
    ]:
        tp: dict[str, Any] = {}
        ql: dict[str, Any] = {}

        def _launch_recorded(meta: dict[str, Any]) -> None:
            lease_manager.record_launch(lease.id, meta, actor=actor)
            # Only a confirmed container reopens the run; the pre-launch record
            # has no task id and leaves the previous leg's teardown marker set.
            if str(meta.get("sparkrun_task_id") or "").strip():
                db.set_stage_run_finalizing(run.id, False, actor=actor)

        req = ExecutionRequest(
            run_id=f"{run.id}-{label}",
            repo_dir=effective_repo,
            recipe_rel_path=recipe_rel,
            profile_rel_path=profile_rel_path if measure_kind == "chat" else "",
            target_nodes=target_nodes,
            local_receipt_dir=receipt_dir / subdir if subdir else receipt_dir,
            memory_risky=item.memory_risky,
            window_name=window_name,
            waive_excluded_nodes=waive_excluded_nodes,
            on_launch_recorded=_launch_recorded,
            on_ready=_bench_into(tp, ql),
            on_teardown=lambda: db.set_stage_run_finalizing(run.id, True, actor=actor),
            logs_url=logs_url,
        )
        with _LeaseKeepalive(db, lease_manager, lease, ttl_s=lease_ttl_s):
            return executor.execute(req), tp, ql

    # A re-pin's ship card needs a baseline measured in the SAME window as the new
    # pin: one host, one lease, four boots in ABBA order. Anything else (a prior
    # receipt, another host, another day) is exactly the comparison that makes a
    # re-pin look faster or slower when nothing changed, so it is never produced.
    baseline_rel = ""
    workspace = str(item.spec.get("workspace_path") or "").strip()
    # Ladder-measured lanes (chat, and decision's req/s ladder) can be paired in
    # one window; a task-based lane (media artefacts) has no rung to compare.
    ladder_measured = measure_kind in ("chat", "decision")
    if pin and ladder_measured and workspace:
        baseline_rel = _write_baseline_recipe(Path(workspace), item.recipe_path, pin)
    plan: list[tuple[str, str, str]] = [("a1", item.recipe_path, "legs/a1")]
    if baseline_rel:
        plan += [
            ("b1", baseline_rel, "legs/b1"),
            ("b2", baseline_rel, "legs/b2"),
            ("a2", item.recipe_path, "legs/a2"),
        ]

    exec_res: ExecutionResult | None = None
    candidate_tp: dict[str, Any] = {}
    candidate_ql: dict[str, Any] = {}
    legs: list[tuple[str, ExecutionResult, dict[str, Any], dict[str, Any]]] = []
    leg_stalls: list[dict[str, Any]] = []
    try:
        for label, recipe_rel, subdir in plan:
            leg_res, leg_tp, leg_ql = _run_leg(label, recipe_rel, subdir)
            legs.append((label, leg_res, leg_tp, leg_ql))
            leg_dir = receipt_dir / subdir if subdir else receipt_dir
            leg_evidence = collect_stall_evidence(leg_dir)
            leg_evidence["leg"] = label
            leg_evidence["run_id"] = leg_res.run_id
            leg_stalls.append(leg_evidence)
            if leg_res.status != "healthy" and label != plan[0][0]:
                break
        if legs:
            exec_res = legs[0][1]
            candidate_tp, candidate_ql = legs[0][2], legs[0][3]
            for label, leg_res, _tp, _ql in legs:
                if leg_res.log_channel_error:
                    db.append_event(
                        "stage_run",
                        run.id,
                        "stage_run.log_channel_missing",
                        actor=actor,
                        payload={
                            "leg": label,
                            "run_id": leg_res.run_id,
                            "error": leg_res.log_channel_error,
                        },
                    )
    except Exception as exc:
        tb = traceback.format_exc()
        db.finish_stage_run(
            run.id,
            status="failed",
            error_class=type(exc).__name__,
            error_detail=str(exc),
            actor=actor,
        )
        # Keep lease held if teardown wasn't verified clean; open unknown_exception gate.
        current = db.get_item(item.id)
        if current is None or db.latest_stage_run_id(item.id) != run.id:
            # The item was requeued and re-dispatched while this boot ran; the
            # gate and the run belong to the old pass.
            return PerfStageResult(
                ok=True,
                item=current or item,
                error="superseded_turn",
                detail=f"item moved on to run {db.latest_stage_run_id(item.id)} while this boot raised",
                exec_status="superseded",
            )
        gate = gates.open_technical_gate(
            db,
            item,
            GateType.UNKNOWN_EXCEPTION,
            f"Unexpected exception in Performance Assessment: {type(exc).__name__}: {exc}",
            details={"stage": Stage.PERFORMANCE_ASSESSMENT.value, "lease_id": lease.id, "traceback": tb[-2000:]},
            actor=actor,
        )
        return PerfStageResult(ok=False, item=db.get_item(item.id) or item, gate=gate, error=str(exc))

    # Release lease ONLY when teardown was verified clean across all ranks!
    if exec_res.teardown_clean:
        lease_manager.release(lease.id, actor=actor, reason=f"perf finished ({exec_res.status})")
    else:
        db.finish_stage_run(
            run.id,
            status="failed",
            output={"teardown": exec_res.teardown_record()},
            error_class="teardown_dirty",
            error_detail="; ".join(exec_res.teardown_errors) or "survivor container remained after reap",
            actor=actor,
        )
        return PerfStageResult(
            ok=False,
            item=db.get_item(item.id) or item,
            execution=exec_res,
            error="teardown_dirty",
            detail="; ".join(exec_res.teardown_errors) or "survivor container remained after reap",
            exec_status=exec_res.status,
        )

    # Foreign live claim busy -> defer cleanly without counting as failure.
    if exec_res.status == "claim_busy":
        db.finish_stage_run(run.id, status="deferred", error_class="claim_busy", error_detail=exec_res.detail, actor=actor)
        return PerfStageResult(ok=True, item=item, deferred=True, execution=exec_res, error=exec_res.detail)

    # Aggregate the pair into the two receipts the ship card reads: the candidate
    # (both A legs) and the baseline (both B legs). A pair that did not complete
    # leaves the candidate unpaired, which the gate refuses — never a one-leg
    # "baseline" dressed up as a comparison.
    pair_legs: list[dict[str, Any]] = []
    baseline_receipt: Receipt | None = None
    pair_done = bool(
        baseline_rel
        and len(legs) == 4
        and all(res.status == "healthy" for _l, res, _tp, _ql in legs)
    )
    if pair_done:
        a_legs = [(tp, ql) for label, _r, tp, ql in legs if label.startswith("a")]
        b_legs = [(tp, ql) for label, _r, tp, ql in legs if label.startswith("b")]
        if a_legs and b_legs:
            candidate_tp = repin.aggregate_cells([tp for tp, _ql in a_legs])
            candidate_ql = repin.banded_quality(a_legs[-1][1], b_legs[-1][1], tolerance)
            baseline_tp = repin.aggregate_cells([tp for tp, _ql in b_legs])
            baseline_leg = [res for label, res, _tp, _ql in legs if label.startswith("b")][-1]
            baseline_verdict = (
                baseline_leg.watchdog.verdict
                if baseline_leg.watchdog is not None
                else baseline_leg.status
            )
            resolved_base = _resolved_pin_text(effective_repo, baseline_rel)
            baseline_receipt = db.create_receipt(
                item_id=item.id,
                stage_run_id=run.id,
                recipe_path=baseline_rel,
                hosts=lease.node_ids,
                sparkrun_task_id=baseline_leg.task_id,
                image_digest=resolved_base.get("digest", ""),
                model_revision=resolved_base.get("model_revision", "")
                or item.model_revision,
                boot_verdict=baseline_verdict,
                oom_verdict=baseline_leg.oom_verdict,
                measured=True,
                throughput=baseline_tp,
                quality=b_legs[-1][1],
                metrics_status={
                    "pair_role": "baseline",
                    "design": "abba",
                    "pin": pin,
                    "tolerance_pct": tolerance,
                },
                receipt_dir=str(receipt_dir / "legs/b2"),
                actor=actor,
            )
            cell = repin.pair_cell(candidate_tp, baseline_tp)
            candidate_tp["paired_baseline"] = {
                "receipt_id": baseline_receipt.id,
                "design": "abba",
                "cell": cell,
                "tolerance_pct": tolerance,
            }
            pair_legs = [
                {"label": label, "run_id": res.run_id, "status": res.status}
                for label, res, _tp, _ql in legs
            ]

    if measure_kind != lane_kind:
        # The receipt says how it was measured, and why the lane's own surface
        # was not: a media task runner does not exist for this runtime.
        candidate_tp["media_task"] = {
            "skipped": f"no media task runner for runtime {runtime_name!r}; measured as {measure_kind}",
        }

    if lane_kind != "chat" and not (
        isinstance(candidate_ql.get("axes"), Mapping) and candidate_ql["axes"]
    ):
        # A lane without eval axes states that, so the ship card carries the
        # exemption instead of failing on a cell that cannot exist.
        candidate_ql = {
            "not_applicable": f"lane {lane_kind} has no eval quality axes",
            "recorded_by": "perf",
        }

    boot_verdict = exec_res.watchdog.verdict if exec_res.watchdog is not None else exec_res.status
    ttr_s = exec_res.watchdog.elapsed_s if exec_res.watchdog is not None else None
    resolved = _resolved_pin_text(effective_repo, item.recipe_path)
    retest = repin.retest_of(item) or {}
    stall_evidence = combine_stall_evidence(leg_stalls)
    if stall_evidence["present"]:
        snapshot_path = write_stall_snapshot(
            receipt_dir,
            stall_evidence,
            item_id=item.id,
            recipe_path=item.recipe_path,
            run_id=run.id,
            legs=stall_evidence.get("legs") or (),
        )
        stall_evidence["snapshot_path"] = str(snapshot_path)
    failure_class = boot_failure_class(
        status=exec_res.status,
        verdict=exec_res.watchdog.verdict if exec_res.watchdog is not None else "",
        fatal_line=exec_res.fatal_line,
        oom_verdict=exec_res.oom_verdict,
        stall_evidence=stall_evidence,
    )
    receipt, verdict, _json_path = record_verified_receipt(
        db,
        item_id=item.id,
        stage_run_id=run.id,
        lane_kind=measure_kind,
        # A media-lane arm measured as text has no axes by the lane's own rule;
        # every other chat receipt still has to carry a scored contract axis.
        require_quality=(measure_kind == lane_kind),
        dual_models=weightless_models,
        # A zz- probe is workspace-only: the receipt names the shipped file it
        # proves, never the probe path, so the merge job's join finds it.
        recipe_path=str(retest.get("original") or item.recipe_path),
        hosts=lease.node_ids,
        sparkrun_task_id=exec_res.task_id,
        image_digest=resolved.get("digest", ""),
        model_revision=resolved.get("model_revision", "") or item.model_revision,
        ttr_s=ttr_s,
        failure_class=failure_class,
        boot_verdict=boot_verdict,
        oom_verdict=exec_res.oom_verdict,
        runtime_name=runtime_name,
        oom_note=exec_res.oom_note,
        receipt_dir=receipt_dir,
        throughput=candidate_tp,
        quality=candidate_ql,
        stall_evidence=stall_evidence,
        metrics_status={
            "resolved_pin": resolved,
            "security": spec.get("security") if isinstance(spec.get("security"), Mapping) else None,
            "pair": (
                {
                    "design": "abba",
                    "tolerance_pct": tolerance,
                    "baseline_receipt": baseline_receipt.id if baseline_receipt else "",
                    "legs": pair_legs,
                }
                if pair_legs
                else None
            ),
        },
        serve_logs=exec_res.harvested_files,
        actor=actor,
    )

    # A re-pin whose baseline leg could not be produced or completed is an
    # unmeasured run, not a card parked at the gate: the retry path re-runs the
    # measurement, and after the cap it reaches troubleshooting with the reason.
    pair_failure = ""
    if pin and ladder_measured and workspace:
        if not baseline_rel:
            pair_failure = (
                "the card's pin is not in the recipe or cannot be reverted, so no "
                "same-window baseline leg could be built"
            )
        elif len(plan) == 4 and not pair_done:
            failed = ", ".join(
                f"{label}:{res.status}" for label, res, _tp, _ql in legs if res.status != "healthy"
            )
            pair_failure = f"abba pair did not complete ({failed or 'missing legs'})"
    if pair_failure:
        verdict = MeasuredVerdict(
            measured=False,
            lane_kind=lane_kind,
            reasons=(*verdict.reasons, pair_failure),
        )

    current = db.get_item(item.id)
    if current is None or not db.stage_run_is_current(item.id, run.id):
        # The item was requeued and re-dispatched while this boot ran: its
        # receipt stands, but never let this pass advance or requeue the new run.
        db.finish_stage_run(
            run.id,
            status="interrupted",
            output={"receipt_id": receipt.id, "measured": bool(verdict.measured)},
            log_path=str(receipt_dir / "receipt.json"),
            error_class="superseded_turn",
            error_detail=(
                f"item moved to {current.status.value if current else 'gone'} as run "
                f"{db.latest_stage_run_id(item.id)} while this boot ran"
            )[:2000],
            actor=actor,
        )
        return PerfStageResult(
            ok=True,
            item=current or item,
            receipt=receipt,
            verdict=verdict,
            execution=exec_res,
            error="superseded_turn",
            detail="perf run superseded by a newer dispatch; receipt kept, item untouched",
            exec_status="superseded",
        )

    if _is_missing_asset_preflight(exec_res):
        # A missing checkpoint is a deterministic asset miss, not an arm failure.
        # Ensure the download asset card and requeue this consumer at its own
        # stage; unresolvable identity keeps the legacy preprod bounce.
        repo = str(
            (recipe_meta.model if recipe_meta is not None else "") or item.model_repo or ""
        ).strip()
        revision = str(
            (recipe_meta.model_revision if recipe_meta is not None else "")
            or item.model_revision
            or ""
        ).strip()
        result = None
        if repo and revision:
            snapshot_path = snapshot_dir_for_model(
                fleet_config.cluster.beegfs_hf_hub, repo, revision
            )
            try:
                result = ensure_asset_for_consumer(
                    db,
                    item,
                    kind="download",
                    model_repo=repo,
                    model_revision=revision,
                    snapshot_path=snapshot_path,
                    actor=actor,
                )
            except MissingAssetIdentity:
                result = None
        if result is not None:
            fresh = db.get_item(item.id) or item
            if result.rejected:
                db.finish_stage_run(
                    run.id,
                    status="failed",
                    output={
                        "receipt_id": receipt.id,
                        "measured": False,
                        "requeue": "owner_asset_rejected",
                        "asset_item_id": result.asset.id,
                    },
                    log_path=str(receipt_dir / "receipt.json"),
                    error_class="cache_unhealthy",
                    error_detail=tail_capped(exec_res.detail),
                    actor=actor,
                )
                return PerfStageResult(
                    ok=True,
                    item=fresh,
                    measured=False,
                    receipt=receipt,
                    verdict=verdict,
                    execution=exec_res,
                    error="asset_rejected",
                    detail=exec_res.detail,
                    exec_status=exec_res.status,
                )
            if not result.satisfied:
                requeued = requeue_consumer_for_asset(
                    db,
                    fresh,
                    asset_id=result.asset.id,
                    stage=Stage.PERFORMANCE_ASSESSMENT,
                    actor=actor,
                )
                db.finish_stage_run(
                    run.id,
                    status="failed",
                    output={
                        "receipt_id": receipt.id,
                        "measured": False,
                        "requeue": "asset_acquisition",
                        "asset_item_id": result.asset.id,
                    },
                    log_path=str(receipt_dir / "receipt.json"),
                    error_class="cache_unhealthy",
                    error_detail=tail_capped(exec_res.detail),
                    actor=actor,
                )
                return PerfStageResult(
                    ok=True,
                    item=requeued,
                    measured=False,
                    receipt=receipt,
                    verdict=verdict,
                    execution=exec_res,
                    error="cache_unhealthy",
                    detail=exec_res.detail,
                    exec_status=exec_res.status,
                )
        db.finish_stage_run(
            run.id,
            status="failed",
            output={"receipt_id": receipt.id, "measured": False, "requeue": "pre_production"},
            log_path=str(receipt_dir / "receipt.json"),
            error_class="cache_unhealthy",
            error_detail=tail_capped(exec_res.detail),
            actor=actor,
        )
        requeued = db.transition_item(
            item.id,
            to_stage=Stage.PRE_PRODUCTION,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
            actor=actor,
            reason="preflight cache_unhealthy: checkpoint absent from the BeeGFS hub",
        )
        return PerfStageResult(
            ok=True,
            item=requeued,
            measured=False,
            receipt=receipt,
            verdict=verdict,
            execution=exec_res,
            error="cache_unhealthy",
            detail=exec_res.detail,
            exec_status=exec_res.status,
        )

    if verdict.measured:
        db.finish_stage_run(
            run.id,
            status="succeeded",
            output={
                "receipt_id": receipt.id,
                "measured": True,
                "teardown": exec_res.teardown_record(),
            },
            log_path=str(receipt_dir / "receipt.json"),
            actor=actor,
        )
        advanced = db.transition_item(
            item.id,
            to_stage=Stage.INCLUSION_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
            actor=actor,
            reason=f"measured receipt {receipt.id} verified",
        )
        return PerfStageResult(
            ok=True,
            item=advanced,
            measured=True,
            receipt=receipt,
            verdict=verdict,
            execution=exec_res,
        )

    # Not measured -> retry up to cap, then return structured failure for troubleshooting.
    terminal_info = _terminal_throughput_evidence(candidate_tp)
    if terminal_info is None:
        for _label, _res, leg_tp, _ql in legs:
            terminal_info = _terminal_throughput_evidence(leg_tp)
            if terminal_info is not None:
                break
    if terminal_info is None:
        terminal_info = _terminal_throughput_evidence(
            getattr(receipt, "throughput", None)
        )
    cleanup_state = str(
        (terminal_info or {}).get("remote_cleanup_state") or ""
    )
    terminal_detail = _terminal_evidence_detail(terminal_info) if terminal_info else ""
    detail = "; ".join(
        part
        for part in (exec_res.detail, "; ".join(verdict.reasons), terminal_detail)
        if part
    ) or f"perf status={exec_res.status}"
    stall_class = (
        failure_class if failure_class in {"engine_stall", "progress_stall"} else ""
    )
    if terminal_info is not None:
        err_class = "benchmark_timeout"
    else:
        err_class = stall_class or exec_res.status
    err_sig = f"perf:{err_class}:{exec_res.oom_verdict}"
    db.finish_stage_run(
        run.id,
        status="failed",
        output={
            "receipt_id": receipt.id,
            "measured": False,
            "failure_class": failure_class,
            "reasons": list(verdict.reasons),
            "terminal_failure": terminal_info or {},
            "cleanup_state": cleanup_state,
            "stall_snapshot": str(receipt_dir / "stall-diagnostics.json")
            if stall_evidence["present"]
            else "",
            "teardown": exec_res.teardown_record(),
        },
        log_path=str(receipt_dir / "receipt.json"),
        error_class=err_class,
        error_detail=tail_capped(detail),
        actor=actor,
    )
    if terminal_info is not None and not cleanup_confirmed(cleanup_state):
        debug_text = " ".join(
            str(terminal_info.get(key) or "")
            for key in ("remote_cleanup_detail", "detail", "marker_dir")
        )
        pid, pgid = _terminal_pid_pgid(terminal_info)
        marker_dir = str(terminal_info.get("marker_dir") or "")
        if not marker_dir:
            match = re.search(r"marker dir:\s*(\S+)", debug_text)
            marker_dir = match.group(1) if match else ""
        db.update_item(
            item.id,
            expected_version=item.version,
            last_error_sig=err_sig,
            actor=actor,
        )
        gate_item = db.get_item(item.id) or item
        gate = gates.open_technical_gate(
            db,
            gate_item,
            GateType.FAILURE_TRIAGE,
            "benchmark_timeout: benchmark timeout with unconfirmed remote cleanup "
            f"{cleanup_state or 'unverified'} for {item.recipe_path} "
            f"(receipt {receipt.id})",
            details={
                "stage": Stage.PERFORMANCE_ASSESSMENT.value,
                "error_class": "benchmark_timeout",
                "err_sig": err_sig,
                "receipt_id": receipt.id,
                "stage_run_id": run.id,
                "cleanup_state": cleanup_state or "unverified",
                "remote_cleanup_state": cleanup_state or "unverified",
                "cleanup_detail": str(terminal_info.get("remote_cleanup_detail") or ""),
                "marker_dir": marker_dir,
                "pid": pid,
                "pgid": pgid,
                "timed_out": bool(terminal_info.get("timed_out")),
                "transport_error": str(terminal_info.get("transport_error") or ""),
                "reasons": list(verdict.reasons),
                "receipt_reasons": list(verdict.reasons),
                "detail": detail,
            },
            actor=actor,
        )
        return PerfStageResult(
            ok=False,
            item=db.get_item(item.id) or gate_item,
            measured=False,
            gate=gate,
            receipt=receipt,
            verdict=verdict,
            execution=exec_res,
            error=detail,
            detail=detail,
            exec_status=exec_res.status,
        )
    new_retries = item.retry_count + 1
    if new_retries >= max_retries:
        db.update_item(
            item.id,
            expected_version=item.version,
            retry_count=new_retries,
            last_error_sig=err_sig,
            actor=actor,
        )
        return PerfStageResult(
            ok=False,
            item=db.get_item(item.id) or item,
            measured=False,
            receipt=receipt,
            verdict=verdict,
            execution=exec_res,
            error=detail,
            detail=detail,
            exec_status=exec_res.status,
        )

    try:
        requeued = db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            updates={
                "retry_count": new_retries,
                "last_error_sig": err_sig,
                "next_retry_at": clock() + 300.0,
            },
            actor=actor,
            reason=f"perf not measured ({new_retries}/{max_retries}); scheduled retry",
        )
    except ConflictError:
        # A newer dispatch advanced the item while this run measured. Never
        # requeue over it: return a stale result that performs no transition.
        return PerfStageResult(
            ok=False,
            item=db.get_item(item.id) or item,
            measured=False,
            stale=True,
            origin_run_id=run.id,
            receipt=receipt,
            verdict=verdict,
            execution=exec_res,
            error=detail,
            detail=detail,
            exec_status=exec_res.status,
        )
    return PerfStageResult(
        ok=False,
        item=requeued,
        measured=False,
        receipt=receipt,
        verdict=verdict,
        execution=exec_res,
        error=detail,
        detail=detail,
        exec_status=exec_res.status,
    )

"""Stage 4: Performance Assessment — 100% deterministic Python orchestration (zero LLM).

Acquires an atomic multi-rank fleet lease, stages and boots the arm via
:class:`ArmExecutor`, runs lane-appropriate benchmarks while healthy, verifies
clean all-rank teardown before releasing the lease, evaluates field-based
receipt predicates, and advances measured arms to ``inclusion_assessment``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
import traceback
from typing import Any, Callable

from autofactory.benchmarks.decision import run_decision_ladder
from autofactory.benchmarks.eval_runner import (
    DEFAULT_MAX_TOKENS,
    quality_request_timeout,
    run_eval_suite,
)
from autofactory.benchmarks.media import MEDIA_TASK_TIMEOUT_S, plan_media_task, run_media_smoke
from autofactory.benchmarks.pooling import run_pooling_ladder
from autofactory.benchmarks.receipts import MeasuredVerdict, record_verified_receipt
from autofactory.benchmarks.throughput import measured_decode_tps, run_throughput_benchmark
from autofactory.config import FleetConfig, NodeConfig
from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.executor import (
    ArmExecutor,
    ExecutionRequest,
    ExecutionResult,
    ReadyContext,
    parse_recipe_meta,
)
from autofactory.fleet import PortConflict, check_port_conflicts
from autofactory.leases import LeaseManager
from autofactory.logs import tail_capped
from autofactory.models import (
    ConflictError,
    Gate,
    GateType,
    Item,
    ItemStatus,
    Lease,
    LeasePurpose,
    Receipt,
    RunnerKind,
    Stage,
)
from autofactory.ssh import SSHTransport


LANE_KIND_MAP: dict[str, str] = {
    "embed": "pooling",
    "rerank": "pooling",
    "decision": "decision",
    "media": "media",
    "3d": "media",
}


def infer_lane_kind(target_lane: str) -> str:
    return LANE_KIND_MAP.get(target_lane.strip().lower(), "chat")


# Snapshot verdicts a routine checkpoint download can fix. Pool faults and
# unprobeable hosts stay on the existing troubleshooting path.
DOWNLOADABLE_SNAPSHOT_STATUSES: frozenset[str] = frozenset({"missing", "corrupt"})


def _is_missing_asset_preflight(exec_res: ExecutionResult) -> bool:
    """True when a perf preflight failed only because the checkpoint is absent."""
    preflight = exec_res.preflight
    if exec_res.status != "preflight_failed" or preflight is None:
        return False
    if preflight.status != "cache_unhealthy":
        return False
    bad_snaps = [snap for snap in preflight.snapshots if not snap.ok]
    return bool(bad_snaps) and all(
        snap.status in DOWNLOADABLE_SNAPSHOT_STATUSES for snap in bad_snaps
    )


@dataclass(frozen=True)
class PerfStageResult:
    ok: bool
    item: Item
    measured: bool = False
    deferred: bool = False
    stale: bool = False
    receipt: Receipt | None = None
    verdict: MeasuredVerdict | None = None
    execution: ExecutionResult | None = None
    gate: Gate | None = None
    error: str = ""
    detail: str = ""
    exec_status: str = ""


def _default_benchmark_runner(
    item: Item,
    ctx: ReadyContext,
    transport: SSHTransport,
    lane_kind: str,
    *,
    prior_decode_tps: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if lane_kind == "pooling":
        mode = "score" if item.target_lane.strip().lower() == "rerank" else "embeddings"
        res = run_pooling_ladder(ctx.endpoint, mode=mode)
        return res.to_dict(), {}
    if lane_kind == "decision":
        res = run_decision_ladder(ctx.endpoint)
        return res.to_dict(), {}
    if lane_kind == "media":
        plan = plan_media_task(
            runtime=ctx.bundle.recipe_meta.runtime,
            endpoint=ctx.endpoint,
            model_id=ctx.bundle.recipe_meta.model,
            timeout_s=MEDIA_TASK_TIMEOUT_S,
        )
        res = run_media_smoke(
            media_kind=item.target_lane or "media",
            task_runner=plan,
            output_dir=ctx.local_receipt_dir / "media",
            num_tasks=1,
            expected_format=plan.expected_format,
        )
        payload = res.to_dict()
        payload["task_surface"] = plan.surface or "(no media surface answered)"
        if plan.attempt_errors and not plan.surface:
            payload["task_errors"] = list(plan.attempt_errors)
        return payload, {}

    # Chat lane: throughput ladder + eval suite
    tp = run_throughput_benchmark(
        ctx,
        transport,
        granted_slots=ctx.bundle.recipe_meta.parallel,
        # vLLM declares its slot grant as defaults.max_num_seqs; the record
        # parser needs it to scale the pre-generation pp bound even when the
        # recipe sets no `parallel`. It never feeds the launch refusal.
        slot_cap=ctx.bundle.recipe_meta.parallel or ctx.bundle.recipe_meta.max_num_seqs,
        runtime_name=ctx.bundle.recipe_meta.runtime,
        # Explicit perf-stage budget: the 4x5 chat ladder can exceed 30 minutes on an
        # arm whose n-gram table is read from disk each step. Under the 7200 s lease.
        timeout=4800.0,
    )
    tp_payload = tp.to_dict()
    # The token budget is fixed; the deadline follows this arm's own measured
    # decode rate (or its last receipt's) so the same task can complete.
    decode_tps = measured_decode_tps(tp_payload) or prior_decode_tps
    ev = run_eval_suite(
        ctx.endpoint, timeout=quality_request_timeout(DEFAULT_MAX_TOKENS, decode_tps)
    )
    return tp_payload, ev.to_dict()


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
    if not item.recipe_path.strip():
        return PerfStageResult(
            ok=False,
            item=item,
            error="missing recipe_path",
            detail="Performance Assessment missing recipe_path",
        )

    effective_repo = Path(str(item.spec.get("workspace_path") or repo_dir))
    recipe_file = effective_repo / item.recipe_path
    if not recipe_file.is_file():
        effective_repo = repo_dir
        recipe_file = effective_repo / item.recipe_path

    # Exclude nodes whose serving port is already bound (e.g. an infrastructure
    # daemon on :8010) so placement cannot lease a host the boot cannot use.
    port = parse_recipe_meta(recipe_file.read_text(encoding="utf-8")).port if recipe_file.is_file() else 8000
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
        log_path=str(receipt_dir / "remote-stage" / "live-arm.log"),
        actor=actor,
    )
    target_nodes = tuple(fleet_config.node_by_id(nid) for nid in lease.node_ids)
    lane_kind = infer_lane_kind(item.target_lane)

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
                it, ctx, tr, lane, prior_decode_tps=prior_decode_tps
            )
    tp_payload: dict[str, Any] = {}
    ql_payload: dict[str, Any] = {}

    def _on_ready(ctx: ReadyContext) -> dict[str, Any]:
        nonlocal tp_payload, ql_payload
        tp_payload, ql_payload = bench_fn(item, ctx, transport, lane_kind)
        return {"throughput": tp_payload, "quality": ql_payload}

    exec_res: ExecutionResult | None = None
    try:
        req = ExecutionRequest(
            run_id=run.id,
            repo_dir=effective_repo,
            recipe_rel_path=item.recipe_path,
            profile_rel_path=profile_rel_path if lane_kind == "chat" else "",
            target_nodes=target_nodes,
            local_receipt_dir=receipt_dir,
            memory_risky=item.memory_risky,
            window_name=window_name,
            waive_excluded_nodes=waive_excluded_nodes,
            on_launch_recorded=lambda meta: lease_manager.record_launch(lease.id, meta, actor=actor),
            on_ready=_on_ready,
            logs_url=logs_url,
        )
        exec_res = executor.execute(req)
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

    boot_verdict = exec_res.watchdog.verdict if exec_res.watchdog is not None else exec_res.status
    ttr_s = exec_res.watchdog.elapsed_s if exec_res.watchdog is not None else None
    receipt, verdict, _json_path = record_verified_receipt(
        db,
        item_id=item.id,
        stage_run_id=run.id,
        lane_kind=lane_kind,
        recipe_path=item.recipe_path,
        hosts=lease.node_ids,
        sparkrun_task_id=exec_res.task_id,
        model_revision=item.model_revision,
        ttr_s=ttr_s,
        boot_verdict=boot_verdict,
        oom_verdict=exec_res.oom_verdict,
        receipt_dir=receipt_dir,
        throughput=tp_payload,
        quality=ql_payload,
        serve_logs=exec_res.harvested_files,
        actor=actor,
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
        # A missing checkpoint is a deterministic asset miss, not an arm failure:
        # route the item back through pre-production, whose head asset checker
        # opens the acquisition gate, instead of spending the retry budget on
        # troubleshooting a download the factory itself can perform.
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
            output={"receipt_id": receipt.id, "measured": True},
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
    detail = "; ".join(
        part for part in (exec_res.detail, "; ".join(verdict.reasons)) if part
    ) or f"perf status={exec_res.status}"
    err_sig = f"perf:{exec_res.status}:{exec_res.oom_verdict}"
    db.finish_stage_run(
        run.id,
        status="failed",
        output={"receipt_id": receipt.id, "measured": False, "reasons": list(verdict.reasons)},
        log_path=str(receipt_dir / "receipt.json"),
        error_class=exec_res.status,
        error_detail=tail_capped(detail),
        actor=actor,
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

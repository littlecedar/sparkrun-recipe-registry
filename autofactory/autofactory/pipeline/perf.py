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
from autofactory.benchmarks.eval_runner import run_eval_suite
from autofactory.benchmarks.media import run_media_smoke
from autofactory.benchmarks.pooling import run_pooling_ladder
from autofactory.benchmarks.receipts import MeasuredVerdict, record_verified_receipt
from autofactory.benchmarks.throughput import run_throughput_benchmark
from autofactory.config import FleetConfig
from autofactory.db import FactoryDB
from autofactory.executor import ArmExecutor, ExecutionRequest, ExecutionResult, ReadyContext
from autofactory.leases import LeaseManager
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


@dataclass(frozen=True)
class PerfStageResult:
    ok: bool
    item: Item
    measured: bool = False
    deferred: bool = False
    receipt: Receipt | None = None
    verdict: MeasuredVerdict | None = None
    execution: ExecutionResult | None = None
    gate: Gate | None = None
    error: str = ""


def _default_benchmark_runner(
    item: Item,
    ctx: ReadyContext,
    transport: SSHTransport,
    lane_kind: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if lane_kind == "pooling":
        mode = "score" if item.target_lane.strip().lower() == "rerank" else "embeddings"
        res = run_pooling_ladder(ctx.endpoint, mode=mode)
        return res.to_dict(), {}
    if lane_kind == "decision":
        res = run_decision_ladder(ctx.endpoint)
        return res.to_dict(), {}
    if lane_kind == "media":
        res = run_media_smoke(
            media_kind=item.target_lane or "media",
            task_runner=lambda _i, _p: b"",
            output_dir=ctx.local_receipt_dir / "media",
            num_tasks=1,
        )
        return res.to_dict(), {}

    # Chat lane: throughput ladder + eval suite
    tp = run_throughput_benchmark(
        ctx,
        transport,
        granted_slots=ctx.bundle.recipe_meta.parallel,
        runtime_name=ctx.bundle.recipe_meta.runtime,
    )
    ev = run_eval_suite(ctx.endpoint)
    return tp.to_dict(), ev.to_dict()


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
) -> PerfStageResult:
    """Execute Performance Assessment deterministically for ``item``."""
    if not item.recipe_path.strip():
        gate = db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            summary=f"Performance Assessment missing recipe_path for {item.title}",
            details={"stage": Stage.PERFORMANCE_ASSESSMENT.value},
            actor=actor,
            pause_item=True,
        )
        return PerfStageResult(ok=False, item=db.get_item(item.id) or item, gate=gate, error="missing recipe_path")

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
            reason=f"perf assessment for {item.id}",
            actor=actor,
        )
    except ConflictError as exc:
        # Not enough free slots right now — defer cleanly without burning retry count.
        return PerfStageResult(ok=True, item=item, deferred=True, error=str(exc))

    attempt = item.retry_count + 1
    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.PERFORMANCE_ASSESSMENT,
        attempt=attempt,
        runner_kind=RunnerKind.SSH_EXEC,
        actor=actor,
    )
    target_nodes = tuple(fleet_config.node_by_id(nid) for nid in lease.node_ids)
    lane_kind = infer_lane_kind(item.target_lane)
    effective_repo = Path(str(item.spec.get("workspace_path") or repo_dir))
    if not (effective_repo / item.recipe_path).is_file():
        effective_repo = repo_dir
    receipt_dir = receipts_root / item.id / run.id

    bench_fn = benchmark_runner if benchmark_runner is not None else _default_benchmark_runner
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
        gate = db.open_gate(
            item.id,
            GateType.UNKNOWN_EXCEPTION,
            summary=f"Unexpected exception in Performance Assessment: {type(exc).__name__}: {exc}",
            details={"stage": Stage.PERFORMANCE_ASSESSMENT.value, "lease_id": lease.id, "traceback": tb[-2000:]},
            actor=actor,
            pause_item=True,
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
        gate = db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            summary=f"Teardown left survivor(s) on {lease.node_ids}; lease {lease.id} kept held",
            details={
                "stage": Stage.PERFORMANCE_ASSESSMENT.value,
                "lease_id": lease.id,
                "status": exec_res.status,
                "teardown_errors": list(exec_res.teardown_errors),
            },
            actor=actor,
            pause_item=True,
        )
        return PerfStageResult(
            ok=False,
            item=db.get_item(item.id) or item,
            execution=exec_res,
            gate=gate,
            error="teardown_dirty",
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

    # Not measured -> retry up to cap, then open failure_triage gate.
    detail = "; ".join(verdict.reasons) or exec_res.detail or f"perf status={exec_res.status}"
    err_sig = f"perf:{exec_res.status}:{exec_res.oom_verdict}"
    db.finish_stage_run(
        run.id,
        status="failed",
        output={"receipt_id": receipt.id, "measured": False, "reasons": list(verdict.reasons)},
        log_path=str(receipt_dir / "receipt.json"),
        error_class=exec_res.status,
        error_detail=detail[:400],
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
        gate = db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            summary=f"Performance Assessment not measured after {new_retries} run(s): {detail[:160]}",
            details={
                "stage": Stage.PERFORMANCE_ASSESSMENT.value,
                "receipt_id": receipt.id,
                "boot_verdict": boot_verdict,
                "oom_verdict": exec_res.oom_verdict,
                "reasons": list(verdict.reasons),
            },
            actor=actor,
            pause_item=True,
        )
        return PerfStageResult(
            ok=False,
            item=db.get_item(item.id) or item,
            measured=False,
            receipt=receipt,
            verdict=verdict,
            execution=exec_res,
            gate=gate,
            error=detail,
        )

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
    return PerfStageResult(
        ok=False,
        item=requeued,
        measured=False,
        receipt=receipt,
        verdict=verdict,
        execution=exec_res,
        error=detail,
    )

"""Stage 4: Performance Assessment — 100% deterministic Python orchestration (zero LLM).

Acquires an atomic multi-rank fleet lease, stages and boots the arm via
:class:`ArmExecutor`, runs lane-appropriate benchmarks while healthy, verifies
clean all-rank teardown before releasing the lease, evaluates field-based
receipt predicates, and advances measured arms to ``inclusion_assessment``.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import time
import traceback
from typing import Any, Callable, Mapping

from autofactory.benchmarks.decision import run_decision_ladder
from autofactory.benchmarks.eval_runner import (
    DEFAULT_MAX_TOKENS,
    quality_request_timeout,
    run_eval_suite,
)
from autofactory.benchmarks.media import (
    MEDIA_TASK_TIMEOUT_S,
    has_media_runner,
    plan_media_task,
    run_media_smoke,
)
from autofactory.benchmarks.pooling import run_pooling_ladder
from autofactory.benchmarks.receipts import MeasuredVerdict, record_verified_receipt
from autofactory.benchmarks.throughput import measured_decode_tps, run_throughput_benchmark
from autofactory.config import FleetConfig, NodeConfig
from autofactory import gates, repin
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


LOGGER = logging.getLogger(__name__)

LANE_KIND_MAP: dict[str, str] = {
    "embed": "pooling",
    "rerank": "pooling",
    "decision": "decision",
    "media": "media",
    "3d": "media",
}


def infer_lane_kind(target_lane: str) -> str:
    return LANE_KIND_MAP.get(target_lane.strip().lower(), "chat")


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
    text_only: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if lane_kind == "pooling":
        mode = "score" if item.target_lane.strip().lower() == "rerank" else "embeddings"
        res = run_pooling_ladder(ctx.endpoint, mode=mode)
        return res.to_dict(), {}
    if lane_kind == "decision":
        # The lane's arms answer /v1/systemone in one prefill pass; a chat probe
        # is refused (HTTP 501) and measures nothing. The runner reports the
        # first request's status and body when the surface does not answer.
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
    if text_only:
        # A media-lane arm measured as text has no eval axes (the lane states
        # that), so a quality suite would spend hours scoring an arm whose
        # receipt carries the lane's exemption instead.
        return tp_payload, {}
    decode_tps = measured_decode_tps(tp_payload) or prior_decode_tps
    ev = run_eval_suite(
        ctx.endpoint, timeout=quality_request_timeout(DEFAULT_MAX_TOKENS, decode_tps)
    )
    return tp_payload, ev.to_dict()


def _linked_measurement(
    db: FactoryDB,
    item: Item,
    group: dict[str, Any],
    *,
    receipts_root: Path,
    repo_dir: Path,
    actor: str,
) -> PerfStageResult | None:
    """A grouped card's Performance Assessment: the owner's receipts, no boot.

    Grouping exists because several recipes can move onto one identical image
    pin; measuring it once is the point. The card waits (deferred, no retry
    spent) until the owner has a measured receipt, and a pin that drifted after
    linking fails loudly instead of borrowing another pin's evidence.
    """
    owner_id = str(group.get("owner") or "").strip()
    owner = db.get_item(owner_id) if owner_id else None
    card_pin = repin.pin_of(item)
    owner_pin = repin.pin_of(owner) if owner is not None else None
    if (
        owner is None
        or repin.pin_key(card_pin) is None
        or repin.pin_key(card_pin) != repin.pin_key(owner_pin)
    ):
        detail = (
            f"linked owner {owner_id or '?'} is missing or carries a different pin "
            f"(card {card_pin}, owner {owner_pin})"
        )
        db.append_event(
            "item",
            item.id,
            "item.repin_link_broken",
            actor=actor,
            payload={"owner": owner_id, "card_pin": card_pin, "owner_pin": owner_pin},
        )
        return PerfStageResult(
            ok=False,
            item=item,
            error=repin.LINK_PIN_MISMATCH,
            detail=detail,
            exec_status="link_pin_mismatch",
        )
    serving = repin.serving_identity_mismatch(item, owner, repo_dir=repo_dir)
    if serving is not None:
        # The pin move matches but the serving does not: the owner's receipt
        # attests a different container/engine, so unlink and measure this card.
        db.append_event(
            "item",
            item.id,
            "item.repin_link_serving_mismatch",
            actor=actor,
            payload={"owner": owner.id, **serving},
        )
        spec = dict(item.spec) if isinstance(item.spec, Mapping) else {}
        block = (
            dict(spec.get("repin") or {})
            if isinstance(spec.get("repin"), Mapping)
            else {}
        )
        group_block = (
            dict(block.get("group") or {})
            if isinstance(block.get("group"), Mapping)
            else {}
        )
        group_block.pop("owner", None)
        if group_block:
            block["group"] = group_block
        else:
            block.pop("group", None)
        spec["repin"] = block
        db.update_item(
            item.id, expected_version=item.version, spec=spec, actor=actor
        )
        return None
    measured = [r for r in db.list_receipts(item_id=owner.id) if r.measured]
    if not measured and owner.stage in {Stage.DONE, Stage.RETIRED}:
        # The owner left the board without a measurement: this card can never
        # borrow one, so say so instead of waiting on a receipt that will not come.
        db.append_event(
            "item",
            item.id,
            "item.repin_link_orphaned",
            actor=actor,
            payload={"owner": owner.id, "owner_stage": owner.stage.value},
        )
        return PerfStageResult(
            ok=False,
            item=item,
            error="linked_owner_closed",
            detail=(
                f"linked owner {owner.id} left the board at {owner.stage.value} "
                "without a measured receipt"
            ),
            exec_status="linked_owner_closed",
        )
    if not measured:
        return PerfStageResult(
            ok=True,
            item=item,
            deferred=True,
            error=f"linked to {owner.id}; its measurement is not in yet",
        )
    receipt = measured[-1]
    run_id = db.new_run_id()
    receipt_dir = receipts_root / item.id / run_id
    receipt_dir.mkdir(parents=True, exist_ok=True)
    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.PERFORMANCE_ASSESSMENT,
        attempt=item.retry_count + 1,
        runner_kind=RunnerKind.SSH_EXEC,
        run_id=run_id,
        log_path=str(receipt_dir / "run.log"),
        actor=actor,
    )
    db.finish_stage_run(
        run.id,
        status="succeeded",
        output={
            "measured": True,
            "linked_owner": owner.id,
            "receipt_id": receipt.id,
            "deduped": True,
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
        reason=f"linked to {owner.id}: measured receipt {receipt.id} covers this pin",
    )
    LOGGER.info("perf: %s linked to %s, reusing receipt %s", item.id, owner.id, receipt.id)
    return PerfStageResult(ok=True, item=advanced, measured=True, receipt=receipt)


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

    group = repin.group_of(item)
    if group and repin.is_linked(item):
        linked = _linked_measurement(
            db,
            item,
            group,
            receipts_root=receipts_root,
            repo_dir=repo_dir,
            actor=actor,
        )
        if linked is not None:
            return linked
        # The link was refused on serving identity: this card now measures its
        # own recipe and receipt, still keyed to its exact recipe path.
        item = db.get_item(item.id) or item

    effective_repo = Path(str(item.spec.get("workspace_path") or repo_dir))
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
    lane_kind = infer_lane_kind(item.target_lane)
    measure_kind = measured_lane_kind(lane_kind, runtime_name)
    pin = repin.pin_of(item)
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
            on_launch_recorded=lambda meta: lease_manager.record_launch(lease.id, meta, actor=actor),
            on_ready=_bench_into(tp, ql),
            logs_url=logs_url,
        )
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
    try:
        for label, recipe_rel, subdir in plan:
            leg_res, leg_tp, leg_ql = _run_leg(label, recipe_rel, subdir)
            legs.append((label, leg_res, leg_tp, leg_ql))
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
    receipt, verdict, _json_path = record_verified_receipt(
        db,
        item_id=item.id,
        stage_run_id=run.id,
        lane_kind=measure_kind,
        # A media-lane arm measured as text has no axes by the lane's own rule;
        # every other chat receipt still has to carry a scored contract axis.
        require_quality=(measure_kind == lane_kind),
        recipe_path=item.recipe_path,
        hosts=lease.node_ids,
        sparkrun_task_id=exec_res.task_id,
        image_digest=resolved.get("digest", ""),
        model_revision=resolved.get("model_revision", "") or item.model_revision,
        ttr_s=ttr_s,
        boot_verdict=boot_verdict,
        oom_verdict=exec_res.oom_verdict,
        runtime_name=runtime_name,
        oom_note=exec_res.oom_note,
        receipt_dir=receipt_dir,
        throughput=candidate_tp,
        quality=candidate_ql,
        metrics_status={
            "resolved_pin": resolved,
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
    detail = "; ".join(
        part for part in (exec_res.detail, "; ".join(verdict.reasons)) if part
    ) or f"perf status={exec_res.status}"
    err_sig = f"perf:{exec_res.status}:{exec_res.oom_verdict}"
    db.finish_stage_run(
        run.id,
        status="failed",
        output={
            "receipt_id": receipt.id,
            "measured": False,
            "reasons": list(verdict.reasons),
            "teardown": exec_res.teardown_record(),
        },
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

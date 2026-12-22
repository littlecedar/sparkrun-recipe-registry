"""Stage 5: Inclusion Assessment — ``omp`` receipt synthesis, ``ship_or_retire`` gate, and PR publication."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
from typing import Any

from autofactory import autonomy, gates, readme_index, recipe_index, reclaim as reclaim_mod, repin, repin_ingest, security
from autofactory.commit_message import inclusion_commit, inclusion_pr_body
from autofactory.pipeline import stage_run_progress
from autofactory.pipeline.preprod import (
    served_key,
    supersede_gate_detail,
    supersede_link,
)
from autofactory.db import FactoryDB
from autofactory.models import (
    Gate,
    GateStatus,
    GateType,
    Item,
    ItemKind,
    ItemSource,
    ItemStatus,
    RunnerKind,
    Stage,
)
from autofactory.omp_runner import OmpRunner
from autofactory.workspace import IsolatedWorkspace, PublishedPR, WorkspaceError, scan_text_hygiene


@dataclass(frozen=True)
class InclusionStageResult:
    ok: bool
    item: Item
    gate: Gate | None = None
    pr: PublishedPR | None = None
    error: str = ""


def retests_consumed(db: FactoryDB, item_id: str) -> int:
    """Count ``retest`` recommendations that already triggered a perf run."""
    started = [
        run.started_at
        for run in db.list_stage_runs(item_id=item_id, stage=Stage.PERFORMANCE_ASSESSMENT)
        if run.run_kind == "stage"
    ]
    legacy = sum(
        1
        for gate in db.list_gates(
            item_id=item_id, gate_type=GateType.SHIP_OR_RETIRE, status=GateStatus.APPROVED
        )
        if str(gate.details.get("recommendation", "")) == "retest"
        and any(ts > gate.resolved_at for ts in started)
    )
    events = sum(
        1
        for event in db.list_events(entity_type="item", entity_id=item_id)
        if event.event_type == "inclusion.retest"
        and any(ts > event.ts for ts in started)
    )
    return legacy + events


def _requeue_retest(
    db: FactoryDB,
    item: Item,
    *,
    actor: str,
    summary: str,
    payload: dict[str, Any] | None = None,
) -> Item:
    current = db.get_item(item.id) or item
    db.append_event(
        "item",
        current.id,
        "inclusion.retest",
        actor=actor,
        payload={
            "verdict": "retest",
            "recommendation": "retest",
            "summary": summary[:2000],
            **dict(payload or {}),
        },
    )
    return db.transition_item(
        current.id,
        to_stage=Stage.PERFORMANCE_ASSESSMENT,
        to_status=ItemStatus.QUEUED,
        expected_version=current.version,
        actor=actor,
        reason="inclusion recommendation=retest: technical retest in budget"[:300],
    )


def _retire_inclusion_card(
    db: FactoryDB,
    item: Item,
    *,
    actor: str,
    summary: str,
    recommendation: str = "retire",
) -> Item:
    current = db.get_item(item.id) or item
    db.append_event(
        "item",
        current.id,
        "inclusion.retired",
        actor=actor,
        payload={
            "verdict": "retire",
            "recommendation": recommendation,
            "summary": summary[:2000],
            "stage": current.stage.value,
        },
    )
    if current.stage not in (Stage.DONE, Stage.RETIRED) and current.status not in (
        ItemStatus.DONE,
        ItemStatus.RETIRED,
    ):
        current = db.transition_item(
            current.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=current.version,
            actor=actor,
            reason=summary[:200] or "inclusion recommendation=retire",
            allow_pending_gates=True,
        )
    return current


ROOT_README_LANE_HEADINGS = {
    "ds4": "## DeepSeek V4",
    "ornith": "## Ornith 1.5",
    "embed": "## Embed",
    "rerank": "## Rerank",
    "qwen3": "## Qwen 3x",
    "qwen4": "## Qwen 4x",
    "3d": "## 3D",
    "ifm": "## IFM K2-Horizon",
    "glm": "## GLM 5.3",
    "decision": "## Decision",
    "media": "## Media",
    "explore": "## Explore",
    "hy": "## Hy",
    "liquidai": "## Liquid AI",
    "cybersec": "## Cybersec",
    "inkling": "## Inkling 2",
}


def insert_root_index_row(content: str, *, lane: str, row_md: str) -> str:
    """Insert ``row_md`` as the last row of the lane's root-README table.

    Fails closed for lanes without a root table heading; defines any missing
    ``[text][ref]`` link targets so the row is not a dangling reference.
    """
    heading = ROOT_README_LANE_HEADINGS.get(lane)
    if heading is None:
        raise WorkspaceError(f"no root README table for lane {lane!r}")
    lines = content.splitlines()
    try:
        section = lines.index(heading)
    except ValueError as exc:
        raise WorkspaceError(f"root README is missing heading {heading!r} for lane {lane!r}") from exc
    table_start: int | None = None
    for idx in range(section + 1, len(lines)):
        if lines[idx].startswith("## "):
            break
        if lines[idx].startswith("|"):
            table_start = idx
            break
    if table_start is None:
        raise WorkspaceError(f"lane {lane!r} has no table under {heading!r}")
    last = table_start
    while last + 1 < len(lines) and lines[last + 1].startswith("|"):
        last += 1
    lines.insert(last + 1, row_md)
    for ref in dict.fromkeys(re.findall(r"\]\[([^\]]+)\]", row_md)):
        if re.search(rf"^\[{re.escape(ref)}\]:", content, re.MULTILINE):
            continue
        lines.append(f"[{ref}]: https://huggingface.co/{ref}")
    return "\n".join(lines) + "\n"


LIVE_RECIPE_RE = re.compile(r"^recipes/([^/]+)/[^/]+\.yaml$")
_DOCKERFILE_RE = re.compile(r"(?<![\w./-])((?:[\w.-]+/)*Dockerfile(?:\.[\w.-]+)?)")


@dataclass(frozen=True)
class _SupersedePlan:
    """A validated supersede swap, before any file is touched."""

    old_path: str
    old_lane: str
    old_filename: str
    old_text: str
    old_present: bool


def _recipe_text(ws: IsolatedWorkspace, item: Item, rel: str) -> str:
    """The recipe's bytes from the clone, else the pre-production workspace."""
    if rel:
        path = ws.path / rel
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
        pre_ws = Path(str(item.spec.get("workspace_path") or ""))
        if (pre_ws / rel).is_file():
            return (pre_ws / rel).read_text(encoding="utf-8", errors="replace")
    return ""


def _names_recipe(line: str, *, old_filename: str, old_path: str) -> bool:
    """A row or footnote names the recipe by stem, filename, or backticked path."""
    stem = old_filename[:-5] if old_filename.endswith(".yaml") else old_filename
    return any(
        pattern.search(line)
        for pattern in (
            re.compile(rf"`{re.escape(old_path)}`"),
            re.compile(rf"(?<![\w.-]){re.escape(old_filename)}(?![\w.-])"),
            re.compile(rf"(?<![\w.-]){re.escape(stem)}(?![\w.-])"),
        )
    )


def _remove_named_lines(
    content: str, *, old_filename: str, old_path: str, table: bool
) -> tuple[str, int]:
    """Drop the index rows (``table``) or footnote bullets naming the recipe."""
    kept: list[str] = []
    removed = 0
    for line in content.splitlines(keepends=True):
        stripped = line.strip()
        target = stripped.startswith("|") if table else stripped.startswith(("- ", "* "))
        if target and _names_recipe(line, old_filename=old_filename, old_path=old_path):
            removed += 1
            continue
        kept.append(line)
    return "".join(kept), removed


def _supersede_reference_hits(ws: IsolatedWorkspace, plan: "_SupersedePlan") -> list[str]:
    """Every remaining root-README row or lane footnote that names the old recipe."""
    hits: list[str] = []
    root = ws.path / "README.md"
    if root.is_file():
        hits.extend(
            f"README.md: {line.strip()[:80]}"
            for line in root.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip().startswith("|")
            and _names_recipe(line, old_filename=plan.old_filename, old_path=plan.old_path)
        )
    lane_readme = ws.path / "recipes" / plan.old_lane / "README.md"
    if lane_readme.is_file():
        hits.extend(
            f"recipes/{plan.old_lane}/README.md: {line.strip()[:80]}"
            for line in lane_readme.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip().startswith(("- ", "* "))
            and _names_recipe(line, old_filename=plan.old_filename, old_path=plan.old_path)
        )
    return hits


def _refuse_supersede(db: FactoryDB, item: Item, *, reason: str, detail: str, actor: str) -> None:
    """Fail closed: drop the link, keep the refusal, and push nothing."""
    spec = dict(item.spec)
    spec.pop("supersedes", None)
    spec["supersede_refused"] = {"reason": reason, "detail": detail[:300]}
    db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
    db.append_event(
        "item",
        item.id,
        "item.supersede_refused",
        actor=actor,
        payload={"reason": reason, "detail": detail[:300]},
    )
    raise WorkspaceError(f"supersede refused ({reason}): {detail}")


def _plan_supersede(
    db: FactoryDB,
    item: Item,
    link: dict[str, str],
    ws: IsolatedWorkspace,
    *,
    actor: str,
) -> _SupersedePlan:
    """Validate the whole swap before a single file is written."""
    wanted = served_key(link["served_model_name"])
    if item.source is not ItemSource.DISCOVERY:
        _refuse_supersede(
            db, item, actor=actor, reason="not_discovery",
            detail=f"{item.id} is {item.source.value}-sourced; only a Discovery card may supersede a recipe",
        )
    match = LIVE_RECIPE_RE.match(link["recipe_path"])
    if match is None:
        _refuse_supersede(
            db, item, actor=actor, reason="stale_link",
            detail=f"link names {link['recipe_path']!r}, not a live recipes/<lane>/<file>.yaml",
        )
    if item.recipe_path and link["recipe_path"] == item.recipe_path:
        _refuse_supersede(
            db, item, actor=actor, reason="self_supersede",
            detail=f"link names the card's own recipe {item.recipe_path!r}",
        )
    new_text = _recipe_text(ws, item, item.recipe_path)
    if not new_text:
        _refuse_supersede(
            db, item, actor=actor, reason="missing_authored_recipe",
            detail=f"{item.recipe_path!r} is neither in the clone nor in the pre-production workspace",
        )
    new_served = recipe_index.served_name_of(new_text)
    if served_key(new_served) != wanted:
        _refuse_supersede(
            db, item, actor=actor, reason="served_mismatch",
            detail=(
                f"{item.recipe_path} serves {new_served or 'no served_model_name'!r}; "
                f"the link names {link['served_model_name']!r}"
            ),
        )
    old_present = (ws.path / link["recipe_path"]).is_file()
    old_text = (
        (ws.path / link["recipe_path"]).read_text(encoding="utf-8", errors="replace")
        if old_present
        else ""
    )
    if old_present:
        old_served = recipe_index.served_name_of(old_text)
        if served_key(old_served) != wanted:
            _refuse_supersede(
                db, item, actor=actor, reason="served_mismatch",
                detail=(
                    f"{link['recipe_path']} serves {old_served or 'no served_model_name'!r}; "
                    f"the link names {link['served_model_name']!r}"
                ),
            )
    claimants = sorted(
        other.id
        for other in db.list_items(include_dismissed=True)
        if other.id != item.id
        and other.stage not in {Stage.DONE, Stage.RETIRED}
        and other.status not in {ItemStatus.DONE, ItemStatus.RETIRED}
        and (supersede_link(other) or {}).get("recipe_path") == link["recipe_path"]
    )
    if claimants:
        _refuse_supersede(
            db, item, actor=actor, reason="already_claimed",
            detail=f"{link['recipe_path']} is already named by {', '.join(claimants)}",
        )
    plan = _SupersedePlan(
        old_path=link["recipe_path"],
        old_lane=match.group(1),
        old_filename=Path(link["recipe_path"]).name,
        old_text=old_text,
        old_present=old_present,
    )
    if not old_present:
        dangling = _supersede_reference_hits(ws, plan)
        if dangling:
            _refuse_supersede(
                db, item, actor=actor, reason="stale_reference",
                detail=(
                    f"{plan.old_path} is already gone but left a reference: "
                    + "; ".join(dangling)
                ),
            )
    return plan


def _artifact_candidates(
    ws: IsolatedWorkspace, old_text: str, old_path: str
) -> tuple[list[str], list[str]]:
    """The old recipe's lane-local mod directories and the Dockerfiles it names."""
    base = Path(old_path).parent
    mods: list[str] = []
    for entry in recipe_index.recipe_mod_paths(old_text):
        raw = str(entry or "").strip().strip('"').strip("'")
        if not raw:
            continue
        # recipe_index returns lane-local entries relative to the recipe's own
        # directory; the parent join is that contract, not a fallback.
        rel = str(base / raw)
        if rel.startswith("recipes/") and (ws.path / rel).is_dir():
            mods.append(rel)
    dockerfiles: list[str] = []
    for found in _DOCKERFILE_RE.finditer(old_text):
        name = found.group(1)
        for rel in (str(base / name), name):
            if rel.startswith("recipes/") and (ws.path / rel).is_file():
                dockerfiles.append(rel)
    return sorted(dict.fromkeys(mods)), sorted(dict.fromkeys(dockerfiles))


def _artifact_referenced(ws: IsolatedWorkspace, rel: str, *, old_path: str) -> bool:
    """True when a surviving tracked file other than the arm's own tree names it."""
    name = Path(rel).name
    needles = [rel, f"mods/{name}"] if (ws.path / rel).is_dir() else [rel, name]
    # --untracked so the authored (not yet committed) new arm counts as a user.
    args = ["grep", "-l", "-F", "--untracked"]
    for needle in needles:
        args.extend(["-e", needle])
    proc = ws._run_git(args, check=False)
    if proc.returncode not in (0, 1):
        raise WorkspaceError(
            f"artifact reference scan failed: {(proc.stderr or proc.stdout).strip()[:200]}"
        )
    for line in proc.stdout.splitlines():
        path = line.strip()
        if not path or path == old_path or path.startswith("attic/"):
            continue
        if path == rel or path.startswith(rel.rstrip("/") + "/"):
            continue
        return True
    return False


def _census_and_remove_artifacts(
    ws: IsolatedWorkspace, plan: "_SupersedePlan"
) -> tuple[list[str], list[str]]:
    """Remove artifacts nothing else references; list both sides for the manifest."""
    mods, dockerfiles = _artifact_candidates(ws, plan.old_text, plan.old_path)
    removed: list[str] = []
    kept: list[str] = []
    for rel in (*mods, *dockerfiles):
        if _artifact_referenced(ws, rel, old_path=plan.old_path):
            kept.append(rel)
            continue
        target = ws.path / rel
        if target.is_dir():
            shutil.rmtree(target)
        elif target.is_file():
            target.unlink()
        removed.append(rel)
    return removed, kept


def _manifest_list(paths: list[str]) -> str:
    return ", ".join(f"`{path}`" for path in paths) or "none"


def _assessment_receipts(db: FactoryDB, item: Item) -> list[Any]:
    """The receipts this assessment may cite: the card's own, always."""
    return db.list_receipts(item_id=item.id)


def run_inclusion_assessment(
    db: FactoryDB,
    omp: OmpRunner,
    item: Item,
    *,
    repo_dir: Path,
    transcript_dir: Path,
    actor: str = "inclusion",
    retest_allowance: int | None = None,
) -> InclusionStageResult:
    """Synthesize verified receipts vs lane READMEs and open the mandatory ``ship_or_retire`` gate."""
    link = supersede_link(item)
    supersede_detail = supersede_gate_detail(link) if link is not None else None
    receipts = _assessment_receipts(db, item)
    consumed = retests_consumed(db, item.id)
    retest_allowed = retest_allowance is None or consumed < int(retest_allowance)
    if not receipts:
        gate = gates.open_technical_gate(
            db,
            item,
            GateType.FAILURE_TRIAGE,
            f"Inclusion Assessment found zero receipts for {item.title}",
            details={
                "stage": Stage.INCLUSION_ASSESSMENT.value,
                "decision_kind": "missing_evidence",
                "question": "Inclusion needs a measured receipt; decide how to produce one.",
                **({"supersede": supersede_detail} if supersede_detail is not None else {}),
            },
            actor=actor,
        )
        return InclusionStageResult(ok=False, item=db.get_item(item.id) or item, gate=gate, error="no receipts")

    attempt = item.retry_count + 1
    run_id = db.new_run_id()
    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.INCLUSION_ASSESSMENT,
        attempt=attempt,
        runner_kind=RunnerKind.OMP,
        run_id=run_id,
        log_path=str(omp.transcript_path("inclusion", run_id, transcript_dir)),
        actor=actor,
    )
    lane_readme = repo_dir / "recipes" / item.target_lane / "README.md"
    context = {
        "item": {
            "id": item.id,
            "title": item.title,
            "model_repo": item.model_repo,
            "model_revision": item.model_revision,
            "target_lane": item.target_lane,
            "recipe_path": item.recipe_path,
            "license_status": item.license_status.value,
        },
        **({"supersedes": link} if link is not None else {}),
        "receipts": [r.to_dict() for r in receipts[-3:]],
        "lane_readme_excerpt": lane_readme.read_text(encoding="utf-8", errors="replace")[:3000]
        if lane_readme.is_file()
        else "",
        "retest_budget": {
            "retests_consumed": consumed,
            "retest_allowance": retest_allowance,
            "retest_allowed": retest_allowed,
        },
    }

    omp_res = omp.run_stage(
        "inclusion",
        context_block=json.dumps(context, indent=2, sort_keys=True),
        cwd=repo_dir,
        transcript_dir=transcript_dir,
        run_id=run.id,
        item_id=item.id,
        on_output=stage_run_progress(db, run),
    )
    if not omp_res.ok:
        db.finish_stage_run(
            run.id,
            status="failed",
            cost_usd=omp_res.cost_usd,
            tokens_in=omp_res.tokens_in,
            tokens_out=omp_res.tokens_out,
            model=omp_res.model,
            provider=omp_res.provider,
            log_path=omp_res.transcript_path,
            error_class=omp_res.error_class,
            error_detail=omp_res.error_detail,
            actor=actor,
        )
        return InclusionStageResult(ok=False, item=item, error=f"{omp_res.error_class}: {omp_res.error_detail}")

    payload = omp_res.payload
    db.finish_stage_run(
        run.id,
        status="succeeded",
        cost_usd=omp_res.cost_usd,
        tokens_in=omp_res.tokens_in,
        tokens_out=omp_res.tokens_out,
        model=omp_res.model,
        provider=omp_res.provider,
        output=payload,
        log_path=omp_res.transcript_path,
        actor=actor,
    )

    updated = db.update_item(
        item.id,
        expected_version=item.version,
        inclusion=payload,
        actor=actor,
    )
    if item.kind is ItemKind.REPIN:
        # The machine verdict reads the receipts; the agent's recommendation is
        # shown on the card but never creates a proposal the evidence refuses.
        block = repin.evidence(db, updated)
        trigger = repin.trigger_of(updated)
        outcome = repin.evaluate(db, updated, block)
        trigger_code = repin.trigger_error(updated)
        if trigger_code:
            detail = repin.trigger_detail(trigger_code)
            repin_ingest.retire_repin_card(
                db, updated, code=trigger_code, detail=detail,
                note=f"no re-pin proposal: {detail}", trigger=trigger, actor=actor,
            )
            return InclusionStageResult(ok=True, item=db.get_item(item.id) or updated)
        if outcome.verdict == "retire":
            note = outcome.note()
            if trigger is not None:
                note = f"{note}; {trigger.get('kind')} trigger"
            repin_ingest.retire_repin_card(
                db, updated, code=outcome.code or repin.NO_MEASURABLE_IMPROVEMENT,
                detail=outcome.detail or note, note=note, trigger=trigger, actor=actor,
            )
            return InclusionStageResult(ok=True, item=db.get_item(item.id) or updated)
        if outcome.verdict == "authorize":
            needed = repin.authorization_needed(db, updated)
            gate = (
                repin.route_security_to_resolver(
                    db, updated, needed[0], needed[1], actor=actor
                )
                if needed is not None
                else None
            )
            return InclusionStageResult(
                ok=True, item=db.get_item(item.id) or updated, gate=gate
            )
        evidence_details = {
            **block,
            "trigger": trigger,
            "outcome": outcome.to_dict(),
        }
        if outcome.verdict == "incomplete":
            if retest_allowed:
                requeued = _requeue_retest(
                    db,
                    updated,
                    actor=actor,
                    summary=(
                        f"Inclusion found incomplete re-pin evidence for {item.title}: "
                        f"retest budget remains"
                    ),
                    payload={
                        "target_lane": payload["target_lane"],
                        "latest_receipt_id": receipts[-1].id,
                        "repin": evidence_details,
                    },
                )
                return InclusionStageResult(
                    ok=True, item=requeued, gate=None
                )
            if receipts:
                gate = gates.open_technical_gate(
                    db,
                    item,
                    GateType.FAILURE_TRIAGE,
                    f"Retest budget spent for {item.title}: decide how to produce the evidence",
                    details={
                        "stage": Stage.INCLUSION_ASSESSMENT.value,
                        "decision_kind": "missing_evidence",
                        "retest_cap_exhausted": True,
                        "question": outcome.detail or outcome.note(),
                        "repin": evidence_details,
                    },
                    actor=actor,
                )
                return InclusionStageResult(
                    ok=True, item=db.get_item(item.id) or updated, gate=gate
                )
            repin_ingest.retire_repin_card(
                db, updated, code=outcome.code or repin.MISSING_BOOT_RECEIPT,
                detail=outcome.detail or outcome.note(),
                note=f"retest budget spent with no evidence: {outcome.note()}",
                trigger=trigger, actor=actor,
            )
            return InclusionStageResult(ok=True, item=db.get_item(item.id) or updated)
        gate = db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            summary=(
                f"Inclusion recommendation=ship for {item.title} ({item.target_lane}): "
                f"{outcome.note()[:140]}"
            )[:300],
            details={
                "recommendation": "ship",
                "decision_kind": "cutover",
                "boundary": "cutover",
                "target_lane": payload["target_lane"],
                "readme_row_md": payload.get("readme_row_md", ""),
                "readme_flags": payload.get("readme_flags", []),
                "footnote_md": payload.get("footnote_md", ""),
                "attic_reason": payload.get("attic_reason", ""),
                "summary": outcome.note(),
                "latest_receipt_id": receipts[-1].id,
                **({"supersede": supersede_detail} if supersede_detail is not None else {}),
                "repin": evidence_details,
            },
            actor=actor,
            pause_item=True,
        )
        return InclusionStageResult(ok=True, item=db.get_item(item.id) or updated, gate=gate)

    rec = str(payload["recommendation"])
    retest_blocked = rec == "retest" and not retest_allowed
    summary = (
        f"Retest budget spent for {item.title} ({item.target_lane}): choose ship or retire. "
        f"{payload['summary'][:120]}"
        if retest_blocked
        else f"Inclusion recommendation={rec} for {item.title} ({item.target_lane}): {payload['summary'][:140]}"
    )
    if rec == "retire":
        retired = _retire_inclusion_card(
            db,
            updated,
            actor=actor,
            summary=payload["summary"],
            recommendation=rec,
        )
        return InclusionStageResult(ok=True, item=retired, gate=None)
    if rec == "retest" and retest_allowed:
        requeued = _requeue_retest(
            db,
            updated,
            actor=actor,
            summary=summary,
            payload={
                "target_lane": payload["target_lane"],
                "latest_receipt_id": receipts[-1].id,
            },
        )
        return InclusionStageResult(ok=True, item=requeued, gate=None)
    if retest_blocked:
        gate = gates.open_technical_gate(
            db,
            item,
            GateType.FAILURE_TRIAGE,
            f"Retest budget spent for {item.title} ({item.target_lane}): "
            "decide how to produce the evidence",
            details={
                "stage": Stage.INCLUSION_ASSESSMENT.value,
                "decision_kind": "missing_evidence",
                "retest_cap_exhausted": True,
                "recommendation": rec,
                "target_lane": payload["target_lane"],
                "summary": payload["summary"],
                "latest_receipt_id": receipts[-1].id,
                "question": payload["summary"],
            },
            actor=actor,
        )
        return InclusionStageResult(
            ok=True, item=db.get_item(item.id) or updated, gate=gate
        )
    gate = db.open_gate(
        item.id,
        GateType.SHIP_OR_RETIRE,
        summary=(
            summary
            + (
                f" Supersedes `{link['recipe_path']}` (served `{link['served_model_name']}`)."
                if link is not None
                else ""
            )
        )[:300],
        details={
            "recommendation": rec,
            "decision_kind": "cutover",
            "boundary": "cutover",
            "target_lane": payload["target_lane"],
            "readme_row_md": payload.get("readme_row_md", ""),
            "readme_flags": payload.get("readme_flags", []),
            "footnote_md": payload.get("footnote_md", ""),
            "attic_reason": payload.get("attic_reason", ""),
            "summary": payload["summary"],
            "latest_receipt_id": receipts[-1].id,
            **({"supersede": supersede_detail} if supersede_detail is not None else {}),
        },
        actor=actor,
        pause_item=True,
    )
    return InclusionStageResult(ok=True, item=db.get_item(item.id) or updated, gate=gate)


def _ship_evidence(
    approved: list[Gate], auto: dict[str, Any] | None
) -> dict[str, Any]:
    """The re-pin evidence block the ship reads: the approved gate's, else the event's."""
    details: Any = {}
    if approved:
        details = approved[-1].details
    elif auto is not None:
        payload = auto.get("payload") if isinstance(auto.get("payload"), dict) else {}
        details = payload.get("evidence")
    block = details.get("repin") if isinstance(details, dict) else None
    return block if isinstance(block, dict) else {}


def _security_declaration(
    db: FactoryDB, item: Item, block: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The ``metadata.security`` block to ship, and the tolerated regression if any."""
    verified = block.get("security") if isinstance(block.get("security"), dict) else {}
    if not security.declared(verified):
        spec = item.spec if isinstance(item.spec, dict) else {}
        verified = spec.get("security") if isinstance(spec.get("security"), dict) else {}
    if not security.declared(verified):
        return {}, None
    declaration: dict[str, Any] = {
        "cves": list(verified.get("cves") or []),
        "max_cvss": verified.get("max_cvss"),
        "kev": bool(verified.get("kev")),
        "evidence": [
            {key: entry.get(key) for key in ("cve", "cvss", "kev", "source", "fetched_at")}
            for entry in verified.get("evidence") or []
            if isinstance(entry, dict)
        ],
    }
    regression = repin.paired_regression(db, block)
    if regression:
        regression = {**regression, "pin": dict(block.get("pin") or {})}
        declaration["regression"] = regression
    return declaration, regression


def _security_bullet(
    shipped_path: str,
    pin: dict[str, Any],
    declaration: dict[str, Any],
    regression: dict[str, Any],
) -> str:
    evidence = declaration.get("evidence") or []
    cves = ", ".join(
        f"{entry.get('cve')} (CVSS {float(entry.get('cvss') or 0):g}"
        f"{', KEV' if entry.get('kev') else ''})"
        for entry in evidence
    )
    sources = "; ".join(
        f"{entry.get('source')} (fetched {entry.get('fetched_at')})" for entry in evidence
    )
    return (
        f"- `{shipped_path}`: `{pin.get('field') or 'pin'}` `{pin.get('from')}` → "
        f"`{pin.get('to')}`; CVEs {cves}; band {float(regression['tolerated_pct']):g}%; "
        f"measured {float(regression['measured']):g} {regression['metric']} vs baseline "
        f"{float(regression['baseline']):g} ({float(regression['delta_pct']):+.2f}%); "
        f"receipt `{regression['receipt_id']}`; sources: {sources}."
    )


def _append_security_readme(path: Path, bullet: str) -> bool:
    """Add the bullet under ``## Security re-pins``, creating the section at the end."""
    heading = "## Security re-pins"
    prev = path.read_text(encoding="utf-8") if path.is_file() else ""
    if bullet in prev:
        return False
    lines = prev.splitlines()
    if heading in lines:
        index = lines.index(heading)
        end = len(lines)
        for i in range(index + 1, len(lines)):
            if lines[i].startswith("## "):
                end = i
                break
        insert = end
        while insert > index + 1 and not lines[insert - 1].strip():
            insert -= 1
        lines.insert(insert, bullet)
        text = "\n".join(lines) + "\n"
    else:
        prefix = prev.rstrip("\n")
        text = (prefix + "\n\n" if prefix else "") + heading + "\n\n" + bullet + "\n"
    path.write_text(text, encoding="utf-8")
    return True


def _pr_number(pr: PublishedPR | None) -> int | None:
    if pr is None:
        return None
    try:
        return int(pr.pr_url.rstrip("/").rsplit("/", 1)[-1])
    except (TypeError, ValueError):
        return None


def apply_inclusion_decision(
    db: FactoryDB,
    item: Item,
    *,
    decision: str,  # "ship" | "retire"
    source_repo: Path,
    workspaces_root: Path,
    sparkrun_bin: str = "sparkrun",
    gh_bin: str = "gh",
    push_branch: bool = True,
    open_pr: bool = True,
    actor: str = "inclusion",
) -> InclusionStageResult:
    """Apply an operator-approved ``ship`` or ``retire`` decision inside an isolated clone and open a PR."""
    if decision not in {"ship", "retire"}:
        raise ValueError(f"decision must be 'ship' or 'retire', got {decision!r}")
    if decision == "retire" and item.kind is ItemKind.REPIN:
        # A re-pin card retires by closing the card: the shipped arm keeps its
        # pin and nothing is atticed. Only a ship PR ever touches recipes/.
        finished = db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=item.version,
            actor=actor,
            reason="inclusion retire closed the re-pin card; the shipped arm keeps its pin",
        )
        return InclusionStageResult(ok=True, item=finished)

    approved = db.list_gates(item_id=item.id, gate_type=GateType.SHIP_OR_RETIRE, status=GateStatus.APPROVED)
    auto = None
    if not approved:
        auto = autonomy.auto_approved_decision(db, item.id, GateType.SHIP_OR_RETIRE)
        if auto is None:
            raise WorkspaceError(
                f"cannot apply inclusion decision for {item.id!r} without an approved "
                "or auto-approved ship_or_retire decision"
            )

    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.INCLUSION_ASSESSMENT,
        attempt=item.retry_count + 1,
        runner_kind=RunnerKind.GIT_PR,
        actor=actor,
    )
    ws = IsolatedWorkspace(
        source_repo=source_repo,
        workspaces_root=workspaces_root,
        item_id=item.id,
        run_id=run.id,
        sparkrun_bin=sparkrun_bin,
        gh_bin=gh_bin,
    )
    ws.clone()

    inc = item.inclusion or {}
    lane = str(inc.get("target_lane") or item.target_lane or "explore").strip()
    touched: list[str] = []

    link = supersede_link(item) if decision == "ship" else None
    plan = _plan_supersede(db, item, link, ws, actor=actor) if link is not None else None

    if decision == "ship":
        retest = repin.retest_of(item) or {}
        probe_pin = retest.get("pin") if isinstance(retest.get("pin"), dict) else None
        shipped_path = str(retest.get("original") or item.recipe_path)
        if probe_pin and shipped_path:
            # A zz- probe ships as its pin line only: the probe is workspace-only,
            # so no index row, no lane footnote and no authored file is copied.
            dest = ws.path / shipped_path
            if not dest.is_file():
                raise WorkspaceError(
                    f"cannot ship {item.id!r}: {shipped_path} is not in the clone"
                )
            text = dest.read_text(encoding="utf-8")
            updated = repin.apply_pin(text, probe_pin)
            if updated is None:
                # A clone that already carries the new pin needs no rewrite.
                if not repin.pin_present(text, probe_pin):
                    raise WorkspaceError(
                        f"[repin-pin-not-applied] {shipped_path} has no single line "
                        f"carrying {probe_pin['from']!r}; the ship never guesses a pin line"
                    )
            else:
                dest.write_text(updated, encoding="utf-8")
                touched.append(shipped_path)
        else:
            row_md = str(inc.get("readme_row_md") or f"| `{item.recipe_path}` | {item.title} |").strip()
            footnote_md = str(inc.get("footnote_md") or f"- `{item.recipe_path}`: verified by autofactory.").strip()

            # Insert the index row inside the lane's root README table.
            root_readme = ws.path / "README.md"
            if root_readme.is_file():
                content = root_readme.read_text(encoding="utf-8")
                if row_md not in content:
                    root_readme.write_text(
                        insert_root_index_row(content, lane=lane, row_md=row_md),
                        encoding="utf-8",
                    )
                    touched.append("README.md")

            lane_readme = ws.path / "recipes" / lane / "README.md"
            lane_readme.parent.mkdir(parents=True, exist_ok=True)
            prev = lane_readme.read_text(encoding="utf-8") if lane_readme.is_file() else f"# {lane} lane\n"
            if footnote_md not in prev:
                lane_readme.write_text(prev.rstrip() + "\n\n" + footnote_md + "\n", encoding="utf-8")
                touched.append(f"recipes/{lane}/README.md")

            # Carry the preprod-authored recipe into the PR when it differs from the
            # clone (the lane move may have landed an earlier revision on main).
            pre_ws = Path(str(item.spec.get("workspace_path") or ""))
            authored = pre_ws / item.recipe_path if item.recipe_path else None
            if authored is not None and authored.is_file():
                dest = ws.path / item.recipe_path
                if not dest.is_file() or dest.read_bytes() != authored.read_bytes():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(authored, dest)
                    touched.append(item.recipe_path)

        # The declaration ships with the pin, in the same PR: the recipe's
        # metadata.security and, only for a tolerated regression, the lane README.
        declaration, regression = _security_declaration(
            db, item, _ship_evidence(approved, auto)
        )
        if declaration:
            dest = ws.path / shipped_path
            text = dest.read_text(encoding="utf-8")
            updated = repin.declare_security(text, declaration)
            if updated is None:
                raise WorkspaceError(
                    f"[security-declaration-failed] {shipped_path}: metadata.security "
                    "could not be rewritten unambiguously"
                )
            dest.write_text(updated, encoding="utf-8")
            if shipped_path not in touched:
                touched.append(shipped_path)
            if regression:
                readme_rel = f"recipes/{lane}/README.md"
                bullet = _security_bullet(
                    shipped_path, dict(probe_pin or repin.pin_of(item) or {}),
                    declaration, regression,
                )
                if _append_security_readme(ws.path / readme_rel, bullet):
                    if readme_rel not in touched:
                        touched.append(readme_rel)

        if plan is not None and plan.old_present:
            # The swap is one commit: the new arm, the old arm's index row and
            # footnote, its attic copy and manifest entry, and its artifacts.
            root_readme = ws.path / "README.md"
            if root_readme.is_file():
                cleaned, dropped = _remove_named_lines(
                    root_readme.read_text(encoding="utf-8"),
                    old_filename=plan.old_filename,
                    old_path=plan.old_path,
                    table=True,
                )
                if dropped:
                    root_readme.write_text(cleaned, encoding="utf-8")
                    if "README.md" not in touched:
                        touched.append("README.md")
            old_lane_readme = ws.path / "recipes" / plan.old_lane / "README.md"
            if old_lane_readme.is_file():
                cleaned, dropped = _remove_named_lines(
                    old_lane_readme.read_text(encoding="utf-8"),
                    old_filename=plan.old_filename,
                    old_path=plan.old_path,
                    table=False,
                )
                if dropped:
                    old_lane_readme.write_text(cleaned, encoding="utf-8")
                    rel = f"recipes/{plan.old_lane}/README.md"
                    if rel not in touched:
                        touched.append(rel)

            # Copy before unlink so a later failure loses nothing this run; the
            # push is the only irreversible step and it happens once, at the end.
            attic_dir = ws.path / "attic" / plan.old_lane
            attic_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ws.path / plan.old_path, attic_dir / plan.old_filename)
            touched.append(f"attic/{plan.old_lane}/{plan.old_filename}")
            (ws.path / plan.old_path).unlink()
            touched.append(plan.old_path)

            removed, kept = _census_and_remove_artifacts(ws, plan)
            touched.extend(removed)

            manifest = attic_dir / "ARMS-MANIFEST.md"
            prev = (
                manifest.read_text(encoding="utf-8")
                if manifest.is_file()
                else f"# {plan.old_lane} Attic Manifest\n"
            )
            entry = (
                f"- `{plan.old_path}`: superseded by `{item.recipe_path}` "
                f"(served `{link['served_model_name']}`): "
                f"{link['why'] or 'replaced by a newer arm'}. "
                f"Removed artifacts: {_manifest_list(removed)}. "
                f"Kept artifacts: {_manifest_list(kept)}."
            )
            if entry not in prev:
                manifest.write_text(prev.rstrip() + "\n" + entry + "\n", encoding="utf-8")
                touched.append(f"attic/{plan.old_lane}/ARMS-MANIFEST.md")
    else:
        # Retire to attic/<lane>/ + attic manifest entry.
        attic_dir = ws.path / "attic" / lane
        attic_dir.mkdir(parents=True, exist_ok=True)
        reason = str(inc.get("attic_reason") or inc.get("summary") or "retired by inclusion assessment").strip()
        if item.recipe_path:
            src_in_ws = ws.path / item.recipe_path
            pre_ws = Path(str(item.spec.get("workspace_path") or ""))
            src = src_in_ws if src_in_ws.is_file() else (pre_ws / item.recipe_path)
            if src.is_file():
                dst = attic_dir / Path(item.recipe_path).name
                shutil.copy2(src, dst)
                touched.append(f"attic/{lane}/{dst.name}")
                if src_in_ws.is_file():
                    src_in_ws.unlink()
                    touched.append(item.recipe_path)
        manifest = attic_dir / "ARMS-MANIFEST.md"
        prev = manifest.read_text(encoding="utf-8") if manifest.is_file() else f"# {lane} Attic Manifest\n"
        entry = f"- `{item.recipe_path or item.id}`: {reason}"
        if entry not in prev:
            manifest.write_text(prev.rstrip() + "\n" + entry + "\n", encoding="utf-8")
            touched.append(f"attic/{lane}/ARMS-MANIFEST.md")
        if item.recipe_path:
            readme_changed, _removed = readme_index.remove_retired_recipes_from_root_readme(
                ws.path, [item.recipe_path]
            )
            if readme_changed and "README.md" not in touched:
                touched.append("README.md")

    # Local hygiene check on all touched tracked files before committing/pushing.
    hygiene_errors = []
    for rel in touched:
        p = ws.path / rel
        if p.is_file():
            hygiene_errors.extend(scan_text_hygiene(rel, p.read_text(encoding="utf-8", errors="replace")))
    if hygiene_errors:
        msg = "; ".join(f"[{e.code}] {e.summary}" for e in hygiene_errors)
        db.finish_stage_run(run.id, status="failed", error_class="hygiene_error", error_detail=msg, actor=actor)
        raise WorkspaceError(f"inclusion PR refused by hygiene check: {msg}")

    if not touched:
        raise WorkspaceError("inclusion decision produced no file changes to publish")

    artifact = (
        str((repin.retest_of(item) or {}).get("original") or item.recipe_path)
        or item.title
    )
    summary = str(inc.get("summary") or "no assessment summary recorded").strip()
    commit_msg = inclusion_commit(
        decision=decision,
        artifact=artifact,
        lane=lane,
        item_id=item.id,
        summary=summary,
        supersedes=link,
    )
    commit_sha = ws.commit_and_push(paths=touched, message=commit_msg, push=push_branch)

    pr: PublishedPR | None = None
    pr_url = item.pr_url
    if open_pr and push_branch:
        pr = ws.open_or_update_pr(
            title=commit_msg.splitlines()[0],
            body=inclusion_pr_body(
                item_id=item.id,
                decision=decision,
                lane=lane,
                summary=summary,
                touched=touched,
                evidence=f"PR head `{commit_sha[:12]}`",
                supersedes=link,
            ),
            commit_sha=commit_sha,
        )
        pr_url = pr.pr_url
        db.record_published_pr(
            item.id,
            pr.pr_url,
            branch=ws.branch_name,
            commit_sha=commit_sha,
            base=ws.base_branch,
        )

    db.finish_stage_run(
        run.id,
        status="succeeded",
        output={"decision": decision, "commit_sha": commit_sha, "pr_url": pr_url, "touched": touched},
        actor=actor,
    )

    if decision == "ship":
        # Record what this re-pin replaced while the ship gate still carries the
        # resolved diff; the reclaim pass consumes these rows later.
        try:
            if approved:
                reclaim_mod.record_ship_supersession(db, item, approved[-1])
            else:
                reclaim_mod.record_ship_supersession(
                    db,
                    item,
                    details=(auto or {}).get("payload", {}).get("evidence") or {},
                    gate_id="auto:" + str(auto["event_id"]),
                )
        except Exception as exc:  # bookkeeping must never sink a published PR
            gate_id = approved[-1].id if approved else str((auto or {}).get("event_id") or "")
            db.append_event(
                "item", item.id, "reclaim.record_failed", actor=actor,
                payload={"gate_id": gate_id, "error": str(exc)[:300]},
            )

    published_pr = pr is not None
    if decision == "ship" and published_pr:
        # The branch is pushed but the work has not landed: shipped_at is
        # stamped only when the merge job finalizes the landing.
        final_stage = Stage.INCLUSION_ASSESSMENT
        final_status = ItemStatus.AWAITING_MERGE
    else:
        final_stage = Stage.DONE if decision == "ship" else Stage.RETIRED
        final_status = ItemStatus.DONE if decision == "ship" else ItemStatus.RETIRED
    updates: dict[str, Any] = {"pr_branch": ws.branch_name, "pr_url": pr_url}
    spec = dict(item.spec)
    if plan is not None and not plan.old_present:
        # The replaced file was already archived; the ship verified that no
        # index row or lane footnote still points at it.
        prior = spec.get("supersede") if isinstance(spec.get("supersede"), dict) else {}
        spec["supersede"] = {**prior, "already_gone": True}
    if decision == "ship":
        declaration, regression = _security_declaration(
            db, item, _ship_evidence(approved, auto)
        )
        if declaration:
            spec["security"] = dict(declaration)
            if regression:
                spec["security"]["regression"] = {
                    **regression,
                    "pr_number": _pr_number(pr),
                }
        if published_pr:
            from autofactory.models import utc_now_iso

            spec["landing"] = {
                "state": "awaiting_merge",
                "pr_url": pr_url,
                "pr_number": _pr_number(pr),
                "branch": ws.branch_name,
                "head_sha": commit_sha,
                "base_sha": str(getattr(ws, "base_sha", "") or getattr(ws, "base_branch", "") or ""),
                "published_at": utc_now_iso(),
                "source": "inclusion",
            }
    if pr is not None:
        # Cache the PR's GitHub state so the Pull Requests tab never has to call
        # GitHub on page render; it reports "state not cached" for older rows.
        spec.update(
            {
                "pr_title": pr.title,
                "pr_state": pr.state,
                "pr_merged_at": pr.merged_at,
                "pr_closed_at": pr.closed_at,
            }
        )
    if spec != item.spec:
        updates["spec"] = spec
    finished = db.transition_item(
        item.id,
        to_stage=final_stage,
        to_status=final_status,
        expected_version=item.version,
        updates=updates,
        actor=actor,
        reason=f"inclusion {decision} published ({commit_sha[:10]})",
    )
    return InclusionStageResult(ok=True, item=finished, pr=pr)

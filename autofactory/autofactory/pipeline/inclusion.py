"""Stage 5: Inclusion Assessment — ``omp`` receipt synthesis, ``ship_or_retire`` gate, and PR publication."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
from typing import Any

from autofactory import autonomy, gates, recipe_index, reclaim as reclaim_mod, repin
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


RETEST_CAP = 1


def retests_consumed(db: FactoryDB, item_id: str) -> int:
    """Count approved ``retest`` recommendations that already triggered a perf run."""
    started = [
        run.started_at
        for run in db.list_stage_runs(item_id=item_id, stage=Stage.PERFORMANCE_ASSESSMENT)
        if run.run_kind == "stage"
    ]
    return sum(
        1
        for gate in db.list_gates(
            item_id=item_id, gate_type=GateType.SHIP_OR_RETIRE, status=GateStatus.APPROVED
        )
        if str(gate.details.get("recommendation", "")) == "retest"
        and any(ts > gate.resolved_at for ts in started)
    )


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
    """The receipts this assessment may cite.

    A linked re-pin card owns no boots (its perf run deduped onto the owner),
    so it cites the owner's receipts — but only when the two cards carry an
    identical, resolvable pin. Every other case stays item-scoped.
    """
    group = repin.group_of(item)
    if group:
        owner_id = str(group.get("owner") or "").strip()
        owner = db.get_item(owner_id) if owner_id else None
        card_key = repin.pin_key(repin.pin_of(item))
        owner_key = repin.pin_key(repin.pin_of(owner)) if owner is not None else None
        if owner is not None and card_key is not None and card_key == owner_key:
            return db.list_receipts(item_id=owner.id)
    return db.list_receipts(item_id=item.id)


def run_inclusion_assessment(
    db: FactoryDB,
    omp: OmpRunner,
    item: Item,
    *,
    repo_dir: Path,
    transcript_dir: Path,
    actor: str = "inclusion",
    retest_allowed: bool = True,
) -> InclusionStageResult:
    """Synthesize verified receipts vs lane READMEs and open the mandatory ``ship_or_retire`` gate."""
    link = supersede_link(item)
    supersede_detail = supersede_gate_detail(link) if link is not None else None
    receipts = _assessment_receipts(db, item)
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
            "retests_consumed": retests_consumed(db, item.id),
            "retest_cap": RETEST_CAP,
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
    rec = payload["recommendation"]
    retest_blocked = rec == "retest" and not retest_allowed
    summary = (
        f"Retest budget spent for {item.title} ({item.target_lane}): choose ship or retire. "
        f"{payload['summary'][:120]}"
        if retest_blocked
        else f"Inclusion recommendation={rec} for {item.title} ({item.target_lane}): {payload['summary'][:140]}"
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
            "target_lane": payload["target_lane"],
            "readme_row_md": payload.get("readme_row_md", ""),
            "readme_flags": payload.get("readme_flags", []),
            "footnote_md": payload.get("footnote_md", ""),
            "attic_reason": payload.get("attic_reason", ""),
            "summary": payload["summary"],
            "latest_receipt_id": receipts[-1].id,
            **({"supersede": supersede_detail} if supersede_detail is not None else {}),
            **({"retest_cap_exhausted": True} if retest_blocked else {}),
        },
        actor=actor,
        pause_item=True,
    )
    return InclusionStageResult(ok=True, item=db.get_item(item.id) or updated, gate=gate)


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
    if decision == "retire" and repin.is_linked(item):
        # A linked card carries its own recipe edit and ships it against the
        # owner's receipts; retiring it would drop a recipe nobody measured.
        group = repin.group_of(item) or {}
        raise WorkspaceError(
            f"cannot retire {item.id!r}: it is linked to the measurement owner "
            f"{group.get('owner')!r}; a linked card resolves by shipping its own PR"
        )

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

    artifact = item.recipe_path or item.title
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

    final_stage = Stage.DONE if decision == "ship" else Stage.RETIRED
    final_status = ItemStatus.DONE if decision == "ship" else ItemStatus.RETIRED
    updates: dict[str, Any] = {"pr_branch": ws.branch_name, "pr_url": pr_url}
    spec = dict(item.spec)
    if plan is not None and not plan.old_present:
        # The replaced file was already archived; the ship verified that no
        # index row or lane footnote still points at it.
        prior = spec.get("supersede") if isinstance(spec.get("supersede"), dict) else {}
        spec["supersede"] = {**prior, "already_gone": True}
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

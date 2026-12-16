"""Stage 3: Pre-Production — asset acquisition gate, isolated ``omp`` authoring, deterministic validation.

Checks BeeGFS checkpoint residency and container-build needs (opening
``asset_acquisition`` before downloading/building), authors recipes/mods inside
an isolated ``git clone --no-hardlinks`` workspace, validates deterministically
against alpha ``sparkrun``, and returns structured failure evidence for the
daemon's bounded troubleshooting turn on retry exhaustion or identical-error streaks.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import posixpath
import re
import time
from typing import Any, Callable

from autofactory import gates
from autofactory import recipe_index
from autofactory import repin
from autofactory.commit_message import authoring_commit
from autofactory.escalation import clean_line
from autofactory.pipeline import stage_run_progress
from autofactory.pipeline.fit import HFCheckpointInfo, default_hf_inspector
from autofactory.db import FactoryDB
from autofactory.storage import StorageRefused
from autofactory.models import (
    AssetAcquisitionError,
    Gate,
    GateStatus,
    GateType,
    Item,
    ItemKind,
    ItemSource,
    ItemStatus,
    LicenseStatus,
    RunnerKind,
    Stage,
    classify_download_failure,
    redact_secrets,
)
from autofactory.omp_runner import OmpRunner
from autofactory.workspace import (
    IsolatedWorkspace,
    WorkspaceValidationResult,
    ensure_engine_tool_choice_flags,
    ensure_model_revision,
    recipe_serves_vllm,
)


BACKOFF_LADDER_S: tuple[float, ...] = (60.0, 300.0, 900.0)


@dataclass(frozen=True)
class AssetCheckResult:
    needs_download: bool
    needs_container_build: bool
    summary: str = ""
    details: dict[str, Any] | None = None


@dataclass(frozen=True)
class PreProdStageResult:
    ok: bool
    item: Item
    gate: Gate | None = None
    validation: WorkspaceValidationResult | None = None
    commit_sha: str = ""
    workspace_path: str = ""
    error: str = ""
    detail: str = ""
    exec_status: str = ""
    error_class: str = ""


_MODS_KEY = re.compile(r"^\s*mods:\s*$")
# Lane-local entries only: a scoped mod ("@pkg/mods/...") ships with its package.
_MOD_ENTRY = re.compile(r"""^\s*-\s*["']?mods/([A-Za-z0-9][A-Za-z0-9._-]*)["']?\s*$""")

SUPERSEDES_KEY = "supersedes"
SUPERSEDE_REFUSED_KEY = "supersede_refused"


def supersede_link(item: Item) -> dict[str, str] | None:
    """The card's ``spec.supersedes`` link, or None when absent or incomplete."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    raw = spec.get(SUPERSEDES_KEY)
    if not isinstance(raw, dict):
        return None
    path = str(raw.get("recipe_path") or "").strip()
    served = str(raw.get("served_model_name") or "").strip()
    if not path or not served:
        return None
    return {"recipe_path": path, "served_model_name": served, "why": str(raw.get("why") or "").strip()}


def served_key(name: str) -> str:
    """The comparison form of a served-model id: whitespace collapsed, lowercased."""
    return " ".join(str(name or "").split()).lower()


def supersede_gate_detail(link: dict[str, str]) -> dict[str, str]:
    """The gate detail contract: the replaced path, its served id, and what changes."""
    return {
        "existing_recipe": link["recipe_path"],
        "served_model_name": link["served_model_name"],
        "change": link["why"],
    }


def record_supersede_refusal(
    db: FactoryDB, item: Item, *, reason: str, detail: str, actor: str
) -> Item:
    """Record ``spec.supersede_refused``, drop the link and return the updated row."""
    spec = dict(item.spec)
    spec.pop(SUPERSEDES_KEY, None)
    spec[SUPERSEDE_REFUSED_KEY] = {"reason": reason, "detail": detail[:300]}
    updated = db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
    db.append_event(
        "item",
        item.id,
        "item.supersede_refused",
        actor=actor,
        payload={"reason": reason, "detail": detail[:300]},
    )
    return updated


def _foreign_supersede(item: Item, link: dict[str, str]) -> tuple[str, str] | None:
    """A re-pin or maintenance card may only supersede its own recipe."""
    if item.kind not in {ItemKind.REPIN, ItemKind.MAINTENANCE} and item.source is not ItemSource.MAINTENANCE:
        return None
    own = (item.recipe_path or "").strip()
    if own and link["recipe_path"] == own:
        return None
    return (
        "foreign_recipe",
        f"{item.kind.value} card {item.id} names {link['recipe_path']!r}, "
        f"not its own recipe {own!r}",
    )


def _recipe_mod_paths(recipe_text: str, recipe_path: str) -> tuple[str, ...]:
    """Repo-relative local mod directories the recipe declares under ``mods:``."""
    base = Path(recipe_path).parent
    found: list[str] = []
    in_mods = False
    for line in str(recipe_text or "").splitlines():
        if _MODS_KEY.match(line):
            in_mods = True
            continue
        if not in_mods:
            continue
        match = _MOD_ENTRY.match(line)
        if match:
            found.append(str(base / "mods" / match.group(1)))
            continue
        if line.strip() and not line.startswith((" ", "\t")):
            in_mods = False
    return tuple(dict.fromkeys(found))


def _split_payload_mods(
    payload_paths: tuple[str, ...],
    declared_mods: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Map payload mod entries onto declared mod directories.

    A payload may name a declared directory or any file beneath it; both
    normalize to the directory sparkrun mounts and ``validate_artifacts``
    expects. Absolute paths and ``..`` traversal never land in a declared mod
    and stay phantom.
    """
    accepted: list[str] = []
    phantom: list[str] = []
    for raw in payload_paths:
        normalized = posixpath.normpath(str(raw or "").strip())
        if normalized in {"", "."} or normalized == ".." or normalized.startswith(("/", "../")):
            phantom.append(normalized)
            continue
        owner = next(
            (d for d in declared_mods if normalized == d or normalized.startswith(d + "/")),
            None,
        )
        if owner is None:
            phantom.append(normalized)
        else:
            accepted.append(owner)
    return tuple(dict.fromkeys(accepted)), tuple(dict.fromkeys(phantom))


def _asset_failure_reason(item: Item, exc: AssetAcquisitionError, verdict: Any) -> str:
    """One actionable line for the triage turn: which repo failed and why."""
    first = clean_line(getattr(exc, "detail", "") or str(exc), limit=200)
    repo = item.model_repo or "the item model"
    revision = f"@{item.model_revision}" if item.model_revision else ""
    signature = f" [{verdict.signature}]" if getattr(verdict, "signature", "") else ""
    return (
        f"asset acquisition failed for {repo}{revision}{signature}: {first} "
        "The upstream repo may be renamed, private or absent: correct the item's "
        "model_repo or retire the item."
    )


def _has_approved_gate(db: FactoryDB, item_id: str, gate_type: GateType) -> bool:
    gates = db.list_gates(item_id=item_id, gate_type=gate_type, status=GateStatus.APPROVED)
    return len(gates) > 0


def _storage_refused_result(
    db: FactoryDB, item: Item, exc: StorageRefused
) -> PreProdStageResult:
    """A pool refusal is a clean stage failure, never a crash or an open gate."""
    return PreProdStageResult(
        ok=False,
        item=db.get_item(item.id) or item,
        error=f"storage-refused: {exc.reason}",
        detail=redact_secrets(exc.detail or str(exc)),
        exec_status="storage_refused",
        error_class="StorageRefused",
    )


def run_preprod_stage(
    db: FactoryDB,
    omp: OmpRunner,
    item: Item,
    *,
    source_repo: Path,
    workspaces_root: Path,
    transcript_dir: Path,
    sparkrun_bin: str = "sparkrun",
    gh_bin: str = "gh",
    sparkrun_home: Path | None = None,
    asset_checker: Callable[[Item], AssetCheckResult] | None = None,
    asset_acquirer: Callable[[Item, AssetCheckResult], None] | None = None,
    storage_admitter: Callable[[Item, AssetCheckResult], Any] | None = None,
    hf_inspector: Callable[[str, str], HFCheckpointInfo] = default_hf_inspector,
    max_retries: int = 3,
    push_branch: bool = False,
    clock: Callable[[], float] = time.time,
    actor: str = "preprod",
) -> PreProdStageResult:
    """Run Pre-Production for ``item`` inside an isolated disposable clone."""
    # A supersede link is consumed only by the card kind that may carry it: a
    # re-pin or maintenance card naming another arm's file would move that arm
    # to the attic on a card that never measured it.
    link = supersede_link(item)
    if link is not None:
        refusal = _foreign_supersede(item, link)
        if refusal is not None:
            item = record_supersede_refusal(
                db, item, reason=refusal[0], detail=refusal[1], actor=actor
            )
            link = None

    # 1. Asset acquisition gate (BeeGFS download / arm64 GHCR build).
    if item.kind is ItemKind.REPIN:
        # A CVSS>7 security pin may not reach a node before the operator's
        # authorization; the gate names the CVE, score and recipe.
        needed = repin.authorization_needed(db, item)
        if needed is not None:
            gate = repin.route_security_to_resolver(
                db, item, needed[0], needed[1], actor=actor
            )
            return PreProdStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)
    needs_dl = bool(item.fit.get("needs_download", False))
    needs_build = bool(item.fit.get("needs_container_build", False))
    asset_info = (
        asset_checker(item)
        if asset_checker is not None
        else AssetCheckResult(
            needs_download=needs_dl,
            needs_container_build=needs_build,
            summary=f"download={needs_dl}, container_build={needs_build}",
        )
    )
    # A re-pin card is authored before its weight pin lands on the item; the
    # checker resolves the card's pin, so record that pair here in the same
    # transition that opens the gate and hand the refreshed item to the acquirer.
    pair_repo = str((asset_info.details or {}).get("model_repo") or "").strip()
    pair_revision = str((asset_info.details or {}).get("model_revision") or "").strip()
    if pair_repo and pair_repo != item.model_repo.strip():
        pair_updates: dict[str, Any] = {"model_repo": pair_repo}
        if pair_revision and not item.model_revision.strip():
            pair_updates["model_revision"] = pair_revision
        item = db.update_item(
            item.id, expected_version=item.version, actor=actor, **pair_updates
        )

    # 1b. The pool budget: reserve the bytes before a download gate opens, so a
    # refused pool never leaves an approved acquisition with nowhere to land.
    if asset_info.needs_download and storage_admitter is not None:
        try:
            storage_admitter(item, asset_info)
        except StorageRefused as exc:
            return _storage_refused_result(db, item, exc)

    if (asset_info.needs_download or asset_info.needs_container_build) and not _has_approved_gate(
        db, item.id, GateType.ASSET_ACQUISITION
    ):
        requirements: list[dict[str, str]] = []
        if asset_info.needs_download:
            revision = f"@{item.model_revision}" if item.model_revision else ""
            snapshot = str((asset_info.details or {}).get("snapshot_path") or "")
            requirements.append(
                {
                    "kind": "download",
                    "summary": f"download {item.model_repo or 'the item model'}{revision}"
                    + (f" into {snapshot}" if snapshot else ""),
                }
            )
        if asset_info.needs_container_build:
            requirements.append(
                {
                    "kind": "build",
                    "summary": f"build the container image for "
                    f"{item.recipe_path or item.title}",
                }
            )
        decision = gates.requirement_decision(requirements)
        supersede_note = (
            f" Supersedes `{link['recipe_path']}` (served `{link['served_model_name']}`)."
            if link is not None
            else ""
        )
        gate = gates.open_technical_gate(
            db,
            item,
            GateType.ASSET_ACQUISITION,
            (
                f"Approve asset acquisition for {item.title}: {asset_info.summary}"
                + supersede_note
            ),
            details={
                "needs_download": asset_info.needs_download,
                "needs_container_build": asset_info.needs_container_build,
                "model_repo": item.model_repo,
                "model_revision": item.model_revision,
                "decision_kind": decision.decision_kind if decision is not None else "download",
                "requirements": requirements,
                "question": gates.owner_question(
                    kind=decision.decision_kind if decision is not None else "download",
                    requirements=requirements,
                ),
                **({"supersede": supersede_gate_detail(link)} if link is not None else {}),
                **(asset_info.details or {}),
            },
            actor=actor,
        )
        return PreProdStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)

    if (asset_info.needs_download or asset_info.needs_container_build) and asset_acquirer is not None:
        try:
            asset_acquirer(item, asset_info)
        except StorageRefused as exc:
            return _storage_refused_result(db, item, exc)
        except AssetAcquisitionError as exc:
            verdict = classify_download_failure(
                type(exc).__name__,
                getattr(exc, "returncode", None),
                getattr(exc, "detail", "") or str(exc),
            )
            if verdict.kind != "license":
                # A missing/renamed/inaccessible upstream repo (or any other
                # acquisition failure) is not a crash: it must reach failure
                # triage with the reason, exactly like a validation failure.
                return PreProdStageResult(
                    ok=False,
                    item=db.get_item(item.id) or item,
                    error=_asset_failure_reason(item, exc, verdict),
                    detail=redact_secrets(getattr(exc, "detail", "") or str(exc)),
                    exec_status="asset_acquisition_failed",
                    error_class=type(exc).__name__,
                )
            pending = [
                gate
                for gate in db.list_gates(
                    item_id=item.id, gate_type=GateType.LICENSE_UNLOCK
                )
                if gate.status in {GateStatus.PENDING, GateStatus.DEFERRED}
            ]
            if pending:
                return PreProdStageResult(ok=True, item=db.get_item(item.id) or item, gate=pending[0])
            spec = item.spec if isinstance(item.spec, dict) else {}
            hf = item.fit.get("hf_checkpoint") if isinstance(item.fit.get("hf_checkpoint"), dict) else {}
            license_name = str(
                hf.get("license_name") or spec.get("license") or "unknown"
            )
            license_status = verdict.license_status or item.license_status
            error_detail = redact_secrets(
                getattr(exc, "detail", "") or str(exc)
            )
            first_line = error_detail.strip().splitlines()[0][:160] if error_detail.strip() else ""
            gate = db.open_gate(
                item.id,
                GateType.LICENSE_UNLOCK,
                summary=(
                    "License unlock required: Hugging Face download authorization failed "
                    f"({verdict.signature}) for {item.model_repo}"
                )[:300],
                details={
                    "license_status": license_status.value,
                    "license_name": license_name,
                    "gated": license_status is LicenseStatus.GATED,
                    "license_notes": (
                        f"hf download authorization failure ({verdict.signature}): {first_line}"
                    ),
                    "decision_kind": "license",
                    "boundary": "license",
                    "requires_owner_authority": True,
                    "question": "Accept the license terms for this model?",
                    "signature": verdict.signature,
                    "signature_detail": error_detail,
                    "error_class": type(exc).__name__,
                    "returncode": getattr(exc, "returncode", None),
                    **({"supersede": supersede_gate_detail(link)} if link is not None else {}),
                },
                actor=actor,
                pause_item=True,
            )
            return PreProdStageResult(ok=True, item=db.get_item(item.id) or item, gate=gate)

    # The acquirer records its build/download through db.update_item, which
    # bumps item.version. Re-read so the transition and next_spec below are
    # based on the post-acquisition row instead of the stale pre-acquisition one.
    item = db.get_item(item.id) or item

    # 2. Isolated disposable clone (`git clone --no-hardlinks`).
    attempt = item.retry_count + 1
    run_id = db.new_run_id()
    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.PRE_PRODUCTION,
        attempt=attempt,
        runner_kind=RunnerKind.OMP,
        run_id=run_id,
        log_path=str(omp.transcript_path("preprod", run_id, transcript_dir)),
        actor=actor,
    )
    ws = IsolatedWorkspace(
        source_repo=source_repo,
        workspaces_root=workspaces_root,
        item_id=item.id,
        run_id=run.id,
        sparkrun_bin=sparkrun_bin,
        gh_bin=gh_bin,
        sparkrun_home=sparkrun_home,
    )
    ws.clone()

    # A re-pin card names the exact pin its recipe must carry. Stage it as a
    # workspace-only zz- probe beside the shipped file: the authoring turn reads
    # the probe, the boot measures it, and the shipped recipe is never edited
    # here. A pin the factory cannot place is terminal — it never guesses a line.
    pin = repin.pin_of(item)
    retest: dict[str, Any] | None = None
    if pin:
        target = ws.path / item.recipe_path
        if target.is_file():
            original = target.read_text(encoding="utf-8", errors="replace")
            probe = repin.retest_probe(item.recipe_path, original, pin)
            if probe is None and repin.pin_present(original, pin):
                # The shipped recipe already carries the card's pin: nothing to
                # probe, and demanding a rewrite here killed every dispatch.
                db.append_event(
                    "item",
                    item.id,
                    "preprod.pin_already_present",
                    actor=actor,
                    payload={"recipe": item.recipe_path, **pin},
                )
            elif probe is None:
                detail = (
                    f"[repin-pin-line-missing] {item.recipe_path} has no single line "
                    f"carrying {pin['from']!r}; the factory never guesses a pin line"
                )
                db.finish_stage_run(
                    run.id,
                    status="failed",
                    error_class="repin_pin_line_missing",
                    error_detail=detail[:400],
                    actor=actor,
                )
                return _handle_preprod_failure(
                    db,
                    item,
                    err_sig="repin-pin-line-missing",
                    detail=detail,
                    validation=None,
                    max_retries=max_retries,
                    clock=clock,
                    actor=actor,
                    terminal=True,
                )
            else:
                probe_rel, probe_text = probe
                (ws.path / probe_rel).write_text(probe_text, encoding="utf-8")
                retest = {
                    "original": item.recipe_path,
                    "probe": probe_rel,
                    "pin": dict(pin),
                }
                db.append_event(
                    "item",
                    item.id,
                    "preprod.retest_probe_staged",
                    actor=actor,
                    payload={"original": item.recipe_path, "probe": probe_rel, **pin},
                )

    prev_errors = item.spec.get("last_validation_errors", [])
    context = {
        "item": {
            "id": item.id,
            "title": item.title,
            "model_repo": item.model_repo,
            "model_revision": item.model_revision,
            "target_lane": item.target_lane,
            "runtime_name": item.runtime_name,
            "node_cost": item.node_cost,
            "tp": item.tp,
            "pp": item.pp,
            "fit": item.fit,
        },
        "previous_validation_errors": prev_errors,
    }
    if pin:
        context["repin"] = {"pin": pin, **({"retest": retest} if retest else {})}
    if link is not None:
        context["supersede"] = supersede_gate_detail(link)

    omp_res = omp.run_stage(
        "preprod",
        context_block=json.dumps(context, indent=2, sort_keys=True),
        cwd=ws.path,
        transcript_dir=transcript_dir,
        run_id=run.id,
        item_id=item.id,
        on_output=stage_run_progress(db, run),
    )
    if not omp_res.ok:
        err_sig = f"omp:{omp_res.error_class}:{omp_res.error_detail[:80]}"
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
        return _handle_preprod_failure(
            db,
            item,
            err_sig=err_sig,
            detail=f"{omp_res.error_class}: {omp_res.error_detail}",
            validation=None,
            max_retries=max_retries,
            clock=clock,
            actor=actor,
        )

    payload = omp_res.payload
    recipe_path = str(payload["recipe_path"]).strip()
    if retest is not None:
        # The factory handed the probe; the turn's transcription of a path is
        # not a second recipe. Validate and boot exactly the staged probe.
        recipe_path = str(retest["probe"])
    mod_paths = tuple(str(m).strip() for m in payload.get("mod_paths", []) if str(m).strip())

    # 3. Deterministic validation: spec match, sparkrun recipe validate --json, run -n, bash -n, py_compile, hygiene.
    hf_fit = item.fit.get("hf_checkpoint") if isinstance(item.fit.get("hf_checkpoint"), dict) else {}
    tool_call_parser = str(hf_fit.get("tool_call_parser") or "").strip()
    # Normalize the authored recipe against the item spec first: a transcribed
    # SHA or a missing auto-tool-choice flag is deterministic authoring noise,
    # not a decision the retry turn could get right on its own.
    recipe_abs = (ws.path / recipe_path).resolve()
    try:
        recipe_abs.relative_to(ws.path.resolve())
    except ValueError:
        recipe_abs = None  # validate_artifacts reports the escape
    if recipe_abs is not None and recipe_abs.is_file():
        original = recipe_abs.read_text(encoding="utf-8")
        updated = original
        if item.model_revision:
            updated = ensure_model_revision(updated, item.model_revision)
            if updated != original:
                db.append_event(
                    "item",
                    item.id,
                    "preprod.model_revision_normalized",
                    actor=actor,
                    payload={"recipe_path": recipe_path, "expected": item.model_revision},
                )
        if (
            not tool_call_parser
            and "--tool-call-parser" not in updated
            and recipe_serves_vllm(updated)
        ):
            # A fit record written before the parser detector learned this
            # checkpoint's markup must not suppress the engine flags forever:
            # refresh the fact from the Hub, exactly as the fit stage does.
            inspected = hf_inspector(item.model_repo, item.model_revision)
            tool_call_parser = inspected.tool_call_parser.strip()
            if tool_call_parser:
                db.append_event(
                    "item",
                    item.id,
                    "preprod.tool_call_parser_refreshed",
                    actor=actor,
                    payload={
                        "parser": tool_call_parser,
                        "model_repo": item.model_repo,
                        "model_revision": item.model_revision,
                        "recipe_path": recipe_path,
                    },
                )
        if tool_call_parser:
            with_flags = ensure_engine_tool_choice_flags(updated, tool_call_parser)
            if with_flags != updated:
                db.append_event(
                    "item",
                    item.id,
                    "preprod.tool_choice_flags_added",
                    actor=actor,
                    payload={"parser": tool_call_parser, "recipe_path": recipe_path},
                )
            updated = with_flags
        if pin and not repin.pin_present(updated, pin):
            # The factory holds the exact old/new pair: apply it here instead of
            # depending on the turn's rewrite of the same line.
            pinned = repin.apply_pin(updated, pin)
            if pinned is not None:
                db.append_event(
                    "item",
                    item.id,
                    "preprod.pin_applied",
                    actor=actor,
                    payload={"recipe_path": recipe_path, **pin},
                )
                updated = pinned
        if updated != original:
            recipe_abs.write_text(updated, encoding="utf-8")
    # The recipe is the source of truth for the mods that ship: a recipe that
    # declares `mods/name` must have that directory. A payload may name the
    # declared directory or any file beneath it; both normalize to the
    # directory sparkrun mounts and `validate_artifacts` expects. Anything else
    # is an authoring inconsistency, not a file to guess.
    declared_mods: tuple[str, ...] = ()
    normalized_mods: tuple[str, ...] = mod_paths
    if recipe_abs is not None and recipe_abs.is_file():
        declared_mods = _recipe_mod_paths(
            recipe_abs.read_text(encoding="utf-8"), recipe_path
        )
        normalized_mods, phantom = _split_payload_mods(mod_paths, declared_mods)
        if phantom:
            err_sig = "mod-not-referenced:" + "|".join(phantom)[:80]
            detail = (
                "[mod-not-referenced] the payload declares mod path(s) the recipe never "
                f"references: {', '.join(phantom)}; write the mod under the recipe's "
                "`mods:` key or return mod_paths: []"
            )
            db.finish_stage_run(
                run.id,
                status="failed",
                cost_usd=omp_res.cost_usd,
                tokens_in=omp_res.tokens_in,
                tokens_out=omp_res.tokens_out,
                model=omp_res.model,
                provider=omp_res.provider,
                output={"omp": payload},
                log_path=omp_res.transcript_path,
                error_class="validation_failed",
                error_detail=detail[:400],
                actor=actor,
            )
            return _handle_preprod_failure(
                db,
                item,
                err_sig=err_sig,
                detail=detail,
                validation=None,
                max_retries=max_retries,
                clock=clock,
                actor=actor,
            )
    mod_paths = tuple(dict.fromkeys((*declared_mods, *normalized_mods)))
    val = ws.validate_artifacts(
        recipe_rel_path=recipe_path,
        expected_model_repo=item.model_repo,
        expected_model_revision=item.model_revision,
        mod_rel_paths=mod_paths,
        render_nodes=item.node_cost,
        requires_remote_code=bool(hf_fit.get("requires_remote_code")),
        tool_call_parser=tool_call_parser,
    )
    if not val.ok:
        err_sig = f"validate:{val.error_signature()}"
        db.finish_stage_run(
            run.id,
            status="failed",
            cost_usd=omp_res.cost_usd,
            tokens_in=omp_res.tokens_in,
            tokens_out=omp_res.tokens_out,
            model=omp_res.model,
            provider=omp_res.provider,
            output={"omp": payload, "validation": val.to_dict()},
            log_path=omp_res.transcript_path,
            error_class="validation_failed",
            error_detail="; ".join(e.summary for e in val.errors)[:400],
            actor=actor,
        )
        return _handle_preprod_failure(
            db,
            item,
            err_sig=err_sig,
            detail="; ".join(f"[{e.code}] {e.summary}" for e in val.errors),
            validation=val,
            max_retries=max_retries,
            clock=clock,
            actor=actor,
            terminal=bool(pin),
        )

    # The card names the pin the boot must serve. A recipe that does not carry it
    # would boot the old pin and only fail much later, at the ship gate.
    if pin and recipe_abs is not None and recipe_abs.is_file():
        if not repin.pin_present(recipe_abs.read_text(encoding="utf-8", errors="replace"), pin):
            db.finish_stage_run(
                run.id,
                status="failed",
                cost_usd=omp_res.cost_usd,
                tokens_in=omp_res.tokens_in,
                tokens_out=omp_res.tokens_out,
                model=omp_res.model,
                provider=omp_res.provider,
                output={"omp": payload, "validation": val.to_dict(), "pin": pin},
                log_path=omp_res.transcript_path,
                error_class="repin_pin_not_applied",
                error_detail=f"{recipe_path} does not carry {pin['to']}"[:400],
                actor=actor,
            )
            return _handle_preprod_failure(
                db,
                item,
                err_sig="repin-pin-not-applied",
                detail=(
                    f"[repin-pin-not-applied] {recipe_path} does not carry the "
                    f"card's pin {pin.get('field') or 'value'}={pin['to']}; the boot "
                    "would serve the old pin"
                ),
                validation=val,
                max_retries=max_retries,
                clock=clock,
                actor=actor,
            )

    # A supersede link claims this arm replaces another one; the boot must serve
    # the id the link names or the swap would retire a live name and serve a
    # different one. Refuse the link, not the card: nothing is spent on a boot.
    supersede_refusal: dict[str, str] | None = None
    if link is not None and recipe_abs is not None and recipe_abs.is_file():
        authored_served = recipe_index.served_name_of(
            recipe_abs.read_text(encoding="utf-8", errors="replace")
        )
        if served_key(authored_served) != served_key(link["served_model_name"]):
            supersede_refusal = {
                "reason": "served_mismatch",
                "detail": (
                    f"{recipe_path} serves {authored_served or 'no served_model_name'!r}; "
                    f"the link names {link['served_model_name']!r}"
                ),
            }
            db.append_event(
                "item",
                item.id,
                "item.supersede_refused",
                actor=actor,
                payload=supersede_refusal,
            )

    # 4. Commit validated artifacts to autofactory/<item-id> inside isolated clone.
    paths_to_commit = [recipe_path, *mod_paths]
    if payload.get("dockerfile_path"):
        paths_to_commit.append(str(payload["dockerfile_path"]).strip())
    changed_files = ws.changed_paths(paths_to_commit)
    commit_sha = ws.commit_and_push(
        paths=paths_to_commit,
        message=authoring_commit(
            item_id=item.id,
            recipe_path=recipe_path,
            title=item.title,
            validation=(
                f"`validate_artifacts` passed on the authored tree "
                f"({len(val.warnings)} warnings, {len(val.suggestions)} suggestions): spec "
                f"match, `sparkrun recipe validate --json`, `run -n` render, `bash -n`, "
                f"`py_compile` and the tracked-text hygiene scan."
            ),
            mod_paths=mod_paths,
            dockerfile_path=str(payload.get("dockerfile_path") or ""),
        ),
        push=push_branch,
    )

    db.finish_stage_run(
        run.id,
        status="succeeded",
        cost_usd=omp_res.cost_usd,
        tokens_in=omp_res.tokens_in,
        tokens_out=omp_res.tokens_out,
        model=omp_res.model,
        provider=omp_res.provider,
        output={"omp": payload, "validation": val.to_dict(), "commit_sha": commit_sha},
        log_path=omp_res.transcript_path,
        actor=actor,
    )

    next_spec = dict(item.spec)
    next_spec.pop("last_validation_errors", None)
    if supersede_refusal is not None:
        # The card lands unlinked: the link is dropped and the refusal kept as
        # evidence, so a retry ships the arm as a plain addition.
        next_spec.pop(SUPERSEDES_KEY, None)
        next_spec[SUPERSEDE_REFUSED_KEY] = supersede_refusal
    next_spec["workspace_path"] = str(ws.path)
    next_spec["commit_sha"] = commit_sha
    next_spec["changed_files"] = changed_files
    next_spec["mod_paths"] = list(mod_paths)
    if retest is not None:
        next_spec["retest"] = retest

    advanced = db.transition_item(
        item.id,
        to_stage=Stage.PERFORMANCE_ASSESSMENT,
        to_status=ItemStatus.QUEUED,
        expected_version=item.version,
        updates={
            "recipe_path": recipe_path,
            "pr_branch": ws.branch_name,
            "retry_count": 0,
            "last_error_sig": "",
            "next_retry_at": 0.0,
            "spec": next_spec,
        },
        actor=actor,
        reason=f"pre_production validated {recipe_path} ({commit_sha[:10]})",
    )
    return PreProdStageResult(
        ok=True,
        item=advanced,
        validation=val,
        commit_sha=commit_sha,
        workspace_path=str(ws.path),
    )


def _handle_preprod_failure(
    db: FactoryDB,
    item: Item,
    *,
    err_sig: str,
    detail: str,
    validation: WorkspaceValidationResult | None,
    max_retries: int,
    clock: Callable[[], float],
    actor: str,
    terminal: bool = False,
) -> PreProdStageResult:
    new_retries = min(item.retry_count + 1, max_retries)
    same_error = bool(item.last_error_sig) and item.last_error_sig == err_sig
    next_spec = dict(item.spec)
    if validation is not None:
        next_spec["last_validation_errors"] = [e.to_dict() for e in validation.errors]
    pin = repin.pin_of(item)
    if terminal and validation is not None and validation.errors:
        # A pinned recipe that fails validation will not be fixed by re-running
        # the same turn: record the parsed error on the card and let the runtime
        # put it in troubleshooting, where the reason is visible.
        first = validation.errors[0]
        next_spec["repin"] = {
            **(next_spec.get("repin") if isinstance(next_spec.get("repin"), dict) else {}),
            "validation_failure": {
                "error_code": first.code,
                "path": first.path,
                "line": first.line,
                "summary": first.summary[:300],
                **({"pin": pin} if pin else {}),
            },
        }

    if terminal or new_retries >= max_retries or (same_error and new_retries >= 2):
        updated = db.update_item(
            item.id,
            expected_version=item.version,
            retry_count=new_retries,
            last_error_sig=err_sig,
            spec=next_spec,
            actor=actor,
        )
        return PreProdStageResult(
            ok=False,
            item=db.get_item(item.id) or updated,
            validation=validation,
            error=detail,
            detail=detail,
            exec_status="validation_failed",
        )

    backoff = BACKOFF_LADDER_S[min(new_retries - 1, len(BACKOFF_LADDER_S) - 1)]
    requeued = db.transition_item(
        item.id,
        to_status=ItemStatus.QUEUED,
        expected_version=item.version,
        updates={
            "retry_count": new_retries,
            "last_error_sig": err_sig,
            "next_retry_at": clock() + backoff,
            "spec": next_spec,
        },
        actor=actor,
        reason=f"pre_production retry {new_retries}/{max_retries} scheduled in {backoff:.0f}s",
    )
    return PreProdStageResult(ok=False, item=requeued, validation=validation, error=detail)

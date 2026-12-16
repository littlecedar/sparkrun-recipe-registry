"""Stage 2: Fit Assessment — deterministic HF checkpoint inspection + bounded ``omp`` GB10 analysis.

Opens ``license_unlock`` whenever a candidate carries a gated, non-commercial,
restricted, or unknown license, and opens ``post_fit`` for viable candidates
before any cluster spend or BeeGFS download occurs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Callable
import urllib.error
import urllib.request

from autofactory import repin, repin_ingest
from autofactory.pipeline import stage_run_progress
from autofactory.db import FactoryDB
from autofactory.models import (
    Gate,
    GateType,
    Item,
    ItemKind,
    ItemStatus,
    LicenseStatus,
    RunnerKind,
    Stage,
)
from autofactory.omp_runner import OmpRunner


PERMISSIVE_LICENSES = frozenset(
    {
        "apache-2.0",
        "mit",
        "bsd-2-clause",
        "bsd-3-clause",
        "isc",
        "cc0-1.0",
        "unlicense",
        "mpl-2.0",
    }
)


@dataclass(frozen=True)
class HFCheckpointInfo:
    model_repo: str
    revision: str
    total_size_bytes: int | None
    gated: bool
    license_name: str
    license_status: LicenseStatus
    architectures: tuple[str, ...] = ()
    detail: str = ""
    requires_remote_code: bool = False
    tool_call_parser: str = ""
    # The Hub's whole-repo ``usedStorage``; the fallback size when the
    # safetensors index is absent (8,832,598,582 bytes on a live repo).
    used_storage_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_repo": self.model_repo,
            "revision": self.revision,
            "total_size_bytes": self.total_size_bytes,
            "total_size_gib": round(self.total_size_bytes / (1024**3), 2)
            if self.total_size_bytes is not None
            else None,
            "used_storage_bytes": self.used_storage_bytes,
            "gated": self.gated,
            "license_name": self.license_name,
            "license_status": self.license_status.value,
            "architectures": list(self.architectures),
            "detail": self.detail,
            "requires_remote_code": self.requires_remote_code,
            "tool_call_parser": self.tool_call_parser,
        }


def classify_license_status(license_name: str, *, gated: bool) -> LicenseStatus:
    if gated:
        return LicenseStatus.GATED
    norm = license_name.strip().lower()
    if not norm or norm in {"unknown", "other"}:
        return LicenseStatus.UNKNOWN
    if norm in PERMISSIVE_LICENSES:
        return LicenseStatus.PERMISSIVE
    if "non-commercial" in norm or "noncommercial" in norm or "nc" in norm.split("-") or "research" in norm:
        return LicenseStatus.NON_COMMERCIAL
    return LicenseStatus.RESTRICTED


def _unknown_hf_info(model_repo: str, revision: str, detail: str) -> HFCheckpointInfo:
    return HFCheckpointInfo(
        model_repo=model_repo,
        revision=revision,
        total_size_bytes=None,
        gated=False,
        license_name="unknown",
        license_status=LicenseStatus.UNKNOWN,
        detail=detail,
    )


_REMOTE_CODE_CONFIGS = (
    "preprocessor_config.json",
    "processor_config.json",
    "video_preprocessor_config.json",
)


def _hf_requires_remote_code(model_repo: str, rev_ref: str, config: dict[str, Any]) -> bool:
    """True when a hub config declares ``auto_map``, i.e. the checkpoint ships custom code."""
    if config.get("auto_map"):
        return True
    for name in _REMOTE_CODE_CONFIGS:
        url = f"https://huggingface.co/{model_repo}/resolve/{rev_ref}/{name}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=10.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and data.get("auto_map"):
            return True
    return False


_TOOL_TEMPLATE_FILES = (
    "tokenizer_config.json",
    "chat_template.jinja",
    "tokenizer-compat/chat_template.jinja",
)


def _hf_tool_call_parser(model_repo: str, rev_ref: str, model_type: str) -> str:
    """Name the vLLM tool-call parser when the checkpoint's chat template emits calls.

    The template is the ground truth for the wire format; the model type only
    picks between parsers that read the same family of markup.
    """
    templates: list[str] = []
    for name in _TOOL_TEMPLATE_FILES:
        url = f"https://huggingface.co/{model_repo}/resolve/{rev_ref}/{name}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=10.0) as resp:
                text = resp.read().decode("utf-8")
        except Exception:
            continue
        if name.endswith(".json"):
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            template = data.get("chat_template")
            if isinstance(template, str):
                templates.append(template)
            elif isinstance(template, list):
                templates.extend(
                    str(entry.get("template") or "")
                    for entry in template
                    if isinstance(entry, dict)
                )
        else:
            templates.append(text)
        joined = "\n".join(templates)
        if "<tool_call" in joined:
            break
    joined = "\n".join(templates)
    minicpm5 = (
        model_type.startswith("minicpm5")
        and "<function" in joined
        and "<param" in joined
    )
    if "<tool_call" not in joined and not minicpm5:
        return ""
    if "<function=" in joined and "<parameter=" in joined:
        # Qwen's XML tool-call format; Qwen4 reads it with its own parser.
        return "qwen4" if model_type.startswith("qwen4") else "qwen3_xml"
    if '"name"' in joined and model_type.startswith("qwen"):
        return "hermes"
    if minicpm5:
        # MiniCPM5's template emits `<function name=...`/`<param name=...` with
        # no `<tool_call` wrapper; vLLM registers this parser as `minicpm5`.
        return "minicpm5"
    return ""


def default_hf_inspector(model_repo: str, revision: str = "") -> HFCheckpointInfo:
    """Fetch HF Hub API metadata + ``model.safetensors.index.json`` ``total_size``."""
    if not model_repo.strip():
        return _unknown_hf_info(model_repo, revision, "no Hugging Face repo configured for this item")
    base_url = f"https://huggingface.co/api/models/{model_repo}"
    if revision:
        base_url = f"{base_url}/revision/{revision}"
    req = urllib.request.Request(base_url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return _unknown_hf_info(model_repo, revision, f"HF API fetch failed: {exc}")

    if not isinstance(meta, dict):
        return _unknown_hf_info(
            model_repo,
            revision,
            f"HF API returned a JSON {type(meta).__name__}, not a model object",
        )

    sha = str(meta.get("sha") or revision or "")
    rev_ref = sha or "main"
    gated = bool(meta.get("gated"))
    card = meta.get("cardData") if isinstance(meta.get("cardData"), dict) else {}
    lic_name = str(card.get("license") or meta.get("license") or "unknown")
    lic_status = classify_license_status(lic_name, gated=gated)
    cfg = meta.get("config") if isinstance(meta.get("config"), dict) else {}
    archs = tuple(str(a) for a in (cfg.get("architectures") or []) if isinstance(a, str))
    requires_remote_code = _hf_requires_remote_code(model_repo, rev_ref, cfg)
    tool_call_parser = _hf_tool_call_parser(
        model_repo, rev_ref, str(cfg.get("model_type") or "")
    )

    total_bytes: int | None = None
    used_storage = meta.get("usedStorage")
    used_storage_bytes = (
        int(used_storage)
        if isinstance(used_storage, int) and not isinstance(used_storage, bool) and used_storage > 0
        else None
    )
    st = meta.get("safetensors")
    if isinstance(st, dict) and isinstance(st.get("total"), int):
        # Some HF responses carry safetensors.total parameter count; prefer index metadata.total_size.
        pass
    # Try fetching model.safetensors.index.json for exact weight bytes.
    idx_url = f"https://huggingface.co/{model_repo}/resolve/{rev_ref}/model.safetensors.index.json"
    try:
        with urllib.request.urlopen(urllib.request.Request(idx_url), timeout=30.0) as resp:
            idx_data = json.loads(resp.read().decode("utf-8"))
            ts = (idx_data.get("metadata") or {}).get("total_size")
            if isinstance(ts, int) and ts > 0:
                total_bytes = ts
    except Exception:
        pass

    return HFCheckpointInfo(
        model_repo=model_repo,
        revision=sha,
        total_size_bytes=total_bytes,
        gated=gated,
        license_name=lic_name,
        license_status=lic_status,
        architectures=archs,
        requires_remote_code=requires_remote_code,
        tool_call_parser=tool_call_parser,
        used_storage_bytes=used_storage_bytes,
    )


@dataclass(frozen=True)
class FitStageResult:
    ok: bool
    item: Item
    fit_verdict: str = ""
    opened_gates: tuple[Gate, ...] = ()
    error: str = ""


def run_fit_stage(
    db: FactoryDB,
    omp: OmpRunner,
    item: Item,
    *,
    repo_dir: Path,
    transcript_dir: Path,
    hf_inspector: Callable[[str, str], HFCheckpointInfo] = default_hf_inspector,
    actor: str = "fit",
) -> FitStageResult:
    """Run deterministic HF inspection + bounded ``omp`` Fit analysis and open required gates."""
    if item.kind is ItemKind.REPIN:
        # Drift alone never measures: a card without a trigger retires here,
        # before any turn or boot spends the allowance.
        code = repin.trigger_error(item)
        if code:
            detail = repin.trigger_detail(code)
            repin_ingest.retire_repin_card(
                db, item, code=code, detail=detail,
                note=f"no re-pin proposal: {detail}",
                trigger=repin.trigger_of(item), actor=actor,
            )
            return FitStageResult(
                ok=True, item=db.get_item(item.id) or item, fit_verdict="no"
            )
    attempt = item.retry_count + 1
    run_id = db.new_run_id()
    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.FIT_ASSESSMENT,
        attempt=attempt,
        runner_kind=RunnerKind.OMP,
        run_id=run_id,
        log_path=str(omp.transcript_path("fit", run_id, transcript_dir)),
        actor=actor,
    )
    hf_info = hf_inspector(item.model_repo, item.model_revision)
    context = {
        "item": {
            "id": item.id,
            "kind": item.kind.value,
            "title": item.title,
            "model_repo": item.model_repo,
            "model_revision": hf_info.revision or item.model_revision,
            "runtime_name": item.runtime_name,
            "spec": item.spec,
        },
        "hf_checkpoint": hf_info.to_dict(),
    }
    if item.kind is ItemKind.REPIN:
        context["repin"] = {"pin": repin.pin_of(item), "recipe_path": item.recipe_path}

    omp_res = omp.run_stage(
        "fit",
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
        return FitStageResult(ok=False, item=item, error=f"{omp_res.error_class}: {omp_res.error_detail}")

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

    # Combine deterministic HF license classification with agent classification (fail closed).
    det_lic = hf_info.license_status
    agent_lic = LicenseStatus(payload["license_status"])
    effective_lic = det_lic if det_lic is not LicenseStatus.PERMISSIVE else agent_lic

    updates: dict[str, Any] = {
        "model_revision": hf_info.revision or item.model_revision,
        "target_lane": payload["target_lane"],
        "runtime_name": payload["proposed_runtime"],
        "node_cost": int(payload["node_cost"]),
        "tp": int(payload["tp"]),
        "pp": int(payload["pp"]),
        "memory_risky": bool(payload["memory_risky"]) or int(payload["node_cost"]) >= 4,
        "license_status": effective_lic,
        "estimate_h": float(payload["estimate_h"]),
        "fit": {**payload, "hf_checkpoint": hf_info.to_dict()},
    }

    fit_verdict = str(payload["fit"])
    resolved_pin = repin.pin_of(item) if item.kind is ItemKind.REPIN else None
    if fit_verdict == "no" and resolved_pin is None:
        retired = db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=item.version,
            updates=updates,
            actor=actor,
            reason=f"fit_assessment rejected: {payload['rationale'][:160]}",
        )
        return FitStageResult(ok=True, item=retired, fit_verdict="no")
    if fit_verdict == "no":
        # A re-pin card is judged on whether its pin resolves; the pre-production
        # boot, not the Fit verdict, proves the new pin boots.
        fit_verdict = "conditional"
        updates["fit"] = {
            **updates["fit"],
            "agent_fit": "no",
            "repin_rule": "resolved_pin",
        }

    updated = db.update_item(item.id, expected_version=item.version, actor=actor, **updates)
    if item.kind is ItemKind.REPIN:
        # A verified CVSS>7 security re-pin needs the operator's plain-language
        # authorization before any boot; the card names the CVE, score and recipe.
        needed = repin.authorization_needed(db, updated)
        if needed is not None:
            gate = repin.route_security_to_resolver(
                db, updated, needed[0], needed[1], actor=actor
            )
            refreshed = db.get_item(item.id) or updated
            return FitStageResult(
                ok=True, item=refreshed, fit_verdict=fit_verdict,
                opened_gates=(gate,),
            )
    gates: list[Gate] = []

    db.append_event(
        "item",
        item.id,
        "fit.verdict",
        actor=actor,
        payload={
            "fit": fit_verdict,
            "target_lane": updated.target_lane,
            "node_cost": updated.node_cost,
            "tp": updated.tp,
            "pp": updated.pp,
            "memory_risky": updated.memory_risky,
            "needs_download": bool(payload["needs_download"]),
            "needs_container_build": bool(payload["needs_container_build"]),
            "rationale": payload["rationale"],
            "license_status": effective_lic.value,
            "hf_checkpoint": hf_info.to_dict(),
        },
    )

    if updated.model_repo and effective_lic is not LicenseStatus.PERMISSIVE:
        g_lic = db.open_gate(
            item.id,
            GateType.LICENSE_UNLOCK,
            summary=(
                f"License approval required ({effective_lic.value}) for "
                f"{updated.model_repo}: {hf_info.license_name}"
            )[:300],
            details={
                "license_status": effective_lic.value,
                "license_name": hf_info.license_name,
                "gated": hf_info.gated,
                "license_notes": payload.get("license_notes", ""),
                "decision_kind": "license",
                "boundary": "license",
                "requires_owner_authority": True,
                "question": "Accept the license terms for this model?",
            },
            actor=actor,
            pause_item=True,
        )
        if g_lic is not None:
            gates.append(g_lic)

    if gates:
        refreshed = db.get_item(item.id) or updated
        return FitStageResult(
            ok=True, item=refreshed, fit_verdict=fit_verdict, opened_gates=tuple(gates)
        )
    advanced = db.transition_item(
        item.id,
        to_stage=Stage.PRE_PRODUCTION,
        to_status=ItemStatus.QUEUED,
        expected_version=updated.version,
        actor=actor,
        reason=f"fit verdict {fit_verdict}: advanced to pre-production"[:300],
    )
    return FitStageResult(
        ok=True, item=advanced, fit_verdict=fit_verdict, opened_gates=()
    )

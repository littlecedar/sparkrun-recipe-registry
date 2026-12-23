"""Deterministic asset acquisition: one card per checkpoint or container image.

Consumers that discover a missing asset (support boot probe, support authoring
requirements, production preprod/perf preflight) call ``ensure_asset_for_consumer``.
That creates or dedups a production ``asset`` card and links it as a blocker
``asset -> consumer``. The scheduler runs the asset card through
``run_asset_stage``: probe, owner approval on the card, acquire, verify, done.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.recipe_index import (
    capability_of_candidate,
    checkpoints_in_text,
    normalize_runtime,
)
from autofactory.models import (
    AssetAcquisitionError,
    ConflictError,
    Gate,
    GateStatus,
    GateType,
    Item,
    ItemStatus,
    LicenseStatus,
    Stage,
    classify_download_failure,
    model_card_url,
    redact_secrets,
)

DOWNLOADABLE_SNAPSHOT_STATUSES: frozenset[str] = frozenset({"missing", "corrupt"})
OWNER_HELD_REQUIREMENT_KINDS: frozenset[str] = frozenset(
    {"access", "credential", "credentials", "license", "licence", "licensing"}
)


class MissingAssetIdentity(ValueError):
    """The asset cannot be keyed: a download needs both repo and revision."""


@dataclass(frozen=True)
class AssetEnsureResult:
    asset: Item
    created: bool = False
    satisfied: bool = False
    rejected: bool = False
    gate: Gate | None = None


@dataclass(frozen=True)
class AssetStageResult:
    ok: bool
    item: Item
    gate: Gate | None = None
    error: str = ""
    detail: str = ""
    error_class: str = ""
    exec_status: str = ""
    run_id: str = ""


def normalize_model_repo(value: str) -> str:
    """The bare HF repo id, dropping a llama.cpp ``repo:tier`` selector."""
    return str(value or "").strip().split(":", 1)[0].strip()


def positive_size_bytes(value: Any) -> int | None:
    """A usable byte count, or None; booleans and non-positive values are unknown."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def resolve_download_size(
    model_repo: str,
    model_revision: str,
    inspector: Callable[[str, str], Any] | None,
) -> int | None:
    """Resolve checkpoint bytes from HF metadata; None fails closed at admission."""
    repo = normalize_model_repo(model_repo)
    revision = str(model_revision or "").strip()
    if not repo or not revision or inspector is None:
        return None
    try:
        info = inspector(repo, revision)
    except Exception:  # noqa: BLE001 - an unreadable metadata lookup is unknown size
        return None
    for attr in ("total_size_bytes", "used_storage_bytes"):
        size = positive_size_bytes(getattr(info, attr, None))
        if size is not None:
            return size
    return None


def download_key(model_repo: str, model_revision: str) -> str:
    repo = normalize_model_repo(model_repo)
    revision = str(model_revision or "").strip()
    if not repo or not revision:
        raise MissingAssetIdentity(
            f"download asset needs a non-empty model_repo and model_revision (got {repo!r}, {revision!r})"
        )
    return f"download:{repo}@{revision}"


def _dockerfile_content_hashes(repo_dir: Path) -> dict[str, str]:
    """Hashes of checkout Dockerfiles keyed by repo-relative posix path."""
    root = Path(repo_dir).resolve()
    hashes: dict[str, str] = {}
    for candidate in root.glob("**/Dockerfile*"):
        try:
            if not candidate.is_file():
                continue
            if not candidate.resolve().is_relative_to(root):
                continue
            relative = candidate.relative_to(root).as_posix()
            hashes[relative] = hashlib.sha256(candidate.read_bytes()).hexdigest()
        except OSError:
            continue
    return hashes


def build_requirement_identity(
    requirement: Mapping[str, Any] | str, *, repo_dir: Path | None = None
) -> dict[str, Any]:
    """Content identity for one build/pull requirement, independent of consumer.

    The base digest is the canonical BuildSpec (the legacy consumer-prefixed key
    suffix). When the Dockerfile exists in the checkout, its content hash is
    folded into the full digest so a changed Dockerfile is a new requirement;
    the base digest stays available for matching legacy cards.
    """
    from autofactory.containerbuild import BuildSpec

    if isinstance(requirement, str):
        canonical = requirement.strip()
        spec = None
        dockerfile = ""
        recipe_path = ""
    else:
        try:
            spec = BuildSpec.from_requirement(requirement)
            canonical = json.dumps(
                dataclasses.asdict(spec),
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            dockerfile = spec.dockerfile
            recipe_path = spec.recipe_path
        except Exception:
            payload = {
                str(k): v
                for k, v in requirement.items()
                if str(k) not in {"summary", "kind"}
            }
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), default=str
            )
            spec = None
            dockerfile = str(requirement.get("dockerfile") or "").strip()
            recipe_path = str(requirement.get("recipe_path") or "").strip()
    base_digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    dockerfile_sha256 = ""
    if isinstance(requirement, Mapping):
        dockerfile_sha256 = str(requirement.get("dockerfile_sha256") or "").strip()
    if not dockerfile_sha256 and repo_dir is not None and dockerfile:
        dockerfile_sha256 = _dockerfile_content_hashes(repo_dir).get(
            dockerfile.replace("\\", "/"), ""
        )
    digest = (
        hashlib.sha256(f"{canonical}\n{dockerfile_sha256}".encode("utf-8")).hexdigest()
        if dockerfile_sha256
        else base_digest
    )
    return {
        "key": f"build:{digest}",
        "digest": digest,
        "base_digest": base_digest,
        "dockerfile_sha256": dockerfile_sha256,
        "recipe_path": recipe_path,
        "spec": spec,
    }


def build_key(
    requirement: Mapping[str, Any] | str, *, repo_dir: Path | None = None
) -> str:
    """The canonical content-addressed key for a build requirement."""
    return str(build_requirement_identity(requirement, repo_dir=repo_dir)["key"])


def _requirement_text(requirement: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key, value in requirement.items():
        name = str(key)
        if name in {"kind", "summary"}:
            continue
        if isinstance(value, Mapping):
            for inner_key, inner_value in value.items():
                parts.append(f"{inner_key}={inner_value}")
        elif isinstance(value, (list, tuple)):
            parts.extend(str(entry) for entry in value)
        else:
            parts.append(f"{name}={value}")
    return " ".join(parts)


def _runtime_hint(text: str) -> str:
    low = str(text or "").lower()
    for token in ("vllm", "sglang", "aneda", "llamacpp", "llama.cpp", "flare-glp", "trtllm"):
        if re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", low):
            return normalize_runtime(token)
    return ""


def _glp_labels(text: str) -> set[str]:
    labels: set[str] = set()
    for match in re.finditer(r"(?i)\bglp[-_\s]?(?:l)?(\d+)\b", str(text or "")):
        labels.add(f"glp-{match.group(1)}")
    for match in re.finditer(r"(?i)\bglp[-_\s]?v(\d+(?:\.\d+)?)\b", str(text or "")):
        labels.add(f"glp-v{match.group(1)}")
    return labels


def validate_build_requirement(
    requirement: Mapping[str, Any],
    consumer: Item,
    *,
    repo_dir: Path | None = None,
) -> Any:
    """Validate one executable build requirement against its consumer card.

    Checks syntax via ``BuildSpec.from_requirement``, recipe_path existence
    (unless explicitly declared new), and model checkpoint, GLP vector and
    runtime consistency between the consumer's identity and the fit payload.
    """
    from autofactory.containerbuild import BuildSpec, ContainerBuildError

    spec = BuildSpec.from_requirement(requirement)
    recipe_path = spec.recipe_path
    if not recipe_path:
        raise ContainerBuildError(
            "build requirement needs recipe_path naming the arm it pins"
        )
    new_declared = any(
        bool(requirement.get(key))
        for key in (
            "new_recipe",
            "declare_new_recipe",
            "recipe_is_new",
            "recipe_path_new",
        )
    )
    if repo_dir is not None and not new_declared:
        candidate_path = Path(repo_dir) / recipe_path
        if not candidate_path.is_file():
            raise ContainerBuildError(
                f"recipe_path {recipe_path!r} does not exist in the checkout; "
                "fix the path or declare new_recipe: true"
            )
    req_text = _requirement_text(requirement)
    consumer_spec = consumer.spec if isinstance(consumer.spec, dict) else {}
    consumer_dict: dict[str, Any] = {
        "title": consumer.title,
        "model_repo": consumer.model_repo,
        "model_revision": consumer.model_revision,
        "runtime_name": consumer.runtime_name,
        "quantization": str(consumer_spec.get("quantization") or ""),
        "source_urls": list(consumer_spec.get("source_urls") or []),
        "existing_recipe": str(consumer_spec.get("existing_recipe") or ""),
        "why_not_duplicate": str(consumer_spec.get("why_not_duplicate") or ""),
        "rationale": str(consumer_spec.get("rationale") or ""),
    }
    consumer_cap = capability_of_candidate(consumer_dict)
    consumer_text = " ".join(
        str(consumer_dict.get(key) or "")
        for key in ("title", "model_repo", "rationale")
    )
    consumer_urls = " ".join(str(url) for url in consumer_dict.get("source_urls") or [])
    consumer_checkpoints = checkpoints_in_text(consumer_text + " " + consumer_urls)
    req_checkpoints = checkpoints_in_text(req_text)
    recipe_checkpoints = checkpoints_in_text(recipe_path)
    if consumer_checkpoints and req_checkpoints and not (
        consumer_checkpoints & req_checkpoints
    ):
        raise ContainerBuildError(
            "build requirement checkpoint mismatch: consumer names "
            f"{', '.join(sorted(consumer_checkpoints))} but requirement names "
            f"{', '.join(sorted(req_checkpoints))}"
        )
    for key, value in requirement.get("build_args", {}).items() if isinstance(requirement.get("build_args"), Mapping) else []:
        name = str(key).upper()
        if name in {"MODEL_NAME", "MODEL", "MODEL_REPO", "MODEL_ID", "HF_REPO", "MODEL_PATH"}:
            arg_text = str(value or "")
            arg_checkpoints = checkpoints_in_text(arg_text)
            if consumer_checkpoints and not arg_checkpoints:
                raise ContainerBuildError(
                    f"build arg {key}={arg_text!r} names no checkpoint while the "
                    f"consumer names {', '.join(sorted(consumer_checkpoints))}"
                )
            if (
                consumer_checkpoints
                and arg_checkpoints
                and not (consumer_checkpoints & arg_checkpoints)
            ):
                raise ContainerBuildError(
                    f"build arg {key}={arg_text!r} checkpoint "
                    f"{', '.join(sorted(arg_checkpoints))} contradicts consumer "
                    f"{', '.join(sorted(consumer_checkpoints))}"
                )
            if recipe_checkpoints and not arg_checkpoints:
                raise ContainerBuildError(
                    f"build arg {key}={arg_text!r} names no checkpoint while "
                    f"recipe_path {recipe_path!r} names "
                    f"{', '.join(sorted(recipe_checkpoints))}"
                )
            if (
                recipe_checkpoints
                and arg_checkpoints
                and not (recipe_checkpoints & arg_checkpoints)
            ):
                raise ContainerBuildError(
                    f"build arg {key}={arg_text!r} checkpoint "
                    f"{', '.join(sorted(arg_checkpoints))} contradicts recipe_path "
                    f"{', '.join(sorted(recipe_checkpoints))}"
                )
    consumer_label = consumer_cap.vector_label
    req_labels = _glp_labels(req_text)
    if consumer_label and req_labels and consumer_label not in req_labels:
        raise ContainerBuildError(
            f"build requirement vector {', '.join(sorted(req_labels))} contradicts "
            f"consumer vector {consumer_label}"
        )
    consumer_runtime = normalize_runtime(
        str(consumer.runtime_name or "")
        or str(consumer_spec.get("runtime") or "")
    )
    req_runtime = normalize_runtime(
        str(requirement.get("runtime") or "") or _runtime_hint(req_text)
    )
    if consumer_runtime and req_runtime and consumer_runtime != req_runtime:
        raise ContainerBuildError(
            f"build requirement runtime {req_runtime} contradicts consumer runtime "
            f"{consumer_runtime}"
        )
    return spec


def missing_asset_from_preflight(exec_res: Any) -> bool:
    """True when a preflight failed only because the checkpoint is absent/corrupt."""
    preflight = getattr(exec_res, "preflight", None)
    if getattr(exec_res, "status", "") != "preflight_failed" or preflight is None:
        return False
    if getattr(preflight, "status", "") != "cache_unhealthy":
        return False
    snaps = list(getattr(preflight, "snapshots", ()) or ())
    bad = [snap for snap in snaps if not getattr(snap, "ok", False)]
    return bool(bad) and all(
        getattr(snap, "status", "") in DOWNLOADABLE_SNAPSHOT_STATUSES for snap in bad
    )


def build_requirements_for_asset(
    info: Any, item: Item, *, repo_dir: Path | None = None
) -> list[dict[str, Any]]:
    """Structured ``kind: build`` requirements carried by a checker result or fit."""
    from autofactory.containerbuild import ContainerBuildError

    details = getattr(info, "details", None) or {}
    for key in ("build", "builds", "requirements"):
        value = details.get(key)
        if isinstance(value, dict):
            value = [value]
        if isinstance(value, list):
            found = [
                dict(entry)
                for entry in value
                if isinstance(entry, dict)
                and str(entry.get("kind") or "").strip().lower() == "build"
            ]
            if found:
                for entry in found:
                    entry.setdefault("kind", "build")
                    validate_build_requirement(entry, item, repo_dir=repo_dir)
                return found
    fit = item.fit if isinstance(item.fit, dict) else {}
    for key in ("container_build", "container_builds"):
        value = fit.get(key)
        if isinstance(value, dict):
            entry = {**value, "kind": "build"}
            validate_build_requirement(entry, item, repo_dir=repo_dir)
            return [entry]
        if isinstance(value, list) and value:
            entries = [
                {**entry, "kind": "build"}
                for entry in value
                if isinstance(entry, dict)
            ]
            for entry in entries:
                validate_build_requirement(entry, item, repo_dir=repo_dir)
            return entries
    raise ContainerBuildError(
        "the fit assessment marked this item as needing a container build but no "
        "structured requirement exists; record container_build={package, dockerfile, "
        "tag, recipe_path} on the fit payload or the asset gate"
    )


def _asset_block(item: Item) -> dict[str, Any]:
    spec = item.spec if isinstance(item.spec, dict) else {}
    raw = spec.get("asset")
    return dict(raw) if isinstance(raw, dict) else {}


def _rejection_gate(db: FactoryDB, asset: Item) -> Gate | None:
    """The newest owner rejection on an asset card that was not voided."""
    rejected: list[Gate] = []
    for gate in db.list_gates(item_id=asset.id):
        if gate.status is not GateStatus.REJECTED:
            continue
        details = gate.details if isinstance(gate.details, dict) else {}
        if details.get("voided"):
            continue
        if (
            gates.classify_gate(gate) == "owner"
            or gate.gate_type
            in (GateType.ASSET_ACQUISITION, GateType.LICENSE_UNLOCK)
        ):
            rejected.append(gate)
    if not rejected:
        return None
    rejected.sort(key=lambda g: (g.resolved_at or "", g.requested_at or "", g.id))
    return rejected[-1]


def _rejected_kind(asset: Item, gate: Gate) -> str:
    details = gate.details if isinstance(gate.details, dict) else {}
    for key in ("decision_kind", "rejected_kind", "kind", "boundary"):
        value = str(details.get(key) or "").strip().lower()
        if value in {"download", "build", "pull", "license", "access"}:
            return value
    kinds = [
        str(entry.get("kind") or "").strip().lower()
        for entry in (details.get("requirements") or [])
        if isinstance(entry, Mapping)
    ]
    if "build" in kinds:
        return "build"
    if "download" in kinds:
        return "download"
    if gate.gate_type is GateType.LICENSE_UNLOCK:
        return "license"
    return str(_asset_block(asset).get("kind") or "asset")


def _rejection_note(gate: Gate) -> str:
    details = gate.details if isinstance(gate.details, dict) else {}
    note = (
        gate.decision_note
        or str(details.get("rejection_note") or "")
        or str(details.get("note") or "")
    )
    return " ".join(str(note or "").split()) or "no reason recorded"


def _live_owner_gate(db: FactoryDB, item_id: str) -> Gate | None:
    for status in (GateStatus.PENDING, GateStatus.DEFERRED):
        for gate in db.list_gates(item_id=item_id, status=status):
            if gates.classify_gate(gate) == "owner":
                return gate
    return None


def _open_rejection_gate(
    db: FactoryDB,
    consumer: Item,
    asset: Item,
    rejection: Gate,
    *,
    actor: str,
) -> Gate | None:
    live = _live_owner_gate(db, consumer.id)
    if live is not None:
        return live
    asset_block = _asset_block(asset)
    key = str(asset_block.get("key") or "")
    rejected_kind = _rejected_kind(asset, rejection)
    note = _rejection_note(rejection)
    root_cause = (
        f"Asset acquisition {key!r} ({rejected_kind}) for {asset.title!r} "
        f"(asset card {asset.id}) was rejected by the owner: {note}"
    )
    summary = f"Asset rejected ({rejected_kind}): {key}"[:300]
    details = {
        "stage": consumer.stage.value,
        "boundary": "spend",
        "decision_kind": "spend",
        "requires_owner_authority": True,
        "support_class": "owner",
        "root_cause": root_cause[:2000],
        "asset_key": key,
        "asset_item_id": asset.id,
        "asset_title": asset.title,
        "rejected_kind": rejected_kind,
        "rejected_gate_id": rejection.id,
        "owner_rejection_note": note[:2000],
        "question": "How should this card proceed after the asset acquisition was rejected?",
        "on_approval": "Retry the asset acquisition or choose another asset.",
        "requirements": [{"kind": "spend", "summary": root_cause[:300]}],
        "items": [{"kind": "spend", "summary": root_cause[:300]}],
    }
    gate = db.open_gate(
        consumer.id,
        GateType.FAILURE_TRIAGE,
        summary,
        details=details,
        actor=actor,
        pause_item=True,
        force_pending=True,
    )
    if gate is not None:
        db.append_event(
            "item",
            consumer.id,
            "asset.acquisition_rejected",
            actor=actor,
            payload={
                "asset_item_id": asset.id,
                "asset_key": key,
                "rejected_kind": rejected_kind,
                "root_cause": root_cause[:2000],
                "gate_id": gate.id,
            },
        )
    return gate


def _propagate_rejection(
    db: FactoryDB,
    asset: Item,
    rejection: Gate,
    *,
    extra_consumers: Iterable[Item],
    actor: str,
) -> dict[str, Gate | None]:
    """Give every live consumer of a rejected asset exactly one owner gate."""
    consumers: dict[str, Item] = {}
    for consumer in extra_consumers:
        if consumer is not None:
            consumers[consumer.id] = consumer
    for consumer in db.list_asset_consumers(asset.id):
        consumers.setdefault(consumer.id, consumer)
    created: dict[str, Gate | None] = {}
    for cid, consumer in consumers.items():
        fresh = db.get_item(cid)
        if fresh is None:
            continue
        if fresh.stage in (Stage.DONE, Stage.RETIRED):
            continue
        created[cid] = _open_rejection_gate(db, fresh, asset, rejection, actor=actor)
    return created


def _absorb_legacy_gates(
    db: FactoryDB, consumer: Item, asset: Item, *, actor: str
) -> Item:
    legacy = list(
        db.list_gates(
            item_id=consumer.id,
            gate_type=GateType.ASSET_ACQUISITION,
            status=GateStatus.PENDING,
        )
    ) + list(
        db.list_gates(
            item_id=consumer.id,
            gate_type=GateType.ASSET_ACQUISITION,
            status=GateStatus.DEFERRED,
        )
    )
    if not legacy:
        return asset
    fresh = db.get_item(asset.id) or asset
    spec = dict(fresh.spec or {})
    block = dict(spec.get("asset") or {})
    recorded = list(block.get("legacy_gates") or [])
    for gate in legacy:
        details = {
            key: value
            for key, value in (gate.details or {}).items()
            if key not in {"agent_handling", "voided"}
        }
        recorded.append({"gate_id": gate.id, "details": details})
        if isinstance(details.get("supersede"), dict) and "supersede" not in block:
            block["supersede"] = details["supersede"]
    block["legacy_gates"] = recorded[-10:]
    spec["asset"] = block
    asset = db.update_item(
        fresh.id, expected_version=fresh.version, spec=spec, actor=actor
    )
    for gate in legacy:
        db.void_gate(
            gate.id,
            reason=f"superseded by asset acquisition {asset.id}",
            actor=actor,
            superseded_by=asset.id,
        )
    return asset


def ensure_asset_for_consumer(
    db: FactoryDB,
    consumer: Item,
    *,
    kind: str,
    requirements: list[dict[str, Any]] | None = None,
    model_repo: str = "",
    model_revision: str = "",
    snapshot_path: str = "",
    extra_spec: dict[str, Any] | None = None,
    priority_tier: int = 1,
    actor: str = "system",
    repo_dir: Path | None = None,
) -> AssetEnsureResult:
    """Find or open the live asset card for this consumer's need and link it.

    Raises ``MissingAssetIdentity`` when a download has no repo/revision; the
    caller keeps its existing failure path instead of creating an unusable card.
    """
    clean_kind = str(kind or "").strip().lower()
    reqs = [dict(entry) for entry in (requirements or []) if isinstance(entry, Mapping)]
    build_identity: dict[str, Any] = {}
    if clean_kind == "download":
        key = download_key(model_repo, model_revision)
        title = f"Download checkpoint {normalize_model_repo(model_repo)}@{str(model_revision).strip()}"[:300]
        if not reqs:
            snapshot = f" into {snapshot_path}" if snapshot_path else ""
            reqs = [
                {
                    "kind": "download",
                    "summary": f"download {normalize_model_repo(model_repo)}@{str(model_revision).strip()}{snapshot}",
                }
            ]
    elif clean_kind in {"build", "pull"}:
        if not reqs:
            raise ValueError("a build asset needs its structured build requirement")
        for entry in reqs:
            if not str(entry.get("kind") or "").strip():
                entry["kind"] = "build"
        spec = validate_build_requirement(reqs[0], consumer, repo_dir=repo_dir)
        build_identity = build_requirement_identity(reqs[0], repo_dir=repo_dir)
        key = str(build_identity["key"])
        title = f"Build container image {spec.ref}"[:300]
    else:
        raise ValueError(f"unsupported asset kind {kind!r}")

    asset_block: dict[str, Any] = {
        "key": key,
        "kind": clean_kind,
        "requirements": reqs,
        "model_repo": normalize_model_repo(model_repo),
        "model_revision": str(model_revision or "").strip(),
        "snapshot_path": str(snapshot_path or "").strip(),
        "consumer_item_id": consumer.id,
    }
    if build_identity:
        asset_block.update(
            {
                "requirement_key": build_identity["key"],
                "requirement_digest": build_identity["digest"],
                "requirement_digest_base": build_identity["base_digest"],
            }
        )
        if build_identity.get("dockerfile_sha256"):
            asset_block["dockerfile_sha256"] = build_identity["dockerfile_sha256"]
    if clean_kind == "download":
        consumer_fit = consumer.fit if isinstance(consumer.fit, dict) else {}
        checkpoint = (
            consumer_fit.get("hf_checkpoint")
            if isinstance(consumer_fit.get("hf_checkpoint"), dict)
            else {}
        )
        size = positive_size_bytes(checkpoint.get("total_size_bytes"))
        if size is None:
            size = positive_size_bytes(checkpoint.get("used_storage_bytes"))
        if size is not None:
            asset_block["total_size_bytes"] = size
    extra = dict(extra_spec or {})
    if isinstance(extra.get("asset"), dict):
        asset_block.update(extra.pop("asset"))

    lookup_digests: set[str] = set()
    legacy_digests: set[str] = set()
    if build_identity:
        lookup_digests = {str(build_identity.get("digest") or "")} - {""}
        legacy_digests = {str(build_identity.get("base_digest") or "")} - {""}
    latest = db.find_latest_asset_for_requirement(
        keys={key}, digests=lookup_digests, legacy_digests=legacy_digests
    ) or db.find_latest_asset_item(key)
    if latest is not None and latest.stage is Stage.RETIRED:
        rejection = _rejection_gate(db, latest)
        if rejection is not None:
            gates_by_consumer = _propagate_rejection(
                db,
                latest,
                rejection,
                extra_consumers=[consumer],
                actor=actor,
            )
            return AssetEnsureResult(
                asset=latest,
                rejected=True,
                gate=gates_by_consumer.get(consumer.id),
            )
    if (
        latest is not None
        and latest.stage is Stage.DONE
        and clean_kind in {"build", "pull"}
    ):
        # Consumer-bound builds/pulls are satisfied by their done card; do not
        # open a second card on the next preprod/support dispatch.
        if consumer.id not in db.get_blocked(latest.id):
            db.add_dependency(latest.id, consumer.id, actor=actor)
        return AssetEnsureResult(asset=latest, satisfied=True)

    spec = {"asset": asset_block, "no_pr_reason": "asset acquisition; no repository change"}
    spec.update(extra)
    spec["asset"] = asset_block
    asset, created = db.ensure_asset_acquisition(
        consumer.id,
        key=key,
        title=title,
        spec=spec,
        model_repo=asset_block["model_repo"],
        model_revision=asset_block["model_revision"],
        priority_tier=priority_tier,
        actor=actor,
        requirement_key=str(build_identity.get("key") or ""),
        requirement_digest=str(build_identity.get("digest") or ""),
        requirement_digest_base=str(build_identity.get("base_digest") or ""),
    )
    asset = _absorb_legacy_gates(db, consumer, asset, actor=actor)
    return AssetEnsureResult(asset=db.get_item(asset.id) or asset, created=created)


def requeue_consumer_for_asset(
    db: FactoryDB,
    item: Item,
    *,
    asset_id: str,
    stage: Stage | None = None,
    actor: str = "system",
) -> Item:
    """Return a running consumer to QUEUED at its current stage without consuming an attempt."""
    current = db.get_item(item.id) or item
    if current.stage in (Stage.DONE, Stage.RETIRED):
        return current
    target_stage = stage or current.stage
    reason = f"waiting for asset acquisition {asset_id}"[:300]
    if current.status in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
        return db.transition_item(
            current.id,
            to_stage=target_stage,
            to_status=ItemStatus.QUEUED,
            expected_stage=current.stage,
            expected_status=current.status,
            expected_version=current.version,
            updates={"next_retry_at": 0.0},
            actor=actor,
            reason=reason,
        )
    if current.status is ItemStatus.QUEUED:
        if target_stage is not current.stage:
            return current
        if current.next_retry_at:
            return db.update_item(
                current.id,
                expected_version=current.version,
                next_retry_at=0.0,
                actor=actor,
            )
        return current
    return current


# ----------------------------------------------------------------------
# Asset stage execution
# ----------------------------------------------------------------------


def _probe_state(info: Any) -> str:
    """Classify an asset checker result: ok, missing (downloadable), unavailable."""
    if info is None:
        return "unavailable"
    details = getattr(info, "details", None) or {}
    status = str(details.get("snapshot_status") or "").strip()
    if status in DOWNLOADABLE_SNAPSHOT_STATUSES:
        return "missing"
    if status in {"pool_unhealthy", "pool_reconnecting", "no_probe"}:
        return "unavailable"
    if status == "ok" or not bool(getattr(info, "needs_download", False)):
        return "ok"
    return "missing"


def _snapshot_summary(asset_block: dict[str, Any], state: str) -> str:
    key = str(asset_block.get("key") or "")
    snapshot = str(asset_block.get("snapshot_path") or "")
    suffix = f" ({snapshot})" if snapshot else ""
    return f"asset {key} snapshot {state}{suffix}"


def _finish_run(
    db: FactoryDB,
    run_id: str,
    *,
    status: str,
    output: dict[str, Any] | None = None,
    error_class: str = "",
    error_detail: str = "",
    actor: str,
) -> None:
    if not run_id:
        return
    try:
        db.finish_stage_run(
            run_id,
            status=status,
            output=output or {},
            error_class=error_class,
            error_detail=error_detail[:2000],
            actor=actor,
        )
    except Exception:  # noqa: BLE001 - ledger bookkeeping never blocks the outcome
        pass


def _asset_approved(db: FactoryDB, item_id: str) -> bool:
    for status in (GateStatus.APPROVED,):
        if db.list_gates(
            item_id=item_id, gate_type=GateType.ASSET_ACQUISITION, status=status
        ):
            return True
        if db.list_gates(
            item_id=item_id, gate_type=GateType.LICENSE_UNLOCK, status=status
        ):
            return True
    from autofactory.autonomy import auto_approved_decision

    return (
        auto_approved_decision(db, item_id, GateType.ASSET_ACQUISITION) is not None
    )


def _open_asset_approval_gate(
    db: FactoryDB,
    item: Item,
    asset_block: dict[str, Any],
    requirements: list[dict[str, Any]],
    *,
    needs_download: bool,
    needs_build: bool,
    actor: str,
) -> tuple[Gate | None, bool, bool]:
    """Open the owner gate on the asset card.

    Returns ``(gate, auto_approved, claimed)``: a gate when the owner must
    decide, or ``(None, True, True)`` when autonomy approved at creation and
    this handler claimed the queued card back to RUNNING.
    """
    key = str(asset_block.get("key") or "")
    decision = gates.requirement_decision(requirements)
    dkind = (
        decision.decision_kind
        if decision is not None
        else ("download" if needs_download else "build")
    )
    owner_held = any(
        str(req.get("kind") or "").strip().lower() in OWNER_HELD_REQUIREMENT_KINDS
        for req in requirements
    )
    boundary = "license" if owner_held else "spend"
    question = gates.owner_question(kind=dkind, requirements=requirements)
    summary = f"Approve asset acquisition for {item.title}: {key}"[:300]
    legacy = list(asset_block.get("legacy_gates") or [])
    details: dict[str, Any] = {
        "stage": Stage.ASSET_ACQUISITION.value,
        "asset_key": key,
        "asset_kind": str(asset_block.get("kind") or ""),
        "consumer_item_id": str(asset_block.get("consumer_item_id") or ""),
        "needs_download": needs_download,
        "needs_container_build": needs_build,
        "model_repo": str(asset_block.get("model_repo") or ""),
        "model_revision": str(asset_block.get("model_revision") or ""),
        "snapshot_path": str(asset_block.get("snapshot_path") or ""),
        "boundary": boundary,
        "decision_kind": dkind,
        "requirements": requirements,
        "items": requirements,
        "question": question,
    }
    if isinstance(asset_block.get("supersede"), dict):
        details["supersede"] = asset_block["supersede"]
    if legacy:
        details["legacy_gates"] = legacy
    gate = gates.open_gate(
        db,
        item.id,
        GateType.ASSET_ACQUISITION,
        summary,
        details=details,
        actor=actor,
        pause_item=True,
    )
    if gate is not None:
        return gate, False, False
    from autofactory.autonomy import auto_approved_decision

    auto = auto_approved_decision(db, item.id, GateType.ASSET_ACQUISITION)
    db.append_event(
        "item",
        item.id,
        "asset.approval",
        actor=actor,
        payload={
            "asset_key": key,
            "gate_type": GateType.ASSET_ACQUISITION.value,
            "decision_kind": dkind,
            "decision_class": ((auto or {}).get("payload") or {}).get("class") or "",
            "autonomy": True,
            "auto_event_id": (auto or {}).get("event_id"),
            "summary": summary,
        },
    )
    # A creation-time approval moves the item to QUEUED in the same transaction;
    # claim it back as RUNNING so the scheduler cannot dispatch a second copy
    # while this handler is still acquiring.
    current = db.get_item(item.id) or item
    if current.status is ItemStatus.QUEUED and current.stage is Stage.ASSET_ACQUISITION:
        try:
            db.transition_item(
                current.id,
                to_status=ItemStatus.RUNNING,
                expected_stage=current.stage,
                expected_status=ItemStatus.QUEUED,
                expected_version=current.version,
                actor=actor,
                reason="asset gate auto-approved; continuing acquisition",
            )
            return None, True, True
        except ConflictError:
            return None, True, False
    # Another path already owns the card (a newer dispatch claimed it).
    return None, True, current.status is ItemStatus.RUNNING and False


def _license_gate(
    db: FactoryDB,
    item: Item,
    asset_block: dict[str, Any],
    exc: AssetAcquisitionError,
    verdict: Any,
    *,
    actor: str,
) -> Gate:
    pending = [
        gate
        for gate in db.list_gates(item_id=item.id, gate_type=GateType.LICENSE_UNLOCK)
        if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
    ]
    if pending:
        return pending[0]
    spec = item.spec if isinstance(item.spec, dict) else {}
    hf = item.fit.get("hf_checkpoint") if isinstance(item.fit.get("hf_checkpoint"), dict) else {}
    repo = str(asset_block.get("model_repo") or item.model_repo or "").strip()
    revision = str(asset_block.get("model_revision") or item.model_revision or "").strip()
    license_name = str(
        asset_block.get("license_name")
        or hf.get("license_name")
        or spec.get("license")
        or "unknown"
    )
    license_status = verdict.license_status or item.license_status
    error_detail = redact_secrets(getattr(exc, "detail", "") or str(exc))
    first_line = (
        error_detail.strip().splitlines()[0][:160] if error_detail.strip() else ""
    )
    gate = db.open_gate(
        item.id,
        GateType.LICENSE_UNLOCK,
        summary=(
            "License unlock required: Hugging Face download authorization failed "
            f"({verdict.signature}) for {repo}"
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
            "model_repo": repo,
            "model_revision": revision,
            "model_card_url": model_card_url(repo) if repo else "",
            "asset_key": str(asset_block.get("key") or ""),
            "asset_item_id": item.id,
        },
        actor=actor,
        pause_item=True,
        force_pending=True,
    )
    if gate is None:
        # force_pending guarantees a row; surface a helpful failure if that ever changes.
        raise RuntimeError("license_unlock gate did not open for an auth failure")
    return gate


def _transient_failure(
    db: FactoryDB,
    item: Item,
    *,
    run_id: str,
    error: str,
    error_class: str,
    detail: str,
    signature: str,
    max_retries: int,
    clock: Callable[[], float],
    actor: str,
) -> AssetStageResult:
    from .preprod import BACKOFF_LADDER_S

    current = db.get_item(item.id) or item
    new_retries = min(current.retry_count + 1, max_retries)
    if new_retries >= max_retries:
        return _exhausted_failure(
            db,
            current,
            run_id=run_id,
            error=error,
            error_class=error_class,
            detail=detail,
            signature=signature,
            new_retries=new_retries,
            actor=actor,
        )
    backoff = BACKOFF_LADDER_S[min(new_retries - 1, len(BACKOFF_LADDER_S) - 1)]
    requeued = db.transition_item(
        current.id,
        to_status=ItemStatus.QUEUED,
        expected_status=ItemStatus.RUNNING,
        expected_stage=Stage.ASSET_ACQUISITION,
        expected_version=current.version,
        updates={
            "retry_count": new_retries,
            "last_error_sig": signature,
            "next_retry_at": clock() + backoff,
        },
        actor=actor,
        reason=f"asset acquisition retry {new_retries}/{max_retries} scheduled in {backoff:.0f}s"[:300],
    )
    _finish_run(
        db,
        run_id,
        status="failed",
        output={"requeue": "asset_acquisition", "retry_count": new_retries, "signature": signature},
        error_class="asset_retry",
        error_detail=detail or error,
        actor=actor,
    )
    return AssetStageResult(
        ok=True,
        item=requeued,
        error=error,
        detail=detail,
        error_class=error_class,
        exec_status="asset_retry",
        run_id=run_id,
    )


def _exhausted_failure(
    db: FactoryDB,
    item: Item,
    *,
    run_id: str,
    error: str,
    error_class: str,
    detail: str,
    signature: str,
    new_retries: int | None = None,
    actor: str,
) -> AssetStageResult:
    current = db.get_item(item.id) or item
    retry_count = current.retry_count if new_retries is None else new_retries
    if retry_count != current.retry_count or current.last_error_sig != signature:
        current = db.update_item(
            current.id,
            expected_version=current.version,
            retry_count=retry_count,
            last_error_sig=signature,
            actor=actor,
        )
    asset_block = _asset_block(current)
    summary = f"Asset acquisition failed for {current.title}: {error}"[:300]
    gate = gates.open_technical_gate(
        db,
        current,
        GateType.FAILURE_TRIAGE,
        summary,
        details={
            "stage": Stage.ASSET_ACQUISITION.value,
            "asset_key": str(asset_block.get("key") or ""),
            "asset_kind": str(asset_block.get("kind") or ""),
            "consumer_item_id": str(asset_block.get("consumer_item_id") or ""),
            "error": error[:2000],
            "detail": redact_secrets(detail or error)[:4000],
            "error_class": error_class,
            "signature": signature,
            "retry_count": retry_count,
            "requirements": asset_block.get("requirements") or [],
            "question": "How should this asset acquisition be resolved?",
        },
        actor=actor,
    )
    _finish_run(
        db,
        run_id,
        status="failed",
        output={"gate_id": gate.id, "signature": signature, "retry_count": retry_count},
        error_class=error_class,
        error_detail=detail or error,
        actor=actor,
    )
    return AssetStageResult(
        ok=True,
        item=db.get_item(item.id) or current,
        gate=gate,
        error=error,
        detail=detail,
        error_class=error_class,
        exec_status="asset_failed",
        run_id=run_id,
    )


def _complete_asset(
    db: FactoryDB,
    item: Item,
    *,
    run_id: str,
    asset_block: dict[str, Any],
    evidence: dict[str, Any],
    via: str,
    actor: str,
) -> AssetStageResult:
    current = db.get_item(item.id) or item
    spec = dict(current.spec or {})
    block = _asset_block(current)
    block["result"] = {
        "via": via,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **evidence,
    }
    spec["asset"] = block
    done = db.transition_item(
        current.id,
        to_stage=Stage.DONE,
        to_status=ItemStatus.DONE,
        expected_stage=current.stage,
        expected_status=current.status,
        expected_version=current.version,
        updates={
            "spec": spec,
            "retry_count": 0,
            "last_error_sig": "",
            "next_retry_at": 0.0,
        },
        actor=actor,
        reason=f"asset acquisition complete: {block.get('key', current.id)}"[:300],
    )
    db.append_event(
        "item",
        done.id,
        "asset.acquired",
        actor=actor,
        payload={
            "asset_key": str(block.get("key") or ""),
            "asset_kind": str(block.get("kind") or ""),
            "consumer_item_id": str(block.get("consumer_item_id") or ""),
            "via": via,
            **evidence,
        },
    )
    _finish_run(
        db,
        run_id,
        status="succeeded",
        output={"via": via, **evidence},
        actor=actor,
    )
    return AssetStageResult(ok=True, item=done, exec_status="asset_done", run_id=run_id)


def _build_evidence(db: FactoryDB, item: Item, result: Any, count: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if isinstance(result, Mapping):
        items = [dict(result)]
    elif isinstance(result, (list, tuple)):
        items = [dict(entry) for entry in result if isinstance(entry, Mapping)]
    digests = [
        str(entry.get("digest") or "").strip()
        for entry in items
        if str(entry.get("digest") or "").strip()
    ]
    if len(digests) < count:
        events = db.list_recent_events(
            entity_type="item",
            entity_id=item.id,
            event_type="asset.container_build",
            limit=50,
        )
        for event in reversed(events):
            payload = event.payload if isinstance(event.payload, dict) else {}
            digest = str(payload.get("digest") or "").strip()
            if digest:
                items.append({**payload, "digest": digest})
                digests.append(digest)
            if len(digests) >= count:
                break
    if len(digests) < count:
        raise AssetAcquisitionError(
            f"build finished without {count} verified image digest(s)"
        )
    return items[-count:]


def run_asset_stage(
    db: FactoryDB,
    item: Item,
    *,
    asset_checker: Callable[[Item], Any] | None = None,
    storage_admitter: Callable[[Item, Any], Any] | None = None,
    asset_acquirer: Callable[[Item, Any], Any] | None = None,
    size_resolver: Callable[[str, str], int | None] | None = None,
    max_retries: int = 3,
    clock: Callable[[], float] = time.time,
    actor: str = "asset",
) -> AssetStageResult:
    """Run the deterministic acquisition lifecycle for one asset card."""
    asset_block = _asset_block(item)
    key = str(asset_block.get("key") or "")
    kind = str(asset_block.get("kind") or "").strip().lower()
    needs_download = kind == "download"
    needs_build = kind in {"build", "pull"}
    requirements = [
        dict(entry)
        for entry in (asset_block.get("requirements") or [])
        if isinstance(entry, Mapping)
    ]
    if needs_build:
        for requirement in requirements:
            if not str(requirement.get("kind") or "").strip():
                requirement["kind"] = "build"

    run_id = db.new_run_id()
    db.create_stage_run(
        item_id=item.id,
        stage=Stage.ASSET_ACQUISITION,
        attempt=item.retry_count + 1,
        runner_kind="ssh_exec",
        run_id=run_id,
        actor=actor,
    )

    def _finish_gate(gate: Gate, status: str = "succeeded") -> AssetStageResult:
        current = db.get_item(item.id) or item
        _finish_run(
            db,
            run_id,
            status=status,
            output={"gate_id": gate.id, "gate_type": gate.gate_type.value},
            actor=actor,
        )
        return AssetStageResult(
            ok=True,
            item=current,
            gate=gate,
            exec_status="awaiting_approval",
            run_id=run_id,
        )

    # 1. Probe first (downloads): an already-ok snapshot needs no gate or work.
    probe_info: Any = None
    if needs_download:
        if asset_checker is None:
            return _exhausted_failure(
                db,
                item,
                run_id=run_id,
                error="download asset has no head snapshot probe configured",
                error_class="AssetProbeUnavailable",
                detail="the daemon must pass the head snapshot checker to the asset stage",
                signature="probe_unavailable",
                actor=actor,
            )
        try:
            probe_info = asset_checker(item)
        except Exception as exc:  # noqa: BLE001 - probe faults are acquisition failures
            return _transient_failure(
                db,
                item,
                run_id=run_id,
                error=f"asset snapshot probe failed: {exc}",
                error_class=type(exc).__name__,
                detail=str(exc),
                signature="probe_error",
                max_retries=max_retries,
                clock=clock,
                actor=actor,
            )
        state = _probe_state(probe_info)
        db.append_event(
            "item",
            item.id,
            "asset.probe",
            actor=actor,
            payload={
                "asset_key": key,
                "state": state,
                "summary": str(getattr(probe_info, "summary", "") or "")[:500],
                "details": {
                    k: v
                    for k, v in (getattr(probe_info, "details", None) or {}).items()
                    if k
                    in {
                        "snapshot_path",
                        "snapshot_status",
                        "snapshot_detail",
                        "model_repo",
                        "model_revision",
                    }
                },
            },
        )
        if state == "ok":
            return _complete_asset(
                db,
                item,
                run_id=run_id,
                asset_block=asset_block,
                evidence={
                    "probe": "ok",
                    "snapshot_path": str(asset_block.get("snapshot_path") or ""),
                },
                via="probe",
                actor=actor,
            )
        if state == "unavailable":
            return _transient_failure(
                db,
                item,
                run_id=run_id,
                error=f"head snapshot probe unavailable: {getattr(probe_info, 'summary', '')}",
                error_class="AssetProbeUnavailable",
                detail=str((getattr(probe_info, "details", None) or {}).get("snapshot_detail") or ""),
                signature="probe_unavailable",
                max_retries=max_retries,
                clock=clock,
                actor=actor,
            )

    # 2. Existing pending gates (should be uncommon: the scheduler skips them).
    for gtype in (GateType.ASSET_ACQUISITION, GateType.LICENSE_UNLOCK):
        pending = [
            g
            for g in db.list_gates(item_id=item.id, gate_type=gtype)
            if g.status in (GateStatus.PENDING, GateStatus.DEFERRED)
        ]
        if pending:
            return _finish_gate(pending[0])

    # 3. Owner approval lives on the asset card.
    if not _asset_approved(db, item.id):
        gate, auto, claimed = _open_asset_approval_gate(
            db,
            item,
            asset_block,
            requirements,
            needs_download=needs_download,
            needs_build=needs_build,
            actor=actor,
        )
        if gate is not None:
            return _finish_gate(gate)
        item = db.get_item(item.id) or item
        if not claimed:
            _finish_run(
                db,
                run_id,
                status="interrupted",
                output={"auto_approved": auto},
                error_class="superseded_turn",
                error_detail="asset gate auto-approval left the item owned by another dispatch",
                actor=actor,
            )
            return AssetStageResult(
                ok=True,
                item=item,
                error_class="superseded_turn",
                exec_status="superseded",
                run_id=run_id,
            )
    else:
        item = db.get_item(item.id) or item

    # 4. Acquire. Downloads keep the probe info; builds carry their requirements.
    from .preprod import AssetCheckResult

    if needs_download:
        details = dict(getattr(probe_info, "details", None) or {})
        details.setdefault("model_repo", str(asset_block.get("model_repo") or item.model_repo))
        details.setdefault(
            "model_revision", str(asset_block.get("model_revision") or item.model_revision)
        )
        details.setdefault("snapshot_path", str(asset_block.get("snapshot_path") or ""))
        info: Any = AssetCheckResult(
            needs_download=True,
            needs_container_build=False,
            summary=str(getattr(probe_info, "summary", "") or ""),
            details=details,
        )
        if storage_admitter is not None:
            stored_size = positive_size_bytes(asset_block.get("total_size_bytes"))
            size = stored_size
            if size is None and size_resolver is not None:
                try:
                    size = positive_size_bytes(
                        size_resolver(
                            str(asset_block.get("model_repo") or item.model_repo or ""),
                            str(
                                asset_block.get("model_revision")
                                or item.model_revision
                                or ""
                            ),
                        )
                    )
                except Exception:  # noqa: BLE001 - unresolved size fails closed at admission
                    size = None
            if size is not None and stored_size is None:
                current = db.get_item(item.id) or item
                spec = dict(current.spec or {})
                block = dict(_asset_block(current))
                block["total_size_bytes"] = size
                spec["asset"] = block
                item = db.update_item(
                    current.id,
                    expected_version=current.version,
                    spec=spec,
                    actor=actor,
                )
                asset_block = block
            try:
                storage_admitter(item, info)
            except AssetAcquisitionError as exc:
                return _exhausted_failure(
                    db,
                    item,
                    run_id=run_id,
                    error=f"storage-refused: {getattr(exc, 'reason', '') or exc}",
                    error_class=type(exc).__name__,
                    detail=getattr(exc, "detail", "") or str(exc),
                    signature="storage_refused",
                    actor=actor,
                )
    elif needs_build:
        build_reqs = [
            req
            for req in requirements
            if str(req.get("kind") or "").strip().lower() == "build"
        ]
        if not build_reqs:
            return _exhausted_failure(
                db,
                item,
                run_id=run_id,
                error="build asset carries no structured build requirement",
                error_class="ContainerBuildError",
                detail="asset spec.asset.requirements has no kind: build entry",
                signature="no_build_requirement",
                actor=actor,
            )
        info = AssetCheckResult(
            needs_download=False,
            needs_container_build=True,
            summary=f"build {len(build_reqs)} image(s) for {item.title}",
            details={"requirements": build_reqs, "build": build_reqs[0]},
        )
    else:
        return _exhausted_failure(
            db,
            item,
            run_id=run_id,
            error=f"unknown asset kind {kind!r}",
            error_class="ValueError",
            detail=f"asset key {key!r} names unsupported kind {kind!r}",
            signature="unknown_asset_kind",
            actor=actor,
        )

    if asset_acquirer is None:
        return _exhausted_failure(
            db,
            item,
            run_id=run_id,
            error="no asset acquirer is configured",
            error_class="AssetAcquirerUnavailable",
            detail="the daemon must pass the head asset acquirer to the asset stage",
            signature="acquirer_unavailable",
            actor=actor,
        )

    try:
        acquire_result = asset_acquirer(item, info)
    except AssetAcquisitionError as exc:
        detail = getattr(exc, "detail", "") or str(exc)
        if needs_download:
            verdict = classify_download_failure(
                type(exc).__name__,
                getattr(exc, "returncode", None),
                detail,
            )
            if verdict.kind == "license":
                gate = _license_gate(db, item, asset_block, exc, verdict, actor=actor)
                return _finish_gate(gate)
            return _transient_failure(
                db,
                item,
                run_id=run_id,
                error=str(exc),
                error_class=type(exc).__name__,
                detail=detail,
                signature=verdict.signature or "download_failed",
                max_retries=max_retries,
                clock=clock,
                actor=actor,
            )
        return _transient_failure(
            db,
            item,
            run_id=run_id,
            error=str(exc),
            error_class=type(exc).__name__,
            detail=detail,
            signature=str(getattr(exc, "returncode", "") or type(exc).__name__),
            max_retries=max_retries,
            clock=clock,
            actor=actor,
        )
    except Exception as exc:  # noqa: BLE001 - unexpected failures gate, never crash
        return _exhausted_failure(
            db,
            item,
            run_id=run_id,
            error=f"{type(exc).__name__}: {exc}",
            error_class=type(exc).__name__,
            detail=str(exc),
            signature="unexpected_exception",
            actor=actor,
        )

    # 5. Verify before DONE.
    fresh = db.get_item(item.id) or item
    evidence: dict[str, Any]
    if needs_download:
        try:
            after = asset_checker(fresh)
        except Exception as exc:  # noqa: BLE001
            return _transient_failure(
                db,
                fresh,
                run_id=run_id,
                error=f"post-download snapshot probe failed: {exc}",
                error_class=type(exc).__name__,
                detail=str(exc),
                signature="probe_error",
                max_retries=max_retries,
                clock=clock,
                actor=actor,
            )
        state = _probe_state(after)
        db.append_event(
            "item",
            fresh.id,
            "asset.probe",
            actor=actor,
            payload={
                "asset_key": key,
                "phase": "post_acquire",
                "state": state,
                "summary": str(getattr(after, "summary", "") or "")[:500],
            },
        )
        if state != "ok":
            return _transient_failure(
                db,
                fresh,
                run_id=run_id,
                error=f"snapshot still {state} after download",
                error_class="AssetProbeUnverified",
                detail=str(getattr(after, "summary", "") or ""),
                signature="probe_after_download",
                max_retries=max_retries,
                clock=clock,
                actor=actor,
            )
        evidence = {
            "probe": "ok",
            "snapshot_path": str(asset_block.get("snapshot_path") or ""),
            "downloaded": True,
        }
    else:
        build_reqs = [
            req
            for req in requirements
            if str(req.get("kind") or "").strip().lower() == "build"
        ]
        try:
            built = _build_evidence(db, fresh, acquire_result, len(build_reqs))
        except AssetAcquisitionError as exc:
            return _exhausted_failure(
                db,
                fresh,
                run_id=run_id,
                error=str(exc),
                error_class=type(exc).__name__,
                detail=getattr(exc, "detail", "") or str(exc),
                signature="unverified_build",
                actor=actor,
            )
        evidence = {"builds": built}

    fresh = db.get_item(item.id) or fresh
    return _complete_asset(
        db,
        fresh,
        run_id=run_id,
        asset_block=asset_block,
        evidence=evidence,
        via="download" if needs_download else "build",
        actor=actor,
    )

"""Re-pin supersession and the reclaim pass for the artifacts a re-pin replaced.

A shipped re-pin leaves its old image and/or model revision behind. This module
records that supersession at ship time and reclaims it later, safely:

- a candidate is reclaimable only when no tracked file references the old value
  (``git grep`` over the whole checkout, so ``attic/``, docs and tests count) and
  no live recipe pin equals it;
- a container image is removed only when no container (running or stopped) uses
  it, and a model revision only through ``hf cache rm``; registry packages are
  never deleted;
- the DB row moves ``pending -> reclaimed`` with the node, bytes and exact
  command *before* the deletion, and back to ``failed`` with the error if the
  deletion fails. A receipt lists what was freed per node and the pool delta.

The pin truth stays where it already lives: ``repin.py`` records the resolved
old/new diff on the ship gate (``details.repin.pin``), and this module only
persists and consumes that diff.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from autofactory import storage

GRACE_HOURS = 24.0

_CONTAINER_FIELDS = frozenset({"container", "container_ref", "image", "container_image"})
_HF_FIELDS = frozenset({"model_revision", "revision", "model", "model_rev"})
_CONTAINER_PIN_RE = re.compile(r"^container:[ \t]*(\S+)[ \t]*$", re.M)
_REVISION_PIN_RE = re.compile(r"^model_revision:[ \t]*(\S+)[ \t]*$", re.M)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    env = dict(os.environ)
    env.pop("GIT_INDEX_FILE", None)
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def references(repo_dir: Path, literal: str) -> tuple[tuple[str, ...], bool]:
    """Paths under the tracked tree that contain ``literal``; ``ok`` is git's verdict."""
    value = str(literal or "").strip()
    if not value:
        return (), True
    proc = _git(Path(repo_dir), "grep", "-F", "-l", "--", value)
    if proc is None or proc.returncode not in (0, 1):
        return (), False
    paths = tuple(sorted(line.strip() for line in proc.stdout.splitlines() if line.strip()))
    return paths, True


def live_pins(repo_dir: Path) -> tuple[set[str], bool]:
    """Every ``container:`` ref and ``model_revision:`` in the tracked recipes."""
    proc = _git(Path(repo_dir), "ls-files", "-z", "--", "recipes")
    if proc is None or proc.returncode != 0:
        return set(), False
    pins: set[str] = set()
    for name in proc.stdout.split("\x00"):
        if not name.endswith((".yaml", ".yml")):
            continue
        try:
            text = (Path(repo_dir) / name).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return set(), False
        pins.update(m.group(1) for m in _CONTAINER_PIN_RE.finditer(text))
        pins.update(m.group(1) for m in _REVISION_PIN_RE.finditer(text))
    return pins, True


def record_ship_supersession(
    db: Any,
    item: Any,
    gate: Any = None,
    *,
    details: dict[str, Any] | None = None,
    gate_id: str | None = None,
) -> Any | None:
    """Persist what an approved re-pin ship replaced; idempotent per gate+value.

    A creation-bypassed ship has no gate row; callers pass the bypass event's
    ``evidence`` as ``details`` and ``auto:<event id>`` as ``gate_id``.
    """
    if details is None:
        details = gate.details if gate is not None and isinstance(gate.details, dict) else {}
    if gate_id is None:
        gate_id = str(getattr(gate, "id", "") or "")
    if not gate_id:
        return None
    block = details.get("repin") if isinstance(details.get("repin"), dict) else {}
    pin = block.get("pin") if isinstance(block.get("pin"), dict) else {}
    field_name = str(pin.get("field") or "").strip().lower()
    old = str(pin.get("from") or "").strip()
    new = str(pin.get("to") or "").strip()
    if not old or not new or old == new:
        return None
    if field_name in _CONTAINER_FIELDS:
        kind = "container"
        old_ref = old
    elif field_name in _HF_FIELDS:
        kind = "hf"
        repo = str(getattr(item, "model_repo", "") or "").strip()
        if not repo:
            return None
        old_ref = f"{repo}@{old}"
    else:
        db.append_event(
            "item",
            item.id,
            "reclaim.unmapped_field",
            actor="inclusion",
            payload={"field": field_name, "from": old[:120], "to": new[:120]},
        )
        return None
    record = db.create_reclaim(
        item_id=item.id,
        gate_id=gate_id,
        recipe_path=str(getattr(item, "recipe_path", "") or ""),
        kind=kind,
        old_value=old,
        old_ref=old_ref,
        new_value=new,
        ship_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        actor="inclusion",
    )
    db.append_event(
        "item",
        item.id,
        "reclaim.recorded",
        actor="inclusion",
        payload={"reclaim_id": record.id, "kind": kind, "old_ref": old_ref[:200],
                 "new_value": new[:200]},
    )
    return record


def _age_hours(ship_at: str, now: float) -> float:
    try:
        then = datetime.fromisoformat(str(ship_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return GRACE_HOURS
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, (now - then.timestamp()) / 3600.0)


def _run(transport: Any, node: Any, command: str, timeout: float = 120.0) -> Any:
    return transport.run(node, command, timeout=timeout)


def _run_head(transport: Any, command: str, timeout: float = 300.0) -> Any:
    return transport.run_head(command, timeout=timeout)


@dataclass
class Target:
    where: str            # node id, or "pool"
    ref: str              # image id, or model revision
    command: str
    verify_absent: str = ""
    estimated_bytes: int = 0
    skip_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "where": self.where,
            "ref": self.ref,
            "command": self.command,
            "verify_absent": self.verify_absent,
            "estimated_bytes": self.estimated_bytes,
            "skip_reason": self.skip_reason,
        }


@dataclass
class Candidate:
    reclaim: Any
    referenced: tuple[str, ...] = ()
    live_pin: str = ""
    scan_ok: bool = True
    targets: list[Target] = field(default_factory=list)
    reason: str = ""

    @property
    def reclaimable(self) -> bool:
        return not self.reason and bool(self.targets)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reclaim_id": self.reclaim.id,
            "item_id": self.reclaim.item_id,
            "kind": self.reclaim.kind,
            "recipe_path": self.reclaim.recipe_path,
            "old_value": self.reclaim.old_value,
            "old_ref": self.reclaim.old_ref,
            "new_value": self.reclaim.new_value,
            "ship_at": self.reclaim.ship_at,
            "referenced": list(self.referenced),
            "live_pin": self.live_pin,
            "reason": self.reason,
            "estimated_bytes": self.estimated_bytes(),
            "targets": [t.to_dict() for t in self.targets],
        }

    def estimated_bytes(self) -> int:
        return sum(t.estimated_bytes for t in self.targets if not t.skip_reason)


def _inspect_refs(ref: str) -> list[str]:
    """Docker refs to inspect for one pin: ``repo:tag``, then ``repo@digest``."""
    repo_tag = ref.split("@", 1)[0]
    refs = [repo_tag]
    if "@" in ref:
        digest = ref.split("@", 1)[1]
        last = repo_tag.rsplit("/", 1)[-1]
        repo = repo_tag.rsplit(":", 1)[0] if ":" in last else repo_tag
        refs.append(f"{repo}@{digest}")
    return refs


def _image_targets(cfg: Any, transport: Any, reclaim: Any, held: set[str]) -> list[Target]:
    out: list[Target] = []
    ref = str(reclaim.old_ref or reclaim.old_value)
    digest = ref.split("@", 1)[1] if "@" in ref else ""
    for node in cfg.fleet.nodes:
        if node.node_id in held:
            out.append(Target(node.node_id, ref, "", skip_reason="node is leased or fenced"))
            continue
        found: tuple[str, int] | None = None
        for form in _inspect_refs(ref):
            res = _run(
                transport,
                node,
                "docker image inspect --format '{{.Id}}|{{.Size}}|{{json .RepoDigests}}' "
                + f"'{form}' 2>/dev/null",
            )
            parts = res.stdout.strip().split("|", 2) if res.ok else []
            if len(parts) == 3:
                try:
                    image_id, size, repo_digests = parts[0].strip(), int(parts[1] or 0), parts[2]
                except ValueError:
                    continue
                if digest and digest not in repo_digests and image_id != digest:
                    out.append(
                        Target(
                            node.node_id,
                            image_id,
                            "",
                            skip_reason="local image does not carry the recorded digest",
                        )
                    )
                    found = None
                    break
                found = (image_id, size)
                break
        if found is None:
            continue
        image_id, size = found
        in_use = _run(transport, node, f"docker ps -aq --filter ancestor={image_id}")
        if not in_use.ok:
            out.append(Target(node.node_id, image_id, "", skip_reason="docker ps failed"))
            continue
        if in_use.stdout.strip():
            out.append(Target(node.node_id, image_id, "", skip_reason="container uses image"))
            continue
        out.append(
            Target(
                node.node_id,
                image_id,
                f"docker image rm {image_id}",
                verify_absent=f"! docker image inspect '{image_id}' >/dev/null 2>&1",
                estimated_bytes=size,
            )
        )
    return out


def _hf_target(cfg: Any, transport: Any, reclaim: Any, held: set[str]) -> Target:
    head = cfg.fleet.head_node
    ref = str(reclaim.old_ref or reclaim.old_value)
    repo, _, revision = ref.partition("@")
    revision = revision or str(reclaim.old_value)
    if head.node_id in held:
        return Target("pool", revision, "", skip_reason="head node is leased or fenced")
    if not repo or not revision:
        return Target("pool", ref, "", skip_reason="record names no repo@revision")
    hub = str(cfg.fleet.cluster.beegfs_hf_hub).rstrip("/")
    model_dir = f"{hub}/models--{repo.replace('/', '--')}"
    snapshot = f"{model_dir}/snapshots/{revision}"
    exists = _run_head(transport, f"test -d '{snapshot}'")
    if not exists.ok:
        return Target("pool", revision, "", skip_reason="revision not in the pool cache")
    sized = _run_head(
        transport,
        f"find -L '{snapshot}' -type f -printf '%s\\n' 2>/dev/null | "
        "awk '{s+=$1} END{print s+0}'",
    )
    try:
        size = int(sized.stdout.strip() or 0) if sized.ok else 0
    except ValueError:
        size = 0
    command = f"HF_HUB_CACHE='{hub}' hf cache rm {revision} -y"
    return Target(
        "pool", revision, command, verify_absent=f"test ! -d '{snapshot}'", estimated_bytes=size
    )


def plan(
    db: Any, *, cfg: Any, transport: Any, repo_dir: Path, now: float, grace_hours: float
) -> list[Candidate]:
    """Every pending record with its reference scan and per-node targets."""
    held = {nid for lease in db.list_active_leases() for nid in lease.node_ids}
    pins, pins_ok = live_pins(repo_dir)
    candidates: list[Candidate] = []
    for reclaim in db.list_reclaims(state="pending"):
        candidate = Candidate(reclaim)
        age = _age_hours(reclaim.ship_at, now)
        if age < grace_hours:
            candidate.reason = f"within the {grace_hours:g} h grace window ({age:.1f} h)"
            candidates.append(candidate)
            continue
        referenced, scan_ok = references(repo_dir, reclaim.old_value)
        candidate.referenced = referenced
        candidate.scan_ok = scan_ok
        if not scan_ok or not pins_ok:
            candidate.reason = "reference scan unavailable (git grep failed)"
            candidates.append(candidate)
            continue
        if referenced:
            candidate.reason = "referenced by " + ", ".join(referenced[:3])
            candidates.append(candidate)
            continue
        if reclaim.old_value in pins or reclaim.old_ref in pins:
            candidate.live_pin = reclaim.old_value
            candidate.reason = "a live recipe pin still equals the old value"
            candidates.append(candidate)
            continue
        if reclaim.kind == "container":
            candidate.targets = _image_targets(cfg, transport, reclaim, held)
        elif reclaim.kind == "hf":
            candidate.targets = [_hf_target(cfg, transport, reclaim, held)]
        else:
            candidate.reason = f"unknown reclaim kind {reclaim.kind!r}"
        candidates.append(candidate)
    return candidates


def _delete(db: Any, transport: Any, candidate: Candidate, *, actor: str) -> dict[str, Any]:
    """Write ``reclaimed`` once, before any deletion; a failed deletion marks ``failed``."""
    reclaim = candidate.reclaim
    live = [t for t in candidate.targets if not t.skip_reason]
    if not live:
        db.mark_reclaim_reclaimed(
            reclaim.id, node_id="", freed_bytes=0, command="", actor=actor
        )
        return {"reclaim_id": reclaim.id, "freed_bytes": 0, "error": "",
                "note": "artifact absent; nothing to remove"}
    db.mark_reclaim_reclaimed(
        reclaim.id,
        node_id=",".join(t.where for t in live),
        freed_bytes=sum(t.estimated_bytes for t in live),
        command=" ; ".join(t.command for t in live),
        actor=actor,
    )
    freed = 0
    for target in live:
        if target.where == "pool":
            res = _run_head(transport, target.command, timeout=1800.0)
            absent = _run_head(transport, target.verify_absent)
        else:
            res = _run(transport, target.where, target.command, timeout=600.0)
            absent = _run(transport, target.where, target.verify_absent)
        if not res.ok or not absent.ok:
            last_error = (
                f"{target.where}: {target.command} failed (rc={res.returncode}): "
                f"{(res.stderr or res.stdout).strip()[:300]}"
            )
            db.mark_reclaim_failed(reclaim.id, error=last_error, actor=actor)
            return {"reclaim_id": reclaim.id, "freed_bytes": freed, "error": last_error}
        freed += target.estimated_bytes
    return {"reclaim_id": reclaim.id, "freed_bytes": freed, "error": ""}


def _pool_snapshot(cfg: Any, transport: Any) -> dict[str, Any]:
    mount = str(cfg.fleet.cluster.beegfs_mount)
    res = _run_head(transport, f"df -Pk '{mount}' | tail -1")
    free_kb = None
    if res.ok:
        parts = res.stdout.split()
        if len(parts) >= 4:
            try:
                free_kb = int(parts[3])
            except ValueError:
                free_kb = None
    return {"mount": mount, "free_kb": free_kb}


def run_pass(
    db: Any,
    *,
    cfg: Any,
    transport: Any,
    repo_dir: Path,
    receipts_root: Path,
    dry_run: bool,
    grace_hours: float = GRACE_HOURS,
    now: float | None = None,
    actor: str = "reclaim-sweep",
) -> dict[str, Any]:
    """One reclaim pass. ``dry_run`` computes candidates and deletes nothing."""
    check_now = time.time() if now is None else float(now)
    pool_before = _pool_snapshot(cfg, transport)
    candidates = plan(
        db, cfg=cfg, transport=transport, repo_dir=Path(repo_dir),
        now=check_now, grace_hours=float(grace_hours),
    )
    result: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "grace_hours": float(grace_hours),
        "candidates": [c.to_dict() for c in candidates],
        "reclaimed": [],
        "failed": [],
        "skipped": [],
        "pool": {"before": pool_before, "after": None},
        "receipts": [],
    }
    if dry_run:
        result["estimated_bytes"] = sum(c.estimated_bytes() for c in candidates if c.reclaimable)
        return result
    by_item: dict[str, list[dict[str, Any]]] = {}
    for candidate in candidates:
        if not candidate.reclaimable:
            continue
        if candidate.targets and not any(not t.skip_reason for t in candidate.targets):
            earliest = next(t for t in candidate.targets if t.skip_reason)
            result["skipped"].append({**candidate.to_dict(), "reason": earliest.skip_reason})
            continue
        mount = str(cfg.fleet.cluster.beegfs_mount)
        used_before = storage.measure(transport, mount)
        outcome = _delete(db, transport, candidate, actor=actor)
        entry = {**candidate.to_dict(), **outcome}
        if outcome["error"]:
            result["failed"].append(entry)
        else:
            result["reclaimed"].append(entry)
            used_after = storage.measure(transport, mount)
            measured = (
                max(0, used_before - used_after)
                if used_before is not None and used_after is not None
                else 0
            )
            # The deleter owns the receipt: one free row per successful candidate,
            # bytes the measured pool delta, models 0 (a re-pin leaves the repo).
            db.append_storage_entry(
                kind="free",
                bytes=measured,
                models=0,
                subject=str(candidate.reclaim.old_ref or candidate.reclaim.old_value),
                item_id=str(candidate.reclaim.item_id or ""),
                note="reclaim",
                receipt=str(candidate.reclaim.id),
                actor=actor,
            )
        by_item.setdefault(candidate.reclaim.item_id, []).append(entry)
        if outcome["error"]:
            break
    result["pool"]["after"] = _pool_snapshot(cfg, transport)
    _write_receipts(db, receipts_root, by_item, result, actor=actor)
    return result


def _write_receipts(
    db: Any,
    receipts_root: Path,
    by_item: dict[str, list[dict[str, Any]]],
    result: dict[str, Any],
    *,
    actor: str,
) -> None:
    for item_id, entries in by_item.items():
        entries = [e for e in entries if not e.get("error")]
        if not entries:
            continue  # a failed deletion freed nothing, so it earns no receipt
        item = db.get_item(item_id)
        if item is None:
            continue
        nodes = sorted({e["targets"][i]["where"] for e in entries
                        for i in range(len(e["targets"]))
                        if not e["targets"][i]["skip_reason"]})
        freed = sum(int(e.get("freed_bytes") or 0) for e in entries)
        kind = entries[0].get("kind", "")
        receipt = db.create_receipt(
            item_id=item_id,
            recipe_path=str(item.recipe_path or entries[0].get("recipe_path") or item_id),
            hosts=nodes,
            boot_verdict="reclaimed",
            receipt_dir=str(Path(receipts_root) / item_id),
            image_digest=str(entries[0].get("old_ref") or "") if kind == "container" else "",
            model_revision=str(entries[0].get("old_value") or "") if kind == "hf" else "",
            metrics_status={
                "reclaims": entries,
                "freed_bytes": freed,
                "pool": result.get("pool"),
            },
            actor=actor,
        )
        result["receipts"].append(receipt.id)

"""The pool cap: one policy file, one append-only ledger, one warden.

The cap is a byte budget on ``df -B1 --output=used <mount>`` — the counter that
moves when an image or a ``/home`` tree grows. Every reader takes its numbers
from repo-root ``storage-budget.json`` (``cap_bytes``, ``buffer_bytes``,
``mount``, ``probe_host``, ``node_target_path``, ``node_floor_free_bytes``,
``sentinel``, ``preauthorized``); a ``[storage]`` table in the factory config
may override any key, and a disagreement opens one finding naming both values.

Admission refuses in order, each a stable reason: ``size-unknown``,
``storage-blocked`` (the pool-over-cap finding is open), ``over-budget``
(``used + bytes > cap - buffer``), then pairing against unpaired ``free`` rows
oldest-first — ``unpaired-bytes`` / ``unpaired-models``. A pre-authorized
subject skips pairing on its first admit only. A refused admit opens a warn
finding ``storage:admit:<subject>`` and raises :class:`StorageRefused`; a
replay on ``(kind, subject, receipt)`` returns the first row and consumes
nothing. Measurement that cannot be made refuses too (``unmeasurable``), and a
malformed policy refuses (``policy-invalid``): the gate fails closed.

The warden deletes nothing. It opens ``storage:pool-usage`` at or above
18.0e12 bytes, writes the head sentinel and opens ``storage:pool-over-cap``
(``critical``) at or above the cap, clears the sentinel and closes the critical
at or below ``cap - buffer``, reports every node below its free floor with its
images classified (tracked / unreferenced / no digest), and flags README table
rows that still claim a freed repo. A reference scan that cannot run opens one
``storage:scan-unavailable`` finding and marks every image ``unattributed`` —
never unreferenced. Between the target and the cap it leaves both states as they
are, and an unprobeable measurement changes nothing.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from autofactory.models import AssetAcquisitionError, StorageEntry, utc_now_iso

POLICY_FILE = "storage-budget.json"
DETECTOR = "storage"
WARDEN_TASK = "storage-warden"
WARN_BYTES = 18_000_000_000_000
FINDING_USAGE = "storage:pool-usage"
FINDING_OVER_CAP = "storage:pool-over-cap"
FINDING_POLICY = "storage:policy-disagreement"
FINDING_POLICY_INVALID = "storage:policy-invalid"
FINDING_SCAN = "storage:scan-unavailable"
ADMIT_FINDING_PREFIX = "storage:admit:"
FLOOR_FINDING_PREFIX = "storage:node-floor:"
README_FINDING_PREFIX = "storage:readme-stale:"
LIVE_STATES = frozenset({"open", "quiet", "escalated"})

DEFAULTS: dict[str, Any] = {
    "cap_bytes": 20_000_000_000_000,
    "buffer_bytes": 1_000_000_000_000,
    "mount": "/mnt/beegfs",
    "probe_host": "node-30",
    "node_target_path": "/srv/beegfs/storage",
    "node_floor_free_bytes": 53_687_091_200,
    "sentinel": ".local/share/autofactory/storage-blocked.json",
    "preauthorized": (),
}

FREEING = (
    "free the pool (hf cache rm <repo> -y on the head, docker image rm <ref> on "
    "the node), then record each removal: autofactory storage free --subject "
    "<subject> --bytes <measured df -B1 delta> --receipt retire:<arm>@<sha>"
)


class PolicyError(ValueError):
    """``storage-budget.json`` (or a factory override) cannot be honoured."""


class StorageRefused(AssetAcquisitionError):
    """An admission the ledger refuses; ``reason`` is a stable machine word."""

    def __init__(
        self, reason: str, detail: str = "", *, evidence: Mapping[str, Any] | None = None
    ) -> None:
        message = f"storage refused ({reason})" + (f": {detail}" if detail else "")
        super().__init__(message, detail=detail)
        self.reason = str(reason)
        self.evidence = dict(evidence or {})


@dataclass(frozen=True)
class Policy:
    """One validated pool policy; ``target_bytes`` is the enforced ceiling."""

    cap_bytes: int
    buffer_bytes: int
    mount: str
    probe_host: str
    node_target_path: str
    node_floor_free_bytes: int
    sentinel: str
    preauthorized: tuple[str, ...]
    source: str = "defaults"

    @property
    def target_bytes(self) -> int:
        return self.cap_bytes - self.buffer_bytes

    def to_dict(self) -> dict[str, Any]:
        return {
            "cap_bytes": self.cap_bytes,
            "buffer_bytes": self.buffer_bytes,
            "mount": self.mount,
            "probe_host": self.probe_host,
            "node_target_path": self.node_target_path,
            "node_floor_free_bytes": self.node_floor_free_bytes,
            "sentinel": self.sentinel,
            "preauthorized": list(self.preauthorized),
            "source": self.source,
            "target_bytes": self.target_bytes,
        }


def _hf_repo_id(value: str) -> str:
    """The bare HF repo id, dropping a llama.cpp ``repo:tier`` selector."""
    return str(value or "").strip().split(":", 1)[0].strip()


def factory_overrides(cfg: Any) -> dict[str, Any]:
    """The ``[storage]`` table of a factory config, when the config carries one."""
    table = getattr(getattr(cfg, "app", None), "storage", None)
    overrides = getattr(table, "overrides", None)
    return dict(overrides()) if callable(overrides) else {}


def _validated(values: Mapping[str, Any], source: str) -> Policy:
    def positive_int(key: str) -> int:
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise PolicyError(f"{POLICY_FILE}: {key} must be a positive integer")
        return value

    def text(key: str) -> str:
        value = values.get(key)
        if not isinstance(value, str) or not value.strip():
            raise PolicyError(f"{POLICY_FILE}: {key} must be a non-empty string")
        return value.strip()

    cap = positive_int("cap_bytes")
    buffer = positive_int("buffer_bytes")
    if buffer >= cap:
        raise PolicyError(f"{POLICY_FILE}: buffer_bytes must be smaller than cap_bytes")
    sentinel = text("sentinel")
    if sentinel.startswith("/") or ".." in PurePosixPath(sentinel).parts:
        raise PolicyError(
            f"{POLICY_FILE}: sentinel must be a relative path under $HOME on the head"
        )
    raw_preauthorized = values.get("preauthorized") or ()
    if not isinstance(raw_preauthorized, (list, tuple)) or any(
        not isinstance(entry, str) or not entry.strip() for entry in raw_preauthorized
    ):
        raise PolicyError(f"{POLICY_FILE}: preauthorized must be a list of repo ids")
    return Policy(
        cap_bytes=cap,
        buffer_bytes=buffer,
        mount=text("mount"),
        probe_host=text("probe_host"),
        node_target_path=text("node_target_path"),
        node_floor_free_bytes=positive_int("node_floor_free_bytes"),
        sentinel=sentinel,
        preauthorized=tuple(_hf_repo_id(entry) for entry in raw_preauthorized),
        source=source,
    )


def load_policy(
    repo_dir: Path | str | None,
    *,
    factory: Mapping[str, Any] | None = None,
    db: Any | None = None,
) -> Policy:
    """Read ``storage-budget.json``; a factory override wins and a clash is one finding."""
    path = Path(repo_dir) / POLICY_FILE if repo_dir is not None else None
    file_values: dict[str, Any] = {}
    source = "defaults"
    if path is not None and path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PolicyError(f"{POLICY_FILE} cannot be read: {exc}") from exc
        if not isinstance(raw, dict):
            raise PolicyError(f"{POLICY_FILE} must be a JSON object")
        file_values = raw
        source = str(path)
    values = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in file_values and file_values[key] is not None:
            values[key] = file_values[key]
    disagreements: dict[str, Any] = {}
    for key, value in (factory or {}).items():
        if key not in DEFAULTS or value is None:
            continue
        if key in file_values and file_values[key] is not None and file_values[key] != value:
            disagreements[key] = {"file": file_values[key], "factory": value}
        values[key] = value
    policy = _validated(values, source)
    if db is not None:
        _record_policy_finding(db, policy, disagreements)
    return policy


def _record_policy_finding(db: Any, policy: Policy, disagreements: Mapping[str, Any]) -> None:
    if not disagreements:
        _close_if_live(db, FINDING_POLICY)
        return
    db.upsert_watch_finding(
        key=FINDING_POLICY,
        detector=DETECTOR,
        severity="warn",
        subject="policy",
        evidence={
            "preferred": "factory",
            "keys": dict(disagreements),
            "source": policy.source,
            "cap_bytes": policy.cap_bytes,
            "buffer_bytes": policy.buffer_bytes,
        },
        state="open",
        actor="storage",
    )


def _close_if_live(db: Any, key: str) -> None:
    row = db.get_watch_finding(key)
    if row is not None and row.state in LIVE_STATES:
        db.close_watch_finding(key, actor="storage")


def _int_line(text: str) -> int | None:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        return int(lines[-1])
    except ValueError:
        return None


def measure(transport: Any, mount: str) -> int | None:
    """``df -B1 --output=used <mount>`` on the head; None when it cannot be read."""
    res = transport.run_head(
        f"df -B1 --output=used {shlex.quote(str(mount))} | tail -1", timeout=60.0
    )
    return _int_line(res.stdout) if res.ok else None


def node_free(transport: Any, node: Any, path: str) -> int | None:
    """``df -B1 --output=avail <path>`` on one node; None when it cannot be read."""
    res = transport.run(
        node, f"df -B1 --output=avail {shlex.quote(str(path))} | tail -1", timeout=60.0
    )
    return _int_line(res.stdout) if res.ok else None


def _sentinel_expr(policy: Policy) -> str:
    return '"$HOME"/' + shlex.quote(policy.sentinel)


def read_sentinel(transport: Any, policy: Policy) -> dict[str, Any] | None:
    res = transport.run_head(f"cat {_sentinel_expr(policy)} 2>/dev/null", timeout=30.0)
    if not res.ok or not res.stdout.strip():
        return None
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return {"invalid": True, "raw": res.stdout.strip()[:500]}
    return data if isinstance(data, dict) else {"invalid": True, "raw": res.stdout.strip()[:500]}


def write_sentinel(transport: Any, policy: Policy, payload: Mapping[str, Any]) -> bool:
    """Write the head sentinel atomically (``tmp`` + ``os.replace``) over the transport."""
    program = (
        "import json, os, pathlib\n"
        f"p = pathlib.Path({policy.sentinel!r})\n"
        "if not p.is_absolute():\n"
        "    p = pathlib.Path(os.path.expanduser('~')) / p\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "tmp = p.with_name(p.name + '.tmp')\n"
        f"tmp.write_text(json.dumps({dict(payload)!r}) + '\\n')\n"
        "os.replace(tmp, p)\n"
    )
    res = transport.run_head("python3 -c " + shlex.quote(program), timeout=60.0)
    return res.ok


def clear_sentinel(transport: Any, policy: Policy) -> bool:
    res = transport.run_head(f"rm -f {_sentinel_expr(policy)}", timeout=30.0)
    return res.ok


def _refuse(
    db: Any,
    subject: str,
    reason: str,
    detail: str,
    *,
    item_id: str = "",
    evidence: Mapping[str, Any] | None = None,
) -> StorageRefused:
    payload = {
        "reason": reason,
        "detail": detail,
        "item_id": str(item_id or ""),
        **dict(evidence or {}),
    }
    db.upsert_watch_finding(
        key=ADMIT_FINDING_PREFIX + subject,
        detector=DETECTOR,
        severity="warn",
        subject=subject,
        evidence=payload,
        state="open",
        actor="storage",
    )
    return StorageRefused(reason, detail, evidence=payload)


def admit(
    db: Any,
    *,
    subject: str,
    size_bytes: int | None,
    receipt: str,
    transport: Any,
    policy: Policy | None = None,
    repo_dir: Path | str | None = None,
    factory: Mapping[str, Any] | None = None,
    item_id: str = "",
    note: str = "",
    models: int | None = None,
    actor: str = "storage",
    now: str | None = None,
) -> StorageEntry:
    """Reserve bytes for one download; refusal raises :class:`StorageRefused`."""
    clean_subject = _hf_repo_id(subject)
    if not clean_subject:
        raise ValueError("storage admission needs a subject")
    clean_receipt = str(receipt or "").strip()
    if not clean_receipt:
        raise ValueError("storage admission needs a receipt")
    replay = db.get_storage_entry(
        kind="admit", subject=clean_subject, receipt=clean_receipt
    )
    if replay is not None:
        return replay
    amount = 0 if size_bytes is None else int(size_bytes)
    if amount <= 0:
        raise _refuse(
            db,
            clean_subject,
            "size-unknown",
            "the checkpoint size is unknown, so no budget can be reserved",
            item_id=item_id,
        )
    try:
        policy = policy or load_policy(repo_dir, factory=factory, db=db)
    except PolicyError as exc:
        raise _refuse(
            db, clean_subject, "policy-invalid", str(exc), item_id=item_id
        ) from exc
    blocked = db.get_watch_finding(FINDING_OVER_CAP)
    if blocked is not None and blocked.state in LIVE_STATES:
        raise _refuse(
            db,
            clean_subject,
            "storage-blocked",
            (
                f"the pool is over its {policy.cap_bytes}-byte cap; free bytes and "
                f"re-run the warden: {FREEING}"
            ),
            item_id=item_id,
            evidence={"cap_bytes": policy.cap_bytes},
        )
    used = measure(transport, policy.mount)
    if used is None:
        raise _refuse(
            db,
            clean_subject,
            "unmeasurable",
            f"df -B1 --output=used {policy.mount} could not be read on the head",
            item_id=item_id,
        )
    target = policy.target_bytes
    if used + amount > target:
        shortfall = used + amount - target
        raise _refuse(
            db,
            clean_subject,
            "over-budget",
            (
                f"{amount} bytes would put the pool at {used + amount}, {shortfall} "
                f"over the {target}-byte target ({policy.cap_bytes} cap - "
                f"{policy.buffer_bytes} buffer). {FREEING}"
            ),
            item_id=item_id,
            evidence={
                "measured_used": used,
                "requested_bytes": amount,
                "target_bytes": target,
                "cap_bytes": policy.cap_bytes,
                "shortfall_bytes": shortfall,
            },
        )
    count = (
        int(models)
        if models is not None
        else (0 if db.storage_models_present(clean_subject) else 1)
    )
    count = max(0, count)
    preauthorized = clean_subject in policy.preauthorized and not (
        db.storage_preauthorized_used(clean_subject)
    )
    if preauthorized:
        with db.transaction():
            entry = db.append_storage_entry(
                kind="admit",
                bytes=amount,
                models=count,
                subject=clean_subject,
                item_id=item_id,
                note="preauthorized",
                receipt=clean_receipt,
                actor=actor,
                now_iso=now,
            )
        _close_if_live(db, ADMIT_FINDING_PREFIX + clean_subject)
        return entry
    credit = db.unpaired_freed()
    if credit["bytes"] < amount:
        raise _refuse(
            db,
            clean_subject,
            "unpaired-bytes",
            (
                f"{amount} bytes requested but only {credit['bytes']} unpaired bytes "
                f"are recorded; free and record {amount - credit['bytes']} more: {FREEING}"
            ),
            item_id=item_id,
            evidence={"requested_bytes": amount, "unpaired_bytes": credit["bytes"]},
        )
    if credit["models"] < count:
        raise _refuse(
            db,
            clean_subject,
            "unpaired-models",
            (
                f"{count} model(s) entering but only {credit['models']} unpaired "
                f"model credit(s) are recorded; a whole-repo free row grants one"
            ),
            item_id=item_id,
            evidence={"requested_models": count, "unpaired_models": credit["models"]},
        )
    with db.transaction():
        entry = db.append_storage_entry(
            kind="admit",
            bytes=amount,
            models=count,
            subject=clean_subject,
            item_id=item_id,
            note=note,
            receipt=clean_receipt,
            actor=actor,
            now_iso=now,
        )
        db.consume_credit(entry.id, bytes=amount, models=count)
    _close_if_live(db, ADMIT_FINDING_PREFIX + clean_subject)
    return entry


def admit_item(
    db: Any,
    item: Any,
    info: Any = None,
    *,
    cfg: Any,
    transport: Any,
    policy: Policy | None = None,
    actor: str = "storage",
    now: str | None = None,
) -> StorageEntry:
    """The one place the autofactory turns an item's fit into an admission."""
    details = getattr(info, "details", None) or {}
    repo = _hf_repo_id(str(details.get("model_repo") or getattr(item, "model_repo", "")))
    fit = item.fit if isinstance(getattr(item, "fit", None), dict) else {}
    checkpoint = (
        fit.get("hf_checkpoint") if isinstance(fit.get("hf_checkpoint"), dict) else {}
    )
    size = checkpoint.get("total_size_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        size = checkpoint.get("used_storage_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        spec = item.spec if isinstance(getattr(item, "spec", None), dict) else {}
        asset = spec.get("asset") if isinstance(spec.get("asset"), dict) else {}
        size = asset.get("total_size_bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        size = None
    return admit(
        db,
        subject=repo or f"item:{item.id}",
        size_bytes=size,
        receipt=item.id,
        transport=transport,
        policy=policy,
        repo_dir=cfg.app.paths.repo_dir,
        factory=factory_overrides(cfg),
        item_id=item.id,
        actor=actor,
        now=now,
    )


def _reconcile_head_after_free(
    db: Any,
    *,
    transport: Any,
    cfg: Any = None,
    repo_dir: Path | str | None = None,
    policy: Policy | None = None,
) -> int | None:
    """Re-measure the head after a recorded free; clear the brake at target."""
    try:
        policy = policy or load_policy(
            repo_dir, factory=factory_overrides(cfg), db=db
        )
    except PolicyError:
        return None
    used = measure(transport, policy.mount)
    if used is None or used > policy.target_bytes:
        return None
    if clear_sentinel(transport, policy):
        _close_if_live(db, FINDING_OVER_CAP)
        return used
    return None


def free(
    db: Any,
    *,
    subject: str,
    bytes: int,
    receipt: str,
    models: int = 0,
    item_id: str = "",
    note: str = "",
    actor: str = "storage",
    now: str | None = None,
    transport: Any = None,
    cfg: Any = None,
    repo_dir: Path | str | None = None,
    policy: Policy | None = None,
) -> StorageEntry:
    """Record one measured free; a row without a receipt is refused.

    When a transport is supplied the head pool is measured immediately after
    the free row lands; at or below the target (and measurable) the sentinel
    and over-cap finding clear now instead of waiting for the hourly warden.
    An unmeasurable pool leaves the brake closed.
    """
    clean_receipt = str(receipt or "").strip()
    if not clean_receipt:
        raise ValueError("a storage free row needs a receipt")
    entry = db.append_storage_entry(
        kind="free",
        bytes=bytes,
        models=models,
        subject=subject,
        item_id=item_id,
        note=note,
        receipt=clean_receipt,
        actor=actor,
        now_iso=now,
    )
    if transport is not None:
        _reconcile_head_after_free(
            db, transport=transport, cfg=cfg, repo_dir=repo_dir, policy=policy
        )
    return entry


def _parse_size_gb(text: str) -> float:
    """Docker's human size (``1.23GB``) as decimal GB; 0 when unparseable."""
    match = re.match(r"^\s*([0-9.]+)\s*([kKMGT]?B)\s*$", str(text or ""))
    if not match:
        return 0.0
    amount = float(match.group(1))
    unit = match.group(2)
    scale = {"B": 1e-9, "kB": 1e-6, "MB": 1e-3, "GB": 1.0, "TB": 1e3}.get(unit)
    return round(amount * scale, 3) if scale is not None else 0.0


# An image stays while any tracked file cites it (AGENTS.md §Node hygiene): the git-grep list
# covers `container:` pins and prose alike, so a tag named only in a README still protects it.
CITATION_TREES = (
    "recipes",
    "attic",
    "mods",
    "tools",
    "benchmarks",
    "plugins",
    "mad-science",
    "tests",
)
NO_REFERENCE = "no reference found"
_REF_BOUNDARY = "A-Za-z0-9._/-"


def image_citations(
    repo_dir: Path | str | None, needles: set[str]
) -> tuple[dict[str, str], str]:
    """needle -> the first tracked ``path:line`` that cites it as a whole token.

    The second value is the scan error: ``""`` when ``git grep`` ran (including its exit 1,
    "no matches"), and a message when it could not run at all. An empty citation map from a
    failed scan is not evidence that nothing cites an image.
    """
    if not needles:
        return {}, ""
    if repo_dir is None:
        return {}, "no repo directory is configured for the reference scan"
    args = ["git", "-C", str(Path(repo_dir)), "grep", "-n", "-I", "-F"]
    for needle in sorted(needles):
        args.extend(["-e", needle])
    args.extend(["--", *CITATION_TREES])
    try:
        res = subprocess.run(
            args, capture_output=True, text=True, check=False, timeout=120
        )
    except FileNotFoundError:
        return {}, "git is not installed or not on PATH"
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"git grep could not run: {exc}"
    if res.returncode == 1:
        return {}, ""
    if res.returncode != 0:
        lines = res.stderr.strip().splitlines()
        return {}, lines[0] if lines else f"git grep exited {res.returncode}"
    patterns = {
        needle: re.compile(
            rf"(?<![{_REF_BOUNDARY}]){re.escape(needle)}(?![{_REF_BOUNDARY}])"
        )
        for needle in needles
    }
    citations: dict[str, str] = {}
    for row in res.stdout.splitlines():
        path, _, rest = row.partition(":")
        lineno, _, content = rest.partition(":")
        where = f"{path}:{lineno}"
        for needle, pattern in patterns.items():
            if needle in content and pattern.search(content):
                citations.setdefault(needle, where)
    return citations, ""


def classify_images(
    transport: Any, node: Any, repo_dir: Path | str | None
) -> tuple[list[dict[str, Any]], str]:
    """Every image on one node, classified tracked / unreferenced / no digest.

    Each row names the tracked-tree ``path:line`` that cites it, or ``no reference found``;
    a cited image is tracked whether or not docker reports a digest for it. When the
    reference scan cannot run, every row is ``unattributed`` and names
    :data:`FINDING_SCAN` instead: a failed scan is not an empty reference set.
    """
    res = transport.run(
        node,
        "docker images --format '{{.Repository}}:{{.Tag}}|{{.ID}}|{{.Size}}|"
        "{{json .RepoDigests}}'",
        timeout=120.0,
    )
    if not res.ok:
        return [], ""
    rows: list[tuple[str, str, list[str]]] = []
    for line in res.stdout.splitlines():
        parts = line.strip().split("|", 3)
        if len(parts) < 4:
            continue
        ref, _image_id, size_text, digests_text = parts
        try:
            digests = json.loads(digests_text) if digests_text.strip() else []
        except ValueError:
            digests = []
        rows.append(
            (
                ref,
                size_text,
                [str(d) for d in digests] if isinstance(digests, list) else [],
            )
        )
    citations, scan_error = image_citations(
        repo_dir,
        {
            needle
            for ref, _size, digests in rows
            for needle in (ref, *digests)
            if needle and not needle.startswith("<none>")
        },
    )
    images: list[dict[str, Any]] = []
    for ref, size_text, digests in rows:
        cited = [citations[n] for n in (ref, *digests) if n in citations]
        if scan_error:
            klass = "unattributed"
            evidence = FINDING_SCAN
        elif cited:
            klass = "tracked"
            evidence = cited[0]
        elif not digests:
            klass = "no digest"
            evidence = NO_REFERENCE
        else:
            klass = "unreferenced"
            evidence = NO_REFERENCE
        images.append(
            {
                "ref": ref,
                "gb": _parse_size_gb(size_text),
                "class": klass,
                "evidence": evidence,
            }
        )
    images.sort(key=lambda entry: (-float(entry["gb"]), str(entry["ref"])))
    return images, scan_error


def _floor_freeing(node_id: str, images: list[dict[str, Any]]) -> str:
    removable = [
        entry["ref"]
        for entry in images
        if entry["class"] in {"unreferenced", "no digest"}
        and not str(entry["ref"]).startswith("<none>")
    ]
    if not removable:
        return (
            f"no removable image on {node_id}; move node-local data off the root "
            "disk or raise the floor deliberately"
        )
    names = ", ".join(removable[:5])
    return f"docker image rm {names} on {node_id} (by tag, never prune -a)"


def _scan_unavailable(db: Any, host: str, error: str) -> None:
    """One warn finding for a scan that could not run; the fixed key keeps it one row."""
    db.upsert_watch_finding(
        key=FINDING_SCAN,
        detector=DETECTOR,
        severity="warn",
        subject=host,
        evidence={"host": host, "error": error},
        state="open",
        actor="storage",
    )


def _recipe_arms(root: Path) -> dict[str, set[str]]:
    """Arm id -> the HF repo ids its YAML names on a top-level ``model:`` line."""
    out: dict[str, set[str]] = {}
    for path in sorted((root / "recipes").glob("*/*.yaml")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        models = {
            _hf_repo_id(match.group(1))
            for match in re.finditer(
                r"^model:\s*[\"']?([^\"'\s#]+)", text, re.MULTILINE
            )
        }
        models.discard("")
        if models:
            out[path.stem] = models
    return out


def _readme_hit(root: Path, arm: str) -> dict[str, Any] | None:
    paths = [root / "README.md", *sorted((root / "recipes").glob("*/README.md"))]
    for path in paths:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            cells = stripped.split("|")
            if len(cells) < 3:
                continue
            first = cells[1].strip().strip("`").strip()
            if first.endswith(".yaml"):
                first = first[: -len(".yaml")].strip().strip("`").strip()
            if first == arm:
                return {"readme": str(path.relative_to(root)), "line": lineno}
    return None


def readme_drift(db: Any, repo_dir: Path | str | None) -> list[dict[str, Any]]:
    """README table rows that still claim an arm a whole-repo free row retired."""
    if repo_dir is None:
        return []
    root = Path(repo_dir)
    frees = [
        entry
        for entry in db.list_storage_entries(kind="free", limit=None)
        if entry.models >= 1
    ]
    if not frees:
        return []
    arms = _recipe_arms(root)
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in frees:
        candidates: set[str] = set()
        match = re.match(r"retire:([^@]+)@", entry.receipt)
        if match and match.group(1).strip():
            candidates.add(match.group(1).strip())
        for arm, models in arms.items():
            if entry.subject in models:
                candidates.add(arm)
        for arm in sorted(candidates):
            if arm in seen:
                continue
            hit = _readme_hit(root, arm)
            if hit is not None:
                seen.add(arm)
                hits.append(
                    {
                        **hit,
                        "arm": arm,
                        "subject": entry.subject,
                        "receipt": entry.receipt,
                    }
                )
    return hits


def _pool_status(used: int | None, policy: Policy) -> str:
    if used is None:
        return "unknown"
    if used >= policy.cap_bytes:
        return "over-cap"
    if used > policy.target_bytes:
        return "over-target"
    if used >= WARN_BYTES:
        return "warn"
    return "ok"


def warden(
    db: Any,
    *,
    cfg: Any = None,
    transport: Any,
    clock: Any = time.time,
    repo_dir: Path | str | None = None,
    policy: Policy | None = None,
) -> dict[str, Any]:
    """One measurement; opens/closes the pool, floor and README findings."""
    _ = clock
    try:
        policy = policy or load_policy(
            repo_dir, factory=factory_overrides(cfg), db=db
        )
    except PolicyError as exc:
        db.upsert_watch_finding(
            key=FINDING_POLICY_INVALID,
            detector=DETECTOR,
            severity="critical",
            subject="policy",
            evidence={"error": str(exc)},
            state="open",
            actor="storage",
        )
        return {
            "policy": {},
            "measured_used": None,
            "pool_status": "unknown",
            "nodes": [],
            "readme_stale": [],
            "errors": [str(exc)],
        }
    _close_if_live(db, FINDING_POLICY_INVALID)
    report: dict[str, Any] = {
        "policy": policy.to_dict(),
        "measured_used": None,
        "target_bytes": policy.target_bytes,
        "cap_bytes": policy.cap_bytes,
        "warn_bytes": WARN_BYTES,
        "pool_status": "unknown",
        "nodes": [],
        "readme_stale": [],
        "errors": [],
    }
    used = measure(transport, policy.mount)
    if used is None:
        report["errors"].append(
            "pool usage could not be measured; findings and sentinel left as they were"
        )
        return report
    report["measured_used"] = used
    report["pool_status"] = _pool_status(used, policy)
    if used >= WARN_BYTES:
        db.upsert_watch_finding(
            key=FINDING_USAGE,
            detector=DETECTOR,
            severity="warn",
            subject="pool",
            evidence={
                "measured_used": used,
                "warn_bytes": WARN_BYTES,
                "target_bytes": policy.target_bytes,
                "cap_bytes": policy.cap_bytes,
            },
            state="open",
            actor="storage",
        )
    else:
        _close_if_live(db, FINDING_USAGE)
    if used >= policy.cap_bytes:
        existing = read_sentinel(transport, policy) or {}
        since = str(existing.get("since") or "") or utc_now_iso()
        payload = {
            "measured_used": used,
            "cap": policy.cap_bytes,
            "target": policy.target_bytes,
            "since": since,
            "freeing": FREEING,
        }
        written = write_sentinel(transport, policy, payload)
        db.upsert_watch_finding(
            key=FINDING_OVER_CAP,
            detector=DETECTOR,
            severity="critical",
            subject="pool",
            evidence=payload,
            state="open",
            actor="storage",
        )
        if not written:
            report["errors"].append("the head sentinel could not be written")
    elif used <= policy.target_bytes:
        if clear_sentinel(transport, policy):
            _close_if_live(db, FINDING_OVER_CAP)
        else:
            report["errors"].append("the head sentinel could not be cleared")
    nodes = list(
        getattr(getattr(cfg, "fleet", None), "nodes", None)
        or transport.fleet_config.nodes
    )
    scan_error = ""
    scanned = False
    for node in nodes:
        key = FLOOR_FINDING_PREFIX + node.node_id
        free_bytes = node_free(transport, node, policy.node_target_path)
        if free_bytes is None:
            report["errors"].append(f"{node.node_id}: df unavailable")
            continue
        row = {
            "node_id": node.node_id,
            "free_bytes": free_bytes,
            "floor_bytes": policy.node_floor_free_bytes,
        }
        if free_bytes < policy.node_floor_free_bytes:
            images, error = classify_images(transport, node, repo_dir)
            scanned = True
            if error and not scan_error:
                scan_error = error
                _scan_unavailable(db, policy.probe_host, error)
                report["errors"].append(f"image attribution unavailable: {error}")
            unreferenced_gb = round(
                sum(float(i["gb"]) for i in images if i["class"] == "unreferenced"), 3
            )
            unattributed_gb = round(
                sum(
                    float(i["gb"])
                    for i in images
                    if i["class"] in {"no digest", "unattributed"}
                ),
                3,
            )
            evidence = {
                **row,
                "images": images,
                "unreferenced_gb": unreferenced_gb,
                "unattributed_gb": unattributed_gb,
                "freeing": _floor_freeing(node.node_id, images),
            }
            db.upsert_watch_finding(
                key=key,
                detector=DETECTOR,
                severity="warn",
                subject=node.node_id,
                evidence=evidence,
                state="open",
                actor="storage",
            )
            row.update(
                {
                    "below_floor": True,
                    "images": images,
                    "unreferenced_gb": unreferenced_gb,
                    "unattributed_gb": unattributed_gb,
                    "freeing": evidence["freeing"],
                }
            )
        else:
            _close_if_live(db, key)
            row["below_floor"] = False
        report["nodes"].append(row)
    if scanned and not scan_error:
        _close_if_live(db, FINDING_SCAN)
    if repo_dir is not None:
        hits = readme_drift(db, repo_dir)
        report["readme_stale"] = hits
        fired = {README_FINDING_PREFIX + hit["arm"] for hit in hits}
        for hit in hits:
            db.upsert_watch_finding(
                key=README_FINDING_PREFIX + hit["arm"],
                detector=DETECTOR,
                severity="warn",
                subject=hit["arm"],
                evidence=hit,
                state="open",
                actor="storage",
            )
        for row in db.list_watch_findings():
            if (
                row.detector == DETECTOR
                and row.key.startswith(README_FINDING_PREFIX)
                and row.key not in fired
            ):
                _close_if_live(db, row.key)
    return report


def clear_gate(
    db: Any,
    *,
    transport: Any,
    policy: Policy | None = None,
    repo_dir: Path | str | None = None,
    cfg: Any = None,
    actor: str = "operator",
    clock: Any = time.time,
) -> dict[str, Any]:
    """Clear the head sentinel, close the critical, and record who measured what."""
    _ = clock
    policy = policy or load_policy(repo_dir, factory=factory_overrides(cfg), db=db)
    used = measure(transport, policy.mount)
    removed = clear_sentinel(transport, policy)
    row = db.get_watch_finding(FINDING_OVER_CAP)
    if row is not None and row.state in LIVE_STATES:
        db.close_watch_finding(FINDING_OVER_CAP, actor=actor)
    db.append_event(
        "storage",
        "sentinel",
        "storage.sentinel_cleared",
        actor=actor,
        payload={
            "measured_used": used,
            "cap_bytes": policy.cap_bytes,
            "target_bytes": policy.target_bytes,
            "removed": removed,
        },
    )
    return {
        "cleared": removed,
        "measured_used": used,
        "target_bytes": policy.target_bytes,
        "cap_bytes": policy.cap_bytes,
        "pool_status": _pool_status(used, policy),
        "actor": actor,
    }


def status(
    db: Any,
    *,
    repo_dir: Path | str | None = None,
    cfg: Any = None,
    transport: Any = None,
    policy: Policy | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """The page and ``autofactory storage status``: live numbers when a transport is given."""
    policy_error = ""
    try:
        policy = policy or load_policy(
            repo_dir, factory=factory_overrides(cfg), db=db
        )
    except PolicyError as exc:
        policy_error = str(exc)
        policy = _validated(DEFAULTS, "defaults")
    measured = measure(transport, policy.mount) if transport is not None else None
    findings = [
        finding for finding in db.list_watch_findings() if finding.detector == DETECTOR
    ]
    last_measured = measured
    if last_measured is None:
        for finding in findings:
            value = finding.evidence.get("measured_used")
            if isinstance(value, int) and not isinstance(value, bool):
                last_measured = value
                break
    nodes = [
        {**finding.evidence, "key": finding.key, "state": finding.state}
        for finding in findings
        if finding.key.startswith(FLOOR_FINDING_PREFIX)
    ]
    task = db.get_scheduled_task(WARDEN_TASK)
    warden_age_s: int | None = None
    if task is not None:
        stamp = task.last_finished_at or task.last_started_at
        if stamp:
            try:
                finished = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                warden_age_s = max(
                    0, int(time.time() - finished.timestamp())
                )
            except (TypeError, ValueError):
                warden_age_s = None
    over = next(
        (
            finding
            for finding in findings
            if finding.key == FINDING_OVER_CAP and finding.state != "closed"
        ),
        None,
    )
    return {
        "policy": policy.to_dict(),
        "policy_error": policy_error,
        "measured_used": measured,
        "last_measured": last_measured,
        "target_bytes": policy.target_bytes,
        "cap_bytes": policy.cap_bytes,
        "warn_bytes": WARN_BYTES,
        "pool_status": _pool_status(last_measured, policy),
        "summary": db.storage_summary(),
        "unpaired": db.unpaired_freed(),
        "ledger": [entry.to_dict() for entry in db.list_storage_entries(limit=limit)],
        "findings": [finding.to_dict() for finding in findings],
        "sentinel": read_sentinel(transport, policy) if transport is not None else None,
        "over_cap_finding": over.to_dict() if over is not None else None,
        "nodes": nodes,
        "preauthorized": [
            {"subject": subject, "used": db.storage_preauthorized_used(subject)}
            for subject in policy.preauthorized
        ],
        "last_warden": task.to_dict() if task is not None else None,
        "last_warden_age_s": warden_age_s,
    }

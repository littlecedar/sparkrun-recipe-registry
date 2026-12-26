#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rank registry arms for retirement, and propose lane moves, from recorded evidence.

Why this exists.  The registry keeps room for newer models only if old arms
leave, and an arm leaves safely only when the evidence says nothing is using
it: no live serve, no work inside the grace window, no open gate, no operator
hold.  This tool answers that question deterministically — two runs on one tree
are byte-identical — so the page, the CLI and the conservation gate can all
quote the same ranked list.  It is read-only: ``--backfill`` previews the
benchmark-tree mapping with ``--dry-run`` but refuses a real write because the
Temporal domain store has no ``receipt_history`` table (recorded capability gap).

Usage:
    uv run python -B tools/retire-select.py
    uv run python -B tools/retire-select.py --json --now 2026-12-15T00:00:00Z
    uv run python -B tools/retire-select.py --lanes --top 20
    uv run python -B tools/retire-select.py --explain recipes/qwen3/zz-…yaml
    uv run python -B tools/retire-select.py --backfill --dry-run

Inputs (all read-only): the shipped recipes, the Temporal domain DB's receipts,
items, gates and open stage runs (default ``~/.local/share/autofactory-temporal/
factory.db``, resolved with Temporal's config file and ``AUTOFACTORY_TEMPORAL_*``
environment overrides), ``hf cache ls --format json`` for whole-repo sizes, live
arm containers over Temporal's ``fleet.toml`` SSH transport, the reference scan
over ``tests/ benchmarking/ mods/ tools/ plugins/``, and the operator's holds in
Temporal's ``<state_dir>/retirement-selection.json``.  A ``receipt_history``
table is read when an existing database carries one; Temporal's schema does not.

Score (0–100; ``--explain`` prints every component, raw and weighted):
    score = 100 × (0.30·recency + 0.20·verdict + 0.20·duplication
                 + 0.15·orphan + 0.10·probe + 0.05·cheap_rebuild)

Determinism: no wall clock (``--now`` defaults to the newest evidence), no
environment-derived ordering, every collection sorted, ties broken by
(score desc, model GB desc, arm path asc).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_cache_audit():
    """``tools/cache-audit.py`` by path, as ``tests/test_cache_audit.py:85`` does."""
    path = REPO_ROOT / "tools" / "cache-audit.py"
    spec = importlib.util.spec_from_file_location("cache_audit", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["cache_audit"] = module
    spec.loader.exec_module(module)
    return module


cache_audit = _load_cache_audit()

TEMPORAL_APP = "autofactory-temporal"
DEFAULT_STATE_DIR = Path.home() / ".local" / "share" / TEMPORAL_APP
DEFAULT_CONFIG_FILE = Path.home() / ".config" / TEMPORAL_APP / "config.toml"
DEFAULT_FLEET_CONFIG = Path.home() / ".config" / "autofactory" / "fleet.toml"
ENV_CONFIG_FILE = "AUTOFACTORY_TEMPORAL_CONFIG_FILE"
ENV_STATE_DIR = "AUTOFACTORY_TEMPORAL_STATE_DIR"
ENV_DOMAIN_DB_PATH = "AUTOFACTORY_TEMPORAL_DOMAIN_DB_PATH"
ENV_FLEET_CONFIG_PATH = "AUTOFACTORY_TEMPORAL_FLEET_CONFIG_PATH"
RETIREMENT_SELECTION = "retirement-selection.json"
SPARKRUN_CONTAINER_RE = re.compile(
    r"^sparkrun_(?P<task>[A-Za-z0-9][A-Za-z0-9_.-]*)_(?:solo|node_\d+)$"
)


class ConfigError(ValueError):
    """Temporal configuration is malformed or unreadable."""


class ProbeError(RuntimeError):
    """The live fleet probe could not prove running containers (fail closed)."""


class BackfillUnavailable(RuntimeError):
    """The Temporal domain store has no receipt_history table to write."""


SCHEMA = 1
WEIGHTS = {
    "recency": 0.30,
    "verdict": 0.20,
    "duplication": 0.20,
    "orphan": 0.15,
    "probe": 0.10,
    "cheap_rebuild": 0.05,
}
RECENCY_HORIZON_DAYS = 180.0
IN_WORK_DAYS = 7.0
DUP_CAP = 4
BIG_MODEL_GB = 100.0
SCAN_DIRS = ("tests", "benchmarking", "mods", "tools", "plugins")
# Generated snapshots name every shipped arm; the retirement PR regenerates the
# census (`recipe-census.py --write`), so it is not a reference that blocks one.
SCAN_SKIP = frozenset(
    {
        "tools/recipe-census.json",
        "tools/recipe-updates-accepted.json",
        "tools/refresh-sweep-accepted.json",
        "tools/retire-accepted.json",
    }
)
# Deliberate exceptions to the recent-observation veto. Only that veto is lifted;
# a live serve, a pending gate or an operator hold still vetoes the arm.
ACCEPT_DEFAULT = "tools/retire-accepted.json"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

_SIZE_TOKEN = re.compile(r"^\d+(?:\.\d+)?[Bb]$")
_DATE_TOKEN = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")
_MODEL_KEY = re.compile(r"(?m)^model:[ \t]*['\"]?([^'\"\s#]+)")
_REVISION_KEY = re.compile(r"(?m)^model_revision:[ \t]*['\"]?([^'\"\s#]+)")
_CONTAINER_KEY = re.compile(r"(?m)^container:[ \t]*['\"]?([^'\"\s#]+)")
_STEM_SHAPE = re.compile(r"^[a-z0-9][a-z0-9._-]{19,}$")
_MODS_BLOCK = re.compile(r"(?m)^mods:[ \t]*$")
_MODS_INLINE = re.compile(r"(?m)^mods:[ \t]*\[(?!\s*\])")
_MOD_ENTRY = re.compile(r"(?m)^[ \t]+-[ \t]*\S")
_FATAL_SIGNATURES = (
    "out of memory",
    "outofmemory",
    "oom-kill",
    "oom_kill",
    "boot_failed",
    "boot failed",
    "non-zero exit",
    "exit code 1",
    "exit code 2",
    "rc=1",
    "rc=2",
    "returncode=1",
    "returncode=2",
)


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def parse_iso(text: str | None) -> datetime | None:
    """One ISO stamp as UTC; a bare date is midnight UTC. ``None`` when empty."""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Recipes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Arm:
    path: str
    lane: str
    stem: str
    model: str
    revision: str
    container: str
    has_mods: bool
    family: str

    @property
    def repo(self) -> str:
        """The HF repo the arm names: ``org/name`` without a ``:quant`` suffix."""
        return self.model.split(":", 1)[0]


def family_key(model: str) -> str:
    """Cut after the first parameter-count token, else after the third segment.

    ``example/Model-7B`` -> ``Model-7B``; ``example/Model-122B-GGUF:UD``
    -> ``Model-122B``; ``harness-hub/Inkling-2-Mini-pi-adapted`` ->
    ``Inkling-2-Mini``; ``example/Model-V4.1-Flash-1017`` ->
    ``Model-V4.1-Flash``.
    """
    name = str(model or "").strip().rsplit("/", 1)[-1].split(":", 1)[0]
    parts = [p for p in name.split("-") if p]
    for index, part in enumerate(parts):
        if _SIZE_TOKEN.match(part):
            return "-".join(parts[: index + 1])
    return "-".join(parts[:3])


def declares_mods(text: str) -> bool:
    """True when the recipe's ``mods:`` list carries at least one entry."""
    if _MODS_INLINE.search(text):
        return True
    match = _MODS_BLOCK.search(text)
    if match is None:
        return False
    for line in text[match.end() :].splitlines():
        if line.strip() and not line.startswith((" ", "\t")):
            break
        if _MOD_ENTRY.match(line):
            return True
    return False


def _first(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group(1).strip() if match else ""


def _arm_from_text(path: str, text: str) -> Arm:
    parts = path.split("/")
    model = _first(_MODEL_KEY, text)
    return Arm(
        path=path,
        lane=parts[1] if len(parts) > 2 else "",
        stem=parts[-1][: -len(".yaml")] if parts[-1].endswith(".yaml") else parts[-1],
        model=model,
        revision=_first(_REVISION_KEY, text),
        container=_first(_CONTAINER_KEY, text),
        has_mods=declares_mods(text),
        family=family_key(model),
    )


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=120, check=False
    )


def _recipes_at_base(root: Path, base: str) -> dict[str, str]:
    """``path -> text`` for ``recipes/**/*.yaml`` at *base*, one archive read."""
    proc = subprocess.run(
        ["git", "-C", str(root), "archive", "--format=tar", base, "recipes"],
        capture_output=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"retire-select: git archive {base}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    import io

    texts: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as archive:
        for member in archive.getmembers():
            if not member.isfile() or not member.name.endswith(".yaml"):
                continue
            if member.name.count("/") != 2:  # recipes/<lane>/<arm>.yaml only
                continue
            handle = archive.extractfile(member)
            if handle is not None:
                texts[member.name] = handle.read().decode("utf-8", "replace")
    return texts


def load_recipes(root: Path, base: str | None = None) -> tuple[list[Arm], dict[str, str]]:
    """Every shipped recipe, plus the raw texts the input digest hashes."""
    if base:
        texts = _recipes_at_base(root, base)
    else:
        texts = {
            path.relative_to(root).as_posix(): path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(root.glob("recipes/*/*.yaml"))
        }
    arms = [_arm_from_text(path, text) for path, text in sorted(texts.items())]
    return [arm for arm in arms if arm.model], texts


def doc_dates(root: Path, base: str | None = None) -> dict[str, str]:
    """``recipe path -> last commit date`` (the recipe doc's mtime), one git log."""
    rev = base or "HEAD"
    proc = _git(root, "log", "--format=%x00%cI", "--name-only", rev, "--", "recipes")
    if proc.returncode != 0:
        return {}
    dates: dict[str, str] = {}
    for chunk in proc.stdout.split("\x00")[1:]:
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        if not lines:
            continue
        stamp = lines[0].strip()
        for path in lines[1:]:
            dates.setdefault(path.strip(), stamp)
    return dates


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Evidence:
    at: datetime | None
    observed_at: datetime | None
    verdict: str  # none | healthy | failed | unknown
    measured: bool
    source: str
    dates: dict[str, str] = field(default_factory=dict)


def receipt_verdict(boot_verdict: str, oom_verdict: str, measured: bool) -> tuple[str, bool]:
    """One receipt as ``(verdict, measured)``; every non-clean verdict is a failure."""
    boot = str(boot_verdict or "").strip().lower()
    oom = str(oom_verdict or "").strip().lower()
    if oom not in ("", "clean", "unknown"):
        return "failed", False
    if boot in ("healthy", "ready"):
        return "healthy", bool(measured)
    if boot:
        return "failed", False
    return ("healthy", True) if measured else ("unknown", False)


def build_evidence(
    receipt: dict[str, Any] | None,
    history: Iterable[dict[str, Any]],
    doc_date: str | None,
) -> Evidence:
    """Merge the three sources; newest observation decides the verdict."""
    observations: list[tuple[datetime, str, bool, str]] = []
    dates: dict[str, str] = {}
    if receipt is not None:
        at = parse_iso(str(receipt.get("created_at") or ""))
        if at is not None:
            verdict, measured = receipt_verdict(
                str(receipt.get("boot_verdict") or ""),
                str(receipt.get("oom_verdict") or ""),
                bool(receipt.get("measured")),
            )
            source = str(receipt.get("receipt_dir") or receipt.get("id") or "receipt")
            observations.append((at, verdict, measured, source))
            dates["receipt"] = iso(at) or ""
    history_stamps: list[datetime] = []
    for row in history:
        at = parse_iso(str(row.get("observed_at") or ""))
        if at is None:
            continue
        history_stamps.append(at)
        observations.append(
            (at, str(row.get("verdict") or "unknown"), False, str(row.get("source") or "receipt_history"))
        )
    if history_stamps:
        dates["history"] = iso(max(history_stamps)) or ""
    doc = parse_iso(doc_date)
    if doc is not None:
        dates["doc"] = iso(doc)
    if observations:
        observations.sort(key=lambda item: (item[0], item[3]))
        newest = observations[-1]
        verdict, measured, source = newest[1], newest[2], newest[3]
        observed_at: datetime | None = newest[0]
    else:
        verdict, measured, source, observed_at = "none", False, "", None
    stamps = [at for at, _, _, _ in observations] + ([doc] if doc is not None else [])
    return Evidence(
        at=max(stamps) if stamps else None,
        observed_at=observed_at,
        verdict=verdict,
        measured=measured,
        source=source,
        dates=dates,
    )


# ---------------------------------------------------------------------------
# Reference scan
# ---------------------------------------------------------------------------


def _needle_hit(line: str, needle: str) -> bool:
    pattern = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(needle) + r"(?![A-Za-z0-9_.-])")
    return pattern.search(line) is not None


def reference_scan(
    root: Path, arms: Iterable[Arm], base: str | None = None
) -> tuple[set[str], dict[str, list[str]]]:
    """``(referenced arm paths, arm path -> hit lines)`` outside recipes and attic.

    Needles are each arm's model id and stem (the receipt basename is the stem:
    ``~/benchmarks/<lane>-<date>/<stem>``). A hit means the arm or its model is
    named by the tests, benchmarking, mods, tools or plugins trees, so retiring
    it would break a reference and its bytes are not a clean orphan.
    """
    arms = list(arms)
    needle_arms: dict[str, set[str]] = {}
    for arm in arms:
        for needle in (arm.repo, arm.stem):
            if needle:
                needle_arms.setdefault(needle, set()).add(arm.path)
    if not needle_arms:
        return set(), {}
    if base:
        listing = _git(root, "ls-tree", "-d", "--name-only", base, "--", *SCAN_DIRS)
        dirs = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
    else:
        dirs = [name for name in SCAN_DIRS if (root / name).is_dir()]
    if not dirs:
        return set(), {}
    argv = ["git", "-C", str(root), "grep", "-n", "-F"]
    for needle in sorted(needle_arms):
        argv.extend(["-e", needle])
    if base:
        argv.append(base)
    argv.extend(["--", *dirs])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode not in (0, 1):
        raise SystemExit(f"retire-select: git grep failed: {proc.stderr.strip()}")
    referenced: set[str] = set()
    arm_hits: dict[str, list[str]] = {}
    for line in proc.stdout.splitlines():
        path, sep, text = line.partition(":")
        if not sep:
            continue
        if base is None and path in SCAN_SKIP:
            continue
        for needle, paths in needle_arms.items():
            if needle not in text or not _needle_hit(text, needle):
                continue
            referenced.update(paths)
            for arm_path in sorted(paths):
                arm_hits.setdefault(arm_path, []).append(line)
    return referenced, arm_hits


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def _image_repo(reference: str) -> str:
    repo = str(reference or "").split("@", 1)[0]
    parts = repo.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        parts = parts[1:]
    return "/".join(parts)


def repo_owner(root: Path) -> str:
    """The GHCR/Docker namespace this checkout publishes into, from its remote."""
    proc = _git(root, "config", "--get", "remote.origin.url")
    url = proc.stdout.strip()
    match = re.search(r"[:/]([^/:]+)/[^/]+?(?:\.git)?$", url)
    return match.group(1).lower() if match else ""


def is_local_image(reference: str, owner: str) -> bool:
    """True when the arm's image is this repo's build or a carried local tag.

    A reference without a digest cannot be pulled reproducibly (``oci-relay``
    carries), and this repo's Dockerfiles/workflows publish under the owner's
    namespace (``littlecedar/…``, ``ghcr.io/littlecedar/…``).
    """
    ref = str(reference or "").strip()
    if not ref:
        return False
    if "@sha256:" not in ref:
        return True
    repo = _image_repo(ref)
    return bool(owner) and repo.split("/", 1)[0].lower() == owner


def score_components(
    arm: Arm,
    evidence: Evidence,
    *,
    now: datetime,
    family_count: int,
    repo_count: int,
    rev_count: int,
    size_gb: float,
    owner: str,
) -> dict[str, float]:
    """The six raw components, each in 0..1."""
    if evidence.at is None:
        age_days = RECENCY_HORIZON_DAYS
    else:
        age_days = max((now - evidence.at).total_seconds() / 86400.0, 0.0)
    recency = min(age_days, RECENCY_HORIZON_DAYS) / RECENCY_HORIZON_DAYS
    if evidence.verdict == "healthy":
        verdict = 0.0 if evidence.measured else 0.2
    elif evidence.verdict == "failed":
        verdict = 1.0
    else:
        verdict = 0.5
    duplication = min(max(family_count - 1, 0), DUP_CAP) / DUP_CAP
    # Orphan is recipe uniqueness, not reference emptiness: a test or a doc may
    # name a model it does not serve (the reference scan reports those, and the
    # deletion step reads them), but only another shipped recipe keeps the repo.
    if repo_count == 1:
        orphan = 1.0
    elif rev_count == 1:
        orphan = 0.5
    else:
        orphan = 0.0
    probe = 1.0 if arm.lane == "explore" or arm.stem.startswith("zz-") else 0.0
    cheap_rebuild = 1.0 - (
        0.4 * (1.0 if arm.has_mods else 0.0)
        + 0.3 * (1.0 if is_local_image(arm.container, owner) else 0.0)
        + 0.3 * (1.0 if size_gb >= BIG_MODEL_GB else 0.0)
    )
    return {
        "recency": recency,
        "verdict": verdict,
        "duplication": duplication,
        "orphan": orphan,
        "probe": probe,
        "cheap_rebuild": cheap_rebuild,
    }


def weighted(components: dict[str, float]) -> dict[str, float]:
    return {name: round(WEIGHTS[name] * value, 6) for name, value in components.items()}


def total_score(components: dict[str, float]) -> float:
    return round(100.0 * sum(WEIGHTS[name] * value for name, value in components.items()), 1)


def _choice_hold(choices: dict[tuple[str, str], dict[str, Any]], kind: str, target: str) -> bool:
    row = choices.get((kind, target))
    return bool(row and int(row.get("hold") or 0))


def rank(
    arms: list[Arm],
    *,
    receipts: dict[str, dict[str, Any]],
    history: dict[str, list[dict[str, Any]]],
    doc_dates_by_path: dict[str, str],
    sizes: dict[str, float],
    running_tids: set[str] | None,
    tid_recipe: dict[str, str],
    choices: dict[tuple[str, str], dict[str, Any]],
    gate_paths: dict[str, str],
    owner: str,
    now: datetime,
    accepted_in_work: set[str] | None = None,
) -> dict[str, Any]:
    """The ranked document: scored arms, vetoed arms with reasons, and lanes."""
    accepted_in_work = accepted_in_work or set()
    family_counts: dict[str, int] = {}
    repo_arms: dict[str, list[str]] = {}
    rev_arms: dict[tuple[str, str], list[str]] = {}
    for arm in arms:
        family_counts[arm.family] = family_counts.get(arm.family, 0) + 1
        repo_arms.setdefault(arm.repo, []).append(arm.path)
        rev_arms.setdefault((arm.repo, arm.revision), []).append(arm.path)

    live_paths: set[str] = set()
    if running_tids is not None:
        live_paths = {tid_recipe[tid] for tid in running_tids if tid in tid_recipe}

    scored: list[dict[str, Any]] = []
    vetoed: list[dict[str, str]] = []
    lane_holds = {target for (kind, target), row in choices.items() if kind == "lane" and _choice_hold(choices, kind, target)}
    for arm in sorted(arms, key=lambda item: item.path):
        evidence = build_evidence(
            receipts.get(arm.path), history.get(arm.path, []), doc_dates_by_path.get(arm.path)
        )
        reasons: list[str] = []
        if arm.path in live_paths:
            reasons.append("live serve")
        if (
            arm.path not in accepted_in_work
            and evidence.observed_at is not None
            and (now - evidence.observed_at).total_seconds() < IN_WORK_DAYS * 86400.0
        ):
            reasons.append(f"in work (newest observation {iso(evidence.observed_at)})")
        if arm.path in gate_paths:
            reasons.append(f"pending gate {gate_paths[arm.path]}")
        if _choice_hold(choices, "arm", arm.path):
            reasons.append("held (arm)")
        elif arm.lane in lane_holds:
            reasons.append("held (lane)")
        if reasons:
            vetoed.append({"path": arm.path, "lane": arm.lane, "reason": "; ".join(reasons)})
            continue
        size_gb = round(sizes.get(arm.repo, 0.0), 1)
        components = score_components(
            arm,
            evidence,
            now=now,
            family_count=family_counts.get(arm.family, 1),
            repo_count=len(repo_arms.get(arm.repo, [arm.path])),
            rev_count=len(rev_arms.get((arm.repo, arm.revision), [arm.path])),
            size_gb=size_gb,
            owner=owner,
        )
        scored.append(
            {
                "path": arm.path,
                "lane": arm.lane,
                "score": total_score(components),
                "model_gb": size_gb,
                "family": arm.family,
                "verdict": evidence.verdict,
                "evidence_at": iso(evidence.at),
                "components": weighted(components),
                "_raw": components,
                "_evidence": evidence,
            }
        )
    scored.sort(key=lambda row: (-row["score"], -row["model_gb"], row["path"]))
    lanes = _lane_rows(
        arms,
        scored,
        vetoed,
        lane_holds=lane_holds,
        sizes=sizes,
        repo_arms=repo_arms,
    )
    return {"arms": scored, "vetoed": vetoed, "lanes": lanes}


def _lane_rows(
    arms: list[Arm],
    scored: list[dict[str, Any]],
    vetoed: list[dict[str, str]],
    *,
    lane_holds: set[str],
    sizes: dict[str, float],
    repo_arms: dict[str, list[str]],
) -> list[dict[str, Any]]:
    """One row per lane: what a whole-lane move would take, and what it leaves."""
    by_lane: dict[str, list[Arm]] = {}
    for arm in arms:
        by_lane.setdefault(arm.lane, []).append(arm)
    scored_by_path = {row["path"]: row for row in scored}
    vetoed_by_path = {row["path"]: row for row in vetoed}
    rows: list[dict[str, Any]] = []
    for lane in sorted(by_lane):
        lane_arms = sorted(by_lane[lane], key=lambda item: item.path)
        held = [arm.path for arm in lane_arms if "held (arm)" in vetoed_by_path.get(arm.path, {}).get("reason", "")]
        lane_hold = lane in lane_holds
        hard_blocked = [
            arm.path
            for arm in lane_arms
            if arm.path in vetoed_by_path and "held (" not in vetoed_by_path[arm.path]["reason"]
        ]
        scored_arms = [arm for arm in lane_arms if arm.path in scored_by_path]
        whole = bool(scored_arms) and not hard_blocked and not lane_hold
        partial = len(lane_arms) >= 2 and bool(scored_arms) and not lane_hold
        retires = [arm.path for arm in scored_arms]
        retire_set = set(retires)
        reclaimable = 0.0
        for repo in sorted({arm.repo for arm in scored_arms}):
            if all(path in retire_set for path in repo_arms.get(repo, [])):
                reclaimable += sizes.get(repo, 0.0)
        rows.append(
            {
                "lane": lane,
                "arms": len(lane_arms),
                "scored": len(scored_arms),
                "score": max((scored_by_path[arm.path]["score"] for arm in scored_arms), default=0.0),
                "retires": retires,
                "skipped": held,
                "reclaimable_gb": round(reclaimable, 1),
                "whole": whole,
                "partial": partial,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Input gathering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemporalConfig:
    """The Temporal configuration files this tool reads, resolved like Temporal's."""

    state_dir: Path
    db_path: Path
    fleet_config_path: Path


def _read_temporal_config_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read Temporal config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Temporal config {path} must hold a TOML table")
    return data


def load_temporal_config(env: Mapping[str, str] | None = None) -> TemporalConfig:
    """Resolve Temporal's config precedence: defaults, config TOML, env overrides."""
    environ = os.environ if env is None else env
    config_choice = str(environ.get(ENV_CONFIG_FILE) or "").strip()
    config_path = Path(config_choice).expanduser() if config_choice else DEFAULT_CONFIG_FILE
    values = _read_temporal_config_file(config_path)
    raw_state = environ.get(ENV_STATE_DIR) or values.get("state_dir")
    raw_db = environ.get(ENV_DOMAIN_DB_PATH) or values.get("domain_db_path")
    raw_fleet = environ.get(ENV_FLEET_CONFIG_PATH) or values.get("fleet_config_path")
    state_text = str(raw_state or "").strip()
    state_dir = Path(state_text or str(DEFAULT_STATE_DIR)).expanduser().resolve()
    if raw_db is not None and str(raw_db).strip():
        domain_db = Path(str(raw_db)).expanduser().resolve()
    else:
        domain_db = state_dir / "factory.db"
    fleet_text = str(raw_fleet or "").strip()
    fleet_path = Path(fleet_text or str(DEFAULT_FLEET_CONFIG)).expanduser().resolve()
    return TemporalConfig(state_dir=state_dir, db_path=domain_db,
                          fleet_config_path=fleet_path)


def db_path() -> Path:
    """The Temporal domain database path from Temporal's config/env."""
    return load_temporal_config().db_path


def _recipe_path_from_spec(raw: Any) -> str:
    """The recipe path Temporal stores in an item's spec (or imported legacy fields)."""
    if isinstance(raw, str):
        try:
            spec = json.loads(raw)
        except ValueError:
            return ""
    elif isinstance(raw, Mapping):
        spec = dict(raw)
    else:
        return ""
    if not isinstance(spec, dict):
        return ""
    for value in (
        spec.get("recipe_path"),
        ((spec.get("legacy_import") or {}).get("legacy_fields") or {}).get("recipe_path")
        if isinstance(spec.get("legacy_import"), dict)
        else "",
        (
            ((spec.get("support") or {}).get("verification_boot") or {}).get("recipe_path")
            if isinstance(spec.get("support"), dict)
            else ""
        ),
    ):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _flatten_hold_values(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple, set)):
        return [str(value) for value in raw if isinstance(value, str)]
    return []


def load_holds(state_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Read operator holds from Temporal's retirement-selection.json."""
    path = Path(state_dir) / RETIREMENT_SELECTION
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ConfigError(f"{path} must hold a JSON object")
    choices: dict[tuple[str, str], dict[str, Any]] = {}

    def add(kind: str, target: str) -> None:
        clean = target.strip()
        if not clean:
            return
        if kind not in ("arm", "lane"):
            kind = "arm" if ("/" in clean or clean.endswith((".yaml", ".yml"))) else "lane"
        choices[(kind, clean)] = {
            "target_kind": kind,
            "target": clean,
            "hold": 1,
        }

    raw_holds = payload.get("holds") or []
    if isinstance(raw_holds, Mapping):
        for key, value in raw_holds.items():
            key_name = str(key).strip().lower()
            kind = {"arm": "arm", "arms": "arm", "lane": "lane", "lanes": "lane"}.get(
                key_name, ""
            )
            for target in _flatten_hold_values(value):
                add(kind, target)
    else:
        for target in _flatten_hold_values(raw_holds):
            add("", target)
    for row in payload.get("selected") or []:
        if isinstance(row, Mapping) and row.get("hold"):
            add(str(row.get("target_kind") or ""), str(row.get("target") or ""))
    return choices


def gather_db(path: Path, *, state_dir: Path | None = None) -> dict[str, Any]:
    """Read Temporal receipts, gates, stage runs and holds; a missing DB is empty."""
    empty = {
        "receipts": {},
        "history": {},
        "choices": {},
        "gate_paths": {},
        "tid_recipe": {},
        "db_max": "",
    }
    if not path.exists():
        return empty
    try:
        conn = sqlite3.connect(str(path), timeout=10)
    except sqlite3.Error as exc:
        raise ConfigError(f"cannot open Temporal database {path}: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        items: dict[str, str] = {}
        if "items" in tables:
            for row in conn.execute("SELECT id, spec_json FROM items"):
                items[str(row["id"])] = _recipe_path_from_spec(row["spec_json"])
        receipts: dict[str, dict[str, Any]] = {}
        tid_recipe: dict[str, str] = {}
        db_max = ""
        if "receipts" in tables:
            for row in conn.execute(
                "SELECT id, recipe_path, boot_verdict, oom_verdict, measured, receipt_dir, "
                "sparkrun_task_id, created_at FROM receipts ORDER BY created_at ASC, id ASC"
            ):
                recipe = str(row["recipe_path"] or "").strip()
                if not recipe:
                    continue
                created = str(row["created_at"] or "")
                receipts[recipe] = {
                    "id": row["id"],
                    "recipe_path": recipe,
                    "created_at": created,
                    "boot_verdict": row["boot_verdict"],
                    "oom_verdict": row["oom_verdict"],
                    "measured": bool(row["measured"]),
                    "receipt_dir": row["receipt_dir"],
                    "sparkrun_task_id": str(row["sparkrun_task_id"] or ""),
                }
                if created > db_max:
                    db_max = created
                tid = str(row["sparkrun_task_id"] or "").strip()
                if tid:
                    tid_recipe[tid] = recipe
        history: dict[str, list[dict[str, Any]]] = {}
        if "receipt_history" in tables:
            for row in conn.execute(
                "SELECT recipe_path, observed_at, verdict, source, pool_used_gb "
                "FROM receipt_history ORDER BY observed_at ASC, recipe_path ASC, verdict ASC"
            ):
                history.setdefault(str(row["recipe_path"]), []).append(dict(row))
        gate_paths: dict[str, str] = {}
        if "gates" in tables:
            for row in conn.execute(
                "SELECT id, item_id FROM gates WHERE status IN ('pending', 'deferred') "
                "ORDER BY requested_at ASC, id ASC"
            ):
                recipe = items.get(str(row["item_id"]), "")
                if recipe:
                    gate_paths.setdefault(recipe, str(row["id"]))
        if "stage_runs" in tables:
            for row in conn.execute(
                "SELECT item_id, remote_task_id FROM stage_runs "
                "WHERE finished_at = '' AND remote_task_id != '' "
                "ORDER BY started_at ASC, id ASC"
            ):
                recipe = items.get(str(row["item_id"]), "")
                tid = str(row["remote_task_id"] or "").strip()
                if recipe and tid:
                    tid_recipe[tid] = recipe
        chosen_state = Path(state_dir) if state_dir is not None else load_temporal_config().state_dir
        choices = load_holds(chosen_state)
        return {
            "receipts": receipts,
            "history": history,
            "choices": choices,
            "gate_paths": gate_paths,
            "tid_recipe": tid_recipe,
            "db_max": db_max,
        }
    finally:
        conn.close()


def cache_listing() -> list[dict[str, Any]]:
    """``hf cache ls --format json``; empty when ``hf`` is absent or fails."""
    try:
        proc = subprocess.run(
            ["hf", "cache", "ls", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    try:
        payload = json.loads(proc.stdout or "[]")
    except ValueError:
        return []
    return payload if isinstance(payload, list) else []


def listing_sizes(listing: Iterable[dict[str, Any]]) -> dict[str, float]:
    """``repo_id -> GB`` in the listing's own GB unit (``_size_in`` / 1024³)."""
    sizes: dict[str, float] = {}
    for row in listing:
        repo = str(row.get("repo_id") or "").strip()
        size = str(row.get("size") or "").strip()
        if not repo or not size:
            continue
        value = cache_audit._size_in(size)
        if value is None:
            continue
        sizes[repo] = value / float(1024**3)
    return sizes


def listing_digest(listing: Iterable[dict[str, Any]]) -> str:
    lines = sorted(f"{row.get('repo_id', '')}\t{row.get('size', '')}" for row in listing)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _fleet_probe_targets(
    path: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """(cluster table, ssh nodes) from Temporal's fleet.toml; None when absent."""
    if not path.is_file():
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProbeError(f"cannot read fleet config {path}: {exc}") from exc
    cluster = data.get("cluster")
    raw_nodes = data.get("nodes")
    if not isinstance(cluster, dict) or not isinstance(raw_nodes, list):
        raise ProbeError(f"fleet config {path} must define [cluster] and [[nodes]]")
    ssh_user = str(cluster.get("ssh_user") or "").strip()
    if not ssh_user:
        raise ProbeError(f"fleet config {path} [cluster].ssh_user is required")
    nodes: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_nodes):
        if not isinstance(raw, dict):
            raise ProbeError(f"fleet config {path} nodes[{index}] must be a TOML table")
        host = str(raw.get("ssh_host") or raw.get("host") or "").strip()
        node_id = str(raw.get("node_id") or host).strip()
        if not host or host.startswith((".", "-")):
            raise ProbeError(f"fleet config {path} nodes[{index}] has unsafe or missing host: {host!r}")
        try:
            port = int(raw.get("ssh_port") or 22)
        except (TypeError, ValueError) as exc:
            raise ProbeError(f"fleet config {path} nodes[{index}].ssh_port is invalid") from exc
        nodes.append({"node_id": node_id, "host": host, "ssh_port": port})
    return cluster, nodes


def _ssh_probe_argv(cluster: Mapping[str, Any], node: Mapping[str, Any]) -> list[str]:
    argv = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={cluster.get('ssh_connect_timeout_s', 10)}",
        "-o", f"ServerAliveInterval={cluster.get('ssh_server_alive_interval_s', 15)}",
        "-o", f"ServerAliveCountMax={cluster.get('ssh_server_alive_count_max', 3)}",
        "-o", "LogLevel=ERROR",
        "-p", str(node["ssh_port"]),
    ]
    identity = str(cluster.get("ssh_identity_file") or "").strip()
    if identity:
        argv.extend(["-i", str(Path(identity).expanduser())])
    argv.extend(["-n", "--", f"{cluster['ssh_user']}@{node['host']}",
                 "docker ps --format '{{.Names}}'"])
    return argv


def probe_live_tids() -> set[str] | None:
    """Running arm containers' task ids over Temporal's fleet SSH transport.

    ``None`` when Temporal's fleet config is absent (legacy parity: no configured
    fleet means the live-serve veto cannot be evaluated).  A config that exists
    but cannot be read or probed fails closed: the ranking is refused rather than
    silently clean.
    """
    config = load_temporal_config()
    targets = _fleet_probe_targets(config.fleet_config_path)
    if targets is None:
        return None
    cluster, nodes = targets
    tids: set[str] = set()
    for node in nodes:
        argv = _ssh_probe_argv(cluster, node)
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProbeError(
                f"{node['node_id']} ({node['host']}): docker ps probe failed: {exc}"
            ) from exc
        if proc.returncode != 0:
            raise ProbeError(
                f"{node['node_id']} ({node['host']}): docker ps failed "
                f"(rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        for line in proc.stdout.splitlines():
            match = SPARKRUN_CONTAINER_RE.match(line.strip())
            if match:
                tids.add(match.group("task"))
    return tids


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------


def load_acceptances(root: Path) -> set[str]:
    """Arm paths explicitly accepted past the recent-observation veto.

    The file is tracked so the conservation gate reads the same deliberate
    exception a reviewer sees. Entries need ``path``, ``reason`` and ``since``.
    """
    path = root / ACCEPT_DEFAULT
    if not path.is_file():
        return set()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"retire-select: {ACCEPT_DEFAULT} is not readable JSON: {error}") from error
    rows = doc.get("accepted") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        raise SystemExit(f"retire-select: {ACCEPT_DEFAULT} has no `accepted` array")
    accepted: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or str(row.get("class") or "").strip() != "in_work":
            continue
        target = str(row.get("path") or "").strip()
        if not target or not str(row.get("reason") or "").strip() or not str(row.get("since") or "").strip():
            raise SystemExit(
                f"retire-select: {ACCEPT_DEFAULT} in_work entry needs path, reason and since"
            )
        accepted.add(target)
    return accepted


def build_document(
    *,
    arms: list[Arm],
    texts: dict[str, str],
    db: dict[str, Any],
    listing: list[dict[str, Any]],
    running_tids: set[str] | None,
    doc_dates_by_path: dict[str, str],
    scan: tuple[set[str], dict[str, list[str]]],
    owner: str,
    now: datetime | None,
    base: str | None,
    accepted_in_work: set[str] | None = None,
) -> dict[str, Any]:
    sizes = listing_sizes(listing)
    _referenced, arm_hits = scan
    if now is None:
        stamps = [
            stamp
            for arm in arms
            for stamp in (
                parse_iso(str((db["receipts"].get(arm.path) or {}).get("created_at") or "")),
                *(
                    parse_iso(str(row.get("observed_at") or ""))
                    for row in db["history"].get(arm.path, [])
                ),
                parse_iso(doc_dates_by_path.get(arm.path)),
            )
            if stamp is not None
        ]
        now = max(stamps) if stamps else EPOCH
    ranked = rank(
        arms,
        receipts=db["receipts"],
        history=db["history"],
        doc_dates_by_path=doc_dates_by_path,
        sizes=sizes,
        running_tids=running_tids,
        tid_recipe=db["tid_recipe"],
        choices=db["choices"],
        gate_paths=db["gate_paths"],
        owner=owner,
        now=now,
        accepted_in_work=accepted_in_work,
    )
    recipes_sha = hashlib.sha256(
        "\x00".join(f"{path}\x00{text}" for path, text in sorted(texts.items())).encode("utf-8")
    ).hexdigest()
    digest = hashlib.sha256(
        "\n".join((recipes_sha, str(db["db_max"] or ""), listing_digest(listing))).encode("utf-8")
    ).hexdigest()
    public_arms = [
        {key: value for key, value in row.items() if not key.startswith("_")} for row in ranked["arms"]
    ]
    return {
        "schema": SCHEMA,
        "base": base,
        "now": iso(now),
        "digest": digest,
        "arms": public_arms,
        "lanes": ranked["lanes"],
        "_vetoed": ranked["vetoed"],
        "_arm_hits": arm_hits,
        "_details": {row["path"]: row for row in ranked["arms"]},
    }


def public_document(document: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if not key.startswith("_")}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def render_arms(document: dict[str, Any], top: int | None) -> str:
    rows = document["arms"] if top is None else document["arms"][:top]
    lines = [
        f"{'#':>3}  {'score':>5}  {'lane':<10}  {'arm':<58}  {'evidence':>8}  {'verdict':<8}  {'GB':>8}  family"
    ]
    now = parse_iso(document["now"]) or EPOCH
    for index, row in enumerate(rows, 1):
        at = parse_iso(row["evidence_at"])
        age = f"{max(int((now - at).total_seconds() // 86400), 0)} d" if at else "-"
        lines.append(
            f"{index:>3}  {row['score']:>5.1f}  {row['lane']:<10}  {row['path'].split('/')[-1][:-5]:<58}  "
            f"{age:>8}  {row['verdict']:<8}  {row['model_gb']:>8.1f}  {row['family']}"
        )
    vetoed = document.get("_vetoed") or []
    if vetoed:
        lines.append("")
        lines.append(f"vetoed ({len(vetoed)}):")
        for row in vetoed:
            lines.append(f"  {row['path']}  {row['reason']}")
    return "\n".join(lines)


def render_lanes(document: dict[str, Any]) -> str:
    lines = [
        f"{'lane':<12}  {'arms':>4}  {'scored':>6}  {'score':>5}  {'retires':>7}  {'skipped':>7}  "
        f"{'GB':>8}  {'whole':<5}  partial"
    ]
    for row in document["lanes"]:
        lines.append(
            f"{row['lane']:<12}  {row['arms']:>4}  {row['scored']:>6}  {row['score']:>5.1f}  "
            f"{len(row['retires']):>7}  {len(row['skipped']):>7}  {row['reclaimable_gb']:>8.1f}  "
            f"{str(row['whole']):<5}  {row['partial']}"
        )
    return "\n".join(lines)


def render_explain(document: dict[str, Any], path: str) -> str:
    detail = document["_details"].get(path)
    if detail is None:
        veto = next((row for row in document.get("_vetoed") or [] if row["path"] == path), None)
        if veto is not None:
            return f"{path}\n  vetoed: {veto['reason']}"
        return f"{path}: not a shipped arm"
    evidence = detail["_evidence"]
    raw = detail["_raw"]
    lines = [
        path,
        f"  lane: {detail['lane']}   family: {detail['family']}   model GB: {detail['model_gb']}",
        f"  score: {detail['score']}",
    ]
    for name in WEIGHTS:
        lines.append(
            f"  {name:<14} raw={raw[name]:.6f}  weighted={detail['components'][name]:.6f}  "
            f"(w={WEIGHTS[name]})"
        )
    dates = ", ".join(f"{key}={value}" for key, value in sorted(evidence.dates.items())) or "none"
    lines.append(f"  evidence: {dates}   newest={iso(evidence.at)}")
    lines.append(f"  verdict: {evidence.verdict} (measured={evidence.measured}) from {evidence.source or '-'}")
    lines.append(f"  input digest: {document['digest']}")
    for hit in sorted((document.get("_arm_hits") or {}).get(path, []))[:5]:
        lines.append(f"  reference: {hit}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


def _tree_date(dir_name: str, tree: Path) -> str:
    """The ``<date>`` token in the dir name, else the newest child mtime."""
    match = _DATE_TOKEN.search(dir_name)
    if match:
        try:
            stamp = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)), tzinfo=timezone.utc)
            return iso(stamp) or ""
        except ValueError:
            pass
    newest = 0.0
    for child in tree.rglob("*"):
        try:
            newest = max(newest, child.stat().st_mtime)
        except OSError:
            continue
    return iso(datetime.fromtimestamp(newest, timezone.utc)) if newest else ""


def _pool_used_gb(tree: Path) -> float | None:
    """The ``DF=<used>/<total>`` pool figure a boot recorded, in GB."""
    try:
        text = (tree / "pool-preflight.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"DF=(\d+(?:\.\d+)?)([TGM]?)/", text)
    if match is None:
        return None
    value = float(match.group(1))
    unit = match.group(2)
    if unit == "T":
        return round(value * 1024.0, 1)
    if unit == "G":
        return round(value, 1)
    if unit == "M":
        return round(value / 1024.0, 1)
    return round(value / float(1024**3), 1)


def _tree_verdict(tree: Path) -> tuple[str, str]:
    """``(verdict, deciding file)``: completed JSON, a fatal log, else unknown."""
    for path in sorted(tree.glob("*.json")):
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                continue
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and str(payload.get("status") or "") == "completed":
            return "healthy", str(path)
    logs = sorted(tree.glob("*.log"), key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    for log in logs:
        try:
            with log.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(handle.tell() - 65536, 0))
                tail = handle.read().decode("utf-8", "replace").lower()
        except OSError:
            continue
        if any(signature in tail for signature in _FATAL_SIGNATURES):
            return "failed", str(log)
    return "unknown", ""


def _candidate_stem(name: str, by_stem: dict[str, str]) -> bool:
    """A benchmark-tree stem, not a harness subdir (``logs``, ``A1``, ``.prev-``)."""
    if name in by_stem:
        return True
    return ".prev-" not in name and _STEM_SHAPE.match(name) is not None


def _map_stem(stem: str, by_stem: dict[str, str]) -> str:
    """Arm path for a tree stem: exact, or a ``-``-boundary prefix (≥20 chars)."""
    if stem in by_stem:
        return by_stem[stem]
    for arm_stem, path in sorted(by_stem.items()):
        if stem.startswith(arm_stem + "-") and len(arm_stem) >= 20:
            return path
        if (
            len(stem) >= 20
            and arm_stem.startswith(stem)
            and arm_stem[len(stem) : len(stem) + 1] == "-"
        ):
            return path
    return ""


def backfill(
    root: Path,
    db_path_: Path,
    *,
    dry_run: bool,
    benchmarks_dir: Path | None = None,
) -> str:
    """Migrate the head's ``~/benchmarks/<dir>/<stem>`` trees into receipt_history."""
    arms, _ = load_recipes(root)
    by_stem = {arm.stem: arm.path for arm in arms}
    base_dir = benchmarks_dir or (Path.home() / "benchmarks")
    trees: list[tuple[str, str, Path]] = []
    if base_dir.is_dir():
        for lane_dir in sorted(base_dir.iterdir()):
            if not lane_dir.is_dir():
                continue
            for child in sorted(lane_dir.iterdir()):
                if child.is_dir() and _candidate_stem(child.name, by_stem):
                    trees.append((lane_dir.name, child.name, child))
    rows: list[dict[str, Any]] = []
    unmatched = 0
    matched_arms: set[str] = set()
    for dir_name, stem, tree in trees:
        path = _map_stem(stem, by_stem)
        if not path:
            unmatched += 1
            continue
        matched_arms.add(path)
        verdict, source = _tree_verdict(tree)
        rows.append(
            {
                "recipe_path": path,
                "observed_at": _tree_date(dir_name, tree),
                "verdict": verdict,
                "source": source,
                "pool_used_gb": _pool_used_gb(tree),
            }
        )
    summary = (
        f"dirs={len(trees)} matched={len(rows)} arms={len(matched_arms)} unmatched={unmatched}"
    )
    if dry_run:
        return summary
    if not db_path_.exists():
        raise BackfillUnavailable(
            f"Temporal domain database {db_path_} does not exist; there is no "
            "receipt_history table to write")
    try:
        conn = sqlite3.connect(str(db_path_), timeout=10)
    except sqlite3.Error as exc:
        raise BackfillUnavailable(f"cannot open {db_path_}: {exc}") from exc
    try:
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "receipt_history" not in tables:
            raise BackfillUnavailable(
                "the Temporal domain store has no receipt_history table; --backfill "
                "cannot write (recorded capability gap -- Temporal receipts are the "
                "source of record)")
        written = 0
        with conn:
            for row in rows:
                if not row["observed_at"]:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO receipt_history "
                    "(recipe_path, observed_at, verdict, source, pool_used_gb, backfilled) "
                    "VALUES (?, ?, ?, ?, ?, 1)",
                    (
                        row["recipe_path"],
                        row["observed_at"],
                        row["verdict"],
                        row["source"],
                        row["pool_used_gb"],
                    ),
                )
                if cur.rowcount > 0:
                    written += 1
    finally:
        conn.close()
    return f"{summary} written={written}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(
    argv: list[str] | None = None,
    *,
    root: Path | None = None,
    db_file: Path | None = None,
    state_dir: Path | None = None,
    listing: list[dict[str, Any]] | None = None,
    running_tids: set[str] | None = None,
    benchmarks_dir: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="Print the ranked document as JSON")
    parser.add_argument("--top", type=int, default=None, help="Show only the first N arms in the text listing")
    parser.add_argument("--lanes", action="store_true", help="Print one row per lane")
    parser.add_argument("--explain", metavar="PATH", default=None, help="Print one arm's components")
    parser.add_argument("--now", default=None, help="Evaluate ages at this ISO time (default: newest evidence)")
    parser.add_argument("--base", default=None, help="Rank the tree at this commit")
    parser.add_argument("--backfill", action="store_true",
                        help="Preview/migrate ~/benchmarks trees into receipt_history (write refused on Temporal)")
    parser.add_argument("--dry-run", action="store_true", help="With --backfill: print the counts, write nothing")
    args = parser.parse_args(argv)
    root = Path(root or REPO_ROOT)

    if args.backfill:
        try:
            target = db_file or db_path()
            print(backfill(root, target, dry_run=args.dry_run, benchmarks_dir=benchmarks_dir))
        except (BackfillUnavailable, ConfigError) as exc:
            print(f"retire-select: {exc}", file=sys.stderr)
            return 2
        return 0

    try:
        arms, texts = load_recipes(root, args.base)
        db = gather_db(db_file or db_path(), state_dir=state_dir)
    except ConfigError as exc:
        print(f"retire-select: {exc}", file=sys.stderr)
        return 2
    listing_rows = cache_listing() if listing is None else listing
    if running_tids is None:
        try:
            tids = probe_live_tids()
        except (ProbeError, ConfigError) as exc:
            print(f"retire-select: live probe failed: {exc}", file=sys.stderr)
            return 2
    else:
        tids = running_tids
    scan = reference_scan(root, arms, args.base)
    document = build_document(
        arms=arms,
        texts=texts,
        db=db,
        listing=listing_rows,
        running_tids=tids,
        doc_dates_by_path=doc_dates(root, args.base),
        scan=scan,
        owner=repo_owner(root),
        now=parse_iso(args.now) if args.now else None,
        base=args.base,
        accepted_in_work=load_acceptances(root),
    )
    if args.explain:
        print(render_explain(document, args.explain))
    elif args.json:
        print(json.dumps(public_document(document), indent=1, sort_keys=True))
    elif args.lanes:
        print(render_lanes(document))
    else:
        print(render_arms(document, args.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())

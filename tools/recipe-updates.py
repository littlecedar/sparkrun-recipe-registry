#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Daily recipe-updates census: what about the shipped arms could move.

Seven deterministic checks over the tracked tree and the factory receipts:

* **A** container tag -> digest drift      (the sweep's container rows)
* **B** model revision drift               (the sweep's model rows)
* **C** engine/build-ref drift             (the sweep's build-input and llama rows)
* **D** newer quantisations of a shipped model
* **E** deprecated/renamed upstream        (canonical HF id, archived GitHub repo)
* **F** recipe lint drift vs a baseline keyed (recipe_path, code, line)
* **G** measured-result staleness          (a receipt older than an upstream signal)

Every check records ``coverage[check] = {state: ran|unavailable|skipped, detail}``.
A check that could not run is never silence: the run exits 2, so no caller can
read a partial census as clean.

Findings are candidates for the Discovery stage; this tool edits nothing.

    tools/recipe-updates.py [--repo PATH] [--json PATH] [--markdown PATH]
                            [--cache PATH] [--receipts PATH] [--now ISO]
                            [--accept-file PATH] [--pin-drift-issue PATH]
                            [--dry-run] [--only A,C] [--lane LANE]
                            [--recipe PATH] [--sparkrun-bin PATH]
                            [--sparkrun-home PATH] [--timeout SECONDS]

Exit: 0 no findings, 1 findings, 2 a check could not run (never "clean").
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent


def _load_sweep():
    spec = importlib.util.spec_from_file_location("refresh_sweep", HERE / "refresh-sweep.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["refresh_sweep"] = module
    spec.loader.exec_module(module)
    return module


sweep = _load_sweep()

ACCEPT_DEFAULT = "tools/recipe-updates-accepted.json"
SWEEP_ACCEPT_DEFAULT = "tools/refresh-sweep-accepted.json"
CHECKS = ("A", "B", "C", "D", "E", "F", "G", "H")
SEVERITY_ORDER = {"high": 0, "normal": 1, "low": 2}
STALE_AFTER_DAYS = 30
RUN = "ran"
UNAVAILABLE = "unavailable"
SKIPPED = "skipped"
# The workflow's in-place pin-drift issue wraps `refresh-sweep.py --markdown` in
# these two lines; the parser refuses any body that lacks them or disagrees on
# its own summary counts.
PIN_DRIFT_EXIT_RE = re.compile(
    r"^Sweep exit code: `([012])` \(0 clean, 1 drift, 2 could not run\)\s*$"
)
PIN_DRIFT_HEADER_RE = re.compile(r"^# Pin refresh sweep — (\S+)\s*$")
PIN_DRIFT_SUMMARY_RE = re.compile(
    r"^(\d+) recipes, (\d+) model pins, (\d+) container pins, (\d+) build inputs; "
    r"\*\*(\d+) drift row\(s\)\*\*, (\d+) accepted hold\(s\), "
    r"(\d+) report-only row\(s\)(?:, exit (\d+))?\.\s*$"
)

# A quant child is a candidate only when its tag names something the arm's
# runtime can serve; an AWQ child is not an update for a llama.cpp arm.
RUNTIME_QUANT_TAGS = {
    "sglang": {"nvfp4", "fp4", "mxfp4", "fp8", "bf16", "fp16", "awq", "int4", "int8", "exl3"},
    "vllm": {"nvfp4", "fp4", "mxfp4", "fp8", "bf16", "fp16", "awq", "gptq", "int4", "int8",
             "w4a16", "w8a8", "compressed-tensors"},
    "vllm-distributed": {"nvfp4", "fp4", "mxfp4", "fp8", "bf16", "fp16", "awq", "gptq",
                         "int4", "int8", "w4a16", "w8a8", "compressed-tensors"},
    "llama-cpp": {"gguf", "q2_k", "q3_k", "q4_k", "q5_k", "q6_k", "q8_0", "iq4"},
}
#: A first-party or established quantiser outranks an anonymous re-upload.
KNOWN_QUANT_ORGS = frozenset({
    "nvidia", "nvidia-ai", "redhatai", "neuralmagic", "ista-daslab", "ibm-granite",
    "mistralai", "google", "meta-llama", "qwen", "deepseek-ai", "unsloth", "bartowski",
    "cognitivecomputations", "mlx-community", "solidrust", "casperhansen", "quanttrio",
})
_QUANT_TAG = re.compile(
    r"^(nvfp4|mxfp4|fp4|fp8|bf16|fp16|awq|gptq|int4|int8|w4a16|w8a8|exl3|gguf"
    r"|q[2-8]_(?:k|0)(?:_[sml])?|iq[1-4]_(?:xs|xxs|nl))$",
    re.I,
)


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def _epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _days_between(older: Any, newer: float) -> int | None:
    then = _epoch(older)
    if then is None:
        return None
    return max(0, int((newer - then) // 86400))


# ------------------------------------------------------------------ findings


def finding_key(check_class: str, recipe_path: str, observed_identity: str) -> str:
    """§3's dedupe key: what a landed item carries in ``spec.updates.key``."""
    digest = hashlib.sha1(
        f"{check_class}|{recipe_path}|{observed_identity}".encode("utf-8", "replace")
    ).hexdigest()
    return digest[:12]


def _finding(check: str, check_class: str, path: str, update_kind: str, severity: str,
             *, pinned: str = "", observed: str = "", as_of: str = "", pointer: str = "",
             last_measured_at: str = "", receipt_age_days: int | None = None,
             proposed_change: dict[str, Any] | None = None,
             reason: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    observed_identity = observed or pinned or path
    key = finding_key(check_class, path, observed_identity)
    evidence = {
        "pinned": pinned,
        "observed": observed,
        "as_of": as_of or _iso(),
        "pointer": pointer,
        "last_measured_at": last_measured_at,
        "receipt_age_days": receipt_age_days,
    }
    if extra:
        evidence.update(extra)
    return {
        "finding_id": key,
        "key": key,
        "check": check,
        "check_class": check_class,
        "recipe_path": path,
        "update_kind": update_kind,
        "severity": severity,
        "evidence": evidence,
        "proposed_change": proposed_change or {},
        "reason": reason,
    }


def dedupe_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One finding per key; the strongest severity wins and its evidence stands."""
    kept: dict[str, dict[str, Any]] = {}
    for row in findings:
        key = row["key"]
        current = kept.get(key)
        if current is None or SEVERITY_ORDER[row["severity"]] < SEVERITY_ORDER[current["severity"]]:
            kept[key] = row
    return list(kept.values())


def _sort_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(findings, key=lambda f: (SEVERITY_ORDER[f["severity"]], f["check"],
                                          f["recipe_path"]))


# ------------------------------------------------------------------- context


def _read(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8", errors="replace")


def _served_weight_repo(text: str) -> str:
    """The weight repo a recipe declares outside its top-level ``model:`` alias.

    A flare-glp arm's top-level ``model:`` is the runtime-cache leaf and served
    alias; the checkpoint it serves is the signed distribution named in
    ``flare_glp.source.repository``. Quantisations of the base leaf are not
    updates to that arm.
    """
    in_block = False
    for line in text.splitlines():
        if line[:1] and not line[0].isspace():
            in_block = line.split(":", 1)[0].strip() == "flare_glp"
            continue
        if not in_block:
            continue
        match = re.match(r"^\s+repository:\s*(.+?)\s*$", line)
        if match:
            return sweep.model_repo_id(sweep._scalar(match.group(1)))
    return ""


def _recipe_map(root: Path, lane: str | None, only_recipe: str | None) -> dict[str, dict[str, Any]]:
    paths = sweep.tracked_paths(root)
    rels = sweep.recipe_files(paths)
    if lane:
        rels = [r for r in rels if r.split("/")[1] == lane]
    if only_recipe:
        wanted = Path(only_recipe)
        rel = (str(wanted.resolve().relative_to(root)) if wanted.is_absolute()
               else str(wanted))
        if rel not in paths and not (root / rel).is_file():
            raise sweep.SweepError(f"--recipe {only_recipe}: not a tracked file")
        rels = [rel]
    recipes: dict[str, dict[str, Any]] = {}
    for rel in rels:
        text = _read(root, rel)
        recipe = sweep.parse_recipe(text, rel)
        served = _served_weight_repo(text)
        if served:
            recipe["served_model"] = served
        recipes[rel] = recipe
    return recipes


def _model_repos(recipes: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Distinct HF model repo -> {runtime, recipe_path} for the first arm that ships it."""
    out: dict[str, dict[str, str]] = {}
    for rel, recipe in recipes.items():
        for value in (recipe.get("served_model") or recipe["model"], recipe["draft_model"]):
            repo = sweep.model_repo_id(value)
            if repo and repo not in out:
                out[repo] = {"runtime": recipe["runtime"] or "", "recipe_path": rel}
    return out


def _tree_model_repos(root: Path) -> set[str]:
    """Every model repo the tree already carries, tracked recipes and the attic."""
    known: set[str] = set()
    for subdir in ("recipes", "attic"):
        base = root / subdir
        if not base.is_dir():
            continue
        for yaml_file in base.rglob("*.yaml"):
            try:
                text = yaml_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if line.startswith("model:"):
                    repo = sweep.model_repo_id(sweep._scalar(line.split(":", 1)[1]))
                    if repo:
                        known.add(repo.lower())
    return known


def _github_repos(root: Path, paths: list[str]) -> dict[str, str]:
    """Dockerfile `ARG <X>_REPO` -> owner/name, with the file that names it."""
    out: dict[str, str] = {}
    for rel in sweep.dockerfiles(paths):
        parsed = sweep.parse_dockerfile(_read(root, rel))
        for name, value in parsed["args"].items():
            if not name.endswith("_REPO"):
                continue
            repo = sweep.github_repo(value)
            if repo:
                out.setdefault(repo, rel)
    return out


def load_accept_file(path: Path) -> dict[str, Any]:
    """The new file: ``{"accepted": [...], "lint_baseline": {...}}``."""
    try:
        payload = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise sweep.SweepError(f"--accept-file {path}: unreadable ({exc})") from None
    if not isinstance(payload, dict):
        raise sweep.SweepError(f"--accept-file {path}: expected a JSON object")
    entries = payload.get("accepted", [])
    if not isinstance(entries, list):
        raise sweep.SweepError(f"--accept-file {path}: 'accepted' must be a list")
    classes = {"pin", "engine", "quant", "lint", "stale"}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise sweep.SweepError(f"--accept-file {path}: entry {index} is not an object")
        missing = [k for k in ("ref", "class", "reason", "since") if not entry.get(k)]
        if missing:
            raise sweep.SweepError(f"--accept-file {path}: entry {index} is missing "
                                   f"{', '.join(missing)}")
        if entry["class"] not in classes:
            raise sweep.SweepError(f"--accept-file {path}: entry {index} names class "
                                   f"{entry['class']!r}, which is not one of {sorted(classes)}")
        try:
            re.compile(entry["ref"])
        except re.error as exc:
            raise sweep.SweepError(f"--accept-file {path}: entry {index} has an invalid "
                                   f"ref regex ({exc})") from None
    baseline = payload.get("lint_baseline") or {}
    if not isinstance(baseline, dict):
        raise sweep.SweepError(f"--accept-file {path}: 'lint_baseline' must be an object")
    return {"accepted": entries, "lint_baseline": baseline}


def _accepted(entries: list[dict[str, Any]], update_kind: str, path: str,
              observed: str = "") -> dict[str, Any] | None:
    for entry in entries:
        if entry["class"] != update_kind:
            continue
        if re.search(entry["ref"], path) or (observed and re.search(entry["ref"], observed)):
            return entry
    return None


def load_receipts(path: Path) -> dict[str, str]:
    """``recipe_path -> newest measured receipt`` from the factory database (read-only)."""
    uri = f"file:{Path(path).resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10)
    except sqlite3.Error as exc:
        raise sweep.SweepError(f"--receipts {path}: cannot open ({exc})") from None
    try:
        rows = conn.execute(
            "SELECT recipe_path, MAX(created_at) FROM receipts WHERE measured = 1 "
            "GROUP BY recipe_path"
        ).fetchall()
    except sqlite3.Error as exc:
        raise sweep.SweepError(f"--receipts {path}: receipts query failed ({exc})") from None
    finally:
        conn.close()
    return {str(recipe): str(created) for recipe, created in rows if recipe and created}


# ------------------------------------------------------------- pin-drift issue


def _md_cell(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        return text[1:-1]
    return text


def _md_pin(raw: str) -> str:
    value = _md_cell(raw)
    return "" if value == "-" else value


def _table_cells(line: str) -> list[str]:
    text = line.strip()
    if not (text.startswith("|") and text.endswith("|")):
        raise sweep.SweepError("pin-drift issue: malformed table row")
    return [cell.strip() for cell in text[1:-1].split("|")]


def _is_separator(line: str) -> bool:
    try:
        cells = _table_cells(line)
    except sweep.SweepError:
        return False
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _issue_row(cells: list[str], stamp: str, allowed: frozenset[str]) -> dict[str, Any]:
    cls = _md_cell(cells[0])
    if cls not in allowed:
        raise sweep.SweepError(f"pin-drift issue: unknown class {cls!r} in table")
    path, field = _md_cell(cells[1]), _md_cell(cells[2])
    if not path or not field:
        raise sweep.SweepError("pin-drift issue: row is missing its arm or field")
    return {"class": cls, "path": path, "field": field,
            "pinned": _md_pin(cells[3]), "observed": _md_pin(cells[4]),
            "reason": cells[5], "cached_at": stamp}


def _issue_accepted_row(cells: list[str], stamp: str) -> dict[str, Any]:
    cls = _md_cell(cells[0])
    if cls not in sweep.ACCEPTABLE_CLASSES:
        raise sweep.SweepError(f"pin-drift issue: unknown accepted class {cls!r}")
    path, field = _md_cell(cells[1]), _md_cell(cells[2])
    if not path or not field:
        raise sweep.SweepError("pin-drift issue: accepted row is missing its arm or field")
    since = _md_cell(cells[4])
    if not since:
        raise sweep.SweepError("pin-drift issue: accepted row is missing its since date")
    return {"class": cls, "path": path, "field": field,
            "pinned": _md_pin(cells[3]), "observed": "",
            "reason": cells[5], "cached_at": stamp,
            "accepted": {"since": since, "reason": cells[5]}}


def _issue_llama_ref(cells: list[str], stamp: str) -> dict[str, Any] | None:
    status = cells[3].strip()
    if status.startswith("image pin"):
        return None
    source, repo, ref = _md_cell(cells[0]), _md_cell(cells[1]), _md_pin(cells[2])
    if not source or not repo:
        raise sweep.SweepError("pin-drift issue: llama.cpp row is missing its source or repo")
    raw = cells[4].strip()
    if raw in ("-", "None", ""):
        behind: int | None = None
    elif re.fullmatch(r"-?\d+", raw):
        behind = int(raw)
    else:
        raise sweep.SweepError(f"pin-drift issue: invalid behind_by {raw!r}")
    return {"source": source, "repo": repo, "ref": ref, "field": "ref",
            "status": status, "behind_by": behind, "cached_at": stamp}


def parse_pin_drift_issue(text: str) -> dict[str, Any]:
    """Parse the in-place pin-drift issue body into the sweep report A-C/G read.

    The issue is the CI job's published ``refresh-sweep.py --markdown`` report.
    A missing marker, malformed table, unknown class or a row count that
    disagrees with the sweep summary raises ``SweepError``: a partial body can
    never read as a clean sweep.
    """
    if not isinstance(text, str):
        raise sweep.SweepError("pin-drift issue: body is not text")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    exit_match = PIN_DRIFT_EXIT_RE.match(lines[0].strip()) if lines else None
    if exit_match is None:
        raise sweep.SweepError("pin-drift issue: missing or malformed 'Sweep exit code:' marker")
    exit_code = int(exit_match.group(1))
    if exit_code == 2:
        raise sweep.SweepError("pin-drift issue: sweep exit 2 (the sweep could not run)")
    stamp = ""
    for line in lines:
        match = PIN_DRIFT_HEADER_RE.match(line)
        if match:
            stamp = match.group(1)
            break
    if not stamp:
        raise sweep.SweepError("pin-drift issue: missing '# Pin refresh sweep' header")
    if _epoch(stamp) is None:
        raise sweep.SweepError(f"pin-drift issue: invalid sweep timestamp {stamp!r}")
    summary = None
    for line in lines:
        summary = PIN_DRIFT_SUMMARY_RE.match(line)
        if summary:
            break
    if summary is None:
        raise sweep.SweepError("pin-drift issue: missing sweep summary line")
    recipes, model_pins, container_pins, build_inputs = (
        int(summary.group(i)) for i in (1, 2, 3, 4)
    )
    drift_n, accepted_n, report_only_n = (
        int(summary.group(i)) for i in (5, 6, 7)
    )
    summary_exit = summary.group(8)
    if summary_exit is not None and int(summary_exit) != exit_code:
        raise sweep.SweepError("pin-drift issue: summary exit disagrees with the exit marker")
    if exit_code == 1 and drift_n == 0:
        raise sweep.SweepError("pin-drift issue: exit 1 carries no drift rows")
    if exit_code == 0 and drift_n != 0:
        raise sweep.SweepError("pin-drift issue: exit 0 carries drift rows")

    rows: list[dict[str, Any]] = []
    refs: list[dict[str, Any]] = []
    seen_tables: set[str] = set()
    seen_counts = {"drift": 0, "report_only": 0, "accepted": 0}
    llama_seen = False
    section = "drift"
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            heading = line[3:].strip().lower()
            if heading.startswith("report-only"):
                section = "report_only"
            elif heading.startswith("accepted holds"):
                section = "accepted"
            elif heading.startswith("llama.cpp"):
                section, llama_seen = "llama", True
            elif heading.startswith("warnings"):
                section = "warnings"
            else:
                section = "other"
            i += 1
            continue
        if line.lstrip().startswith("|"):
            header = tuple(cell.lower() for cell in _table_cells(line))
            if i + 1 >= len(lines) or not _is_separator(lines[i + 1]):
                raise sweep.SweepError("pin-drift issue: table header without a separator row")
            i += 2
            data: list[list[str]] = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                cells = _table_cells(lines[i])
                if len(cells) != len(header):
                    raise sweep.SweepError(
                        "pin-drift issue: table row width disagrees with its header")
                data.append(cells)
                i += 1
            if header == ("class", "arm", "field", "pinned", "observed", "reason"):
                if section not in ("drift", "report_only"):
                    raise sweep.SweepError("pin-drift issue: finding table in an unexpected section")
                if section in seen_tables:
                    raise sweep.SweepError(f"pin-drift issue: duplicate {section} table")
                seen_tables.add(section)
                seen_counts[section] = len(data)
                allowed = (sweep.DRIFT_CLASSES if section == "drift"
                           else sweep.REPORT_ONLY_CLASSES)
                rows.extend(_issue_row(cells, stamp, allowed) for cells in data)
            elif header == ("class", "arm", "field", "pinned", "since", "reason"):
                if section != "accepted" or "accepted" in seen_tables:
                    raise sweep.SweepError("pin-drift issue: misplaced accepted-hold table")
                seen_tables.add("accepted")
                seen_counts["accepted"] = len(data)
                rows.extend(_issue_accepted_row(cells, stamp) for cells in data)
            elif header == ("source", "repo", "ref", "status", "behind_by"):
                if section != "llama" or "llama_ref" in seen_tables:
                    raise sweep.SweepError("pin-drift issue: misplaced llama.cpp table")
                seen_tables.add("llama_ref")
                for cells in data:
                    ref = _issue_llama_ref(cells, stamp)
                    if ref is not None:
                        refs.append(ref)
            continue
        i += 1
    if not llama_seen:
        raise sweep.SweepError("pin-drift issue: missing llama.cpp section")
    if seen_counts["drift"] != drift_n:
        raise sweep.SweepError(
            f"pin-drift issue: drift table has {seen_counts['drift']} row(s), "
            f"summary says {drift_n}")
    if seen_counts["accepted"] != accepted_n:
        raise sweep.SweepError(
            f"pin-drift issue: accepted table has {seen_counts['accepted']} row(s), "
            f"summary says {accepted_n}")
    if seen_counts["report_only"] != report_only_n:
        raise sweep.SweepError(
            f"pin-drift issue: report-only table has {seen_counts['report_only']} row(s), "
            f"summary says {report_only_n}")
    return {
        "generated_at": stamp, "as_of": stamp, "source": "pin-drift-issue",
        "exit_code": exit_code, "rows": rows, "llama_cpp": {"refs": refs},
        "totals": {"recipes": recipes, "model_pins": model_pins,
                   "container_pins": container_pins, "build_inputs": build_inputs,
                   "accepted": accepted_n, "report_only": report_only_n},
    }


# -------------------------------------------------------------------- checks


def _row_findings(report: dict[str, Any], plan: dict[str, tuple[str, str]],
                  check: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Rows for one check: findings, accepted suppressions, unresolvable count."""
    findings: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    unresolvable = 0
    for row in report["rows"]:
        cls = row["class"]
        if cls not in plan:
            continue
        if cls.endswith("-unresolvable"):
            unresolvable += 1
        severity, update_kind = plan[cls]
        if row.get("accepted"):
            suppressed.append({"check": check, "check_class": cls, "recipe_path": row["path"],
                               "reason": row["accepted"]["reason"],
                               "since": row["accepted"]["since"]})
            continue
        proposed = {}
        if row.get("new_tag") and row.get("new_digest"):
            proposed = {"field": row["field"], "from": row["pinned"],
                        "to": sweep.rewrite_ref(row["pinned"], row["new_tag"],
                                                row["new_digest"])}
        elif row["observed"]:
            proposed = {"field": row["field"], "from": row["pinned"], "to": row["observed"]}
        findings.append(_finding(
            check, f"{check}:{cls}", row["path"], update_kind, severity,
            pinned=row["pinned"], observed=row["observed"], as_of=row.get("cached_at") or _iso(),
            pointer=f"{row['path']}:{row['field']}",
            proposed_change=proposed, reason=row["reason"],
        ))
    return findings, suppressed, unresolvable


def check_a_container_tag_drift(ctx: dict[str, Any], *_: Any) -> dict[str, Any]:
    """A: a floating or dead container tag; a newer release is report-only."""
    plan = {
        sweep.CONTAINER_FLOATING: ("normal", "pin"),
        sweep.CONTAINER_TAG_RETIRED: ("low", "pin"),
        sweep.CONTAINER_UNRESOLVABLE: ("normal", "pin"),
    }
    findings, suppressed, unresolvable = _row_findings(ctx["report"], plan, "A")
    detail = f"{len(findings)} finding(s)"
    if unresolvable:
        detail += f", {unresolvable} unresolvable pin(s)"
    return {"check": "A", "findings": findings, "suppressed": suppressed,
            "coverage": {"state": RUN, "detail": detail}}


def check_b_model_revision_drift(ctx: dict[str, Any], *_: Any) -> dict[str, Any]:
    """B: a model pin behind its Hub head; a docs-only change is report-only."""
    plan = {
        sweep.MODEL_STALE_WEIGHTS: ("high", "pin"),
        sweep.MODEL_UNPINNED: ("normal", "pin"),
        sweep.MODEL_UNRESOLVABLE: ("normal", "pin"),
    }
    findings, suppressed, unresolvable = _row_findings(ctx["report"], plan, "B")
    detail = f"{len(findings)} finding(s)"
    if unresolvable:
        detail += f", {unresolvable} unresolvable model pin(s) (never clean)"
    return {"check": "B", "findings": findings, "suppressed": suppressed,
            "coverage": {"state": RUN, "detail": detail}}


def check_c_engine_build_ref_drift(ctx: dict[str, Any], *_: Any) -> dict[str, Any]:
    """C: a build input or engine ref behind its upstream; a fork may lag on purpose."""
    plan = {
        sweep.BUILD_INPUT_NEWER_RELEASE: ("normal", "engine"),
        sweep.BUILD_INPUT_STALE: ("low", "engine"),
        sweep.BUILD_INPUT_FLOATING: ("low", "engine"),
        sweep.BUILD_INPUT_UNRESOLVABLE: ("normal", "engine"),
    }
    findings, suppressed, unresolvable = _row_findings(ctx["report"], plan, "C")
    for ref in ctx["report"].get("llama_cpp", {}).get("refs", []):
        gap = ref.get("behind_by")
        if not isinstance(gap, int) or gap <= 0:
            continue
        # A fork lagging upstream is a spending decision, not a defect: the
        # branch-behind row above is drift, this cross-repo gap is a signal.
        findings.append(_finding(
            "C", "C:llama-upstream-gap", ref["source"], "engine", "low",
            pinned=ref.get("ref", ""), observed=str(gap), as_of=ref.get("cached_at") or _iso(),
            pointer=f"{ref['source']}:{ref['field']}", extra={"behind_by": gap},
            reason=f"{gap} commit(s) behind {ref.get('repo', 'upstream')}",
        ))
    detail = f"{len(findings)} finding(s)"
    if unresolvable:
        detail += f", {unresolvable} unresolvable build input(s)"
    return {"check": "C", "findings": findings, "suppressed": suppressed,
            "coverage": {"state": RUN, "detail": detail}}


def _quant_tags(tags: Any, runtime: str) -> list[str]:
    wanted = RUNTIME_QUANT_TAGS.get(runtime.lower()) if runtime else None
    out = []
    for tag in tags if isinstance(tags, list) else []:
        name = str(tag).strip().lower()
        if _QUANT_TAG.match(name) and (not wanted or name in wanted):
            out.append(name)
    return out


def check_d_newer_quantisations(ctx: dict[str, Any], *_: Any) -> dict[str, Any]:
    """D: a newer quantisation of a model a shipped arm already serves."""
    fetcher, repos, root = ctx["fetcher"], ctx["model_repos"], ctx["root"]
    known = _tree_model_repos(root)
    receipts = ctx["receipts"] or {}
    entries = ctx["accept"]["accepted"]
    findings: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    failed = 0
    unmeasured = 0
    for repo, meta in sorted(repos.items()):
        url = ("https://huggingface.co/api/models?filter=base_model:quantized:"
               f"{urllib.parse.quote(repo, safe='/')}"
               "&sort=lastModified&direction=-1&limit=50")
        try:
            payload, cached_at = fetcher.json(url)
        except sweep.FetchError:
            failed += 1
            continue
        receipt_at = receipts.get(meta["recipe_path"])
        receipt_epoch = _epoch(receipt_at)
        if receipt_epoch is None:
            # "Newer than the arm's last receipt" needs a receipt to compare; an
            # unmeasured arm produces no candidates (G says the same, informationally).
            unmeasured += 1
            continue
        for item in payload if isinstance(payload, list) else []:
            child = str(item.get("id") or "").strip()
            if not child or child.lower() in known:
                continue
            tags = _quant_tags(item.get("tags"), meta["runtime"])
            if not tags:
                continue
            modified = item.get("lastModified") or ""
            if (_epoch(modified) or 0) <= receipt_epoch:
                continue
            entry = _accepted(entries, "quant", meta["recipe_path"], child)
            if entry:
                suppressed.append({"check": "D", "recipe_path": meta["recipe_path"],
                                   "observed": child, "reason": entry["reason"],
                                   "since": entry["since"]})
                continue
            severity = "normal" if child.split("/", 1)[0].lower() in KNOWN_QUANT_ORGS else "low"
            findings.append(_finding(
                "D", "D:newer-quantisation", meta["recipe_path"], "quant", severity,
                pinned=repo, observed=child, as_of=modified or cached_at or _iso(),
                last_measured_at=receipt_at or "", pointer=f"https://huggingface.co/{child}",
                receipt_age_days=_days_between(receipt_at, ctx["now"]) if receipt_at else None,
                proposed_change={"model": child},
                reason=(f"{', '.join(tags)} quantisation {child} of {repo} newer "
                        "than the arm's last receipt"),
            ))
    if failed and failed == len(repos):
        return {"check": "D", "findings": [], "suppressed": [],
                "coverage": {"state": UNAVAILABLE,
                             "detail": f"all {failed} model-search requests failed"}}
    return {"check": "D", "findings": findings, "suppressed": suppressed,
            "coverage": {"state": RUN,
                         "detail": f"{len(findings)} child quantisation(s) over {len(repos)} "
                                   f"model(s), {unmeasured} unmeasured arm(s)"
                                   + (f", {failed} search(es) failed" if failed else "")}}


def check_e_deprecated_upstream(ctx: dict[str, Any], *_: Any) -> dict[str, Any]:
    """E: a renamed/gated HF repo or an archived GitHub build repo.

    A 404 is ``unresolvable`` and never "deprecated": only a canonical-id
    mismatch or ``archived=true`` fires.
    """
    fetcher, repos = ctx["fetcher"], ctx["model_repos"]
    entries = ctx["accept"]["accepted"]
    findings: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    probes = failures = gated = 0
    for repo, meta in sorted(repos.items()):
        probes += 1
        try:
            meta_row = sweep.hf_get_model(repo, fetcher)
        except sweep.FetchError:
            failures += 1
            continue
        canonical = str(meta_row.get("id") or "")
        if str(meta_row.get("gated") or "").lower() in ("auto", "manual", "true"):
            gated += 1
        if not canonical or canonical.lower() == repo.lower():
            continue
        entry = _accepted(entries, "engine", meta["recipe_path"], canonical)
        if entry:
            suppressed.append({"check": "E", "recipe_path": meta["recipe_path"],
                               "observed": canonical, "reason": entry["reason"],
                               "since": entry["since"]})
            continue
        findings.append(_finding(
            "E", "E:hf-canonical-id", meta["recipe_path"], "engine", "normal",
            pinned=repo, observed=canonical, as_of=meta_row.get("cached_at") or _iso(),
            pointer=f"https://huggingface.co/{repo}",
            proposed_change={"model": canonical},
            reason=f"the Hub resolves {repo} to {canonical}: the old id is a redirect",
        ))
    for repo, rel in sorted(ctx["github_repos"].items()):
        probes += 1
        try:
            payload, cached_at = sweep.github_json(f"repos/{repo}", fetcher)
        except sweep.FetchError:
            failures += 1
            continue
        if not payload.get("archived"):
            continue
        entry = _accepted(entries, "engine", rel, repo)
        if entry:
            suppressed.append({"check": "E", "recipe_path": rel, "observed": repo,
                               "reason": entry["reason"], "since": entry["since"]})
            continue
        findings.append(_finding(
            "E", "E:github-archived", rel, "engine", "normal", pinned=repo,
            observed=str(payload.get("full_name") or repo),
            as_of=cached_at or _iso(), pointer=f"https://github.com/{repo}",
            proposed_change={"repo": str(payload.get("full_name") or repo)},
            reason="the build repo is archived upstream: future fixes land elsewhere",
        ))
    if probes and failures == probes:
        return {"check": "E", "findings": [], "suppressed": [],
                "coverage": {"state": UNAVAILABLE,
                             "detail": f"all {failures} upstream probes failed"}}
    detail = f"{len(findings)} finding(s) over {probes} probe(s)"
    if failures:
        detail += f", {failures} unresolvable (never clean)"
    if gated:
        detail += f", {gated} gated repo(s) recorded"
    return {"check": "E", "findings": findings, "suppressed": suppressed,
            "coverage": {"state": RUN, "detail": detail}}


def _run_validate(sparkrun_bin: str, sparkrun_home: str, root: Path, rel: str,
                  timeout: float) -> tuple[int, str, str]:
    env = dict(os.environ)
    if sparkrun_home:
        env["HOME"] = sparkrun_home
    proc = subprocess.run(
        [sparkrun_bin, "recipe", "validate", "--json", str((root / rel).resolve())],
        cwd=str(root), capture_output=True, text=True, timeout=timeout, check=False, env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _sparkrun_version(sparkrun_bin: str, sparkrun_home: str, timeout: float) -> str:
    env = dict(os.environ)
    if sparkrun_home:
        env["HOME"] = sparkrun_home
    try:
        proc = subprocess.run([sparkrun_bin, "--version"], capture_output=True, text=True,
                              timeout=min(timeout, 20), check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or proc.stderr).strip().splitlines()[0] if \
        (proc.stdout or proc.stderr).strip() else ""


def check_f_recipe_lint_drift(ctx: dict[str, Any], *_: Any) -> dict[str, Any]:
    """F: new validation findings against a baseline keyed (path, code, line)."""
    runner: Callable[..., tuple[int, str, str]] = ctx["sparkrun"] or _run_validate
    recipes = list(ctx["recipes"])
    try:
        results = list(ctx["pool"].map(
            lambda rel: (rel, runner(ctx["sparkrun_bin"], ctx["sparkrun_home"],
                                     ctx["root"], rel, ctx["lint_timeout"])),
            recipes,
        ))
    except (OSError, subprocess.SubprocessError) as exc:
        return {"check": "F", "findings": [], "suppressed": [],
                "coverage": {"state": UNAVAILABLE, "detail": f"sparkrun could not run ({exc})"}}
    failed = [rel for rel, (code, _out, _err) in results if code > 1]
    if failed:
        return {"check": "F", "findings": [], "suppressed": [],
                "coverage": {"state": UNAVAILABLE,
                             "detail": f"{len(failed)} recipe(s) exited >1, first {failed[0]}"}}
    version = ctx["sparkrun_version"] if ctx["sparkrun_version"] is not None else \
        _sparkrun_version(ctx["sparkrun_bin"], ctx["sparkrun_home"], ctx["lint_timeout"])
    baseline = dict(ctx["accept"].get("lint_baseline") or {})
    baseline_pairs = {tuple(row) for row in baseline.get("findings") or [] if isinstance(row, list)}
    if str(baseline.get("sparkrun_version") or "") != str(version or ""):
        detail = (f"re-baselined from {baseline.get('sparkrun_version') or '<none>'} "
                  f"to {version or '<unknown>'}; no lint drift emitted")
        if ctx["write_lint_baseline"]:
            ctx["accept"]["lint_baseline"] = {
                "sparkrun_version": version,
                "findings": sorted([list(pair) for pair in baseline_pairs]),
            }
            ctx["write_accept"] = True
        return {"check": "F", "findings": [], "suppressed": [],
                "coverage": {"state": RUN, "detail": detail}}
    findings: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    current: set[tuple[str, str, int]] = set()
    for rel, (_code, stdout, _stderr) in results:
        try:
            payload = json.loads(stdout.strip() or "{}")
        except ValueError:
            return {"check": "F", "findings": [], "suppressed": [],
                    "coverage": {"state": UNAVAILABLE,
                                 "detail": f"{rel}: sparkrun validate printed invalid JSON"}}
        for issue in payload.get("issues", []) if isinstance(payload, dict) else []:
            if not isinstance(issue, dict):
                continue
            code = str(issue.get("code") or "validate-issue")
            line = int(issue.get("line") or 0)
            current.add((rel, code, line))
            if (rel, code, line) in baseline_pairs:
                continue
            entry = _accepted(ctx["accept"]["accepted"], "lint", rel)
            if entry:
                suppressed.append({"check": "F", "recipe_path": rel, "observed": code,
                                   "reason": entry["reason"], "since": entry["since"]})
                continue
            severity = {"error": "high", "warning": "normal"}.get(
                str(issue.get("severity") or "").lower(), "low")
            findings.append(_finding(
                "F", f"F:{code}", rel, "lint", severity,
                observed=f"{rel}:{line}:{code}", pointer=f"{rel}:{line}",
                reason=str(issue.get("summary") or code),
                proposed_change={"fix": str(issue.get("fix") or "")},
            ))
    gone = sorted(baseline_pairs - current)
    detail = f"{len(findings)} new finding(s); {len(gone)} baseline row(s) gone"
    return {"check": "F", "findings": findings, "suppressed": suppressed,
            "coverage": {"state": RUN, "detail": detail}}


def check_g_measured_staleness(ctx: dict[str, Any], prior: list[dict[str, Any]] | None = None,
                               *_: Any) -> dict[str, Any]:
    """G: a measured result older than 30 days while an upstream signal moved after it."""
    receipts = ctx["receipts"]
    if not receipts:
        return {"check": "G", "findings": [], "suppressed": [],
                "coverage": {"state": SKIPPED,
                             "detail": "no --receipts database supplied"}}
    now = ctx["now"]
    signals: dict[str, float] = {}
    for row in ctx["report"]["rows"]:
        if row["class"] not in sweep.DRIFT_CLASSES:
            continue
        at = _epoch(row.get("cached_at"))
        if at is not None:
            signals[row["path"]] = max(signals.get(row["path"], 0.0), at)
    for finding in prior or []:
        at = _epoch(finding["evidence"].get("as_of"))
        if at is not None:
            path = finding["recipe_path"]
            signals[path] = max(signals.get(path, 0.0), at)
    findings: list[dict[str, Any]] = []
    no_receipt = fresh = 0
    for path, created in sorted(receipts.items()):
        age = _days_between(created, now)
        if age is None:
            continue
        if age <= STALE_AFTER_DAYS:
            fresh += 1
            continue
        measured_at = _epoch(created) or 0.0
        if signals.get(path, 0.0) <= measured_at:
            no_receipt += 1  # stale but nothing upstream moved: informational only
            continue
        findings.append(_finding(
            "G", "G:measured-stale", path, "stale", "low",
            observed=created, as_of=_iso(signals[path]), pointer=path,
            last_measured_at=created, receipt_age_days=age,
            reason=f"the newest measured receipt is {age} days old and an upstream "
                   "signal moved after it",
        ))
    detail = (f"{len(findings)} stale arm(s); {fresh} receipt(s) within "
              f"{STALE_AFTER_DAYS} days; {no_receipt} stale with no newer signal")
    return {"check": "G", "findings": findings, "suppressed": [],
            "coverage": {"state": RUN, "detail": detail}}


def _declared_cves(text: str) -> list[str]:
    """The CVE ids a recipe declares under ``metadata.security.cves`` (no YAML parser)."""
    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if re.match(r"^metadata:\s*(#.*)?$", line)),
        None,
    )
    if start is None:
        return []
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i] and not lines[i][0].isspace():
            end = i
            break
    block = lines[start + 1 : end]
    for index, line in enumerate(block):
        match = re.match(r"^(\s+)security:\s*(#.*)?$", line)
        if not match:
            continue
        indent = len(match.group(1))
        for cursor in range(index + 1, len(block)):
            child = block[cursor]
            if not child.strip() or child.lstrip().startswith("#"):
                continue
            if len(child) - len(child.lstrip()) <= indent:
                break
            cves_match = re.match(r"^\s*cves:\s*(.*)$", child)
            if not cves_match:
                continue
            inline = cves_match.group(1).strip()
            if inline.startswith("[") and inline.endswith("]"):
                return [part.strip().strip("'\"") for part in inline[1:-1].split(",") if part.strip()]
            key_indent = len(child) - len(child.lstrip())
            cves: list[str] = []
            for entry in block[cursor + 1 :]:
                if not entry.strip():
                    continue
                if len(entry) - len(entry.lstrip()) <= key_indent:
                    break
                item = re.match(r"^\s*-\s*(\S+)\s*$", entry)
                if item:
                    cves.append(item.group(1).strip("'\""))
            return cves
        return []
    return []


def check_h_security_declaration(ctx: dict[str, Any], findings: list[dict[str, Any]] | None = None,
                                 *_: Any) -> dict[str, Any]:
    """H: carry each recipe's declared CVE patch onto its findings; never fetches.

    The carried declaration widens a re-pin's security band; it never creates a
    trigger. Only a feed-supplied ``security_trigger`` may propose one.
    """
    declared: dict[str, list[str]] = {}
    for path in sorted(ctx["recipes"]):
        cves = _declared_cves(_read(ctx["root"], path))
        if cves:
            declared[path] = cves
    carried = 0
    for finding in findings or []:
        cves = declared.get(str(finding["recipe_path"]))
        if cves:
            finding["security"] = {"cves": cves}
            carried += 1
    return {"check": "H", "findings": [], "suppressed": [],
            "coverage": {"state": RUN,
                         "detail": f"{len(declared)} recipe(s) declare CVEs; "
                                   f"{carried} finding(s) carry the declaration"}}


CHECK_FUNCTIONS: dict[str, Callable[..., dict[str, Any]]] = {
    "A": check_a_container_tag_drift,
    "B": check_b_model_revision_drift,
    "C": check_c_engine_build_ref_drift,
    "D": check_d_newer_quantisations,
    "E": check_e_deprecated_upstream,
    "F": check_f_recipe_lint_drift,
    "G": check_g_measured_staleness,
    "H": check_h_security_declaration,
}


def run(argv: list[str] | None = None, *, fetch: Callable[..., Any] | None = None,
        sparkrun: Callable[..., tuple[int, str, str]] | None = None,
        sparkrun_version: str | None = None,
        root: Path | str | None = None) -> tuple[int, dict[str, Any]]:
    """Returns ``(exit code, report)``; raises ``SweepError`` when it cannot run at all."""
    args = build_parser().parse_args(argv)
    only = [c.strip().upper() for c in (args.only or "").split(",") if c.strip()] or list(CHECKS)
    unknown = [c for c in only if c not in CHECKS]
    if unknown:
        raise sweep.SweepError(f"--only: unknown check(s) {', '.join(unknown)}; "
                               f"known: {', '.join(CHECKS)}")
    repo = sweep.repo_root(args.repo or root)
    now = _epoch(args.now) if args.now else time.time()
    if now is None:
        raise sweep.SweepError(f"--now {args.now!r}: not an ISO-8601 timestamp")

    accept_path = Path(args.accept_file) if args.accept_file else repo / ACCEPT_DEFAULT
    accept = load_accept_file(accept_path) if accept_path.exists() else {
        "accepted": [], "lint_baseline": {}}
    sweep_accept = []
    sweep_accept_path = repo / SWEEP_ACCEPT_DEFAULT
    if sweep_accept_path.exists():
        sweep_accept = sweep.load_accept_file(sweep_accept_path)

    receipts = load_receipts(Path(args.receipts)) if args.receipts else {}
    fetcher = sweep.Fetcher(timeout=args.timeout, cache_path=None if args.dry_run else args.cache,
                            token=sweep._hf_token("HF_TOKEN"), fetch=fetch)
    try:
        if args.pin_drift_issue:
            try:
                issue_text = Path(args.pin_drift_issue).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise sweep.SweepError(
                    f"--pin-drift-issue {args.pin_drift_issue}: unreadable ({exc})"
                ) from None
            report = parse_pin_drift_issue(issue_text)
        else:
            report = sweep.sweep(repo, fetcher, only_recipe=args.recipe, lane=args.lane,
                                 accept_entries=sweep_accept)
        recipes = _recipe_map(repo, args.lane, args.recipe)
        paths = sweep.tracked_paths(repo)
        ctx: dict[str, Any] = {
            "root": repo, "report": report, "recipes": recipes,
            "model_repos": _model_repos(recipes),
            "github_repos": _github_repos(repo, paths),
            "fetcher": fetcher, "now": now, "receipts": receipts, "accept": accept,
            "sparkrun": sparkrun, "sparkrun_bin": args.sparkrun_bin,
            "sparkrun_home": args.sparkrun_home,
            "sparkrun_version": sparkrun_version, "lint_timeout": max(30.0, float(args.timeout) * 2),
            "write_lint_baseline": args.write_lint_baseline, "write_accept": False,
            "pool": ThreadPoolExecutor(max_workers=4),
        }
        coverage = {c: {"state": SKIPPED, "detail": "not selected"} for c in CHECKS}
        findings: list[dict[str, Any]] = []
        suppressed: list[dict[str, Any]] = []
        try:
            for check in CHECKS:
                if check not in only:
                    continue
                result = (CHECK_FUNCTIONS[check](ctx, findings)
                          if check in ("G", "H") else CHECK_FUNCTIONS[check](ctx))
                coverage[check] = result["coverage"]
                findings.extend(result["findings"])
                suppressed.extend(result["suppressed"])
        finally:
            ctx["pool"].shutdown(wait=True)
        if ctx["write_accept"] and not args.dry_run:
            payload = {"accepted": accept["accepted"],
                       "lint_baseline": accept.get("lint_baseline") or {}}
            accept_path.write_text(json.dumps(payload, indent=1) + "\n")
        findings = _sort_findings(dedupe_findings(findings))
        for index, finding in enumerate(findings):
            finding["rank"] = index + 1
        unavailable = [c for c in CHECKS if coverage[c]["state"] == UNAVAILABLE]
        totals = {
            "checks_ran": sum(1 for c in CHECKS if coverage[c]["state"] == RUN),
            "checks_skipped": sum(1 for c in CHECKS if coverage[c]["state"] == SKIPPED),
            "checks_unavailable": len(unavailable),
            "findings": len(findings),
            "suppressed": len(suppressed),
            "by_check": {c: sum(1 for f in findings if f["check"] == c) for c in CHECKS},
        }
        code = 2 if unavailable else (1 if findings else 0)
        out = {
            "generated_at": _iso(),
            "as_of": _iso(now),
            "now": now,
            "root": str(repo),
            "dry_run": bool(args.dry_run),
            "clean": code == 0,
            "exit_code": code,
            "harms": {"unavailable": unavailable,
                      "unresolvable": [f["finding_id"] for f in findings
                                       if "unresolvable" in f["check_class"]]},
            "coverage": coverage,
            "findings": findings,
            "suppressed": suppressed,
            "totals": totals,
            "sweep_totals": report.get("totals", {}),
            "accept_file": str(accept_path) if accept_path.exists() else "",
        }
        print(summary(out))
        if not args.dry_run:
            if args.json:
                Path(args.json).parent.mkdir(parents=True, exist_ok=True)
                Path(args.json).write_text(json.dumps(out, indent=2) + "\n")
            if args.markdown:
                Path(args.markdown).parent.mkdir(parents=True, exist_ok=True)
                Path(args.markdown).write_text(render_markdown(out))
        return code, out
    finally:
        if not args.dry_run:
            try:
                fetcher.save()
            except OSError as exc:
                print(f"warning: could not write --cache {args.cache}: {exc}", file=sys.stderr)


def summary(report: dict[str, Any]) -> str:
    totals = report["totals"]
    lines = [f"recipe updates: {totals['findings']} finding(s), "
             f"{totals['suppressed']} suppressed, {totals['checks_ran']}/{len(CHECKS)} checks ran"
             + (", DRY RUN" if report["dry_run"] else "")
             + f", exit {report['exit_code']}"]
    for check in CHECKS:
        row = report["coverage"][check]
        lines.append(f"  {check} {row['state']:<11} {row['detail']}")
    for finding in report["findings"]:
        lines.append(f"  [{finding['severity']:<6}] {finding['check']} "
                     f"{finding['recipe_path']} — {finding['reason']}")
    return "\n".join(lines)


def render_markdown(report: dict[str, Any]) -> str:
    totals = report["totals"]
    out = [f"# Recipe updates — {report['as_of']}", "",
           f"{totals['findings']} finding(s), {totals['suppressed']} accepted suppression(s), "
           f"{totals['checks_unavailable']} unavailable check(s); exit {report['exit_code']}.", "",
           "| check | state | detail |", "|---|---|---|"]
    for check in CHECKS:
        row = report["coverage"][check]
        out.append(f"| {check} | {row['state']} | {row['detail'].replace('|', '/')} |")
    out += ["", "| sev | check | arm | kind | pinned | observed | reason |",
            "|---|---|---|---|---|---|---|"]
    for finding in report["findings"]:
        ev = finding["evidence"]
        out.append(f"| {finding['severity']} | {finding['check']} | `{finding['recipe_path']}` "
                   f"| {finding['update_kind']} | `{ev['pinned'] or '-'}` "
                   f"| `{ev['observed'] or '-'}` | {finding['reason'].replace('|', '/')} |")
    if report["suppressed"]:
        out += ["", "## Accepted suppressions", "",
                "| check | arm | since | reason |", "|---|---|---|---|"]
        for row in report["suppressed"]:
            out.append(f"| {row['check']} | `{row['recipe_path']}` | {row['since']} "
                       f"| {row['reason'].replace('|', '/')} |")
    return "\n".join(out) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Census the shipped arms for pin, quant, engine, lint and staleness drift.")
    parser.add_argument("--repo", metavar="PATH", help="repo root (default: cwd)")
    parser.add_argument("--json", metavar="PATH", help="write the report as JSON")
    parser.add_argument("--markdown", metavar="PATH", help="write the report as markdown")
    parser.add_argument("--cache", metavar="PATH", help="JSON cache of upstream responses")
    parser.add_argument("--receipts", metavar="PATH",
                        help="autofactory factory.db; measured receipts feed checks D and G")
    parser.add_argument("--now", metavar="ISO", help="clock for ages (tests and replays)")
    parser.add_argument("--accept-file", metavar="PATH",
                        help=f"suppressions for D–G (default: {ACCEPT_DEFAULT} when present)")
    parser.add_argument("--pin-drift-issue", metavar="PATH",
                        help="read the refresh-sweep pin-drift issue markdown instead of "
                             "re-running the sweep for checks A-C and G")
    parser.add_argument("--write-lint-baseline", action="store_true",
                        help="re-baseline the lint check after a sparkrun version change")
    parser.add_argument("--dry-run", action="store_true",
                        help="run every check and write nothing (no report, no cache)")
    parser.add_argument("--only", metavar="A,C", help="run only these checks")
    parser.add_argument("--lane", metavar="LANE", help="restrict recipes to recipes/<LANE>/")
    parser.add_argument("--recipe", metavar="PATH", help="restrict to one recipe file")
    parser.add_argument("--sparkrun-bin", default="sparkrun", metavar="PATH")
    parser.add_argument("--sparkrun-home", default=os.environ.get("HOME", ""), metavar="PATH")
    parser.add_argument("--timeout", type=float, default=30, metavar="SECONDS",
                        help="per-request timeout (default: 30)")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        code, _report = run(argv)
        return code
    except sweep.SweepError as exc:
        print(f"recipe-updates: could not run: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"recipe-updates: could not run: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())


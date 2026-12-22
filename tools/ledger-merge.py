#!/usr/bin/env python3
"""Resolve shared-ledger conflicts with a strict, fail-closed three-way merge.

Only paths named by ``tools/ledger-policy.json`` are touched:

* ``generated`` files are regenerated in the final tree and verified; they are
  never hand-merged.
* ``structured_append`` JSON ledgers union entries keyed by their identity
  fields; deletions/edits fail closed.
* ``append_only_text`` files union non-overlapping added blocks (deduped,
  deterministic); same-line edits, deletions and structure changes fail closed.

Everything else (recipe YAML, code, tests, unlisted prose) is refused. The
resolver never aborts a git rebase itself: callers decide whether remaining
paths are genuine conflicts.
"""

from __future__ import annotations

import argparse
from difflib import SequenceMatcher
import fnmatch
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping, Sequence

DEFAULT_REPO = Path(__file__).resolve().parent.parent
DEFAULT_POLICY = "tools/ledger-policy.json"


class LedgerMergeError(RuntimeError):
    """The path cannot be auto-merged; the caller keeps it as a real conflict."""


def load_policy(repo: Path, policy_path: str | Path | None = None) -> dict[str, Any]:
    path = Path(policy_path) if policy_path else Path(repo) / DEFAULT_POLICY
    if not path.is_absolute():
        path = Path(repo) / path
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LedgerMergeError(f"ledger policy unreadable at {path}: {exc}") from exc
    if not isinstance(raw, dict) or int(raw.get("version") or 0) != 1:
        raise LedgerMergeError("ledger policy must be a version 1 JSON object")
    allowed = {"version", "generated", "structured_append", "append_only_text", "deny"}
    extra = sorted(set(raw) - allowed)
    if extra:
        raise LedgerMergeError(f"ledger policy has unknown keys: {extra}")
    for key in ("generated", "structured_append", "append_only_text", "deny"):
        if not isinstance(raw.get(key, []), list):
            raise LedgerMergeError(f"ledger policy {key} must be a list")
    for entry in raw.get("generated", []):
        if not isinstance(entry, dict) or not entry.get("path"):
            raise LedgerMergeError("generated entry requires a path")
        if not isinstance(entry.get("regenerate"), list) or not entry.get("regenerate"):
            raise LedgerMergeError(f"generated {entry.get('path')} requires regenerate argv")
        if not isinstance(entry.get("verify"), list) or not entry.get("verify"):
            raise LedgerMergeError(f"generated {entry.get('path')} requires verify argv")
    for entry in raw.get("structured_append", []):
        if not isinstance(entry, dict) or not entry.get("path"):
            raise LedgerMergeError("structured_append entry requires a path")
        if not isinstance(entry.get("key_fields"), list) or not entry["key_fields"]:
            raise LedgerMergeError(f"structured_append {entry.get('path')} requires key_fields")
    for entry in raw.get("append_only_text", []):
        if not isinstance(entry, dict):
            raise LedgerMergeError("append_only_text entry must be an object")
        if not entry.get("path") and not entry.get("glob"):
            raise LedgerMergeError("append_only_text entry requires path or glob")
        if str(entry.get("mode") or "lines") not in {"lines", "lane_table"}:
            raise LedgerMergeError(
                f"append_only_text {entry.get('path') or entry.get('glob')} has unknown mode"
            )
    return raw


def _matches(pattern: str, path: str) -> bool:
    if pattern == path:
        return True
    if fnmatch.fnmatch(path, pattern):
        return True
    # fnmatch's * crosses slashes; allow the explicit glob form used in policy.
    return Path(path).match(pattern)


def _denied(path: str, policy: Mapping[str, Any]) -> bool:
    return any(_matches(str(pattern), path) for pattern in policy.get("deny") or [])


def classify_path(path: str, policy: Mapping[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Return ``(category, entry)`` for one repo-relative path."""
    clean = path.strip().lstrip("./")
    for entry in policy.get("generated") or []:
        if _matches(str(entry.get("path")), clean):
            return "generated", entry
    for entry in policy.get("structured_append") or []:
        if _matches(str(entry.get("path")), clean):
            return "structured_append", entry
    for entry in policy.get("append_only_text") or []:
        pattern = str(entry.get("path") or entry.get("glob") or "")
        if pattern and _matches(pattern, clean):
            return "append_only_text", entry
    if _denied(clean, policy):
        return "denied", None
    return "unknown", None


def _split_lines(text: str) -> list[str]:
    # Keep line endings out so comparison/dedupe ignores CRLF differences; the
    # merged file uses the two sides' own newline style through join below.
    return text.splitlines()


def _join_lines(lines: Sequence[str], original: str) -> str:
    text = "\n".join(lines)
    if lines and (original.endswith("\n") or not original):
        text += "\n"
    return text


def _insertions(
    base: Sequence[str], side: Sequence[str]
) -> tuple[dict[int, list[tuple[str, ...]]], str]:
    """Only pure insertions are auto-mergeable; edits/deletions refuse."""
    matcher = SequenceMatcher(None, list(base), list(side), autojunk=False)
    found: dict[int, list[tuple[str, ...]]] = {}
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag != "insert":
            return {}, f"non-insert change ({tag}) at base line {i1 + 1}"
        block = tuple(side[j1:j2])
        if not block:
            continue
        found.setdefault(i1, []).append(block)
    return found, ""


def _lane_table_allowed(block: Sequence[str]) -> bool:
    nonempty = [line.strip() for line in block if line.strip()]
    if not nonempty:
        return False
    first = nonempty[0]
    if first.startswith("#") or first.startswith("```") or first.startswith("Lane doc:"):
        return False
    if any(
        line.startswith("#") or line.startswith("```") or line.startswith("Lane doc:")
        for line in nonempty
    ):
        return False
    return first.startswith("|") or first.startswith("*") or first.startswith("-")


def merge_text_three_way(
    base: str,
    ours: str,
    theirs: str,
    *,
    mode: str = "lines",
    dedupe: bool = True,
) -> str:
    """Three-way union of non-overlapping additions; fail closed otherwise."""
    base_lines = _split_lines(base)
    ours_lines = _split_lines(ours)
    theirs_lines = _split_lines(theirs)
    ours_adds, error = _insertions(base_lines, ours_lines)
    if error:
        raise LedgerMergeError(f"left side {error}")
    theirs_adds, error = _insertions(base_lines, theirs_lines)
    if error:
        raise LedgerMergeError(f"right side {error}")
    combined: dict[int, list[tuple[str, ...]]] = {}
    for position in sorted(set(ours_adds) | set(theirs_adds)):
        blocks = list(ours_adds.get(position, [])) + list(theirs_adds.get(position, []))
        if dedupe:
            blocks = list(dict.fromkeys(blocks))
        if mode == "lane_table":
            for block in blocks:
                if not _lane_table_allowed(block):
                    raise LedgerMergeError(
                        "README lane-table conflict has a structural or non-row addition"
                    )
        combined[position] = sorted(blocks)
    merged: list[str] = []
    for index in range(len(base_lines) + 1):
        if index in combined:
            for block in combined[index]:
                merged.extend(block)
        if index < len(base_lines):
            merged.append(base_lines[index])
    original = theirs if theirs.endswith("\n") else ours
    return _join_lines(merged, original)


def _parse_structured(text: str, list_key: str) -> dict[str, Any]:
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise LedgerMergeError(f"structured ledger is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise LedgerMergeError("structured ledger must be a JSON object")
    entries = document.get(list_key)
    if not isinstance(entries, list):
        raise LedgerMergeError(f"structured ledger lacks list {list_key!r}")
    return document


def _entry_key(entry: Any, key_fields: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(entry, dict):
        raise LedgerMergeError("structured ledger entry must be an object")
    values: list[str] = []
    for field in key_fields:
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            raise LedgerMergeError(f"structured ledger entry lacks {field!r}")
        values.append(value)
    return tuple(values)


def _structured_map(
    document: Mapping[str, Any], list_key: str, key_fields: Sequence[str]
) -> tuple[dict[tuple[str, ...], dict[str, Any]], list[tuple[str, ...]]]:
    entries = document[list_key]
    mapped: dict[tuple[str, ...], dict[str, Any]] = {}
    order: list[tuple[str, ...]] = []
    for entry in entries:
        key = _entry_key(entry, key_fields)
        if key in mapped:
            raise LedgerMergeError(f"duplicate structured ledger key {key!r}")
        mapped[key] = dict(entry)
        order.append(key)
    return mapped, order


def merge_structured_json(
    base: str,
    ours: str,
    theirs: str,
    *,
    list_key: str = "accepted",
    key_fields: Sequence[str] = ("class", "ref"),
) -> str:
    """Union ``accepted`` entries keyed by identity, deterministic order."""
    base_doc = _parse_structured(base, list_key)
    ours_doc = _parse_structured(ours, list_key)
    theirs_doc = _parse_structured(theirs, list_key)
    for key in set(base_doc) | set(ours_doc) | set(theirs_doc):
        if key == list_key:
            continue
        if ours_doc.get(key) != base_doc.get(key) or theirs_doc.get(key) != base_doc.get(key):
            raise LedgerMergeError(
                f"structured ledger non-{list_key} field {key!r} changed; refusing"
            )
    base_map, _ = _structured_map(base_doc, list_key, key_fields)
    ours_map, _ = _structured_map(ours_doc, list_key, key_fields)
    theirs_map, _ = _structured_map(theirs_doc, list_key, key_fields)
    for key, entry in base_map.items():
        if key not in ours_map or key not in theirs_map:
            raise LedgerMergeError(f"structured ledger entry {key!r} was deleted")
        if ours_map[key] != entry or theirs_map[key] != entry:
            raise LedgerMergeError(f"structured ledger entry {key!r} was edited")
    merged: dict[tuple[str, ...], dict[str, Any]] = dict(base_map)
    for side in (ours_map, theirs_map):
        for key, entry in side.items():
            if key in base_map:
                continue
            if key in merged and merged[key] != entry:
                raise LedgerMergeError(f"structured ledger key {key!r} differs between sides")
            merged[key] = entry
    ordered = [
        merged[key]
        for key in sorted(
            merged,
            key=lambda k: (k, json.dumps(merged[k], sort_keys=True)),
        )
    ]
    result = {key: value for key, value in base_doc.items() if key != list_key}
    result[list_key] = ordered
    return json.dumps(result, indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def merge_path_text(
    path: str,
    base: str,
    ours: str,
    theirs: str,
    policy: Mapping[str, Any],
) -> str:
    category, entry = classify_path(path, policy)
    if category == "structured_append":
        entry = entry or {}
        return merge_structured_json(
            base,
            ours,
            theirs,
            list_key=str(entry.get("list_key") or "accepted"),
            key_fields=tuple(str(f) for f in entry.get("key_fields") or ["class", "ref"]),
        )
    if category == "append_only_text":
        entry = entry or {}
        return merge_text_three_way(
            base, ours, theirs, mode=str(entry.get("mode") or "lines")
        )
    raise LedgerMergeError(f"{path}: category {category} is not text-mergeable")


def _git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(tree: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(tree), *args],
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=120,
        check=False,
    )
    if check and proc.returncode != 0:
        raise LedgerMergeError(
            f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()[:400]}"
        )
    return proc


def conflicted_paths(tree: Path) -> list[str]:
    proc = _git(tree, "diff", "--name-only", "--diff-filter=U", check=False)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _stage_blob(tree: Path, stage: int, path: str) -> str | None:
    proc = _git(tree, "show", f":{stage}:{path}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def resolve_path_in_tree(
    tree: Path, path: str, policy: Mapping[str, Any]
) -> tuple[bool, str]:
    """Resolve one conflicted path if allowlisted; returns (resolved, detail)."""
    category, entry = classify_path(path, policy)
    if category == "generated":
        ok, detail = _run_argv(tree, (entry or {}).get("regenerate") or [])
        if not ok:
            return False, f"generated regenerate failed: {detail}"
        add = _git(tree, "add", "--", path, check=False)
        if add.returncode != 0:
            return False, "generated file could not be staged"
        return True, "deferred_generated"
    if category not in {"structured_append", "append_only_text"}:
        return False, f"not allowlisted ({category})"
    base = _stage_blob(tree, 1, path)
    ours = _stage_blob(tree, 2, path)
    theirs = _stage_blob(tree, 3, path)
    if base is None and ours is None and theirs is None:
        return False, "no index stages"
    if base is None:
        base = ""
    if ours is None:
        ours = ""
    if theirs is None:
        theirs = ""
    try:
        merged = merge_path_text(path, base, ours, theirs, policy)
    except LedgerMergeError as exc:
        return False, str(exc)
    target = tree / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(merged, encoding="utf-8")
    _git(tree, "add", "--", path)
    return True, f"merged:{category}"


def resolve_tree_conflicts(
    tree: Path,
    policy: Mapping[str, Any],
    *,
    limit: int = 200,
) -> dict[str, Any]:
    """Resolve every allowlisted path currently unmerged in ``tree``."""
    report: dict[str, Any] = {
        "resolved": [],
        "generated": [],
        "unresolved": [],
        "details": {},
    }
    for _ in range(max(1, limit)):
        paths = conflicted_paths(tree)
        if not paths:
            break
        remaining: list[str] = []
        changed = False
        for path in paths:
            ok, detail = resolve_path_in_tree(tree, path, policy)
            report["details"][path] = detail
            if not ok:
                remaining.append(path)
                continue
            changed = True
            if detail == "deferred_generated":
                if path not in report["generated"]:
                    report["generated"].append(path)
            elif path not in report["resolved"]:
                report["resolved"].append(path)
        if remaining:
            report["unresolved"] = sorted(remaining)
            return report
        if not changed:
            report["unresolved"] = sorted(paths)
            return report
        # Let the caller continue the rebase; resolving stages creates an empty
        # diff only when git expects a manual --continue, which is not this
        # function's job. Callers call resolve_tree_conflicts after each stop.
        break
    return report


def _run_argv(tree: Path, argv: Sequence[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [str(part) for part in argv],
            cwd=str(tree),
            capture_output=True,
            text=True,
            env=_git_env(),
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    detail = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0, detail[-2000:]


def regenerate_and_verify(
    tree: Path,
    policy: Mapping[str, Any],
    *,
    paths: Sequence[str] | None = None,
    stage: bool = True,
) -> dict[str, Any]:
    """Regenerate generated ledgers in ``tree`` and run policy verifiers."""
    wanted = set(paths or [])
    report: dict[str, Any] = {
        "regenerated": [],
        "verified": [],
        "failed": [],
        "details": {},
    }
    for entry in policy.get("generated") or []:
        path = str(entry.get("path") or "")
        if wanted and path not in wanted:
            continue
        ok, detail = _run_argv(tree, entry.get("regenerate") or [])
        report["details"][f"regenerate:{path}"] = detail
        if not ok:
            report["failed"].append({"path": path, "step": "regenerate", "detail": detail})
            continue
        if stage:
            add = _git(tree, "add", "--", path, check=False)
            if add.returncode != 0:
                report["failed"].append(
                    {
                        "path": path,
                        "step": "stage",
                        "detail": (add.stderr or add.stdout).strip()[:400],
                    }
                )
                continue
        report["regenerated"].append(path)
        verify = list(entry.get("verify") or [])
        if verify:
            v_ok, v_detail = _run_argv(tree, verify)
            report["details"][f"verify:{path}"] = v_detail
            if not v_ok:
                report["failed"].append(
                    {"path": path, "step": "verify", "detail": v_detail}
                )
                continue
        report["verified"].append(path)
    # Structured JSON ledgers must stay valid JSON after a union.
    for entry in policy.get("structured_append") or []:
        path = str(entry.get("path") or "")
        if wanted and path not in wanted:
            continue
        target = tree / path
        if not target.is_file():
            continue
        try:
            document = _parse_structured(
                target.read_text(encoding="utf-8"),
                str(entry.get("list_key") or "accepted"),
            )
            key_fields = tuple(str(f) for f in entry.get("key_fields") or ["class", "ref"])
            _structured_map(document, str(entry.get("list_key") or "accepted"), key_fields)
        except LedgerMergeError as exc:
            report["failed"].append(
                {"path": path, "step": "validate", "detail": str(exc)}
            )
            continue
        if path not in report["verified"]:
            report["verified"].append(path)
    return report


def _load_policy_for(
    tree: Path, repo: Path | None, policy_path: str | Path | None
) -> tuple[Path, dict[str, Any]]:
    for candidate in (tree / DEFAULT_POLICY, (repo or DEFAULT_REPO) / DEFAULT_POLICY):
        if policy_path is None and candidate.is_file():
            return candidate.parent.parent, load_policy(candidate.parent.parent, candidate)
    if policy_path is not None:
        path = Path(policy_path)
        if not path.is_absolute():
            path = Path(tree) / path
        return path.parent.parent, load_policy(path.parent.parent, path)
    return tree, load_policy(tree, policy_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", default=None, help="Path to ledger-policy.json")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_resolve = sub.add_parser("resolve-tree", help="Resolve allowlisted conflicts in a tree")
    p_resolve.add_argument("tree")
    p_resolve.add_argument("--json", action="store_true", dest="as_json")
    p_regen = sub.add_parser("regenerate-tree", help="Regenerate and verify generated ledgers")
    p_regen.add_argument("tree")
    p_regen.add_argument("--path", action="append", default=[])
    p_regen.add_argument("--json", action="store_true", dest="as_json")
    p_class = sub.add_parser("classify", help="Classify one repo-relative path")
    p_class.add_argument("path")
    p_class.add_argument("--repo", default=str(DEFAULT_REPO))
    args = parser.parse_args(argv)
    try:
        if args.cmd == "classify":
            repo = Path(args.repo)
            policy = load_policy(repo, args.policy)
            category, entry = classify_path(args.path, policy)
            print(json.dumps({"path": args.path, "category": category, "entry": entry}))
            return 0
        tree = Path(args.tree).resolve()
        repo, policy = _load_policy_for(tree, None, args.policy)
        if args.cmd == "resolve-tree":
            report = resolve_tree_conflicts(tree, policy)
            if args.as_json:
                print(json.dumps(report, sort_keys=True))
            else:
                print(
                    f"resolved={len(report['resolved'])} generated={len(report['generated'])} "
                    f"unresolved={len(report['unresolved'])}"
                )
            return 0 if not report["unresolved"] else 1
        report = regenerate_and_verify(tree, policy, paths=args.path or None)
        if args.as_json:
            print(json.dumps(report, sort_keys=True))
        else:
            print(
                f"regenerated={len(report['regenerated'])} verified={len(report['verified'])} "
                f"failed={len(report['failed'])}"
            )
        return 0 if not report["failed"] else 1
    except LedgerMergeError as exc:
        print(f"ledger-merge: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

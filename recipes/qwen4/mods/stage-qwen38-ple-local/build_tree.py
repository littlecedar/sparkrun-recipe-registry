#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build the node-local Qwen3.8-Flash-Next PLE table tree.

The tree at /cache/runtime/qwen38-ple-local is a symlink farm over the read-only
Hugging Face snapshot with REAL files only for the 16 safetensors shards that
carry the PLE n-gram table. VLLM_PLE_TABLE_MEMORY=disk then reads local storage
instead of the BeeGFS snapshot, while config, tokenizer, index and the 25 dense
weight shards remain symlinks.

Stdlib-only, because mods run inside the serving image (bash + stdlib Python).
The state is fail-closed: every index/config/coverage/size/space error exits
non-zero, a copy is written to <file>.partial and size-checked before an atomic
rename, and the stamp lives outside the tree so a half-built tree cannot read as
current.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path, PurePosixPath

PLE_KEY_PREFIX = (
    "model.language_model.layers.1.ple.ple_embedding.ngram_embedding.shard_"
)
TREE_NAME = "qwen38-ple-local"
STAMP_NAME = "qwen38-ple-local.json"
STAMP_VERSION = 1
FREE_HEADROOM_PERCENT = 10


class StageError(RuntimeError):
    """A fail-closed staging error: the launch must stop, never fall back."""


def log(message: str) -> None:
    print(f"[build_tree] {message}", flush=True)


def safe_relative_name(name: object) -> str:
    """Validate an index-supplied shard path as a plain relative POSIX path."""
    if not isinstance(name, str) or not name:
        raise StageError(f"unsafe index shard name: {name!r}")
    if "\\" in name or name.startswith("/"):
        raise StageError(f"unsafe index shard name: {name!r}")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise StageError(f"unsafe index shard name: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or str(path) != name:
        raise StageError(f"unsafe index shard name: {name!r}")
    return name


def read_split_ngram_parts(config_path: Path) -> int:
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise StageError(f"missing config.json at {config_path}") from None
    except (OSError, ValueError) as exc:
        raise StageError(f"cannot read config.json at {config_path}: {exc}") from None
    if not isinstance(config, dict):
        raise StageError("config.json is not a JSON object")
    text_config = config.get("text_config")
    if not isinstance(text_config, dict):
        raise StageError("config.json has no text_config mapping")
    parts = text_config.get("split_ngram_parts")
    if isinstance(parts, bool) or not isinstance(parts, int) or parts <= 0:
        raise StageError(
            "config.json text_config.split_ngram_parts is missing or not a positive integer"
        )
    top_level = config.get("split_ngram_parts")
    if top_level is not None:
        if isinstance(top_level, bool) or not isinstance(top_level, int) or top_level != parts:
            raise StageError(
                "config.json split_ngram_parts is inconsistent: "
                f"top-level {top_level!r} != text_config {parts!r}"
            )
    return parts


def expected_ple_keys(parts: int) -> set[str]:
    keys: set[str] = set()
    for index in range(parts):
        keys.add(f"{PLE_KEY_PREFIX}{index}.weight")
        keys.add(f"{PLE_KEY_PREFIX}{index}.weight_scale")
    return keys


def read_index(index_path: Path, parts: int) -> list[str]:
    """Return the sorted table-shard file names covering every expected PLE key."""
    try:
        payload = json.loads(Path(index_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise StageError(f"missing index at {index_path}") from None
    except (OSError, ValueError) as exc:
        raise StageError(f"cannot read index at {index_path}: {exc}") from None
    if not isinstance(payload, dict):
        raise StageError("model.safetensors.index.json is not a JSON object")
    weight_map = payload.get("weight_map")
    if not isinstance(weight_map, dict) or not weight_map:
        raise StageError("model.safetensors.index.json has no non-empty weight_map")
    expected = expected_ple_keys(parts)
    found = {
        key: value
        for key, value in weight_map.items()
        if isinstance(key, str) and PLE_KEY_PREFIX in key
    }
    missing = sorted(expected - set(found))
    if missing:
        raise StageError(
            f"PLE key coverage incomplete: missing {len(missing)} of {len(expected)} keys, "
            f"e.g. {missing[0]}"
        )
    extra = sorted(set(found) - expected)
    if extra:
        raise StageError(f"PLE key coverage has unexpected keys, e.g. {extra[0]}")
    files = sorted({safe_relative_name(found[key]) for key in expected})
    if not files:
        raise StageError("no PLE table shard files derived from the index")
    return files


def make_plan(snapshot: str, revision: str, mod_version: str) -> dict:
    if not revision:
        raise StageError("model revision is required for the staging stamp")
    if not mod_version:
        raise StageError("mod version is required for the staging stamp")
    snap = Path(snapshot)
    if not snap.is_dir():
        raise StageError(f"snapshot directory not found: {snapshot}")
    snap_real = os.path.realpath(snap)
    parts = read_split_ngram_parts(Path(snap_real) / "config.json")
    names = read_index(Path(snap_real) / "model.safetensors.index.json", parts)
    table_files = []
    for name in names:
        joined = os.path.normpath(os.path.join(snap_real, name))
        if os.path.commonpath([snap_real, joined]) != snap_real:
            raise StageError(f"PLE shard path escapes snapshot: {name}")
        source = Path(joined)
        if not source.is_file():
            raise StageError(f"PLE table shard missing in snapshot: {name}")
        size = source.stat().st_size
        if size <= 0:
            raise StageError(f"PLE table shard is empty: {name}")
        table_files.append({"name": name, "size": size})
    total = sum(item["size"] for item in table_files)
    if total <= 0:
        raise StageError("PLE table shard total is zero")
    return {
        "snapshot": snap_real,
        "revision": revision,
        "mod_version": mod_version,
        "split_ngram_parts": parts,
        "table_count": len(table_files),
        "table_bytes": total,
        "table_files": table_files,
    }


def format_plan(plan: dict) -> str:
    lines = [
        f"snapshot={plan['snapshot']}",
        f"revision={plan['revision']}",
        f"mod_version={plan['mod_version']}",
        f"split_ngram_parts={plan['split_ngram_parts']}",
        f"table_count={plan['table_count']}",
        f"table_bytes={plan['table_bytes']}",
    ]
    lines.extend(
        f"table_file={item['name']} {item['size']}" for item in plan["table_files"]
    )
    return "\n".join(lines)


def stamp_payload(plan: dict) -> dict:
    return {
        "stamp_version": STAMP_VERSION,
        "mod_version": plan["mod_version"],
        "snapshot": plan["snapshot"],
        "model_revision": plan["revision"],
        "split_ngram_parts": plan["split_ngram_parts"],
        "table_files": [
            {"name": item["name"], "size": item["size"]}
            for item in plan["table_files"]
        ],
        "table_bytes": plan["table_bytes"],
    }


def stamp_matches(stamp_path: str, wanted: dict) -> bool:
    try:
        existing = json.loads(Path(stamp_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return existing == wanted


def required_free_bytes(table_bytes: int) -> int:
    headroom = (table_bytes * FREE_HEADROOM_PERCENT + 99) // 100
    return table_bytes + headroom


def check_free_space(path: str, table_bytes: int) -> None:
    required = required_free_bytes(table_bytes)
    try:
        free = shutil.disk_usage(path).free
    except OSError as exc:
        raise StageError(f"cannot determine free space at {path}: {exc}") from None
    if free < required:
        raise StageError(
            f"insufficient free space at {path}: {free} bytes available, need "
            f"{required} bytes (table {table_bytes} + {FREE_HEADROOM_PERCENT}% headroom)"
        )


def validate_out_location(out_dir: str) -> str:
    out = os.path.abspath(out_dir)
    if os.path.basename(out) != TREE_NAME:
        raise StageError(f"output tree must be named {TREE_NAME}: {out}")
    if out == os.path.sep or out.count(os.path.sep) < 2:
        raise StageError(f"refusing unsafe output tree path: {out}")
    if os.path.islink(out):
        raise StageError(f"refusing output tree that is a symlink: {out}")
    parent = os.path.dirname(out)
    if not os.path.isdir(parent):
        raise StageError(f"output parent directory is missing: {parent}")
    if os.path.exists(out) and not os.path.isdir(out):
        raise StageError(f"output tree exists and is not a directory: {out}")
    return out


def check_inside(root: str, path: str) -> None:
    root_abs = os.path.abspath(root)
    if os.path.commonpath([root_abs, os.path.abspath(path)]) != root_abs:
        raise StageError(f"refusing path outside {root_abs}: {path}")


def snapshot_entries(snapshot: str):
    """Yield (relative POSIX name, "dir"|"file", snapshot path), sorted."""
    root = Path(snapshot)

    def walk(directory: Path, prefix: str):
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        for entry in entries:
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            if entry.is_dir(follow_symlinks=False):
                yield rel, "dir", entry.path
                yield from walk(Path(entry.path), rel)
            elif entry.is_symlink() or entry.is_file(follow_symlinks=False):
                yield rel, "file", entry.path
            else:
                raise StageError(f"unsupported entry type in snapshot: {rel}")

    yield from walk(root, "")


def copy_shard(source: str, destination: str, expected_size: int) -> int:
    partial = destination + ".partial"
    try:
        if os.path.lexists(partial):
            if os.path.isdir(partial) and not os.path.islink(partial):
                raise StageError(f"partial path is a directory: {partial}")
            os.unlink(partial)
        source_size = os.stat(source).st_size
        if source_size != expected_size:
            raise StageError(
                f"source size changed for {source}: {source_size} != {expected_size}"
            )
        shutil.copyfile(source, partial)
        copied = os.stat(partial).st_size
        if copied != expected_size:
            raise StageError(
                f"size mismatch copying {source}: wrote {copied} bytes, expected {expected_size}"
            )
        os.chmod(partial, 0o644)
        os.replace(partial, destination)
        return copied
    except Exception:
        try:
            if os.path.lexists(partial):
                os.unlink(partial)
        except OSError:
            pass
        raise


def tree_entry_names(root: str) -> set[str]:
    names: set[str] = set()

    def walk(directory: str, prefix: str) -> None:
        for entry in sorted(os.scandir(directory), key=lambda item: item.name):
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            names.add(rel)
            if entry.is_dir(follow_symlinks=False):
                walk(entry.path, rel)

    walk(root, "")
    return names


def verify_tree(plan: dict, out_dir: str) -> None:
    out = validate_out_location(out_dir)
    if not os.path.isdir(out):
        raise StageError(f"output tree is missing: {out}")
    table_sizes = {item["name"]: item["size"] for item in plan["table_files"]}
    expected: set[str] = set()
    for rel, kind, source in snapshot_entries(plan["snapshot"]):
        name = safe_relative_name(rel)
        expected.add(name)
        destination = os.path.join(out, *name.split("/"))
        check_inside(out, destination)
        if kind == "dir":
            if os.path.islink(destination) or not os.path.isdir(destination):
                raise StageError(f"expected directory in tree: {destination}")
            continue
        if name in table_sizes:
            if os.path.islink(destination) or not os.path.isfile(destination):
                raise StageError(f"expected real table shard in tree: {destination}")
            actual = os.stat(destination).st_size
            if actual != table_sizes[name]:
                raise StageError(
                    f"table shard size mismatch in tree: {destination} is {actual} bytes, "
                    f"expected {table_sizes[name]}"
                )
            continue
        if not os.path.islink(destination):
            raise StageError(f"expected symlink in tree: {destination}")
        if os.readlink(destination) != os.path.abspath(source):
            raise StageError(f"symlink target drifted in tree: {destination}")
        if not os.path.exists(destination):
            raise StageError(f"symlink target is missing in tree: {destination}")
    try:
        found = tree_entry_names(out)
    except OSError as exc:
        raise StageError(f"cannot scan output tree {out}: {exc}") from None
    extra = sorted(found - expected)
    missing = sorted(expected - found)
    if extra or missing:
        raise StageError(
            f"output tree entry mismatch: {len(extra)} extra, {len(missing)} missing "
            f"(e.g. {extra[0] if extra else missing[0]})"
        )


def write_stamp(stamp_path: str, payload: dict) -> None:
    partial = stamp_path + ".partial"
    data = json.dumps(payload, sort_keys=True, indent=2) + "\n"
    try:
        with open(partial, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(partial, 0o644)
        os.replace(partial, stamp_path)
    except Exception:
        try:
            if os.path.lexists(partial):
                os.unlink(partial)
        except OSError:
            pass
        raise


def build(
    snapshot: str,
    revision: str,
    mod_version: str,
    out_dir: str,
    stamp_dir: str,
) -> dict:
    plan = make_plan(snapshot, revision, mod_version)
    out = validate_out_location(out_dir)
    stamp_root = os.path.abspath(stamp_dir)
    if os.path.islink(stamp_root):
        raise StageError(f"refusing symlink stamp directory: {stamp_root}")
    try:
        os.makedirs(stamp_root, exist_ok=True)
    except OSError as exc:
        raise StageError(f"cannot create stamp directory {stamp_root}: {exc}") from None
    if not os.path.isdir(stamp_root):
        raise StageError(f"stamp directory is not a directory: {stamp_root}")
    stamp_path = os.path.join(stamp_root, STAMP_NAME)
    if os.path.islink(stamp_path) or os.path.isdir(stamp_path):
        raise StageError(f"stamp path is not a regular file: {stamp_path}")
    wanted = stamp_payload(plan)
    table_sizes = {item["name"]: item["size"] for item in plan["table_files"]}

    if stamp_matches(stamp_path, wanted):
        if os.path.isdir(out):
            verify_tree(plan, out)
            log(
                f"reused {len(table_sizes)} table shards ({plan['table_bytes']} bytes); "
                f"stamp matches snapshot {plan['snapshot']}"
            )
            return plan
        log(f"tree missing under matching stamp; rebuilding dedicated tree {out}")

    if os.path.exists(out):
        log(f"rebuilding dedicated tree {out} (stamp changed or absent)")
        shutil.rmtree(out)
    else:
        log(f"building dedicated tree {out}")
    if os.path.lexists(stamp_path):
        os.unlink(stamp_path)
    os.mkdir(out, 0o755)
    check_free_space(os.path.dirname(out), plan["table_bytes"])

    seen_table: set[str] = set()
    copied_count = 0
    copied_bytes = 0
    for rel, kind, source in snapshot_entries(plan["snapshot"]):
        name = safe_relative_name(rel)
        destination = os.path.join(out, *name.split("/"))
        check_inside(out, destination)
        if kind == "dir":
            os.makedirs(destination, exist_ok=True)
            if os.path.islink(destination) or not os.path.isdir(destination):
                raise StageError(f"cannot create tree directory: {destination}")
            continue
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        if name in table_sizes:
            copied_bytes += copy_shard(source, destination, table_sizes[name])
            copied_count += 1
            seen_table.add(name)
        else:
            if os.path.lexists(destination):
                raise StageError(f"refusing to overwrite existing path: {destination}")
            os.symlink(os.path.abspath(source), destination)

    missing = sorted(set(table_sizes) - seen_table)
    if missing:
        raise StageError(
            f"table shard(s) not found in snapshot walk: {', '.join(missing[:3])}"
        )
    verify_tree(plan, out)
    write_stamp(stamp_path, wanted)
    log(f"copied {copied_count} table shards ({copied_bytes} bytes) into {out}")
    log(f"tree ready at {out}")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("plan", "build"))
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--mod-version", required=True)
    parser.add_argument("--out", default=f"/cache/runtime/{TREE_NAME}")
    parser.add_argument("--stamp-dir", default="/cache/runtime/.qwen38-ple-stamps")
    args = parser.parse_args(argv)
    try:
        if args.mode == "plan":
            plan = make_plan(args.snapshot, args.revision, args.mod_version)
            print(format_plan(plan))
        else:
            build(
                args.snapshot,
                args.revision,
                args.mod_version,
                args.out,
                args.stamp_dir,
            )
    except (StageError, OSError) as exc:
        print(f"[build_tree] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

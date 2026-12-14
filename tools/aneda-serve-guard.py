#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only guard for the Aneda TP=4 serve: sample, verdict, dump, postmortem.

Promoted from the operator's scratch observer (`poller.py`, deleted after one
window's parity) with the two things it lacked: a live dump of a wedged engine
and a host-side postmortem bundle with a manifest, pulled before any restart.

Every 30 s, per node: the aneda container's state and recipe label, the
endpoint's code and latency, and the newest rank log generation's size and last
line. The verdict is one of:

* ``progress``      the log grew (a long prefill is progress, whatever the GPU says)
* ``quiet``         flat for under ``--flat-s``: normal decode gaps
* ``stalled``       flat for ``--flat-s`` AND the endpoint is dead
* ``engine-wedged`` flat for ``--flat-s`` AND the endpoint answers
* ``fatal``         a new fatal record in a rank log
* ``absent``        no aneda container on any node (a gap window, or nothing to judge)

It never mutates the fleet: samples are ssh reads, the dump runs the tracked
``stallprobe.py --dump`` on the node, and the bundle is pulled over ssh into a
host directory outside every mount. Only the observed containers' host binds
are read (the node-local ext4 runtime cache and the model pool); nothing is
ever written under the model cache.

Usage:
    tools/aneda-serve-guard.py --host red@rank-0 --host red@rank-1 \
        --host red@rank-2 --host red@rank-3 --api http://rank-0:8000/v1/models

Run: ``python3 -B tools/aneda-serve-guard.py --help``.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
STALLPROBE = REPO_ROOT / "recipes" / "ds4" / "mods" / "aneda-launcher" / "stallprobe.py"

INTERVAL_S = 30.0
DEFAULT_FLAT_S = 20.0
SSH_TIMEOUT_S = 40.0
PULL_TIMEOUT_S = 180.0
HOST_RETENTION_DAYS = 30.0
HOST_RETENTION_EVENTS = 50
#: A bundle is complete only when every node contributed these.
REQUIRED_PER_NODE = ("logs/rank.", "inspect.json")

#: The same fatal shapes the operator's capture matched; a new one triggers the pull.
FATAL_RE = re.compile(
    r"level=fatal|watchdog\.abort|serve process exited \(rc [1-9]"
)

# The node-side sampler. Read-only: docker ps/inspect, the log files under the
# runtime cache, free. Rank logs are read from the host bind, not `docker exec`,
# so a dead container still yields its fatal line.
SAMPLE_SH = r"""#!/bin/bash
echo '@@PS'
docker ps -a --format '{{.Names}}|{{.Status}}|{{.Image}}|{{.Label "sparkrun.recipe"}}' 2>/dev/null \
  | grep -Ei 'aneda|sparkrun' | head -8
echo '@@INS'
cs=$(docker ps -a --format '{{.Names}}|{{.Label "sparkrun.recipe"}}' 2>/dev/null | grep -i aneda | cut -d'|' -f1)
for c in $cs; do
  docker inspect -f '{{.Name}}|{{.State.Status}}|{{.State.StartedAt}}|{{.State.ExitCode}}|{{.RestartCount}}|{{.State.OOMKilled}}|{{.Config.Image}}' "$c" 2>/dev/null
done
echo '@@RT'
for c in $cs; do
  docker inspect -f '{{range .Mounts}}{{if eq .Destination "/cache/runtime"}}{{.Source}}{{end}}{{end}}' "$c" 2>/dev/null
done | head -1
echo '@@LOG'
for c in $cs; do
  echo "##$c"
  rt=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/cache/runtime"}}{{.Source}}{{end}}{{end}}' "$c" 2>/dev/null)
  rt="$rt/aneda"
  L=$(ls -t "$rt"/logs/rank.* 2>/dev/null | head -1)
  echo "FILE=$L"
  if [ -n "$L" ]; then
    echo "BYTES=$(wc -c < "$L")"
    echo "MTIME=$(stat -c %Y "$L")"
    echo "#TAIL"
    tail -c 300000 "$L" | grep -v '^$' | tail -3
    echo "#FATAL"
    tail -c 400000 "$L" | grep -E 'level=fatal|watchdog\.abort|serve process exited \(rc [1-9]' | tail -2
  fi
done
echo '@@FREE'
free -g | sed -n '1,2p'
echo '@@END'
"""

MARKERS = frozenset(
    {"@@PS", "@@INS", "@@RT", "@@LOG", "@@FREE", "@@END", "@@TAIL", "@@FATAL", "@@LAUNCH"}
)


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(cmd: list[str], timeout: float, stdin_text: str | None = None):
    try:
        done = subprocess.run(
            cmd, input=stdin_text, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
        return done.returncode, done.stdout or "", done.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", f"{type(exc).__name__}: {exc}"


def ssh(host: str, script: str, timeout: float = SSH_TIMEOUT_S):
    """Run a script on the node over stdin; no `-n` (the script travels on stdin)."""
    return _run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, "bash -s"],
        timeout,
        stdin_text=script,
    )


def parse_sections(raw: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    key, buf = None, []
    for line in raw.splitlines():
        if line in MARKERS:
            if key:
                out[key] = buf
            key, buf = line.strip("@").lower(), []
        else:
            buf.append(line)
    if key:
        out[key] = buf
    return out


def sample_node(host: str) -> dict:
    """One node's container, runtime dir and newest rank log; read-only."""
    rc, raw, err = ssh(host, SAMPLE_SH)
    node = {
        "host": host, "ssh_rc": rc, "containers": [], "aneda": None,
        "runtime": "", "log": {}, "free": "", "error": err.strip()[:200],
    }
    if rc != 0:
        return node
    sec = parse_sections(raw)
    for line in sec.get("ps", []):
        parts = line.split("|")
        if len(parts) >= 4:
            node["containers"].append(
                {"name": parts[0], "status": parts[1], "image": parts[2], "recipe": parts[3]}
            )
    for line in sec.get("ins", []):
        parts = line.split("|")
        if len(parts) >= 7:
            node["aneda"] = {
                "name": parts[0].lstrip("/"), "status": parts[1], "started": parts[2],
                "exit_code": int(parts[3] or 0), "restarts": int(parts[4] or 0),
                "oom_killed": parts[5].strip().lower() == "true", "image": parts[6],
            }
    node["runtime"] = next((ln.strip() for ln in sec.get("rt", []) if ln.strip()), "")
    log: dict = {"file": None, "bytes": None, "mtime": None, "tail": [], "fatal": []}
    mode = None
    for line in sec.get("log", []):
        if line.startswith("##"):
            log["container"] = line[2:]
        elif line.startswith("FILE="):
            log["file"] = line[5:] or None
        elif line.startswith("BYTES="):
            try:
                log["bytes"] = int(line[6:])
            except ValueError:
                pass
        elif line.startswith("MTIME="):
            try:
                log["mtime"] = float(line[6:])
            except ValueError:
                pass
        elif line.startswith("#TAIL"):
            mode = "tail"
        elif line.startswith("#FATAL"):
            mode = "fatal"
        elif line.strip():
            if mode == "tail":
                log["tail"].append(line)
            elif mode == "fatal":
                log["fatal"].append(line)
    node["log"] = log
    node["free"] = " | ".join(sec.get("free", []))
    return node


def endpoint(url: str) -> dict:
    rc, out, _ = _run(
        ["curl", "-s", "-m", "5", "-o", "/dev/null", "-w", "%{http_code} %{time_total}", url],
        8.0,
    )
    parts = out.split()
    try:
        return {"code": int(parts[0]), "time": float(parts[1])}
    except (IndexError, ValueError):
        return {"code": None, "time": None}


def verdict(growth: bool, flat_s: float, flat_limit: float, port: int | None,
            fatal: bool, absent: bool) -> str:
    """One word for one sample; fatal and absence outrank the flat-log judgement."""
    if fatal:
        return "fatal"
    if absent:
        return "absent"
    if growth:
        return "progress"
    if flat_s < flat_limit:
        return "quiet"
    if port == 200:
        return "engine-wedged"
    return "stalled"


def fatal_signatures(node: dict, prev: dict[str, str]) -> list[dict]:
    """Fatal records this node has not reported yet; a restart re-arms the same line."""
    fresh = []
    aneda = node.get("aneda") or {}
    log = node.get("log") or {}
    for line in log.get("fatal") or []:
        if not FATAL_RE.search(line):
            continue
        sig = "|".join(
            [node["host"], str(log.get("file")), str(aneda.get("started")), line.strip()[:300]]
        )
        if sig not in prev:
            prev[sig] = now_iso()
            fresh.append({"host": node["host"], "file": log.get("file"), "line": line.strip()})
    return fresh


# ---------------------------------------------------------------------------
# Bundle: pull, manifest, verify, retention
# ---------------------------------------------------------------------------


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def build_manifest(root: Path) -> dict:
    """``manifest.json``'s body: sha256 and bytes for every file under ``root``."""
    files = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            rel = str(path.relative_to(root))
            files[rel] = {"sha256": sha256_bytes(path.read_bytes()), "bytes": path.stat().st_size}
    return {"built_at": now_iso(), "files": files}


def write_manifest(root: Path) -> dict:
    manifest = build_manifest(root)
    (Path(root) / "manifest.json").write_text(
        json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def verify_manifest(root: Path) -> list[str]:
    """Every problem with a bundle: a missing manifest, a missing file, a changed hash."""
    manifest_path = Path(root) / "manifest.json"
    if not manifest_path.is_file():
        return [f"{root}: no manifest.json"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{manifest_path}: unreadable ({exc})"]
    files = manifest.get("files") or {}
    if not files:
        return [f"{manifest_path}: no files listed"]
    problems = []
    for rel, meta in files.items():
        path = Path(root) / rel
        if not path.is_file():
            problems.append(f"{rel}: missing")
        elif sha256_bytes(path.read_bytes()) != meta.get("sha256"):
            problems.append(f"{rel}: sha256 mismatch")
    return problems


def bundle_complete(root: Path) -> tuple[bool, list[str]]:
    """A bundle is evidence only with a rank log and an inspect per node, and a clean manifest."""
    root = Path(root)
    missing = [f"{Path(p).name}: missing" for p in verify_manifest(root)]
    ranks = [p for p in root.rglob("logs/rank.*") if p.is_file() and p.stat().st_size]
    inspects = [p for p in root.rglob("inspect.json") if p.is_file() and p.stat().st_size]
    if not ranks:
        missing.append("no non-empty rank log")
    if not inspects:
        missing.append("no inspect.json")
    return (not missing), missing


def _extract_members(payload: bytes, dest: Path) -> int:
    """Extract a tar.gz stream safely (regular files only, no traversal)."""
    count = 0
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                continue
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            target.write_bytes(src.read())
            count += 1
    return count


def pull_tree(host: str, remote_dir: str, dest: Path) -> int:
    rc, out, err = ssh(host, f"tar -C {json.dumps(remote_dir)} -czf - .", timeout=PULL_TIMEOUT_S)
    if rc != 0 and not out:
        (dest / "pull-error.txt").write_text(f"rc={rc} {err[:300]}\n", encoding="utf-8")
        return 0
    dest.mkdir(parents=True, exist_ok=True)
    try:
        return _extract_members(out.encode("utf-8", "surrogateescape"), dest)
    except (tarfile.TarError, OSError) as exc:
        (dest / "pull-error.txt").write_text(f"extract failed: {exc}\n", encoding="utf-8")
        return 0


def _secret_keys(env: list[str]) -> list[str]:
    return [e for e in env if not re.search(r"(?i)key|token|secret|passw", e.split("=", 1)[0])]


def capture(hosts: list[str], nodes: dict[str, dict], base: Path, ts: str) -> tuple[Path, list[str]]:
    """Pull every node's evidence into one bundle, before anything restarts.

    The node's own staged postmortem (written by the launcher's fatal path) comes
    first, then the live log generations, the container's non-secret inspect
    JSON, and any stall dump. Never `docker logs` of a stopped container: it
    needs the container to exist.
    """
    cluster = "unknown"
    staged: dict[str, str] = {}
    for host, node in nodes.items():
        rt = node.get("runtime") or ""
        if not rt:
            continue
        rc, out, _ = ssh(host, f"ls -dt {json.dumps(rt)}/postmortem/*/*/ 2>/dev/null | head -1")
        newest = out.strip().splitlines()[0] if rc == 0 and out.strip() else ""
        if newest:
            staged[host] = newest.rstrip("/")
            cluster = Path(staged[host]).parent.name
    root = base / "postmortem" / cluster / ts.replace(":", "")
    root.mkdir(parents=True, exist_ok=True)
    for host in hosts:
        name = host.split("@")[-1].replace(".", "-")
        dest = root / name
        node = nodes.get(host) or {}
        rt = node.get("runtime") or ""
        if staged.get(host):
            pull_tree(host, staged[host], dest / "staged")
        if rt:
            pull_tree(host, rt + "/logs", dest / "logs")
            rc, out, _ = ssh(
                host, f"ls -dt {json.dumps(rt)}/stalls/*/ 2>/dev/null | head -1"
            )
            newest = out.strip().splitlines()[0] if rc == 0 and out.strip() else ""
            if newest:
                pull_tree(host, newest.rstrip("/"), dest / "stalls")
        aneda = node.get("aneda") or {}
        if aneda.get("name"):
            # Mounts, state and the non-secret environment only: never docker logs
            # of a stopped container (it needs the container to exist).
            script = (
                "python3 - <<'PY'\n"
                "import json, re, subprocess\n"
                f"out = subprocess.run(['docker','inspect',{json.dumps(aneda['name'])}],"
                " capture_output=True, text=True).stdout\n"
                "try:\n"
                "    data = json.loads(out)[0]\n"
                "except (ValueError, IndexError):\n"
                "    print(json.dumps({'inspect_error': out[:500]}))\n"
                "else:\n"
                "    cfg = data.get('Config') or {}\n"
                "    env = cfg.get('Env') or []\n"
                "    cfg['Env'] = [e for e in env"
                " if not re.search(r'(?i)key|token|secret|passw', e.split('=', 1)[0])]\n"
                "    data['Config'] = cfg\n"
                "    print(json.dumps(data, indent=1))\n"
                "PY\n"
            )
            rc, out, err = ssh(host, script)
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "inspect.json").write_text(
                out if rc == 0 and out.strip() else f"inspect failed rc={rc}: {err[:300]}\n",
                encoding="utf-8",
            )
    (root / "samples-context.json").write_text(
        json.dumps({"ts": ts, "captured_at": now_iso(), "nodes": nodes}, indent=1) + "\n",
        encoding="utf-8",
    )
    write_manifest(root)
    ok, problems = bundle_complete(root)
    if not ok:
        (root / "INCOMPLETE.txt").write_text("\n".join(problems) + "\n", encoding="utf-8")
    return root, problems


def prune_bundles(base: Path, now: float) -> None:
    """30 days / 50 events on the host; the node keeps its newest 8 itself."""
    root = base / "postmortem"
    if not root.is_dir():
        return
    events = sorted(
        (p for p in root.glob("*/*") if p.is_dir()),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    for index, path in enumerate(events):
        age_days = (now - path.stat().st_mtime) / 86400.0
        if index >= HOST_RETENTION_EVENTS or age_days > HOST_RETENTION_DAYS:
            _rm_tree(path)


def _rm_tree(path: Path) -> None:
    for child in sorted(path.rglob("*"), reverse=True):
        try:
            child.unlink() if child.is_file() else child.rmdir()
        except OSError:
            pass
    try:
        path.rmdir()
    except OSError:
        pass


def run_dump(host: str, node: dict) -> str:
    """Ship the tracked probe and dump on the node; returns the directory or ``""``."""
    rt = node.get("runtime") or ""
    if not rt:
        return ""
    aneda = node.get("aneda") or {}
    probe = base64.b64encode(STALLPROBE.read_bytes()).decode("ascii")
    script = (
        "d=$(mktemp -d) || exit 1\n"
        f"base64 -d > \"$d/stallprobe.py\" <<'B64'\n{probe}\nB64\n"
        f"python3 \"$d/stallprobe.py\" --dump --root {json.dumps(rt)} "
        f"--container {json.dumps(str(aneda.get('name') or ''))}\n"
        "rm -rf \"$d\"\n"
    )
    rc, out, err = ssh(host, script, timeout=PULL_TIMEOUT_S)
    if rc != 0:
        return ""
    for line in out.splitlines():
        if line.startswith("dump: dir="):
            return line.split("dir=", 1)[1].split(" ", 1)[0]
    return ""


# ---------------------------------------------------------------------------
# Loop
# ---------------------------------------------------------------------------


def sample_once(args, state: dict, base: Path) -> dict:
    ep = endpoint(args.api)
    nodes = {host: sample_node(host) for host in args.host}
    prev_fatal = state.setdefault("fatal_seen", {})
    prev_sizes = state.setdefault("sizes", {})
    prev_growth = state.setdefault("last_growth", {})
    prev_flat_fired = state.setdefault("flat_fired", {})
    stamp = time.time()
    growth = False
    absent = not any(node.get("aneda") for node in nodes.values())
    fatals: list[dict] = []
    dumps: dict[str, str] = {}
    for host, node in nodes.items():
        log = node.get("log") or {}
        aneda = node.get("aneda") or {}
        key = f"{host}|{aneda.get('name', '')}|{log.get('file') or ''}"
        size = log.get("bytes")
        if size is not None:
            before = prev_sizes.get(key)
            # Any change counts as new bytes: a rotation shrinks the file only
            # because a boot's worth of lines was just written into it.
            if before is None or size != before:
                growth = True
                prev_growth[key] = stamp
            prev_sizes[key] = size
        fatals.extend(fatal_signatures(node, prev_fatal))
    flat_s = 0.0
    for host, node in nodes.items():
        log = node.get("log") or {}
        aneda = node.get("aneda") or {}
        key = f"{host}|{aneda.get('name', '')}|{log.get('file') or ''}"
        at = prev_growth.get(key)
        if at is not None and (node.get("aneda") or {}).get("status"):
            flat_s = max(flat_s, stamp - at)
    word = verdict(growth, flat_s, args.flat_s, ep.get("code"), bool(fatals), absent)
    if word in {"stalled", "engine-wedged"}:
        for host, node in nodes.items():
            if not node.get("aneda"):
                continue
            key = f"{host}|{word}"
            last = prev_flat_fired.get(key, 0.0)
            if stamp - last < args.flat_s:
                continue
            prev_flat_fired[key] = stamp
            dumps[host] = run_dump(host, node)
    bundle = ""
    if fatals:
        root, problems = capture(args.host, nodes, base, now_iso())
        ok, _ = bundle_complete(root)
        bundle = str(root)
        print(
            f"bundle: path={root} state={'complete' if ok else 'partial'}"
            + (f" problems={' ; '.join(problems)}" if problems else ""),
            flush=True,
        )
    record = {
        "ts": now_iso(), "epoch": stamp, "verdict": word, "flat_s": round(flat_s, 1),
        "endpoint": ep, "nodes": nodes, "new_fatal": fatals, "dumps": dumps, "bundle": bundle,
    }
    print(
        f"guard: ts={record['ts']} verdict={word} endpoint={ep['code']} flat_s={record['flat_s']}"
        f" fatal={len(fatals)} dumps={len(dumps)} bundle={bundle or '-'}",
        flush=True,
    )
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", action="append", default=[],
                        help="ssh target per rank (repeat; rank 0 first)")
    parser.add_argument("--api", default="",
                        help="rank 0's /v1/models URL (default: derived from the first host)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--base", type=Path,
                        default=REPO_ROOT / ".scratch" / "aneda-serve-guard")
    parser.add_argument("--interval", type=float, default=INTERVAL_S)
    parser.add_argument("--flat-s", type=float, default=DEFAULT_FLAT_S,
                        help="flat-log seconds before stalled/engine-wedged (and one dump)")
    parser.add_argument("--once", action="store_true", help="take one sample and exit")
    args = parser.parse_args(argv)
    if not args.host:
        parser.error("at least one --host is required (repeat for every rank, rank 0 first)")
    if not args.api:
        args.api = f"http://{args.host[0].split('@')[-1]}:{args.port}/v1/models"
    base = Path(args.base)
    base.mkdir(parents=True, exist_ok=True)
    samples = base / "samples.jsonl"
    state: dict = {}
    while True:
        try:
            record = sample_once(args, state, base)
            with samples.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
            prune_bundles(base, time.time())
        except KeyboardInterrupt:
            return 0
        except Exception as exc:  # never leave the observation window blind
            with (base / "guard-errors.log").open("a", encoding="utf-8") as fh:
                fh.write(f"{now_iso()} {exc!r}\n")
        if args.once:
            return 0
        time.sleep(max(args.interval, 1.0))


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""engram-cache-profile.py -- deterministic Engram row-cache profile.

Why this exists
---------------
The t28/t40 Flare Engram sweeps reused llama-benchy's self-repeating ladder and
depth-8192 prompt, so the working set was tiny and warm hit rate sat near 99.5%
whatever the cache size.  A real DeepSeek serve on a 2 GiB cache saw about 85%
under diverse traffic, so cache size needs a workload whose unique token spans
exceed the row cache.

Dataset
-------
`allenai/c4`, `en.noblocklist` train shard `c4-train.00000-of-01024.json.gz`
(ODC-BY), pinned by revision + file sha256 in
`recipes/ds4/engram-cache-prompts-manifest.json`.  Natural web text is streamed
in JSONL row order, concatenated across document boundaries into fixed-size
character chunks, deduplicated by sha256, and a fixed subset is selected and
ordered by `sha256("<seed>:<prompt_sha256>")`.  Every prompt is therefore a
distinct natural token span; the manifest records the source row range and
prompt hash for each span so the list rebuilds offline from the pinned shard.

Protocol
--------
One fresh boot per leg.  Before any other traffic, post each prompt once, in
manifest order, in consecutive batches of 16 concurrent
`/v1/chat/completions` requests (`max_tokens: 4`, `temperature: 0`), so prefill
and Engram row gathers dominate.  Scrape rank-0 Flare Prometheus counters
(`flare_engram_*`) on 127.0.0.1:18000 before and after (over ssh when needed).
The same prompts, order, params, hosts, recipe and flags hold across legs; only
`-o embedding_table_cache_size=<size>` changes, so deltas compare cache sizes.

Usage
-----
    python3 -B tools/engram-cache-profile.py prepare \\
        --dataset /path/c4-train.00000-of-01024.json.gz \\
        --manifest recipes/ds4/engram-cache-prompts-manifest.json \\
        --cache /path/prompts.jsonl.gz
    python3 -B tools/engram-cache-profile.py verify \\
        --dataset /path/c4-train.00000-of-01024.json.gz \\
        --manifest recipes/ds4/engram-cache-prompts-manifest.json \\
        --cache /path/prompts.jsonl.gz
    python3 -B tools/engram-cache-profile.py run \\
        --base-url http://<api-host>:8000 \\
        --model deepseek-ai/DeepSeek-V4.1-Flash-1214 \\
        --manifest recipes/ds4/engram-cache-prompts-manifest.json \\
        --prompts-cache /path/prompts.jsonl.gz \\
        --metrics-host <api-host> --metrics-port 18000 \\
        --out <receipt>/engram-cache-profile.json --leg cache1g --cache-size 1GiB
    python3 -B tools/engram-cache-profile.py compare <result.json>...

`run` also accepts `--metrics-url http://...` (direct GET, no ssh), `--limit N`
for a smoke subset (the result records the subset's prompt checksum), and
`--concurrency/--max-tokens/--settle-s` for the profile knobs.  Stdlib only.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_DATASET = {
    "id": "allenai/c4",
    "config": "en.noblocklist",
    "split": "train",
    "file": "en.noblocklist/c4-train.00000-of-01024.json.gz",
    "revision": "1588ec454efa1a09f29cd18ddd04fe05fc8653a2",
    "url": "https://huggingface.co/datasets/allenai/c4/resolve/"
           "1588ec454efa1a09f29cd18ddd04fe05fc8653a2/"
           "en.noblocklist/c4-train.00000-of-01024.json.gz",
    "size_bytes": 396_728_190,
    "sha256": "06fcf4d9bf6ae45fac94245952f000c924d2a0b5cc8841c916b3ee949333410d",
    "license": "ODC-BY",
}
DEFAULT_CHUNK_CHARS = 65536
DEFAULT_PROMPT_COUNT = 2048
DEFAULT_SEED = 1214
DEFAULT_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1214"
DEFAULT_CONCURRENCY = 16
DEFAULT_MAX_TOKENS = 4
DEFAULT_METRICS_PORT = 18000
DEFAULT_SETTLE_S = 5.0


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path, limit: int | None = None) -> str:
    h = hashlib.sha256()
    remaining = limit
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            if remaining is not None:
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                remaining -= len(chunk)
            h.update(chunk)
            if remaining == 0:
                break
    return h.hexdigest()


def parse_prom(text: str) -> dict[str, float]:
    """Prometheus text -> sample key -> float value (labels kept in the key)."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            sample, val = line.rsplit(None, 1)
            out[sample] = float(val)
        except (ValueError, IndexError):
            continue
    return out


def _is_counter(key: str) -> bool:
    return key.split("{", 1)[0].endswith("_total")


def engram_samples(samples: dict[str, float]) -> dict[str, float]:
    return {k: v for k, v in samples.items() if k.startswith("flare_engram_")}


def summarize_metrics(before: dict[str, float], after: dict[str, float],
                      elapsed_s: float, prompt_tokens: int) -> tuple[dict, dict]:
    """Return (deltas, summary) from rank-0 Flare Prometheus samples."""
    deltas: dict[str, float] = {}
    for key, val in after.items():
        if not key.startswith("flare_engram_"):
            continue
        if _is_counter(key):
            deltas[key] = val - before.get(key, 0.0)
    h = deltas.get("flare_engram_row_cache_hits_total", 0.0)
    m = deltas.get("flare_engram_row_cache_misses_total", 0.0)
    ev = deltas.get("flare_engram_row_cache_evictions_total", 0.0)
    reads = deltas.get("flare_engram_disk_reads_total", 0.0)
    nbytes = deltas.get("flare_engram_disk_bytes_total", 0.0)
    wait_ns = deltas.get("flare_engram_disk_wait_nanoseconds_total", 0.0)
    gather_ns = deltas.get("flare_engram_gather_nanoseconds_total", 0.0)
    elapsed = elapsed_s if elapsed_s > 0 else 0.0
    lookups = h + m
    summary = {
        "hits": h,
        "misses": m,
        "lookups": lookups,
        "hit_rate": (h / lookups) if lookups else None,
        "evictions": ev,
        "disk_reads": reads,
        "disk_bytes": nbytes,
        "disk_gib": nbytes / (1024 ** 3),
        "disk_wait_s": wait_ns / 1e9,
        "gather_s": gather_ns / 1e9,
        "disk_iops": (reads / elapsed) if elapsed else None,
        "disk_mib_per_s": (nbytes / elapsed / (1024 ** 2)) if elapsed else None,
        "disk_wait_share": ((wait_ns / 1e9) / elapsed) if elapsed else None,
        "row_cache_capacity_rows_after": after.get("flare_engram_row_cache_capacity_rows"),
        "row_cache_resident_rows_after": after.get("flare_engram_row_cache_resident_rows"),
        "row_cache_bytes_after": after.get("flare_engram_row_cache_bytes"),
        "resident_scale_bytes_after": after.get("flare_engram_resident_scale_bytes"),
    }
    if prompt_tokens:
        summary["rows_per_prompt_token"] = lookups / prompt_tokens
        summary["misses_per_prompt_token"] = m / prompt_tokens
        summary["hits_per_prompt_token"] = h / prompt_tokens
    if reads:
        summary["bytes_per_disk_read"] = nbytes / reads
        summary["misses_per_disk_read"] = m / reads
    return deltas, summary


def iter_docs(path: Path):
    """Yield (1-based JSONL line number, text) for every parseable document row."""
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
        for row_no, line in enumerate(fh, 1):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            text = obj.get("text") if isinstance(obj, dict) else None
            if typeof_text_ok(text):
                yield row_no, text


def typeof_text_ok(text) -> bool:
    return isinstance(text, str) and bool(text.strip())


def _split_long_text(text: str, chunk_chars: int) -> list[str]:
    parts: list[str] = []
    start = 0
    n = len(text)
    while n - start > chunk_chars:
        limit = start + chunk_chars
        cut = text.rfind("\n", start, limit)
        if cut <= start + chunk_chars // 2:
            cut = text.rfind(" ", start, limit)
        if cut <= start + chunk_chars // 2:
            cut = limit
        parts.append(text[start:cut])
        start = cut + 1
        while start < n and text[start] in "\r\n":
            start += 1
    if start < n:
        parts.append(text[start:])
    return [p for p in parts if p]


def iter_chunks(path: Path, chunk_chars: int):
    """Yield chunks in shard row order: natural text split at document boundaries."""
    parts: list[str] = []
    part_len = 0
    row_first = row_last = 0

    def flush():
        nonlocal parts, part_len, row_first, row_last
        if not parts:
            return None
        text = "".join(parts)
        chunk = {
            "text": text,
            "chars": len(text),
            "row_first": row_first,
            "row_last": row_last,
            "sha256": sha256_text(text),
        }
        parts = []
        part_len = 0
        row_first = row_last = 0
        return chunk

    for row_no, text in iter_docs(path):
        if len(text) > chunk_chars:
            done = flush()
            if done is not None:
                yield done
            pieces = _split_long_text(text, chunk_chars)
            for piece in pieces[:-1]:
                yield {
                    "text": piece,
                    "chars": len(piece),
                    "row_first": row_no,
                    "row_last": row_no,
                    "sha256": sha256_text(piece),
                }
            if pieces:
                rem = pieces[-1]
                parts = [rem]
                part_len = len(rem)
                row_first = row_last = row_no
            continue
        sep = 1 if parts else 0
        if parts and part_len + sep + len(text) > chunk_chars:
            done = flush()
            if done is not None:
                yield done
        if parts:
            parts.append("\n")
            part_len += 1
        parts.append(text)
        part_len += len(text)
        if not row_first:
            row_first = row_no
        row_last = row_no
    done = flush()
    if done is not None:
        yield done


def iter_unique_chunks(path: Path, chunk_chars: int):
    seen: set[str] = set()
    idx = 0
    for chunk in iter_chunks(path, chunk_chars):
        if chunk["sha256"] in seen:
            continue
        seen.add(chunk["sha256"])
        yield idx, chunk
        idx += 1


def selection_key(seed: int, prompt_sha: str) -> str:
    return hashlib.sha256(f"{seed}:{prompt_sha}".encode("utf-8")).hexdigest()


def candidate_list(path: Path, chunk_chars: int):
    out = []
    for idx, chunk in iter_unique_chunks(path, chunk_chars):
        out.append({
            "index": idx,
            "sha256": chunk["sha256"],
            "row_first": chunk["row_first"],
            "row_last": chunk["row_last"],
            "chars": chunk["chars"],
        })
    return out


def select_candidates(candidates: list[dict], prompt_count: int, seed: int):
    if prompt_count > len(candidates):
        raise ValueError(f"prompt_count {prompt_count} exceeds {len(candidates)} unique chunks")
    return sorted(candidates, key=lambda c: selection_key(seed, c["sha256"]))[:prompt_count]


def prompts_checksum(entries: list[dict]) -> str:
    h = hashlib.sha256()
    for i, entry in enumerate(entries):
        row_first, row_last = entry["rows"]
        h.update(
            f"{i}\t{entry['sha256']}\t{row_first}\t{row_last}\t{entry['chars']}\n"
            .encode("utf-8")
        )
    return h.hexdigest()


def _verify_dataset(path: Path, meta: dict) -> None:
    size = path.stat().st_size
    if meta.get("size_bytes") is not None and size != meta["size_bytes"]:
        raise ValueError(f"dataset size {size} != pinned {meta['size_bytes']}")
    digest = sha256_file(path)
    if meta.get("sha256") and digest != meta["sha256"]:
        raise ValueError(f"dataset sha256 {digest} != pinned {meta['sha256']}")


def prepare_dataset(dataset: Path, manifest_path: Path, cache_path: Path,
                    dataset_meta: dict | None = None,
                    chunk_chars: int = DEFAULT_CHUNK_CHARS,
                    prompt_count: int = DEFAULT_PROMPT_COUNT,
                    seed: int = DEFAULT_SEED,
                    verify_dataset: bool = True) -> dict:
    meta = dict(DEFAULT_DATASET if dataset_meta is None else dataset_meta)
    if verify_dataset:
        _verify_dataset(dataset, meta)
    candidates = candidate_list(dataset, chunk_chars)
    chosen = select_candidates(candidates, prompt_count, seed)
    order = {c["index"]: pos for pos, c in enumerate(chosen)}
    texts: list[str | None] = [None] * len(chosen)
    for idx, chunk in iter_unique_chunks(dataset, chunk_chars):
        pos = order.get(idx)
        if pos is not None:
            if chunk["sha256"] != chosen[pos]["sha256"]:
                raise RuntimeError("chunk hash changed between passes")
            texts[pos] = chunk["text"]
    if any(t is None for t in texts):
        raise RuntimeError("failed to recover every selected prompt")
    entries = []
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with open(cache_path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        for pos, cand in enumerate(chosen):
            text = texts[pos]  # type: ignore[arg-type]
            digest = sha256_text(text)
            if digest != cand["sha256"]:
                raise RuntimeError("selected prompt hash mismatch")
            entries.append({
                "sha256": digest,
                "rows": [cand["row_first"], cand["row_last"]],
                "chars": cand["chars"],
            })
            row = {"id": pos, "sha256": digest, "text": text}
            gz.write((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    manifest = {
        "schema": 1,
        "dataset": meta,
        "prompt_build": {
            "chunk_chars": chunk_chars,
            "prompt_count": prompt_count,
            "seed": seed,
            "candidate_chunks": len(candidates),
            "selection": "ascending sha256('<seed>:<prompt_sha256>') over unique natural-text chunks in shard row order; first prompt_count",
            "order": "same ascending key",
            "row_ids": "1-based JSONL line numbers of the pinned shard; a chunk spans rows [first,last] in order",
        },
        "total_chars": sum(e["chars"] for e in entries),
        "prompts_checksum": prompts_checksum(entries),
        "prompts": entries,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, manifest_path)
    return manifest


def verify_manifest(dataset: Path, manifest_path: Path,
                    cache_path: Path | None = None, verify_dataset_file: bool = True) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    meta = manifest["dataset"]
    if verify_dataset_file:
        _verify_dataset(dataset, meta)
    pb = manifest["prompt_build"]
    entries = manifest["prompts"]
    if len(entries) != pb["prompt_count"]:
        raise ValueError("manifest prompt count mismatch")
    checksum = prompts_checksum(entries)
    if checksum != manifest["prompts_checksum"]:
        raise ValueError("manifest prompts_checksum does not match its prompt list")
    candidates = candidate_list(dataset, pb["chunk_chars"])
    chosen = select_candidates(candidates, pb["prompt_count"], pb["seed"])
    for i, (entry, cand) in enumerate(zip(entries, chosen)):
        want = {
            "sha256": cand["sha256"],
            "rows": [cand["row_first"], cand["row_last"]],
            "chars": cand["chars"],
        }
        if entry != want:
            raise ValueError(f"prompt {i} differs from the pinned shard rebuild: {entry} != {want}")
    by_index = {cand["index"]: pos for pos, cand in enumerate(chosen)}
    rebuilt_entries: list[dict | None] = [None] * len(chosen)
    for idx, chunk in iter_unique_chunks(dataset, pb["chunk_chars"]):
        pos = by_index.get(idx)
        if pos is None:
            continue
        cand = chosen[pos]
        digest = sha256_text(chunk["text"])
        if digest != cand["sha256"]:
            raise ValueError(f"rebuilt prompt {pos} hash mismatch")
        rebuilt_entries[pos] = {"sha256": digest, "rows": [cand["row_first"], cand["row_last"]],
                                "chars": cand["chars"]}
    if any(x is None for x in rebuilt_entries):
        raise ValueError("rebuild did not recover every prompt")
    rebuilt_checksum = prompts_checksum(rebuilt_entries)  # type: ignore[arg-type]
    if rebuilt_checksum != manifest["prompts_checksum"]:
        raise ValueError("rebuilt prompts checksum mismatch")
    verified_cache = None
    if cache_path is not None:
        verified_cache = load_prompt_cache(cache_path, manifest)
    return {
        "ok": True,
        "prompts": len(entries),
        "prompts_checksum": checksum,
        "total_chars": manifest["total_chars"],
        "cache_verified": verified_cache is not None,
        "candidate_chunks": len(candidates),
    }


def load_prompt_cache(cache_path: Path, manifest: dict, limit: int | None = None) -> list[dict]:
    entries = manifest["prompts"]
    want_n = len(entries) if limit is None else min(limit, len(entries))
    prompts: list[dict] = []
    opener = gzip.open if str(cache_path).endswith(".gz") else open
    with opener(cache_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            if len(prompts) >= want_n:
                break
            row = json.loads(line)
            pos = len(prompts)
            if row.get("id") != pos:
                raise ValueError(f"prompt cache id {row.get('id')} at line {pos + 1} != {pos}")
            text = row.get("text")
            if not isinstance(text, str):
                raise ValueError(f"prompt cache line {pos + 1} has no text")
            digest = sha256_text(text)
            if digest != entries[pos]["sha256"] or digest != row.get("sha256"):
                raise ValueError(f"prompt cache hash mismatch at prompt {pos}")
            prompts.append({"id": pos, "sha256": digest, "text": text})
    if len(prompts) != want_n:
        raise ValueError(f"prompt cache has {len(prompts)} prompts, expected {want_n}")
    used_entries = [{"sha256": p["sha256"], "rows": entries[p["id"]]["rows"],
                     "chars": len(p["text"])} for p in prompts]
    manifest_used = prompts_checksum(used_entries)
    if limit is None and manifest_used != manifest["prompts_checksum"]:
        raise ValueError("prompt cache checksum does not match manifest")
    return prompts


def fetch_metrics_url(url: str, timeout: float = 15.0) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def fetch_metrics_ssh(host: str, port: int, user: str = "red", timeout: float = 30.0) -> str:
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", f"{user}@{host}",
        f"curl -fsS --connect-timeout 2 --max-time 10 http://127.0.0.1:{port}/metrics",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"metrics scrape via ssh {host} failed rc={proc.returncode}: "
                           f"{(proc.stderr or proc.stdout)[:300]}")
    return proc.stdout


def scrape_metrics(metrics_url: str | None, metrics_host: str | None,
                   metrics_port: int, ssh_user: str) -> str:
    if metrics_url:
        return fetch_metrics_url(metrics_url)
    if metrics_host:
        return fetch_metrics_ssh(metrics_host, metrics_port, ssh_user)
    raise ValueError("need --metrics-url or --metrics-host")


def _post_chat(url: str, model: str, text: str, max_tokens: int,
               temperature: float, timeout: float, attempts: int = 3):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }).encode("utf-8")
    last_err = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
            usage = data.get("usage") or {}
            prompt_tokens = usage.get("prompt_tokens")
            if not isinstance(prompt_tokens, int) or prompt_tokens <= 0:
                raise RuntimeError(f"response missing positive usage.prompt_tokens: {usage!r}")
            return prompt_tokens, data, attempt
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read()[:300].decode("utf-8", "replace") if exc.fp else ""
            finally:
                exc.close()
            last_err = f"HTTP {exc.code}: {detail}"
            if exc.code < 500 or attempt == attempts:
                break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, RuntimeError) and "prompt_tokens" in str(exc):
                break
        if attempt < attempts:
            time.sleep(1.0)
    raise RuntimeError(f"request failed after {attempt} attempt(s): {last_err}")


def check_models(base_url: str, model: str, timeout: float = 30.0) -> list[str]:
    url = base_url.rstrip("/") + "/v1/models"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        data = json.load(resp)
    ids = [str(m.get("id")) for m in (data.get("data") or []) if isinstance(m, dict)]
    if model not in ids:
        raise RuntimeError(f"model {model!r} not advertised; served ids: {ids}")
    return ids


def run_profile(args) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cache_path = Path(args.prompts_cache)
    prompts = load_prompt_cache(cache_path, manifest, limit=args.limit)
    used_entries = [{"sha256": p["sha256"], "rows": manifest["prompts"][p["id"]]["rows"],
                     "chars": len(p["text"])} for p in prompts]
    used_checksum = prompts_checksum(used_entries)
    if args.limit is None and used_checksum != manifest["prompts_checksum"]:
        raise RuntimeError("loaded prompt list does not match manifest checksum")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    metrics_before_path = out_path.with_name(out_path.stem + ".metrics-before.prom")
    metrics_after_path = out_path.with_name(out_path.stem + ".metrics-after.prom")
    result = {
        "tool": "engram-cache-profile",
        "ok": False,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "leg": args.leg,
        "cache_size": args.cache_size,
        "manifest": {
            "path": str(manifest_path),
            "dataset": manifest["dataset"],
            "prompts_checksum": manifest["prompts_checksum"],
            "prompt_build": manifest["prompt_build"],
        },
        "prompts_used": len(prompts),
        "prompts_limit": args.limit,
        "prompts_used_checksum": used_checksum,
        "requests": {
            "model": args.model,
            "base_url": args.base_url,
            "api": "/v1/chat/completions",
            "concurrency": args.concurrency,
            "max_tokens": args.max_tokens,
            "temperature": args.temperature,
            "timeout_s": args.timeout,
            "prompts": len(prompts),
            "batch_count": (len(prompts) + args.concurrency - 1) // args.concurrency,
        },
        "metrics": {},
        "summary": {},
        "error": None,
    }

    def write_result():
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, out_path)

    try:
        check_models(args.base_url, args.model)
        before_text = scrape_metrics(args.metrics_url, args.metrics_host,
                                     args.metrics_port, args.ssh_user)
        metrics_before_path.write_text(before_text, encoding="utf-8")
        before = parse_prom(before_text)

        url = args.base_url.rstrip("/") + "/v1/chat/completions"
        nonlocal_retries = [0]
        lock = threading.Lock()

        tokens_by_id: dict[int, int] = {}

        def post_one(item, barrier):
            barrier.wait(timeout=60)
            try:
                ptok, _, attempts_used = _post_chat(url, args.model, item["text"], args.max_tokens,
                                                    args.temperature, args.timeout)
            except Exception as exc:
                raise RuntimeError(f"prompt {item['id']}: {exc}") from exc
            with lock:
                tokens_by_id[item["id"]] = ptok
                if attempts_used > 1:
                    nonlocal_retries[0] += attempts_used - 1
            return item["id"], ptok

        t0 = time.monotonic()
        for start in range(0, len(prompts), args.concurrency):
            batch = prompts[start:start + args.concurrency]
            barrier = threading.Barrier(len(batch))
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch)) as pool:
                futures = [pool.submit(post_one, item, barrier) for item in batch]
                for fut in futures:
                    fut.result()
        t1 = time.monotonic()
        elapsed_s = t1 - t0
        if args.settle_s > 0:
            time.sleep(args.settle_s)
        after_text = scrape_metrics(args.metrics_url, args.metrics_host,
                                    args.metrics_port, args.ssh_user)
        metrics_after_path.write_text(after_text, encoding="utf-8")
        after = parse_prom(after_text)
        if len(tokens_by_id) != len(prompts):
            raise RuntimeError(f"got {len(tokens_by_id)} prompt token counts for {len(prompts)} prompts")
        prompt_tokens = [tokens_by_id[i] for i in range(len(prompts))]
        retries = nonlocal_retries[0]
        tokens_json = json.dumps(prompt_tokens, separators=(",", ":"))
        total_tokens = sum(prompt_tokens)
        deltas, summary = summarize_metrics(before, after, elapsed_s, total_tokens)
        result["requests"].update({
            "prompt_tokens_total": total_tokens,
            "prompt_tokens_min": min(prompt_tokens),
            "prompt_tokens_max": max(prompt_tokens),
            "prompt_tokens_mean": total_tokens / len(prompt_tokens),
            "prompt_tokens_sha256": hashlib.sha256(tokens_json.encode("utf-8")).hexdigest(),
            "retries": retries,
            "elapsed_s": elapsed_s,
            "settle_s": args.settle_s,
            "prompt_tokens_per_request": prompt_tokens,
        })
        result["metrics"] = {
            "source": args.metrics_url or f"ssh://{args.ssh_user}@{args.metrics_host}:{args.metrics_port}",
            "before_file": str(metrics_before_path),
            "after_file": str(metrics_after_path),
            "before": engram_samples(before),
            "after": engram_samples(after),
            "deltas": deltas,
        }
        result["summary"] = summary
        result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        write_result()
    if result["ok"]:
        s = result["summary"]
        r = result["requests"]
        rate = "n/a" if s.get("hit_rate") is None else f"{s['hit_rate'] * 100:.2f}%"
        iops = "n/a" if s.get("disk_iops") is None else f"{s['disk_iops']:.1f}"
        print(f"ok leg={args.leg} prompts={result['prompts_used']} tokens={r.get('prompt_tokens_total')} "
              f"hits={s.get('hits')} misses={s.get('misses')} hit_rate={rate} "
              f"evictions={s.get('evictions')} disk_reads={s.get('disk_reads')} iops={iops} "
              f"elapsed_s={r.get('elapsed_s'):.1f}")
        return 0
    print(f"FAILED: {result['error']}", file=sys.stderr)
    return 1


def compare_results(paths: list[str]) -> int:
    results = [json.loads(Path(p).read_text(encoding="utf-8")) for p in paths]
    cols = ["leg", "cache", "prompts", "tokens", "hits", "misses", "hit_rate",
            "evictions", "disk_reads", "disk_GiB", "disk_wait_s", "IOPS", "MiB/s", "elapsed_s"]
    print("| " + " | ".join(cols) + " |")
    print("|" + "|".join("---" for _ in cols) + "|")
    ok_all = True
    token_hashes = set()
    prompt_hashes = set()
    for path, r in zip(paths, results):
        s = r.get("summary") or {}
        req = r.get("requests") or {}
        if not r.get("ok"):
            ok_all = False
        token_hashes.add(req.get("prompt_tokens_sha256"))
        prompt_hashes.add(r.get("prompts_used_checksum"))
        rate = s.get("hit_rate")
        row = [
            str(r.get("leg") or Path(path).stem),
            str(r.get("cache_size") or ""),
            str(r.get("prompts_used")),
            str(req.get("prompt_tokens_total")),
            str(int(s["hits"])) if s.get("hits") is not None else "",
            str(int(s["misses"])) if s.get("misses") is not None else "",
            f"{rate * 100:.3f}%" if rate is not None else "n/a",
            str(int(s["evictions"])) if s.get("evictions") is not None else "",
            str(int(s["disk_reads"])) if s.get("disk_reads") is not None else "",
            f"{s['disk_gib']:.4f}" if s.get("disk_gib") is not None else "",
            f"{s['disk_wait_s']:.3f}" if s.get("disk_wait_s") is not None else "",
            f"{s['disk_iops']:.1f}" if s.get("disk_iops") is not None else "",
            f"{s['disk_mib_per_s']:.2f}" if s.get("disk_mib_per_s") is not None else "",
            f"{req['elapsed_s']:.1f}" if req.get("elapsed_s") is not None else "",
        ]
        print("| " + " | ".join(row) + " |")
    if len(prompt_hashes) > 1:
        print("WARNING: prompt lists differ across legs (" + ", ".join(
            str(x) for x in sorted(prompt_hashes)) + "); delta is not cache size alone")
        ok_all = False
    if len(token_hashes) > 1:
        print("WARNING: server tokenization differs across legs (prompt_tokens_sha256 mismatch)")
        ok_all = False
    return 0 if ok_all else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Deterministic Engram row-cache profile")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="build the pinned manifest and prompt cache")
    p_prep.add_argument("--dataset", required=True, help="pinned C4 shard (.json.gz)")
    p_prep.add_argument("--manifest", required=True)
    p_prep.add_argument("--cache", required=True)
    p_prep.add_argument("--chunk-chars", type=int, default=DEFAULT_CHUNK_CHARS)
    p_prep.add_argument("--prompt-count", type=int, default=DEFAULT_PROMPT_COUNT)
    p_prep.add_argument("--seed", type=int, default=DEFAULT_SEED)

    p_ver = sub.add_parser("verify", help="verify manifest/cache against the pinned shard")
    p_ver.add_argument("--dataset", required=True)
    p_ver.add_argument("--manifest", required=True)
    p_ver.add_argument("--cache")
    p_ver.add_argument("--no-dataset-hash", action="store_true",
                       help="rebuild from the shard without re-hashing the whole file")

    p_run = sub.add_parser("run", help="run the profile against one live serve")
    p_run.add_argument("--base-url", required=True)
    p_run.add_argument("--model", default=DEFAULT_MODEL)
    p_run.add_argument("--manifest", required=True)
    p_run.add_argument("--prompts-cache", required=True)
    p_run.add_argument("--out", required=True)
    p_run.add_argument("--leg", default="")
    p_run.add_argument("--cache-size", default="")
    p_run.add_argument("--metrics-host", help="ssh host whose 127.0.0.1:<port> serves /metrics")
    p_run.add_argument("--metrics-port", type=int, default=DEFAULT_METRICS_PORT)
    p_run.add_argument("--metrics-url", help="direct /metrics URL (no ssh)")
    p_run.add_argument("--ssh-user", default="red")
    p_run.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    p_run.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    p_run.add_argument("--temperature", type=float, default=0.0)
    p_run.add_argument("--timeout", type=float, default=600.0)
    p_run.add_argument("--settle-s", type=float, default=DEFAULT_SETTLE_S)
    p_run.add_argument("--limit", type=int, default=None,
                       help="use only the first N prompts (smoke subset; not a sweep leg)")

    p_cmp = sub.add_parser("compare", help="compare leg result JSONs")
    p_cmp.add_argument("results", nargs="+")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "prepare":
        manifest = prepare_dataset(Path(args.dataset), Path(args.manifest), Path(args.cache),
                                   chunk_chars=args.chunk_chars, prompt_count=args.prompt_count,
                                   seed=args.seed)
        print(json.dumps({
            "ok": True,
            "prompts": len(manifest["prompts"]),
            "total_chars": manifest["total_chars"],
            "prompts_checksum": manifest["prompts_checksum"],
            "candidate_chunks": manifest["prompt_build"]["candidate_chunks"],
            "manifest": args.manifest,
            "cache": args.cache,
        }, indent=1, sort_keys=True))
        return 0
    if args.cmd == "verify":
        out = verify_manifest(Path(args.dataset), Path(args.manifest),
                              Path(args.cache) if args.cache else None,
                              verify_dataset_file=not args.no_dataset_hash)
        print(json.dumps(out, indent=1, sort_keys=True))
        return 0
    if args.cmd == "run":
        return run_profile(args)
    if args.cmd == "compare":
        return compare_results(args.results)
    return 2


if __name__ == "__main__":
    sys.exit(main())

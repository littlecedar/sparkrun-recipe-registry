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
import csv
import gzip
import hashlib
import json
import math
import os
import re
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
DEFAULT_PASSES = 2
DEFAULT_FILL_PROMPTS = 1536
DEFAULT_STEADY_PROMPTS = 128
WARM_REPLAY_VERSION = "steady-replay-v1"
WARM_SEGMENTS = 4
MIN_LOOKUPS_PER_TOKEN = 5.0
MIN_STEADY_COVERAGE_VS_FILL = 0.5
PRODUCTION_RESERVE_CAP_KIB = 2 * 1024 * 1024
PRODUCTION_FIXED_KIB = 64 * 1024
SWAP_TRIGGER_KIB = 1024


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


def summary_from_deltas(deltas: dict[str, float], after: dict[str, float],
                        elapsed_s: float, prompt_tokens: int) -> dict:
    h = deltas.get("flare_engram_row_cache_hits_total", 0.0)
    m = deltas.get("flare_engram_row_cache_misses_total", 0.0)
    ev = deltas.get("flare_engram_row_cache_evictions_total", 0.0)
    reads = deltas.get("flare_engram_disk_reads_total", 0.0)
    nbytes = deltas.get("flare_engram_disk_bytes_total", 0.0)
    wait_ns = deltas.get("flare_engram_disk_wait_nanoseconds_total", 0.0)
    gather_ns = deltas.get("flare_engram_gather_nanoseconds_total", 0.0)
    elapsed = elapsed_s if elapsed_s > 0 else 0.0
    lookups = h + m
    if lookups > 0:
        effective_lookups = lookups
        lookup_source = "row_cache"
    else:
        # cache0 disables the row cache counters; disk reads are the row-access proxy.
        effective_lookups = reads
        lookup_source = "disk_reads_fallback" if reads > 0 else "none"
    summary = {
        "hits": h,
        "misses": m,
        "lookups": lookups,
        "effective_lookups": effective_lookups,
        "effective_lookup_source": lookup_source,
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
        summary["effective_lookups_per_prompt_token"] = effective_lookups / prompt_tokens
    if reads:
        summary["bytes_per_disk_read"] = nbytes / reads
        summary["misses_per_disk_read"] = m / reads
    return summary


def summarize_metrics(before: dict[str, float], after: dict[str, float],
                      elapsed_s: float, prompt_tokens: int) -> tuple[dict, dict]:
    """Return (deltas, summary) from rank-0 Flare Prometheus samples."""
    deltas: dict[str, float] = {}
    for key, val in after.items():
        if not key.startswith("flare_engram_"):
            continue
        if _is_counter(key):
            deltas[key] = val - before.get(key, 0.0)
    return deltas, summary_from_deltas(deltas, after, elapsed_s, prompt_tokens)


def effective_lookups_from_summary(summary: dict,
                                   allow_disk_fallback: bool = True) -> tuple[float, str]:
    h = summary.get("hits") or 0.0
    m = summary.get("misses") or 0.0
    reads = summary.get("disk_reads") or 0.0
    if h + m > 0:
        return float(h + m), "row_cache"
    if allow_disk_fallback:
        stored = summary.get("effective_lookups")
        source = summary.get("effective_lookup_source")
        if source == "row_cache" and isinstance(stored, (int, float)):
            return float(stored), "row_cache"
        if reads > 0:
            return float(reads), "disk_reads_fallback"
    return 0.0, "none"


def evaluate_lookup_guard(summary: dict, prompt_tokens: int,
                          min_lookups_per_token: float = MIN_LOOKUPS_PER_TOKEN,
                          min_steady_coverage: float = MIN_STEADY_COVERAGE_VS_FILL,
                          fill_ratio: float | None = None,
                          allow_disk_fallback: bool = True) -> dict:
    lookups, source = effective_lookups_from_summary(summary, allow_disk_fallback)
    ratio = (lookups / prompt_tokens) if prompt_tokens else 0.0
    reasons: list[str] = []
    if not allow_disk_fallback and (summary.get("hits") or 0.0) + (
            summary.get("misses") or 0.0) == 0:
        reasons.append("row-cache counters are zero on a non-zero cache leg")
    if ratio < min_lookups_per_token:
        reasons.append(
            f"effective lookups/prompt_token {ratio:.3f} < {min_lookups_per_token:.3f}")
    coverage = None
    if fill_ratio is not None:
        if fill_ratio <= 0:
            coverage = 0.0
            reasons.append("fill lookup ratio is zero; cannot establish steady coverage")
        else:
            coverage = ratio / fill_ratio
            if coverage < min_steady_coverage:
                reasons.append(
                    f"lookup coverage vs fill {coverage:.3f}x < {min_steady_coverage:.3f}x")
    return {
        "lookups": lookups,
        "lookup_source": source,
        "lookups_per_prompt_token": ratio,
        "row_lookups_per_prompt_token": (
            float((summary.get("hits") or 0.0) + (summary.get("misses") or 0.0)) / prompt_tokens
            if prompt_tokens else 0.0),
        "disk_reads_per_prompt_token": (
            float(summary.get("disk_reads") or 0.0) / prompt_tokens if prompt_tokens else 0.0),
        "coverage_vs_fill": coverage,
        "min_lookups_per_token": min_lookups_per_token,
        "min_steady_coverage": min_steady_coverage,
        "valid": not reasons,
        "reasons": reasons,
    }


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
            completion_tokens = usage.get("completion_tokens")
            if not isinstance(completion_tokens, int) or completion_tokens < 0:
                completion_tokens = 0
            return prompt_tokens, completion_tokens, data, attempt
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


def parse_cache_size_gib(value: str) -> float:
    """Profile cache-size strings: 0 or an integer/float with GiB/GiB/MiB suffix."""
    text = str(value).strip()
    if not text:
        raise ValueError("empty cache size")
    lowered = text.lower()
    units = (
        ("gib", 1.0), ("gb", 1.0), ("g", 1.0),
        ("mib", 1.0 / 1024), ("mb", 1.0 / 1024), ("m", 1.0 / 1024),
        ("kib", 1.0 / 1048576), ("kb", 1.0 / 1048576), ("k", 1.0 / 1048576),
        ("b", 1.0 / 1073741824),
    )
    number = lowered
    scale = 1.0  # bare numbers are GiB in this profile (0 is the disk baseline)
    for suffix, factor in units:
        if lowered.endswith(suffix):
            number = lowered[:-len(suffix)]
            scale = factor
            break
    if not number:
        raise ValueError(f"bad cache size: {value!r}")
    result = float(number) * scale
    if result < 0:
        raise ValueError(f"negative cache size: {value!r}")
    return result


def steady_indices(fill_count: int, steady_count: int) -> list[int]:
    """Deterministic evenly-spaced sample of prompt indices across the fill pass."""
    if fill_count <= 0 or steady_count <= 0:
        return []
    steady_count = min(steady_count, fill_count)
    return [((2 * i + 1) * fill_count) // (2 * steady_count) for i in range(steady_count)]


def split_warm_segments(text: str, parts: int = WARM_SEGMENTS) -> list[str]:
    """Split text into natural-boundary segments without dropping characters."""
    if parts <= 1 or len(text) <= parts:
        return [text] if text else []
    n = len(text)
    cuts = [0]
    for k in range(1, parts):
        target = k * n // parts
        lo = max(cuts[-1] + 1, target - 512)
        hi = min(n - 1, target + 512)
        cut = None
        for sep in ("\n", " ", "\t"):
            pos = text.rfind(sep, lo, hi + 1)
            if pos > cuts[-1]:
                cut = pos + 1
                break
        if cut is None or cut <= cuts[-1]:
            cut = min(n - 1, max(cuts[-1] + 1, target))
        cuts.append(cut)
    cuts.append(n)
    return [text[cuts[i]:cuts[i + 1]] for i in range(parts) if cuts[i] < cuts[i + 1]]


def _join_warm_segments(segments: list[str]) -> str:
    out = ""
    for seg in segments:
        if out and not out.endswith(("\n", "\r", " ", "\t")):
            out += "\n"
        out += seg
    return out


def build_warm_prompt(text: str, index: int, total: int, source_sha256: str) -> str:
    """Reuse the source prompt's token spans in a new order and prefix.

    A unique first-line marker prevents the engine prefix/snapshot cache from
    serving the prompt without Engram prefill; rotating natural-boundary segments
    keeps the source token spans (and therefore row-cache keys) intact.
    """
    segments = split_warm_segments(text)
    if len(segments) > 1:
        offset = 1 + (index % (len(segments) - 1))
        segments = segments[offset:] + segments[:offset]
    marker_digest = sha256_text(
        f"{WARM_REPLAY_VERSION}:{source_sha256}:{index}:{total}")[:16]
    marker = f"{marker_digest} steady replay {index:03d}/{total:03d}:\n"
    return marker + _join_warm_segments(segments)


def build_warm_prompts(source_prompts: list[dict], source_indices: list[int]) -> list[dict]:
    """Build deterministic steady prompts from selected fill prompts."""
    total = len(source_prompts)
    warmed: list[dict] = []
    for i, (source_index, item) in enumerate(zip(source_indices, source_prompts)):
        text = build_warm_prompt(item["text"], i, total, item["sha256"])
        warmed.append({
            "id": i,
            "text": text,
            "sha256": sha256_text(text),
            "source_index": source_index,
            "source_sha256": item["sha256"],
        })
    return warmed


def derived_prompts_checksum(prompts: list[dict]) -> str:
    h = hashlib.sha256()
    for i, item in enumerate(prompts):
        h.update(
            f"{i}\t{item['sha256']}\t{item.get('source_index', '')}\t{len(item['text'])}\n"
            .encode("utf-8"))
    return h.hexdigest()


def build_pass_schedule(manifest: dict, fill_prompts: int, steady_prompts: int,
                        passes: int, limit: int | None = None) -> dict:
    total = len(manifest["prompts"])
    if passes < 1:
        raise ValueError("passes must be >= 1")
    fill_n = min(total, fill_prompts)
    if limit is not None:
        fill_n = min(fill_n, limit)
    if fill_n < 1:
        raise ValueError("no prompts selected")
    steady_n = min(steady_prompts, fill_n)
    steady_idx = steady_indices(fill_n, steady_n)
    fill_idx = list(range(fill_n))
    pass_specs = [{"pass": 1, "role": "fill", "indices": fill_idx}]
    for number in range(2, passes + 1):
        pass_specs.append({"pass": number, "role": "steady", "indices": list(steady_idx)})

    def checksum(indices: list[int]) -> str:
        entries = [{"sha256": manifest["prompts"][i]["sha256"],
                    "rows": manifest["prompts"][i]["rows"],
                    "chars": manifest["prompts"][i]["chars"]} for i in indices]
        return prompts_checksum(entries)

    return {
        "passes": passes,
        "fill_prompts": fill_n,
        "steady_prompts": steady_n,
        "steady_indices": steady_idx,
        "fill_checksum": checksum(fill_idx),
        "steady_source_checksum": checksum(steady_idx),
        "steady_derivation": WARM_REPLAY_VERSION,
        "steady_segments": WARM_SEGMENTS,
        "steady_marker_version": WARM_REPLAY_VERSION,
        "order": "manifest order fill; steady rotates natural-boundary segments of "
                 "evenly spaced fill prompts with unique replay markers",
        "specs": pass_specs,
    }


def latency_summary(values_s: list[float]) -> dict:
    if not values_s:
        return {"count": 0, "mean_ms": None, "p50_ms": None, "p95_ms": None, "max_ms": None}
    vals = sorted(v * 1000.0 for v in values_s)
    n = len(vals)

    def pct(p: float) -> float:
        return vals[min(n - 1, max(0, math.ceil(p * n) - 1))]

    return {
        "count": n,
        "mean_ms": sum(vals) / n,
        "p50_ms": pct(0.50),
        "p95_ms": pct(0.95),
        "max_ms": vals[-1],
    }


def parse_engine_log(path: Path) -> dict:
    """Extract engine-reported KV/page/limiting-cause evidence from a run log."""
    info = {
        "path": str(path),
        "plan": [],
        "allocate": [],
        "kv_auto_capped_contexts": [],
        "kv_pages": [],
        "kv_tokens": [],
        "limiting_causes": [],
    }
    if not path.is_file():
        return info
    plan_re = re.compile(
        r"Plan cache\.\s+per GPU: ([\d.]+) GiB loaded · ([\d.]+) GiB cache budget · "
        r"KV auto-capped at (\d+) contexts · (\d+) KV pages · (\d+) shared snapshot slots · "
        r"MemFree ([\d.]+) GiB / MemAvailable ([\d.]+) GiB"
    )
    alloc_re = re.compile(
        r"Allocate cache\.\s+([\d.]+) GiB · (\d+) KV tokens · (\d+) shared snapshot slots · "
        r"limited by ([\w-]+)"
    )
    src_re = re.compile(r"\[(serve:[^\]]+|launch)\]")
    seen_plan: set[tuple] = set()
    seen_alloc: set[tuple] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = plan_re.search(line)
        if m:
            src_m = src_re.search(line)
            src = src_m.group(1) if src_m else ""
            item = {
                "source": src,
                "loaded_gib": float(m.group(1)),
                "cache_budget_gib": float(m.group(2)),
                "kv_auto_capped_contexts": int(m.group(3)),
                "kv_pages": int(m.group(4)),
                "snapshot_slots": int(m.group(5)),
                "mem_free_gib": float(m.group(6)),
                "mem_available_gib": float(m.group(7)),
            }
            key = tuple(sorted(item.items()))
            if key not in seen_plan:
                seen_plan.add(key)
                item["line"] = line.strip()[:400]
                info["plan"].append(item)
            info["kv_auto_capped_contexts"] = sorted(
                set(info["kv_auto_capped_contexts"]) | {item["kv_auto_capped_contexts"]})
            info["kv_pages"] = sorted(set(info["kv_pages"]) | {item["kv_pages"]})
            continue
        m = alloc_re.search(line)
        if m:
            src_m = src_re.search(line)
            src = src_m.group(1) if src_m else ""
            item = {
                "source": src,
                "cache_gib": float(m.group(1)),
                "kv_tokens": int(m.group(2)),
                "snapshot_slots": int(m.group(3)),
                "limiting_cause": m.group(4),
            }
            key = tuple(sorted(item.items()))
            if key not in seen_alloc:
                seen_alloc.add(key)
                item["line"] = line.strip()[:400]
                info["allocate"].append(item)
            info["kv_tokens"] = sorted(set(info["kv_tokens"]) | {item["kv_tokens"]})
            info["limiting_causes"] = sorted(
                set(info["limiting_causes"]) | {item["limiting_cause"]})
    return info


def production_floor_kib(total_mem_kb: float) -> int:
    """Engine's implicit host reserve: min(2 GiB, total/32) + total/20 + 64 MiB."""
    total = float(total_mem_kb)
    return int(min(PRODUCTION_RESERVE_CAP_KIB, total / 32.0) + total / 20.0 + PRODUCTION_FIXED_KIB)


def parse_floor_per_host(value: str | None) -> dict[str, int]:
    floors: dict[str, int] = {}
    if not value:
        return floors
    for part in value.split(","):
        host, sep, kib = part.partition(":")
        if not sep:
            continue
        try:
            floors[host.strip()] = int(kib)
        except ValueError:
            continue
    return floors


def collect_mem_series(hosts: str | None, remote_dir: str | None, local_dir: str,
                       ssh_user: str = "red") -> list[str]:
    """Copy rank-local mem-series CSVs and stop triggers into the head window dir."""
    copied: list[str] = []
    if not hosts or not remote_dir:
        return copied
    root = Path(local_dir)
    root.mkdir(parents=True, exist_ok=True)
    for host in [h.strip() for h in hosts.split(",") if h.strip()]:
        for name in (f"mem-series-{host}.csv", f"mem-stop-trigger-{host}"):
            cp = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                 f"{ssh_user}@{host}", "cat", f"{remote_dir}/{name}"],
                capture_output=True, text=True, timeout=30)
            if cp.returncode == 0 and (name.startswith("mem-stop-trigger") or cp.stdout.strip()):
                (root / name).write_text(cp.stdout, encoding="utf-8")
                copied.append(name)
    return copied


def summarize_mem_series(directory: str | None, floor_per_host: dict[str, int] | None = None,
                         floor_kib: int | None = None,
                         below_floor_expected: bool = False) -> dict | None:
    if not directory:
        return None
    root = Path(directory)
    if not root.is_dir():
        return {"dir": str(root), "error": "directory missing"}
    floor_per_host = floor_per_host or {}
    hosts: dict[str, dict] = {}
    for path in sorted(root.glob("mem-series-*.csv")):
        ip = path.name[len("mem-series-"):-len(".csv")]
        avail: list[int] = []
        swaps: list[int] = []
        totals: list[int] = []
        samples = 0
        with open(path, encoding="utf-8", errors="replace") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                try:
                    a = int(float(row.get("MemAvailable_kB", "")))
                    s = int(float(row.get("SwapFree_kB", "")))
                    t = int(float(row.get("MemTotal_kB", "")))
                except (TypeError, ValueError):
                    continue
                avail.append(a)
                swaps.append(s)
                if t > 0:
                    totals.append(t)
                samples += 1
        if not avail:
            hosts[ip] = {"samples": 0}
            continue
        min_avail_kb = min(avail)
        first_swap_kb = swaps[0]
        min_swap_kb = min(swaps)
        swap_drop_kb = max(0, first_swap_kb - min_swap_kb)
        mem_total_kb = totals[0] if totals else None
        prod_floor = production_floor_kib(mem_total_kb) if mem_total_kb else None
        used_floor = floor_kib
        if used_floor is None:
            used_floor = floor_per_host.get(ip, prod_floor)
        hosts[ip] = {
            "samples": samples,
            "mem_total_kb": mem_total_kb,
            "production_floor_kib": prod_floor,
            "production_floor_gib": (prod_floor / (1024 ** 2)) if prod_floor is not None else None,
            "floor_kib": used_floor,
            "floor_gib": (used_floor / (1024 ** 2)) if used_floor is not None else None,
            "min_mem_available_kb": min_avail_kb,
            "min_mem_available_bytes": min_avail_kb * 1024,
            "min_mem_available_gib": min_avail_kb / (1024 ** 2),
            "swap_drop_kib": swap_drop_kb,
            "swap_drop_bytes": swap_drop_kb * 1024,
            "below_production_floor": (min_avail_kb < prod_floor) if prod_floor is not None else None,
            "below_floor": (min_avail_kb < used_floor) if used_floor is not None else None,
        }
    if not hosts:
        return {"dir": str(root), "hosts": {}, "error": "no mem-series-*.csv files"}
    triggers: dict[str, str] = {}
    for tpath in sorted(root.glob("mem-stop-trigger-*")):
        try:
            if tpath.is_file() and tpath.stat().st_size > 0:
                triggers[tpath.name[len("mem-stop-trigger-"):]] = (
                    tpath.read_text(encoding="utf-8", errors="replace").strip()[:400])
        except OSError:
            continue
    mins = [h["min_mem_available_gib"] for h in hosts.values() if "min_mem_available_gib" in h]
    swaps = [h["swap_drop_kib"] for h in hosts.values() if "swap_drop_kib" in h]
    prod_floors = [h["production_floor_kib"] for h in hosts.values()
                   if h.get("production_floor_kib") is not None]
    used_floors = [h["floor_kib"] for h in hosts.values() if h.get("floor_kib") is not None]
    if floor_kib == 0:
        source = "disabled-below-floor-expected"
    elif floor_kib is not None:
        source = "override"
    else:
        source = "production"
    return {
        "dir": str(root),
        "hosts": hosts,
        "min_mem_available_gib": min(mins) if mins else None,
        "min_mem_available_bytes": min(h["min_mem_available_bytes"] for h in hosts.values()
                                       if "min_mem_available_bytes" in h) if mins else None,
        "max_swap_drop_kib": max(swaps) if swaps else None,
        "production_floor_kib_by_host": {
            ip: h.get("production_floor_kib") for ip, h in hosts.items()
            if h.get("production_floor_kib") is not None},
        "floor_kib_by_host": {
            ip: h.get("floor_kib") for ip, h in hosts.items()
            if h.get("floor_kib") is not None},
        "min_production_floor_kib": min(prod_floors) if prod_floors else None,
        "min_production_floor_gib": min(prod_floors) / (1024 ** 2) if prod_floors else None,
        "min_floor_kib": min(used_floors) if used_floors else None,
        "min_floor_gib": min(used_floors) / (1024 ** 2) if used_floors else None,
        "floor_source": source,
        "below_floor": any(h.get("below_floor") for h in hosts.values()),
        "below_production_floor": any(h.get("below_production_floor") for h in hosts.values()),
        "below_floor_expected": below_floor_expected,
        "swap_trigger_kib": SWAP_TRIGGER_KIB,
        "guard_triggered": bool(triggers),
        "guard_triggers": triggers,
    }


def _record_environment(result: dict, args, out_path: Path) -> None:
    try:
        if getattr(args, "engine_log", None):
            log_path = Path(args.engine_log)
        else:
            candidates = [out_path.parent / "run.log", out_path.parent / "launch.log"]
            log_path = next((p for p in candidates if p.is_file()), candidates[0])
        engine = parse_engine_log(log_path)
        if result.get("passes"):
            after = result["passes"][-1]["metrics"]["after"]
            engine["metrics_after"] = {
                key: after.get(key) for key in (
                    "flare_total_kv_pages", "flare_total_kv_tokens",
                    "flare_kv_page_tokens", "flare_free_request_slots",
                    "flare_free_kv_pages", "flare_free_device_kv_pages",
                )
            }
        result["engine"] = engine
    except Exception as exc:
        result["engine"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        mem_dir = getattr(args, "mem_series_dir", None)
        if not mem_dir and os.environ.get("ARM_WINDOW"):
            mem_dir = str(Path.home() / "benchmarks" / os.environ["ARM_WINDOW"])
        if mem_dir:
            collect_mem_series(
                getattr(args, "mem_series_hosts", None),
                getattr(args, "mem_series_remote_dir", None),
                mem_dir,
                getattr(args, "ssh_user", "red"))
        floor_per_host = parse_floor_per_host(getattr(args, "floor_per_host", None))
        if not floor_per_host:
            floor_per_host = parse_floor_per_host(os.environ.get("ENGRAM_FLOOR_PER_HOST"))
        floor_kib = getattr(args, "floor_kib", None)
        if floor_kib is None:
            env_floor = os.environ.get("TP4_FLOOR_KB", "")
            if env_floor.isdigit():
                floor_kib = int(env_floor)
        result["memory"] = summarize_mem_series(
            mem_dir, floor_per_host=floor_per_host, floor_kib=floor_kib,
            below_floor_expected=bool(getattr(args, "below_floor_expected", False)))
    except Exception as exc:
        result["memory"] = {"error": f"{type(exc).__name__}: {exc}"}
    mem = result.get("memory") or {}
    oom: dict = {}
    oom_path = out_path.parent / "oom-watchdog.txt"
    try:
        if oom_path.is_file():
            lines = oom_path.read_text(encoding="utf-8", errors="replace").splitlines()
            oom = {"path": str(oom_path), "lines": lines[:6], "line_count": len(lines)}
    except OSError as exc:
        oom = {"path": str(oom_path), "error": str(exc)}
    result["safety"] = {
        "floor_source": mem.get("floor_source"),
        "production_floor_kib_by_host": mem.get("production_floor_kib_by_host"),
        "production_floor_gib_by_host": {
            ip: round(kib / (1024 ** 2), 4)
            for ip, kib in (mem.get("production_floor_kib_by_host") or {}).items()},
        "floor_kib_by_host": mem.get("floor_kib_by_host"),
        "min_production_floor_kib": mem.get("min_production_floor_kib"),
        "min_production_floor_gib": mem.get("min_production_floor_gib"),
        "min_floor_kib": mem.get("min_floor_kib"),
        "min_floor_gib": mem.get("min_floor_gib"),
        "below_floor_expected": bool(getattr(args, "below_floor_expected", False)),
        "swap_trigger_kib": SWAP_TRIGGER_KIB,
        "below_floor": mem.get("below_floor"),
        "below_production_floor": mem.get("below_production_floor"),
        "min_mem_available_gib": mem.get("min_mem_available_gib"),
        "max_swap_drop_kib": mem.get("max_swap_drop_kib"),
        "guard_triggered": mem.get("guard_triggered"),
        "guard_triggers": mem.get("guard_triggers"),
        "oom_watchdog": oom,
    }


def run_profile(args) -> int:
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cache_path = Path(args.prompts_cache)
    schedule = build_pass_schedule(manifest, args.fill_prompts, args.steady_prompts,
                                   args.passes, limit=args.limit)
    max_index = max(max(spec["indices"]) for spec in schedule["specs"])
    prompts_by_index = load_prompt_cache(cache_path, manifest, limit=max_index + 1)
    if not prompts_by_index:
        raise RuntimeError("no prompts loaded")

    pass_prompts: list[dict] = []
    steady_derived_checksum = None
    for spec in schedule["specs"]:
        indices = spec["indices"]
        source_items = [prompts_by_index[i] for i in indices]
        if spec["role"] == "fill":
            items = [{"id": item["id"], "text": item["text"],
                      "sha256": item["sha256"], "source_index": item["id"]}
                     for item in source_items]
            checksum = prompts_checksum([
                {"sha256": manifest["prompts"][i]["sha256"],
                 "rows": manifest["prompts"][i]["rows"],
                 "chars": manifest["prompts"][i]["chars"]} for i in indices
            ])
            scheme = "manifest-v1"
        else:
            items = build_warm_prompts(source_items, indices)
            checksum = derived_prompts_checksum(items)
            scheme = "steady-recombined-v1"
            steady_derived_checksum = checksum
        pass_prompts.append({"spec": spec, "items": items,
                             "checksum": checksum, "scheme": scheme})

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    result = {
        "tool": "engram-cache-profile",
        "ok": False,
        "valid": False,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "leg": args.leg,
        "cache_size": args.cache_size,
        "manifest": {
            "path": str(manifest_path),
            "dataset": manifest["dataset"],
            "prompts_checksum": manifest["prompts_checksum"],
            "prompt_build": manifest["prompt_build"],
        },
        "schedule": {
            "schedule_version": "fill-warm-v2",
            "passes": schedule["passes"],
            "fill_prompts": schedule["fill_prompts"],
            "steady_prompts": schedule["steady_prompts"],
            "steady_indices": schedule["steady_indices"],
            "fill_checksum": schedule["fill_checksum"],
            "steady_source_checksum": schedule["steady_source_checksum"],
            "steady_checksum": steady_derived_checksum or schedule["steady_source_checksum"],
            "steady_derivation": schedule["steady_derivation"],
            "steady_segments": schedule["steady_segments"],
            "steady_marker_version": schedule["steady_marker_version"],
            "order": schedule["order"],
            "limit": args.limit,
        },
        "passes": [],
        "requests": {
            "model": args.model,
            "base_url": args.base_url,
            "api": "/v1/chat/completions",
            "concurrency": args.concurrency,
            "max_tokens": args.max_tokens,
            "temperature": args.temperature,
            "timeout_s": args.timeout,
            "settle_s": args.settle_s,
            "passes": args.passes,
            "min_lookups_per_token": args.min_lookups_per_token,
            "min_steady_coverage_vs_fill": args.min_steady_coverage,
        },
        "validation": {},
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
        url = args.base_url.rstrip("/") + "/v1/chat/completions"
        source = args.metrics_url or f"ssh://{args.ssh_user}@{args.metrics_host}:{args.metrics_port}"
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_elapsed = 0.0
        total_requests = 0
        total_retries = 0
        all_latencies: list[float] = []
        combined_deltas: dict[str, float] = {}
        last_after: dict[str, float] = {}
        fill_lookup_ratio: float | None = None
        for prepared in pass_prompts:
            spec = prepared["spec"]
            pass_no = spec["pass"]
            role = spec["role"]
            selected = prepared["items"]
            pass_checksum = prepared["checksum"]
            pass_scheme = prepared["scheme"]
            before_path = out_path.with_name(f"{out_path.stem}.pass{pass_no}-before.prom")
            after_path = out_path.with_name(f"{out_path.stem}.pass{pass_no}-after.prom")
            before_text = scrape_metrics(args.metrics_url, args.metrics_host,
                                         args.metrics_port, args.ssh_user)
            before_path.write_text(before_text, encoding="utf-8")
            before = parse_prom(before_text)
            pass_retries = [0]
            lock = threading.Lock()
            tokens_by_id: dict[int, int] = {}
            completion_by_id: dict[int, int] = {}
            latency_by_id: dict[int, float] = {}

            def post_one(item_id, item_text, barrier):
                barrier.wait(timeout=60)
                start = time.monotonic()
                try:
                    ptok, ctok, _, attempts_used = _post_chat(
                        url, args.model, item_text, args.max_tokens,
                        args.temperature, args.timeout)
                except Exception as exc:
                    raise RuntimeError(f"pass {pass_no} prompt {item_id}: {exc}") from exc
                duration = time.monotonic() - start
                with lock:
                    tokens_by_id[item_id] = ptok
                    completion_by_id[item_id] = ctok
                    latency_by_id[item_id] = duration
                    if attempts_used > 1:
                        pass_retries[0] += attempts_used - 1
                return item_id, ptok

            t0 = time.monotonic()
            for start in range(0, len(selected), args.concurrency):
                batch = list(enumerate(selected[start:start + args.concurrency], start=start))
                barrier = threading.Barrier(len(batch))
                with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch)) as pool:
                    futures = [pool.submit(post_one, i, item["text"], barrier)
                               for i, item in batch]
                    for fut in futures:
                        fut.result()
            t1 = time.monotonic()
            elapsed_s = t1 - t0
            if args.settle_s > 0:
                time.sleep(args.settle_s)
            after_text = scrape_metrics(args.metrics_url, args.metrics_host,
                                        args.metrics_port, args.ssh_user)
            after_path.write_text(after_text, encoding="utf-8")
            after = parse_prom(after_text)
            if len(tokens_by_id) != len(selected):
                raise RuntimeError(f"pass {pass_no}: got {len(tokens_by_id)} prompt token counts "
                                   f"for {len(selected)} prompts")
            prompt_tokens = [tokens_by_id[i] for i in range(len(selected))]
            completion_tokens = [completion_by_id.get(i, 0) for i in range(len(selected))]
            latencies = [latency_by_id[i] for i in range(len(selected))]
            tokens_json = json.dumps(prompt_tokens, separators=(",", ":"))
            pass_total_tokens = sum(prompt_tokens)
            pass_total_completion = sum(completion_tokens)
            deltas, summary = summarize_metrics(before, after, elapsed_s, pass_total_tokens)
            try:
                allow_disk_fallback = parse_cache_size_gib(args.cache_size) == 0
            except ValueError:
                allow_disk_fallback = True
            guard = evaluate_lookup_guard(
                summary, pass_total_tokens,
                min_lookups_per_token=args.min_lookups_per_token,
                min_steady_coverage=args.min_steady_coverage,
                fill_ratio=fill_lookup_ratio if role == "steady" else None,
                allow_disk_fallback=allow_disk_fallback)
            if role == "fill":
                fill_lookup_ratio = guard["lookups_per_prompt_token"]
                coverage_vs_fill = 1.0
            else:
                coverage_vs_fill = guard["coverage_vs_fill"]
            pass_rec = {
                "pass": pass_no,
                "role": role,
                "prompts": len(selected),
                "prompts_checksum": pass_checksum,
                "prompts_checksum_scheme": pass_scheme,
                "lookups_per_prompt_token": guard["lookups_per_prompt_token"],
                "row_lookups_per_prompt_token": guard["row_lookups_per_prompt_token"],
                "disk_reads_per_prompt_token": guard["disk_reads_per_prompt_token"],
                "lookup_source": guard["lookup_source"],
                "lookup_ratio_vs_fill": coverage_vs_fill,
                "lookup_guard": guard,
                "valid": guard["valid"],
                "prompt_tokens_total": pass_total_tokens,
                "prompt_tokens_min": min(prompt_tokens),
                "prompt_tokens_max": max(prompt_tokens),
                "prompt_tokens_mean": pass_total_tokens / len(prompt_tokens),
                "prompt_tokens_sha256": hashlib.sha256(tokens_json.encode("utf-8")).hexdigest(),
                "completion_tokens_total": pass_total_completion,
                "retries": pass_retries[0],
                "elapsed_s": elapsed_s,
                "requests_per_s": (len(selected) / elapsed_s) if elapsed_s else None,
                "prompt_tokens_per_s": (pass_total_tokens / elapsed_s) if elapsed_s else None,
                "aggregate_tokens_per_s": ((pass_total_tokens + pass_total_completion) / elapsed_s)
                if elapsed_s else None,
                "completion_tokens_per_s": (pass_total_completion / elapsed_s) if elapsed_s else None,
                "latency_ms": latency_summary(latencies),
                "metrics": {
                    "source": source,
                    "before_file": str(before_path),
                    "after_file": str(after_path),
                    "before": engram_samples(before),
                    "after": engram_samples(after),
                    "deltas": deltas,
                },
                "summary": summary,
            }
            result["passes"].append(pass_rec)
            total_prompt_tokens += pass_total_tokens
            total_completion_tokens += pass_total_completion
            total_elapsed += elapsed_s
            total_requests += len(selected)
            total_retries += pass_retries[0]
            all_latencies.extend(latencies)
            for key, value in deltas.items():
                combined_deltas[key] = combined_deltas.get(key, 0.0) + value
            last_after = after
            print(f"pass={pass_no} role={role} prompts={len(selected)} "
                  f"tokens={pass_total_tokens} hit_rate="
                  f"{'n/a' if summary.get('hit_rate') is None else format(summary['hit_rate'] * 100, '.2f') + '%'} "
                  f"misses={summary.get('misses')} disk_GiB={summary.get('disk_gib', 0):.2f} "
                  f"lookups/tok={guard['lookups_per_prompt_token']:.2f} "
                  f"vs_fill={coverage_vs_fill:.3f} valid={guard['valid']} "
                  f"tok/s={pass_rec['prompt_tokens_per_s']:.0f} "
                  f"lat_ms={pass_rec['latency_ms']['mean_ms']:.0f} elapsed_s={elapsed_s:.1f}",
                  flush=True)
            if not guard["valid"]:
                print(f"WARNING: pass={pass_no} role={role} flagged invalid: "
                      + "; ".join(guard["reasons"]), file=sys.stderr, flush=True)
        result["requests"].update({
            "prompts_sent": total_requests,
            "prompt_tokens_total": total_prompt_tokens,
            "completion_tokens_total": total_completion_tokens,
            "elapsed_s": total_elapsed,
            "retries": total_retries,
            "latency_ms": latency_summary(all_latencies),
            "prompt_tokens_per_s": (total_prompt_tokens / total_elapsed) if total_elapsed else None,
            "aggregate_tokens_per_s": ((total_prompt_tokens + total_completion_tokens) / total_elapsed)
            if total_elapsed else None,
            "completion_tokens_per_s": (total_completion_tokens / total_elapsed)
            if total_elapsed else None,
        })
        result["summary"] = summary_from_deltas(
            combined_deltas, last_after, total_elapsed, total_prompt_tokens)
        all_valid = all(p["lookup_guard"]["valid"] for p in result["passes"])
        result["valid"] = all_valid
        result["validation"] = {
            "min_lookups_per_token": args.min_lookups_per_token,
            "min_steady_coverage_vs_fill": args.min_steady_coverage,
            "all_valid": all_valid,
            "pass_lookup_ratios": [{
                "pass": p["pass"],
                "role": p["role"],
                "lookups_per_prompt_token": p["lookups_per_prompt_token"],
                "row_lookups_per_prompt_token": p["row_lookups_per_prompt_token"],
                "disk_reads_per_prompt_token": p["disk_reads_per_prompt_token"],
                "lookup_source": p["lookup_source"],
                "lookup_ratio_vs_fill": p["lookup_ratio_vs_fill"],
                "valid": p["valid"],
                "reasons": p["lookup_guard"]["reasons"],
            } for p in result["passes"]],
        }
        result["ok"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _record_environment(result, args, out_path)
        write_result()
    if result["ok"]:
        s = result["summary"]
        r = result["requests"]
        rate = "n/a" if s.get("hit_rate") is None else f"{s['hit_rate'] * 100:.2f}%"
        ratios = [f"pass{p['pass']}={p['lookups_per_prompt_token']:.2f}"
                  for p in result["validation"]["pass_lookup_ratios"]]
        print(f"ok leg={args.leg} valid={result['valid']} passes={args.passes} "
              f"prompts={r.get('prompts_sent')} "
              f"tokens={r.get('prompt_tokens_total')} hit_rate={rate} "
              f"misses={s.get('misses')} evictions={s.get('evictions')} "
              f"lookups_per_token=[{','.join(ratios)}] "
              f"elapsed_s={r.get('elapsed_s'):.1f}")
        return 0
    print(f"FAILED: {result['error']}", file=sys.stderr)
    return 1


def _fmt(value, fmt: str) -> str:
    return format(value, fmt) if isinstance(value, (int, float)) else ""


def _pass_lookup_ratio(p: dict, allow_disk_fallback: bool = True) -> float | None:
    s = p.get("summary") or {}
    tokens = p.get("prompt_tokens_total") or 0
    if not tokens:
        return None
    if isinstance(p.get("lookups_per_prompt_token"), (int, float)):
        return float(p["lookups_per_prompt_token"])
    lookups, _source = effective_lookups_from_summary(s, allow_disk_fallback)
    return lookups / tokens


def compare_results(paths: list[str]) -> int:
    loaded = [(p, json.loads(Path(p).read_text(encoding="utf-8"))) for p in paths]

    def cache_gib(item):
        try:
            return parse_cache_size_gib(item[1].get("cache_size", "0"))
        except Exception:
            return float("inf")

    loaded.sort(key=lambda item: (cache_gib(item), item[1].get("leg") or Path(item[0]).stem))
    results = [r for _, r in loaded]
    schedule_fields = ("schedule_version", "passes", "fill_prompts", "steady_prompts",
                       "fill_checksum", "steady_source_checksum", "steady_checksum",
                       "steady_derivation", "steady_segments", "steady_marker_version")
    schedules = set()
    schedule_ok = True
    for r in results:
        sched = r.get("schedule") or {}
        signature = json.dumps({k: sched.get(k) for k in schedule_fields}, sort_keys=True)
        schedules.add(signature)
        if not r.get("ok"):
            schedule_ok = False
    if len(schedules) > 1:
        print("WARNING: schedule differs across legs; delta is not cache size alone")
        schedule_ok = False
    baseline = None
    for r in results:
        try:
            if parse_cache_size_gib(r.get("cache_size", "0")) == 0:
                baseline = r
                break
        except Exception:
            continue
    base_rates: dict[int, float | None] = {}
    if baseline is not None:
        base_zero = parse_cache_size_gib(baseline.get("cache_size", "0")) == 0
        for p in baseline.get("passes") or []:
            rate = (p.get("summary") or {}).get("hit_rate")
            # A 0-cache leg disables the row cache, so its counters stay zero and
            # hit_rate is undefined; normalize it to 0% for marginal deltas.
            base_rates[p.get("pass")] = 0.0 if rate is None and base_zero else rate
    cols = ["leg", "cache", "pass", "role", "prompts", "tokens", "hits", "misses",
            "miss/tok", "lookups/tok", "vs_fill", "valid", "hit_rate", "d_rate_0",
            "gain/GiB", "evictions", "rows res/cap", "disk_reads", "disk_GiB", "wait_s",
            "IOPS", "MiB/s", "lat_ms", "tok/s"]
    print("| " + " | ".join(cols) + " |")
    print("|" + "|".join("---" for _ in cols) + "|")
    token_signatures: dict[object, set[object]] = {}
    prompt_signatures: dict[object, set[object]] = {}
    for path, r in loaded:
        leg = str(r.get("leg") or Path(path).stem)
        cache_label = str(r.get("cache_size") or "")
        try:
            gib = parse_cache_size_gib(cache_label)
        except Exception:
            gib = None
        allow_disk_fallback = (gib is None or gib == 0)
        passes = r.get("passes") or []
        fill_ratio = None
        for p in passes:
            if str(p.get("role") or "") == "fill" or p.get("pass") == 1:
                fill_ratio = _pass_lookup_ratio(p, allow_disk_fallback)
                break
        for p in passes:
            s = p.get("summary") or {}
            rate = s.get("hit_rate")
            base = base_rates.get(p.get("pass"))
            delta = (rate - base) if rate is not None and base is not None else None
            gain = (delta / gib) if delta is not None and gib and gib > 0 else None
            ratio = _pass_lookup_ratio(p, allow_disk_fallback)
            if p.get("lookup_source") == "disk_reads_fallback" and not allow_disk_fallback:
                ratio = 0.0
            is_fill = str(p.get("role") or "") == "fill" or p.get("pass") == 1
            coverage = p.get("lookup_ratio_vs_fill")
            if coverage is None and ratio is not None:
                if is_fill:
                    coverage = 1.0
                elif fill_ratio and fill_ratio > 0:
                    coverage = ratio / fill_ratio
            invalid_reasons: list[str] = []
            if ratio is None or ratio < MIN_LOOKUPS_PER_TOKEN:
                invalid_reasons.append(
                    f"lookups/token {ratio if ratio is not None else 'n/a'} < "
                    f"{MIN_LOOKUPS_PER_TOKEN}")
            if not is_fill and (coverage is None or coverage < MIN_STEADY_COVERAGE_VS_FILL):
                invalid_reasons.append(
                    f"lookup coverage vs fill {coverage if coverage is not None else 'n/a'} < "
                    f"{MIN_STEADY_COVERAGE_VS_FILL}")
            stored_valid = p.get("valid")
            valid = (not invalid_reasons) and (stored_valid is not False)
            if not valid:
                if p.get("lookup_guard", {}).get("reasons"):
                    invalid_reasons = list(p["lookup_guard"]["reasons"])
                print(f"WARNING: INVALID {leg} pass={p.get('pass')} role={p.get('role')} "
                      f"lookups/token={_fmt(ratio, '.3f')} vs_fill={_fmt(coverage, '.3f')} "
                      f"({'; '.join(invalid_reasons) or 'flagged by result'}); "
                      f"cannot be presented as steady state")
                schedule_ok = False
            token_signatures.setdefault(p.get("pass"), set()).add(p.get("prompt_tokens_sha256"))
            prompt_signatures.setdefault(p.get("pass"), set()).add(p.get("prompts_checksum"))
            rows = (f"{int(s['row_cache_resident_rows_after'])}/{int(s['row_cache_capacity_rows_after'])}"
                    if s.get("row_cache_capacity_rows_after") is not None else "")
            lat = (p.get("latency_ms") or {}).get("mean_ms")
            row = [
                leg, cache_label, str(p.get("pass")), str(p.get("role") or ""),
                str(p.get("prompts")), str(p.get("prompt_tokens_total")),
                str(int(s["hits"])) if s.get("hits") is not None else "",
                str(int(s["misses"])) if s.get("misses") is not None else "",
                _fmt(s.get("misses_per_prompt_token"), ".3f"),
                _fmt(ratio, ".3f"),
                f"{coverage:.3f}x" if isinstance(coverage, (int, float)) else "",
                "yes" if valid else "INVALID",
                f"{rate * 100:.3f}%" if rate is not None else "n/a",
                f"{delta * 100:+.3f}%" if delta is not None else "n/a",
                _fmt(gain, ".4f") if gain is not None else "n/a",
                str(int(s["evictions"])) if s.get("evictions") is not None else "",
                rows,
                str(int(s["disk_reads"])) if s.get("disk_reads") is not None else "",
                _fmt(s.get("disk_gib"), ".4f"),
                _fmt(s.get("disk_wait_s"), ".3f"),
                _fmt(s.get("disk_iops"), ".1f"),
                _fmt(s.get("disk_mib_per_s"), ".2f"),
                _fmt(lat, ".1f"),
                _fmt(p.get("prompt_tokens_per_s"), ".0f"),
            ]
            print("| " + " | ".join(row) + " |")
    if any(len(sigs) > 1 for sigs in token_signatures.values()):
        print("WARNING: server tokenization differs across legs (prompt_tokens_sha256 mismatch)")
        schedule_ok = False
    if any(len(sigs) > 1 for sigs in prompt_signatures.values()):
        print("WARNING: prompt lists differ across legs (prompts_checksum mismatch)")
        schedule_ok = False
    return 0 if schedule_ok else 1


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
    p_run.add_argument("--passes", type=int, default=2)
    p_run.add_argument("--fill-prompts", type=int, default=1536)
    p_run.add_argument("--steady-prompts", type=int, default=128)
    p_run.add_argument("--min-lookups-per-token", type=float,
                       default=MIN_LOOKUPS_PER_TOKEN,
                       help="flag a pass invalid below this effective Engram lookup rate")
    p_run.add_argument("--min-steady-coverage", type=float,
                       default=MIN_STEADY_COVERAGE_VS_FILL,
                       help="flag a steady pass invalid below this fraction of fill lookups")
    p_run.add_argument("--engine-log", help="engine run/launch log for KV evidence "
                       "(default: <out dir>/run.log or launch.log)")
    p_run.add_argument("--mem-series-dir", help="directory holding mem-series-*.csv "
                       "(default: $HOME/benchmarks/$ARM_WINDOW)")
    p_run.add_argument("--mem-series-hosts", help="comma-separated rank hosts whose local "
                       "mem-series/trigger files are collected into --mem-series-dir")
    p_run.add_argument("--mem-series-remote-dir", help="rank-local window dir holding "
                       "mem-series-<host>.csv and mem-stop-trigger-<host>")
    p_run.add_argument("--floor-per-host", help="host:floor_kib[,host:floor_kib] production "
                       "floors computed per rank from MemTotal")
    p_run.add_argument("--floor-kib", type=int, default=None,
                       help="guard floor actually passed to TP4_FLOOR_KB (0 disables only "
                            "the low-memory trigger for an explicit below-floor leg)")
    p_run.add_argument("--below-floor-expected", action="store_true",
                       help="document that this capability leg is expected below the "
                            "production floor (14-16 GiB); swap/OOM checks stay armed")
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

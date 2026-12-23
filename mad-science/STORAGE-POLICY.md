# Storage policy — the fleet caches, a per-node budget, and the reclaim list

**Status:** positions taken 2026-10-15 (read-only pass; nothing reclaimed by the author). Every number
here was measured on the nodes on that date and is reproducible with the command beside it. Supersedes
the 2026-10-14 figures in the register, which predate the reclaim that followed them.

Scope: the three open `[storage]` items of the register — the fleet runtime-cache position
(§"Node hygiene"), the per-node cache budget and its enforcement, and the Qwen3.8-27B "same model,
three packs" consolidation. Node labels are `.30`–`.35`; the two worker nodes that are free for
benchmarking are `.34`/`.35`; `.30` is the head.

Evidence vocabulary: **VERIFIED** = read from a primary artifact or measured on the nodes;
**INFERENCE** = derived from measurements, stated as such.

---

## Contents

- [1. What the runtime cache is, and how sparkrun prunes it](#1-what-the-runtime-cache-is-and-how-sparkrun-prunes-it)
  - [There is a prune path, and it is two paths](#there-is-a-prune-path-and-it-is-two-paths)
  - [Why the register thought the DS4 trees could not be split](#why-the-register-thought-the-ds4-trees-could-not-be-split)
  - [VERIFIED: which tree belongs to which recipe](#verified-which-tree-belongs-to-which-recipe)
  - [2026-10-17 — the Engram dedup moves arm 5's key](#2026-10-17--the-engram-dedup-moves-arm-5s-key)
  - [The fleet runtime-cache, measured 2026-10-15](#the-fleet-runtime-cache-measured-2026-10-15)
  - [The position](#the-position)
- [2. Reclaim list — absolute paths, sizes, provenance](#2-reclaim-list--absolute-paths-sizes-provenance)
  - [Executed 2026-10-16 — the reclaim above, applied](#executed-2026-10-16--the-reclaim-above-applied)
- [3. Per-node cache budget, and what enforces it](#3-per-node-cache-budget-and-what-enforces-it)
  - [What the nodes actually hold (measured 2026-10-15)](#what-the-nodes-actually-hold-measured-2026-10-15)
  - [A retired repo id that is not free: incoai/Qwen3.8-27B-DFlash2 on .30, .32, .35 — reclaim](#a-retired-repo-id-that-is-not-free-incoaiqwen38-27b-dflash2-on-30-32-35--reclaim)
  - [The budget](#the-budget)
  - [Enforcement — the mechanism this repo can actually hold](#enforcement--the-mechanism-this-repo-can-actually-hold)
  - [Reclaim list for this policy (the census-backed set)](#reclaim-list-for-this-policy-the-census-backed-set)
- [4. Qwen3.8-27B "same model, three packs": license verdict, and no sidecar](#4-qwen38-27b-same-model-three-packs-license-verdict-and-no-sidecar)
  - [License, read from the primary artifacts (2026-10-15)](#license-read-from-the-primary-artifacts-2026-10-15)
  - [Recommendation: keep the full exports — a sidecar is not available](#recommendation-keep-the-full-exports--a-sidecar-is-not-available)
- [5. Owner decisions (2026-10-16)](#5-owner-decisions-2026-10-16)
- [Evidence](#evidence)

## 1. What the runtime cache is, and how sparkrun prunes it

`${WOPR_USER_CACHE}/sparkrun/runtime-cache/` (i.e. `$HOME/.cache/sparkrun/runtime-cache/` on each
node) holds compiled/autotuned artifacts — torch.compile, Inductor, Triton, FlashInfer, TRT-LLM
autotuner — so a relaunch skips minutes of recompilation. The leaf is **not** a model name; sparkrun
derives it (`sparkrun/core/runtime_cache.py`, installed 0.4.0-alpha+gcd21f80):

```
leaf = <root>/<family>/[<image_key>/]<model_key>
model_key = sanitize_key_component(model)[:48] + "-" + sha256("<model>@<model_revision>")[:8]
```

`model_key` is `core/runtime_cache.py:193-205` and `sanitize_key_component` is `:162-180`
(`/`→`__`, everything outside `[A-Za-z0-9._-]`→`-`, runs collapsed, ends stripped, **truncated to 48
chars**, stripped again); `build_runtime_cache_mounts` assembles the leaf at `:373-401`. Because the
suffix folds in the pinned revision, **the 8-hex suffix is the identity**. `key_by_image` is off for
every runtime we ship except TRT-LLM, so our leaves are two deep: `<family>/<model_key>`.

### There is a prune path, and it is two paths

| path | when | what it will remove |
|---|---|---|
| launch-time sibling sweep | every launch | siblings of *this* launch's leaf, under the same family, whose `.sparkrun-last-used` marker is older than `runtime_cache.prune.max_age_days` (default **30**) |
| `sparkrun setup prune-runtime-cache` | manually | every runtime family under the root, `-mindepth 2 -maxdepth 3`, same marker test; `--older-than N`, `--all` (ignore the cutoff), `--dry-run` (report per-tree sizes, remove nothing) |

VERIFIED by running it, not by reading it. `sparkrun setup prune-runtime-cache --help` on the head
(2026-10-15):

> `'sparkrun run' already sweeps the trees it can see on every launch (disable with`
> `'runtime_cache.prune.enabled: false').  This is the manual sweep, for reclaiming space without`
> `launching something — and the only way to clear trees for a model or image you no longer run at all.`

Both paths age by the **marker file, never by directory mtime** (`core/runtime_cache.py:88-92`: a warm
tree that is only read never looks different to mtime), and both are generated by
`orchestration/runtime_cache.py:45-99` (`_prune_stanza`, which refuses any root shallower than
`_MIN_PRUNE_DEPTH` = 3 segments). Two consequences worth knowing before you rely on them:

- **A tree with no marker is invisible to both sweeps.** `[ -f "$_marker" ] || continue` — so
  "sparkrun will get round to it" is false for anything sparkrun did not stamp.
- **Nothing is pinned in this cache.** `sparkrun model-cache pin` protects the *manifest artifact*
  cache (`sparkrun model-cache list|inspect|prune|pin|…`), a different tree; the runtime cache has no
  pin concept, only the marker and `prune_max_age_days`.

Demonstrations, in order of cost:

```sh
# 1. the age cutoff really is 30 days: nothing on the head is that old
sparkrun setup prune-runtime-cache --hosts <head> --dry-run          # -> "Nothing to prune."
# 2. the full inventory, sizes, nothing removed
sparkrun setup prune-runtime-cache --hosts .30,.31,.32,.33,.34,.35 --all --dry-run
#    -> "Would remove 98 tree(s), 2550.4 GB."   (receipt: .scratch/storage/prune-dryrun-all-20261015.txt)
```

### Why the register thought the DS4 trees could not be split

The register says the three `deepseek-ai/DeepSeek-V4.1-Flash-*` trees "cannot be split live-vs-stale
from the docs alone". **The `modlogs/` rule in AGENTS.md cannot split them, and the key can.** Measured
on the head: `…-11826f49` (the recipe's current pin) and `…-9a74d993` (the same model with an *empty*
`model_revision`) both carry `modlogs/dsv41-sglang-overlay.log` and the *same mod set*; only
`…-db95f94c` has no `modlogs/` at all. A mod-set test therefore calls two of three "the ds4 lane" and
says nothing about which is current. The key settles it: recompute `model_key(model, model_revision)`
for every recipe and compare with the directory suffix.

That recomputation is now a tool, so it is not re-derived by hand next time:

```sh
uv run python -B tools/cache-audit.py --selftest                          # offline, no cluster
uv run python -B tools/cache-audit.py --census .scratch/storage/prune-dryrun-all-20261015.txt \
    --census .scratch/storage/runtime-cache-census-20261015.txt --budget-gb 500
```

`tools/cache-audit.py` re-implements sparkrun's key derivation (with the 48-char cap, which is
load-bearing: the AEON arm's leaf is `…-AEON-ULTIMATE-UNCENSO-b9f737e7`), reads both census shapes, and
labels every tree `live` (a shipped recipe produces the key), `retired` (only an `attic/` arm does) or
`STALE` (nothing does). It deletes nothing and never calls a tree stale on recency.

### VERIFIED: which tree belongs to which recipe

`model_key(model, model_revision)`, printed by the installed sparkrun for each `model_revision` the
tree could have been launched with:

| leaf suffix | `model@revision` that hashes to it | recipe | verdict |
|---|---|---|---|
| `deepseek-ai__DeepSeek-V4.1-Flash-11826f49` | `deepseek-ai/DeepSeek-V4.1-Flash@5254448103b6254fc646dacbca1cbbf20e9216c1` | `recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml` (the current pin) | **live** |
| `deepseek-ai__DeepSeek-V4.1-Flash-9a74d993` | `deepseek-ai/DeepSeek-V4.1-Flash@` (**empty revision**) | none — the knapcio arm before the pin landed 2026-10-14 | **stale** |
| `deepseek-ai__DeepSeek-V4.1-Flash-db95f94c` | `deepseek-ai/DeepSeek-V4.1-Flash@fb2764a5cf321eaa5070ca8f9e892818f477c16d` | none — this is the *image's baked* revision, which the lane explicitly decided not to serve (`attic/ds4/AGENTS.md` §5) | **stale** |
| `littlecedar__DeepSeek-V4.1-Flash-EXL3-2.9bpw-wit-2bd42ac5` | `littlecedar/DeepSeek-V4.1-Flash-EXL3-2.9bpw-with-engram@` | `recipes/ds4/deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml` | **live** |
| `Mia-AiLab__DeepSeek-V4.1-Flash-EXL3-2.9bpw-a54d5c5d` | `Mia-AiLab/DeepSeek-V4.1-Flash-EXL3-2.9bpw@64ba41b6c916a587db06eae2e19b7845f7be6e6b` | `recipes/cybersec/deepseek-v4.1-flash-abliterated-cyber-tp2-tensorfold-sglang.yaml` (cybersec arm 5) | **live** |

So the Mia-AiLab trees back arm 5 as the register suspected, and they are **not** reclaimable; the two
same-model leftovers are the pre-pin and the baked-revision keys. Note also that `.35` holds *only*
`9a74d993` (never the live knapcio key) — the node has a stale DS4 lobe and no current one.

### 2026-10-17 — the Engram dedup moves arm 5's key

The table above is the 2026-10-15 measurement, left as measured; this section records what the Engram
dedup changed. The Mia leaf is now **stale**: cybersec arm 5 grafts from the combined
`littlecedar/DeepSeek-V4.1-Flash-EXL3-2.9bpw-with-engram` pack and reads the tables from it via
`--stock-model`, so no shipped recipe produces `Mia-AiLab__…-a54d5c5d`; it is reclaimable once its
marker passes the 72 h rule (the trees were already removed on `.32`/`.33`, both 1.6 T → 1.3 T used).

Arm 5's new leaf is `littlecedar__DeepSeek-V4.1-Flash-EXL3-2.9bpw-wit-4e17d34c` =
`littlecedar/…-with-engram@48afcd1c4f2d73594d9d496b9f7bbb4559ddb9e8` — a **second leaf beside** the
unpinned `…-2bd42ac5` the ds4 TP=2 arm still uses. The ds4 arm has an open TODO to pin the same SHA,
which would merge the two keys; TensorFold unlinks every other rank/world key in the directory it
writes to, so a shared rank-cache dir would make the two arms evict each other and re-pay the
~330 s cold write on every switch — the launcher keeps one cache per served tree instead
(`rank_cache_dir()` in `mods/tensorfold-dsv41-launcher/launcher.py`).

The 1017 trial's leaf (`LibertAIDAI__…@c178a012…`) is deliberately named by no recipe, so it reads
STALE by construction and the 72 h rule is what protects it while the owner's adoption decision is open
(~385 GB/node on `.34`/`.35`).

**Where those two caches actually sit (verified on `.34`+`.35`, 2026-10-17).** `rank_cache_dir()` keys
the directory by the *served tree*, so both ~106 GiB files are reachable exactly where the launcher
looks, and `refs/main` of the combined pack still resolves to `48afcd1c4f2d73594d9d496b9f7bbb4559ddb9e8`,
which is the tag the ds4 arm's served snapshot produces:

| node paths | file |
|---|---|
| `<…-2bd42ac5>/tensorfold/rank-cache/48afcd1c4f2d73594d9d496b9f7bbb4559ddb9e8/` | `rank0of2-11007d0aaa3f0961a93a.bin` (.34) / `rank1of2-deacdace7b82bb3b1e8d.bin` (.35), 106,120,462,823 B, mtime Oct 7 05:26 |
| `<…-4e17d34c>/tensorfold/rank-cache/dsv41-ablit/` | `rank0of2-50cbbba13afcf8991af9.bin` (.34) / `rank1of2-b9f21cc2b4530de4ddb5.bin` (.35), 106,120,890,008 B, mtime Oct 17 18:42 |

Both `nlink=1` — moved, not re-copied — so the per-tree key cost no warm cache. **Its cost is
accumulation:** TensorFold's GC (`weights.py:140`) unlinks other rank/world keys only inside the
directory it writes to, so a re-pin strands the previous tag's ~106 GiB file — prune
`rank-cache/<old-snapshot-hash>/` on each node by hand; nothing reclaims it automatically.

**Verification hook.** The engine logs the file it used —
`[tensorfold] rank 0: rank cache reading /cache/runtime/tensorfold/rank-cache/rank0of2-11007d0aaa3f0961a93a.bin`
in the pre-change logs (`~/benchmarks/ds4-vision-20261017/boot.log:85`, untagged, i.e. that boot predates the
per-tree key) — so the next boot of either arm is the receipt for the tagged layout: `reading
…/rank-cache/48afcd1c…/rank0of2-11007d0a….bin` means the transplanted cache was hit, a `writing` line means
the tag missed it. Until that line exists the per-tree key is implemented, test-covered
(`test_rank_cache_is_per_served_tree`) and source-cited (`weights.py:115-140`), but not observed on hardware.
The tag itself is settled without a boot: the rendered argv in three TP=2 receipts carries `--model
/cache/huggingface/hub/models--littlecedar--…-with-engram/snapshots/48afcd1c4f2d73594d9d496b9f7bbb4559ddb9e8`
(`ds4-vision-20261017/boot.log:49`), so the ds4 arm's tag is that hash — not the runtime-cache leaf's
`littlecedar__…-2bd42ac5`, which is the directory `/cache/runtime` is mounted from.

The two arms cost one combined pack (386 GB) plus arm 5's 119 GiB graft per node (measured 2026-10-17).

### The fleet runtime-cache, measured 2026-10-15

| node | runtime-cache | trees | stale | reclaimable now |
|---|---:|---:|---:|---:|
| `.30` | 239.7 GB | 13 | 3 | 94.9 GB |
| `.31` | 194.3 GB | 13 | 2 | 94.8 GB |
| `.32` | 734.8 GB | 14 | 2 | 94.8 GB |
| `.33` | 732.1 GB | 13 | 2 | 94.8 GB |
| `.34` | 398.3 GB | 25 | 3 | 94.9 GB |
| `.35` | 300.1 GB | 21 | 3 | 95.0 GB |

Fleet total **2.54 TiB**, against the register's "~3.1 TB" — the 2026-10-14 sweep took the difference
(the register's own note records ~604 GB of retired-variant material). Free space at census time:
`.30` 1.4 T, `.31` 2.6 T, `.32` 1.6 T, `.33` 1.6 T, `.34` 1.9 T, `.35` 1.8 T of a 3.7 TB NVMe.

**Unit note.** Two scales meet in these tables, and they are not interchangeable:

- The runtime-cache and reclaim figures are `du -sk` / sparkrun's own receipt: **binary** units wearing
  the label those tools print (`du -sh` and the receipt both divide by 1024³ and say `GB`), so
  "94.8 GB" above is 94.8 GiB and is the same figure, byte for byte, as the receipt it came from.
- The HF-cache figures come from `hf cache ls`, which is **decimal**: verified 2026-10-15 on `.31`,
  `models--jzinno--Ornith-1.5-35B-A3B-DFlash2` measures 1 053 161 310 logical bytes and `hf cache ls`
  prints `1.1G` for it (1.053 GB decimal / 0.98 GiB). So the HF column overstates the same disk by ~7 %
  relative to the runtime-cache column.

Neither changes a budget judgement here, but a reader comparing an HF-cache figure against a Hub page
(different again) or against a `du` figure must not do it silently — and the `.scratch/storage/`
receipts preserve each number in the unit its own tool printed.

### The position

1. **Keep using the runtime cache.** It is a cache, so every tree is disposable, but the sweep only
   reaches marked, 30-day-old trees, and a cold rebuild of a 100 GB lobe costs real minutes. Deleting
   live trees to save disk on nodes with 1.4–2.6 TB free buys nothing.
2. **Triage by leaf key, not by name and not by `modlogs/`.** Recompute `model_key` from the recipes
   (`tools/cache-audit.py`) and treat a key no shipped recipe and no `attic/` arm produces as stale
   material. Keep the AGENTS.md marker rule as the recency gate on top of that, never instead of it.
3. **The two DS4 leftovers are the reclaim set** (§2). Everything else keyed-large in the fleet maps
   to a shipped arm.
4. **Check the cutoff's unit before trusting a sweep number.** `--older-than` is in **days**
   (`find "$_marker" -mtime +N`; `cli/_setup/_commands.py:2066`, `orchestration/runtime_cache.py:124`),
   so the 30-day default matches only markers ~31+ days old and reaches *none* of §2's 113 h/283 h set.
   The < 1 GB retired trees can wait for that default; every §2 row needs a cutoff below its own age —
   `--older-than 3` reaches the 113 h and 283 h markers alike and still spares the 44 h warm lobes.
   `tools/cache-audit.py` now derives that cutoff per tree instead of printing the default.

---

## 2. Reclaim list — absolute paths, sizes, provenance

All rows are **key-verified stale** (no shipped recipe, no `attic/` arm produces the leaf) and
provenance-checked against the marker age. Paths are
`<node>:$HOME/.cache/sparkrun/runtime-cache/<family>/<leaf>`; the command shown is sparkrun's own
guarded sweep, which re-checks the age it is given and needs the node idle.

| node | path (under `$HOME/.cache/sparkrun/runtime-cache/`) | size | marker (= last use) | action |
|---|---|---:|---|---|
| `.30` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-db95f94c` | 94.8 GB | 2026-10-10 13:59 (113 h) | sweep `--older-than 3` |
| `.31` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-db95f94c` | 94.8 GB | 2026-10-10 13:59 | sweep |
| `.32` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-db95f94c` | 94.8 GB | 2026-10-10 13:59 | sweep |
| `.33` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-db95f94c` | 94.8 GB | 2026-10-10 13:59 | sweep |
| `.34` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-db95f94c` | 47.2 GB | **none — both sweeps skip it** | `rm -rf` the absolute path, node idle |
| `.35` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-9a74d993` | 94.9 GB | 2026-10-03 14:09 (283 h) | sweep |
| `.34` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-9a74d993` | 94.9 GB | 2026-10-03 14:09 | sweep |
| `.30` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-9a74d993` | 47.7 GB | 2026-10-13 11:13 (**44 h**) | after 2026-10-16 11:13 |
| `.31` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-9a74d993` | 47.7 GB | 2026-10-13 11:13 | after 2026-10-16 11:13 |
| `.32` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-9a74d993` | 142.1 GB | 2026-10-13 11:13 | after 2026-10-16 11:13 |
| `.33` | `sglang/deepseek-ai__DeepSeek-V4.1-Flash-9a74d993` | 142.1 GB | 2026-10-13 11:13 | after 2026-10-16 11:13 |

**Reclaimable today: 616.8 GB** — 569.6 GB through sparkrun's own sweep **with `--older-than 3`**
(the flag is a day count: the 30-day default would reach none of these markers, and `--older-than 7`
would miss the 113 h rows) plus the 47.2 GB `.34` lobe, which has no marker and so needs a
hand-removal. That is
`db95f94c` on five nodes plus `9a74d993` on `.34`/`.35`.

The four `9a74d993` lobes stamped 2026-10-13 11:13 are **superseded but warm**: no future launch can
re-stamp them (the arm now pins a revision, so it keys to `11826f49`), which makes them stale *material*
today, but the AGENTS.md rule says a tree touched inside ~72 h is in use, so the timing is the owner's
call rather than something to re-derive. From 2026-10-16 11:13 they add **379.6 GB** (`.30` 47.67,
`.31` 47.67, `.32` 142.08, `.33` 142.08 GiB, re-measured 2026-10-15) for a fleet total of
**996.4 GB**. 2026-10-16 11:13 is the 72 h *convention*, but **the tool's own test does not reach them
there**: `--older-than N` arrives as `find "$_marker" -mtime +N`, which fires only when the truncated
age in days *exceeds* N, so a marker stamped 2026-10-13T11:13 (3 days) matches `--older-than 2` and is
untouched by `--older-than 3` until 2026-10-17T11:13 (probe: `touch -d '2026-10-13 11:13' m; find .
-name m -mtime +2` matches, `+3` does not). Taking them now is therefore a cutoff choice, not a wait —
which is what owner Q2 asks.

Small stale trees, swept on the same pass and left to the 30-day rule (all < 1 GB, listed so the next
auditor does not have to redo the key mapping): `IFM__K2-Horizon-0.9B-8e4ab383` (`.34`, 0.3 GB — the
0.9B arm now pins `383cb663…`, which is the separate live `6e723437` lobe),
`Aleph-Alpha__Kolibri-1-647e65d7` (`.35`, 0.1 GB — the shipped arm keys to `ccd657bc`),
`Qwen__Qwen3-VL-Embedding-8B-4d3701de` (`.30`, `.35`, 0.2 GB total — the *unshipped* stock 8B BF16
tier; the shipped encoder is `gonuit/…-AWQ-4bit`).

**Do not touch:** `…-11826f49` (knapcio pin), `…-2bd42ac5` (TensorFold TP=2 pin), `…-a54d5c5d`
(cybersec arm 5 pin — 298.4 GB on `.32`, 295.9 GB on `.33`, and the largest single lobe in the fleet),
and every tree whose leaf maps to a shipped recipe.

### Executed 2026-10-16 — the reclaim above, applied

Owner Q2 ("take them now") was executed the same day, by absolute path rather than through the sweep:
the sweep's own `--older-than 2` would have taken **30 trees / 968.7 GB**, including ornith, RadixArk
and IFM leaves whose keys a *shipped* recipe still produces — a cache those arms would have had to
rebuild. Every tree below was removed after confirming no running container mounts it (the live TP=4
job mounts only its own `…-11826f49` leaf, so siblings are always safe). Every tree is `red`-owned, so
no `sudo` was needed. Receipt and full log: `head:~/benchmarks/storage-20261016/prune-20261016.log`,
script `prune_stale_leaves.sh` beside it.

| node | removed | freed |
|---|---|---:|
| `.30` | `9a74d993` 48.8 GB, `db95f94c` 97.1 GB | 145.9 GB |
| `.31` | `9a74d993` 48.8 GB, `db95f94c` 97.1 GB | 145.9 GB |
| `.32` | `9a74d993` 145.5 GB, `db95f94c` 97.1 GB, `ca6f25af` 103.4 GB | 346.0 GB |
| `.33` | `9a74d993` 145.5 GB, `db95f94c` 97.1 GB, `ca6f25af` 103.4 GB | 346.0 GB |
| `.34` | `9a74d993` 97.1 GB, `db95f94c` 48.3 GB (no marker), `ca6f25af` 51.8 GB | 197.2 GB |
| `.35` | `9a74d993` 97.1 GB, `ca6f25af` 51.8 GB | 148.9 GB |

**≈ 1.30 TB freed.** Runtime-cache measured after: `.30` 99.3, `.31` 52.8, `.32` 406.2, `.33` 403.4,
`.34` 210.5, `.35` 158.2 GB — `.32`/`.33` are back inside the §3 0.5 TB cap (they breached at
734.8/732.1 GB on 2026-10-15). `.30`–`.34` each keep exactly one `deepseek-ai__DeepSeek-V4.1-Flash`
tree, `…-11826f49` — the live job's.

**A row this §2 list was missing: `local-inference-lab__Qwen3.8-Flash-Next-NVFP4-ca6f25af`** (`.32`,
`.33` 103.4 GB each; `.34` 51.8 GB). It is the leaf of the labquant model with **no** `model_revision`
— the same unpinned-leaf shape as `9a74d993` — and both shipped labquant recipes now pin `6c01ac37…`,
which keys `…-8eb59bfe`. Removed on that reasoning; the `revision:`-keyed `attic/qwen4/arms/*.yaml`
arms that would still key it carry the banned top-level key (absorbed into `runtime_config`, doing
nothing), so reviving one costs a recompile, never correctness — the runtime cache is hygiene, by the
module's own docstring.

**Key mapping used** (sparkrun's own `sparkrun.core.runtime_cache.model_key`, run on the head —
`sanitize(model) + "-" + sha256("<model>@<revision>")[:8]`): `deepseek-ai/DeepSeek-V4.1-Flash` @
`5254448103…` → `…-11826f49` (**live**, the running TP=4 job's leaf); @ *no revision* → `…-9a74d993`;
`local-inference-lab/Qwen3.8-Flash-Next-NVFP4` @ `6c01ac37…` → `…-8eb59bfe`; @ *no revision* →
`…-ca6f25af`. Derive the leaf from that function before deleting anything here.

### Executed 2026-12-20 — unpaired-bytes refusal cleared

`item-8fe415379b97` could not admit
`local-inference-lab/Qwen3.8-Flash-Next-NVFP4` @
`c7905098299b9db92f4fa6814759be6e609632f7` (110,091,566,076 bytes) because the
ledger recorded zero unpaired bytes. The head and nodes reclaimed retired and
superseded runtime caches and unreferenced Docker images without touching live
arms or `preauthorized` caches, and the factory recorded every removal with a
measured `df -B1` delta:

| receipt | subject | freed bytes |
|---|---|---:|
| `retire:xing4.1-preview-285b-a17b-nvfp4-tp4-sglang@2780250c8170511fff212e3506420bd08f68712e` | `XingChen-AGI/Xing4.1-Preview-NVFP4` | 184,173,985,792 |
| `reclaim-20261220-sparkarena-dsv41-flare` | `sparkarena/DeepSeek-V4.1-Flash-1214-FLARE` | 244,842,496 |
| `reclaim-20261220-images-spark-383f` | `docker-images/spark-383f` | 77,804,113,920 |
| `reclaim-20261220-runtime-spark-ec1d` | `sparkrun-runtime/spark-ec1d` | 41,823,944,704 |
| `reclaim-20261220-images-spark-41e1` | `docker-images/spark-41e1` | 45,056 |
| `reclaim-20261220-images-spark-d325` | `docker-images/spark-d325` | 16,384 |
| `reclaim-20261220-dangling-spark-d325` | `docker-images/spark-d325-dangling` | 303,104 |
| `reclaim-20261220-images-spark-ec1d` | `docker-images/spark-ec1d` | 63,549,440 |
| `reclaim-20261220-images-spark-3578` | `docker-images/spark-3578` | 63,549,440 |
| `reclaim-20261220-images-spark-324e` | `docker-images/spark-324e` | 63,549,440 |

Those ten rows total 304,237,899,776 bytes. `autofactory storage status` rechecks
report 304,237,899,776 unpaired bytes across 2 models (11 rows), no sentinel,
`pool_status: ok`, and measured pool use of 16,932,707,762,176 bytes against
the unchanged 19,000,000,000,000-byte target, leaving 2,067,292,237,824 bytes
of headroom; `storage-budget.json` is unchanged. Both unpaired bytes and model
count clear the 110,091,566,076-byte request for
`local-inference-lab/Qwen3.8-Flash-Next-NVFP4@c7905098299b9db92f4fa6814759be6e609632f7`.

### Executed 2026-12-22 — unpaired-bytes refusal cleared

`item-b6ff8dcd0efb` could not admit
`Edge0/Edge0-145B-NVFP4` @ `17bb271c83b083de3ac2bc1922911ba1462bc788`
(113,768,346,524 bytes) because the ledger recorded zero unpaired bytes. The
retired 397B Ornith arm (`littlecedar-ornith-1.5-397b-nvfp4-mtp-graft-vllm`,
retired 2026-12-21 in batch `retire-abac56e6a401`, absent from active recipes,
items, holds, and leases) still held its whole repo on the head's BeeGFS HF
cache. The repo tree was verified to contain no symlinks or hardlinks and an
empty `blobs/` directory, so removing it could not orphan shared blobs, and the
removal was recorded with its measured `df -B1 /mnt/beegfs` used delta:

| receipt | subject | freed bytes |
|---|---|---:|
| `retire:littlecedar-ornith-1.5-397b-nvfp4-mtp-graft-vllm@b4864e449b75e694a2f3af95791b50d775dbd8ac` | `littlecedar/Ornith-1.5-397B-NVFP4-MTP-Graft` | 251,257,683,968 |

`autofactory storage status` rechecks report 251,257,683,968 unpaired bytes
across 1 model (2 rows), no sentinel, `pool_status: ok`, and measured pool use
of 17,571,993,092,096 bytes against the unchanged 19,000,000,000,000-byte
target, leaving 1,428,006,907,904 bytes of headroom; no node-floor finding is
open against the 53,687,091,200-byte floor, and `storage-budget.json` is
unchanged. The credit clears the 113,768,346,524-byte request for
`Edge0/Edge0-145B-NVFP4@17bb271c83b083de3ac2bc1922911ba1462bc788`;
`item-b6ff8dcd0efb` resumes asset acquisition as soon as the delegated
failure-triage gate resolves.

---

## 3. Per-node cache budget, and what enforces it

### What the nodes actually hold (measured 2026-10-15)

| node | HF cache (logical) | runtime-cache | `/home` used | free |
|---|---:|---:|---:|---:|
| `.30` | 2.0 TB | 239.7 GB | 2.1–2.2 TB | 1.4 TB |
| `.31` | 787.2 GB | 194.3 GB | 997 GB | 2.6 TB |
| `.32` | 1.0 TB | 734.8 GB | 2.0 TB | 1.6 TB |
| `.33` | 974.0 GB | 732.1 GB | 2.0 TB | 1.6 TB |
| `.34` | 1.2 TB | 398.3 GB | 1.7 TB | 1.9 TB |
| `.35` | 1.3 TB | 300.1 GB | 1.8 TB | 1.8 TB |

HF-cache sizes are `hf cache ls` logical bytes and are **decimal** (see the unit note above), so the HF
column reads ~7 % high against the runtime-cache column.

**But do not assume a repo cited twice is stored once.** The 2026-10-14 census's method note says the
cache is a `hub/blobs/<sha>` store with `models--X/blobs/*` symlinks into it, which would make a
second repo holding the same blob free. Measured on `.35` 2026-10-15, that holds for some repos and
not others, and the difference is the whole reclaim figure:

- `models--Aleph-Alpha--Kolibri-1` — a symlink farm: `du -sh` **9.6 M** against a reported 78.9 G.
- `models--z-lab--Qwen3.8-27B-DFlash2` — **0 symlinks**, 6 regular files, `model.safetensors` a real
  3 848 817 896 B, and `du -sb` == `du -sbL`. A second repo with the same blob hash on the same node is
  a second full copy (different inode, different byte count).

So an `hf cache ls` size is real disk for one materialization and ~0 for the other. **Never infer free
space from a shared blob hash; measure the tree** (`du -sb` vs `du -sbL` on the repo dir, and compare
`stat %i` of a file in each).

`.31` is the useful calibration point: its `df` used (997 GiB) minus its two caches (≈ 733 GiB HF +
194 GiB runtime) leaves **~70 GiB** that is neither — OS, docker images, `~/.cache/runtime`, checkouts.
On `.35` that third term is several hundred GiB, because it also carries `~/dsv41-engram` (48 GB),
`~/ComfyUI/models` (35.8 GB) and accumulated benchmark receipts. **A node's non-cache footprint varies
with what lane last ran on it**, which is why the budget's hard floor is *free space* rather than a
tighter cap on either cache.

### A retired repo id that is *not* free: `incoai/Qwen3.8-27B-DFlash2` on `.30`, `.32`, `.35` — reclaim

Every consumer of the Qwen3.8-27B DFlash2 drafter now pins `z-lab/Qwen3.8-27B-DFlash2@50307d4c…`
(verified: `recipes/qwen3/qwen3.8-27b-nvfp4-dflash2-sglang.yaml`,
`recipes/qwen3/qwen3.8-27b-mlx4bit-tensorfold-sglang.yaml`,
`recipes/cybersec/qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang.yaml` and the lane docs that
describe them). The retired id `incoai/Qwen3.8-27B-DFlash2` has **no recipe, mod or file reference
left**: `grep -rn incoai` over the tree returns only prose provenance
(`attic/qwen3/AGENTS.md:106,183`; `attic/qwen3/NOTES.md:118`; `recipes/qwen3/README.md:45-47`;
`attic/DONE.md:194`; `mad-science/SESSION-RECORD.md:104`), the *different* repo
`incoai/GLM-5.3-Flash-DFlash2` in the archived glm lane (already reclaimed from all six nodes,
`attic/glm/AGENTS.md:130-132`), and `tests/test_cybersec_recipes.py:192`, which merely asserts the
literal is absent from a serve command.

Its cache entry is not free on this fleet, because the two ids are materialized as two regular-file
copies (§ above):

| node | path | real bytes | evidence |
|---|---|---:|---|
| `.35` | `<HF hub>/models--incoai--Qwen3.8-27B-DFlash2` | 3 849 113 988 B (**3.58 GiB**) | `du -sb` == `du -sbL`; the `z-lab` sibling is a second copy at a different inode (23 855 177 vs 10 753 946) |
| `.30`, `.32` | same id | 3.8 GB each (`hf cache ls`) | fleet census; the id appears on exactly these three nodes |

**Recommendation: reclaim it, per node, with the node idle** —
`hf cache rm model/incoai/Qwen3.8-27B-DFlash2` (`hf cache rm --help`, read 2026-10-15: targets are
repo IDs, `-y` skips the prompt, `--dry-run` previews; this is the direct removal path, not a `rm -rf`
of a `models--*` directory, which would orphan blobs). **≈ 3.6 GiB per node, ≈ 10.7 GiB fleet.**

**Keep or reclaim?** Reclaim. A cache entry is not a distribution fallback: the weights are
re-fetchable from either id, and a retired id left resident does not make the pinned one any more
available — it makes the next audit misattribute 3.6 GiB/node and re-open the "is `incoai` stale?"
question that the 2026-10-15 consolidation closed. What is worth keeping is the *prose* that says the
two ids are the same weights, so nobody spends an arm on a draft-provider A/B; that prose is in the lane
docs and survives the removal. The register's "keep anything a doc cites" rule was applied here: the
remaining mentions are provenance notes about a retired id, not a recipe or file reference, and the
owner's active-arm-only residency decision covers it.

The two lanes the register names, measured rather than assumed:

- **decision** — the four shipped arms on `.34` total **45.3 GB** (`Cloudflare/clef-flash` 19.1,
  `autotrust/JEV-9B` 18.4, `vllm-sr/Decision-2.0-Sol-2B` 4.8, `vllm-sr/Decision-2.0-Kai-0.6B` 3.0), and
  exactly **one can serve at a time** on a node.
- **embed/rerank** — the four variants on `.30` total 32.2 GB; the shipped 2B pair is 8.6 GB, the 8B
  pair 23.6 GB, so switching tiers costs **+15.0 GB/node** (the register's "+16 GB" is this delta).

### The budget

**Superseded 2026-12-15:** the HF cap below is replaced by the byte budget in [`storage-budget.json`](../storage-budget.json) — 20.0e12 bytes cap, 1.0e12 buffer, 19.0e12 enforced target.

> **Runtime cache ≤ 0.5 TB per node. HF cache ≤ 90 % of the BeeGFS pool's capacity (≈ 20.7 TiB of
> 23 TiB today). `df /home` free ≥ 1.0 TB at all times, on every node.**
>
> The HF rule is pool-level, restated 2026-11-09 (`QUESTIONS.md #75`): the cache lives in one BeeGFS
> pool and all six nodes report the same usage through the shared hub, so a per-node HF cap cannot be
> measured — `AGENTS.md` §"Architecture & Data Flow", "The HF cache is one pool, not six copies".

Derivation, from what the nodes hold rather than from a round number:

- A node is 3.7 TB of NVMe. Neither cache alone explains a node's usage: the non-cache term is ~70 GiB
  on `.31` and several hundred GiB on `.35` (engram tables, ComfyUI weights, receipts, docker images).
- The largest artifact a node can be asked to take is the ds4 official checkpoint, 510.3 GB, and the
  largest single compile lobe measured is 295.9 GB (`.33`). 510.3 + 295.9 + ~0.2 TB of transient
  staging/distribution overhead ⇒ a node that cannot show **≥ 1.0 TB free *before* the download**
  cannot be handed an arm without evicting something first. The 1.0 TB floor is therefore what covers
  both the download and that variable non-cache term at once, rather than a number picked to look round.
- 3.7 TB − 1.0 TB free − ~0.3 TB of non-cache use ⇒ **~2.4 TB** of node-local headroom, of which
  **0.5 TB runtime-cache** (it self-prunes at 30 days; the worst measured lobe is 295.9 GB, so 0.5 TB
  holds one lobe plus a season of small trees); the rest is slack the node keeps for docker images,
  checkouts and transient staging. The HF term is no longer in this arithmetic: the weights left the
  node when the cache moved onto the pool, so only the pool row above caps them.

The node-local numbers are not arbitrary, and the fleet agrees with them: `.32`/`.33` are the only
runtime-cache breaches (734.8 / 732.1 GB), and reclaiming §2's two stale DS4 keys brings them to
**497.9 / 495.2 GB** — under the cap. The per-node HF column in §"What the nodes actually hold" is a
2026-10-15 measurement taken *before* the pool migration; those bytes are now one deduplicated pool,
so `.30`'s 2.0 TB is a pool budget question, not a node one.

### Enforcement — the mechanism this repo can actually hold

1. **The product does the runtime-cache half.** `runtime_cache.prune.enabled` (default true) plus
   `prune_max_age_days` (default 30) is already a per-launch budget floor for marked trees; the manual
   sweep is the out-of-band version. Nothing to build — but configure it deliberately: a lane that
   ships four arms of the same family should not rely on the default 30 days if 0.5 TB is the cap, and
   `sparkrun setup prune-runtime-cache --older-than 14` is the lever.
2. **Active-arm-only residency is a procedure, and this is it.** When a lane's arm is switched on a
   node, the arm that stops serving is reclaimed with
   `hf cache rm model/<org>/<name>` (never `rm -rf` a `models--*` directory — it orphans blobs) on the
   nodes that were serving it, and the switch is recorded in the lane doc with the reclaim. The arm
   that is *active* stays; a *shipped* arm whose weights are on no node is one `sparkrun run` away from
   being re-fetched, which is the intended cost. Two node-free exceptions: the head is the distribution
   source and legitimately holds more, and a lane whose next measurement is queued in the same window
   keeps its next arm.
3. **The check is `tools/cache-audit.py`, and `tests/test_cache_audit.py` keeps it honest.** The tool
   prints per-node totals against `--budget-gb`, flags over-budget nodes (exit 1), and prints the
   reclaim list keyed by provenance; the guard test pins the key derivation, the parser's two input
   shapes, the merge rule, and the 72 h in-use gate — so the policy's *mechanism* cannot rot silently
   even though the policy's *numbers* are dated statements.
4. **A budget without a census is a wish.** The census is two read-only commands (below); run them
   before and after any reclaim campaign, and keep both receipts in `.scratch/storage/`.

```sh
sparkrun setup prune-runtime-cache --hosts .30,.31,.32,.33,.34,.35 --all --dry-run   # runtime-cache
# per node: hf cache ls; df -h /home                                                  # HF cache + disk
uv run python -B tools/cache-audit.py --census <receipts…> --budget-gb 500           # verdicts
```

### Reclaim list for this policy (the census-backed set)

Nothing from the 2026-10-14 census is left to reclaim: `.34:~/.cache/runtime/modverify_v3` (48 GB,
uncited, stale since 2026-09-19) was removed, and the three archived packs it covered (Pollard,
MoVA-36B-A4B, Nemotron-3.5-Lightning) were already gone from all six nodes. The *live* set today is:

1. **Runtime-cache, 616.8 GB now / 996.4 GB from 2026-10-16 11:13** — §2, key-verified stale.
2. **`model/incoai/Qwen3.8-27B-DFlash2` on `.30`, `.32`, `.35`** — 3.6 GiB/node, ≈ 10.7 GiB fleet; a
   retired id with no live consumer (§ "A retired repo id that is *not* free"), removed with
   `hf cache rm model/incoai/Qwen3.8-27B-DFlash2`.
3. **Weights, per the owner's active-arm-only decision:** keeping only the *serving* arm on `.34` frees
   **26.2–42.3 GB** of the decision lane's four (3.0–19.1 GB stays resident), and the embed/rerank tier
   decision is worth **15.0 GB/node** whenever it is revisited.

Items 2 and 3 are small next to item 1 and none of the three is urgent at 1.9 TB free on a worker — but
item 2 is the only one that costs nothing to get back, and it is the one a future audit will otherwise
keep rediscovering.

---

## 4. Qwen3.8-27B "same model, three packs": license verdict, and no sidecar

Three packs of the same base, each shipped as one arm:

| pack | shipped arm | weights (measured) | where resident |
|---|---|---:|---|
| `RadixArk/Qwen3.8-27B-NVFP4` | `recipes/qwen3/qwen3.8-27b-nvfp4-dflash2-sglang.yaml` | 21.9 GB (+3.9 GB z-lab draft) | `.30`, `.31`, `.34`, `.35` |
| `sakamakismile/Qwen3.8-27B-AEON-ULTIMATE-UNCENSORED-NVFP4` | `recipes/cybersec/qwen3.8-27b-ablit-cyber-unlock-nvfp4-dflash2-sglang.yaml` | 20.6 GB (+0.85 GB MTP, +3.9 draft) | `.32` |
| `orcarouter/Qwen3.8-27B-Uncensored-NVFP4` | `recipes/cybersec/qwen3.8-27b-uncensored-nvfp4-sglang.yaml` | 24.7 GB | `.32` (and a 10.0 GB partial on `.30`) |

### License, read from the primary artifacts (2026-10-15)

The base is `Qwen/Qwen3.8-27B`, **Apache-2.0**, `LICENSE` = 11 544 bytes, `"Copyright 2026 Alibaba
Cloud"` (`https://huggingface.co/Qwen/Qwen3.8-27B/raw/main/LICENSE`, sha256
`bbedc3fda3305820b977265f01b8619d87570a6739de3a5582c3464840f1e57a`).

| pack | declaration | license file | redistribution |
|---|---|---|---|
| RadixArk | card front-matter `license: apache-2.0`, `base_model: Qwen/Qwen3.8-27B`; card §"License/Terms of Use: \[Apache License 2.0\](./LICENSE)" | `LICENSE` **byte-identical** to Qwen's (same sha256) | **clearly permitted** |
| orcarouter | card `license: apache-2.0`, `base_model: Qwen/Qwen3.8-27B` (`quantized`); card §License: *"**Apache 2.0**, inherited from the base model … Abliteration and quantization do not change the underlying license obligations."* | `LICENSE` byte-identical to Qwen's (fetched with the node's own `HF_TOKEN`, repo is `gated: auto`; same sha256) | **clearly permitted** |
| sakamakismile (AEON) | card `license: apache-2.0`, `base_model: AEON-7/Qwen3.8-27B-AEON-ULTIMATE-UNCENSORED-BF16`; the AEON-7 pack's card §License: *"Apache 2.0 (inherited from Qwen/Qwen3.8-27B)."* | **no `LICENSE` file in either repo** — the license is declared in the card only | permitted by the declared license, with a caveat |

The caveat is not the license, it is the extra terms the AEON-7 card attaches: a "User Responsibility &
Arbitration Clause" whose acceptance is triggered by *"accessing, downloading, using, running inference
on, fine-tuning, merging, quantizing, distributing, integrating, or otherwise interacting with this
model"* — binding arbitration, indemnification, AS-IS. It names the same model as Apache-2.0 two
sections later, so it does not withdraw redistribution, but a redistributor of a derivative must
(i) carry the Apache-2.0 text (neither AEON repo ships one — we would supply it), (ii) state the
changes (Apache-2.0 §4(b)), and (iii) decide whether to pass the acceptance clause down. That is an
owner call, not an engineering one.

### Recommendation: keep the full exports — a sidecar is not available

The register calls AEON and orcarouter "the natural sidecar candidates". **They are not graftable as
small sidecars, and the reason is measurable:** the three packs are three *different quantisations* of
the same base, so the bytes that would ride in a sidecar are essentially every quantised tensor.

| pack | quantiser (from its own shipped config) |
|---|---|
| RadixArk | **NVIDIA ModelOpt** 0.47.0.dev0, `MIXED_PRECISION` — `mlp.{gate,up,down}_proj` NVFP4 group 16, all attention/GDN projections **FP8**, `lm_head` NVFP4, `kv_cache_quant_algo: FP8`, `exclude_modules: [mtp*]` |
| AEON | **llm-compressor**, `targets: [Linear]`, `ignore: [lm_head, re:.*visual.*, re:.*conv1d.*, re:.*mtp.*]`, scheme **NVFP4** (uniform; `lm_head` left BF16) |
| orcarouter | **compressed-tensors**, mixed NVFP4 FFN + FP8 attention/GDN, static FP8 KV, BF16 MTP head |

No two of those three assign the same dtype to the same tensor, so a tensor-level graft over the
RadixArk base would carry the abliterated *and* the requantised tensors of every layer — i.e. the pack.
The one real sidecar in this family is already built and is not weights: the drowzeys cyber chat
template plus YaRN overlays (~KB) that `recipes/cybersec/mods/provide-uncensored-chat-template` splices
over the AEON body. Contrast the ds4 precedent that makes sidecars look cheap: there the stock pack and
the abliterated overlay are both **EXL3 mul1 K=5** on the same base, so the delta is 104 tensors and
682 MB over a 197 GB pack (`recipes/cybersec/mods/graft-dsv41-ablit-wo-b`) — a same-quantiser pairing.

- **RadixArk** — base, stays as the resident full export. Nothing to save.
- **orcarouter** — license clear; **keep the full export.** A sidecar would save ~24.7 GB/node and
  cannot be built from anything on the Hub today without a new quantiser-matched delta export.
- **sakamakismile (AEON)** — license permitted with the acceptance-clause caveat above; **keep the full
  export**, same reason. ~20.6 GB/node.

**Size saved: 0 GB.** Building a same-quantiser delta for either pack is a re-quantisation project
(export the abliteration delta in the target scheme, verify it serves), not a storage task; if the
owner wants the ~45 GB/node back on `.32`, that is the work item, and it needs a boot receipt to ship
(the ds4 graft mod took one).

*(Owner decision 2026-10-16: kept as-is — the full exports stay and the delta-export work item is dropped. Our use is noncommercial and we redistribute nothing; the register's sidecar item was closed the same day.)*

---

## 5. Owner decisions (2026-10-16)

The three questions this section used to carry were answered 2026-10-16. They are recorded here as
positions, not questions, so a later pass reads the call rather than re-opening it.

1. **The warm-but-superseded DS4 lobes: take them now, on a cutoff derived from their own age.** Their
   marker is 2026-10-13T11:13, so the reaching flag is **`--older-than 2`** — `find -mtime +N` fires
   only when the truncated age in days exceeds N, so `--older-than 3` cannot touch them before
   2026-10-17T11:13 — or the four absolute paths in §2, hand-removed. 379.6 GB across `.30`–`.33`, and
   a leaf key no shipped recipe can produce is stale whatever `.sparkrun-last-used` says.
2. **AEON-7 clause: nothing recorded.** We redistribute nothing (pull-only), so neither the
   arbitration clause nor the three cards' license declarations are written into the lane docs or the
   index rows.
3. **Decision-lane residency on `.34`: keep all four arms resident.** No reclaim — the 45.3 GB stays
   warm, and the embed/rerank tier switch keeps costing its +15.0 GB/node separately.

## Evidence

- `.scratch/storage/prune-dryrun-all-20261015.txt` — `sparkrun setup prune-runtime-cache --hosts
  .30–.35 --all --dry-run` (98 trees, 2550.4 GB), the fleet-wide inventory.
- `.scratch/storage/runtime-cache-census-20261015.txt` — per-tree `du -sk` + `.sparkrun-last-used`
  mtime for all six nodes, read-only.
- `.scratch/storage/hf-cache-fleet-20261015.txt` — `hf cache ls` + `df -h /home` per node.
- `.scratch/storage/cache-audit-20261015.txt` — `tools/cache-audit.py` over the first two receipts
  (`--budget-gb 500`; exit 1 today, because `.32`/`.33` are over 0.5 TB until §2 lands).
- `.scratch/storage/hf-dedup-probe-20261015.txt` — the read-only HF-cache dedup probe on `.35`
  (`du -sb` vs `du -sbL`, `stat %i`, `find -type l`) that shows the two DFlash2 ids are two
  regular-file copies, not one shared blob. The probe scripts were run once from `/tmp` and deleted.
- `sparkrun setup prune-runtime-cache --help` and `--dry-run` on the head; the installed
  `sparkrun/core/runtime_cache.py` and `orchestration/runtime_cache.py` as cited above.
- License artifacts: HF API metadata for the four repos; the three `LICENSE`/card fetches quoted in §4
  (the orcarouter one with the node's `HF_TOKEN`; never printed here).
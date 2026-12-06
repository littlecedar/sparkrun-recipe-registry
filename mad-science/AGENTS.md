# AGENTS.md

Agent guidance for working in `mad-science/` and quoting from it; the human-facing locator and index is
[`README.md`](README.md) beside this file. Evidence vocabulary is shared with the directory: **VERIFIED** =
read from a primary artifact or measured here; **LIKELY** = strong secondary evidence; **SPECULATIVE** =
reasoning without a source. Nothing here is authoritative over the shipped `recipes/`, `mods/`, or
`benchmarking/` docs — where they disagree, the shipped doc wins.

## Contents

- [Register protocol](#register-protocol)
- [Long-form evidence — the digest behind the one-line rules](#long-form-evidence--the-digest-behind-the-one-line-rules)
  - [Recipe grammar and placeholder resolution](#recipe-grammar-and-placeholder-resolution)
  - [CLI and launch mechanics](#cli-and-launch-mechanics)
  - [Mod authoring mechanics and failure modes](#mod-authoring-mechanics-and-failure-modes)
  - [Env, portability, and distribution](#env-portability-and-distribution)
  - [Engine flag semantics — SGLang](#engine-flag-semantics--sglang)
  - [Engine flag semantics — vLLM (cross-engine reference)](#engine-flag-semantics--vllm-cross-engine-reference)
  - [Checkpoint and model-path mechanics](#checkpoint-and-model-path-mechanics)
  - [Measurement discipline before shipping a default change](#measurement-discipline-before-shipping-a-default-change)
  - [Guard, test, and harness conventions](#guard-test-and-harness-conventions)
  - [Stale claims — read critically](#stale-claims--read-critically)
  - [Keeping this digest accurate](#keeping-this-digest-accurate)
- [Known-stale flags — verify before quoting](#known-stale-flags--verify-before-quoting)

## Register protocol

**Register protocol, one line:** every work item is an item in **autofactory** (`autofactory/`,
board at `http://127.0.0.1:8420/board/`) — a discovery candidate is `discovery/queued`, an idea is
`support/backlog`, an owner question is a `support` item at `awaiting_approval`, and a production
arm walks `fit_assessment → pre_production → performance_assessment → inclusion_assessment`. An
item is not bootable before its authoring gates clear; autofactory's own state machine refuses the
rest. Session narrative goes to [`SESSION-RECORD.md`](SESSION-RECORD.md), and a closed item to
[`../attic/DONE.md`](../attic/DONE.md) verbatim — never leave a question buried in a lane README, a
board cell or a commit body. `queue.json`, `QUEUE.md`, `REGISTER-DESIGN.md` and `STATUS.md` are
**frozen provenance** since 2026-12-06; the register tooling is deleted and nothing writes them.

## Long-form evidence — the digest behind the one-line rules

Long-form evidence behind the one-line rules in [`../AGENTS.md`](../AGENTS.md): every entry below cost a boot, a marred measurement, or a silent wrong number. Evidence vocabulary matches the directory (**VERIFIED** / **LIKELY** / **SPECULATIVE**); facts that conflict with a shipped doc are flagged in *Stale claims* — the shipped doc wins. Where a shipped doc states the same rule it is named; engine-semantics facts without a shipped citation are `LIKELY` against the pinned image until re-verified there. The mechanical facts also live in shipped form in [`../recipes/MECHANICS.md`](../recipes/MECHANICS.md); this digest is the condensed cross-engine companion to it.

### Recipe grammar and placeholder resolution

- A `defaults:` key is silently dead unless a `{placeholder}` in `command:` consumes it: the key alone renders nothing and the flag never reaches the engine. `DefaultsAreConsumed` is the guard; the rule and the launcher lines are in [`../AGENTS.md`](../AGENTS.md) / [`../recipes/MECHANICS.md`](../recipes/MECHANICS.md).
- A `command:` template suppresses sparkrun's own flag emission for that key: with a template present sparkrun substitutes the placeholder instead of injecting the mapped flag (only the no-template `_build_base_command` consults the flag map, `runtimes/sglang.py`). A launcher shim that "ignores unknown args" then drops the value and the engine falls back to its default — observed TP=3 on a 4-node cluster, silently wrong, not an error. Check both the rendered serve line and the launcher log that echoes the resolved value.
- Folded `>` commands turn JSON-shaped defaults into four bare words if the YAML eats the shell quotes: `limit_mm_per_prompt: '{"image": 4, "video": 1}'` written as a plain scalar loses the quotes at parse time, written `>-` they survive as one shell word. `recipe validate` (even `--strict`) passes the broken form; only the rendered command via `sparkrun run --dry-run --hosts 127.0.0.1` catches it.
- Recipe version 2 collapses `{{`/`}}` and warns `deprecated-brace-escape`. Write a plain `'{"key": value}'`; a `{placeholder}` inside that JSON still resolves.
- Every `{placeholder}` in `command:` needs a matching `defaults:` key. An uncommented flag whose placeholder has no default renders as the flag alone and swallows the next token or errors in argparse; the reverse trap is that `-o key=value` for a key the recipe never declares is silently ignored.
- A YAML scalar beginning with `@` must be quoted (`mods: ["@littlecedar/mods/name"]`); unquoted it fails near column 1. Generating recipe YAML by string replacement must quote any value containing `: `, or `description: x: y` dies with `yaml.scanner.ScannerError`.
- Never transcribe a value you cannot see. Some strings (for example a model class name inside `hf_overrides`) come back through the read layer as a placeholder token, so a hand-written recipe ships the placeholder — and it can round-trip back to the real string on write, so nothing looks wrong. Read the sibling recipe in Python, splice the block verbatim, and `assert` the extracted value is unchanged.
- `env:` cannot carry a value derived from `{model}`. The cuda-exl3 lane's DSpark drafter needs `CUDA_EXL3_MODEL_PATH`, and the only working route is a serve-line prefix (`CUDA_EXL3_MODEL_PATH=<path> vllm serve …`); without it the engine fails at init *after* a 7-minute weight load.
- An unknown top-level recipe key is silently absorbed into `runtime_config` — that mechanism is why `revision:` is a dead pin and the spelling is top-level `model_revision:`. `name:` is banned; `cluster_only:` is deprecated.
- A `recipe validate` suggestion can be pre-existing: compare against a sibling before "fixing" it (`restated-managed-path` fires identically on shipped recipes).
- `recipe vram`'s "Model weights" line can be an invented number: when the HF metadata fetch exceeds its 30 s budget it falls back to `param_count × dtype_bytes` with no marking. The tell is identical sizes for different models, and for a 4-bit checkpoint the fallback is ~1.9 GB optimistic, so "fit: YES" is computed from a made-up number. Take the real size from `model.safetensors.index.json` `metadata.total_size`.
- A recipe must not pin an HF `snapshots/<hash>` path — it is ephemeral and vanishes when a shared cache re-resolves `<repo>/refs/main`. Pass the repo id and resolve at runtime.
- The ds4 overlay launcher is fail-closed on its pin (`fd8a756`): `mods/dsv41-sglang-overlay` reads **only** `env DSV41_MODEL_REVISION`, never `refs/main`, so a ds4 arm without the env exits 2 with a pin message and cannot boot. That means "add the env", not "the launcher is broken"; every `recipes/ds4/*.yaml` mounting the overlay that carries `model_revision:` must carry the matching env, and the pinned snapshot must hold `config.json`, the index and every shard the map names, non-zero.

#### Pooling (embedding / reranker) recipes break chat-server assumptions

- `metadata.native_apis` cannot express "embeddings": it is validated as a subset of the runtime family's `native_api_options()`, and for vLLM that set is exactly `["chat_completions", "responses", "messages"]`, so declaring `embeddings` fails `recipe validate` with `readiness-incompatible` — the honest-looking edit is the wrong one. Declare nothing and set `readiness: {inference: false}`. Consequence: no `sparkrun proxy` routing for `/v1/embeddings`.
- The default readiness probe fails a healthy pooling server (it streams a chat completion and requires a token); `readiness.inference: false` keeps the port and `/health`.
- A llama-benchy profile cannot measure a pooling recipe at all — every such profile drives `/chat/completions`, and the "no measured rows" path is a *skip*, not an error, so a run can look clean and have measured nothing. The pooling path is the `pooling-bench` framework in [`../tools/README.md`](../tools/README.md) §pooling-bench.py.
- Multi-document YAML is not a way to colocate a pair (`ComposerError: expected a single document`), and vLLM's `--gpu-memory-utilization` is an absolute cap on total device usage, so two engines that sum past the device fail at init.

### CLI and launch mechanics

- Every invocation on a working copy needs `HOME=$PWD/.local/sparkrun-home`, else `PermissionError: ~/.config/sparkrun/registries.yaml` fires before a recipe is read; a fresh clone needs `mkdir -p .local/sparkrun-home`. A **fresh** home cannot resolve mods for `run -n` until the tree is registered: `HOME=$H sparkrun registry add file://$PWD` (`add` takes a URL, not a path).
- `-n`/`--dry-run` requires a host (`-n` alone: `No hosts specified`) and is **not inert** — it really executes `pre_exec`. It **skips** two steps the real launch performs: the registry-sync step and the InfiniBand detection step. So a clean dry-run does not predict a node-side clone failure, and it prints "No InfiniBand detected" and renders **no** `NCCL_IB_*` env — a false negative; judge comm env only in the live container.
- A clean dry-run is not evidence a mod will resolve: an observed recipe naming a nonexistent mod completed dry-run with exit 0 and said nothing about mods. The trustworthy test is the real launch, which fails fast with `Could not resolve mod '<ref>'. Tried: <paths>`.
- `-o key=value` reaches `defaults:` only. It cannot change a top-level key (no `-o` swaps `model:`, and no error is raised) and is a silent no-op for a key the recipe does not route through a placeholder. To add a flag, edit the recipe to route it or use `-o 'extra_args=…'` — and `extra_args` **appends**, so a flag the recipe already sets lands twice (last wins, fragile); grep the rendered line for the flag *and* its duplicate. `-b key=value` overrides benchmark args.
- `sparkrun benchmark -o unmapped_flag=…` warns, then completes normally and writes JSONs while recording the override in `state.yaml` — it reads as a genuine null result for a flag that never reached the server. `sparkrun benchmark --dry-run` surfaces that warning in ~3 s and is the cheapest guard before any new override.
- Replication count is a benchmark-profile arg (`-b runs=7`); there is no `--runs` flag.
- `--profile NAME` resolves against the cached registry clone, not the working tree, so a just-written profile is "not found". `--profile` accepts a path — pass an absolute one.
- `--timeout` defaults to 14400 s and applies to a *hung* server, so a wedged config holds the slot for hours; pass `--timeout 1800` on exploratory arms.
- Cluster mod delivery needs `transfer_mode: local` or the node clones the registry itself and an unpushed local mod is invisible. Only `--cluster <name>` carries the ssh user and transfer mode; `--hosts <ip>` carries neither and still makes the node attempt a `file://` clone. Persist with `sparkrun cluster update <name> --transfer-mode local`.
- Never identify a job to stop by parsing `sparkrun status` — it lists the whole cluster, so "the first job id" can be somebody else's workload (a driver nearly stopped an off-limits serving job this way). Derive the id from the container name on the node you measured; the id is embedded in it. `sparkrun stop` can also report success on the wrong containers when given a stale id, and can claim success while a container lives — `docker ps` the node.
- `docker logs <sparkrun-container>` is empty: serve output goes to `/tmp/sparkrun_serve.log` *inside* the container, read with `docker exec <c> cat`. Containers auto-remove by default, so a post-mortem needs `sparkrun run --no-rm`.
- Leftover containers hold the serve port and fake a healthy boot: a killed launch leaves `node_*` containers on workers and the next boot's readiness probe hits the *old* server, reporting ready at ~74 s versus ~250 s. Check every node's `docker ps -aq --filter name=sparkrun`.
- `recipe validate` does not check that mods exist (a nonexistent mod validates clean), so a green gate does not mean the recipe will launch.
- There is no `sparkrun up` and no `sparkrun stop all`; launch and measure via `sparkrun benchmark performance --hosts a,b --profile <name> <recipe>`. A TP=2 recipe needs **both** nodes even for a *dry run* (a single host fails with a misleading `cluster has no free capacity`). sparkrun zips list args positionally, not as a cross product — confirm the cell count with `--dry-run`.
- Benchmark result artifacts carry no provenance: the `.json`/`.csv` hold only model and per-cell throughput, no recipe text and no serve command. Only the launcher's own stdout (`Serve command:` plus `Pinned image SHA:`) records what ran — keep the per-arm log.
- sparkrun is a uv tool with its own interpreter, not a repo-venv dependency: its flag maps, validation checks, and recipe grammar live under `~/.local/share/uv/tools/sparkrun/lib/python3.12/site-packages/sparkrun/`. A flag's presence in the recipe grammar and its presence in the runtime flag map are different questions, and `recipe validate` checks grammar, not engine semantics.

### Mod authoring mechanics and failure modes

- Mods run as `pre_exec` in every container, sequentially, fail-fast; a non-zero exit tears the whole launch down, so a patch must be idempotent and is re-applied on every launch (fresh container).
- Mods run as root and cannot learn the real uid from the environment. Infer ownership from a known path (`stat -c '%u' /cache/runtime`) and `reown()` anything created under `/cache/runtime`, or downstream user processes fail on root-owned leftovers. Idempotence is content-based, not timestamp-based; writes are `tmp` + `os.replace` restoring owner/mode.
- **Never import the inference engine (or any JIT-heavy library) from a `pre_exec` hook** — the highest-cost trap here. `import sglang` triggers flashinfer JIT, which writes root-owned build artifacts under `/cache/runtime`; the uid-1000 server then dies at launch with `PermissionError`, and **every later launch of that recipe fails identically** because the poisoning persists. Recovery needs `sudo chown -R 1000:1000 <runtime-cache dir>`. `torch` + `safetensors` are safe for byte-level checkpoint rewriting; if an import is unavoidable, `chown -R` the **whole** runtime-cache mount (reowning only your subdirectory misses the JIT cache).
- The mod harness is copy-pasted, not shared: sparkrun ships only the mod's own directory, so `mods/common.sh` would not exist at launch. Copy `mods/mod-template/run.sh`.
- Three ways a `pre_exec` mod passes dry-run and dies on the cluster: a `python3 - <<'PY'` heredoc has its own scope, so the bash `warn`/`die` helpers are invisible (`NameError`); `find` on a nonexistent directory aborts the whole mod under `set -euo pipefail` (fires on a first boot — `mkdir -p` first and comment it as load-bearing); and a **self-deleting** config-file workaround splits the group, because `pre_exec` runs once **per node** against one shared host-mounted dir — the first node gets the override and every later node the default, surfacing as a numerical mystery.
- A `pre_exec` hook is killed at a hard 600 s (`pre_exec[2] failed … TIMEOUT after 600s`), and a mod's own `MOD_TIMEOUT` cannot extend it. A fetch or pack that can outlive the hook must detach (`setsid nohup`) and be resumable. *(SUPERSEDED 2026-10-29: 0.4.3 bounds a hook by `hooks.timeout_s` (default 3600) or the entry's own `timeout:` (`timeout: 0` = unbounded); the hardcoded 600 s cap was removed upstream — `sparkrun/orchestration/hooks.py:181-187`, issue #326. The paragraph above is what 0.4.2-alpha did.)*
- Verify a mod's effect from the artifact it wrote in the runtime cache, never from its log or exit status: a pidfile or a started loop reads as success while the actual write never happened.
- Fail closed, and assert numeric contracts: unknown state → `die`; refuse to patch when anchors are missing rather than guessing. A vendored patcher must prove its anchor byte-matches the **real** file extracted from the image (`--check` → compatible → apply → `--check` → already patched), md5 the file, and back the target up once. Read a vendored mod's README for its **own no-op condition** before claiming it helps.
- A mod that looks alive can be doing nothing. `drop_caches` failed twice over: sparkrun defaults `rootless=True`, so `/proc/sys` is read-only and the write errors while the loop keeps looking alive; and `echo 3 > /proc/sys/vm/drop_caches >> log 2>&1` applies redirects left-to-right with the last winning, so the `3` went to the log and the file got nothing. Cache hygiene belongs at point of use as `posix_fadvise(DONTNEED)`, not as a node-wide drop.
- An unscoped mod reference resolves against the recipe's own directory, not the repo root (the run-from directory's `mods` symlink participates, so repo-root `mods/` is reachable that way). The registry-scoped `@registry/mods/name` form resolves **only** from the node's registry git clone, so an uncommitted or unpushed mod is invisible. Order: write mod → `git add <dir> && git commit` → `registry update <registry>` → re-render.

### Env, portability, and distribution

- A recipe must not set any key in sparkrun's `MANAGED_COMM_ENV_KEYS` (`NCCL_NET`, `NCCL_IB_HCA`, `NCCL_IB_GID_INDEX`, `NCCL_IB_DISABLE`, `NCCL_CROSS_NIC`, `NCCL_SOCKET_IFNAME`, `NCCL_IGNORE_CPU_AFFINITY`, `UCX_NET_DEVICES`, `NODE_IP`, …). Recipe `env` merges **last**, so it wins over the live InfiniBand probe and pins one machine's adapter naming; `validate` warns `managed-comm-env`.
- The portability rule is broader than the managed set: *any* env value naming a host device is forbidden. The concrete case is a vendor `B12X_ROCE_HCA: rocep1s0f0,roceP2p1s0f0` — not sparkrun-managed, so it looked acceptable, but it takes a literal HCA list while b12x's RoCEnante falls back to the *detected* `NCCL_IB_HCA` when unset (`roce_oneshot.py` → `discover_hcas`), so setting it was contraindicated. Test by grepping env **values** for device patterns (`rocep|enp|ens|enP|eth` + digit/f). Levers that carry no device name and are fine: `NCCL_P2P_DISABLE`, `NCCL_SHM_DISABLE`, `NCCL_PROTO`, `NCCL_BUFFSIZE`, `NCCL_MAX_NCHANNELS`.
- sparkrun fills NCCL/IB env from its live probe, and that is *better* than a pin: only the ACTIVE ports are included, where a hand-written `NCCL_IB_HCA` silently includes a DOWN port.
- `HF_HOME` is likewise overridden by sparkrun (`overridden-cache-env`); check `recipe validate --json` codes before shipping a recipe that "validates clean".
- The HF cache is per-node: the checkpoint must be distributed to every runner node. An omitted `distribution_config:` resolves to sparkrun's default (`models.enabled: true`, `containers.enabled: true`), but a cluster profile's `distribution:` block **overrides** the recipe, so a stale `{enabled: false, skip_fan_out: true}` on a cluster silently strands every worker with a bare `missing …/config.json`. There is no CLI flag for `distribution` — hand-edit `~/.config/sparkrun/clusters/<name>.yaml`.
- `transfer_mode` interacts with architecture and registry location: `local` pulls the image on the control machine (fails for an arm64-only image when the control host is amd64, `no matching manifest`); `pull` had a sparkrun bug; `delegated` builds/pulls on the head node and works when architectures differ.
- A recipe must not pin a `container:` without resolving the right digest. A multi-arch image has an **index** digest and per-platform **manifest** digests, and Docker accepts both, so the wrong one looks plausible; the tag's `Docker-Content-Digest` header reports the index digest, which is what belongs in the pin. A mutable tag can resolve to a different commit than the pinned digest of the same tag — resolve the pin and compare `git log` inside each before treating two images as the same build.
- A launcher/mod that `execve`s the engine inherits the image's baked `ENV`, so a `setdefault(...)` for a var the image already bakes is a **silent no-op** (the image wins). Use `env.update(MY_ENV)` and keep keys disjoint from the recipe-owned ones. Corollary: `docker exec <c> env` is **not** a valid probe for what the launcher sets (fresh shell from the container's *creation* env).
- A consuming image `ENTRYPOINT` blocks a sparkrun launch, and the fix is a recipe key, not a flag: `executor_config: entrypoint: ""` (or `-o entrypoint=''`). A good failure — it fires before any GPU work.
- `cluster_config.resolved_model_path` is wrong for an HF snapshot dir. A snapshot is a tree of symlinks into `../../blobs`, so mounting only the snapshot leaves `config.json` dangling and the engine rejects it (`Invalid repository ID or local directory`); the managed `/cache/huggingface` mount is the right surface.

### Engine flag semantics — SGLang

- `--mamba-ssm-dtype` unset reads `config.json`'s `mamba_ssm_dtype`, which is `float32` for Qwen3.8-Flash-Next, so the linear-attention/GDN state pool runs fp32 by default; setting `bfloat16` is the single biggest memory lever (~11–22 GB/node).
- `--linear-attn-decode-backend flashinfer` is a no-op on GB10: the auto-enable gate requires `is_sm100_supported()` (False on SM121, silently) **and** `mamba_ssm_dtype == bfloat16`. An explicit-flag guard that checks `capability[0] >= 10` passes on GB10 (12), so the flag is not *rejected* — it is just never auto-enabled, and no log line says so.
- `num_speculative_tokens` is validated against the drafter's fixed block size (`must be divisible by n_predict=5`), so legal `k` is ≤5 or ×5 — which is why public DSpark sweeps show {2,3,5,7} and never 4 or 6. Read the constraint off the *error*, then design the sweep around it.
- Accept length and throughput can point opposite ways: `k=5` accepted more tokens/step than `k=3` and was still slower. The per-position acceptance curve shows why (the tail slots accept at 12%/5% and still cost a verify pass). Read per-position, not just the mean, and remember a speedup is a **profile**, not a scalar — the optimum moved with concurrency.
- `draft_tensor_parallel_size` is a first-class `SpeculativeConfig` field ("1 or the same as the target TP size") — pointing it at 1 under a TP=3/TP=6 target sidesteps the drafter-divisibility wall.
- The bare `--cuda-graph-max-bs` does not exist in this SGLang line — only the `-decode` and `-prefill` variants.
- fp8 KV is not automatically worth it on a sparse-attention model: the sparse-attention index dtype is hardcoded (`index_state_dtype = bfloat16`) and the bytes-per-token helper takes no dtype parameter, so fp8 only shrinks the full-attention layers.
- KV dtype is not a lever at all on the 1017 line: it is already `kv_dtype: fp8_e4m3`, `fp8_ds_mla` is vLLM's packed MLA row (zero occurrences in engine commit `103ad321`), and the pool fills every available byte — a narrower dtype doubles tokens and moves the floor by nothing. `nvfp4` KV is unsafe until ported: the sizing path has no fp4 term, so it prints the same 1,670.75 B/token/rank (`pool_configurator.py:1553-1568`) while asking kernels for fp4 rows. Real unlock is `deepseek_v4_memory_pool.py:197` (`is_sm100` gate) + `kv_layout.cuh:38` (`V41`/`V41_FP4`) + `pool_configurator.py:1024-1035`; buys 2–4× tokens per GiB, zero floor — register `ds4-fp4-kv-layout-sm121-port`.
- `--no-ple-offload-embedding` is the right default on GB10: on unified memory the "offloaded" PLE table is a pinned host copy out of the same pool, so it frees nothing and costs a host gather per step.
- `--moe-runner-backend auto` can resolve to a backend that cannot run, per checkpoint: two exports of "the same model" (same image digest) can disagree, and `flashinfer_trtllm` is dead on this hardware (no SM121 cubins), so name `flashinfer_cutlass` explicitly. Do not generalize a backend-resolution result across exports.
- `mem_fraction_static = (weights + KV pool) / capacity`, and on GB10 "available GPU memory" is `psutil.virtual_memory().available` (system RAM). It is relative to free memory at *each engine's own boot*, so stacking engines needs absolute-GiB budgeting, not summed caps; the precise pool pin is `--max-total-tokens`.
- Raising `MEM_FRACTION_STATIC` above ~0.80–0.85 wedges nodes on unified memory: a `0.90` probe wedged three of four nodes (ping alive, SSH banner timeout) and bricked one into a manual power cycle. On GB10, GPU memory *is* host memory — a too-aggressive static fraction exhausts the host and wedges userspace.
- `/metrics` is served on `port_base + 3`, not the API port, and only exists if the recipe sets `--enable-metrics` — check the recipe, not the node.
- `#queue-req` is informative only on `Prefill batch` lines and is always 0 on `Decode batch` lines (a false null indistinguishable from a real zero — contradict any all-zero parser column with a bare `re.findall`). Capacity claims read decode lines, admission claims read prefill lines; never a bare `grep '#running-req'` because the field order differs between line types. The `Decode`/`Prefill` label describes the batch, not the harness phase.

### Engine flag semantics — vLLM (cross-engine reference)

The registry runs vLLM only on a few lanes (one Ornith recipe, the Qwen3-VL embeddings/rerankers) and those pins are mutable nightly tags, so treat the following as semantics, not as a fixed version — the version for a recipe comes from its container image.

- vLLM snapshots its environment after service init (`enable_envs_cache()` wraps `__getattr__` in `functools.cache`): setting a `VLLM_*` var after the server has started has no effect.
- The memory contract is `requested_memory = ceil(init_snapshot.total_memory × gpu_memory_utilization)`, and boot raises "Decrease GPU memory utilization…" when free memory is short. On **integrated GPUs** (`MemorySnapshot.measure`) free memory is overridden with `psutil.virtual_memory().available`, because `cudaMemGetInfo` underreports on UMA — the source comment names GH200, **DGX Spark**, and Jetson Orin, so a GB10 node's profiler sees host-available memory, not `cudaMemGetInfo`.
- The manual KV-pool pin is `--kv-cache-memory=<bytes>` (config field `kv_cache_memory_bytes`); setting it skips profiling and does **not** respect `--gpu-memory-utilization`.
- Multi-node spelling differs from SGLang's: vLLM uses `--nnodes --node-rank --master-addr --headless` plus `-e VLLM_HOST_IP=<node-ip>` and `--distributed-executor-backend ray|mp`; SGLang recipes here are driven with `--dist-init-addr`, so a vLLM recipe must not copy that. GPUDirect RDMA in a container needs `IPC_LOCK` and a `/dev/shm` mount (`--ipc=host --shm-size=16G`).
- Strategy rules: fits one GPU → no distribution; fits one node → `tensor_parallel_size` = GPUs/node; too big → TP within a node plus `pipeline_parallel_size` = nodes. Nodes without NVLink should prefer PP over TP, and an uneven layer split also prefers PP.
- Sleep mode has a two-part online prerequisite — `VLLM_SERVER_DEV_MODE=1` **and** `--enable-sleep-mode`; the endpoints only register in dev mode. Level 1 offloads weights to CPU RAM and discards KV; level 2 discards both.
- LoRA silent-corruption hazard: under `--enable-mixed-moe-lora-format` vLLM trusts the caller's `is_3d_lora_weight` and does **not** verify the checkpoint — a wrong declaration loads into wrong buffers and emits garbage with no load-time error. `--max-lora-rank` must equal the maximum adapter rank in use (too high wastes memory and hurts performance).
- Do not cross-apply flags across engines: the SGLang UNO draft **rejects** `--enable-lora`, and the vLLM memory model (`gpu-memory-utilization`, `compilation_config`) and multi-node flags differ from SGLang's. Pick the column that matches the recipe's `runtime:` (precedent: [`../attic/ifm/AGENTS.md`](../attic/ifm/AGENTS.md)).
- `limit_mm_per_prompt` sets multimodal input limits; setting a modality to `0` allocates nothing for it, even on a text-only run of a multimodal model.

### Checkpoint and model-path mechanics

- An HF `snapshots/<hash>` path is ephemeral — resolve via `<repo>/refs/main` (or the newest snapshot carrying `model.safetensors.index.json`) and pass the repo id, never a hash.
- The HF cache is a two-level layout (`blobs/<xx>/<sha>` written to, `snapshots/<hash>` as symlinks). Any mount that exposes only a `models--…` or a snapshot directory leaves symlinks dangling — mount the whole `hub/` directory.
- `du` on a model directory lies because shards are symlinks into `blobs/`: measure with `find -L … -printf %s`.
- The DS4.1 checkpoint is 48 sharded safetensors plus an index, a `config.json`, a chat template, and a bundled `inference/` reference runtime (with `engram.py`, `vision.py`, and image examples) — evidence DS4.1 is multimodal with its own reference implementation. (VERIFIED against the published checkpoint tree.)

### Measurement discipline before shipping a default change

[`../benchmarking/README.md`](../benchmarking/README.md) and [`../attic/qwen3/DEPTH-COST.md`](../attic/qwen3/DEPTH-COST.md) carry this doctrine in shipped form; every item below was learned by publishing a wrong number.

- One boot cannot rank arms: the GB10 inter-boot scatter is 7–25% (3–25% across cells), a `+12.6%` that looked real at `runs=3` collapsed at `runs=7`. Use ≥3 boots, a same-config control boot in the same window, and medians.
- A noise floor belongs to a (configuration, cell) pair, never to "the boot", and it must not be inferred from a comparison you already decided is null.
- A bench cell emits TWO records and both carry `tg_throughput` (a context-prefill record and a decode record). Grouping by concurrency alone doubles the cell count and fakes bimodal boots; skip `is_context_prefill_phase`. Print the record count per cell before interpreting any table.
- `pp_req_throughput` is prompt-size ÷ TTFT, not a prefill speed (verified numerically: `pp_req_throughput × e2e_ttft == prompt_size`). The aggregate `pp_/tg_throughput` columns are windows opening at submission, so they charge scheduler queueing to a phase; use per-request columns for any "this phase got slower" claim.
- Prometheus gauge dicts are keyed by label set, not metric name, so the obvious nested lookup returns `None` for every row; assert a nonzero before believing a zero. `spec_accept_length` is last-written, not a window mean; `cache_hit_rate` is 0 during pure decode.
- Provenance of an arm is several separate facts: a run's recipe comes from *that run's* `recipe_qualified_name` (the `measurement_recipe_state` field is often `None`); a `declared_hash` is a registry-declaration hash, **not** the executed configuration; and a cross-recipe throughput comparison is not a knob comparison. Derive any output-file → bench-id mapping by hashing (`sha256(output.json) == sha256(bench_<id>/consolidated.json)`), not by recollection.
- Pass `--fresh` for any intended new measurement (a complete bench id is re-emitted with no requests and exits 0 — grep the log for `re-emitting`), and give every citable run an explicit `--output` name (the derived filename is overwritten by the next run of the same recipe+profile). `runs/` is scratch and gets reaped; the `--output` file is the durable artifact and carries the same records.
- An `-o` override that changes nothing reads as a null result — read the launched serve command and the *resolved* value of the default it is meant to beat before calling an arm neutral.
- Do not benchmark on a node that still has your probe containers. And the prompt set is part of the measurement: synthetic/repetitive prompts measured +25% higher speculative acceptance than natural ones.
- C1 is completion-length sensitive — a varied short-answer prompt dilutes the decode rate. Quote the steady-state C4/C8/C16 columns, and read the granted KV pool from the boot log, never from a computed estimate.
- A deep prefill looks like a wedge: a ~799K-token prompt at ~600 t/s takes 20–23 minutes, `/health` returns 200 while generation times out, and killing the client does not cancel the in-flight prefill. Distinguish busy from wedged by worker CPU ticks (`/proc/<pid>/stat`), serve-log progress, and load average — not by a second request.
- A fix recorded only in prose has no guard: a launch-killing `block_size` constraint had a recipe comment and a findings entry and no test. When you extend a test loop to a new input, inject a defect and watch the suite go red.
- The completion gate is "is there a boot/run behind it?", not "does the reasoning hold?" — a device-free probe is necessary but not sufficient; a fix is not done until the motivating gate is observed closing on real hardware.
- Quality-battery artifacts: thinking-ON makes reasoning models emit empty `content` on hard items (a max-token artifact), so run thinking-OFF; and greedy text equality is not a prefill-correctness gate (cold long prompts diverge run to run under bounded replay).

### Guard, test, and harness conventions

- The suite is plain `unittest`, not pytest, and `tests/`/`tools/` are stdlib-only on purpose (they must run on a head node, in a container, or on a laptop with no venv). Dash-named tools are imported with `importlib.util.spec_from_file_location` and **registered in `sys.modules` before `exec_module`**, or `@dataclass` fails.
- Guard suites silently cover only the files in a roster constant: the ds4 suite had `ALL = [4 sglang recipes]`, so three spelling guards passed vacuously on a new vLLM recipe and adding the file surfaced all three at once. When a suite grows a lane, add the lane's files to every roster constant and expect new failures — that is the point.
- Every guard needs a proven negative control; a guard that has never failed a deliberately-broken input is untested. Mutation-verification found one guard vacuous (placeholder never substituted) and one firing on the recipe's own comment — guards read the *rendered* artifact, with whole-line comments stripped first. A negative-control anchor must be a stable key name, never a tunable value (`gpu_memory_utilization: 0.80` broke at the next retune).
- Mod-local harnesses exit 2 for "harness could not run", so exit 2 is never a verdict on the patch.
- No Makefile, linter, or CI: the repo gate is `unittest discover` + `sparkrun recipe validate` (plain, not `--strict`) + `bash -n` on mods + `py_compile`, then remove `__pycache__`.

### Stale claims — read critically

A remembered fact is the most dangerous kind: each item was true at some point and is now superseded, or conflicts with a shipped doc. Trust the shipped doc.

- "The HF cache is a shared NFS mount" is stale. Each runner node now has its own node-local cache and sparkrun distributes every model to each node (cutover dated 2026-10-03). Any doc or comment still saying "shared HF cache" / "NFS cache" is wrong.
- A flat "cap `gpu_memory_utilization` at 0.85" is superseded by a per-lane, per-engine rule: the fraction is relative to free memory at that engine's boot, and on GB10 the value is a unified-memory hazard.
- The K2-Horizon MoVA-36B sub-lane is withdrawn: it lives under `attic/ifm/` and is no longer auto-discovered, so any "ship it" framing is stale.
- A mod's `MOD_TIMEOUT` does not bound the hook — the runtime enforces a hard 600 s pre-exec timeout on top, which `MOD_TIMEOUT` cannot extend. *(SUPERSEDED 2026-10-29: on 0.4.3 the hook deadline is `hooks.timeout_s`, default 3600, overridable per entry; `timeout: 0` is unbounded. See the 600 s bullet above.)*
- `distribution_config.models.enabled: true` (remembered) and "omit the `distribution_config:` block" ([`../attic/ds4/AGENTS.md`](../attic/ds4/AGENTS.md) §5) name opposite actions but are behaviorally equivalent when relying on sparkrun's default. Prefer the shipped doc's "omit the block".
- `runs/*.json` vs the `--output` file: [`../benchmarking/README.md`](../benchmarking/README.md) says to read `runs/*.json`, while measurement practice says `runs/` is scratch and reaped and the durable citation is the `--output` file (same records). Hold both: read `runs/` while it exists, cite the `--output` file for anything you may need later.
- `recipe validate` as the gate does not prove a recipe launches — it does not resolve mods. A green gate plus a clean dry-run is still not a boot.
- Recipe counts drift: the ds4 set changed repeatedly (EXL3 removal, TP=6 additions, SGLang removals, then new Knapcio/TensorFold lanes). Re-list `recipes/*/*.yaml` before trusting a count.
- A remembered v2 schema note listing top-level keys `name`, `defaults`, `environment`, `command`, `mods` is stale: the shipped grammar bans `name:` and the env block is top-level `env:`. The surrounding placeholder/defaults rules are correct; that one line is not.

### Keeping this digest accurate

- Nothing here is re-derivable from a throwaway tree, so if a fact changes, change it **here**.
- Before publishing a number from the engine-semantics or measurement sections, re-read the artifact that contains it in the same turn. Absence of a result is a result and gets written down as one.
- When a lane ships a new rule, add it to the lane `AGENTS.md` first; this digest is long-form evidence and the cross-engine reference, not the place for a new invariant.
- Keep hostnames and internal addresses out of this file — it is tracked and the registry is distributed to third parties.

## Known-stale flags — verify before quoting

- **`../attic/ds4/AGENTS.md` §5, "No `distribution_config:` block" — superseded in its stated basis.**
  The recipe-level advice (reintroducing `enabled: false` would strand workers) still holds, but the
  reason it gives — that sparkrun's default distributes both model and container — no longer describes
  the fleet: on 2026-10-24 the WOPR cluster profile sets `distribution.model` = `enabled: false`,
  `skip_fan_out: true`, `preserve_perms: false` (see [`../AGENTS.md`](../AGENTS.md) and
  [`BEEGFS-REPORT.md`](BEEGFS-REPORT.md); backup `WOPR.yaml.bak-pre-shared-cache-20261024`). Read §5
  as "do not pin distribution in the recipe", never as "the default will fan out"; distribution now
  comes from the profile. The same correction applies to the "HF cache is per-node" bullet in the
  digest's *Env, portability, and distribution* section above.
- **SHA citations in `attic/` resolve only at post-rewrite SHAs.** Git history was rewritten
  2026-10-22 (`aac85ec` → `240ecd6`, 849 commits, **every SHA changed**; 298 in-tree citations were
  re-pointed through filter-repo's commit-map). A pre-rewrite SHA quoted in an older copy of any attic
  doc resolves nowhere in this repository — the old objects live only in `/tmp/purge-backup/`
  (`pre-purge-20261022-141525.git`, `pre-purge-mirror.git`).
- **`../attic/PRIMARY-README-ARCHIVE.md` declares its own link breakage**: the quoted blocks were
  written for the root `README.md`, so their relative links (e.g. `qwen4/README.md`) do not resolve
  from the archive's location — resolve them from `recipes/`. Do not "fix" them into resolving; the
  quoted text is verbatim by design.
- **The digest's entry calling the shared HF cache stale is itself stale.** The 2026-10-03
  "each runner node has its own node-local cache" cutover was reversed on 2026-10-24: the HF cache
  lives entirely on the BeeGFS pool, all six nodes symlink `~/.cache/huggingface` to it, and the
  residency check is `du -sbL` through the snapshot plus the fetch's exit code (see
  [`BEEGFS-REPORT.md`](BEEGFS-REPORT.md)).

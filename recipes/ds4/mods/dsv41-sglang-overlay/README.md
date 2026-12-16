# dsv41-sglang-overlay

Compatibility gate and launcher shim for the **knapcio DSV41 SGLang image**
(vendored as `ghcr.io/littlecedar/littlecedar-sglang:dsv41-canary-roce-aff52fa5`, natively
`dsv41-4x-spark:canary-roce`), used by
`recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml`.

| | |
|:--|:--|
| Kind | Pre-exec mod; **modifies no image file**. |
| License | AGPL-3.0-or-later (this repo). |
| Verified | Booted live on 4 Sparks (`.32`–`.35`) 2026-10-02; ~12 healthy boots. Those boots ran the fast loader, which was then turned **off** in the launcher and is **on again as of 2026-10-22** (`DSV41_FAST_LOAD=1`, below; the boot time won over the larger KV pool). The gated boot is otherwise unchanged. Portability rewrite (no host mounts; `/cache/runtime` Engram) booted 2026-10-02. See `attic/ds4/AGENTS.md`. |

The image is **vendored**: `ghcr.io/littlecedar/littlecedar-sglang:dsv41-canary-roce-aff52fa5`
(digest-pinned), so sparkrun pulls it and no node builds it. sparkrun distributes
the image by default (its `distribution_config` default is `containers.enabled:
true`), so the recipe carries no `distribution_config:` block.

## Contents

- [Why it exists](#why-it-exists)
- [Mechanics (fail-closed)](#mechanics-fail-closed)
- [The chat template (1017 ships none)](#the-chat-template-1017-ships-none)
- [Portability (the whole point of the /cache/runtime wiring)](#portability-the-whole-point-of-the-cacheruntime-wiring)
- [Docker's HEALTHCHECK and the served port](#dockers-healthcheck-and-the-served-port)
- [PyTorch 2.13 collective-rename warning (silenced)](#pytorch-213-collective-rename-warning-silenced)
- [The production env lives here, not in the recipe](#the-production-env-lives-here-not-in-the-recipe)
- [Not in this mod (and why)](#not-in-this-mod-and-why)

## Why it exists

The image is built from
[`knapcio/DeepSeek-V4.1-Flash-4x-DGX-Spark-TP4`](https://github.com/knapcio/DeepSeek-V4.1-Flash-4x-DGX-Spark-TP4)
via its `Dockerfile.canary-roce`. It bakes the full adapter overlay at
`/opt/dsv41/adapter` (on `PYTHONPATH` via the image `ENV`), the `b12x` /
`b12x_next` kernels, and `/opt/dsv41/boot.py`. Its entrypoint is
`python3 -u /opt/dsv41/boot.py run`, and **boot.py builds the entire
`sglang.launch_server` argv from environment variables**.

sparkrun's SGLang runtime instead assumes the command is `sglang serve …` and
appends the per-node rendezvous flags `--dist-init-addr HOST:PORT --nnodes N
--node-rank R`. `launcher.py` bridges the two: it consumes those three flags,
maps them onto boot.py's `DIST_INIT_ADDR` / `NNODES` / `NODE_RANK`, and execs
`boot.py`. The recipe's `command:` is a one-line call to it; serve parameters
ride either in the command (`--model {model}`, `--tp {tensor_parallel}`,
`--context-length {max_model_len}`, `--port {port}`) or in the mod's
`RECIPE_ENV` (everything else).

## Mechanics (fail-closed)

`run.sh` is a gate, not a patch. It refuses to proceed unless the container
really is the overlay build:

- `/opt/dsv41/boot.py` exists,
- `/opt/dsv41/adapter/sitecustomize.py` exists and contains `EngramLoader`,
- `/opt/b12x_next/b12x_next` exists,
- the engine's `engram.py` exists.

It then logs the resolved paths and creates + `reown`s the cacheable-object
directories under the sparkrun-managed runtime cache (`/cache/runtime/engram`,
`/cache/runtime/state`, `/cache/runtime/b12x-compile`, `/cache/runtime/b12x-roce`,
`/cache/runtime/model-overlay`) so the non-root serve user can write them.
Nothing in the image is modified — the upstream repo's own in-image test suite
gates the overlay instead.

## The chat template (1017 ships none)

The 2026-10-17 refresh (`deepseek-ai/DeepSeek-V4.1-Flash-1017`) deliberately
carries **no** `chat_template.jinja`: its card points at `encoding/encoding.py`
and the `deepseek-recipe` toolkit instead. SGLang's OpenAI server resolves the
template from `<model_dir>/chat_template.jinja`, so a straight re-pin would serve
a templateless chat endpoint.

`launcher.py:ensure_template_overlay()` closes that: when the resolved checkpoint
has no template, it serves `/cache/runtime/model-overlay`, a **symlink farm** of
the checkpoint whose one real file is this mod's `chat_template.jinja` (the
patched V4.1 template, byte-identical to the TensorFold lane's, copied here so
sparkrun ships it with the mod). Nothing is copied from the 475 GB checkpoint and
the node's HF snapshot is never written through. The farm is rebuilt from content
every boot, so links to a previous checkpoint are dropped and a re-pin cannot
serve a mixed tree. A checkpoint that already carries its own template (the base
V4.1 repo) is served exactly as resolved. A checkpoint with no template **and**
no mod template is refused (`exit 2`) rather than served templateless.

Two facts from the image that the staging relies on — both read out of the pinned image, not
assumed:

- `boot.py:475` re-derives `DSV41_SOURCE` from `MODEL_PATH` (`env = dict(os.environ,
  DSV41_SOURCE=str(MODEL))`), so the engine always sees the farm; there is no "keep the source on
  the real snapshot" option, and none is needed — the packer resolves the same files through the
  links.
- The serving rank's log line `Using default HuggingFace chat template with detected content
  format: openai` is this SGLang's confirmation that a template was found from the model dir. The
  `Loaded chat_template from …` line belongs to the *download* path (`processor.py:389`) and never
  fires for a local dir — its absence is **not** evidence of a missing template; the functional
  proof is the vision probe. Workers show no template-resolution line by design — the tokenizer
  lives on the serving rank — so the per-rank claim is *farm staged on every rank, template resolved
  on rank 0*.

## Portability (the whole point of the `/cache/runtime` wiring)

The recipe carries **no host bind mounts**. Everything that is not the model and
not image content — the two per-rank Engram shards, boot.py's `launch.json` /
`api-key`, and the b12x JIT caches — lives under sparkrun's managed runtime
cache: `<host> ~/.cache/sparkrun/runtime-cache/sglang/<model_dir>/`, mounted at
`/cache/runtime`. sparkrun creates and chowns that leaf per node; the recipe
never spells the host path and the container path is constant.

The two pieces that make this work:

- **`run.sh`** creates and `reown`s the subdirectories (it runs before the serve
  command), so the non-root user can write them.
- **`launcher.py`** is the only component that learns the node's rank (sparkrun
  appends `--node-rank` to the serve command on the head *and* every worker; the
  container env carries no rank). It materializes *this rank's*
  `engram-l{1,14}-r{rank}of{tp}.bin` under `/cache/runtime/engram`:
  - present → no-op;
  - missing → it starts the image's `/opt/dsv41/scripts/pack_engram.py`
    **detached** (`flock`-guarded, one per node) and boots immediately on the
    checkpoint Engram fallback. The packed shards are used from the next boot.
    Synchronicity would blow sparkrun's ~150 s head-rendezvous wait on a cold
    node; backgrounding keeps every boot inside budget and correctness is
    unaffected (`adapter/engram_backend.py` treats the packed shard as optional
    acceleration; `row_store.cpp` fails closed on a range mismatch).

It also **locates the checkpoint**. On a launch where a prepared model exists on
the hosts, sparkrun renders `{model}` to the **prepared on-disk snapshot path**
(`sparkrun/models/runtime.py:bind_runtime_models`), and `resolve_checkpoint()`
accepts that path directly. With the fleet's pool-era config
(`distribution.model.enabled: false`, `skip_fan_out: true`) that binding is a
no-op and the **repo id** arrives instead — so the repo-id branch resolves
`<cache>/models--<org>--<name>/snapshots/$DSV41_MODEL_REVISION` and nothing else:
the recipe's top-level `model_revision:` is mirrored into `env:
DSV41_MODEL_REVISION` (`tests/test_ds4_model_revision_pin.py` holds the two
equal). The cache's `refs/main` is **never** followed — on 2026-11-10 it served
a different revision than the recipe pinned, and earlier a half-present one
(engine died on shard 47). Completeness is checked before serving: `config.json`,
`model.safetensors.index.json` and every shard the index names must exist and be
non-empty, or the boot exits 2 naming the missing file. A repo id with no pin is
refused with both fixes named (`DSV41_MODEL_REVISION=<sha>` or `MODEL_PATH=<dir>`).
A container-bind `MODEL_PATH` is left alone. So the recipe spells **no snapshot
path** (a hardcoded `snapshots/<hash>` is not portable), and a
`--served-model-name` that arrives as a path is reported back as the repo id
(each node's cache is independent — there is no shared mount).

It also **maps the recipe's command flags onto boot.py's environment**, for the
parameters boot.py reads from env rather than argv:

- `--tp {tensor_parallel}` → `TP_SIZE` (sparkrun does *not* emit `--tp-size` when
  a `command:` template is present, so without this boot.py would fall back to
  its default TP=3 on a 4-node cluster).
- `--context-length {max_model_len}` → `CONTEXT_LENGTH`, applied **after**
  `RECIPE_ENV` so the recipe's value (e.g. `-o max_model_len=…`) wins over the
  launcher default. Without the mapping the flag would be silently dropped and
  the server would advertise the launcher's default context.
- `--port {port}` → `SERVER_PORT` (the launcher's own process env; it also
  persists the port to `/tmp/sparkrun_health_port` for the image's dynamic
  healthcheck — see below).
- `--fp8-gemm-backend <value>` → `FP8_GEMM_BACKEND`, which `extra_sglang_args()`
  emits as that same flag in `EXTRA_SGLANG_ARGS`. This is the one serve flag the
  *recipe* has to declare: `boot.py`'s `required_sglang_args()`
  (`boot.py:264-287`, called at `:376` @ `27616bec`) strips every
  `--fp8-gemm-backend` the extras carry and appends its own
  `flashinfer_cutlass` last, keyed off the image's `DSV41_MXFP8_BACKEND` default.
  Declaring it makes that rewrite value-identical (and silent — the pre-repair
  boot log said `effective value 'auto (omitted)' replaced`) and keeps the b12x
  dense route named by the recipe instead of inherited from the image. There is
  deliberately **no `RECIPE_ENV` default** for it: the recipe is the single
  declaration, and a launch cannot override the guard's last word anyway.

## Docker's HEALTHCHECK and the served port

The image bakes `HEALTHCHECK CMD ["python3","-S","/opt/dsv41/boot.py","health"]`.
Originally `boot.py health` probed `http://127.0.0.1:$SERVER_PORT/health`,
defaulting to the image build port 8888 when `SERVER_PORT` was unset. The probe
reads the **container's creation env** (`docker inspect .Config.Env`), which
Docker freezes at `docker run` — so a value set at runtime by the launcher
(`os.execve`) or a mod (even writing `/proc/1/environ`) is *below Docker's view*
and could not influence it (VERIFIED live), and sparkrun never puts `SERVER_PORT`
there. A server on any other port therefore reported `Up … (unhealthy)`.

**The 2026-10-03 image rebuild (digest `4e5002ab…`) makes the healthcheck
discover the port dynamically.** `boot.py health` now resolves the probe port at
runtime: `HEALTH_PORT`/`SERVER_PORT` env → the port the launcher persists to
`/tmp/sparkrun_health_port` → the running engine's own `--port` (from
`/proc/<pid>/cmdline`) → any LISTEN port from `/proc/net/tcp{,6}` → the image
default. Any served port now probes correctly, and the recipe needs **no `env:`
block**.

`launcher.py` writes the rendezvous file as belt-and-suspenders. The path is a
literal (`/tmp`), not `$STATE_PATH`, because the image bakes `STATE_PATH=/state`
while the launcher relocates it under `/cache/runtime` — the health probe runs
from that baked env, so only a fixed path round-trips. Even without the file the
probe would find the engine's `--port`.

## PyTorch 2.13 collective-rename warning (silenced)

The image's torch is **2.13.0+cu130**. PyTorch 2.13 renamed the distributed
collectives `all_gather_into_tensor` → `all_gather_single` and
`reduce_scatter_tensor` → `reduce_scatter_single`, keeping the old names as
aliases behind a `FutureWarning`. The image's SGLang tree and its vendored
kernels still call the old names, so a boot logs, from the `_exception_logger`
wrapper at `torch/distributed/c10d_logger.py:83`:

```
FutureWarning: `torch.distributed.all_gather_into_tensor` is deprecated. Please use `torch.distributed.all_gather_single` instead.
```

(and the `reduce_scatter_tensor` twin; both seen in
`.scratch/ds4/knapcio/logs/boot9-head-serve.log`). It is a benign
once-per-callsite notice about a rename, not a change in behaviour we depend on,
and the callers are in the image, so it cannot be patched out here. `launcher.py`
silences it with a **module-scoped** filter in `RECIPE_ENV`:

```
PYTHONWARNINGS=ignore::FutureWarning:torch.distributed.c10d_logger
```

Only the c10d_logger re-emission of these two torch `FutureWarning`s is
suppressed; other warnings and the c10d debug logger are untouched. The filter is
module-scoped (not a blanket `ignore::FutureWarning`) and empirically verified
against the pinned image — a bare `message='is deprecated'` filter does **not**
take, because `warnings.filterwarnings()` anchors the message with `re.match` and
the leading backtick defeats it, whereas a module filter is robust to torch
rewording the message. Rollback is deleting the one line.

## The production env lives here, not in the recipe

`launcher.py`'s `RECIPE_ENV` carries the whole production configuration —
locations under `/cache/runtime`, the boot.py read flags, the Engram reader
tuning, the engine/serving flags, the overlay-adapter enablement, RoCEnante and
the device-free NCCL transport tuning (`recipes/ds4/mods/dsv41-sglang-overlay/launcher.py`,
inventoried in `.scratch/ds4/knapcio/ENV-MIGRATION.md`). It is applied with
`env.update(RECIPE_ENV)`, i.e. it **overrides** the launcher's process env —
necessary because the image bakes `STATE_PATH=/state`, `DSV41_CACHE_GIB=16`,
`PYTORCH_CUDA_ALLOC_CONF=…True`, `SGLANG_RUST_BUILD_MODE` and `OFFLOAD_MODE`, and
a `setdefault` would let those win (silently redirecting boot.py state to an
unwritable `/state`, and re-arming the allocator mode that NaNs above 64 prefill
query tokens). The TP degree and context length are *not* here: they arrive as
`--tp {tensor_parallel}` / `--context-length {max_model_len}` from the recipe's
`command:` and are mapped in `main()` (see above).

The production recipe's own `env:` carries only what the launcher cannot derive —
the checkpoint pin (`DSV41_MODEL_REVISION`), the metrics flag
(`EXTRA_SGLANG_ARGS: --enable-metrics`) and the loader override below; the TP
degree, context length and port all arrive via the `command:` template from
`defaults`, and the image's dynamic healthcheck needs no container-level env
(see above). One experiment arm was the exception:
`attic/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang-ep4-eager.yaml` set
`EP_SIZE=4` (expert parallelism at the TP degree) and the graph-disable extras in
its `env:`, which is why `EP_SIZE` joined the launcher's `AB_ENV` set on
2026-10-22. That arm was tried 2026-10-22 and failed at the first decode plan
(`planned dynamic direct routing is unsupported for this launch shape`), so it is
archived; `EP_SIZE` stays in `AB_ENV` so a future EP experiment needs no launcher
edit. The shipped production value remains `EP_SIZE=1`. `RECIPE_ENV` values
that the runtime already defaults to (SKIP_SMOKE,
WARMUP, HOST, SERVED_MODEL_NAME, the prefill thresholds, the fast-load
slice/inflight defaults) are **not** set anywhere. `DSV41_FAST_LOAD=1` is **not**
redundant: the image does not set the variable and `adapter/fast_load.py`'s
`enabled()` defaults to `0`, so this line is what turns the eager loader on.

The fast loader is deliberately **on** as of 2026-10-22 (owner decision): the
eager path cuts engine start from 343 s to ~124 s but leaves the KV pool smaller
and more variable between boots, because SGLang sizes the pool from the head's
`MemAvailable` right after the loads and the pinned reads leave memory
visible-but-uncounted then. Upstream's two documents quote different widths —
`docs/fast-load.md` 3–6% at EP2 (7.27M vs 7.47–7.82M tokens), the README's
summary line the older 3–13% — and its EP1 slab rework "gave back ~0.7M tokens"
against the per-tensor precursor. The lane's EP1 delta is UNMEASURED, so the
`MAX_TOTAL_TOKENS` pin is not pre-scaled: it stays at 6.85M for the first
fast-loader boot and is re-derived from that boot's `full_token` if it clamps.
`DSV41_FAST_LOAD=0` is the rollback. Rationale and the upstream numbers live in
`attic/ds4/AGENTS.md` §7.1.

`DSV41_FAST_LOAD` stays a launcher default of `"1"`, because campaign boots are
short and start latency dominates there. A deployment whose uptime dominates its
boot time overrides it in its own `env:` — the key is in `AB_ENV`, so the
recipe's value wins over the launcher default — and the shipped production arm
does exactly that (`DSV41_FAST_LOAD: "0"`, 2026-11-17). Measured on the 4-day
serve before that change: the fast loader had profiled 2,792,704 full tokens at
the same `mem_fraction_static=0.78`, the radix cache sat 100% evictable, and
76.7% of all prefilled tokens were inside 1,884 cold runs that re-prefilled
prefixes the cache had already dropped. The 2026-10-22 stock boot served
6,849,792 at 8,192-token chunks; the 2026-11-17 stock boot at the shipped
16,384 chunks profiled 6,138,368, so the launcher's 6.85M pin clamped to that
(clamped, never refused — the engine's own profiled number is what serves). The
cost is boot time (measured 637 s TTR against ~290 s), paid once per restart
instead of per campaign boot.

`/cache/runtime` sits on node-local NVMe (`/dev/nvme0n1p2` here), so the packed
Engram reads never traverse the network — the same property the old
`/<home-dir>/dsv41-engram` bind mount gave, without the machine-specific path.

## The inline-system shim chains to the adapter

Images whose `serving_chat.py` calls `chat_encoding.spec_supports_inline_system`
before `chat_encoding.py` defines it get a staged `sitecustomize.py` on
`PYTHONPATH` (`launcher.py: ensure_inline_system_shim`, image
`dsv41-sm121-dg:0.2.1` today; the production canary defines the function and
never sees it). **Python imports exactly one `sitecustomize`**, so that staged
file shadows the serving adapter's own at
`/opt/dsv41/adapter/sitecustomize.py` — and every overlay patch installs there:
Engram prefetch, dspark, `DSV41_REPLICATED_SPLIT`, the RoCE gather, and the b12x
MoE method `DSV41_MOE_B12X_NEXT`.

Shadowing it is not a cosmetic loss. With the adapter unreachable the stock
`Mxfp4FlashinferCutlassMoEMethod` ran and raised its multiples-of-128 geometry
guard on the checkpoint's own 576-wide per-rank experts, which is why three
survey arms died at weight creation on 2026-11-08 while the same overlay armed
`[moe_b12x_next]` on the production image. The staged shim therefore **loads the
adapter explicitly** (`_load_adapter_sitecustomize`, which resolves the file it
shadows as the first `sitecustomize.py` on `sys.path` that is not its own —
derived rather than configured, so it cannot go stale and needs no environment
knob) rather than replacing it. A missing adapter is survivable and prints
`overlay patches NOT installed` to stderr; a failing one prints the exception and
never exits the child.

Proof of the fix inside `dsv41-sm121-dg:0.2.1`: with
`PYTHONPATH=<shim>:/opt/dsv41/adapter`, `sitecustomize.__file__` is the staged
shim **and** `sys.modules["dsv41_adapter_sitecustomize"]` exposes
`EngramFinder`/`EngramLoader`. Before the chain it was the shim alone. Guard:
`tests/test_ds4_knapcio_template_overlay.py::InlineSystemShim` (positive chain
plus a negative control that nothing runs when the adapter path is absent).

## Not in this mod (and why)

- The image itself is **vendored** (`ghcr.io/littlecedar/littlecedar-sglang:dsv41-canary-roce-aff52fa5`,
  digest-pinned) and pulled by sparkrun under its default distribution config
  (`containers.enabled: true`). To build locally instead, retag the result
  `dsv41-4x-spark:canary-roce` and add
  `distribution_config: { containers: { enabled: false } }` to the recipe — the
  recipe deliberately omits the block otherwise, so there is no dev-only config
  to drift.
- The checkpoint is **distributed to every node** by sparkrun (the HF cache is
  per-node, not shared — there is no NFS export), also under the default config
  (`models.enabled: true`). The image itself is vendored (pulled, not built).

# Infernix NVFP4-FastQ on qwen4 — feasibility note

Status: researched 2026-12-23. Not shipped. No recipe or plugin authored yet.

## Verdict

Feasible as a new `qwen4` arm through an out-of-tree `infernix` `RuntimePlugin`.
Not servable by reusing the built-in `vllm`/`sglang` runtimes: the artifact is a
single `.infernix` weight file plus a separate `.ngram` volume, with no safetensors
or tokenizer files, and the engine is `infernix-serve`, a different binary.

## Pins (VERIFIED from primary artifacts)

- Model: `eugene-kamenev/Qwen4-35B-A3B-NVFP4-FastQ-RHT16-Infernix`
  @ `a3907a25a16b38ba82c20ee1e9513c54e7789285` (40 chars). Apache-2.0, `gated: false`.
  Artifact layout at that SHA: `Qwen4-35B-A3B-NVFP4-FastQ-RHT16-Infernix.infernix`
  (22,827,107,584 bytes), `Qwen4-35B-A3B-NVFP4-Infernix.infernix.ngram`
  (20,480,462,848 bytes), `Qwen4-35B-A3B-NVFP4-FastQ-RHT16-Infernix.infernix.conversion.json`
  (645,576 bytes), README, `.gitattributes`. No safetensors, no separate tokenizer
  (tokenizer is embedded in the artifact).
- Engine: `eugene-kamenev/Infernix-dgx-spark-gb10`
  @ `82500f47316b383ca2175419c96b8d64bdb98427`. Apache-2.0. Satisfies the model
  card's minimum engine commit `6d602c9dad59ba0c8d512e74037da71bb6e37930`.
  The upstream Dockerfile builds `infernix`, `infernix-serve`, `infernix_bench`
  with CMake/Ninja and sets `INFERNIX_CUDA_ARCH=121a` (GB10 / sm_121a). The upstream
  README states the Dockerfile is untested and recommends native host builds —
  a one-node boot proof is mandatory before any production claim.

## Runtime registration mechanism (VERIFIED in this repo)

This registry is already a managed sparkrun plugin source:

- `plugin.toml` declares `source='plugins'` and `module='sparkrun_recipe_registry_plugins'`.
- `plugins/__init__.py` declares `SPARKRUN_PLUGIN_API_VERSION = 1` and re-exports
  runtime classes for the source-copy route.
- `plugins/pyproject.toml` declares `[project.entry-points."sparkrun.plugins"]`
  for the editable install route.
- `plugins/aneda_runtime.py` is the concrete pattern: subclass `RuntimePlugin`,
  set `runtime_name` and `requires_capability=frozenset({'gb10'})`, implement
  `generate_command`. Each plugin entry module must declare the API literal;
  class discovery does not require a `register()` callback for a runtime alone.

To add `infernix`, author:

1. `plugins/infernix_runtime.py` — the `RuntimePlugin` subclass (command rendering
   must resolve the `.infernix` weight file and `.ngram` volume paths inside the
   prepared snapshot directory; `{model}` binds to the snapshot dir, not the weight file).
2. Re-export it from `plugins/__init__.py`.
3. Add its entry point and `py-modules` entry in `plugins/pyproject.toml`.
4. Update the two tests that assert the exact entry-point set
   (`tests/test_plugin_manifest.py`, `tests/test_plugin_package.py`).

## Staging and launch shape

Default sparkrun staging receives the top-level `model_revision`; with no
safetensors index and no GGUF selector, `select_manifest` uses `full-snapshot-v1`,
so the `.infernix` weights, `.ngram` volume, and conversion JSON are staged together.
No qwen4-style `pre_exec`/`mods` copy is required just to obtain the n-gram file.

Upstream launch: `infernix-serve <weights> --ngram-volume <ngram> [--config <toml>]
--host ... --port ...`. The model card's MTP quickstart uses
`--spec mtp --draft-tokens auto --ngram-draft-tokens 31 --ngram-min-match 8 --lm-head-draft`.
The upstream `qwen4-35b-a3b-262k-1lane.toml` specifies `spec='dflash2'` and a separate
`draft-model`; it is not a drop-in config for this artifact. Infernix is single-device;
use one node. `--model-id` can keep the served name stable.

## Files to author later (no shipped qwen4 recipe is modified)

- `plugins/infernix_runtime.py` (new)
- `plugins/__init__.py` (re-export)
- `plugins/pyproject.toml` (entry point + py-modules)
- `tests/test_plugin_manifest.py`, `tests/test_plugin_package.py` (entry-point set)
- `recipes/qwen4/Dockerfile.infernix` (new; pin engine commit `82500f47316b383ca2175419c96b8d64bdb98427`)
- `recipes/qwen4/infernix-nvfp4-fastq.yaml` (new)

## Gates before any production claim

1. Install/update the plugin (`sparkrun plugins add ... --trust` or editable install).
2. `sparkrun recipe validate --json recipes/qwen4/infernix-nvfp4-fastq.yaml` passes.
3. Build and publish a public GHCR image (distinct lineage — new engine/build recipe),
   then digest-pin the recipe to the resolved manifest-list digest.
4. Boot one DGX Spark; verify `GET /v1/models` and a chat completion.

No licence, spend, or external-access escalation is needed: both upstream artifacts
are public Apache-2.0 and ungated.

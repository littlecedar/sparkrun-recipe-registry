# Hyperflare recipe expansion — per-family manifest (2026-12-09)

Dated record for the support item split out of the **Hyperflare recipe expansion** pre-production
gate. It resolves the asset question, carries one row per named family, and names the
`recipes/explore/` targets for the per-model authoring items. No checkpoint was downloaded, no
container was built, and no recipe was authored in this turn.

## Acquisition decision — the gate's download requirement is a false positive

`local-inference-lab/hyperflare-recipes` is **not** a Hugging Face checkpoint. It is a public,
Apache-2.0 GitHub recipe catalog, pinned at
[`204cf3d8f146fe9c42e8b2b49ca74eab42337f1d`](https://github.com/local-inference-lab/hyperflare-recipes/tree/204cf3d8f146fe9c42e8b2b49ca74eab42337f1d).

- HF API, model page and tree all return **401** for that id (the gate's 401/404 bucket). Controls
  from the same tool return **200**: `Qwen/Qwen3-8B`, `inclusionAI/Ling-3.2-air`, and the same-org
  `local-inference-lab/Qwen4-35B-A3B-NVFP4`; `?search=local-inference-lab` lists five other repos
  and not this id.
- The origin item (`item-00613b7fc1a9`) carries `needs_download=false`; the live support item's
  `fit` is `{}`, and the gate captured `needs_download=true`. There is no HF artifact to fetch, so
  the captured requirement is wrong and was not approved or re-queued.
- Acquisition is a **public GitHub fetch** of the catalog at the commit above. **No `hf download`
  of this id** can populate a hub snapshot, and none is planned.
- Every family below resolves to a real public checkpoint, so checkpoint downloads belong to the
  split per-model items that fit fleet capacity — not to this gate.

## Per-family manifest

`total_size_bytes` is the HF `/treesize/<full-sha>` value at the pinned revision; `device` is the
catalog `recipe.py` device-byte figure (loaded-weight accounting). Byte figures are decimal; GiB in
parentheses. `nodes` assumes one DGX Spark/GB10 per tensor-parallel rank.

| Family | Checkpoint @ revision | total bytes (GiB) | device | TP/PP | nodes | license / gated | vLLM |
|---|---|---|---|---|---|---|---|
| Step-5 | `stepfun-ai/Step-5-Preview-NVFP4` @ `bc246cc2848e17b37f377eda8fd825c5b3018d1f` | 394,175,692,861 (367.1) | 342.2 GiB | TP4/8/16, PP1 | 4/8/16 | other (`stepfun-model-license-1.0`), gated=false | `Step5ForConditionalGeneration`; multimodal VL, 1,048,576 ctx; release pin unverified |
| Kimi K3 | `moonshotai/Kimi-K3` @ `2496450e92e425c886db095102a52a6682ca3970` | 1,560,998,983,759 (1,453.8) | 1,396.0 GiB | TP16, PP1 | 16 | other (`kimi-k3`), gated=false | `KimiK3ForConditionalGeneration` / `KimiK3MTP`; release pin unverified |
| Kimi K3.1 | `moonshotai/Kimi-K3.1-Pro` @ `d9e99b0792a5e93b78ea9bea62a68167e36ddd9e` | 1,561,355,966,953 (1,454.1) | 1,401.9 GiB | TP8/16, PP1 | 8/16 | other (`kimi-k3.1-pro`), gated=false | `KimiK31ForConditionalGeneration`; needs the pinned eugr nightly (below) |
| Gemma 4 | `google/gemma-4-31B-it` @ `842da3794eaa0b77d5f08bae87a17459d91ff475` (+ variants below) | 62,578,686,256 (58.3) | 58.1 GiB | TP1/2/4, PP1 | 1/2/4 | apache-2.0 tag with Gemma-4 license link; gated=false | `Gemma4ForConditionalGeneration` / `Gemma4UnifiedForConditionalGeneration`; release pin unverified |
| Nemotron-H | `nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB` @ `c6cc2e8ffa353403213d6b9b18aaf8eb684d705a` | 24,120,362,142 (22.5) | 23.3 GiB | TP1, PP1 | 1 | other (`openmdw-1.1`), gated=false | `NemotronH_Omni_Reasoning_V3`; 262,144 ctx; modelopt NVFP4 |
| MiniMax M3 | `MiniMaxAI/MiniMax-M3.1-Flash` @ `ce7f4df87d2e05262f5775f373dac4772f134041` | 252,446,158,739 (235.1) | 235.1 GiB | TP4, PP1 | 4 | other (`minimax-community`), gated=false; **non-commercial** per lane research | `MiniMaxM3SparseForConditionalGeneration`; MXFP8, VL, 1,048,576 ctx |
| MiMo v2 | `XiaomiMiMo/MiMo-V2.6-Pro-MOPD` @ `adea8e2c5373181e5a973fa1ecb343cb31af214b` | 573,489,510,171 (534.1) | 529.5 GiB | TP2/4/8, PP1 | 2/4/8 | MIT, gated=false | `MiMoV2ForCausalLM` / `MiMoV2FlashForCausalLM` |
| MiMo v2 (Flash) | `XiaomiMiMo/MiMo-V2.6-Flash-RL` @ `f657ba2f7d24c9adc5730675baaa2d34de878a49` | 177,767,646,145 (165.6) | 162.2 GiB | TP2/4, PP1 | 2/4 | MIT, gated=false | same classes; the existing explore arm is the separate NVIDIA NVFP4 build |

### Gemma 4 variants

| Checkpoint @ revision | total bytes (GiB) | device | TP |
|---|---|---|---|
| `google/gemma-4-26B-A4B-it` @ `4d7ae4984b7db7de8f8457170b3f1a419ee76d52` | 51,611,872,412 (48.1) | 47.8 GiB | 1–4 |
| `google/gemma-4-12B-it` @ `707f0a3b8a3c7ad586ed01e27eafbad8a27dd0f7` | 23,919,549,408 (22.3) | 23.0 GiB | 1 |
| `google/gemma-4-E4B-it` @ `ee0ef6023621cff504d758262d4e04895a5af4a2` | 15,992,595,884 (14.9) | 14.1 GiB | 1 |
| `google/gemma-4-E2B-it` @ `3e22461f65e89153144f8adb70e3b8c2cc9845a7` | 10,246,621,918 (9.5) | 8.8 GiB | 1 |
| `nvidia/Gemma-4-31B-IT-NVFP4` @ `4135a98a9b728a548947683219633b25682223ac` | 32,666,144,105 (30.4) | 30.2 GiB | 1–4 |
| `nvidia/Gemma-4-26B-A4B-NVFP4` @ `a19cfe00be84568a6867111c9a68c9c44fdcffe6` | 18,782,360,732 (17.5) | 17.2 GiB | 1–4 |
| `unsloth/gemma-4-12b-it-NVFP4` @ `b1f649734b34aa5575b03d186abd1b9be3d0d5c4` | 9,304,786,336 (8.7) | 9.4 GiB | 1 |
| `unsloth/gemma-4-E4B-it-NVFP4` @ `1c363766fcfe575ac17a6d544963201a0d9b24c3` | 8,108,321,140 (7.6) | 6.8 GiB | 1 |

Every quoted Gemma repo reports `gated=false`; the captured "gated Gemma" premise is false. The
`apache-2.0` card tag and the `ai.google.dev/gemma/docs/gemma_4_license` link disagree, so Gemma
still needs a per-item license confirmation before it is treated as production-default.

### Engine and draft notes

- vLLM `main` registers every architecture above, but in this fleet only **Nemotron-H** on
  `nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-NVFP4` (`NemotronHForCausalLM`) and **MiMo** (authored
  vLLM arm) are proven. Bolt's `NemotronH_Omni_Reasoning_V3` and every other release pin are
  unverified.
- **Kimi K3.1** is not in release tag `v0.33.0rc3`; `KimiK31ForConditionalGeneration` is in the pinned
  eugr nightly `ghcr.io/spark-arena/dgx-vllm-eugr-nightly@sha256:98a2535b5fa227e529f25ed376751b41d8f707200c81fac82d327a9deee93b15`
  (vLLM 0.33.0rc1.dev1016). The 2026-11 pruned75 arm loaded but was retired on KV allocation: the
  indexer's 64-token kernel blocks do not match 5,760-token KDA pages. Retry only on a nightly that
  carries the fix.
- Drafters: Kimi K3 `RedHatAI/Kimi-K3-speculator.dspark` @ `38a88101e0d46bb22134b9da340f381b954d40d4`;
  Kimi K3.1 `Inferact/Kimi-K3.1-Pro-DSpark-preview` @ `6a2ef20a05efe88aabbf9ecaa12d020c3b0edf94`,
  `Inferact/Kimi-K3.1-Pro-DSpark` @ `e4e6e6261e9f8b6d5f249f9627eb6b109d762d5f`, and
  `RadixArk/Kimi-K3.1-Dflash2-Preview` @ `ea257b38a8ee755b65287bb8ccd0938b519ce26b`.
- MiniMax M3.1 Flash pins MXFP8 (`quantization_config.quant_method=mxfp8`); the larger
  `MiniMaxAI/MiniMax-M3` (795.5 GiB, non-commercial) is a different checkpoint and not this arm.
- The existing `recipes/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml` serves
  `nvidia/MiMo-V2.6-Flash-RL-NVFP4` @ `a8e51405a16b441ff0a08ef272ec6256d6ac822a`, a separate NVIDIA
  NVFP4 conversion. Do not duplicate it; a Xiaomi FP8 arm would be a new recipe.

## Reconciliation with the frozen candidate scans

`attic/explore/EXPLORE-CANDIDATES.md` is frozen at its 2026 date and carries two superseded figures:
its row 6 MiniMax-M3 at 795.5 GiB is the larger `MiniMaxAI/MiniMax-M3`, not the 235.1 GiB
`MiniMaxAI/MiniMax-M3.1-Flash` pinned here, and its row 9 "8–16 nodes" for Kimi-K3 is superseded by
the measured TP16 = 16 nodes. Those rows stay as provenance; this ledger record is the current
answer.

## Sizing against the fleet

One node is one DGX Spark/GB10; TP4 recipes set four nodes and TP2 sets two. The lane's fleet was
six nodes, so the maximum rank count is **6** and stage policy keeps `gpu_memory_utilization` at or
below **0.78** on GB10 (about 94.9 GiB of weights+KV budget per node).

- Full **Kimi K3/K3.1 are TP16 = 16 nodes**, not the plan's 4–6. Both split items are
  **capacity-gated** and cannot boot on this fleet.
- **MiMo Pro (TP8 = 8 nodes)** is capacity-gated; MiMo Flash (TP4) fits.
- **Step-5 (TP4/8/16)** fits only at TP4, where 342.2 GiB / 4 ≈ 85.6 GiB of weights per rank
  leaves roughly 9 GiB under the 0.78 cap — a short-window probe, not the native 1M context.
- **MiniMax (TP4)** and the **Gemma 4** variants fit comfortably at 1–4 nodes; **Nemotron-H** is
  1 node (Bolt) or 2 (Super VL).

## Next-stage targets in `recipes/explore/`

| Target | Family | Gate before authoring/boot |
|---|---|---|
| `step5-preview-nvfp4-tp4-vllm.yaml` (+ TP8/TP16 siblings) | Step-5 | StepFun license terms review; TP4 is a short-context probe |
| `kimi-k3-mxfp4-tp16-vllm.yaml` | Kimi K3 | capacity: 16 nodes |
| `kimi-k3.1-pro-mxfp4-tp16-vllm.yaml` | Kimi K3.1 | capacity: 16 nodes; eugr nightly pin; KV-page fix |
| `gemma-4-31b-it-nvfp4-tp1-vllm.yaml` (+ 26B-A4B / 12B / E4B variants) | Gemma 4 | per-item Gemma license confirmation |
| `nemotron-3.5-bolt-74b-a9b-24gb-nvfp4-tp1-vllm.yaml` | Nemotron-H | 1 node; `NemotronH_Omni_Reasoning_V3` needs `--trust-remote-code` |
| `nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml` (revive from `attic/explore/`) | Nemotron-H | 2 nodes; re-open the lane selection first |
| `minimax-m3.1-flash-mxfp8-nvfp4-tp4-vllm.yaml` | MiniMax M3 | **owner review** of the non-commercial license before eval-only shipping |
| `mimo-v2.6-pro-mopd-mxfp4-tp8-vllm.yaml` | MiMo v2 | capacity: 8 nodes |
| `mimo-v2.6-flash-rl-309b-a15b-fp8-tp4-vllm.yaml` | MiMo v2 | optional Xiaomi FP8 arm beside the NVIDIA NVFP4 one |

Checkpoint downloads are deferred to whichever of these items fits capacity and clears its license
gate; this record downloads nothing.

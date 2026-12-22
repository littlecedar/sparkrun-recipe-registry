# dsv41-block-verify-symbol

Pre-exec mod for the FP4-KV arm. It retargets the vendored aneda adapter's
block-verification probability builder from the fork's symbol to the one this
engine tree ships.

| | |
|:--|:--|
| Kind | Pre-exec mod; edits one image file (`/opt/dsv41/adapter/block_verify.py`), one symbol. |
| License | AGPL-3.0-or-later (this repo). |
| Verified | Booting the FP4-KV arm 2026-12-01; see the receipt named below. |

## Why it exists

The adapter's `block_verify.py:106` calls
`dflash_utils.build_dflash_verify_target_probs`. The pinned image's engine tree
(`sglang 0.0.0.dev1+gda64c5cbb`) spells the same function
`build_speculative_verify_target_probs`. Until the name matches, the first
multi-token decode after a long prompt kills the scheduler:

```
AttributeError: module 'sglang.srt.speculative.dflash_utils' has no attribute
'build_dflash_verify_target_probs'. Did you mean:
'build_speculative_verify_target_probs'?
```

at `/opt/dsv41/adapter/block_verify.py:106`, reached through
`AcceptSampling.execute` → `dspark_verify.accept_draft_tokens` →
`verify_cap.py:238` → `folded_result_fence.py:34`.

## Pure rename, not a behavior port

Measured 2026-12-01 by extracting both definitions from their images and
diffing them after substituting the name:

- old (`dsv41-4x-spark:canary-roce`, `dflash_utils.py:1121`):
  `def build_dflash_verify_target_probs(*, next_token_logits: torch.Tensor, sampling_info: Any, draft_token_num: int, bs: int, max_top_k: Optional[int] = None, uniform_top_k_value: Optional[int] = None, use_sparse_topk: bool = True) -> torch.Tensor:`
- new (pinned aneda image, `dflash_utils.py:1130`):
  `def build_speculative_verify_target_probs(*, next_token_logits: torch.Tensor, sampling_info: Any, draft_token_num: int, bs: int, max_top_k: Optional[int] = None, uniform_top_k_value: Optional[int] = None, use_sparse_topk: bool = True) -> torch.Tensor:`

The 71-line bodies are byte-identical after the name; both return
`target_probs.view(bs, draft_token_num, -1).contiguous()`. The adapter's call
uses the same keyword names the old signature took, so the replacement is a
one-symbol retarget.

## Mechanics (fail-closed)

`run.sh` probes both sides before writing:

- the engine file must define `def build_speculative_verify_target_probs(`;
- the adapter file must still contain `build_dflash_verify_target_probs`
  (otherwise it must already contain the new name, which is a no-op).

Then it rewrites that one file, logs the replaced source line(s), re-checks that
the old name is gone and the new one is present, and compiles the result. Any
other state — a missing adapter or engine file, an engine without the new
definition, an adapter with neither name, a failed post-check — aborts the
launch. The image is digest-pinned; a re-pin must fail loudly rather than boot
an adapter that dies on the first long-prompt decode.

The mod is listed **before** `mods/dsv41-sglang-overlay` so the adapter is
correct before the serve command starts.

## Revert

When the image is rebuilt with the retarget (or the adapter is updated), the
old name disappears and this mod becomes a logged no-op; delete it then.

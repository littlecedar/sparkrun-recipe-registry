# Kolibri-1.1 sm_121 port patches

Vendored 2026-12-08 from `MvdB/southbyte-spark-profiles@84be756579964375a73b6df474645b76f29dffba`
(the `vllm/custom/` tree). `recipes/explore/Dockerfile.kolibri-1.1-vllm` is the only consumer.

| file | applies to | change |
|---|---|---|
| `aleph-alpha-inference-2.0.0-sm121.patch` | `aleph_alpha_inference/model/vllm_model.py`, the pure-Python wheel | `_require_supported_gpu` admits compute capability 12.x. `kernels/arch.py:is_blackwell()` stays `major == 10`, so sm_121 keeps the plugin's `mma.sync`/software kernel paths instead of the tcgen05 ones. |
| `fa4-sm120-paged-kv/0001..0008-*.patch` | `vllm-project/flash-attention@1b32c5caf71f5183248bdeda0855d4669b1d8744` | FlashAttention-4 paged KV on SM80/SM120: the six upstream prerequisites (#3150, #3167, #3168, #3173, #2998, and #2954), Dao-AILab/flash-attention#3060, and the SM120 split-selection test expectation that follows from the #2998 tiles. |

## Applying

The guard patch applies inside site-packages, so the plugin file is patched where pip put it:

```bash
site="$(python3 -c 'import os, aleph_alpha_inference; print(os.path.dirname(os.path.dirname(aleph_alpha_inference.__file__)))')"
patch --batch --forward -p1 -d "$site" < aleph-alpha-inference-2.0.0-sm121.patch
```

`--forward` makes a re-apply fail instead of silently reversing the change.

The FA4 series is applied in order with `git am` in a clean checkout of the pinned commit; each file
is a mail patch, so keep it byte-identical. The image then rewrites `flash_attn.cute` imports to
`vllm.vllm_flash_attn.cute` and installs the tree as `vllm/vllm_flash_attn/cute`.
`0008` is the port's own test adjustment, not an upstream commit.

## Licenses

The patch set ships under the MIT license of `southbyte-spark-profiles`. The diff content is
Dao-AILab's flash-attention (Apache-2.0) except `0008`, and the patched plugin is Apache-2.0.

```text
MIT License

Copyright (c) 2026 SouthByte

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

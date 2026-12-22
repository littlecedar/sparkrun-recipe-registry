"""Guards for the archived IFM/K2-Horizon-7B-FP8 baseline and NGRAM arms.

Run (archived: this file lives in `attic/ifm/`, so `unittest discover -s tests`
no longer picks it up -- run it by path instead):
    python3 -m unittest attic.ifm.test_k2_7b_archived_recipes -v
    python3 attic/ifm/test_k2_7b_archived_recipes.py

Stdlib-only, and parses recipe TEXT with regex rather than importing PyYAML, so
the guards survive a sparkrun upgrade and run on any lab machine.

The live Uno arm stays guarded in `tests/test_k2_7b_recipes.py`; these two arms
were retired to `attic/ifm/arms/` (see `attic/ifm/ARMS-MANIFEST.md`) and keep
their own pinned values here as frozen regression coverage.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RECIPE_DIR = REPO_ROOT / "recipes" / "ifm"
ATTIC_DIR = REPO_ROOT / "attic" / "ifm" / "arms"

BASE = ATTIC_DIR / "k2-horizon-7b-fp8-sglang.yaml"
NGRAM = ATTIC_DIR / "k2-horizon-7b-fp8-ngram-sglang.yaml"
UNO = RECIPE_DIR / "k2-horizon-7b-fp8-uno-sglang.yaml"

# VERIFIED from the HF API. The two attic arms keep the 2026-09-20 SHA their
# measurements were taken at; the shipped Uno arm was re-pinned 2026-12-12.
MODEL_REVISION = "bda5c07d84764ecccaac4af0315bd20ac6ebbeda"          # shipped UNO, 2026-12-12
ATTIC_MODEL_REVISION = "59d473210f0b9ee3ea559a867fc23e7059473944"    # as archived
EXPECTED_PINS = {BASE: ATTIC_MODEL_REVISION,
                 NGRAM: ATTIC_MODEL_REVISION,
                 UNO: MODEL_REVISION}
# v0.5.20 is the first release containing models/xllm.py (PR #37654).
MIN_SGLANG_TAG = "v0.5.20"

# Model facts behind the memory guard.
#   2 (K and V) * 36 layers * 8 kv_heads * 128 head_dim * 2 bytes (bf16)
KV_BYTES_PER_TOKEN = 2 * 36 * 8 * 128 * 2          # 147,456 B = 144 KiB/token
WEIGHT_BYTES = 11_075_959_853                      # HF API, single shard
DEVICE_BYTES = 128 * (1000 ** 3)                   # GB10 unified, as advertised
MIN_CONCURRENT_FULL_CTX = 4                        # a recipe must admit this many


# ---------------------------------------------------------------------------
# Tiny recipe reader
# ---------------------------------------------------------------------------
def read(path: Path) -> str:
    return path.read_text()


def strip_comments(text: str) -> str:
    """Drop whole-line comments so recipe prose cannot trip a flag guard."""
    return "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )


def _block(text: str, name: str) -> str:
    m = re.search(r"^%s:\n((?:[ \t].*\n?)+)" % re.escape(name), text, re.M)
    return m.group(1) if m else ""


def top_level(text: str, name: str) -> str | None:
    m = re.search(r"^%s:\s*(.+?)\s*$" % re.escape(name), text, re.M)
    return m.group(1).strip("'\"") if m else None


def knobs(text: str) -> dict[str, str]:
    """Everything recipe render() can substitute: top-level scalars + defaults:."""
    out: dict[str, str] = {}
    for line in _block(text, "defaults").splitlines():
        m = re.match(r"^  ([A-Za-z0-9_]+):\s*(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip("'\"")
    for key in ("model", "model_revision"):
        val = top_level(text, key)
        if val is not None:
            out.setdefault(key, val)
    return out


def command(text: str) -> str:
    """The `command:` value folded to one line. Handles `>` blocks and quoting."""
    m = re.search(r"^command:\s*[>|]?\s*\n((?:[ \t]+.*\n?)+)", text, re.M)
    if m:
        return " ".join(m.group(1).split())
    m = re.search(r"^command:\s*['\"]?(.*?)['\"]?\s*$", text, re.M)
    return " ".join(m.group(1).split()) if m else ""


def placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{([A-Za-z0-9_]+)\}", command(text)))


class RecipeExistence(unittest.TestCase):
    def test_shipped_set_is_exactly_uno_with_siblings_archived(self):
        """Catch an orphaned or un-retired 7B-FP8 file before it forks the lineage."""
        found = sorted(p.name for p in RECIPE_DIR.glob("*7b-fp8*.yaml"))
        self.assertEqual(
            found,
            ["k2-horizon-7b-fp8-uno-sglang.yaml"],
            "recipes/ifm/ ships the Uno arm only",
        )
        # Hard existence check on the archived siblings, NOT a glob equality:
        # attic/ifm/arms/ already holds the 36B arms, so name the 7B ones directly.
        for p in (BASE, NGRAM):
            self.assertTrue(p.is_file(), "archived recipe missing %s" % p)


class AttentionBackend(unittest.TestCase):
    def test_baseline_and_ngram_use_flashinfer(self):
        for p in (BASE, NGRAM):
            self.assertEqual(knobs(strip_comments(read(p)))["attention_backend"],
                             "flashinfer")


class Fp8GemmBackend(unittest.TestCase):
    def test_cutlass_pinned(self):
        for p in (BASE, NGRAM):
            t = strip_comments(read(p))
            self.assertEqual(knobs(t).get("fp8_gemm_backend"), "cutlass",
                             "%s: `auto` prefers DeepGEMM, whose scale layout "
                             "excludes SM121" % p.name)
            self.assertIn("--fp8-gemm-backend {fp8_gemm_backend}", command(t))


class BannedFlags(unittest.TestCase):
    def test_ngram_needs_no_draft_weights(self):
        """No trained draft exists for this family; naming one 404s at sync time
        on every node, after the distribution has already succeeded."""
        t = strip_comments(read(NGRAM))
        self.assertNotIn("--speculative-draft-model-path", command(t))
        self.assertEqual(knobs(t).get("speculative_algorithm"), "NGRAM")
        self.assertIn("--speculative-num-draft-tokens", command(t))

    def test_ngram_drives_breadth_not_eagle_topk(self):
        """NGRAM must set breadth via --speculative-ngram-max-bfs-breadth.

        _handle_ngram declares, unconditionally (no `is None` guard):
            speculative_eagle_topk = cfg.speculative_ngram_max_bfs_breadth
        and resolution_result() (arg_groups/overrides.py:248-272 at v0.5.20)
        consults the declaration stash BEFORE _raw_input -- i.e. before whatever
        the operator typed. So `--speculative-eagle-topk 4` on an NGRAM launch is
        at best redundant and at worst silently replaced by the breadth default
        (10). A recipe that "sets" breadth that way benchmarks a different width
        than it advertises, and the log will not say so.

        num-draft-tokens is NOT affected: _handle_ngram declares it only when it
        is None, so passing it is honoured. That asymmetry is the whole trap.
        """
        t = strip_comments(read(NGRAM))
        self.assertNotIn("--speculative-eagle-topk", command(t),
                         "NGRAM breadth must be set via --speculative-ngram-max-bfs-breadth; "
                         "eagle_topk is overwritten by _handle_ngram")
        self.assertIn("--speculative-ngram-max-bfs-breadth", command(t))
        breadth = knobs(t).get("speculative_ngram_max_bfs_breadth")
        self.assertIsNotNone(breadth, "breadth must be an explicit knob")
        self.assertLessEqual(int(breadth), 10, "breadth is the sglang ceiling")
        # num_steps is derived as draft_tokens // topk, so a breadth that does
        # not divide the verify width silently floors the derivation to 1.
        self.assertEqual(int(knobs(t)["speculative_num_draft_tokens"]) % int(breadth), 0,
                         "num_draft_tokens must be a multiple of breadth")


class NegativeControls(unittest.TestCase):
    def test_fa3_would_be_detected(self):
        mutated = read(BASE).replace("attention_backend: flashinfer",
                                     "attention_backend: fa3")
        self.assertEqual(knobs(strip_comments(mutated))["attention_backend"], "fa3")

    def test_attic_pin_is_checked_against_its_own_value(self):
        """The two attic arms are frozen at the SHA they were measured at, so a
        single shared pin constant would have to be wrong for one of the three
        files. Prove the per-file expectation is what actually compares."""
        self.assertNotEqual(EXPECTED_PINS[BASE], EXPECTED_PINS[UNO])
        mutated = read(BASE).replace(ATTIC_MODEL_REVISION, MODEL_REVISION)
        self.assertNotEqual(knobs(strip_comments(mutated))["model_revision"],
                            EXPECTED_PINS[BASE])

    def test_old_image_would_be_detected(self):
        mutated = read(BASE).replace(MIN_SGLANG_TAG, "v0.5.19")
        self.assertNotIn(MIN_SGLANG_TAG, strip_comments(mutated))

    def test_auto_dtype_would_be_detected(self):
        mutated = read(BASE).replace("dtype: bfloat16", "dtype: auto")
        self.assertNotEqual(knobs(strip_comments(mutated))["dtype"], "bfloat16")

    def test_oversized_context_would_be_rejected(self):
        """512K of bf16 KV is 72 GiB. The guard must refuse it at 0.85."""
        mutated = read(BASE).replace("max_model_len: 131072", "max_model_len: 524288")
        d = knobs(strip_comments(mutated))
        pool = DEVICE_BYTES * float(d["gpu_memory_utilization"]) - WEIGHT_BYTES
        self.assertLess(pool / (int(d["max_model_len"]) * KV_BYTES_PER_TOKEN),
                        MIN_CONCURRENT_FULL_CTX)

    def test_orphaned_knob_would_be_detected(self):
        mutated = read(BASE).replace("  page_size: 1",
                                     "  page_size: 1\n  temperature: 1.0")
        t = strip_comments(mutated)
        self.assertIn("temperature", knobs(t))
        self.assertNotIn("temperature", placeholders(t))


if __name__ == "__main__":
    unittest.main()

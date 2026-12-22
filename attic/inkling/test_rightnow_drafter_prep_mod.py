"""Guards for the `rightnow-drafter-prep` mod.

Run (archived: this file lives in `attic/inkling/`, so `unittest discover -s tests`
no longer picks it up -- run it by path instead):
    python3 -B -m unittest attic.inkling.test_rightnow_drafter_prep_mod -v
    python3 attic/inkling/test_rightnow_drafter_prep_mod.py

Stdlib-only, like every other test here (AGENTS.md: "tools/ and tests/ are
stdlib-only, on purpose").

Why these exist. The mod publishes the ~1.9 GB prepared drafter that vLLM opens
as `/cache/runtime/rightnow-mini/drafter-<rev>/model.safetensors`, and a boot
receipt showed vLLM reporting the directory as 1.78 GiB on EXT4 while `safe_open`
raised ENOENT on that exact file in the same second. Two real defects made that
possible, and both are reproduced here against the real `run.sh`:

  1. the reuse test was `[ -s "$OUT/model.safetensors" ]` -- so any directory
     that merely held a weight file (or a config from an earlier attempt) was
     reused, and nothing recorded what was published;
  2. `build_drafter.py` copies every non-.safetensors, non-config file from the
     drafter snapshot, so the snapshot's shard index landed beside the single
     generated weight file: a size probe can then report the index metadata total
     while vLLM resolves the index and never opens `model.safetensors`.

The mod now writes a `.complete` sentinel (both revisions + the weight file's
bytes) last, after verifying the layout, and publishes a sibling temp directory
with one rename. These guards drive the real script against a same-basename stub
`build_drafter.py` (MOD_DIR derives from BASH_SOURCE, so the stub is picked up)
and assert every branch: no output, config-only, weights-only, both without a
sentinel, both with a matching sentinel, and a config-only staged snapshot
(fail-closed). The negative side matters most: a guard that only shows the happy
path would have passed before this fix too.
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = REPO_ROOT / "attic" / "inkling" / "mods" / "rightnow-drafter-prep"
MOD_SCRIPT = MOD_DIR / "run.sh"

# The pure vocab-width helpers are stdlib-only on purpose: importing the module
# must not pull in torch (the clamp skips before that import when the base
# declares no unpadded width).
sys.path.insert(0, str(MOD_DIR))
import clamp_drafter_vocab  # noqa: E402

MODEL_REV = "testmodelrevc9d02830"
DRAFTER_REV = "testdrafterrev4f9088ea"

# Stand-in for the vendored script: builds a directory that is a *valid* single
# checkpoint plus the shard index the real script copies out of the snapshot, and
# records where it was told to build (so the test can prove the build happened in
# a sibling temp dir, not at the published path).
STUB = '''#!/usr/bin/env python3
import json
import os
import struct
import sys

_model, _drafter, out = sys.argv[1:4]
marker = os.environ.get("MOD_TEST_STUB_MARKER")
if marker:
    with open(marker, "a", encoding="utf-8") as fh:
        fh.write(out + "\\n")
os.makedirs(out, exist_ok=True)
header = {"w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}
blob = json.dumps(header).encode("utf-8")
with open(os.path.join(out, "model.safetensors"), "wb") as fh:
    fh.write(struct.pack("<Q", len(blob)))
    fh.write(blob)
    fh.write(struct.pack("<f", 1.0))
with open(os.path.join(out, "config.json"), "w", encoding="utf-8") as fh:
    json.dump({"architectures": ["DFlash2Qwen3ForCausalLM"]}, fh)
with open(os.path.join(out, "model.safetensors.index.json"), "w", encoding="utf-8") as fh:
    json.dump({"metadata": {"total_size": 1900000000}, "weight_map": {"w": "model.safetensors"}}, fh)
'''


def write_weight(path: Path) -> int:
    """A minimal but real safetensors file (8-byte length, JSON header, data)."""
    header = {"w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}
    blob = json.dumps(header).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(struct.pack("<Q", len(blob)))
        fh.write(blob)
        fh.write(struct.pack("<f", 1.0))
    return path.stat().st_size


def write_sentinel(out: Path, *, bytes_: int | None = None, drafter_rev: str = DRAFTER_REV,
                   model_rev: str = MODEL_REV, prep_version: int = 2,
                   target_vocab: int | None = None) -> int:
    size = out.joinpath("model.safetensors").stat().st_size if bytes_ is None else bytes_
    out.mkdir(parents=True, exist_ok=True)
    meta = {
        "prep_version": prep_version,
        "drafter_revision": drafter_rev,
        "model_revision": model_rev,
        "bytes": size,
        "written_at": "2026-12-12T00:00:00Z",
    }
    if target_vocab is not None:
        meta["target_vocab"] = target_vocab
    out.joinpath(".complete").write_text(json.dumps(meta), encoding="utf-8")
    return size


def strip_comment_lines(text: str) -> str:
    """Drop whole-line `#` comments so the header prose is inert to the scan."""
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


class Harness:
    """A temp tree holding the mod copy, its stub, the HF cache and the output."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.hub = root / "hub"
        self.cache = root / "cache"
        self.logdir = self.cache / "modlogs"
        self.prepared = self.cache / "rightnow-mini" / ("drafter-" + DRAFTER_REV)
        self.marker = root / "stub-runs.txt"
        self.work = root / "mod"
        self.work.mkdir(parents=True)
        shutil.copy2(MOD_SCRIPT, self.work / "run.sh")
        shutil.copy2(MOD_DIR / "clamp_drafter_vocab.py", self.work / "clamp_drafter_vocab.py")
        self.work.joinpath("build_drafter.py").write_text(STUB, encoding="utf-8")
        self.cache.mkdir(parents=True, exist_ok=True)

    def snapshot(self, repo: str, rev: str, *, config: bool = True, weights: bool = True) -> Path:
        d = self.hub / repo / "snapshots" / rev
        d.mkdir(parents=True, exist_ok=True)
        if config:
            d.joinpath("config.json").write_text("{}", encoding="utf-8")
        if weights:
            write_weight(d / "model.safetensors")
        return d

    def stage_snapshots(self, *, drafter_config: bool = True, drafter_weights: bool = True) -> None:
        self.snapshot("models--thinkingmachines--Inkling-2-Mini", MODEL_REV)
        self.snapshot("models--incoai--Inkling-2-Mini-DFlash2", DRAFTER_REV,
                      config=drafter_config, weights=drafter_weights)

    def run(self, timeout: int = 120) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("MOD_")}
        env.setdefault("PATH", "/usr/bin:/bin")
        env.update({
            "MOD_HUB": str(self.hub),
            "MOD_PREPARED": str(self.prepared),
            "MOD_LOGDIR": str(self.logdir),
            "MOD_CACHEDIR": str(self.cache),
            "MOD_MODEL_REV": MODEL_REV,
            "MOD_DRAFTER_REV": DRAFTER_REV,
            "MOD_TEST_STUB_MARKER": str(self.marker),
        })
        return subprocess.run(
            ["bash", str(self.work / "run.sh")],
            capture_output=True, text=True, timeout=timeout, env=env, cwd=str(self.work),
        )

    def stub_runs(self) -> list[str]:
        if not self.marker.is_file():
            return []
        return [ln for ln in self.marker.read_text(encoding="utf-8").splitlines() if ln]

    def log_text(self) -> str:
        return self.logdir.joinpath("rightnow-drafter-prep.log").read_text(encoding="utf-8")

    def published_weights(self) -> list[Path]:
        return sorted(self.prepared.glob("*.safetensors"))

    def stray_dirs(self) -> list[Path]:
        parent = self.prepared.parent
        return sorted(p for p in parent.iterdir() if p != self.prepared) if parent.is_dir() else []


class ModShape(unittest.TestCase):
    def test_mod_is_executable_and_declares_its_contract(self):
        self.assertTrue(MOD_SCRIPT.is_file(), "missing %s" % MOD_SCRIPT)
        self.assertTrue(MOD_SCRIPT.stat().st_mode & 0o111, "%s not executable" % MOD_SCRIPT)
        src = MOD_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", src)
        self.assertIn("SPDX-License-Identifier: AGPL-3.0-or-later", src)

    def test_stdout_is_not_redirected_away_from_the_launch_log(self):
        # The decision must reach remote-stage/launch.log; `exec >>"$LOG" 2>&1`
        # is what hid it during the failed boots.
        self.assertNotIn("exec >>", strip_comment_lines(MOD_SCRIPT.read_text(encoding="utf-8")))

    def test_structural_guards_present(self):
        src = strip_comment_lines(MOD_SCRIPT.read_text(encoding="utf-8"))
        for token in (
            'tee -a "$LOG"',
            "reown()",
            'findmnt -T "$CACHE_ROOT"',
            "stat -c '%d %i %s %u:%g'",
            "model*.safetensors.index.json",
            'TMP="$OUT.tmp.$$"',
            'mv "$TMP" "$OUT"',
            "clamp_drafter_vocab.py",
            "prep_version",
            ".complete",
        ):
            self.assertIn(token, src, "mod lost %r" % token)


class SelfHealing(unittest.TestCase):
    """Every incomplete state is rebuilt; only a matching sentinel is reused."""

    def test_missing_output_is_built_and_published(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(1, len(h.stub_runs()), "stub must run exactly once")
            self.assertNotEqual(str(h.prepared), h.stub_runs()[0],
                                "build must land in the sibling temp dir, not at OUT")
            self.assertTrue(h.prepared.joinpath(".complete").is_file())
            meta = json.loads(h.prepared.joinpath(".complete").read_text(encoding="utf-8"))
            self.assertEqual(2, meta["prep_version"])
            self.assertEqual(DRAFTER_REV, meta["drafter_revision"])
            self.assertEqual(MODEL_REV, meta["model_revision"])
            self.assertEqual(h.published_weights()[0].stat().st_size, meta["bytes"])
            self.assertNotIn("target_vocab", meta,
                             "the harness's base config declares no unpadded width")
            self.assertEqual([h.prepared / "model.safetensors"], h.published_weights())
            self.assertEqual([], list(h.prepared.glob("model*.safetensors.index.json")),
                             "the snapshot's shard index must not be published")
            self.assertEqual([], h.stray_dirs(), "temp/pre-publish dirs must be gone")
            log = h.log_text()
            self.assertIn("no .complete -> rebuilding", log)
            self.assertIn("cache root: ", log)
            if shutil.which("findmnt"):
                self.assertIn("findmnt: ", log)
            self.assertIn("published: ", log)

    def test_config_only_output_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            h.prepared.mkdir(parents=True)
            h.prepared.joinpath("config.json").write_text("{}", encoding="utf-8")
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(1, len(h.stub_runs()))
            self.assertTrue(h.prepared.joinpath("model.safetensors").is_file())
            self.assertTrue(h.prepared.joinpath(".complete").is_file())
            self.assertEqual([], h.stray_dirs())

    def test_weights_only_output_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            write_weight(h.prepared / "model.safetensors")
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(1, len(h.stub_runs()))
            self.assertIn("no .complete sentinel", h.log_text())
            self.assertEqual([], list(h.prepared.glob("model*.safetensors.index.json")))
            self.assertTrue(h.prepared.joinpath(".complete").is_file())

    def test_both_files_without_sentinel_are_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            h.prepared.mkdir(parents=True)
            h.prepared.joinpath("config.json").write_text("{}", encoding="utf-8")
            stale = h.prepared.joinpath("model.safetensors")
            stale.write_bytes(b"\0" * 4096)  # not a checkpoint: no header, no tensors
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(1, len(h.stub_runs()))
            meta = json.loads(h.prepared.joinpath(".complete").read_text(encoding="utf-8"))
            self.assertNotEqual(4096, meta["bytes"], "the stale file must be replaced, not adopted")
            self.assertIn("no .complete sentinel", h.log_text())

    def test_matching_sentinel_is_reused_without_running_the_build(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            h.prepared.mkdir(parents=True)
            h.prepared.joinpath("config.json").write_text("{}", encoding="utf-8")
            size = write_weight(h.prepared / "model.safetensors")
            write_sentinel(h.prepared, bytes_=size)
            sentinel_before = h.prepared.joinpath(".complete").read_text(encoding="utf-8")
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual([], h.stub_runs(), "a verified directory must not be rebuilt")
            self.assertEqual(sentinel_before, h.prepared.joinpath(".complete").read_text(encoding="utf-8"))
            self.assertIn("sentinel ok -> reusing %d B" % size, h.log_text())

    def test_sentinel_byte_mismatch_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            h.prepared.mkdir(parents=True)
            h.prepared.joinpath("config.json").write_text("{}", encoding="utf-8")
            write_weight(h.prepared / "model.safetensors")
            write_sentinel(h.prepared, bytes_=1900000000)
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(1, len(h.stub_runs()))
            self.assertIn("sentinel bytes", h.log_text())

    def test_sentinel_revision_mismatch_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            h.prepared.mkdir(parents=True)
            h.prepared.joinpath("config.json").write_text("{}", encoding="utf-8")
            write_weight(h.prepared / "model.safetensors")
            write_sentinel(h.prepared, drafter_rev="someolddrafterrev")
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(1, len(h.stub_runs()))
            self.assertIn("sentinel drafter_revision", h.log_text())

    def test_clamp_is_a_noop_without_a_declared_unpadded_vocab(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            reports = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.startswith("{")]
            self.assertEqual("skipped", reports[-1]["state"])
            self.assertEqual([], reports[-1]["sliced"])
            config = json.loads(h.prepared.joinpath("config.json").read_text(encoding="utf-8"))
            self.assertNotIn("vocab_size", config, "a no-op must not rewrite the drafter config")
            self.assertFalse(h.prepared.joinpath(".vocab_clamp.json").exists(),
                             "the clamp sidecar is bookkeeping, not a published artefact")

    def test_prep_version_1_sentinel_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            h.prepared.mkdir(parents=True)
            h.prepared.joinpath("config.json").write_text("{}", encoding="utf-8")
            write_weight(h.prepared / "model.safetensors")
            write_sentinel(h.prepared, prep_version=1)
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(1, len(h.stub_runs()),
                             "a prep_version-1 directory still holds the 201024-wide drafter")
            self.assertIn("sentinel prep_version", h.log_text())
            meta = json.loads(h.prepared.joinpath(".complete").read_text(encoding="utf-8"))
            self.assertEqual(2, meta["prep_version"])

    def test_prep_version_2_sentinel_is_reused(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots()
            h.prepared.mkdir(parents=True)
            h.prepared.joinpath("config.json").write_text("{}", encoding="utf-8")
            size = write_weight(h.prepared / "model.safetensors")
            write_sentinel(h.prepared, bytes_=size, prep_version=2)
            proc = h.run()
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual([], h.stub_runs())

    def test_config_only_snapshot_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.stage_snapshots(drafter_weights=False)
            proc = h.run()
            self.assertNotEqual(0, proc.returncode, "a config-only snapshot must abort the launch")
            self.assertEqual([], h.stub_runs())
            self.assertFalse(h.prepared.exists())
            self.assertIn("no *.safetensors", h.log_text())

    def test_missing_model_snapshot_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            h = Harness(Path(td))
            h.snapshot("models--incoai--Inkling-2-Mini-DFlash2", DRAFTER_REV)
            proc = h.run()
            self.assertNotEqual(0, proc.returncode)
            self.assertEqual([], h.stub_runs())
            self.assertIn("no config.json", h.log_text())


class ClampVocabHelpers(unittest.TestCase):
    """The pure width and slice plan the clamp decides before loading weights."""

    def test_unpadded_width_wins_over_the_padded_vocab(self):
        self.assertEqual((200058, 201024), clamp_drafter_vocab.resolve_target_vocab(
            {"text_config": {"vocab_size": 201024, "unpadded_vocab_size": 200058}}))
        self.assertEqual((200058, 201024), clamp_drafter_vocab.resolve_target_vocab(
            {"vocab_size": 201024, "unpadded_vocab_size": 200058}))

    def test_undeclared_target_is_a_noop(self):
        self.assertEqual((None, None), clamp_drafter_vocab.resolve_target_vocab({}))
        self.assertEqual((None, None), clamp_drafter_vocab.resolve_target_vocab(
            {"text_config": {"vocab_size": 201024}}))
        self.assertEqual(([], []), clamp_drafter_vocab.slice_plan({}, 200058, 201024))

    def test_slice_plan_names_the_padded_vocab_tensors(self):
        shapes = {
            "embed_tokens.weight": [201024, 3584],
            "lm_head.weight": [201024, 3584],
            "model.layers.0.mlp.down_proj.weight": [3584, 7456],
        }
        self.assertEqual((["embed_tokens.weight", "lm_head.weight"], []),
                         clamp_drafter_vocab.slice_plan(shapes, 200058, 201024))

    def test_slice_plan_fails_closed_on_an_oversized_non_vocab_tensor(self):
        self.assertEqual(([], ["fused.weight"]),
                         clamp_drafter_vocab.slice_plan({"fused.weight": [300000, 8]},
                                                        200058, 201024))


if __name__ == "__main__":
    unittest.main()

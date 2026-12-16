"""Every tracked recipe declares its node-allocation hint.

`defaults.tensor_parallel` is what the scheduler reads to size a job
(`core/parallelism.py`, `api/_hosts.py`); `min_nodes`/`max_nodes` only state
cluster intent. A recipe that leaves the key out silently defaults to one rank,
which is correct for a single-node lane but indistinguishable from an omission.
This guard makes the hint explicit everywhere and keeps the exemptions honest.

Stdlib only: the repo's test venv has no YAML parser, and the shape needed here
is one key inside one top-level block, so this reads the file as text. Nested
`mods/` trees are payload shipped to the container, not registry recipes.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RECIPES = REPO_ROOT / "recipes"

#: Recipes whose lane has no torch rank world for sparkrun to size. Each entry
#: must still lack the key; a file that gains one, or disappears, fails the
#: guard so this list cannot rot.
EXEMPT = {
    # CPU lanes: no GPU rank is placed.
    "recipes/decision/d3-edge-decision-vllm-srun.yaml": "CPU vllm-srun lane",
    "recipes/decision/kai-0.6b-decision-vllm-srun.yaml": "CPU vllm-srun lane",
    "recipes/decision/kev-0.8b-decision-serve.yaml": "CPU pip-serve lane",
    "recipes/decision/laya-decision-serve.yaml": "CPU pip-serve lane",
    "recipes/decision/nox-4b-decision-vllm-srun.yaml": "CPU vllm-srun lane",
    "recipes/decision/sol-2b-decision-vllm-srun.yaml": "CPU vllm-srun lane",
    "recipes/decision/timestral-209m-forecast-cpu.yaml": "CPU forecast lane",
    "recipes/media/kokoro-82m-tts-cpu.yaml": "CPU TTS lane",
    "recipes/media/phonon-31m-tts-cpu.yaml": "CPU TTS lane",
    "recipes/media/zz-pyannote-community-1-diarization-cpu.yaml": "CPU diarization lane",
    # Script/diffusion lanes: one process, no engine rank world.
    "recipes/media/audio8-realistic-air-0.6b-bf16-transformers-tts.yaml": "transformers script",
    "recipes/media/idol-1.8b-bf16-3dgs-script.yaml": "3DGS script",
    "recipes/media/kromoss-mossimage-5b-bf16-diffusers-script.yaml": "diffusers script",
    "recipes/media/ltx-2.5-22b-nvfp4-t2v-comfyui-script.yaml": "ComfyUI script",
    "recipes/media/moss-image-sft-5b-bf16-diffusers-script.yaml": "diffusers script",
    "recipes/media/qwen-image-2.1-turbo-7b-bf16-diffusers-script.yaml": "diffusers script",
    "recipes/media/viggle-remake-h3-lora-v2v-comfyui-script.yaml": "ComfyUI script",
    "recipes/media/zz-inworld-voice-isolator-gpu-script.yaml": "single-GPU script",
    "recipes/media/zz-qwen-image-2.1-turbo-4step-diffusers-script.yaml": "diffusers script",
    "recipes/embed/mistral-multimodal-embed-1b-transformers.yaml": "transformers script",
    # Internal-parallelism serving engines: stages/replicas live inside one
    # launch, so a rank hint would misdescribe it.
    "recipes/explore/zz-haru-4b-bf16-duplex-s2s-vllm-omni.yaml": "vllm-omni stage pipeline",
    "recipes/media/drama-3-35b-a3b-fp8-vllm-omni-tts.yaml": "vllm-omni stage pipeline",
    "recipes/media/qwen-image-2.1-turbo-7b-bf16-vllm-omni.yaml": "vllm-omni stage pipeline",
    "recipes/media/zz-minimax-h3-fl2va-t2va-sglang.yaml": "sglang diffusion stages",
    # Picom: the engine runs TP=4 itself and the vllm runtime reads the key as
    # a torch contract; setting it appends --nnodes/--node-rank and makes the
    # native path wait on a rendezvous port the engine never binds.
    "recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m.yaml": "internal TP=4 launcher; vllm runtime would add torch flags",
    "recipes/ds4/deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml": "internal TP=4 launcher; vllm runtime would add torch flags",
    "recipes/ds4/zz-ds4-1017-picom-interleave.yaml": "internal TP=4 launcher; vllm runtime would add torch flags",
    "recipes/ds4/zz-ds4-1017-picom-memory-growth.yaml": "internal TP=4 launcher; vllm runtime would add torch flags",
    "recipes/ds4/zz-ds4-1017-picom-engram-prefault.yaml": "internal TP=4 launcher; vllm runtime would add torch flags",
    "recipes/ds4/zz-ds4-1017-picom-weight-map.yaml": "internal TP=4 launcher; vllm runtime would add torch flags",
    # Aneda: same four-rank engine, and `test_ds4_recipes.AnedaContract`
    # forbids the key outright; rank comes from ANEDA_NODE_RANK.
    "recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml": "AnedaContract forbids the key; launcher owns the rank",
    "recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml": "AnedaContract forbids the key; launcher owns the rank",
    "recipes/ds4/deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml": "AnedaContract forbids the key; launcher owns the rank",
    "recipes/ds4/deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml": "AnedaContract forbids the key; launcher owns the rank",
}


def recipe_files(root: Path) -> list[Path]:
    """Registry recipes under *root*, excluding nested mod payloads."""
    out = []
    for path in sorted(root.rglob("*.yaml")):
        rel = path.relative_to(root.parent).as_posix()
        if "/mods/" in rel or ".sync-conflict-" in path.name:
            continue
        out.append(path)
    return out


def declares_hint(path: Path) -> bool:
    """True when the file's `defaults:` block sets `tensor_parallel`."""
    in_defaults = False
    for line in path.read_text().splitlines():
        if line.startswith("defaults:"):
            in_defaults = True
            continue
        if not in_defaults:
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            return False
        if line.lstrip().startswith("tensor_parallel:"):
            return True
    return False


def missing_hints(root: Path = RECIPES) -> list[str]:
    """One message per recipe that lacks the hint, naming its file."""
    failures = []
    for path in recipe_files(root):
        rel = path.relative_to(root.parent).as_posix()
        if rel in EXEMPT or declares_hint(path):
            continue
        failures.append(
            "%s: missing defaults.tensor_parallel (add the real rank count, or an "
            "EXEMPT entry with the reason)" % rel
        )
    return failures


class NodeHintGuard(unittest.TestCase):
    def test_every_recipe_declares_a_hint(self):
        failures = missing_hints()
        self.assertEqual([], failures, "\n".join(failures))

    def test_exemptions_are_current(self):
        stale = []
        for rel, reason in EXEMPT.items():
            path = REPO_ROOT / rel
            if not path.is_file():
                stale.append("%s: exempted for '%s' but the file is gone" % (rel, reason))
            elif declares_hint(path):
                stale.append("%s: exempted for '%s' but now declares the hint" % (rel, reason))
        self.assertEqual([], stale, "\n".join(stale))

    def test_negative_control_reports_a_dropped_hint(self):
        source = REPO_ROOT / "recipes/qwen4/zz-qwen3.8-flash-next-ud-q3k-xl-llamacpp.yaml"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "recipes/probe/dropped.yaml"
            target.parent.mkdir(parents=True)
            kept = [
                line
                for line in source.read_text().splitlines(keepends=True)
                if not line.lstrip().startswith("tensor_parallel:")
            ]
            target.write_text("".join(kept))
            failures = missing_hints(Path(tmp) / "recipes")
        self.assertTrue(
            any("recipes/probe/dropped.yaml" in f for f in failures),
            "negative control did not report the dropped key: %r" % (failures,),
        )


if __name__ == "__main__":
    unittest.main()

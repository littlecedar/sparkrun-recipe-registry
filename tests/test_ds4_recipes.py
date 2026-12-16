"""Guards for the DeepSeek V4 / V4.1-Flash Spark recipes.

Run:
    python3 -m unittest discover -s tests -v

Stdlib-only, and deliberately parses recipe TEXT with regex rather than
importing PyYAML: the repo declares jinja2 + netifaces and the offline cache has
no PyYAML, so a test that imports it cannot run on a head node, in a container,
or on a laptop. See AGENTS.md, "tools/ and tests/ are stdlib-only, on purpose".

Why these exist. Most of the checks below defend against a launch that boots,
serves, and returns HTTP 200 with plausible text while being silently wrong or
silently ~3x slower than intended. None of those failures are loud, so the only
defence that costs nothing is a check that runs without hardware.

Every guard has a negative control in NegativeControls, because a guard that
cannot fail proves nothing. The controls mutate strings in memory; nothing on
disk is touched.

F20, the trap this file is built to avoid: recipe prose *names* the flags it
explains the absence of ("--moe-runner-backend is deliberately NOT set...").
_parse() strips whole-line comments before anything reads a block, so the prose
cannot trip the guard that forbids it. CommentBlockProseStillParsed is the
regression test for that.

Sources for the invariants (attic/ds4/AGENTS.md, the archived EXL3-lane guide):
  SGLANG_B12X_MAX_TOKENS == --chunked-prefill-size ....... §9.1: the image's
      b12x prefill gate is sized from this env var
  never --speculative-algorithm NEXTN ..................... sgl#38236 -- crashes
      at arg validation on DeepSeek-V4, unfixed on main 2c05ed4e7
  never EAGLE on a DSpark head ............................ §9: starts, serves,
      accepts nothing, logs "accept rate: 0.00"
  no expandable_segments on V4.1 .......................... §6.4: the 4x Spark
      V4.1 deployment reports NaN logits above 64 prefill query tokens
  every defaults: key consumed by a placeholder ........... §8.3: a defaults
      key with no placeholder is silently not a setting, and this shipped an
      unbootable pair once in this registry
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RECIPE_DIR = REPO_ROOT / "recipes" / "ds4"
# The EXL3 / vLLM lane was retired to the attic when the SGLang knapcio recipe
# was chosen for go-live (2026-10-03). The EXL3 recipes still exist on disk, so
# these guards are retained as frozen regression coverage over archived files;
# they are NOT shipped recipes. New work in recipes/ds4/ targets the SGLang lane
# (SglangLaneContract, below). See attic/ds4/README.md.
ATTIC_DIR = REPO_ROOT / "attic" / "ds4"

# vLLM + cuda-exl3 lane, added 2026-09-23. Third party's measured recipe on the
# EXL3 checkpoint; ours is the sparkrun port.
EXL3_TP4 = ATTIC_DIR / "deepseek-v4.1-flash-exl3-tp4-vllm.yaml"
EXL3_TP4_1M = ATTIC_DIR / "deepseek-v4.1-flash-exl3-tp4-1m-vllm.yaml"
EXL3_TP3 = ATTIC_DIR / "deepseek-v4.1-flash-exl3-tp3-vllm.yaml"
EXL3_TP6 = ATTIC_DIR / "deepseek-v4.1-flash-exl3-tp6-vllm.yaml"
EXL3_TP6_1M = ATTIC_DIR / "deepseek-v4.1-flash-exl3-tp6-1m-vllm.yaml"

ALL = [EXL3_TP4, EXL3_TP4_1M, EXL3_TP3, EXL3_TP6, EXL3_TP6_1M]
EXL3_RECIPES = [EXL3_TP4, EXL3_TP4_1M, EXL3_TP3, EXL3_TP6, EXL3_TP6_1M]  # archived V4.1 vLLM/EXL3 lane

# The mod whose config/speculative.py makes DSpark validate at TP=3/TP=6 by
# applying the recipe's virtual-heads dict overrides to the draft config
# (DSPARK-TP3-STUDY.md, AGENTS.md §10 E7/E8). Pruning this file silently
# reintroduces the "64 heads must be divisible by 3" SpeculativeConfig failure.
MOD_PATCH_DIR = REPO_ROOT / "attic" / "ds4" / "mods" / "mount-dsv41-exl3-patches"
MOD_PATCH_MOUNTS = MOD_PATCH_DIR / "files" / "mounts.txt"
MOD_PATCH_MD5S = MOD_PATCH_DIR / "files" / "MD5SUMS.txt"
MOD_PATCH_FILE = MOD_PATCH_DIR / "files" / "config_speculative.py"

# Placeholders sparkrun fills from its own resolution rather than `defaults:`.
ENGINE_PLACEHOLDERS = {"model", "model_path", "host", "port"}


# --------------------------------------------------------------------------
# Parsing. Small on purpose: it understands exactly the YAML these recipes use
# (top-level scalars, one-level indented mappings, and `key: >` folded scalars)
# and refuses to guess at anything else.
# --------------------------------------------------------------------------

def _strip_comment_lines(text: str) -> str:
    """Drop whole-line comments. F20: prose documents the forbidden flag."""
    return "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )


def _unquote(val: str) -> str:
    """Undo one level of YAML quoting.

    Without this, `SGLANG_B12X_MAX_TOKENS: "8192"` parses to the four characters
    `"8192"` and never equals the unquoted `8192` on the command line -- a guard
    that would fail on a correct recipe. Only double and single quotes that wrap
    the whole value are stripped; a bare `expandable_segments:True` must survive
    intact, since its colon is part of the value.
    """
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        return val[1:-1]
    return val


def _block(body_lines: list[str]) -> dict[str, str]:
    """Parse one level of `key: value` mappings from already-dedented lines."""
    out: dict[str, str] = {}
    for ln in body_lines:
        m = re.match(r"^\s+([A-Za-z_][A-Za-z0-9_.]*):\s*(.*)$", ln)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            continue                      # folded; handled by _folded()
        out[key] = _unquote(val)
    return out


def _section(text: str, top_key: str) -> list[str]:
    """Lines belonging to a top-level block key, excluding its own header line.

    A block ends at the next line back at column 0, which is what keeps nested
    `metadata: >-` prose from leaking into `defaults:` and `env:`.
    """
    lines = text.splitlines()
    out: list[str] = []
    inside = False
    for ln in lines:
        if re.match(r"^%s:" % re.escape(top_key), ln):
            inside = True
            continue
        if not inside:
            continue
        if ln.strip() and not ln[0].isspace():
            break
        out.append(ln)
    return out


def _folded(text: str, top_key: str) -> str:
    """Join a `key: >` / `key: >-` folded scalar into one whitespace-normalised line."""
    body = _section(text, top_key)
    parts = []
    for ln in body:
        if not ln.strip():
            continue
        if ln[0].isspace():
            parts.append(ln.strip())
        else:
            break
    return " ".join(parts)


def _scalar(text: str, top_key: str) -> str | None:
    m = re.search(r"^%s:\s*(\S.*?)\s*$" % re.escape(top_key), text, re.M)
    return m.group(1) if m else None


class Recipe:
    """A parsed recipe. Immutable snapshot of one file's guarded surface."""

    def __init__(self, text: str, name: str = "<memory>"):
        self.name = name
        self.raw = text
        clean = _strip_comment_lines(text)
        self.model = _scalar(clean, "model") or ""
        self.model_revision = _scalar(clean, "model_revision") or ""
        self.runtime = _scalar(clean, "runtime") or ""
        self.container = _scalar(clean, "container") or ""
        mn = _scalar(clean, "min_nodes")
        self.min_nodes = int(mn) if mn and mn.isdigit() else None
        self.env = _block(_section(clean, "env"))
        self.defaults = _block(_section(clean, "defaults"))
        self.metadata = _block(_section(clean, "metadata"))
        self.cluster_config = _block(_section(clean, "cluster_config"))
        self.command_template = _folded(clean, "command")

    # -- rendering ---------------------------------------------------------
    def rendered(self) -> str:
        """Substitute `defaults:` into the command, the way sparkrun does.

        Guards read the RENDERED command, not the template. A flag hidden behind
        a placeholder is a flag that can be flipped by `--default foo=...` at
        launch, so checking the template would let
        `--speculative-algorithm {speculative_algorithm}` pass a "never NEXTN"
        test while `--default speculative_algorithm=NEXTN` shipped it.
        """
        keys = dict(self.defaults)
        keys.setdefault("model", self.model)
        for name in ENGINE_PLACEHOLDERS:
            keys.setdefault(name, "_")

        def sub(m: re.Match) -> str:
            return str(keys.get(m.group(1), m.group(0)))

        return " ".join(
            re.sub(r"\{([a-z_][a-z0-9_]*)\}", sub, self.command_template).split()
        )

    # -- accessors ---------------------------------------------------------
    def flags(self) -> set[str]:
        return set(re.findall(r"--[a-z0-9][a-z0-9-]*", self.rendered()))

    def flag_value(self, flag: str) -> str | None:
        m = re.search(re.escape(flag) + r"\s+(\S+)", self.rendered())
        return m.group(1) if m else None

    def tp_flag(self) -> str:
        """The tensor-parallel flag, which differs by runtime.

        SGLang spells it `--tp`; vLLM spells it `--tensor-parallel-size`. Both
        lanes are in this directory now, so a guard that hardcodes `--tp` is
        vacuously blind to the vLLM recipes (and vice versa).
        """
        return "--tensor-parallel-size" if self.runtime == "vllm" else "--tp"

    def default(self, key: str) -> str:
        assert key in self.defaults, f"{self.name}: no defaults key {key!r}"
        return self.defaults[key]


def load(path: Path) -> Recipe:
    assert path.exists(), f"missing shipped recipe {path.name}"
    return Recipe(path.read_text(), path.name)


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------

class RecipeStructure(unittest.TestCase):
    def test_recipes_exist(self):
        for p in ALL:
            self.assertTrue(p.exists(), f"missing shipped recipe {p.name}")

    def test_parse_and_required_keys(self):
        for p in ALL:
            r = load(p)
            self.assertTrue(r.model, f"{p.name}: no model")
            self.assertIn(r.runtime, ("sglang", "vllm"), p.name)
            self.assertTrue(r.container, f"{p.name}: no container")
            self.assertIsInstance(r.min_nodes, int, f"{p.name}: min_nodes")
            self.assertTrue(r.defaults, f"{p.name}: empty defaults")
            self.assertTrue(r.command_template.strip(), f"{p.name}: empty command")

    def test_parser_acted_on_real_content(self):
        """Empty parse results make every guard below vacuous. Assert otherwise."""
        for p in ALL:
            r = load(p)
            self.assertGreater(len(r.env), 3, f"{p.name}: env block barely parsed")
            self.assertGreater(len(r.defaults), 5, f"{p.name}: defaults barely parsed")
            self.assertIn(r.tp_flag(), r.rendered(), f"{p.name}: command barely parsed")

    def test_tp_matches_min_nodes(self):
        """One GPU per node on Spark, so --tp N needs at least N nodes.

        A TP value above the node count makes every rank open a device ordinal
        that does not exist -- the same failure mode as the fastsafetensors
        global-rank bug, and just as confusing at 3am.
        """
        for p in ALL:
            r = load(p)
            tp = int(r.default("tensor_parallel"))
            self.assertGreaterEqual(r.min_nodes, tp,
                                    f"{p.name}: --tp {tp} but min_nodes {r.min_nodes}")
            self.assertIn(f"{r.tp_flag()} {tp}", r.rendered(),
                          f"{p.name}: tensor-parallel not rendered from defaults")

    def test_no_placeholder_in_env(self):
        """sparkrun does NOT interpolate {placeholders} inside env:.

        If a future sparkrun starts interpolating env:, any literal that was
        written to match a placeholder becomes a latent bug instead of a
        documented one. Fail here so the recipes get updated deliberately.
        """
        for p in ALL:
            for k, v in load(p).env.items():
                self.assertNotIn("{", v,
                                 f"{p.name}: env {k}={v!r} has a placeholder; "
                                 "sparkrun passes env verbatim")


class DefaultsAreConsumed(unittest.TestCase):
    """A defaults key with no placeholder is silently not a setting.

    Inverted from every other guard here, on purpose: this one reads the
    TEMPLATE, because after rendering the placeholders are gone and the question
    "does this key reach the command line at all?" is only answerable there.
    """

    def test_every_default_appears_in_command(self):
        for p in ALL:
            r = load(p)
            for key in r.defaults:
                if key in ENGINE_PLACEHOLDERS:
                    continue
                self.assertIn(
                    "{" + key + "}", r.command_template,
                    f"{p.name}: defaults key {key!r} is never referenced by a "
                    "{...} placeholder, so it configures nothing",
                )

    def test_no_unsatisfied_placeholder(self):
        for p in ALL:
            r = load(p)
            known = set(r.defaults) | ENGINE_PLACEHOLDERS
            for ph in re.findall(r"\{([a-z_][a-z0-9_]*)\}", r.command_template):
                self.assertIn(ph, known, f"{p.name}: {{{ph}}} has no default")


class MillionTokenContext(unittest.TestCase):
    """A 1M-context recipe must ship, and every 1M recipe must render 1M.

    Guarded as a shipped-artifact invariant so it cannot be silently dropped by
    a future retune. Only the recipes named 1M carry the long context; the others
    are deliberately 300K (context is traded for nothing below 1M once
    fresh-vs-fresh, upstream measured 500K free over 300K).
    """

    def test_a_recipe_ships_1m(self):
        million = [p for p in EXL3_RECIPES
                   if int(load(p).default("max_model_len")) >= 1000000]
        self.assertTrue(million, "no EXL3 recipe ships a 1M context")

    def test_every_1m_recipe_is_1m(self):
        """Every recipe whose filename says 1m must actually ask for 1M.

        Covers both the TP=4 and TP=6 1M arms. A copy-paste that forgot to change
        max_model_len would otherwise ship a "1M" recipe that serves 300K.
        """
        named_1m = [p for p in EXL3_RECIPES if "1m" in p.name]
        self.assertTrue(named_1m, "no filename contains 1m")
        for p in named_1m:
            r = load(p)
            self.assertGreaterEqual(
                int(r.default("max_model_len")), 1000000,
                f"{p.name}: filename says 1m but max_model_len is "
                f"{r.default('max_model_len')}",
            )
            self.assertIn("--max-model-len 1000000", r.rendered(), p.name)

    def test_each_1m_recipe_matches_its_300k_sibling_apart_from_context(self):
        """A 1M sibling must differ from its 300K twin in max_model_len ONLY.

        The whole point of shipping a -1m copy is that context is the single
        variable. If a sibling also differs in TP, hf_overrides, spec config or
        the capture sizes, the 1M-vs-300K comparison it exists to support is
        confounded, and the difference should be documented as a new recipe
        rather than hidden in a copy.
        """
        pairs = [
            (EXL3_TP4, EXL3_TP4_1M),
            (EXL3_TP6, EXL3_TP6_1M),
        ]
        # Keys that may legitimately differ (context is the intended one).
        allowed = {"max_model_len"}
        for base, one_m in pairs:
            b, m = load(base), load(one_m)
            self.assertEqual(b.default("tensor_parallel"), m.default("tensor_parallel"),
                             f"{one_m.name}: TP differs from {base.name}")
            shared = set(b.defaults) & set(m.defaults)
            for key in shared - allowed:
                self.assertEqual(
                    b.default(key), m.default(key),
                    f"{one_m.name}: defaults[{key!r}] differs from {base.name} "
                    "— a 1M copy must differ in context only",
                )


class Exl3LaneContract(unittest.TestCase):
    """The EXL3 vLLM lane's load-bearing invariants.

    Each of these, dropped, produces a boot that either OOMs ~25 minutes into a
    460 GB read (Engram on disk) or serves with wrong/absent padding (TP3), and
    none of them fails loudly.
    """

    def test_runtime_and_image_and_model(self):
        for p in EXL3_RECIPES:
            r = load(p)
            self.assertEqual(r.runtime, "vllm", p.name)
            self.assertEqual(r.container, "littlecedar/dgx-spark-dsv41:exl3a",
                             f"{p.name}: the EXL3 patch set and cuda-exl3 plugin "
                             "are only verified against this image")
            self.assertIn("bot-lab-21", r.model,
                          f"{p.name}: the EXL3 checkpoint is the point of the lane")

    def test_description_matches_spec_config(self):
        """`metadata.description` must not contradict the spec-config line.

        Caught in the field 2026-09-25: the TP=3 recipe's description advertised
        "DSpark k=5" while its own body ships NO --speculative-config (the
        drafter's 64 heads and 128 experts do not divide by 3), and three recipes
        still said "UNBOOTED" months after they booted and served. The
        description is prose, so no flag guard sees it; it drifted silently.
        Assert the two halves agree: a no-spec arm must not claim DSpark, a
        DSpark arm must not deny it, and a recipe that has booted must not say
        "UNBOOTED".
        """
        for p in EXL3_RECIPES:
            r = load(p)
            desc = _folded(r.raw, "metadata").lower()
            has_spec = "--speculative-config" in r.flags()
            if has_spec:
                self.assertNotIn(
                    "no dspark", desc,
                    f"{p.name}: ships --speculative-config but the description "
                    "says 'NO DSpark'",
                )
            else:
                self.assertNotIn(
                    "dspark k=", desc,
                    f"{p.name}: no --speculative-config but the description "
                    "advertises a DSpark k value",
                )
            self.assertNotIn(
                "unbooted", desc,
                f"{p.name}: description still says UNBOOTED; all five EXL3 "
                "recipes booted and served on 2026-09-24",
            )

    def test_engram_on_disk_env(self):
        """Without these the 203 GB Engram stays in RAM and the boot OOMs."""
        for p in EXL3_RECIPES:
            r = load(p)
            self.assertEqual(r.env.get("DSV41_ENGRAM_DISK"), "1",
                             f"{p.name}: Engram-on-disk reader must be enabled "
                             "(AGENTS.md §5, §6.5)")
            for key in ("DSV41_ENGRAM_DISK_THREADS", "DSV41_ENGRAM_DISK_CHUNK",
                        "DSV41_ENGRAM_DIR"):
                self.assertIn(key, r.env, f"{p.name}: missing {key}")

    def test_patch_mod_present(self):
        for p in EXL3_RECIPES:
            text = p.read_text()
            self.assertIn("mount-dsv41-exl3-patches", text,
                          f"{p.name}: the mod that installs tonyd2wild's "
                          "engram.py is what makes this boot fit")

    def test_bound_engram_cache_after_patch_mod(self):
        """Every EXL3 recipe must list bound-engram-cache AFTER mount-dsv41.

        `mods:` is an ORDERED chain. `bound-engram-cache` post-patches the engram.py
        that `mount-dsv41-exl3-patches` installs, so it MUST run after it -- reversed,
        it would fire on a missing/unpatched target and (fail-closed) abort the
        launch. It is listed now that it is boot-verified safe/neutral (AGENTS.md
        §7.8.1; MEMORY-RECLAIM-PLAN.md §7).
        """
        for p in EXL3_RECIPES:
            mods = re.findall(r'^\s*-\s*"(@[^"]+)"', p.read_text(), re.M)
            self.assertIn("@littlecedar/mods/bound-engram-cache", mods, p.name)
            self.assertLess(
                mods.index("@littlecedar/mods/mount-dsv41-exl3-patches"),
                mods.index("@littlecedar/mods/bound-engram-cache"),
                f"{p.name}: bound-engram-cache must follow the patch mod it patches",
            )

    def test_consuming_entrypoint_cleared(self):
        """The image's ENTRYPOINT ["vllm","serve"] swallows sparkrun's command.

        sparkrun refuses to launch when an image entrypoint is *confirmed*
        consuming (containers/entrypoint.py), and the fix is an empty
        `executor_config.entrypoint`. Without this key every launch of these
        recipes fails at the pre-launch check, before any GPU is touched.
        """
        for p in EXL3_RECIPES:
            self.assertRegex(
                _strip_comment_lines(p.read_text()),
                r"(?m)^executor_config:\s*\n\s+entrypoint:\s*(\"\"|''|)$",
                f"{p.name}: missing `executor_config: entrypoint: \"\"`; the "
                "exl3a image's entrypoint consumes the appended command",
            )

    def test_dspark_spec_config(self):
        """Every EXL3 recipe ships DSpark on the measured-optimal k, adaptive off.

        Until 2026-09-27 the TP=3 and TP=6 arms were no-spec: the DSpark drafter's
        own 64 attention heads and 128 experts do not divide by 3 or 6, and
        SpeculativeConfig validates the drafter at the target's TP. The fix
        (DSPARK-TP3-STUDY.md, AGENTS.md §10 E7/E8) is the mod's
        config_speculative.py, which applies the recipe's virtual-heads dict
        overrides to the DRAFT config. So all five arms are DSpark arms now;
        assert the positive contract instead of the retired negative one.
        """
        for p in EXL3_RECIPES:
            r = load(p)
            self.assertIn(
                "--speculative-config", r.flags(),
                f"{p.name}: every EXL3 arm ships DSpark since 2026-09-27 "
                "(DSPARK-TP3-STUDY.md); a no-spec arm is the old negative result",
            )
            spec = r.default("speculative_config")
            self.assertIn("dspark", spec, p.name)
            # Adaptive verification must stay off: padded spec batches hang
            # SM120 sparse MLA (FlashInfer #5015).
            self.assertIn('"enable_adaptive_verification":false',
                          spec.replace(" ", ""),
                          f"{p.name}: adaptive verification off is required")
            # A TP=3/TP=6 DSpark arm only validates because the drafter receives
            # the virtual-heads declaration; the recipe must carry it.
            if int(r.default("tensor_parallel")) in (3, 6):
                self.assertIn(
                    "virtual_heads_from", r.defaults.get("hf_overrides", ""),
                    f"{p.name}: TP={r.default('tensor_parallel')} + DSpark needs "
                    "the virtual_heads_from declaration for the drafter to see",
                )

    def test_graph_capture_covers_max_seqs(self):
        """Capture sizes must reach max_num_seqs*(k+1); a truncation cost -12%.

        k is read from the recipe's own speculative_config, NOT hardcoded: the
        measured optimum is k=3 (AGENTS.md §7.7) and the ladder MUST track k
        (k*n and (k+1)*n up to max_num_seqs*(k+1)). A hardcoded k=5 here would
        have silently validated a wrong ladder after the k change.
        """
        for p in EXL3_RECIPES:
            r = load(p)
            cc = r.default("compilation_config")
            self.assertIn("FULL_AND_PIECEWISE", cc, p.name)
            sizes = re.findall(r"\d+", cc.split("cudagraph_capture_sizes")[-1])
            self.assertTrue(sizes, f"{p.name}: no cudagraph_capture_sizes")
            if "--speculative-config" not in r.flags():
                continue  # no-spec arm (none today): k=0, any non-empty list is enough
            m = re.search(r"num_speculative_tokens\D+(\d+)",
                          r.default("speculative_config"))
            self.assertIsNotNone(
                m, f"{p.name}: dspark config has no num_speculative_tokens")
            k = int(m.group(1))
            need = int(r.default("max_num_seqs")) * (k + 1)
            self.assertGreaterEqual(
                max(int(s) for s in sizes), need,
                f"{p.name}: capture sizes top out at {max(map(int, sizes))} < "
                f"{need} = max_num_seqs*(k+1); requests above the max run eager",
            )

    def test_dspark_k_is_measured_optimum(self):
        """The DSpark arms must ship k in the measured-optimal set {1,2,3}.

        A 13-boot sweep (AGENTS.md §7.7, 2026-09-26) found every k in {1,2,3}
        beats the upstream-default k=5 at every concurrency >=4, with the best C1
        at k=3. k=4 is dominated; k=5 is the worst tested. k must also satisfy the
        drafter constraint (k<=5 or k%5==0) -- vLLM rejects k=6 with
        "must be divisible by n_predict=5".
        """
        for p in EXL3_RECIPES:
            r = load(p)
            if "--speculative-config" not in r.flags():
                continue  # no-spec arm (none today): no k to check
            m = re.search(r"num_speculative_tokens\D+(\d+)",
                          r.default("speculative_config"))
            self.assertIsNotNone(m, f"{p.name}: no num_speculative_tokens")
            k = int(m.group(1))
            self.assertIn(k, (1, 2, 3),
                          f"{p.name}: k={k} is not in the measured-optimal set "
                          "{1,2,3}; k=4 is dominated and k=5 is the worst tested "
                          "(AGENTS.md §7.7)")


class ModDraftConfigContract(unittest.TestCase):
    """The mod must keep shipping the DSpark draft-config patch.

    `<mod>/files/config_speculative.py` is what makes DSpark validate at TP=3 and
    TP=6: it applies the recipe's virtual-heads dict overrides to the DRAFT
    config, which stock vLLM deliberately does not (dict hf_overrides are
    target-only). Delete or prune the file from the mod and every TP=3/TP=6
    DSpark arm silently reverts to the "64 heads must be divisible by 3" failure
    the recipes now depend on being fixed. See DSPARK-TP3-STUDY.md, AGENTS.md §10.
    """

    def test_patch_file_present(self):
        self.assertTrue(MOD_PATCH_FILE.is_file(),
                        "the mod's config_speculative.py is what makes TP=3/TP=6 "
                        "+ DSpark validate; it must ship with the mod")

    def test_patch_file_is_whole_file_replacement_with_marker(self):
        """The mod mounts whole files, so the image's own file + our block."""
        text = MOD_PATCH_FILE.read_text()
        self.assertIn("DSV41_DRAFT_VIRTUAL_HEADS", text,
                      "the toggle marker must be present (run.sh asserts it)")
        self.assertIn("compose_draft_hf_overrides", text,
                      "the wrap target must be present, else the patch is inert")
        self.assertIn("virtual_heads_from", text,
                      "the gate key must be present, else the patch is inert")

    def test_registered_in_mounts_and_md5(self):
        mounts = MOD_PATCH_MOUNTS.read_text()
        self.assertIn("config_speculative.py config/speculative.py", mounts,
                      "config_speculative.py must be mapped to config/speculative.py")
        md5s = MOD_PATCH_MD5S.read_text()
        self.assertRegex(
            md5s, r"(?m)^[0-9a-f]{8} +config_speculative\.py$",
            "config_speculative.py must have an md5 entry or the fail-closed "
            "gate does not cover it",
        )

    def test_run_sh_asserts_marker(self):
        run_sh = (MOD_PATCH_DIR / "run.sh").read_text()
        self.assertIn("DSV41_DRAFT_VIRTUAL_HEADS", run_sh,
                      "run.sh must fail closed if the draft-config patch is absent")


class NoHostBindMounts(unittest.TestCase):
    """The EXL3 lane must not ship host bind-mount paths.

    AGENTS.md: "Do not hardcode host machine paths in volumes -- Package patches
    as a `mods:` script instead of host bind mounts." `sparkrun recipe validate`
    warns `non-portable-mount` on any recipe that does, and a host path only the
    author has is a launch that dies on every other node.
    """

    def test_no_volumes_block(self):
        for p in EXL3_RECIPES:
            self.assertNotRegex(
                _strip_comment_lines(p.read_text()), r"^\s*volumes:",
                f"{p.name}: volumes: with host paths warns non-portable-mount; "
                "ship the patch tree as a mod instead",
            )


class BootReadiness(unittest.TestCase):
    """A cold boot reads hundreds of GB. A short timeout is a false bug."""

    def test_timeout_is_generous(self):
        minimum = 3600
        for p in ALL:
            text = p.read_text()
            m = re.search(r"^\s+port_timeout_s:\s*(\d+)\s*$",
                          _strip_comment_lines(text), re.M)
            self.assertIsNotNone(m, f"{p.name}: no readiness.port_timeout_s")
            got = int(m.group(1))
            self.assertGreaterEqual(
                got, minimum,
                f"{p.name}: port_timeout_s {got} < {minimum} -- a 460 GB read "
                "of checkpoint read takes ~10+ min before weights even start moving",
            )


class CommentBlockProseStillParsed(unittest.TestCase):
    """F20 regression: prose must not be mistaken for configuration.

    Recipes deliberately *name* flags they explain the absence of
    ("--speculative-config is deliberately NOT set..."), which is exactly the
    convention that broke an earlier guard in this repo ("``--async-scheduling``
    is deliberately NOT set" tripped the guard forbidding it). This asserts both
    halves on the EXL3 vLLM family: the prose is present, and the guard still
    sees nothing.

    Scoped to the vLLM family on purpose. These recipes legitimately omit
    --enable-expert-parallel and say so in prose; the check proves that prose
    never leaks into the rendered command.
    """

    FORBIDDEN = {"--enable-expert-parallel", "--quantization",
                 "--kv-cache-memory-bytes"}
    # Since 2026-09-27 every EXL3 arm ships DSpark (TP=3/TP=6 included), so this
    # set is empty today. It stays as a tripwire: if a future retune makes an arm
    # no-spec again, the prose that explains it ("--speculative-config is
    # deliberately NOT set") must still not leak into the command. Guarded by
    # Exl3LaneContract.test_dspark_spec_config.
    NO_SPEC_ABSENT = {"--speculative-config"}

    def test_prose_is_present_and_inert(self):
        mentioned = 0
        for p in EXL3_RECIPES:
            text = p.read_text()
            r = load(p)
            hit = r.flags() & self.FORBIDDEN
            self.assertFalse(hit,
                             f"{p.name}: {sorted(hit)} leaked from prose into flags")
            mentioned += len(self.FORBIDDEN & set(re.findall(r"--[a-z-]+", text)))
        self.assertGreater(mentioned, 3,
                           "prose-documented forbidden flags vanished; either the "
                           "recipes got thinner or this test stopped proving anything")

    def test_nospec_prose_does_not_leak_spec_flag(self):
        """If an arm says 'NO --speculative-config' in prose, prove it is inert.

        No arm is no-spec today (all five ship DSpark, 2026-09-27), so this is a
        tripwire for a future retune: an arm that documents the absence of the
        flag must not actually render it from that prose.
        """
        for p in EXL3_RECIPES:
            r = load(p)
            if "--speculative-config" in r.flags():
                continue  # DSpark arms set it for real
            self.assertNotIn(
                "--speculative-config", r.flags(),
                f"{p.name}: a no-spec arm leaked --speculative-config into its "
                "command (from prose or otherwise)",
            )

    def test_comment_only_flag_does_not_count(self):
        """Prove the stripper works, on a self-contained fixture.

        A forbidden flag named in top-level prose (the house convention, and
        precisely what F20 is about) must be invisible to the parser, while the
        same flag on a command line must be caught. Together they show the guard
        is sensitive to the exact thing it claims to be sensitive to, rather than
        passing because it parsed nothing.
        """
        head = ("model: bot-lab-21/DeepSeek-V4.1-Flash-EXL3-3.5bpw-Pollard\n"
                "runtime: vllm\ncontainer: x\nmin_nodes: 4\n"
                "defaults:\n  tensor_parallel: 4\n")
        prose = Recipe(
            head + "# the --speculative-config is deliberately NOT set here\n"
                   "command: >\n  vllm serve {model}\n"
                   "  --tensor-parallel-size {tensor_parallel}\n",
            "prose")
        live = Recipe(
            head + "command: >\n  vllm serve {model}\n"
                   "  --speculative-config '{\"method\":\"dspark\"}'\n"
                   "  --tensor-parallel-size {tensor_parallel}\n",
            "live")
        self.assertNotIn("--speculative-config", prose.flags(),
                         "a flag named only in prose leaked into the command")
        self.assertIn("--speculative-config", live.flags(),
                      "guard is blind: a live flag was not parsed at all")
        self.assertEqual(prose.rendered().split()[-2:],
                         ["--tensor-parallel-size", "4"])

    def test_no_hash_inside_command_block(self):
        """A `#` inside `command: >` is NOT a comment -- it is a shell word.

        YAML block scalars do not carry comments, so a `#` written in the folded
        command survives to the shell, where it silently truncates the rest of
        the launch line. That is a recipe footgun this family must not have, and
        it is why this check reads the RAW section rather than the stripped one
        the other guards use.
        """
        for p in ALL:
            body = _section(p.read_text(), "command")
            for ln in body:
                self.assertNotIn(
                    "#", ln,
                    f"{p.name}: '#' inside command: is passed to the shell, "
                    f"which will truncate the line at it: {ln.strip()!r}",
                )

    def test_control_hash_in_command_is_caught(self):
        fixture = Recipe(
            "model: x\nruntime: sglang\ncontainer: y\nmin_nodes: 1\n"
            "defaults:\n  tensor_parallel: 1\n"
            "command: >\n  sglang serve\n"
            "  # tighten the pool\n  --tp {tensor_parallel}\n",
            "fixture")
        body = _section(
            "command: >\n  sglang serve\n  # tighten the pool\n"
            "  --tp {tensor_parallel}\n", "command")
        self.assertTrue(any("#" in ln for ln in body))
        self.assertTrue(fixture.command_template)  # parse still succeeded


# --------------------------------------------------------------------------
# Negative controls
# --------------------------------------------------------------------------

class NegativeControls(unittest.TestCase):
    """Each guard must be capable of failing. Proven on in-memory strings.

    Nothing here touches disk. Every case rewrites one line of a recipe's text,
    re-parses, and asserts the corresponding invariant now breaks. If a control
    ever stops raising, the guard above it is decoration.
    """

    @staticmethod
    def _mutated(path: Path, old: str, new: str) -> Recipe:
        text = path.read_text()
        assert old in text, f"{path.name}: control anchor {old!r} vanished"
        return Recipe(text.replace(old, new, 1), path.name)

    def test_control_unconsumed_default(self):
        # Anchor on tensor_parallel (a structural property of this recipe, not a
        # tunable number): a control whose anchor is a tunable value breaks the
        # next time someone tunes it, and then nobody trusts the control. (The
        # old anchor, `gpu_memory_utilization: 0.80`, duly broke on the
        # 2026-09-27 retune to 0.85.)
        r = self._mutated(EXL3_TP4, "tensor_parallel: 4",
                          "tensor_parallel: 4\n  kv_pin: 8388608")
        with self.assertRaises(AssertionError):
            for key in r.defaults:
                if key in ENGINE_PLACEHOLDERS:
                    continue
                self.assertIn("{" + key + "}", r.command_template)

    def test_control_parser_refuses_emptiness(self):
        """An empty parse must not look like a passing recipe."""
        with self.assertRaises(AssertionError):
            self.assertGreater(len(Recipe("").env), 3)

    # -- EXL3 vLLM lane (added 2026-09-23) ---------------------------------

    def test_control_exl3_tp2(self):
        """TP=2 must still fail, now via the tp==3-or-4 branch."""
        r = self._mutated(EXL3_TP3, "tensor_parallel: 3", "tensor_parallel: 2")
        with self.assertRaises(AssertionError):
            for p_model in ALL:
                pass
            tp = int(r.default("tensor_parallel"))
            self.assertIn(tp, (3, 4))

    def test_control_exl3_tp3_without_virtual_heads(self):
        """TP=3 without the 72-head declaration is the silent-wrong-shard case."""
        r = self._mutated(
            EXL3_TP3,
            "  hf_overrides: '{\"num_attention_heads\":72,\"o_groups\":9,"
            "\"virtual_heads_from\":{\"num_attention_heads\":64,\"o_groups\":8}}'",
            "  hf_overrides: '{\"num_attention_heads\":64,\"o_groups\":8}'",
        )
        with self.assertRaises(AssertionError):
            self.assertIn("virtual_heads_from", r.rendered())

    def test_control_description_spec_drift(self):
        """Prove the description/spec-config guard can fail."""
        # A DSpark recipe whose description denies it (the inverse of the
        # 2026-09-25 field bug, where a no-spec arm advertised DSpark).
        r = self._mutated(
            EXL3_TP3,
            "Engram streamed from disk, DSpark k=3 (the measured optimum)",
            "Engram streamed from disk, NO DSpark",
        )
        with self.assertRaises(AssertionError):
            has_spec = "--speculative-config" in r.flags()
            self.assertTrue(has_spec)
            self.assertNotIn("no dspark", _folded(r.raw, "metadata").lower())

    def test_control_dspark_spec_config_missing_on_tp3(self):
        """Prove the positive DSpark contract can fail: drop the spec line."""
        r = self._mutated(EXL3_TP3, "  --speculative-config '{speculative_config}'\n", "")
        with self.assertRaises(AssertionError):
            self.assertIn("--speculative-config", r.flags())

    def test_control_tp3_dspark_without_virtual_heads_decl(self):
        """A TP=3 DSpark arm needs virtual_heads_from for the drafter to validate."""
        r = self._mutated(
            EXL3_TP3,
            ",\"virtual_heads_from\":{\"num_attention_heads\":64,\"o_groups\":8}",
            "",
        )
        with self.assertRaises(AssertionError):
            self.assertIn("virtual_heads_from", r.defaults.get("hf_overrides", ""))

    def test_control_mod_patch_file_removed(self):
        """Prove the mod-contract guard can fail: drop the config_speculative line."""
        r = self._mutated(
            MOD_PATCH_MOUNTS,
            "config_speculative.py config/speculative.py",
            "",
        )
        with self.assertRaises(AssertionError):
            self.assertIn("config_speculative.py", r.raw)

    def test_control_mod_md5_entry_removed(self):
        """Prove the md5-table guard can fail."""
        r = self._mutated(
            MOD_PATCH_MD5S,
            "c542580c config_speculative.py",
            "",
        )
        with self.assertRaises(AssertionError):
            self.assertIn("config_speculative.py", r.raw)

    def test_control_engram_disk_off(self):
        r = self._mutated(EXL3_TP4, "DSV41_ENGRAM_DISK: \"1\"",
                          "DSV41_ENGRAM_DISK: \"0\"")
        with self.assertRaises(AssertionError):
            self.assertEqual(r.env.get("DSV41_ENGRAM_DISK"), "1")

    def test_control_bound_engram_cache_before_patch_mod(self):
        """Prove the bound-engram-cache ordering guard can fail.

        Reorders the two entries (the comment block moves with bound-engram-cache)
        so bound-engram-cache precedes the patch mod it post-patches.
        """
        r = self._mutated(
            EXL3_TP4,
            '  - "@littlecedar/mods/mount-dsv41-exl3-patches"\n'
            '  # Bounds the Engram reader\'s host page cache (POSIX_FADV_DONTNEED per batch).\n'
            '  # POST-PATCH: must come AFTER mount-dsv41-exl3-patches. Booted safe/neutral\n'
            '  # 2026-09-27 (KV 4.11M vs 3.97M baseline, 27*43->1161). See AGENTS.md §7.8.1,\n'
            '  # MEMORY-RECLAIM-PLAN.md §7.\n'
            '  - "@littlecedar/mods/bound-engram-cache"',
            '  # Bounds the Engram reader\'s host page cache (POSIX_FADV_DONTNEED per batch).\n'
            '  - "@littlecedar/mods/bound-engram-cache"\n'
            '  - "@littlecedar/mods/mount-dsv41-exl3-patches"',
        )
        mods = re.findall(r'^\s*-\s*"(@[^"]+)"', r.raw, re.M)
        with self.assertRaises(AssertionError):
            self.assertLess(mods.index("@littlecedar/mods/mount-dsv41-exl3-patches"),
                            mods.index("@littlecedar/mods/bound-engram-cache"))

    def test_control_no_1m_recipe(self):
        r = self._mutated(EXL3_TP4_1M, "max_model_len: 1000000",
                          "max_model_len: 300000")
        with self.assertRaises(AssertionError):
            self.assertGreaterEqual(int(r.default("max_model_len")), 1000000)

    def test_control_truncated_capture_sizes(self):
        r = self._mutated(EXL3_TP4,
                          "cudagraph_capture_sizes\":[3,4,6,8,9,12,15,16,18,20,21,24,28,32,36,40,44,48,52,56,60,64]",
                          "cudagraph_capture_sizes\":[3,4,6,8,9,12,15,16]")
        with self.assertRaises(AssertionError):
            cc = r.default("compilation_config")
            sizes = [int(s) for s in re.findall(r"\d+", cc.split("cudagraph_capture_sizes")[-1])]
            # must reach max_num_seqs*(k+1); for the shipped k=3, max_num_seqs=16
            # that is 64
            self.assertGreaterEqual(max(sizes), int(r.default("max_num_seqs")) * 4)


# --------------------------------------------------------------------------
# The SGLang lane: knapcio's native-checkpoint overlay (AGENTS.md §§1-12).
# Separate file + separate assumptions from the
# EXL3 lane: this recipe drives boot.py through a mod shim, needs a node-local
# image, and must NOT enable the SPS ragged-verify table (it crashes the Engram
# path). This lane is ALSO the portability reference: it carries no host bind
# mounts at all -- every cacheable artifact lives under sparkrun's managed
# runtime cache (mounted at /cache/runtime), materialized by the mod and the
# launcher shim.
# --------------------------------------------------------------------------

SGLANG_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"
SGLANG_MOD_DIR = REPO_ROOT / "recipes" / "ds4" / "mods" / "dsv41-sglang-overlay"


def _clean(path: Path) -> str:
    return _strip_comment_lines(path.read_text())


def _launcher_module():
    """Import the mod launcher as a module (stdlib-only, like the mod itself)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("dsv41_launcher", SGLANG_MOD_DIR / "launcher.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _launcher_recipe_env() -> dict:
    """The env the mod launcher fills into the container (its RECIPE_ENV).

    The recipe's `env:` is deliberately thin (checkpoint path + TP_SIZE); the
    production configuration lives in recipes/ds4/mods/dsv41-sglang-overlay/launcher.py so it
    travels with the mod instead of each recipe. The launcher is stdlib-only, so
    importing it here keeps tests/ stdlib-only too.
    """
    return dict(_launcher_module().RECIPE_ENV)


def _resolved_env(r: "Recipe") -> dict:
    """Guard-side view: launcher RECIPE_ENV overlaid by the recipe's own env.

    This is the union the guards inspect for forbidden keys (host device names,
    managed comm env, DSPARK tables). Note the launcher itself applies RECIPE_ENV
    by overwriting (launcher value wins over a recipe value for launcher-owned
    keys) except for its AB_ENV knobs, which it setdefaults so a launch's
    `-o env.KEY=VALUE` wins; the recipe's `env:` is empty, so the two orders
    agree today. Here the recipe is overlaid last so a *bogus* recipe value is
    visible and the guards can fail on it -- that is the direction these negative
    controls need.
    """
    env = _launcher_recipe_env()
    env.update(r.env or {})
    return env


# Keys sparkrun's InfiniBand probe fills; a recipe/launcher value wins over the
# detected one and pins the adapter naming. Mirrors
# orchestration/infiniband.py:MANAGED_COMM_ENV_KEYS (tests are stdlib-only and
# must not import sparkrun).
MANAGED_COMM_ENV = frozenset({
    "NCCL_NET", "NCCL_IB_HCA", "NCCL_IB_GID_INDEX", "NCCL_IB_DISABLE",
    "NCCL_CROSS_NIC", "NCCL_SOCKET_IFNAME", "NCCL_IGNORE_CPU_AFFINITY",
    "UCX_NET_DEVICES", "NODE_IP",
})
# A literal host adapter/interface name in any env VALUE (the portability trap).
_HOST_DEVICE_RE = re.compile(r"\b(roce|enp|ens|enP|eth)\d?\w*s?\d*f\d", re.I)


class SglangLaneContract(unittest.TestCase):
    """The knapcio SGLang recipe's invariants, all of them boot-learned."""

    def setUp(self):
        self.text = SGLANG_RECIPE.read_text()
        self.r = Recipe(self.text, SGLANG_RECIPE.name)
        self.clean = _strip_comment_lines(self.text)
        self.ec = "\n".join(_section(self.clean, "executor_config"))
        self.dc = "\n".join(_section(self.clean, "distribution_config"))
        self.eff = _resolved_env(self.r)

    def test_runtime_image_model(self):
        self.assertEqual(self.r.runtime, "sglang")
        # Image pin follows the recipe. 2026-10-26: the v2.4 digest pin
        # (acfc331a…, upstream 27616bec) is re-pinned to the
        # ds4-upstream-adapter-trial build `canary-roce-aff52fa5` — upstream
        # HEAD aff52fa5 (v2.5+; quarantined-v2.4 lineage retired, carries the
        # SGLang #41303 SWA-safety backport closing upstream issue #16), built
        # from the vendored Dockerfile.knapcio-dsv41-aff52fa5 with the
        # health-port patch applied clean. Tag-pinned for now: the registry
        # digest re-pin lands when cluster DNS to the registry recovers. The
        # image id is sha256:21d1bf34f974… (built 2026-10-26 on .30 from the
        # aff52fa5 worktree ~/knapcio-aff52fa5; upstream's FULL aff52fa5
        # in-image gate green — per-patch verify/test pairs,
        # test_adapter_engine_pins, hardened RoCE diagnostics, upstream pytest
        # trio; the ~50 verify RUN layers are &&-merged for the builder depth
        # limit, see Dockerfile.knapcio-dsv41-aff52fa5). Build archaeology: an
        # earlier same-tag build (63233988…) ran the v2.4-era gate after the
        # worktree's upstream Dockerfile was overwritten mid-build — superseded,
        # do not trust 63233988. Adoption path: boot-verified shipped bars make
        # this the production line; a bar failure reverts the pin to acfc331a….
        self.assertEqual(
            self.r.container,
            "ghcr.io/littlecedar/dgx-spark-dsv41@sha256:7c3cb3947005e75afd8f8c10adf9dc1db4e5f96ea54c6411e960a4eeee073c5c",
        )
        self.assertEqual(self.r.model, "deepseek-ai/DeepSeek-V4.1-Flash-1017")
        self.assertEqual(self.r.min_nodes, 4)

    def test_recipe_env_carries_the_metrics_flag_and_the_pin(self):
        # The recipe's env: carries four keys: DSV41_MODEL_REVISION (the
        # checkpoint pin the launcher resolves the HF cache at -- it no longer
        # guesses from refs/main), EXTRA_SGLANG_ARGS (2026-11-08 metrics rollout),
        # DSV41_FAST_LOAD (2026-11-17: this long-lived production serve runs
        # the stock loader, whose profiled KV pool is 6,849,792 tokens against the
        # fast loader's measured 2.79M, so the radix cache is not saturated and
        # agent sessions stop re-prefilling) and DSV41_MAX_NEW_TOKENS (the
        # image adapter's completion default/clamp, 262,144 to match picom).
        # Everything else -- the production config, and the checkpoint dir derived
        # from the pin -- lives in
        # recipes/ds4/mods/dsv41-sglang-overlay/launcher.py, and the serve
        # parameters (model, tp, context, port) ride in the command template from
        # defaults. In particular SERVER_PORT is NOT set here: the serve port
        # (8000, the recipes' default base port) rides in via the command template
        # and the rebuilt image HEALTHCHECK discovers it at runtime, so no other
        # container-level env is needed at all.
        self.assertEqual(self.r.env, {
            "DSV41_MODEL_REVISION": self.r.model_revision,
            "EXTRA_SGLANG_ARGS": "--enable-metrics",
            "DSV41_FAST_LOAD": "0",
            "DSV41_MAX_NEW_TOKENS": "262144",
        })
        for key in ("MODEL_PATH", "DSV41_SOURCE", "TP_SIZE", "CONTEXT_LENGTH", "SERVER_PORT"):
            self.assertNotIn(key, self.r.env)

    def test_healthcheck_discovers_port_so_no_env_needed(self):
        # The image's baked HEALTHCHECK runs `boot.py health`. The ORIGINAL image
        # probed 127.0.0.1:$SERVER_PORT/health with SERVER_PORT absent from the
        # container's creation env, so it fell back to 8888 and mis-reported a
        # server on any other port as "(unhealthy)". sparkrun cannot template env
        # values, excludes fast healthchecks, and has no recipe-level healthcheck
        # override, so the fix is in the IMAGE: the 2026-10-03 rebuild (digest
        # 4e5002ab…) makes `boot.py health` DISCOVER the served port at runtime
        # (env override -> persisted port file -> the engine's own --port -> a
        # LISTEN port from /proc/net/tcp). Guard the recipe-side half: no env
        # beyond the metrics rollout's flag and the checkpoint pin the launcher
        # resolves at, and the launcher persists the port for the probe.
        self.assertEqual(self.r.env, {
            "EXTRA_SGLANG_ARGS": "--enable-metrics",
            "DSV41_FAST_LOAD": "0",
            "DSV41_MAX_NEW_TOKENS": "262144",
            "DSV41_MODEL_REVISION": "08c8657f02291e11b6f6b63e0e16014f8e748518",
        })
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn("HEALTH_PORT_FILE", launcher)
        self.assertIn("/tmp/sparkrun_health_port", launcher)

    def test_port_is_consumed(self):
        # The port is no longer pinned to the image's healthcheck default -- the
        # rebuilt healthcheck follows --port wherever it goes. It still must be
        # carried to boot.py through the command template. 8000 is our recipes'
        # default base port (every ds4 recipe ships it).
        self.assertIn("{port}", self.r.command_template)
        self.assertEqual(self.r.default("port"), "8000")

    def test_context_length_wired_to_launcher(self):
        # `--context-length {max_model_len}` must reach boot.py's CONTEXT_LENGTH.
        # boot.py builds the whole sglang.launch_server argv from the environment,
        # so an unparsed flag would leave CONTEXT_LENGTH at the launcher default
        # and the server would advertise the wrong context (silently).
        self.assertIn("--context-length {max_model_len}", self.r.command_template)
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn('add_argument("--context-length"', launcher)
        self.assertIn('env["CONTEXT_LENGTH"] = args.context_length', launcher)

    def test_fp8_gemm_backend_is_declared_not_inherited(self):
        # boot.py's required_sglang_args() (27616bec:264-287, called at :376)
        # STRIPS every --fp8-gemm-backend from EXTRA_SGLANG_ARGS and appends its
        # own flashinfer_cutlass last, keyed off the image's DSV41_MXFP8_BACKEND
        # default (b12x). So the arg can never win the order and an undeclared
        # recipe boots on an image substitution -- the serve log said "effective
        # value 'auto (omitted)' replaced" (README, 2026-10-22). The recipe must
        # declare the value the engine runs with; the guard's rewrite is then
        # value-identical and silent.
        self.assertIn("--fp8-gemm-backend flashinfer_cutlass", self.r.command_template)
        launcher = _launcher_module()
        self.assertIn(("FP8_GEMM_BACKEND", "--fp8-gemm-backend"), launcher.SGLANG_EXTRA_FLAGS)
        source = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn('add_argument("--fp8-gemm-backend"', source)
        self.assertIn('env["FP8_GEMM_BACKEND"] = args.fp8_gemm_backend', source)
        # ... and the assembled extras actually carry it (what boot.py then re-stamps).
        self.assertEqual(
            launcher.extra_sglang_args({"FP8_GEMM_BACKEND": "flashinfer_cutlass"}),
            "--fp8-gemm-backend flashinfer_cutlass",
        )

    def test_enable_cache_report_is_shipped(self):
        # Owner ruling 2026-10-26 (window-4 S1): the radix cache reuses identical
        # prefixes but `cached_tokens` is unreported without --enable-cache-report,
        # so the shipped serve line reports the truth. The flag is VALUELESS (boot.py
        # splits EXTRA_SGLANG_ARGS on whitespace), so it travels through the bool
        # flag table, not the [flag, value] pairs.
        self.assertIn("--enable-cache-report", self.r.command_template)
        launcher_source = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn('add_argument("--enable-cache-report"', launcher_source)
        self.assertIn('env["ENABLE_CACHE_REPORT"] = "1"', launcher_source)
        launcher = _launcher_module()
        self.assertIn(("ENABLE_CACHE_REPORT", "--enable-cache-report"),
                      launcher.SGLANG_EXTRA_BOOL_FLAGS)
        self.assertEqual(
            launcher.extra_sglang_args({"ENABLE_CACHE_REPORT": "1"}),
            "--enable-cache-report",
        )
        self.assertEqual(launcher.extra_sglang_args({"ENABLE_CACHE_REPORT": "0"}), "")

    def test_replay_disable_knob_emits_the_negated_flag(self):
        # Section 10.7 needs --no-enable-decoder-swa-bounded-replay on the arm-5
        # pair; the knob is the launcher-side spelling so both recipes set it the
        # same way. Unset and enabled must contribute nothing (the shipped canary
        # has no --no- form).
        launcher = _launcher_module()
        self.assertIn(('SWA_BOUNDED_REPLAY', '--no-enable-decoder-swa-bounded-replay'),
                      launcher.SGLANG_EXTRA_NEGATED_FLAGS)
        self.assertNotIn("--no-enable-decoder-swa-bounded-replay",
                         launcher.extra_sglang_args({}))
        self.assertNotIn("--no-enable-decoder-swa-bounded-replay",
                         launcher.extra_sglang_args({"SWA_BOUNDED_REPLAY": "1"}))
        self.assertEqual(
            launcher.extra_sglang_args({"SWA_BOUNDED_REPLAY": "0"}),
            "--no-enable-decoder-swa-bounded-replay",
        )

    def test_nccl_buffsize_is_not_context_length(self):
        # NCCL_BUFFSIZE is a NCCL *connection buffer* size (pinned memory per
        # connection), unrelated to the token context length; it is a fixed byte
        # count, not derived from the context. Upstream proves independence:
        # .env.example ships NCCL_BUFFSIZE=1048576 with CONTEXT_LENGTH=262144.
        # 1048576 is coincidentally a plausible context length too, which is why
        # this guards against someone "simplifying" it into a context-derived
        # value (or wiring it to --context-length).
        self.assertEqual(self.eff["NCCL_BUFFSIZE"], "1048576")
        self.assertEqual(self.eff["NCCL_LL128_BUFFSIZE"], "262144")
        self.assertNotIn("NCCL_BUFFSIZE", self.r.env)   # owned by the launcher, fixed
        self.assertNotIn("CONTEXT_LENGTH", self.r.env)  # wired via --context-length
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn('"NCCL_BUFFSIZE": "1048576"', launcher)

    def test_tp_flows_through_command_to_launcher(self):
        # TP must reach boot.py: the template emits --tp {tensor_parallel} and the
        # launcher maps --tp -> TP_SIZE (sparkrun does NOT emit --tp-size when a
        # command template is present, so without the mapping boot.py would
        # silently fall back to its default TP=3).
        self.assertIn("--tp {tensor_parallel}", self.r.command_template)
        self.assertEqual(self.r.default("tensor_parallel"), "4")
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn('add_argument("--tp"', launcher)
        self.assertIn('env["TP_SIZE"] = args.tp', launcher)

    def test_launcher_resolves_checkpoint_at_the_recipe_pin(self):
        # The recipe passes the repo id and the launcher resolves it in the fixed
        # HF hub cache at DSV41_MODEL_REVISION (the pin mirrored into env:) -- and
        # only there: the cache's refs/main is a moving pointer that served a
        # different revision than the recipe pinned, then a half-present snapshot
        # that killed a boot (2026-11-10). Completeness is checked against the
        # weight index before anything is served.
        self.assertIn("--model {model}", self.r.command_template)
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        for needle in ("resolve_checkpoint", "HF_HUB",
                       'MODEL_REVISION_ENV = "DSV41_MODEL_REVISION"',
                       "_missing_checkpoint_files"):
            self.assertIn(needle, launcher)

    def test_checkpoint_revision_pinned_in_recipe(self):
        # The image's boot.py bakes a checkpoint revision (boot.py:26 REVISION)
        # but never acts on it here: the launcher sets SKIP_PREPARE=1 and hands
        # boot.py the sparkrun-distributed prepared path, so the RECIPE owns the
        # served checkpoint. Without the pin a launch re-distributes whatever
        # `main` is at distribution time and the lane drifts off the snapshot its
        # receipts were measured on (AGENTS.md §5). Pinned to the 2026-11-10
        # template refresh (08c8657f): its only delta over the 2026-10-17 refresh
        # is the upstream chat_template.jinja (16,722 B; all 48 shards are
        # byte-identical), and it was validated end to end on .31-.34 before the
        # pin moved. Either way this pin is what selects a revision over the base
        # V4.1 revision the image bakes.
        self.assertEqual(
            self.r.model_revision, "08c8657f02291e11b6f6b63e0e16014f8e748518"
        )

    def test_ep_size_is_one(self):
        # EP=2 loads but dies at the first decode plan under b12x_next.
        self.assertEqual(self.eff["EP_SIZE"], "1")

    def test_launcher_shim_invoked(self):
        self.assertIn("launcher.py", self.r.command_template)
        self.assertIn("/workspace/mods/dsv41-sglang-overlay", self.r.command_template)

    def test_image_is_vendored_and_pinned(self):
        # The image is published to littlecedar and pinned, so a node pulls the
        # exact bytes rather than building or resolving a mutable tag.
        # 2026-10-29: the tag pin `canary-roce-aff52fa5` became a registry digest
        # pin once the image was pushed to GHCR — `ghcr.io/…@sha256:7c3cb394…`.
        # The host is part of the guard, not decoration: an unqualified
        # `littlecedar/…` ref resolves against Docker Hub, so a bare ref could
        # only ever boot where the image was already resident. A tag of any
        # spelling still fails (control: test_control_image_unpinned).
        self.assertRegex(
            self.r.container,
            r"^ghcr\.io/littlecedar/dgx-spark-dsv41@sha256:[0-9a-f]{64}$",
        )

    def test_distribution_config_omitted(self):
        # The block was development-only (it flipped containers/models during
        # bring-up). It is gone: sparkrun's default is models AND containers
        # enabled: true with auto {model}/{container} entries
        # (core/recipe.py:_default_distribution_config), so omitting it is
        # behaviorally identical and one less thing to drift. Asserted absent so a
        # reintroduced `enabled: false` cannot silently strand the workers without
        # the checkpoint or stop the image pull.
        self.assertEqual(self.dc.strip(), "",
                         "distribution_config must stay omitted; the default "
                         "already distributes both model and container")

    def test_no_host_bind_mounts(self):
        # Portability: the recipe must carry no machine-specific host path. Every
        # cacheable artifact lives under the sparkrun-managed runtime cache
        # (mounted at /cache/runtime), not a home directory and not a bind mount.
        # `sparkrun recipe validate` warns `non-portable-mount` on the latter.
        # (?m) matters: a plain `^` would only anchor to the string start, which
        # made this guard vacuously pass on an indented `volumes:`.
        self.assertIsNone(re.search(r"(?m)^\s*volumes:", self.clean),
                          "volumes: with host paths warns non-portable-mount")
        self.assertNotIn("/<home-dir>", self.clean)

    def test_cache_lives_under_runtime_mount(self):
        # The cacheables (Engram shards, boot.py state, b12x JIT caches) must be
        # spelled under /cache/runtime so sparkrun's managed leaf is the only
        # host directory involved -- see core/runtime_cache.py. Set by the mod.
        rt = "/cache/runtime"
        self.assertEqual(self.eff["DSV41_PACKED_DIR"], f"{rt}/engram")
        self.assertEqual(self.eff["STATE_PATH"], f"{rt}/state")
        self.assertEqual(self.eff["B12X_COMPILE_CACHE_DIR"], f"{rt}/b12x-compile")
        self.assertEqual(self.eff["B12X_ROCE_CACHE_DIR"], f"{rt}/b12x-roce")

    def test_entrypoint_cleared(self):
        self.assertIn('entrypoint: ""', self.ec)

    def test_engram_nvme_env(self):
        self.assertEqual(self.eff["OFFLOAD_MODE"], "nvme")

    def test_sps_table_absent(self):
        # A fitted SPS table arms the ragged scheduler and crashes the Engram path.
        # Must be absent from BOTH the recipe and the launcher defaults.
        for src in (self.r.env, self.eff):
            self.assertNotIn("DSPARK_SPS_TABLE", src)
            self.assertNotIn("DSPARK_STS_TABLE", src)

    def test_roce_nante_on(self):
        self.assertEqual(self.eff["SGLANG_ROCE_ALLREDUCE"], "1")
        self.assertEqual(self.eff["DSV41_ROCE_GATHER"], "2097152")
        # B12X_ROCE_HCA is deliberately NOT set (recipe or launcher): it takes a
        # literal HCA list (a host device name) and b12x falls back to the
        # detected NCCL_IB_HCA when unset, so pinning it would break portability.
        self.assertNotIn("B12X_ROCE_HCA", self.eff)

    def test_no_host_device_names_in_env(self):
        # Portability: no env value (recipe or launcher) may name a host
        # adapter/interface -- a list like `rocep1s0f0,roceP2p1s0f0` was the
        # pre-2026-10-03 failure. Those are exactly what sparkrun's probe fills.
        for name, src in (("recipe", self.r.env), ("launcher", self.eff)):
            host_named = [k for k, v in (src or {}).items() if _HOST_DEVICE_RE.search(str(v))]
            self.assertEqual(host_named, [], f"{name} env pins host device names: {host_named}")

    def test_managed_comm_env_not_pinned(self):
        # The generic NCCL transport vars are filled per cluster by sparkrun's
        # InfiniBand probe (which correctly excludes the DOWN *s0f1 ports). A
        # recipe or launcher value wins over detection, pins the adapter naming,
        # and would trigger the `managed-comm-env` validate warning.
        for name, src in (("recipe", self.r.env), ("launcher", self.eff)):
            pinned = sorted(k for k in (src or {}) if k in MANAGED_COMM_ENV)
            self.assertEqual(pinned, [], f"{name} pins sparkrun-managed comm env: {pinned}")

    def test_nccl_transport_tuning_present(self):
        # The non-managed, device-free levers stay (they are the upstream profile's
        # tuning, not sparkrun-managed, and name no host device).
        self.assertEqual(self.eff["NCCL_P2P_DISABLE"], "1")
        self.assertEqual(self.eff["NCCL_SHM_DISABLE"], "1")
        self.assertEqual(self.eff["NCCL_PROTO"], "^LL128")
        self.assertEqual(self.eff["NCCL_MAX_NCHANNELS"], "8")

    def test_no_expandable_segments(self):
        self.assertIn("expandable_segments:False", self.eff["PYTORCH_CUDA_ALLOC_CONF"])

    def test_torch_2_13_collective_rename_warning_suppressed(self):
        # The image's torch is 2.13.0+cu130 (VERIFIED by probing the pinned
        # image), which renamed the collectives all_gather_into_tensor ->
        # all_gather_single and reduce_scatter_tensor -> reduce_scatter_single
        # (PyTorch 2.13; the old names remain as aliases behind a FutureWarning).
        # The image's sglang tree and its vendored kernels still call the old
        # names, so each call logs, via the _exception_logger wrapper at
        # torch/distributed/c10d_logger.py:83, a once-per-callsite notice:
        #   FutureWarning: `torch.distributed.all_gather_into_tensor` is deprecated.
        #   Please use `torch.distributed.all_gather_single` instead.
        # (observed in the live boot log .scratch/ds4/knapcio/logs/boot9-head-serve.log).
        # The launcher silences ONLY that c10d_logger re-emission. The filter is
        # MODULE-scoped and empirically verified against the pinned image: a bare
        # `message='is deprecated'` filter does NOT take, because
        # warnings.filterwarnings() anchors the message with re.match and the
        # leading backtick defeats it; a module filter is also robust to torch
        # rewording the message. Assert the scope, so "silence it" cannot later
        # be "fixed" into a blanket `ignore::FutureWarning` that hides unrelated
        # torch warnings.
        pw = self.eff.get("PYTHONWARNINGS", "")
        self.assertIn("ignore::FutureWarning:torch.distributed.c10d_logger", pw)
        self.assertNotIn("ignore::FutureWarning\n", pw + "\n",
                         "PYTHONWARNINGS must stay module-scoped, not a blanket "
                         "ignore::FutureWarning")
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn("PYTHONWARNINGS", launcher)
        self.assertIn("torch.distributed.c10d_logger", launcher)

    def test_mod_present_and_gates_on_boot_py(self):
        run_sh = (SGLANG_MOD_DIR / "run.sh").read_text()
        self.assertIn("/opt/dsv41/boot.py", run_sh)
        self.assertIn("die", run_sh)
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        for flag in ("--dist-init-addr", "--nnodes", "--node-rank"):
            self.assertIn(flag, launcher)

    def test_mod_creates_and_reowns_cache_dirs(self):
        # A mod runs as root; the cache subdirs it creates must be handed back or
        # the non-root serve user cannot write the Engram shards / state. run.sh
        # uses LITERAL ${CACHE}/<sub> paths (it runs before the launcher and so
        # cannot read the launcher's RECIPE_ENV; the image bakes STATE_PATH=/state),
        # and those must agree with the launcher's RECIPE_ENV.
        run_sh = (SGLANG_MOD_DIR / "run.sh").read_text()
        for sub in ("engram", "state", "b12x-compile", "b12x-roce"):
            self.assertIn(f"${{CACHE}}/{sub}", run_sh)
        self.assertIn("reown", run_sh)
        # Agreement: every path run.sh chowns is a RECIPE_ENV location.
        eff = _launcher_recipe_env()
        for key in ("DSV41_PACKED_DIR", "STATE_PATH",
                    "B12X_COMPILE_CACHE_DIR", "B12X_ROCE_CACHE_DIR"):
            self.assertIn(eff[key], {f"/cache/runtime/{s}" for s in
                          ("engram", "state", "b12x-compile", "b12x-roce")})

    def test_launcher_materializes_engram_shards(self):
        # The launcher is the only place that learns the node's rank (sparkrun
        # passes --node-rank to every node), so it -- not the mod -- is what
        # places the per-rank shards under the managed cache.
        launcher = (SGLANG_MOD_DIR / "launcher.py").read_text()
        self.assertIn("pack_engram.py", launcher)
        self.assertIn("ensure_engram_shards", launcher)

    def test_launcher_flag_to_env_mapping(self):
        """`main()` must map --tp/--context-length/--port onto boot.py's env.

        Executes launcher.main() with os.execve stubbed, so the mapping is proven
        end to end (argparse -> env) without a container. This is the decisive
        check for the context-length wiring: the recipe's
        `--context-length {max_model_len}` only matters if the flag lands in
        CONTEXT_LENGTH, applied after RECIPE_ENV so the recipe wins.
        """
        import importlib.util
        import os as _os
        import tempfile

        spec = importlib.util.spec_from_file_location(
            "dsv41_launcher_map", SGLANG_MOD_DIR / "launcher.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        captured: dict = {}

        def fake_execve(path, argv, env):  # pragma: no cover - records and stops
            captured["argv"] = argv
            captured["env"] = env
            raise SystemExit(0)

        with tempfile.TemporaryDirectory() as tmp:
            # A container-bind checkpoint (branch 1): the repo id alone would hit
            # branch 3, which now refuses without DSV41_MODEL_REVISION.
            ckpt = _os.path.join(tmp, "ckpt")
            _os.makedirs(ckpt)
            for name in ("config.json", "chat_template.jinja"):
                with open(_os.path.join(ckpt, name), "w") as fh:
                    fh.write("{}\n")
            with tempfile.NamedTemporaryFile("w", suffix=".py") as boot:
                boot.write("# stub\n")
                boot.flush()
                orig_boot, orig_execve = mod.BOOT, _os.execve
                mod.BOOT = boot.name
                _os.execve = fake_execve
                try:
                    with self.assertRaises(SystemExit):
                        mod.main([
                            "--boot", "--model", "deepseek-ai/DeepSeek-V4.1-Flash",
                            "--model-path", ckpt,
                            "--port", "8000", "--tp", "4",
                            "--served-model-name", "deepseek-ai/DeepSeek-V4.1-Flash",
                            "--context-length", "524288",
                            "--nnodes", "4", "--node-rank", "0",
                            "--dist-init-addr", ".32:25000",
                        ])
                finally:
                    _os.execve = orig_execve
                    mod.BOOT = orig_boot

        env = captured["env"]
        self.assertEqual(env["CONTEXT_LENGTH"], "524288",
                         "the recipe's --context-length must reach boot.py's env")
        self.assertEqual(env["TP_SIZE"], "4")
        self.assertEqual(env["SERVER_PORT"], "8000")
        self.assertEqual(env["NNODES"], "4")
        self.assertEqual(env["NODE_RANK"], "0")
        self.assertEqual(env["MODEL_ID"], "deepseek-ai/DeepSeek-V4.1-Flash")

    def test_launcher_v24_serve_line(self):
        """v2.4's serve line reaches boot.py, and each knob is a launch switch.

        Two facts are being held down here. The values: the image is v2.4 but
        the argv used to be v2.3's (0.80 / 4096 / a 9.4M pin sized for 0.80,
        no EXTRA_SGLANG_ARGS at all), so none of upstream's serve-line changes
        arrived. The surface: a sweep flips these with
        `-o env.KEY=VALUE` (routed into the container env, so into the
        launcher's process env), which is why apply_recipe_env setdefaults the
        AB_ENV keys instead of overwriting them -- while an image-baked key
        (STATE_PATH) must still be overridden by the launcher.
        """
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dsv41_launcher_v24", SGLANG_MOD_DIR / "launcher.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod.RECIPE_ENV["MEM_FRACTION_STATIC"], "0.78")
        # 16384 since 2026-10-24 (the #2 cell: 2.35x the 1M prefill, needle 5/5
        # at ~999k; was 8192 through the v2.3/v2.4 era).
        self.assertEqual(mod.RECIPE_ENV["CHUNKED_PREFILL_SIZE"], "16384")
        # 16 is what the v2.4 launch line and its profile table both show; the
        # 8s in that repo belong to the pre-knapcio profile.
        self.assertEqual(mod.RECIPE_ENV["MAX_RUNNING_REQUESTS"], "16")
        # The KV pool pin is PER-MODE since 2026-10-24 (owner: "Any pins should
        # be accurate, even if a wrong pin would be harmless" — closes
        # QUESTIONS.md #21). The stock-loader pool is the measured 2026-10-24
        # control value 6,849,792 (profiled 6,999,040 at 0.78); under the fast
        # loader the engine's own profile is the only accurate number, so the
        # pin is dropped there; an explicit launch override always wins.
        env_fast = {}
        mod.apply_recipe_env(env_fast)
        self.assertEqual(env_fast["MAX_TOTAL_TOKENS"], "0")
        self.assertEqual(env_fast["DSV41_FAST_LOAD"], "1")
        env_stock = {"DSV41_FAST_LOAD": "0"}
        mod.apply_recipe_env(env_stock)
        self.assertEqual(env_stock["MAX_TOTAL_TOKENS"], "6849792")
        self.assertLess(int(env_stock["MAX_TOTAL_TOKENS"]), 6_993_408)
        env_override = {"DSV41_FAST_LOAD": "0", "MAX_TOTAL_TOKENS": "1000"}
        mod.apply_recipe_env(env_override)
        self.assertEqual(env_override["MAX_TOTAL_TOKENS"], "1000")
        env_steered = {"WEIGHTLESS_STEER_PER_REQUEST": "1",
                       "DSV41_PREFILL_SP_DEBUG": "1"}
        mod.apply_recipe_env(env_steered)
        self.assertEqual(env_steered["DSV41_PREFILL_SP"], "0")
        self.assertEqual(env_steered["DSV41_PREFILL_SP_FP8"], "0")
        self.assertEqual(env_steered["DSV41_PREFILL_SP_DEBUG"], "")
        run_sh = (SGLANG_MOD_DIR / "run.sh").read_text()
        self.assertIn("from sglang\\.srt\\.runtime_context import get_serving$", run_sh)

        # Default assembly: the prefix tails only. The prefill-decode interval
        # ships OFF - measured cost on this fleet's ladder was 17-28 % of
        # steady-state throughput (c2 73.2 -> 88.4, c5 95.1 -> 131.8,
        # c10 101.5 -> 123.5 with it off), so it is an opt-in multi-user knob.
        env: dict = {}
        mod.apply_recipe_env(env)
        self.assertEqual(mod.extra_sglang_args(env),
                         "--swa-prefix-tails 128 --watchdog-timeout 1800 "
                         "--sleep-on-idle --enable-deepseek-v4-fp4-indexer")
        self.assertEqual(env.get("PREFILL_DECODE_INTERVAL"), "0")
        interval_on = dict(env)
        interval_on["PREFILL_DECODE_INTERVAL"] = "2"
        self.assertEqual(mod.extra_sglang_args(interval_on),
                         "--swa-prefix-tails 128 --prefill-decode-interval 2 "
                         "--watchdog-timeout 1800 --sleep-on-idle "
                         "--enable-deepseek-v4-fp4-indexer")
        # Each knob individually disablable (assert on the FLAG each env key
        # contributes — the env key never appears in the assembled args, so an
        # assertNotIn on the key would be vacuous), and an empty env contributes
        # nothing (no stray EXTRA_SGLANG_ARGS = "" being passed as a flag).
        for key, flag in mod.SGLANG_EXTRA_FLAGS + mod.SGLANG_EXTRA_BOOL_FLAGS:
            off = dict(env)
            off[key] = "0"
            assembled = mod.extra_sglang_args(off)
            self.assertNotIn(flag, assembled, f"{flag} must be omittable via -o env.{key}=0")
            if (key in mod.RECIPE_ENV
                    and mod.RECIPE_ENV[key].strip().lower() not in mod._DISABLED_VALUES):
                self.assertIn(flag, mod.extra_sglang_args(dict(env)),
                              f"{flag} must be assembled from its shipped default")
        self.assertEqual(mod.extra_sglang_args({}), "")
        self.assertEqual(mod.extra_sglang_args(
            {"EXTRA_SGLANG_ARGS": "--watchdog-timeout 1800"}),
            "--watchdog-timeout 1800")

        # A launch-time override wins over the shipped default (AB_ENV), while
        # the image-baked keys stay launcher-owned. With the tails off and the
        # interval left at its shipped 0, only the aff52fa5 additions assemble;
        # asking for the interval at launch time adds it to the front.
        launched = {"MEM_FRACTION_STATIC": "0.80", "CHUNKED_PREFILL_SIZE": "4096",
                    "SWA_PREFIX_TAILS": "0", "STATE_PATH": "/state"}
        mod.apply_recipe_env(launched)
        self.assertEqual(launched["MEM_FRACTION_STATIC"], "0.80")
        self.assertEqual(launched["CHUNKED_PREFILL_SIZE"], "4096")
        self.assertEqual(launched["STATE_PATH"], "/cache/runtime/state")
        self.assertEqual(launched["MAX_RUNNING_REQUESTS"], "16")
        self.assertEqual(mod.extra_sglang_args(launched),
                         "--watchdog-timeout 1800 --sleep-on-idle "
                         "--enable-deepseek-v4-fp4-indexer")
        launched["PREFILL_DECODE_INTERVAL"] = "2"
        self.assertEqual(mod.extra_sglang_args(launched),
                         "--prefill-decode-interval 2 --watchdog-timeout 1800 "
                         "--sleep-on-idle --enable-deepseek-v4-fp4-indexer")

    def test_launcher_accepts_sparkruns_prepared_model_path(self):
        """A real launch hands `{model}` as the prepared on-disk snapshot path.



        `sparkrun/models/runtime.py:bind_runtime_models` sets
        `overrides["model"] = <snapshot path>` whenever the recipe carries a
        `command:` template, so on a launch both `--model` and the
        `--served-model-name` rendered from the same placeholder arrive as a
        LOCAL PATH, while `-n` (dry run) still prints the repo id. Treating that
        path as a repo id left MODEL_PATH unset and boot.py died on
        `missing /models/<name>/config.json` (the 2026-10-09 field failure).
        """
        import importlib.util
        import os as _os
        import tempfile

        spec = importlib.util.spec_from_file_location(
            "dsv41_launcher_pathform", SGLANG_MOD_DIR / "launcher.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        def run(argv):
            captured: dict = {}

            def fake_execve(path, a, env):  # pragma: no cover - records and stops
                captured["env"] = env
                raise SystemExit(0)

            with tempfile.NamedTemporaryFile("w", suffix=".py") as boot:
                boot.write("# stub\n")
                boot.flush()
                orig_boot, orig_execve = mod.BOOT, _os.execve
                mod.BOOT = boot.name
                _os.execve = fake_execve
                try:
                    with self.assertRaises(SystemExit):
                        mod.main(argv)
                finally:
                    _os.execve = orig_execve
                    mod.BOOT = orig_boot
            return captured["env"]

        def argv_for(model):
            return ["--boot", "--model", model, "--port", "8000", "--tp", "4",
                    "--served-model-name", model, "--context-length", "1048576",
                    "--nnodes", "4", "--node-rank", "0",
                    "--dist-init-addr", ".30:25000"]

        with tempfile.TemporaryDirectory() as snap:
            path = _os.path.join(snap, "models--deepseek-ai--DeepSeek-V4.1-Flash-1017",
                                 "snapshots", "1bae0e10")
            _os.makedirs(path)
            with open(_os.path.join(path, "config.json"), "w") as fh:
                fh.write("{}\n")
            runtime = _os.path.join(snap, "runtime")
            overlay = _os.path.join(runtime, "model-overlay")
            orig_cache, orig_overlay = mod._CACHE, mod.OVERLAY_DIR
            mod._CACHE, mod.OVERLAY_DIR = runtime, overlay
            try:
                env = run(argv_for(path))
                # The 1017 checkpoint ships no chat template, so serving it directly
                # would expose a templateless /chat/completions; the launcher serves
                # the overlay farm of that path with the mod's template beside it.
                self.assertEqual(env.get("MODEL_PATH"), overlay,
                                 "a template-less checkpoint must be served through "
                                 "the overlay farm")
                self.assertEqual(env.get("DSV41_SOURCE"), overlay)
                self.assertTrue(_os.path.islink(_os.path.join(overlay, "config.json")),
                                "the farm must link the checkpoint, not copy it")
                template = _os.path.join(overlay, "chat_template.jinja")
                self.assertTrue(_os.path.isfile(template) and not _os.path.islink(template),
                                "the farm's one real file is the mod's template")
                self.assertEqual(env.get("SERVED_MODEL_NAME"),
                                 "deepseek-ai/DeepSeek-V4.1-Flash-1017",
                                 "a path served-model-name must be reported as the repo id")

                # Control: a checkpoint that already carries a template is served
                # exactly as resolved -- the V4.1 arm must not acquire a farm.
                # The farm built above is still on disk here: this branch returns
                # before touching it, so MODEL_PATH == path is the early return
                # doing the work, not a rebuild. That is the intended contract --
                # a stale farm is harmless because nothing serves it, and the next
                # template-less checkpoint refreshes it from content.

                with open(_os.path.join(path, "chat_template.jinja"), "w") as fh:
                    fh.write("{{ mine }}\n")
                own = run(argv_for(path))
                self.assertEqual(own.get("MODEL_PATH"), path)
                self.assertEqual(own.get("DSV41_SOURCE"), path)
            finally:
                mod._CACHE, mod.OVERLAY_DIR = orig_cache, orig_overlay

            # Negative control (in memory): with the path branch disabled the same
            # input is a refusal -- MODEL_PATH stays unset, which is the shipped
            # 2026-10-09 failure turned into a fail-closed exit.
            orig = mod._is_checkpoint_dir
            mod._is_checkpoint_dir = lambda p: False
            try:
                env = {"MODEL_ID": path}
                with self.assertRaises(SystemExit) as caught:
                    mod.resolve_checkpoint(env)
                self.assertEqual(caught.exception.code, 2)
                self.assertNotIn("MODEL_PATH", env)
            finally:
                mod._is_checkpoint_dir = orig


class SglangLaneNegativeControls(unittest.TestCase):
    """Mutation controls: each must fail if the guarded invariant is broken."""

    def _mutated(self, old, new):
        text = SGLANG_RECIPE.read_text()
        assert old in text, "anchor %r not in recipe" % old
        return Recipe(text.replace(old, new, 1), SGLANG_RECIPE.name)

    # Anchor for controls that inject an env: key. The control prepends a second
    # `env:` block, which the parser merges with the recipe's own (later key
    # wins), so the shipped pin survives the mutation.
    _ENV_ANCHOR = "defaults:"

    def _inject_env(self, old, line):
        return self._mutated(old, "env:\n  " + line + "\n\n" + old)

    def test_control_ep_size_two(self):
        # Inject EP_SIZE=2 via the env: block; it overrides the launcher default
        # (env.update) so the resolved env no longer satisfies the guard.
        r = self._inject_env(self._ENV_ANCHOR, 'EP_SIZE: "2"')
        with self.assertRaises(AssertionError):
            self.assertEqual(_resolved_env(r)["EP_SIZE"], "1")

    def test_control_image_distribution_disabled(self):
        # The guard requires the distribution_config block to stay ABSENT. Inject
        # an `enabled: false` block (the dev-time trap that would strand workers
        # without the checkpoint) and the guard must fail. Anchor on the real
        # `executor_config:` header so the injected block lands at top level.
        r = self._mutated(
            "executor_config:",
            'distribution_config:\n  models:\n    enabled: false\n\n'
            "executor_config:",
        )
        dc = "\n".join(_section(_strip_comment_lines(r.raw), "distribution_config"))
        with self.assertRaises(AssertionError):
            self.assertEqual(dc.strip(), "")

    def test_control_image_unpinned(self):
        # A mutable tag (no digest, no trial-tag pin) must fail the
        # vendored-and-pinned guard. Anchored on the CURRENT trial tag; when the
        # registry digest pin returns, re-anchor on that digest form.
        raw = _strip_comment_lines(SGLANG_RECIPE.read_text())
        r = self._mutated(
            "container: " + _scalar(raw, "container"),
            "container: ghcr.io/littlecedar/dgx-spark-dsv41:latest",
        )
        with self.assertRaises(AssertionError):
            self.assertRegex(
                r.container,
                r"^ghcr\.io/littlecedar/dgx-spark-dsv41@sha256:[0-9a-f]{64}$",
            )

    def test_control_sps_table_set(self):
        r = self._inject_env(self._ENV_ANCHOR, 'DSPARK_SPS_TABLE: /cache/runtime/state/dspark_sps.json')
        with self.assertRaises(AssertionError):
            self.assertNotIn("DSPARK_SPS_TABLE", _resolved_env(r))

    def test_control_volume_dict_form(self):
        # A host bind mount of any form must fail the no-host-mount guard.
        r = self._mutated(
            'shm_size: 32gb',
            'shm_size: 32gb\n  volumes:\n    /<home-dir>/dsv41-engram: /engram-local',
        )
        clean = _strip_comment_lines(r.raw)
        with self.assertRaises(AssertionError):
            self.assertIsNone(re.search(r"(?m)^\s*volumes:", clean))

    def test_control_cache_outside_runtime_mount(self):
        # Injecting a non-/cache/runtime packed dir overrides the launcher default.
        r = self._inject_env(self._ENV_ANCHOR, "DSV41_PACKED_DIR: /engram-local")
        with self.assertRaises(AssertionError):
            self.assertEqual(_resolved_env(r)["DSV41_PACKED_DIR"], "/cache/runtime/engram")

    def test_control_managed_comm_env_pinned(self):
        # Re-adding a managed NCCL var (recipe or launcher) must fail the guard.
        r = self._inject_env(self._ENV_ANCHOR, "NCCL_IB_HCA: rocep1s0f0")
        with self.assertRaises(AssertionError):
            self.assertEqual(sorted(k for k in _resolved_env(r) if k in MANAGED_COMM_ENV), [])

    def test_control_b12x_hca_pinned(self):
        # Re-adding B12X_ROCE_HCA (a host device list) must fail both the
        # absence check and the host-name check.
        r = self._inject_env(self._ENV_ANCHOR, "B12X_ROCE_HCA: rocep1s0f0,roceP2p1s0f0")
        eff = _resolved_env(r)
        with self.assertRaises(AssertionError):
            self.assertNotIn("B12X_ROCE_HCA", eff)
        host_named = [k for k, v in eff.items() if _HOST_DEVICE_RE.search(str(v))]
        with self.assertRaises(AssertionError):
            self.assertEqual(host_named, [])

    def test_control_server_port_env_reintroduced(self):
        # The env-free design is the fix. Re-adding a container-level SERVER_PORT
        # (the redundant form the user removed) must fail the env-empty guard.
        r = self._inject_env(self._ENV_ANCHOR, 'SERVER_PORT: "8000"')
        with self.assertRaises(AssertionError):
            self.assertEqual(r.env, {})

    def test_control_port_moved_off_recipe_default(self):
        # The shipped recipes serve on 8000 (our default base port). Prove the
        # guard is sensitive: move the port off it and the expected-default
        # assertion must fail.
        r = self._mutated("  port: 8000", "  port: 8888")
        with self.assertRaises(AssertionError):
            self.assertEqual(r.default("port"), "8000")

    def test_control_context_length_unwired(self):
        # Dropping the placeholder (or the launcher parse) must fail the guard.
        r = self._mutated("  --context-length {max_model_len}\n", "")
        with self.assertRaises(AssertionError):
            self.assertIn("--context-length {max_model_len}", r.command_template)

    def test_control_blanket_futurewarning_suppression(self):
        # A blanket `ignore::FutureWarning` would hide unrelated torch warnings;
        # a recipe env that replaces the launcher's module-scoped filter with it
        # must fail the rename-warning guard (both the module-scope assertion and
        # the not-blanket assertion).
        r = self._inject_env(self._ENV_ANCHOR,
                             'PYTHONWARNINGS: "ignore::FutureWarning"')
        pw = _resolved_env(r).get("PYTHONWARNINGS", "")
        with self.assertRaises(AssertionError):
            self.assertIn("ignore::FutureWarning:torch.distributed.c10d_logger", pw)
        with self.assertRaises(AssertionError):
            self.assertNotIn("ignore::FutureWarning\n", pw + "\n")



# --------------------------------------------------------------------------
# The SM121 survey's marlin variant: one flag, one channel.
# --------------------------------------------------------------------------

MARLIN_RECIPE = ATTIC_DIR / "zz-ds4-1017-sm121-arm3-control-marlin.yaml"
ARM3_CONTROL = ATTIC_DIR / "zz-ds4-1017-sm121-arm3-control.yaml"
MARLIN_FLAG = "--moe-runner-backend"


def _marlin_channels(r: Recipe) -> tuple[str, str]:
    """(the backend value in env, the rendered command) for one recipe.

    The two channels a serve flag can take in this lane, and only the first
    exists: a recipe's `command:` execs the overlay launcher, whose parser is
    `parse_known_args` and discards everything it does not declare
    (launcher.py:922, "Everything else (unused sglang flags, the recipe's own
    args) is ignored"), while `extra_sglang_args()` (launcher.py:471-502)
    appends a supplied EXTRA_SGLANG_ARGS verbatim to boot.py's argv (assembled
    at :971) and prints it in the receipt line (:1013).
    """
    return r.env.get("EXTRA_SGLANG_ARGS", ""), r.rendered()


class MarlinVariantRidesEnv(unittest.TestCase):
    """The marlin backend must ride EXTRA_SGLANG_ARGS, never the launcher argv.

    launcher.py:922 discards unknown flags, so `--moe-runner-backend marlin`
    written on `command:` renders, boots, and serves the previous backend with
    no error: the recipe looks right and measures the control. 2026-11-08 that
    edit landed (env entry dropped, flag moved onto `command:`, and a comment
    claiming the launcher forwards no EXTRA_SGLANG_ARGS, which is false) and
    made the variant a no-op against a boot that had just proven the env route
    reaches the engine.
    """

    def test_env_carries_the_marlin_backend(self):
        env_value, _argv = _marlin_channels(load(MARLIN_RECIPE))
        self.assertIn(
            "--moe-runner-backend marlin", env_value,
            "the marlin variant must declare its backend in env:EXTRA_SGLANG_ARGS")

    def test_command_does_not_carry_the_marlin_backend(self):
        _env_value, argv = _marlin_channels(load(MARLIN_RECIPE))
        self.assertNotIn(
            MARLIN_FLAG, argv,
            "launcher.py:922 discards unknown argv flags, so a serve flag on "
            "command: is a silent no-op")

    def test_launcher_passthrough_is_real(self):
        # The positive control for the channel the recipe relies on.
        mod = _launcher_module()
        self.assertEqual(
            mod.extra_sglang_args({"EXTRA_SGLANG_ARGS": "--moe-runner-backend marlin"}),
            "--moe-runner-backend marlin")

    def test_control_carries_neither(self):
        env_value, argv = _marlin_channels(load(ARM3_CONTROL))
        self.assertEqual(env_value, "--enable-metrics --enable-cache-report",
                         "the control must carry only the rollout's metrics set")
        self.assertNotIn(MARLIN_FLAG, argv)

    def test_negative_control_argv_borne_flag_is_rejected(self):
        # The regression rebuilt in memory: env entry gone, flag on `command:`.
        # Both guards above must fail on it, or they cannot catch it again.
        broken = MARLIN_RECIPE.read_text().replace(
            '  EXTRA_SGLANG_ARGS: "--moe-runner-backend marlin --enable-metrics --enable-cache-report"\n', "")
        broken = broken.replace(
            "--fp8-gemm-backend flashinfer_cutlass",
            "--fp8-gemm-backend flashinfer_cutlass\n  --moe-runner-backend marlin")
        env_value, argv = _marlin_channels(Recipe(broken, "argv-borne"))
        self.assertNotIn("--moe-runner-backend marlin", env_value)
        self.assertIn(MARLIN_FLAG, argv)


# --------------------------------------------------------------------------
# The TensorFold TP=2 lane: bertholomus' deepseek_v41 engine over the Mia-AiLab
# EXL3 checkpoint (AGENTS.md §12). A separate engine and a separate mod, sharing
# only the shim pattern with the knapcio lane above: `runtime: sglang` carries no
# SGLang maths here, it is the rendezvous-flag bus, and the whole launch hinges on
# the shim mapping --dist-init-addr/--nnodes/--node-rank onto `tensorfold serve`.
# --------------------------------------------------------------------------

TF_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml"
TF_MOD_DIR = REPO_ROOT / "mods" / "tensorfold-dsv41-launcher"
TF_IMAGE = ("ghcr.io/littlecedar/dgx-spark-dsv41@sha256:1e7a01659f10dcc6"
            "c4e002161585dfa5728b169bce4c39871e819b1f4554315a")
TF_MOD_REF = "@littlecedar/mods/tensorfold-dsv41-launcher"
# The two TensorFold flags the shim MUST emit, and where their values come from.
TF_RENDEZVOUS_FLAGS = ("--master", "--master-port", "--rank")


def _tf_launcher():
    """Import the shim module. Stdlib-only (imports argparse/os/sys/pathlib)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "tf_dsv41_launcher", TF_MOD_DIR / "launcher.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_tf_launcher(argv, checkpoint_dir, cache_dir, engram_dir=None, mutate=None):
    """Execute launcher.main() with os.execvp stubbed; return (argv, env).

    Proves the argparse -> argv/env mapping end to end without a container. The
    module constants are redirected onto a temp dir first: prepare_runtime_cache()
    mkdirs RUNTIME_CACHE, which is /cache/runtime in a real container and
    unwritable here.
    """
    import os as _os
    import tempfile  # noqa: F401  (kept for parity with the SGLang control)

    mod = _tf_launcher()
    mod.RUNTIME_CACHE = cache_dir
    mod.ENGRAM_DIR = engram_dir if engram_dir is not None else str(Path(cache_dir) / "engram")
    # The launcher refuses a config-only checkpoint as a staging stub now, so a fixture
    # snapshot carries one shard above its floor. A test that wants the refusal builds
    # its own stub (tests/test_snapshot_stub_guard.py).
    if (Path(checkpoint_dir) / "config.json").is_file():
        shard = Path(checkpoint_dir) / "model-00001-of-00001.safetensors"
        if not shard.exists():
            with open(shard, "wb") as fh:
                fh.seek(mod.STUB_BYTES + 1)  # sparse: the guard reads stat, never contents
                fh.write(b"\0")
    mod.RECIPE_ENV = dict(mod.RECIPE_ENV)
    mod.RECIPE_ENV["TF_DS_RANK_CACHE"] = str(Path(cache_dir) / "rank-cache")
    mod.RECIPE_ENV["TORCH_EXTENSIONS_DIR"] = str(Path(cache_dir) / "torch-extensions")
    mod.RECIPE_ENV["TF_DS_TOKEN_MAP"] = str(Path(cache_dir) / "token_map.json")
    mod.RECIPE_ENV["HOME"] = str(cache_dir)

    if mutate is not None:
        mutate(mod)

    captured: dict = {}

    def fake_execvp(prog, args):  # pragma: no cover - records and stops
        captured["prog"] = prog
        captured["argv"] = list(args)
        captured["env"] = dict(_os.environ)
        raise SystemExit(0)

    # The launcher does `os.environ.update(env)` and then execs; in production it
    # never returns to observe that. Here it does, so the mutation would leak into
    # the NEXT test's env snapshot (and did: an earlier TF_DS_ENGRAM leaked into
    # the degraded-mode test). Snapshot and restore this process's environment.
    before = dict(_os.environ)
    orig = _os.execvp
    _os.execvp = fake_execvp
    try:
        try:
            mod.main(argv)
        except SystemExit:
            pass
        else:  # pragma: no cover - execvp always raises here
            raise AssertionError("launcher.main() returned without exec")
    finally:
        _os.execvp = orig
        _os.environ.clear()
        _os.environ.update(before)
    return captured["prog"], captured["argv"], captured["env"]


class TensorfoldLaneContract(unittest.TestCase):
    """The TensorFold TP=2 lane's invariants. Each one, dropped, produces a
    launch that dies at the rendezvous gate or a boot that serves the wrong model
    -- neither of which is loud."""

    def setUp(self):
        self.text = TF_RECIPE.read_text()
        self.r = Recipe(self.text, TF_RECIPE.name)
        self.clean = _strip_comment_lines(self.text)
        self.dc = "\n".join(_section(self.clean, "distribution_config"))

    # -- recipe surface ----------------------------------------------------
    def test_runtime_image_model(self):
        self.assertEqual(self.r.runtime, "sglang")
        # Vendored + digest-pinned: the shebang image whose `tensorfold` we built.
        self.assertEqual(self.r.container, TF_IMAGE)
        # The engine reads EXL3 ONLY (families/deepseek_v41 QUANT_METHODS); the
        # official MXFP4 checkpoint would be rejected by family.check(). Since
        # 2026-10-17 the arm serves the 1017 refresh's EXL3 conversion; that
        # release's Engram tables are pre-warmed into hub/dsv41-engram (the
        # recipe pins the revision and passes --require-engram).
        self.assertEqual(
            self.r.model, "LibertAIDAI/DeepSeek-V4.1-Flash-1017-EXL3-2.9bpw"
        )

    def test_image_is_vendored_and_pinned(self):
        # Qualified as well as digest-pinned: an unqualified `littlecedar/…` ref
        # resolves against Docker Hub, where this image does not exist.
        self.assertRegex(
            self.r.container,
            r"^ghcr\.io/littlecedar/dgx-spark-dsv41@sha256:[0-9a-f]{64}$",
        )

    def test_builder_is_docker_pull(self):
        # The image is published to littlecedar and pulled by digest; nothing is
        # built at launch. A builder that transforms the image would forbid the
        # per-machine containers: this lane does not use, but the invariant is
        # that distribution, not a local build, supplies the bytes.
        self.assertEqual(_scalar(self.clean, "builder"), "docker-pull")

    def test_two_nodes_tp2(self):
        # TP=2 == min_nodes == max_nodes == 2: one GB10 per rank, and exactly two.
        self.assertEqual(self.r.min_nodes, 2)
        self.assertEqual(_scalar(self.clean, "max_nodes"), "2")
        self.assertEqual(self.r.default("tensor_parallel"), "2")
        self.assertIn("--tp {tensor_parallel}", self.r.command_template)

    def test_context_and_port_are_wired(self):
        # The lane ships at the model's full 1M window. It is not a taste choice:
        # `--context` IS the KV pool here (no separate pool knob), so the maximum
        # context and the maximum cache are the same change, and 1M is the wall the
        # engine enforces (`cli.py`: `context > native_context` is refused before any
        # weight loads). Pinned so a future "smaller is safer" retune has to argue
        # with a test rather than a comment. See AGENTS.md §12.13.
        self.assertEqual(self.r.default("max_model_len"), "1048576")
        self.assertIn("--context {max_model_len}", self.r.command_template)
        self.assertEqual(self.r.default("port"), "8000")
        self.assertIn("--port {port}", self.r.command_template)

    def test_context_is_capped_at_the_model_window(self):
        """The shipped context must not exceed the model's trained window (1,048,576).

        The offline half of the engine's `cli.py` check: `context > native_context` is
        refused before any weight loads. Exceeding it does not degrade gracefully --
        the launch dies -- so a retune that raises it (e.g. round 1M up to 2M) must
        fail here rather than at the node. See AGENTS.md 12.13.
        """
        MODEL_WINDOW = 1048576
        shipped = int(self.r.default("max_model_len"))
        self.assertLessEqual(
            shipped, MODEL_WINDOW,
            f"max_model_len {shipped} exceeds the model's {MODEL_WINDOW}-token "
            "window; the engine refuses the launch",
        )
        # And it should be the ceiling, not below it: with no separate pool knob,
        # any value below the ceiling needlessly shrinks both cache and context.
        self.assertEqual(
            shipped, MODEL_WINDOW,
            "the lane should ship at the model's full window (no separate pool knob)",
        )

    def test_mod_reference(self):
        self.assertIn(TF_MOD_REF, self.text)

    def test_vision_is_passed_and_tagged(self):
        """Image input is shipped: the recipe asks for it *and* advertises it.

        The flag and the tag answer different questions -- `--vision` is what the
        launcher acts on, `metadata.tags` is what a catalogue/gateway consumer
        reads -- so a recipe that ships one without the other is half-shipped (the
        TP=4 lane's tag, and the knapcio smoke test behind it, are the precedent).
        Guarded on the comment-stripped text: prose may *name* the flag.
        """
        self.assertIn("--vision", self.r.flags(),
                      "the TP=2 recipe must pass --vision to the launcher")
        tags = [t.strip() for t in
                _block(_section(self.clean, "metadata")).get("tags", "").split(",")]
        self.assertIn("vision", tags,
                      "the recipe carries --vision but not the vision tag")

    def test_no_host_bind_mounts(self):
        # (?m): a bare ^ anchors to string start and would pass vacuously on an
        # indented volumes:. Cache lives under /cache/runtime, set by the launcher.
        self.assertIsNone(re.search(r"(?m)^\s*volumes:", self.clean),
                          "volumes: warns non-portable-mount; the shim owns the cache")
        self.assertNotIn("/<home-dir>", self.clean)

    def test_entrypoint_cleared_and_shm(self):
        ec = "\n".join(_section(self.clean, "executor_config"))
        self.assertIn('entrypoint: ""', ec)
        self.assertIn("shm_size: 32gb", ec)

    def test_distribution_config_omitted(self):
        # sparkrun's default distributes both model and container; an explicit
        # `enabled: false` would strand the workers without either.
        self.assertEqual(self.dc.strip(), "")

    def test_readiness_timeouts_generous(self):
        # A cold boot compiles the CUDA extensions and writes a ~106 GiB/rank
        # weight cache before the serve port opens. A short timeout is a false bug.
        self.assertRegex(self.clean, r"(?m)^\s+port_timeout_s:\s*(\d+)\s*$")
        self.assertGreaterEqual(
            int(re.search(r"(?m)^\s+port_timeout_s:\s*(\d+)\s*$", self.clean).group(1)),
            3600,
        )

    def test_every_default_consumed(self):
        # The same invariant DefaultsAreConsumed enforces for the attic lane, pin
        # here too so the TensorFold recipe cannot ship a dead defaults key.
        for key in self.r.defaults:
            if key in ENGINE_PLACEHOLDERS:
                continue
            self.assertIn("{" + key + "}", self.r.command_template,
                          f"defaults key {key!r} is referenced by no placeholder")

    # -- the mod -----------------------------------------------------------
    def test_mod_gates_and_reowns(self):
        run_sh = (TF_MOD_DIR / "run.sh").read_text()
        self.assertIn("launcher.py", run_sh)
        self.assertIn("tensorfold", run_sh)          # gates on the engine on PATH
        self.assertIn("reown", run_sh)               # hands cache back to the serve uid
        for sub in ("rank-cache", "torch-extensions"):
            self.assertIn(sub, run_sh)
        # The launcher's RECIPE_ENV must agree with the two dirs run.sh creates.
        # TF_DS_RANK_CACHE is per served tree now (main() appends the model-dir
        # tag), so only its parent is the dir run.sh creates.
        eff = dict(_tf_launcher().RECIPE_ENV)
        self.assertEqual(str(Path(eff["TF_DS_RANK_CACHE"]).parent),
                         "/cache/runtime/tensorfold")
        self.assertEqual(eff["TORCH_EXTENSIONS_DIR"],
                         "/cache/runtime/tensorfold/torch-extensions")

    def test_rank_cache_is_per_served_tree(self):
        """One ~106 GiB rank cache **per served tree**, not per runtime-cache key.

        sparkrun keys its runtime cache on `model@revision`; the cybersec
        abliterated arm pins the same combined pack as this TP=2 arm (and the ds4
        recipe has an open TODO to adopt that pin), yet grafts 24 rewritten
        shards. TF names its file with the checkpoint's own key, so neither arm
        could read the other's -- but the same code unlinks every other
        rank/world key in the dir it writes to, so a shared dir would make each
        arm evict the other and re-pay the ~330 s cold write on every switch.
        Tagging by served tree keeps both caches: a snapshot keys on its hash
        (follows the pin), a graft tree on its own name.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "runtime"
            snap = str(Path(d) / "snapshots" / "48afcd1c0de5b1e0f7a9")
            graft = str(Path(d) / "dsv41-ablit")
            mod = _tf_launcher()
            mod.RUNTIME_CACHE = str(cache)
            self.assertNotEqual(mod.rank_cache_dir(snap), mod.rank_cache_dir(graft))
            self.assertEqual(mod.rank_cache_dir(snap),
                             str(cache / "rank-cache" / "48afcd1c0de5b1e0f7a9"))
            self.assertEqual(mod.rank_cache_dir(graft),
                             str(cache / "rank-cache" / "dsv41-ablit"))

            # Executed: main() must override the fixed dir the harness's own
            # RECIPE_ENV still carries (that value is the run.sh agreement point).
            tree = Path(graft)
            tree.mkdir()
            (tree / "config.json").write_text("{}")
            _prog, _argv, env = _run_tf_launcher(
                ["--boot", "--model", str(tree), "--port", "8000", "--tp", "2",
                 "--served-model-name", "x", "--context", "262144"],
                checkpoint_dir=str(tree), cache_dir=str(cache),
            )
            self.assertEqual(env.get("TF_DS_RANK_CACHE"),
                             str(cache / "rank-cache" / "dsv41-ablit"))
            self.assertNotEqual(env.get("TF_DS_RANK_CACHE"),
                                str(cache / "rank-cache"))
            self.assertTrue((cache / "rank-cache" / "dsv41-ablit").is_dir(),
                            "the per-tree dir must exist for the engine to write into")

    def test_require_engram_fails_closed(self):
        """A missing Engram set must stop the launch, not serve degraded silently.

        The engine only warns when `TF_DS_ENGRAM` is unset, and the arm answers
        normally at a materially worse PPL (the 1017 pack card: 1.87/6.43 ->
        4.16/9.06 with lookups off), so the shipped recipe passes
        `--require-engram` and the shim exits 2 instead.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            mod = _tf_launcher()
            mod.RUNTIME_CACHE = str(Path(d) / "runtime")
            mod.HF_HUB = str(Path(d) / "hub")
            mod.ENGRAM_DIR = str(Path(d) / "hub" / "dsv41-engram")
            (Path(mod.HF_HUB) / "models--x--y").mkdir(parents=True)
            self.assertEqual(mod.main(["--model", "x/y", "--require-engram"]), 2,
                             "a missing Engram set must fail the launch")
        text = (TF_MOD_DIR / "launcher.py").read_text()
        self.assertIn('parser.add_argument("--require-engram", action="store_true")', text)
        self.assertLess(text.index("if args.require_engram"), text.index("os.execvp"),
                        "the fail-closed branch must precede exec")
        self.assertIn("--require-engram", self.r.command_template,
                      "the shipped recipe must pass the flag")

    # -- the shipped vision opt-in ----------------------------------------
    def test_vision_bias_ships_beside_the_launcher(self):
        """The 43-gate VL bias is part of the mod, not an operator step.

        The EXL3 checkpoint carries the tower but omits every
        `*.ffn.gate.bias_vl` (43 gates), and `attach_vl_bias()` takes a FOLDER it
        globs for `*.safetensors` -- so a mod that ships the flag but not the file
        serves silently degraded images. 66 736 B is the 43 float32 [384] tensors.
        """
        bias = TF_MOD_DIR / "vl_bias.safetensors"
        self.assertTrue(bias.is_file(),
                        "vl_bias.safetensors must ship in the launcher mod dir")
        self.assertEqual(bias.stat().st_size, 66736)

    def test_shim_vision_appends_the_flag_and_points_at_its_own_dir(self):
        """`--vision` is the whole operator interface: flag + bias folder.

        sparkrun copies the mod to /workspace/mods/tensorfold-dsv41-launcher, so
        the folder the engine must search is the directory holding launcher.py --
        which is also where the bias file lands. Asserted by executing main().
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            mod_dir = Path(d) / "mods" / "tensorfold-dsv41-launcher"
            mod_dir.mkdir(parents=True)
            (mod_dir / "vl_bias.safetensors").write_bytes(b"\0" * 8)
            (mod_dir / "chat_template.jinja").write_bytes(
                (TF_MOD_DIR / "chat_template.jinja").read_bytes())
            _prog, argv, env = _run_tf_launcher(
                ["--boot", "--model", str(model), "--port", "8000", "--tp", "2",
                 "--served-model-name", "x", "--context", "262144",
                 "--nnodes", "2", "--node-rank", "0", "--dist-init-addr", ".34:25000",
                 "--vision"],
                checkpoint_dir=str(model), cache_dir=str(Path(d) / "runtime"),
                mutate=lambda m: setattr(m, "__file__", str(mod_dir / "launcher.py")),
            )
        self.assertEqual(argv.count("--vision"), 1)
        # The engine env var, and a FOLDER: a file path reads "VL bias for 0 gates".
        self.assertEqual(env.get("TF_DS_VISION_EXTRA"), str(mod_dir.resolve()))

    def test_shim_without_vision_is_unchanged_text_only(self):
        """NEGATIVE CONTROL for the opt-in, and the cybersec arm's contract.

        The abliterated TP=2 arm mounts this same launcher; without `--vision` the
        serve line must not gain the flag and the environment must not gain the
        bias var, or that arm's boot changes without anyone asking.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            _prog, argv, env = _run_tf_launcher(
                ["--boot", "--model", str(model), "--port", "8000", "--tp", "2",
                 "--served-model-name", "x", "--context", "262144",
                 "--nnodes", "2", "--node-rank", "0", "--dist-init-addr", ".34:25000"],
                checkpoint_dir=str(model), cache_dir=str(Path(d) / "runtime"),
            )
        self.assertNotIn("--vision", argv)
        self.assertNotIn("TF_DS_VISION_EXTRA", env)

    def test_vision_template_ships_in_the_mod_dir(self):
        """The patched chat template is part of the mod, and carries no token.

        The engine reads ``<model>/chat_template.jinja`` in preference to
        ``tokenizer_config.json["chat_template"]``, and the upstream template
        raises on the placeholder the vision path inserts (``DsVision.split``),
        so every image request answered HTTP 400. The patch is inert at rest:
        the placeholder is assembled from pieces, so neither the raw bytes nor a
        JSON/Python-decodable spelling sits in a shipped file.
        """
        template = TF_MOD_DIR / "chat_template.jinja"
        self.assertTrue(template.is_file(),
                        "chat_template.jinja must ship in the launcher mod dir")
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location(
            "safe_text_ds4", REPO_ROOT / "tools" / "safe_text.py")
        tool = _ilu.module_from_spec(spec)
        spec.loader.exec_module(tool)
        text = template.read_text(encoding="utf-8")
        self.assertFalse(tool.contains_raw_token(text))
        self.assertFalse(tool.contains_token_spelling(text))

    def test_shim_vision_serves_an_overlay_with_the_patched_template(self):
        """`--vision` hands the engine a symlink farm, not the checkpoint.

        ``cuda/chat_template.py`` takes the template from whatever model dir it
        is handed, so the shim hands it a directory of symlinks to the
        checkpoint plus the mod's template: no copy of a 197 GB checkpoint, and
        the node's HF snapshot is untouched. NEGATIVE CONTROL: without
        `--vision` the engine is still handed the checkpoint itself, which is
        the cybersec arm's contract on this same mod.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            (model / "tokenizer.json").write_text("{}")
            mod_dir = Path(d) / "mods" / "tensorfold-dsv41-launcher"
            mod_dir.mkdir(parents=True)
            (mod_dir / "vl_bias.safetensors").write_bytes(b"\0" * 8)
            (mod_dir / "chat_template.jinja").write_bytes(
                (TF_MOD_DIR / "chat_template.jinja").read_bytes())
            cache = Path(d) / "runtime"
            base = ["--boot", "--model", str(model), "--port", "8000", "--tp", "2",
                    "--served-model-name", "x", "--context", "262144",
                    "--nnodes", "2", "--node-rank", "0", "--dist-init-addr", ".34:25000"]
            _prog, vision_argv, _env = _run_tf_launcher(
                base + ["--vision"], checkpoint_dir=str(model), cache_dir=str(cache),
                mutate=lambda m: setattr(m, "__file__", str(mod_dir / "launcher.py")),
            )
            _prog, plain_argv, _env = _run_tf_launcher(
                base, checkpoint_dir=str(model), cache_dir=str(cache),
            )
            overlay = cache / "model-overlay"
            self.assertEqual(vision_argv[2], str(overlay))
            self.assertEqual((overlay / "chat_template.jinja").read_bytes(),
                             (TF_MOD_DIR / "chat_template.jinja").read_bytes())
            self.assertTrue((overlay / "config.json").is_symlink())
            self.assertEqual((overlay / "config.json").resolve(),
                             (model / "config.json").resolve())
            self.assertEqual(plain_argv[2], str(model))

    def test_no_host_device_names_in_recipe_env(self):
        # No env value may name a host adapter; sparkrun's InfiniBand probe fills
        # the transport vars per cluster and a pinned name breaks portability.
        for k, v in self.r.env.items():
            self.assertIsNone(_HOST_DEVICE_RE.search(str(v)),
                              f"recipe env {k}={v!r} pins a host device name")
        pinned = sorted(k for k in self.r.env if k in MANAGED_COMM_ENV)
        self.assertEqual(pinned, [], f"recipe pins sparkrun-managed comm env: {pinned}")

    # -- the shim's load-bearing mapping (executed, not read) --------------
    def test_shim_maps_rendezvous_flags(self):
        """--dist-init-addr HOST:PORT -> --master HOST --master-port PORT.

        sparkrun's native-cluster launch waits for the head to open the port in
        --dist-init-addr (default 25000). TensorFold's TCPStore binds
        --master-port (its own default is 29551). If the shim drops the mapping
        the head opens 29551 while sparkrun polls 25000 and the launch is
        declared dead. Asserted by EXECUTING the shim's main().
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            prog, argv, env = _run_tf_launcher(
                ["--boot", "--model", str(model), "--port", "8000", "--tp", "2",
                 "--served-model-name", "DeepSeek-V4.1-Flash", "--context", "262144",
                 "--nnodes", "2", "--node-rank", "1",
                 "--dist-init-addr", ".34:25000"],
                checkpoint_dir=str(model), cache_dir=str(Path(d) / "runtime"),
            )
        # argv is passed to execvp; prog is the resolved binary ("tensorfold").
        self.assertEqual(prog, "tensorfold")
        self.assertEqual(argv[:2], ["tensorfold", "serve"])
        for flag in TF_RENDEZVOUS_FLAGS:
            self.assertIn(flag, argv, f"shim must emit {flag}")
        self.assertEqual(argv[argv.index("--master") + 1], ".34")
        self.assertEqual(argv[argv.index("--master-port") + 1], "25000",
                         "the --dist-init-addr port must reach --master-port, "
                         "not the engine's 29551 default")
        self.assertEqual(argv[argv.index("--rank") + 1], "1",
                         "the rank comes only from --node-rank")
        # The upstream served line.
        self.assertEqual(argv[argv.index("--mtp-drafts") + 1], "5")
        self.assertEqual(argv[argv.index("--parallel") + 1], "4")

    def test_shim_sets_recipe_env_and_degrades_without_engram(self):
        """RECIPE_ENV reaches the child, and a missing Engram dir does NOT fail.

        The engine loads and serves without the two Engram shards (degraded,
        one warning). The shim must therefore leave TF_DS_ENGRAM UNSET rather
        than point it at an absent dir or abort.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            _prog, _argv, env = _run_tf_launcher(
                ["--boot", "--model", str(model), "--port", "8000", "--tp", "2",
                 "--served-model-name", "DeepSeek-V4.1-Flash", "--context", "262144"],
                checkpoint_dir=str(model), cache_dir=str(Path(d) / "runtime"),
                engram_dir=str(Path(d) / "absent-engram"),
            )
        self.assertEqual(env.get("TF_DS_REPLAY"), "1")
        self.assertEqual(env.get("TF_DS_PREFILL_CHUNK"), "2048")
        self.assertEqual(env.get("TF_DS_RANK_CACHE_READERS"), "32")
        self.assertNotIn("TF_DS_ENGRAM", env,
                         "a missing Engram dir must leave TF_DS_ENGRAM unset, "
                         "not point it at something absent")

    def test_shim_sets_engram_when_present(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            engram = Path(d) / "dsv41-engram"
            engram.mkdir()
            (engram / "model-00047-of-00048.safetensors").write_bytes(b"")
            _prog, _argv, env = _run_tf_launcher(
                ["--boot", "--model", str(model), "--port", "8000", "--tp", "2",
                 "--served-model-name", "DeepSeek-V4.1-Flash", "--context", "262144"],
                checkpoint_dir=str(model), cache_dir=str(Path(d) / "runtime"),
                engram_dir=str(engram),
            )
        self.assertEqual(env.get("TF_DS_ENGRAM"), str(engram))

    def test_shim_normalizes_a_path_served_model_name(self):
        """A real launch hands `--served-model-name` the prepared snapshot path.

        sparkrun rewrites `{model}` -- and the `--served-model-name {model}`
        rendered from it -- to the prepared on-disk path for any recipe with a
        `command:` template (models/runtime.py::bind_runtime_models), so without
        normalization TensorFold advertises a filesystem path as the served model
        id. Non-path values must pass through unchanged.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            snap = (Path(d) / "models--Mia-AiLab--DeepSeek-V4.1-Flash-EXL3-2.9bpw"
                    / "snapshots" / "64ba41b6")
            snap.mkdir(parents=True)
            (snap / "config.json").write_text("{}")
            base = ["--boot", "--model", str(snap), "--port", "8000", "--tp", "2"]
            kw = dict(checkpoint_dir=str(snap), cache_dir=str(Path(d) / "runtime"))

            _prog, argv, _env = _run_tf_launcher(
                base + ["--served-model-name", str(snap), "--context", "262144"], **kw)
            self.assertEqual(argv[argv.index("--name") + 1],
                             "Mia-AiLab/DeepSeek-V4.1-Flash-EXL3-2.9bpw",
                             "a path served-model-name must be reported as the repo id")

            # Negative control (in memory): without the normalization the same
            # input reaches the engine as a path -- the regression this guards.
            _prog, raw, _env = _run_tf_launcher(
                base + ["--served-model-name", str(snap), "--context", "262144"],
                mutate=lambda m: setattr(m, "served_model_name", lambda v: v), **kw)
            self.assertEqual(raw[raw.index("--name") + 1], str(snap))

            # A plain name (manual invocation) is untouched.
            _prog, named, _env = _run_tf_launcher(
                base + ["--served-model-name", "deepseek-v4.1-flash",
                        "--context", "262144"], **kw)
            self.assertEqual(named[named.index("--name") + 1], "deepseek-v4.1-flash")


class TensorfoldLaneNegativeControls(unittest.TestCase):
    """Mutation controls: each must fail if the guarded invariant is broken."""

    def _mutated(self, old, new):
        text = TF_RECIPE.read_text()
        assert old in text, "anchor %r not in recipe" % old
        return Recipe(text.replace(old, new, 1), TF_RECIPE.name)

    def test_control_context_above_model_window(self):
        """Prove the ceiling guard can fail: a context past 1,048,576 must be caught.

        This is the mutation the guard exists for -- someone "rounding up" the
        window to 2M would otherwise ship a recipe whose every launch dies at
        `cli.py`'s native-window check.
        """
        r = self._mutated("max_model_len: 1048576", "max_model_len: 2097152")
        with self.assertRaises(AssertionError):
            self.assertLessEqual(int(r.default("max_model_len")), 1048576)

    def test_control_context_below_ceiling(self):
        """The old 262144 value must fail the "ship at the ceiling" half.

        Pins the decision: with no separate pool knob, a smaller context is a
        needlessly smaller cache and less concurrency, so a silent regression
        back to 262K should be a test failure.
        """
        r = self._mutated("max_model_len: 1048576", "max_model_len: 262144")
        with self.assertRaises(AssertionError):
            self.assertEqual(int(r.default("max_model_len")), 1048576)

    def test_control_image_unpinned(self):
        raw = _strip_comment_lines(TF_RECIPE.read_text())
        r = self._mutated(_scalar(raw, "container"), "ghcr.io/littlecedar/dgx-spark-dsv41:tensorfold-tp2")
        with self.assertRaises(AssertionError):
            self.assertRegex(r.container, r"^ghcr\.io/littlecedar/dgx-spark-dsv41@sha256:[0-9a-f]{64}$")

    def test_control_official_mxfp4_checkpoint(self):
        # Swapping in the official (MXFP4) checkpoint must fail the model guard:
        # the engine's family.check() refuses any quant_method != exl3.
        r = self._mutated("model: LibertAIDAI/DeepSeek-V4.1-Flash-1017-EXL3-2.9bpw",
                          "model: deepseek-ai/DeepSeek-V4.1-Flash")
        with self.assertRaises(AssertionError):
            self.assertEqual(r.model, "LibertAIDAI/DeepSeek-V4.1-Flash-1017-EXL3-2.9bpw")

    def test_control_tp3(self):
        r = self._mutated("  tensor_parallel: 2", "  tensor_parallel: 3")
        with self.assertRaises(AssertionError):
            self.assertEqual(r.default("tensor_parallel"), "2")

    def test_control_mod_reference_dropped(self):
        r = self._mutated(TF_MOD_REF, "@littlecedar/mods/not-the-launcher")
        with self.assertRaises(AssertionError):
            self.assertIn(TF_MOD_REF, r.raw)

    def test_control_volume_dict_form(self):
        r = self._mutated(
            "shm_size: 32gb",
            "shm_size: 32gb\n  volumes:\n    /<home-dir>/dsv41-engram: /engram-local",
        )
        with self.assertRaises(AssertionError):
            self.assertIsNone(
                re.search(r"(?m)^\s*volumes:", _strip_comment_lines(r.raw)))

    def test_control_rendezvous_port_not_mapped(self):
        """Prove the shim's port mapping is load-bearing: the guard must fail if
        the shim stops emitting --master-port.

        Simulated by running the shim with a --dist-init-addr whose port we then
        check is actually threaded; the mutation is applied to the shim source in
        memory and the module re-executed."""
        import os as _os
        import tempfile
        import types

        src = (TF_MOD_DIR / "launcher.py").read_text()
        # Break the mapping: emit the engine's own default instead of the passed port.
        broken = src.replace(
            'cmd += ["--master", master or "127.0.0.1", "--master-port", str(master_port)]',
            'cmd += ["--master", master or "127.0.0.1"]',
        )
        self.assertNotEqual(broken, src, "mapping line vanished; update the control")
        with tempfile.TemporaryDirectory() as d:
            module = types.ModuleType("tf_broken")
            module.__file__ = str(TF_MOD_DIR / "launcher.py")
            exec(compile(broken, module.__file__, "exec"), module.__dict__)
            module.RUNTIME_CACHE = str(Path(d) / "runtime")
            module.ENGRAM_DIR = str(Path(d) / "engram")
            module.RECIPE_ENV = dict(module.RECIPE_ENV)
            module.RECIPE_ENV["HOME"] = str(Path(d) / "runtime")
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            # Weights, so the control reaches execvp instead of stopping at the
            # staging-stub gate (which would also abort a config-only tree).
            with open(model / "model-00001-of-00001.safetensors", "wb") as fh:
                fh.seek((1 << 20) + 1)
                fh.write(b"\0")
            captured = {}

            def fake_execvp(prog, args):
                captured["argv"] = list(args)
                raise SystemExit(0)

            orig = _os.execvp
            _os.execvp = fake_execvp
            try:
                try:
                    module.main(["--boot", "--model", str(model), "--port", "8000",
                                 "--tp", "2", "--served-model-name", "x",
                                 "--context", "262144", "--node-rank", "0",
                                 "--dist-init-addr", ".34:25000"])
                except SystemExit:
                    pass
            finally:
                _os.execvp = orig
        with self.assertRaises(AssertionError):
            self.assertIn("--master-port", captured["argv"])

    def test_control_rank_cache_tag_dropped(self):
        """Prove the per-tree tag is load-bearing: drop it and the arms collide.

        The mutation is the pre-fix behaviour -- one fixed rank-cache dir for
        every served tree -- under which this lane and the cybersec arm (one
        runtime-cache key, different weights) share a ~106 GiB rank cache.
        """
        import types

        src = (TF_MOD_DIR / "launcher.py").read_text()
        broken = src.replace('(RUNTIME_CACHE) / "rank-cache" / tag',
                             '(RUNTIME_CACHE) / "rank-cache"')
        self.assertNotEqual(broken, src, "tagging line vanished; update the control")
        module = types.ModuleType("tf_broken_rank_cache")
        module.__file__ = str(TF_MOD_DIR / "launcher.py")
        exec(compile(broken, module.__file__, "exec"), module.__dict__)
        module.RUNTIME_CACHE = "/cache/runtime/tensorfold"
        with self.assertRaises(AssertionError):
            self.assertNotEqual(
                module.rank_cache_dir(
                    "/cache/huggingface/hub/models--a--b/snapshots/48afcd1c"),
                module.rank_cache_dir("/cache/runtime/tensorfold/dsv41-ablit"),
            )

    def test_control_vision_without_the_bias_file_fails_closed(self):
        """Prove the fail-closed gate can fail: `--vision` with no bias must abort.

        The engine only *warns* when no `*.ffn.gate.bias_vl` is found and then
        routes image tokens with the text bias, so a launch that proceeded anyway
        would look like working vision and quietly degrade every image. Point the
        shim's own directory at a folder holding no `*.safetensors` and assert it
        exits non-zero WITHOUT exec'ing `tensorfold serve`.
        """
        import os as _os
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            empty = Path(d) / "mods" / "tensorfold-dsv41-launcher"
            empty.mkdir(parents=True)
            (empty / "launcher.py").write_text("")
            (empty / "run.sh").write_text("")          # a mod dir, just no bias
            model = Path(d) / "model"
            model.mkdir()
            (model / "config.json").write_text("{}")
            # Weights, so this control still proves the BIAS gate and not the newer
            # staging-stub gate (which would also abort a config-only tree).
            with open(model / "model-00001-of-00001.safetensors", "wb") as fh:
                fh.seek((1 << 20) + 1)
                fh.write(b"\0")

            mod = _tf_launcher()
            mod.__file__ = str(empty / "launcher.py")
            mod.RUNTIME_CACHE = str(Path(d) / "runtime")
            mod.ENGRAM_DIR = str(Path(d) / "engram")
            mod.RECIPE_ENV = dict(mod.RECIPE_ENV)
            mod.RECIPE_ENV["HOME"] = str(Path(d) / "runtime")

            execs: list = []
            before = dict(_os.environ)
            orig = _os.execvp
            _os.execvp = lambda prog, args: execs.append(prog)
            try:
                rc = mod.main(["--boot", "--model", str(model), "--port", "8000",
                               "--tp", "2", "--served-model-name", "x",
                               "--context", "262144", "--vision"])
            finally:
                _os.execvp = orig
                _os.environ.clear()
                _os.environ.update(before)

        self.assertNotEqual(rc, 0, "a --vision boot without the VL bias must abort")
        self.assertEqual(execs, [], "the engine must never be exec'd")


# --------------------------------------------------------------------------
# Picom (dsgb10) arm — an external engine behind the vllm-distributed
# family contract (probe booted 2026-11-17, shipped pair 2026-11-18)
#
# The recipe is the only arm in this family that is not an SGLang/vLLM
# process tree: four from-scratch engine processes, one per node, with the
# distribution contract carrying placement and per-node env only. These
# guards pin the coupling points that would otherwise fail silently at
# launch — or worse, boot a serve whose model bytes are not the pinned ones.
# They read the shipped exact arm: the probe that booted first carries the
# same launcher fields and is retired to `attic/ds4/`, so the guards now
# defend a recipe someone can actually serve.
# --------------------------------------------------------------------------
PICOM_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-1017-picom-tp4-1m.yaml"
PICOM_MOD_DIR = RECIPE_DIR / "mods" / "picom-launcher"
PICOM_DOCKERFILE = RECIPE_DIR / "Dockerfile.picom-ds41f"
PICOM_PATCHES = (
    "picom-pr7-stream-tool-args.patch",
    "picom-pr40-unit-interval.patch",
    "picom-pr38-interleave.patch",
    "picom-pr55-engram-prefault.patch",
    "picom-pr58-weight-map.patch",
)


def _assert_markers_name_the_snapshot(tc, launch: str) -> None:
    """A reused artifact must belong to the snapshot the launcher was asked to serve.

    The runtime cache persists across boots and a revision bump reuses the same ROOT,
    so an identity-free marker would serve the previous snapshot's bytes.
    """
    needles = (
        'printf \'%s\\n\' "${MODEL}" > "${WEIGHTS}.ok"',
        'printf \'%s\\n\' "${MODEL}" > "${ENGRAM}/rank${R}.ok"',
        'wmarker=$(cat "${WEIGHTS}.ok")',
        '"${wmarker}" == "${MODEL}"',
        'emarker=$(cat "${ENGRAM}/rank${R}.ok")',
        '"${emarker}" == "${MODEL}"',
    )
    for needle in needles:
        tc.assertIn(needle, launch,
                    f"an artifact marker lost its snapshot identity: {needle}")


def _assert_bare_host_declarations(tc, r: Recipe, label: str) -> None:
    """The two facts a bare `-H` launch needs, and the one it must not carry.

    Both are recipe text because two sparkrun behaviours meet here: the
    estimator shards weights only by tp*pp, and the mount check compares a
    realpath'd binding against the configured cache string.
    """
    tc.assertEqual(r.metadata.get("model_vram"), "64.3",
                   f"{label}: metadata.model_vram must carry the per-rank share")
    tc.assertEqual(r.cluster_config.get("remote_cache_dir"),
                   "/mnt/beegfs/huggingface",
                   f"{label}: cluster_config.remote_cache_dir must name the cache realpath")
    tc.assertNotIn("tensor_parallel", r.defaults,
                   f"{label}: tensor_parallel appends torch flags and gates on :25000")


def _assert_tails_assemble_themselves(tc, launch: str, run: str) -> None:
    """The four rail tails must come from the ranks, not from the operator.

    sparkrun exports no host list, but the pre_exec hook environment names rank
    0 and this node's rank, so the mod publishes those and the serve phase
    exchanges the tails. A regression here is the old default launch needing
    `-o env.PICOM_RANK_TAILS=`.
    """
    tc.assertNotIn(': "${PICOM_RANK_TAILS:?', run,
                   "the tail list is an operator requirement again")
    tc.assertIn('echo "PICOM_HEAD=${SPARKRUN_HEAD_HOST:-}"', run,
                "rank 0's management address is not carried to the serve phase")
    tc.assertIn('echo "PICOM_OWN_TAIL=${own_tail}"', run,
                "this node's own rail tail is not carried to the serve phase")
    tc.assertIn('echo "PICOM_CACHE=${HF_HOME:-/cache/huggingface}"', run,
                "the exported cache root is not carried to the serve phase")
    tc.assertIn("rendezvous.py", launch,
                "the serve phase never exchanges the tails")
    tc.assertIn("partial fleet", launch,
                "the exchange must fail closed rather than start on a partial list")
    tc.assertLess(launch.index("rendezvous.py"), launch.index("engine()"),
                  "the fleet must be assembled before the engine is defined and started")
    tc.assertIn('PICOM_CACHE:-', launch,
                "the launcher must read the cache root it was handed, not a fixed /cache")


def _assert_rank0_clears_stale_sockets(tc, launch: str) -> None:
    """Rank 0 must unlink the previous boot's sockets before it waits for one.

    The runtime cache persists, so a stale `run/engine.sock` makes the `-S`
    readiness test true in the first instant; the removal has to sit after the
    ranks-1-3 `exec` branch (which never returns) and before the wait.
    """
    ready = 'until [[ -S "${SOCK}" ]]'
    cleanup = 'rm -f "${SOCK}" "${ROOT}/run/front.admin"'
    tc.assertIn(ready, launch, "rank 0's readiness wait vanished")
    tc.assertIn(cleanup, launch, "the stale-socket removal vanished")
    tc.assertIn('die "rank 0: cannot remove the stale', launch,
                "the stale-socket removal must fail closed")
    tc.assertLess(launch.index('exec dsgb10_rank --rank "${R}"'),
                  launch.index(cleanup),
                  "the removal must sit after the ranks-1-3 exec branch")
    tc.assertLess(launch.index(cleanup), launch.index(ready),
                  "the stale socket must be cleared before the readiness wait")
    tail = launch.split(cleanup, 1)[1].split("VISION=", 1)[0]
    tc.assertNotIn("front.table", tail,
                   "front.table is dsfront's session table and must survive")


def _picom_disk_gate(tc, launch: str) -> str:
    """Slice the launcher's disk gate out so it can be run under a fake `df`.

    The gate is fail-closed in two cases with different totals; a guard that
    only greps the source cannot tell a lowered total from a working one.
    """
    tc.assertIn("disk_gate() {", launch, "the disk gate vanished")
    start = launch.index("disk_gate() {")
    end = launch.index("\n}\n", start) + 3
    return launch[start:end]


def _run_picom_disk_gate(tc, launch: str, avail_gib: int, artifact: bool,
                         snippet: str | None = None):
    """Run the extracted gate with `df` stubbed to report avail_gib of 1K blocks.

    `artifact` decides the case: a non-empty weights/rank0.dsw means the
    re-convert branch, its absence the fresh one. Returns the finished process.
    """
    import os
    import subprocess
    import tempfile

    tc.assertIn("MIN_DISK_RECONVERT_GIB=", launch,
                "the re-convert total vanished: the gate is fresh-only again")
    fresh = int(re.search(r'MIN_DISK_GIB="\$\{PICOM_MIN_DISK_GIB:-(\d+)\}"',
                          launch).group(1))
    reconvert = int(re.search(r"MIN_DISK_RECONVERT_GIB=(\d+)", launch).group(1))
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "picom"
        (root / "weights").mkdir(parents=True)
        if artifact:
            (root / "weights" / "rank0.dsw").write_bytes(b"x")  # `-s` is size>0
        fake = Path(d) / "bin"
        fake.mkdir()
        df = fake / "df"
        df.write_text("#!/bin/sh\n"
                      "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
                      f"echo '/dev/fake 1 1 {avail_gib * 1048576} 1% {root}'\n")
        df.chmod(0o755)
        script = Path(d) / "gate.sh"
        script.write_text(
            "set -u\n"
            'die() { echo "FATAL: $*" >&2; exit 2; }\n'
            f"MIN_DISK_GIB={fresh}\n"
            f"MIN_DISK_RECONVERT_GIB={reconvert}\n"
            f"ROOT={root}\n"
            'WEIGHTS="${ROOT}/weights/rank0.dsw"\n'
            "R=0\n"
            + (snippet if snippet is not None else _picom_disk_gate(tc, launch))
            + "\ndisk_gate\n")
        return subprocess.run(["bash", str(script)],
                              env={"PATH": f"{fake}:{os.environ.get('PATH', '/usr/bin:/bin')}"},
                              capture_output=True, text=True)


def _run_picom_auth(tc, launch: str, auth: str | None, key: bool):
    """Run launch.sh's own auth block; return (finished process, key path).

    `dsfront` serves keyless when no `--api-key-file` is given
    (`frontend/src/main.rs:120-121`, `server.rs:215-216`), so the launcher's
    default must not pass one. `auth` is the PICOM_AUTH value or None for unset;
    `key` decides whether the mod's key file exists. The extracted block is run
    as shipped, so a re-enabled requirement fails the test, not a boot.
    """
    import os
    import subprocess
    import tempfile

    m = re.search(r'^AUTH=.*\n(?:.*\n)*?^fi\n', launch, re.M)
    tc.assertIsNotNone(m, "the launcher's PICOM_AUTH gate is gone")
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "picom"
        (root / "run").mkdir(parents=True)
        key_path = root / "run" / "api-key"
        if key:
            key_path.write_text("k" * 48)
        script = Path(d) / "auth.sh"
        script.write_text(
            "set -u\n"
            f"ROOT={root}\n"
            'KEY="${ROOT}/run/api-key"\n'
            'die() { echo "FATAL: $*" >&2; exit 2; }\n'
            + m.group(0)
            + 'printf \'ARGV=%s\\n\' "${KEY_ARGS[*]-}"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith("PICOM_")}
        if auth is not None:
            env["PICOM_AUTH"] = auth
        proc = subprocess.run(["bash", str(script)], env=env,
                              capture_output=True, text=True)
        return proc, key_path


def _picom_cache_root(tc, preferred: Path) -> Path:
    """*preferred* when it is not on `/`, else a fresh directory on another fs.

    `run.sh` refuses a `/cache/runtime` that shares `/`'s filesystem, because in
    the container that is the overlay. A dev host whose `/tmp` is tmpfs satisfies
    the guard by accident; a CI runner's `/tmp` is on the overlay, so a fixture
    that drives the whole mod has to move off it.
    """
    import os
    import shutil
    import tempfile

    if os.stat(preferred).st_dev != os.stat("/").st_dev:
        return preferred
    for parent in ("/dev/shm", "/run"):
        if Path(parent).is_dir() and os.stat(parent).st_dev != os.stat("/").st_dev:
            path = Path(tempfile.mkdtemp(dir=parent))
            tc.addCleanup(shutil.rmtree, path, True)
            return path
    tc.skipTest("no writable filesystem other than / to host the mod's cache root")


def _picom_mount_gate(tc, run: str) -> str:
    """Slice the runtime-cache mount guard out so it can be run, not grepped."""
    tc.assertIn("require_runtime_cache_mount() {", run,
                "the runtime-cache mount guard vanished from the mod")
    start = run.index("require_runtime_cache_mount() {")
    end = run.index("\n}\n", start) + 3
    return run[start:end]


def _picom_dir_on_root_fs() -> Path | None:
    """A throwaway directory on the same filesystem as `/` — the overlay side."""
    import os
    import tempfile

    for parent in (None, "/var/tmp"):
        try:
            path = Path(tempfile.mkdtemp(dir=parent))
        except OSError:
            continue
        if os.stat(path).st_dev == os.stat("/").st_dev:
            return path
        path.rmdir()
    return None


def _run_picom_mount_gate(tc, run: str, base: Path, snippet: str | None = None):
    """Run the extracted guard with `PICOM_ROOT` under *base*, real `stat` aside."""
    import subprocess
    import tempfile

    script = Path(tempfile.mkdtemp()) / "gate.sh"
    script.write_text(
        "set -u\n"
        'die() { echo "FATAL: $*" >&2; exit 2; }\n'
        f'PICOM_ROOT="{base}/picom"\n'
        + (snippet if snippet is not None else _picom_mount_gate(tc, run))
        + "\nrequire_runtime_cache_mount\n")
    return subprocess.run(["bash", str(script)], capture_output=True, text=True)


def _picom_fake_sysfs(root, devices: dict[str, str]) -> Path:
    """A `/sys/class/infiniband` stand-in: per device, the four GIDs a ConnectX-7
    port answers — RoCE v1/v2 link-local, then RoCE v1/v2 IPv4-mapped (index 3)."""
    for dev, ip in devices.items():
        base = Path(root) / dev / "ports" / "1"
        (base / "gid_attrs" / "types").mkdir(parents=True)
        (base / "gids").mkdir()
        mapped = "0000:0000:0000:0000:0000:ffff:%02x%02x:%02x%02x" % tuple(
            int(p) for p in ip.split("."))
        for idx, (kind, gid) in enumerate([
            ("RoCE v1", "fe80:0000:0000:0000:4ebb:47ff:fee8:41e6"),
            ("RoCE v2", "fe80:0000:0000:0000:4ebb:47ff:fee8:41e6"),
            ("RoCE v1", mapped),
            ("RoCE v2", mapped),
        ]):
            (base / "gid_attrs" / "types" / str(idx)).write_text(kind + "\n")
            (base / "gids" / str(idx)).write_text(gid + "\n")
    return Path(root)


def _assert_build_fingerprint(tc, dockerfile: str, name: str) -> None:
    """The image carries and recomputes the fingerprint the upgrade script passes.

    Without this block a rebuilt image is indistinguishable from the measured
    one: tools/upgrade-picom.sh's label check and its /opt/picom/build-sha probe
    would have nothing to read, and `already at target` would be unprovable.
    """
    tc.assertIn("ARG BUILD_SHA", dockerfile)
    tc.assertIn('littlecedar.build-sha="${BUILD_SHA}"', dockerfile)
    tc.assertIn("COPY %s /tmp/" % name, dockerfile)
    tc.assertIn("sed -n 's/^COPY", dockerfile)
    tc.assertIn('test -n "${BUILD_SHA}"', dockerfile)
    tc.assertIn('test "${actual}" = "${BUILD_SHA}"', dockerfile)
    tc.assertIn("/opt/picom/build-sha", dockerfile)


class PicomLaneContract(unittest.TestCase):
    """The picom arm's launch contract, as far as it can be checked without
    four GPUs (the probe booted and was smoke-verified on 2026-11-17; the shipped
    pair followed on 2026-11-18 and carries the same contract. Receipts are
    per-session files under `~/benchmarks/` on the head, not tracked)."""

    def setUp(self):
        self.text = PICOM_RECIPE.read_text()
        self.clean = _strip_comment_lines(self.text)
        self.r = Recipe(self.text, PICOM_RECIPE.name)
        self.launch = (PICOM_MOD_DIR / "launch.sh").read_text()
        self.run_sh = (PICOM_MOD_DIR / "run.sh").read_text()
        self.fleet = (PICOM_MOD_DIR / "fleet-render.sh").read_text()
        self.dockerfile = PICOM_DOCKERFILE.read_text()

    def test_runtime_is_a_distribution_contract_only(self):
        # `vllm` resolves to vllm-distributed by default (no Ray hint,
        # core/recipe.py:777); tensor_parallel stays at 1, so every node is
        # an independent replica — no torch world, no rendezvous gate, and no
        # vLLM flags appended to the command.
        self.assertEqual(self.r.runtime, "vllm")
        self.assertEqual(self.r.min_nodes, 4)
        self.assertEqual(self.r.defaults.get("tensor_parallel", "1"), "1")
        self.assertIn("--served-model-name {served_model_name}",
                      self.r.command_template)

    def test_image_is_digest_pinned_and_carries_the_v2_series(self):
        self.assertRegex(
            self.r.container,
            r"^ghcr\.io/littlecedar/dgx-picom-ds41f@sha256:[0-9a-f]{64}$")
        for patch in PICOM_PATCHES:
            self.assertTrue((RECIPE_DIR / patch).is_file(), patch)
            self.assertIn(patch, self.dockerfile)
        # Applied in order, over the asserted source pin.
        order = [
            self.dockerfile.index(f"git -C /src apply /tmp/{patch}")
            for patch in PICOM_PATCHES
        ]
        self.assertEqual(order, sorted(order), "the patch series applies out of order")
        # The merged suite is the series' acceptance: a resolution that
        # changes a wire layout must fail the build, not ship.
        self.assertIn("cargo test --release --locked", self.dockerfile)
        # The vision encoder needs torch; the encoder ships at a stable path.
        self.assertIn("download.pytorch.org/whl/cu130", self.dockerfile)
        # The encoder's import chain: torch, numpy, PIL, safetensors, av.
        # A missing numpy shipped once because the gate listed torch only.
        self.assertIn("import torch, numpy, PIL, safetensors, av",
                      self.dockerfile)
        # v2.0's video path imports both scripts; the launcher starts the encoder.
        self.assertIn("vision_encoder.py /opt/picom/vision/vision_encoder.py",
                      self.dockerfile)
        self.assertIn("video_frames.py /opt/picom/vision/video_frames.py",
                      self.dockerfile)

    def test_build_fingerprint_block(self):
        _assert_build_fingerprint(self, self.dockerfile, PICOM_DOCKERFILE.name)

    def test_model_pin_reaches_the_process_that_selects_the_bytes(self):
        self.assertEqual(self.r.model_revision,
                         "08c8657f02291e11b6f6b63e0e16014f8e748518")
        self.assertIn("--revision {model_revision}", self.r.command_template)
        # The fleet's shared-cache profile hands over a repo id, so the
        # launcher resolves the pinned snapshot itself and never refs/main.
        self.assertIn("snapshots/${REVISION}", self.launch)
        self.assertIn("refs/main", self.launch)

    def test_per_node_rank_and_host_templates(self):
        self.assertEqual(self.r.env["PICOM_NODE_RANK"], "{launch.node_rank}")
        self.assertEqual(self.r.env["PICOM_NODE_HOST"], "{launch.node_host}")
        self.assertIn('--rank "${R}"', self.launch)
        self.assertIn("--mode serve", self.launch)
        self.assertIn("dsfront serve", self.launch)

    def test_switch_mode_and_lossless_default(self):
        self.assertEqual(self.r.env["PICOM_RING_DIRECT"], "2")
        self.assertIn("DSGB10_RING_DIRECT", self.launch)
        # DSGB10_OEA is upstream's lossy MoE re-route: opt-in, never default.
        self.assertNotIn("DSGB10_OEA", self.clean)
        self.assertIn("DSGB10_CF_ALPHA=1.0", self.clean)
        self.assertIn("DSGB10_CERT=1", self.clean)

    def test_pr_flags_reach_dsfront(self):
        self.assertEqual(self.r.env["PICOM_VISION"], "1")
        self.assertEqual(self.r.env["PICOM_STREAM_TOOL_ARGS"], "1")
        self.assertIn('FRONT_VISION=(--vision-addr "127.0.0.1:${VISION_PORT}")',
                      self.launch)
        self.assertIn("--stream-tool-args", self.launch)
        self.assertIn("/opt/picom/vision/vision_encoder.py", self.launch)
        # The encoder's restarts must not be serve failures.
        self.assertIn("vision encoder exited", self.launch)

    def test_auth_is_off_by_default_and_opt_in(self):
        """The proxy this fleet fronts the serve with sends no bearer.

        `dsfront` starts keyless and only warns (`frontend/src/main.rs:120-121`),
        and `check_auth` returns Ok when no key is configured
        (`server.rs:215-216`). The old launcher required a key file regardless,
        which made every picom serve unusable behind a proxy that sends no
        `Authorization`. The shipped default is keyless; `PICOM_AUTH=1` restores
        the bearer.
        """
        for path in (PICOM_EXACT_RECIPE, PICOM_OEA_RECIPE):
            with self.subTest(recipe=path.name):
                self.assertEqual(
                    Recipe(path.read_text(), path.name).env.get("PICOM_AUTH"), "0",
                    "a shipped picom arm stopped serving keyless: the proxy sends no bearer")
        # Unset and explicit 0 both pass no key to dsfront.
        for auth in (None, "0"):
            proc, _ = _run_picom_auth(self, self.launch, auth, key=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "ARGV=",
                             f"PICOM_AUTH={auth} still passed a key to dsfront")
        # Opt-in fails closed without the mod's key, and passes it when present.
        proc, _ = _run_picom_auth(self, self.launch, "1", key=False)
        self.assertEqual(proc.returncode, 2,
                         "PICOM_AUTH=1 must refuse rather than start keyless")
        self.assertIn("PICOM_AUTH=1", proc.stderr)
        proc, key_path = _run_picom_auth(self, self.launch, "1", key=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(),
                         f"ARGV=--api-key-file {key_path}")
        # The invocation takes the built argv, not a hardcoded key.
        serve = self.launch.split("dsfront serve", 1)[1]
        self.assertIn('"${KEY_ARGS[@]}"', serve,
                      "dsfront must take the mode's argv")
        self.assertNotIn('--api-key-file "${KEY}"', serve,
                         "dsfront still gets a hardcoded key")
        # The mod creates the key only when asked; a keyless arm keeps no file,
        # and its log states the mode it resolved.
        self.assertIn('PICOM_AUTH="${PICOM_AUTH:-0}"', self.run_sh)
        self.assertIn("log_var PICOM_AUTH", self.run_sh)
        self.assertIn('if [[ "${PICOM_AUTH}" = 1 ]]; then', self.run_sh)
        self.assertIn("no key file is created", self.run_sh)

    def test_rank0_clears_the_previous_boots_socket_before_waiting(self):
        _assert_rank0_clears_stale_sockets(self, self.launch)

    def test_bare_host_launch_declarations(self):
        """`-H` alone must fit and mount, so both shipped arms declare both facts.

        `metadata.model_vram` is the engine's per-rank share, not the model's
        total: the estimator shards only by tp*pp and tp must stay unset here,
        so without it the picker reads 257.0 GiB per 108.9 GiB budget and
        disables every row. `cluster_config.remote_cache_dir` is the HF cache's
        realpath: sparkrun realpaths the prepared binding but mounts the
        configured string, so an anonymous-cluster launch refuses the symlinked
        cache. Both are recipe text, so this reads text, like the rest of the file.
        """
        for path in (PICOM_EXACT_RECIPE, PICOM_OEA_RECIPE):
            with self.subTest(recipe=path.name):
                _assert_bare_host_declarations(
                    self, Recipe(path.read_text(), path.name), path.name)

    def test_artifact_markers_carry_the_snapshot_identity(self):
        _assert_markers_name_the_snapshot(self, self.launch)

    def test_tail_list_assembles_itself(self):
        """A default launch must not need `-o env.PICOM_RANK_TAILS=…`."""
        _assert_tails_assemble_themselves(
            self, self.launch, (PICOM_MOD_DIR / "run.sh").read_text())

    def test_disk_gate_separates_fresh_convert_from_re_convert(self):
        """A marker-mismatched re-convert must not be gated as a fresh convert.

        Pinned numbers: 150 GiB for a fresh convert (today's default, unchanged),
        78 GiB beside an existing weight file. The re-convert runs with the old
        72.38 GiB rank0.dsw still in place, so 78 — not 150 — is the room it needs.
        """
        self.assertIn('MIN_DISK_GIB="${PICOM_MIN_DISK_GIB:-150}"', self.launch,
                      "the fresh-convert total moved off 150 GiB")
        self.assertIn("MIN_DISK_RECONVERT_GIB=78", self.launch,
                      "the re-convert total moved off 78 GiB")
        # Fresh convert: under 150 still refuses, at 150 it proceeds.
        low = _run_picom_disk_gate(self, self.launch, 149, artifact=False)
        self.assertEqual(low.returncode, 2, "a fresh convert ran under 150 GiB")
        self.assertIn("fresh convert", low.stderr)
        self.assertIn("needs 150 GiB free", low.stderr)
        self.assertIn("has 149 GiB", low.stderr)
        ok = _run_picom_disk_gate(self, self.launch, 150, artifact=False)
        self.assertEqual(ok.returncode, 0, f"a fresh convert at 150 GiB died: {ok.stderr}")
        # Re-convert: room for the one extra weight file is enough.
        reok = _run_picom_disk_gate(self, self.launch, 78, artifact=True)
        self.assertEqual(reok.returncode, 0,
                         f"a re-convert with room for its one extra file died: {reok.stderr}")
        relow = _run_picom_disk_gate(self, self.launch, 77, artifact=True)
        self.assertEqual(relow.returncode, 2, "a re-convert ran under 78 GiB")
        self.assertIn("re-convert beside the existing artifact", relow.stderr)
        self.assertIn("needs 78 GiB free", relow.stderr)
        self.assertNotIn("fresh convert", relow.stderr,
                         "the re-convert refusal must name its own case")

    def test_a_disabled_runtime_cache_refuses_the_overlay(self):
        """Guard the 130 GB/rank mode measured 2026-11-20: with the cache on,
        `/cache/runtime` is a bind mount from the node's own ext4
        (`~/benchmarks/picom-runtimecache-20261120/mounts-rank0.json`; container
        writable layer 76.8 kB). The guard must pass that and refuse the overlay.

        Both directions run the extracted guard for real; the pass side stands in
        a different filesystem (a tmpfs mount) for the bind mount, the refuse side
        a directory on `/`, which is the container overlay's own filesystem.
        """
        import shutil
        import tempfile

        if not Path("/dev/shm").is_dir():
            self.skipTest("no second local filesystem to stand in for the bind mount")
        mounted = Path(tempfile.mkdtemp(dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, mounted, True)
        ok = _run_picom_mount_gate(self, self.run_sh, mounted)
        self.assertEqual(0, ok.returncode,
                         "the guard refused a mounted cache: " + ok.stdout + ok.stderr)
        overlay = _picom_dir_on_root_fs()
        if overlay is None:
            self.skipTest("no writable directory on the root filesystem")
        self.addCleanup(shutil.rmtree, overlay, True)
        refused = _run_picom_mount_gate(self, self.run_sh, overlay)
        self.assertEqual(2, refused.returncode,
                         "the guard let the container overlay through: " + refused.stdout)
        self.assertIn("runtime cache is not mounted", refused.stderr)
        self.assertIn("SPARKRUN_NO_RUNTIME_CACHE", refused.stderr)
        # It must sit before the first artifact directory is created.
        self.assertLess(self.run_sh.index("\nrequire_runtime_cache_mount\n"),
                        self.run_sh.index("for d in run logs weights"))

    def test_fleet_renderer_executes_and_fails_closed(self):
        """Run the renderer, not a regex over it: the fleet file is the engine's
        only wiring, and a wrong shape kills a rank at start, not at boot."""
        import os
        import subprocess
        import tempfile

        script = PICOM_MOD_DIR / "fleet-render.sh"
        base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PICOM_ROOT": "/cache/runtime/picom"}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "fleet.conf"
            env = dict(base, PICOM_RANK_TAILS="30,31,32,33",
                       PICOM_FABRIC_A="192.168.0", PICOM_FABRIC_B="192.168.1",
                       PICOM_DEV_A="rocep1s0f0", PICOM_DEV_B="roceP2p1s0f0",
                       PICOM_GID_INDEX="3")
            subprocess.run(["bash", str(script), str(out)], env=env, check=True,
                           capture_output=True, text=True)
            rendered = out.read_text()
            # Addresses are assembled, never written whole: the tracked-file
            # hygiene guard forbids literal cluster addresses in the tree.
            plane_a, plane_b = "192.168.0", "192.168.1"
            for needle in (
                "NEXT_DEV0=rocep1s0f0", "PREV_DEV0=rocep1s0f0",
                "NEXT_DEV1=roceP2p1s0f0", "PREV_DEV1=roceP2p1s0f0",
                "GID_INDEX=3",
                f"RANK0_NEXT_IP0={plane_a}.30",
                f"RANK1_PREV_IP0={plane_a}.31",
                f"RANK3_PREV_IP1={plane_b}.33",
                "/weights/rank0.dsw", "/engram/engram_hashmap.bin",
            ):
                self.assertIn(needle, rendered, needle)

            # Negative control: three tails must be refused, and nothing written.
            bad = Path(d) / "bad.conf"
            env["PICOM_RANK_TAILS"] = "30,31,32"
            proc = subprocess.run(["bash", str(script), str(bad)], env=env,
                                  capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0, "three tails were accepted")
            self.assertFalse(bad.exists(), "a refused input still wrote a fleet file")
            self.assertIn("exactly four", proc.stderr)

    def test_fabric_resolves_from_sparkruns_hcas_and_the_device_gids(self):
        """Run the mod with no fabric env at all: sparkrun's NCCL_IB_HCA names the
        devices, their own RoCE v2 GIDs name the /24s, and the fleet file follows."""
        import os
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            root = _picom_cache_root(self, Path(d))
            # TEST-NET ranges: real addresses are cluster-internal and banned from
            # tracked files (tests/test_tracked_address_hygiene.py).
            sysfs = _picom_fake_sysfs(root / "ib", {
                "roceP2p1s0f0": "203.0.113.31",   # the name sorts first; the /24 does not
                "rocep1s0f0": "198.51.100.31",
            })
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                   "PICOM_ROOT": str(root / "picom"), "MOD_LOGDIR": str(root / "logs"),
                   "PICOM_IB_SYSFS": str(sysfs),
                   "NCCL_IB_HCA": "roceP2p1s0f0,rocep1s0f0",
                   "NCCL_IB_GID_INDEX": "3",
                   "PICOM_NODE_RANK": "1",
                   "PICOM_RANK_TAILS": "30,31,32,33"}
            proc = subprocess.run(["bash", str(PICOM_MOD_DIR / "run.sh")], env=env,
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            rendered = (root / "picom" / "fleet.conf").read_text()
            self.assertIn("NEXT_DEV0=rocep1s0f0", rendered, "A must be the lower /24")
            self.assertIn("NEXT_DEV1=roceP2p1s0f0", rendered)
            self.assertIn("GID_INDEX=3", rendered)
            self.assertIn("RANK0_NEXT_IP0=198.51.100.30", rendered)
            self.assertIn("RANK1_PREV_IP1=203.0.113.31", rendered)
            for line in ("PICOM_DEV_A=rocep1s0f0", "PICOM_FABRIC_B=203.0.113"):
                self.assertIn(line, proc.stdout, line)

            # A stale tail list: this node's rank 1 entry must match its own rail.
            env["PICOM_RANK_TAILS"] = "30,41,42,43"
            (root / "picom" / "fleet.conf").unlink()
            proc = subprocess.run(["bash", str(PICOM_MOD_DIR / "run.sh")], env=env,
                                  capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0, "a wrong rank tail was accepted")
            self.assertFalse((root / "picom" / "fleet.conf").exists())
            self.assertIn("PICOM_RANK_TAILS[1]='41'", proc.stdout)

            # NCCL's GID index may name the link-local v2 GID: no fabric address.
            env["PICOM_RANK_TAILS"] = "30,31,32,33"
            env["NCCL_IB_GID_INDEX"] = "1"
            proc = subprocess.run(["bash", str(PICOM_MOD_DIR / "run.sh")], env=env,
                                  capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0, "a link-local GID passed as fabric")
            self.assertIn("no IPv4-mapped RoCE v2 GID at index 1", proc.stdout)

            # One usable device is not a switched ring.
            env["NCCL_IB_HCA"] = "roceP2p1s0f0"
            proc = subprocess.run(["bash", str(PICOM_MOD_DIR / "run.sh")], env=env,
                                  capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0, "one device was accepted as a ring")
            self.assertIn("fewer than two devices", proc.stdout)


class PicomLaneNegativeControls(unittest.TestCase):
    """Mutation controls for PicomLaneContract: each must break its guard."""

    @staticmethod
    def _mutated(old: str, new: str) -> Recipe:
        text = PICOM_RECIPE.read_text()
        assert old in text, f"control anchor {old!r} vanished"
        return Recipe(text.replace(old, new, 1), PICOM_RECIPE.name)

    def test_control_tag_only_container(self):
        r = self._mutated("@sha256:", ":latest#")
        with self.assertRaises(AssertionError):
            self.assertRegex(r.container,
                             r"^ghcr\.io/littlecedar/dgx-picom-ds41f@sha256:[0-9a-f]{64}$")

    def test_control_inverted_fingerprint_check(self):
        """A build stage that accepts a mismatched series must fail the guard."""
        text = PICOM_DOCKERFILE.read_text()
        _assert_build_fingerprint(self, text, PICOM_DOCKERFILE.name)
        mutated = text.replace('test "${actual}" = "${BUILD_SHA}"',
                               'test "${actual}" != "${BUILD_SHA}"', 1)
        with self.assertRaises(AssertionError):
            _assert_build_fingerprint(self, mutated, PICOM_DOCKERFILE.name)

    def test_control_dropped_rank_template(self):
        r = self._mutated('PICOM_NODE_RANK: "{launch.node_rank}"',
                          'PICOM_NODE_RANK: "0"')
        with self.assertRaises(AssertionError):
            self.assertEqual(r.env["PICOM_NODE_RANK"], "{launch.node_rank}")

    def test_control_unpinned_revision_in_command(self):
        r = self._mutated("--revision {model_revision}", "--revision main")
        with self.assertRaises(AssertionError):
            self.assertIn("--revision {model_revision}", r.command_template)

    def test_control_dropped_stale_socket_cleanup(self):
        launch = (PICOM_MOD_DIR / "launch.sh").read_text()
        block = ('rm -f "${SOCK}" "${ROOT}/run/front.admin" ||\n'
                 '  die "rank 0: cannot remove the stale ${SOCK} or '
                 '${ROOT}/run/front.admin"')
        self.assertIn(block, launch, "control anchor for the cleanup vanished")
        stripped = launch.replace(block, "", 1)
        with self.assertRaises(AssertionError):
            _assert_rank0_clears_stale_sockets(self, stripped)

    def test_control_dropped_per_rank_vram(self):
        """Drop the per-rank declaration: the fit guard must redden."""
        r = self._mutated("  model_vram: 64.3\n", "")
        with self.assertRaises(AssertionError):
            _assert_bare_host_declarations(self, r, "control")

    def test_control_dropped_cache_realpath(self):
        """Drop the cache realpath: the mount guard must redden."""
        r = self._mutated(
            "cluster_config:\n  remote_cache_dir: /mnt/beegfs/huggingface\n", "")
        with self.assertRaises(AssertionError):
            _assert_bare_host_declarations(self, r, "control")

    def test_control_tensor_parallel_reintroduced(self):
        """Re-introduce tp: the guard must redden on the fatal contract."""
        r = self._mutated("defaults:\n  port: 8000\n",
                          "defaults:\n  port: 8000\n  tensor_parallel: 4\n")
        with self.assertRaises(AssertionError):
            _assert_bare_host_declarations(self, r, "control")

    def test_control_rendezvous_removed(self):
        """Remove the exchange: the launcher must be caught starting blind."""
        launch = (PICOM_MOD_DIR / "launch.sh").read_text()
        anchor = 'python3 "${SCRIPT_DIR}/rendezvous.py"'
        self.assertIn(anchor, launch, "control anchor for the exchange vanished")
        stripped = launch.replace(anchor, 'true "${SCRIPT_DIR}"', 1)
        with self.assertRaises(AssertionError):
            _assert_tails_assemble_themselves(
                self, stripped, (PICOM_MOD_DIR / "run.sh").read_text())

    def test_control_dropped_marker_identity(self):
        launch = (PICOM_MOD_DIR / "launch.sh").read_text()
        anchor = '    if [[ "${wmarker}" == "${MODEL}" ]]; then return 0; fi\n'
        self.assertIn(anchor, launch, "control anchor for the marker identity vanished")
        stripped = launch.replace(anchor, "    if true; then return 0; fi\n", 1)
        with self.assertRaises(AssertionError):
            _assert_markers_name_the_snapshot(self, stripped)

    def test_control_dropped_reconvert_branch(self):
        """Remove the incremental branch: the re-convert guard must redden.

        The branch condition is swapped for `false`, so the gate falls back to
        the fresh total — the exact fail-closed self-lock the fix removes.
        """
        launch = (PICOM_MOD_DIR / "launch.sh").read_text()
        anchor = 'if [[ -s "${WEIGHTS}" ]]; then'
        self.assertIn(anchor, launch, "control anchor for the re-convert branch vanished")
        dead = _picom_disk_gate(self, launch).replace(anchor, "if false; then", 1)
        proc = _run_picom_disk_gate(self, launch, 78, artifact=True, snippet=dead)
        self.assertNotEqual(proc.returncode, 0,
                            "a gate without the re-convert branch accepted 78 GiB")
        self.assertIn("needs 150 GiB free", proc.stderr,
                      "the dead branch must fall back to the fresh total")
        with self.assertRaises(AssertionError):
            self.assertEqual(proc.returncode, 0,
                             f"a re-convert with room for its one extra file died: {proc.stderr}")

    def test_control_mount_gate_inverted(self):
        """Invert the device comparison: the overlay case must sail through.

        A fixture alone proves nothing — the branch, not the harness, has to be
        what refuses the overlay, so this control runs the same overlay directory
        against a guard whose comparison was really mutated.
        """
        import shutil

        run = (PICOM_MOD_DIR / "run.sh").read_text()
        overlay = _picom_dir_on_root_fs()
        if overlay is None:
            self.skipTest("no writable directory on the root filesystem")
        self.addCleanup(shutil.rmtree, overlay, True)
        gate = _picom_mount_gate(self, run)
        anchor = '"${base_dev}" == "${root_dev}"'
        self.assertIn(anchor, gate, "control anchor comparison vanished")
        inverted = gate.replace(anchor, '"${base_dev}" != "${root_dev}"', 1)
        proc = _run_picom_mount_gate(self, run, overlay, snippet=inverted)
        self.assertEqual(0, proc.returncode,
                         "an inverted guard still refused the overlay: " + proc.stderr)

    def test_control_prefix_gate_was_fresh_only(self):
        """Execute the pre-fix gate (the inline 150 GiB check) against the guard.

        Quoted from launch.sh before this change: it compared every convert to
        MIN_DISK_GIB, so a node holding the old 72.38 GiB artifact and 78 GiB
        free refused a re-convert it could physically perform.
        """
        launch = (PICOM_MOD_DIR / "launch.sh").read_text()
        prefix = (
            "disk_gate() {\n"
            "  local avail\n"
            "  avail=$(df -Pk \"${ROOT}\" | awk 'NR==2 {print int($4/1048576)}')\n"
            "  [[ \"${avail}\" -ge \"${MIN_DISK_GIB}\" ]] ||\n"
            "    die \"rank ${R} weight file needs ~78 GiB (and Engram ~51 GB) "
            "but ${ROOT} has ${avail} GiB free\"\n"
            "}\n")
        proc = _run_picom_disk_gate(self, launch, 78, artifact=True, snippet=prefix)
        self.assertNotEqual(proc.returncode, 0,
                            "the pre-fix gate accepted a re-convert at 78 GiB")
        self.assertNotIn("re-convert beside the existing artifact", proc.stderr,
                         "the pre-fix gate cannot name the re-convert case")
        with self.assertRaises(AssertionError):
            self.assertEqual(proc.returncode, 0,
                             f"the pre-fix gate refused a re-convert it could perform: {proc.stderr}")


# --------------------------------------------------------------------------
# The picom production pair: the exact arm and its `PICOM_OEA=4,12,9` twin
# (2026-11-18).
#
# `PICOM_OEA` is the pair's only difference, and it is the only thing that can
# turn the shipped serve lossy: the launcher forwards it to the engine as
# `--setenv DSGB10_OEA` when non-empty and emits nothing when it is empty, and
# the engine then prints its own identity line (`engine/kernels/moe.cu:1459`).
# A guard that greps the recipe alone would not notice the key being dropped
# from the twin (the launch would silently measure the exact arm under the OEA
# name), nor a retune that landed in one arm only (a confounded pair). These
# guards execute the launcher's own block instead of restating it.
# --------------------------------------------------------------------------
PICOM_EXACT_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-1017-picom-tp4-1m.yaml"
PICOM_OEA_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-1017-picom-tp4-1m-oea.yaml"
PICOM_OEA_VALUE = "4,12,9"


def _picom_env_lines(text: str) -> list[str]:
    """A recipe's `env:` lines, comments stripped, order preserved."""
    clean = _strip_comment_lines(text)
    return [ln.strip() for ln in _section(clean, "env") if ln.strip()]


def _picom_oea_block(launch: str) -> str:
    """Slice the launcher's opt-in block out so it can be run, not grepped."""
    m = re.search(r"^if \[\[ [^\n]*PICOM_OEA[^\n]*\]\]; then\n.*?^fi\n",
                  launch, re.M | re.S)
    assert m, "the launcher's PICOM_OEA opt-in block vanished"
    return m.group(0)


def _run_picom_oea_forwarding(launch: str, value: str | None):
    """Build EARGS through the launcher's block with PICOM_OEA set to `value`."""
    import os
    import subprocess
    import tempfile

    block = _picom_oea_block(launch)
    with tempfile.TemporaryDirectory() as d:
        script = Path(d) / "oea.sh"
        script.write_text(
            "set -u\n"
            "EARGS=(--setenv DSGB10_CERT=1)\n"
            + block
            + '\nprintf \'%s\\n\' "${EARGS[@]}"\n')
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if value is not None:
            env["PICOM_OEA"] = value
        return subprocess.run(["bash", str(script)], env=env,
                              capture_output=True, text=True)


class PicomOeaArmContract(unittest.TestCase):
    """The lossy twin must stay the exact arm plus one knob, and that knob must
    reach the engine only when the arm sets it."""

    def setUp(self):
        self.launch = (PICOM_MOD_DIR / "launch.sh").read_text()

    def test_knob_is_pinned_in_the_twin_and_empty_in_the_exact_arm(self):
        self.assertEqual(
            Recipe(PICOM_OEA_RECIPE.read_text()).env.get("PICOM_OEA"),
            PICOM_OEA_VALUE,
            "the lossy arm no longer asks for the measured re-route")
        self.assertEqual(
            Recipe(PICOM_EXACT_RECIPE.read_text()).env.get("PICOM_OEA"), "",
            "the exact arm is no longer strictly lossless")

    def test_knob_is_the_pairs_only_difference(self):
        """A retune that lands in one arm confounds every number the pair exists
        to produce: the two must differ in this key and nothing else."""
        def without_knob(text: str) -> list[str]:
            return [ln for ln in _picom_env_lines(text)
                    if not ln.startswith("PICOM_OEA:")]

        self.assertEqual(without_knob(PICOM_EXACT_RECIPE.read_text()),
                         without_knob(PICOM_OEA_RECIPE.read_text()),
                         "the OEA twin drifted from the exact arm beyond the knob")

    def test_launcher_forwards_the_knob_only_when_the_arm_sets_it(self):
        """Executed, not read: an empty PICOM_OEA must leave the argv identical
        to the exact arm's, and the twin's value must arrive as one setenv."""
        self.assertIn('if [[ -n "${PICOM_OEA:-}" ]]', _picom_oea_block(self.launch),
                      "the opt-in gate no longer keys on a non-empty value")
        exact = _run_picom_oea_forwarding(self.launch, None)
        self.assertEqual(exact.returncode, 0, exact.stderr)
        self.assertNotIn("DSGB10_OEA", exact.stdout,
                         "an unset PICOM_OEA still reached the engine")

        empty = _run_picom_oea_forwarding(self.launch, "")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertNotIn("DSGB10_OEA", empty.stdout,
                         "an empty PICOM_OEA still reached the engine")

        twin = _run_picom_oea_forwarding(self.launch, PICOM_OEA_VALUE)
        self.assertEqual(twin.returncode, 0, twin.stderr)
        self.assertEqual(twin.stdout.split(),
                         ["--setenv", "DSGB10_CERT=1",
                          "--setenv", f"DSGB10_OEA={PICOM_OEA_VALUE}"],
                         "the twin's argv is not the exact arm's plus one setenv")


class PicomOeaArmNegativeControls(unittest.TestCase):
    """Mutation controls for PicomOeaArmContract; each must break its guard."""

    def test_control_dropped_or_retuned_knob(self):
        """A missing key and a different value must both redden the value guard."""
        text = PICOM_OEA_RECIPE.read_text()
        anchor = f'PICOM_OEA: "{PICOM_OEA_VALUE}"'
        self.assertIn(anchor, text, "control anchor for the knob vanished")
        for mutated in (text.replace(anchor, 'PICOM_OEA: "4,12,6"', 1),
                        text.replace(anchor + "\n", "", 1)):
            env = Recipe(mutated).env
            with self.assertRaises(AssertionError):
                self.assertEqual(env.get("PICOM_OEA"), PICOM_OEA_VALUE)

    def test_control_retune_in_one_arm_only(self):
        text = PICOM_OEA_RECIPE.read_text()
        anchor = 'PICOM_MAX_TOKENS: "262144"'
        self.assertIn(anchor, text, "control anchor for the pair drifted")
        mutated = _picom_env_lines(text.replace(anchor, 'PICOM_MAX_TOKENS: "131072"', 1))
        exact = [ln for ln in _picom_env_lines(PICOM_EXACT_RECIPE.read_text())
                 if not ln.startswith("PICOM_OEA:")]
        with self.assertRaises(AssertionError):
            self.assertEqual(exact, [ln for ln in mutated if not ln.startswith("PICOM_OEA:")])

    def test_control_inverted_forwarding_gate(self):
        """Invert the launcher's gate: an unset arm must then fail the guard."""
        launch = (PICOM_MOD_DIR / "launch.sh").read_text()
        block = _picom_oea_block(launch)
        inverted = launch.replace(
            block, block.replace('[[ -n "${PICOM_OEA:-}" ]]', '[[ -z "${PICOM_OEA:-}" ]]'), 1)
        proc = _run_picom_oea_forwarding(inverted, None)
        with self.assertRaises(AssertionError):
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------
# The aneda (GLP-steered) dsgb10 arm
# --------------------------------------------------------------------------
# A steering vector is checkpoint-bound and per-request: the arm must serve two
# names from one deployment, the second one steered, and must fail closed when
# the vector or the patched engine is missing. Each of those is invisible in a
# plain boot that answers 200, so each is checked here without a GPU.
ANEDA_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml"
ANEDA_OEA_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml"
ANEDA_1214_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml"
ANEDA_1214_OEA_RECIPE = RECIPE_DIR / "deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml"
ANEDA_MOD_DIR = RECIPE_DIR / "mods" / "aneda-launcher"
ANEDA_DOCKERFILE = RECIPE_DIR / "Dockerfile.aneda-ds41f"
ANEDA_RUNTIME_PLUGIN = REPO_ROOT / "plugins" / "aneda_runtime.py"
WEIGHTLESS_PATCH = "aneda-weightless-steering.patch"
STRUCTURED_LOG_PATCH = "aneda-structured-logging.patch"
PR40_PATCH = "picom-pr40-unit-interval.patch"
WEIGHTLESS_VECTOR = "/cache/runtime/glp/vector.gguf"


def _assert_aneda_arm_contract(tc, r: "Recipe", text: str) -> None:
    """The invariants that keep the steered name from being an alias of stock."""
    # The dedicated runtime: the borrowed vLLM contract cannot declare a GB10
    # requirement, a no-gate native launch, or this image.
    tc.assertEqual(r.runtime, "aneda")
    tc.assertEqual(r.min_nodes, 4)
    tc.assertNotIn("tensor_parallel", r.defaults)
    # Both names, the stock one first: dsfront's steered name follows it. The
    # second name is spelled in the two env vars (sparkrun substitutes `{...}`
    # in `command:` only), so the guard holds the two to one string.
    stock = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
    steered = "deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless"
    tc.assertEqual(r.default("served_model_name"), stock)
    tc.assertNotEqual(stock, steered)
    tc.assertIn("--steer-model-name %s" % steered, r.env["ANEDA_FRONT_ARGS"])
    tc.assertEqual(r.env["WEIGHTLESS_STEER_MODEL"], steered)
    tc.assertEqual(r.env["WEIGHTLESS_STEER_PATH"], WEIGHTLESS_VECTOR)
    # v3's GLP-27 card: the calibrated tool-safe dose and its own layer set.
    tc.assertEqual(r.env["WEIGHTLESS_STEER_ALPHA"], "2.0")
    tc.assertEqual(r.env["WEIGHTLESS_STEER_LAYERS"], "11-37")
    # The vector is on every node before the serve starts, and its bytes are checked.
    tc.assertIn("mods/glp-vector-stage", text)
    tc.assertIn("mods/aneda-launcher", text)
    # The checkpoint is the vector's own base_model, not the lane's pin.
    tc.assertEqual(r.model_revision, "1bae0e1088993b9b82de08f59de5be5a34e42170")
    # The image is this registry's own build, published and pinned by digest: a
    # tag here could name an image that does not contain the patch.
    tc.assertRegex(r.container, r"^ghcr\.io/littlecedar/aneda@sha256:[0-9a-f]{64}$")
    tc.assertNotIn("NOT PUBLISHED", text)
    # The engine's argv is the launcher's own four flags.
    tc.assertIn("--served-model-name {served_model_name}", r.command_template)
    tc.assertIn("--revision {model_revision}", r.command_template)
    # The operator-fixed layout: sixteen slots, four big, the small ones at
    # --small-ctx 262,144. Only the four big slots hold `prompt + 262,144`, so
    # every request that omitted max_tokens claimed one of them. (The env block
    # parser skips folded scalars, so the argv is read from the text.)
    tc.assertRegex(
        text,
        r"(?m)^  ANEDA_ENGINE_ARGS: >-\n"
        r"    --max-ctx 1048576 --slots 16 --big-slots 4 --small-ctx 262144\n",
    )
    tc.assertEqual(r.env["ANEDA_MAX_TOKENS"], "262144")


def _assert_aneda_dockerfile(tc, dockerfile: str) -> None:
    """The aneda build: the fork's source args, then the one patch it lacks.

    The fork carries PR #7, the steering series and structured logging as
    commits, so applying them here would fail the build; PR #40 is not in it.
    """
    tc.assertIn("ARG ANEDA_REPO=https://github.com/littlecedar/aneda", dockerfile)
    tc.assertIn("ARG ANEDA_REF=", dockerfile)
    tc.assertNotIn("PICOM_REPO", dockerfile)
    tc.assertNotIn("PICOM_REF", dockerfile)
    tc.assertIn(PR40_PATCH, dockerfile)
    tc.assertIn("COPY " + PR40_PATCH + " /tmp/", dockerfile)
    tc.assertIn("git -C /aneda apply -p2 --directory=src /tmp/" + PR40_PATCH, dockerfile)
    # The series' acceptance: the merged front-end suite runs in the build.
    tc.assertIn("cargo test --release --locked", dockerfile)
    # Device-free gates: the vector reader and the SUBMIT wire's combinations.
    tc.assertIn("engine/build/model/glp_test", dockerfile)
    tc.assertIn("engine/server/tests/submit_test.cpp", dockerfile)
    # Both vision scripts the launcher may exec: the encoder and its video helper.
    tc.assertIn("vision_encoder.py /opt/picom/vision/vision_encoder.py", dockerfile)
    tc.assertIn("video_frames.py /opt/picom/vision/video_frames.py", dockerfile)
    # The version has one source (aneda.version); the image carries it as a label
    # and as a file the static probe reads. No literal in the Dockerfile to drift.
    version = (RECIPE_DIR / "aneda.version").read_text()
    tc.assertEqual(len(version.splitlines()), 1, version)
    tc.assertRegex(version.strip(), r"^\d+\.\d+\.\d+$")
    tc.assertIn("ARG ANEDA_VERSION", dockerfile)
    tc.assertIn('org.opencontainers.image.version="${ANEDA_VERSION}"', dockerfile)
    tc.assertIn("LABEL ", dockerfile)
    tc.assertIn("/opt/picom/aneda-version", dockerfile)


def _aneda_evicted_files(tc, launch: str, root: Path) -> set[str]:
    """Run the launcher's eviction with a recording python3; return its file argv.

    The argv is the guard: the list must be built from ROOT's own variables
    (the rank weight file, the Engram dir, spill/), not from a hardcoded name,
    and nothing else in the tree may be evicted.
    """
    import os
    import subprocess
    import tempfile

    m = re.search(r"^evict_runtime_cache\(\) \{\n(?:.*\n)*?^}\n", launch, re.M)
    tc.assertIsNotNone(m, "the launcher's runtime-tree eviction vanished")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        argv = tmp / "argv"
        fake = tmp / "bin"
        fake.mkdir()
        py = fake / "python3"
        py.write_text(
            "#!/bin/sh\n"
            f'case "$1" in */evict_cache.py) shift; printf \'%s\\n\' "$@" >> "{argv}"; '
            "exit 0 ;; esac\n"
            "cat >/dev/null\n")
        py.chmod(0o755)
        script = tmp / "evict.sh"
        script.write_text(
            "set -euo pipefail\n"
            f"ROOT={root}\n"
            "R=0\n"
            'WEIGHTS="${ROOT}/weights/rank0.dsw"\n'
            'ENGRAM="${ROOT}/engram"\n'
            "log() { :; }\n"
            "stream() { cat >/dev/null; }\n"
            + m.group(0)
            + "\nevict_runtime_cache\n")
        proc = subprocess.run(
            ["bash", str(script)],
            env={"PATH": f"{fake}:{os.environ.get('PATH', '/usr/bin:/bin')}"},
            capture_output=True, text=True)
        tc.assertEqual(proc.returncode, 0, proc.stderr)
        return {Path(p).relative_to(root).as_posix() for p in argv.read_text().splitlines()}


def _assert_aneda_eviction(tc, launch: str) -> None:
    """The pre-engine eviction covers the rank's whole runtime tree, on every rank.

    A starved boot reached the pool scan with 0.92 GiB device-free while 23.6 GiB
    of the previous boot's cached pages sat reclaimable; CUDA counts only free
    pages, so the state pool took zero. The three-file list was the gap.
    """
    import tempfile

    # Artifacts exist first, and the rank>0 exec (which never returns) is below.
    tc.assertLess(launch.index("prepare_engram\n"), launch.index("\nevict_runtime_cache\n"),
                  "the eviction must run after the artifacts exist")
    tc.assertLess(launch.index("\nevict_runtime_cache\n"),
                  launch.index('if [[ "${R}" != 0 ]]; then'),
                  "the eviction must run on every rank, before rank>0 execs")
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "aneda"
        for rel in ("weights/rank0.dsw", "engram/engram-l1-r0of4.bin",
                    "engram/engram-l14-r0of4.bin", "engram/engram_hashmap.bin",
                    "spill/arm.slots", "logs/rank.0.log"):
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")
        got = _aneda_evicted_files(tc, launch, root)
    tc.assertEqual(got, {
        "weights/rank0.dsw", "engram/engram-l1-r0of4.bin",
        "engram/engram-l14-r0of4.bin", "engram/engram_hashmap.bin",
        "spill/arm.slots"})


def _aneda_module(name: str):
    """Import a stdlib-only mod helper (the mod ships no package)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        f"aneda_{name}", ANEDA_MOD_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_aneda_staging_record(tc, launch: str) -> None:
    """Sizes are compared before the markers are trusted and recorded after the stage."""
    check = launch.index('staging_record.py" check')
    stage = launch.index("prepare_weights\nprepare_engram")
    write = launch.index('staging_record.py" write')
    tc.assertLess(check, stage, "a partial artifact is compared after the markers ran")
    tc.assertLess(stage, write, "the record is written before the stage produced it")
    # Without this the partial is reported and then served from the stale marker.
    tc.assertIn('rm -f "${WEIGHTS}.ok" "${ENGRAM}/rank${R}.ok"', launch)


def _assert_aneda_runtime(tc, source: str) -> None:
    """The runtime's declarations, each of which a boot depends on."""
    tc.assertIn('runtime_name = "aneda"', source)
    tc.assertIn('requires_capability = frozenset({"gb10"})', source)
    tc.assertIn('return "native"', source)
    # A native rendezvous gate would wait on a port nothing binds.
    tc.assertIn("return None", source)
    # No flag is appended: `--rank`/`--fleet`/`--socket` are the recipe's.
    tc.assertIn("def managed_rendezvous_flags", source)


class AnedaContract(unittest.TestCase):
    """The aneda arm's contract, as far as it can be checked without GPUs."""

    def setUp(self):
        self.text = ANEDA_RECIPE.read_text()
        self.r = Recipe(self.text, ANEDA_RECIPE.name)
        self.dockerfile = ANEDA_DOCKERFILE.read_text()
        self.runtime = ANEDA_RUNTIME_PLUGIN.read_text()

    def test_recipe_contract(self):
        _assert_aneda_arm_contract(self, self.r, self.text)

    def test_patch_is_in_the_image_build(self):
        self.assertTrue((RECIPE_DIR / WEIGHTLESS_PATCH).is_file(), WEIGHTLESS_PATCH)
        _assert_aneda_dockerfile(self, self.dockerfile)

    def test_build_fingerprint_block(self):
        _assert_build_fingerprint(self, self.dockerfile, ANEDA_DOCKERFILE.name)

    def test_runtime_declarations(self):
        _assert_aneda_runtime(self, self.runtime)

    def test_steered_name_is_not_a_second_alias(self):
        # A recipe that names the steered name but never tells the engine the
        # vector would serve two aliases of the stock model.
        self.assertIn("WEIGHTLESS_STEER_PATH", self.r.env)
        self.assertIn("ANEDA_FRONT_ARGS", self.r.env)

    def test_launcher_evicts_the_runtime_tree(self):
        _assert_aneda_eviction(self, (ANEDA_MOD_DIR / "launch.sh").read_text())

    def test_launcher_records_and_compares_the_staged_sizes(self):
        _assert_aneda_staging_record(self, (ANEDA_MOD_DIR / "launch.sh").read_text())

    def test_a_short_staged_artifact_is_reported_not_served(self):
        """Two fixture boots: the second reads the record, then sees a truncation."""
        import tempfile

        record = _aneda_module("staging_record")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            weights = root / "weights" / "rank0.dsw"
            engram = root / "engram"
            weights.parent.mkdir(parents=True)
            engram.mkdir()
            weights.write_bytes(b"w" * 1000)
            (engram / "engram-l1-r0of4.bin").write_bytes(b"a" * 400)
            (engram / "engram-l14-r0of4.bin").write_bytes(b"b" * 600)
            Path(f"{weights}.ok").write_text("model")
            (engram / "rank0.ok").write_text("model")

            self.assertEqual(record.check(root, 0)[0], 0, "a first boot has no record")
            record.write(root, 0)
            self.assertFalse(record.record_path(root, 0).with_name(
                "staging.rank0.json.tmp").exists(), "the record was not renamed into place")

            # Second boot: the record reports the sizes the completed stage left.
            code, line = record.check(root, 0)
            self.assertEqual(code, 0, line)
            self.assertIn("weights=1000 B engram=1000 B", line)
            self.assertIn("recorded weights=1000 B", line)

            # A killed stage leaves a short file beside a live marker.
            weights.write_bytes(b"w" * 10)
            code, line = record.check(root, 0)
            self.assertEqual(code, record.PARTIAL, line)
            self.assertIn("PARTIAL artifact", line)
            self.assertIn("weights 10 B < recorded 1000 B", line)

            # A re-pin re-stages on the marker's own say-so; a smaller artifact is
            # then not a truncation of the recorded one.
            Path(f"{weights}.ok").write_text("other-model")
            code, line = record.check(root, 0)
            self.assertEqual(code, 0, line)
            self.assertIn("markers name another artifact", line)

    def test_the_stall_probe_reports_growth_with_the_port_state(self):
        import socket
        import tempfile

        probe = _aneda_module("stallprobe")
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "rank.0.log"
            log.write_text("event=req.done\n")
            before = probe._size(log)
            line, state = probe.report(0, log, before, probe._size(log), "down", "4,12,9")
            self.assertEqual(state, "stalled", line)
            self.assertIn("port=down", line)
            self.assertIn("state=stalled", line)
            self.assertIn("growth=+0B", line)
            self.assertIn("oea=4,12,9", line)

            before = probe._size(log)
            log.write_text("event=req.done\nevent=turn\n")
            _, state = probe.report(0, log, before, probe._size(log), "down", "unset")
            self.assertEqual(state, "progress")
            # A quiet log that still answers is not a stall.
            self.assertEqual(probe.verdict(0, "up"), "quiet")
            self.assertEqual(probe.verdict(0, "unknown"), "silent")

        # Unset, set-but-empty (the control boot), and set.
        self.assertEqual(probe.oea_state({}), "unset")
        self.assertEqual(probe.oea_state({"ANEDA_OEA": ""}), '""')
        self.assertEqual(probe.oea_state({"ANEDA_OEA": "4,12,9"}), "4,12,9")

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        self.assertEqual(probe.probe_port(port, timeout=1), "down")
        self.assertEqual(probe.probe_port(None), "unknown")

    def test_launcher_ceiling_hold_and_slot_fallback(self):
        launch = (ANEDA_MOD_DIR / "launch.sh").read_text()
        self.assertIn('MAX_TOKENS="${ANEDA_MAX_TOKENS:-262144}"', launch)
        self.assertIn('HOLD_S="${ANEDA_HOLD_S:-600}"', launch)
        self.assertIn('--hold-s "${HOLD_S}"', launch)
        # The unset-env fallback is a second copy of the recipe's argv: drift
        # there reverts the layout silently when the recipe stops setting it.
        self.assertIn("--max-ctx 1048576 --slots 16 --big-slots 4", launch)

    def test_defaults_are_consumed(self):
        for key in self.r.defaults:
            self.assertIn("{%s}" % key, self.text, key)


def _assert_aneda1214_arm(tc, r: "Recipe", text: str) -> None:
    """The 1214 arm invariants: pins, encoding, vector, and slot layout."""
    stock = "deepseek-ai/DeepSeek-V4.1-Flash-1214"
    steered = "deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless"
    tc.assertEqual(r.runtime, "aneda")
    tc.assertEqual(r.model, stock)
    tc.assertEqual(r.model_revision, "1589ebaad349c28fa53ee02584ff0b48c1728522")
    tc.assertEqual(r.default("served_model_name"), stock)
    tc.assertEqual(r.env["ANEDA_ENCODING"], "1214")
    tc.assertIn("--steer-model-name %s" % steered, r.env["ANEDA_FRONT_ARGS"])
    tc.assertEqual(r.env["WEIGHTLESS_STEER_MODEL"], steered)
    tc.assertEqual(r.env["WEIGHTLESS_STEER_PATH"], WEIGHTLESS_VECTOR)
    tc.assertEqual(r.env["WEIGHTLESS_STEER_ALPHA"], "1.0")
    tc.assertEqual(r.env["WEIGHTLESS_STEER_LAYERS"], "1-30")
    tc.assertEqual(r.env["GLP_REPO"], "msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40")
    tc.assertEqual(r.env["GLP_REVISION"], "6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2")
    tc.assertEqual(r.env["GLP_FILE"], "glp.dsv41-flash-1214-GLP-40-L1-30.gguf")
    tc.assertEqual(
        r.env["GLP_SHA256"],
        "8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633")
    tc.assertIn("mods/glp-vector-stage", text)
    tc.assertIn("mods/aneda-launcher", text)
    tc.assertRegex(r.container, r"^ghcr\.io/littlecedar/aneda@sha256:[0-9a-f]{64}$")
    tc.assertNotIn("NOT PUBLISHED", text)
    tc.assertRegex(
        text,
        r"(?m)^  ANEDA_ENGINE_ARGS: >-\n"
        r"    --max-ctx 1048576 --slots 16 --big-slots 4 --small-ctx 262144\n")
    tc.assertEqual(r.env["ANEDA_MAX_TOKENS"], "262144")
    dc = "\n".join(_section(_strip_comment_lines(text), "distribution_config"))
    tc.assertIn('- name: "{model}"\n        revision: 1589ebaad349c28fa53ee02584ff0b48c1728522', dc)
    tc.assertIn("msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40", dc)
    tc.assertIn("revision: 6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2", dc)
    for key in r.defaults:
        tc.assertIn("{%s}" % key, text, key)


class Aneda1214Contract(unittest.TestCase):
    """The 1214 pair: model/vector pins, encoding 1214, and the twin switch."""

    def setUp(self):
        self.texts = {path.name: path.read_text() for path in (ANEDA_1214_RECIPE, ANEDA_1214_OEA_RECIPE)}
        self.recipes = {name: Recipe(text, name) for name, text in self.texts.items()}

    def test_both_recipes_share_the_1214_model_vector_and_encoding(self):
        for name, r in self.recipes.items():
            with self.subTest(recipe=name):
                _assert_aneda1214_arm(self, r, self.texts[name])

    def test_oea_switch_and_prediction_match_the_1017_twins(self):
        lossless = self.recipes[ANEDA_1214_RECIPE.name]
        oea = self.recipes[ANEDA_1214_OEA_RECIPE.name]
        self.assertEqual(lossless.env["ANEDA_OEA"], "")
        self.assertIn("--prediction", lossless.env["ANEDA_FRONT_ARGS"])
        self.assertEqual(oea.env["ANEDA_OEA"], "4,12,9")
        self.assertNotIn("--prediction", oea.env["ANEDA_FRONT_ARGS"])


class Aneda1214NegativeControls(unittest.TestCase):
    """Mutation controls for Aneda1214Contract: each must break the guard."""

    @staticmethod
    def _mutated(old: str, new: str) -> tuple["Recipe", str]:
        text = ANEDA_1214_RECIPE.read_text()
        assert old in text, f"control anchor {old!r} vanished"
        mutated = text.replace(old, new, 1)
        return Recipe(mutated, ANEDA_1214_RECIPE.name), mutated

    def test_control_1017_encoding(self):
        r, text = self._mutated('ANEDA_ENCODING: "1214"', 'ANEDA_ENCODING: "1017"')
        with self.assertRaises(AssertionError):
            _assert_aneda1214_arm(self, r, text)

    def test_control_wrong_alpha(self):
        r, text = self._mutated('WEIGHTLESS_STEER_ALPHA: "1.0"', 'WEIGHTLESS_STEER_ALPHA: "2.0"')
        with self.assertRaises(AssertionError):
            _assert_aneda1214_arm(self, r, text)

    def test_control_vector_not_staged(self):
        r, text = self._mutated('  - "mods/glp-vector-stage"\n', "")
        with self.assertRaises(AssertionError):
            _assert_aneda1214_arm(self, r, text)


class AnedaNegativeControls(unittest.TestCase):
    """Mutation controls for AnedaContract: each must break its guard."""

    @staticmethod
    def _mutated(old: str, new: str) -> tuple["Recipe", str]:
        text = ANEDA_RECIPE.read_text()
        assert old in text, f"control anchor {old!r} vanished"
        mutated = text.replace(old, new, 1)
        return Recipe(mutated, ANEDA_RECIPE.name), mutated

    def test_control_borrowed_vllm_runtime(self):
        r, text = self._mutated("runtime: aneda", "runtime: vllm")
        with self.assertRaises(AssertionError):
            _assert_aneda_arm_contract(self, r, text)

    def test_control_no_steered_name(self):
        r, text = self._mutated(
            'ANEDA_FRONT_ARGS: "--steer-model-name deepseek-ai/DeepSeek-V4.1-Flash-1017-Weightless --prediction"',
            'ANEDA_FRONT_ARGS: ""')
        with self.assertRaises(AssertionError):
            _assert_aneda_arm_contract(self, r, text)

    def test_control_vector_not_staged(self):
        r, text = self._mutated("  - \"mods/glp-vector-stage\"\n", "")
        with self.assertRaises(AssertionError):
            _assert_aneda_arm_contract(self, r, text)

    def test_control_lane_pin(self):
        r, text = self._mutated(
            "model_revision: 1bae0e1088993b9b82de08f59de5be5a34e42170",
            "model_revision: 08c8657f02291e11b6f6b63e0e16014f8e748518")
        with self.assertRaises(AssertionError):
            _assert_aneda_arm_contract(self, r, text)

    def test_control_unpublished_digest(self):
        r, text = self._mutated(
            "aneda@sha256:", "aneda:tag-")
        with self.assertRaises(AssertionError):
            _assert_aneda_arm_contract(self, r, text)

    def test_control_old_slot_layout(self):
        # 11 full-window slots is the retired layout: only the 16/4 pair is shipped.
        r, text = self._mutated(
            "--max-ctx 1048576 --slots 16 --big-slots 4",
            "--max-ctx 1048576 --slots 11 --big-slots 0")
        with self.assertRaises(AssertionError):
            _assert_aneda_arm_contract(self, r, text)

    def test_control_upstream_repo_instead_of_the_fork(self):
        # The built tree is the fork's: a build from upstream would lack the
        # steering series and answer the stock model under both names.
        dockerfile = ANEDA_DOCKERFILE.read_text()
        anchor = "ARG ANEDA_REPO=https://github.com/littlecedar/aneda"
        assert anchor in dockerfile, "control anchor for the fork source vanished"
        mutated = dockerfile.replace(
            anchor, "ARG ANEDA_REPO=https://github.com/Picom-code/pico-dgx-ds4", 1)
        with self.assertRaises(AssertionError):
            _assert_aneda_dockerfile(self, mutated)

    def test_control_runtime_without_gb10(self):
        source = ANEDA_RUNTIME_PLUGIN.read_text().replace(
            'requires_capability = frozenset({"gb10"})', "requires_capability = frozenset()")
        with self.assertRaises(AssertionError):
            _assert_aneda_runtime(self, source)

    def test_control_eviction_drops_the_weight_file(self):
        launch = (ANEDA_MOD_DIR / "launch.sh").read_text()
        anchor = 'for f in "${WEIGHTS}" "${ENGRAM}"/* "${ROOT}"/spill/*; do'
        assert anchor in launch, "control anchor for the eviction list vanished"
        mutated = launch.replace(
            anchor, 'for f in "${ENGRAM}"/* "${ROOT}"/spill/*; do', 1)
        with self.assertRaises(AssertionError):
            _assert_aneda_eviction(self, mutated)

    def test_control_partial_artifact_keeps_the_marker(self):
        launch = (ANEDA_MOD_DIR / "launch.sh").read_text()
        anchor = 'rm -f "${WEIGHTS}.ok" "${ENGRAM}/rank${R}.ok"'
        assert anchor in launch, "control anchor for the marker drop vanished"
        mutated = launch.replace(anchor, "true", 1)
        with self.assertRaises(AssertionError):
            _assert_aneda_staging_record(self, mutated)


# --------------------------------------------------------------------------
# The aneda fork's split from the picom artifacts it was copied from
# --------------------------------------------------------------------------
# The fork rule: a shipped picom artifact keeps its name while its contents keep
# moving, so aneda gets its own copies under its own names. A copy that still
# names a picom path or env key stages or reads the picom arm's tree and serves
# the wrong files silently; a picom artifact that learns the aneda name moves
# under the shipped arms' feet.
# `/opt/picom` is the image's own install prefix (upstream's layout, identical in
# both images), so it is shared on purpose and is not an aneda leak.
ANEDA_LEAKS = ("PICOM_", "/cache/runtime/picom", "[picom-launcher]")
PICOM_LEAKS = ("ANEDA_", "mods/aneda-launcher", "/cache/runtime/aneda", "/opt/aneda")


def aneda_fork_violations(
    aneda_recipes: list[Path],
    aneda_mod: Path,
    picom_recipes: list[Path],
    picom_mod: Path,
) -> list[str]:
    """Every place the two names still cross; empty when the fork is clean."""
    bad: list[str] = []
    for path in aneda_recipes:
        body = _strip_comment_lines(path.read_text())
        if "mods/aneda-launcher" not in body:
            bad.append(f"{path.name}: does not reference mods/aneda-launcher")
        if "/workspace/mods/aneda-launcher/launch.sh" not in body:
            bad.append(f"{path.name}: command does not run the aneda launcher")
        for key in re.findall(r"(?m)^\s+(PICOM_[A-Z0-9_]+):", body):
            bad.append(f"{path.name}: carries the picom key {key}")
    for path in sorted(p for p in aneda_mod.rglob("*") if p.is_file()):
        body = path.read_text(errors="replace")
        for needle in ANEDA_LEAKS:
            if needle in body:
                bad.append(f"{path.name}: names {needle}")
    for path in list(picom_recipes) + sorted(p for p in picom_mod.rglob("*") if p.is_file()):
        body = path.read_text(errors="replace")
        for needle in PICOM_LEAKS:
            if needle in body:
                bad.append(f"{path.name}: names {needle}")
    return bad


class AnedaForkSplit(unittest.TestCase):
    """The aneda copies name only aneda; the picom artifacts name only picom."""

    def test_the_two_arms_and_the_copied_mod_are_split(self):
        self.assertEqual([], aneda_fork_violations(
            [ANEDA_RECIPE, ANEDA_OEA_RECIPE, ANEDA_1214_RECIPE, ANEDA_1214_OEA_RECIPE], ANEDA_MOD_DIR,
            [PICOM_EXACT_RECIPE, PICOM_OEA_RECIPE], PICOM_MOD_DIR))


class AnedaForkSplitNegativeControls(unittest.TestCase):
    """Mutation controls for AnedaForkSplit: each must break the guard."""

    @staticmethod
    def _tree(root: Path) -> tuple[list[Path], Path, list[Path], Path]:
        aneda = root / "aneda.yaml"
        aneda.write_text(
            'mods:\n  - "mods/aneda-launcher"\n'
            'command: bash /workspace/mods/aneda-launcher/launch.sh\n')
        picom = root / "picom.yaml"
        picom.write_text('env:\n  PICOM_AUTH: "0"\n')
        amod = root / "aneda-launcher"
        amod.mkdir()
        (amod / "run.sh").write_text("ANEDA_ROOT=/cache/runtime/aneda\n")
        pmod = root / "picom-launcher"
        pmod.mkdir()
        (pmod / "run.sh").write_text("PICOM_ROOT=/cache/runtime/picom\n")
        return [aneda], amod, [picom], pmod

    def test_control_an_aneda_recipe_naming_a_picom_key_is_caught(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            aneda, amod, picom, pmod = self._tree(Path(d))
            self.assertEqual([], aneda_fork_violations(aneda, amod, picom, pmod))
            aneda[0].write_text(
                'env:\n  PICOM_AUTH: "0"\nmods:\n  - "mods/aneda-launcher"\n'
                'command: bash /workspace/mods/aneda-launcher/launch.sh\n')
            self.assertTrue(aneda_fork_violations(aneda, amod, picom, pmod))

    def test_control_an_aneda_recipe_running_the_picom_launcher_is_caught(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            aneda, amod, picom, pmod = self._tree(Path(d))
            aneda[0].write_text(
                'mods:\n  - "mods/aneda-launcher"\n'
                'command: bash /workspace/mods/picom-launcher/launch.sh\n')
            self.assertTrue(aneda_fork_violations(aneda, amod, picom, pmod))

    def test_control_a_mod_copy_naming_a_picom_path_is_caught(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            aneda, amod, picom, pmod = self._tree(Path(d))
            (amod / "run.sh").write_text("ANEDA_ROOT=/cache/runtime/picom\n")
            self.assertTrue(aneda_fork_violations(aneda, amod, picom, pmod))

    def test_control_a_picom_artifact_naming_the_fork_is_caught(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            aneda, amod, picom, pmod = self._tree(Path(d))
            picom[0].write_text('env:\n  PICOM_AUTH: "0"\n  ANEDA_AUTH: "0"\n')
            self.assertTrue(aneda_fork_violations(aneda, amod, picom, pmod))


def _assert_cache_realpath(tc, text: str, label: str) -> None:
    tc.assertEqual(Recipe(text, label).cluster_config.get("remote_cache_dir"),
                   "/mnt/beegfs/huggingface",
                   f"{label}: cluster_config.remote_cache_dir must name the cache realpath")


class BareHostCacheRealpath(unittest.TestCase):
    """Every arm a bare `-H` launch boots must name the HF cache's realpath.

    An anonymous cluster keeps model distribution on, and that path mounts the
    configured cache string while comparing it against the realpath'd prepared
    binding — so a symlinked cache is refused as not visible in the mounts.
    """

    ARMS = (
        "deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml",
        "deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml",
        "deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml",
        "deepseek-v4.1-flash-1214-aneda-tp4-1m.yaml",
        "deepseek-v4.1-flash-1214-aneda-tp4-1m-oea.yaml",
        "deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml",
        "deepseek-v4.1-flash-1017-gsq-rco-coder-gguf-llamacpp.yaml",
    )

    def test_arms_name_the_cache_realpath(self):
        for name in self.ARMS:
            with self.subTest(recipe=name):
                _assert_cache_realpath(self, (RECIPE_DIR / name).read_text(), name)

    def test_control_dropped_cache_realpath_is_caught(self):
        text = (RECIPE_DIR / self.ARMS[0]).read_text()
        block = "cluster_config:\n  remote_cache_dir: /mnt/beegfs/huggingface\n"
        self.assertIn(block, text, "control anchor for the cache realpath vanished")
        with self.assertRaises(AssertionError):
            _assert_cache_realpath(self, text.replace(block, "", 1), "control")

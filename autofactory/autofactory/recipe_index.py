"""Match a discovery candidate against the recipes that ship today (and the attic).

Discovery must not propose an arm the registry already carries. The sweep reads the
tracked tree once per run and matches each candidate on the model repo/id (org
stripped, case-insensitive), the served model name, the normalized model family,
and an exact ``(model_repo, model_revision)`` pair. A shipped match suppresses the
candidate unless the run names what is genuinely new; an archived-only match is
reported as previously retired.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence


_TOP_MODEL_RE = re.compile(r"(?m)^model:[ \t]*['\"]?([^'\"\s#]+)")
_TOP_REVISION_RE = re.compile(r"(?m)^model_revision:[ \t]*['\"]?([^'\"\s#]+)")
_TOP_RUNTIME_RE = re.compile(r"(?m)^runtime:[ \t]*['\"]?([^'\"\s#]+)")
_QUANT_DTYPE_RE = re.compile(r"(?m)^[ \t]*model_dtype:[ \t]*['\"]?([^'\"\s#]+)")
_QUANT_KEY_RE = re.compile(r"(?m)^[ \t]*quantization:[ \t]*['\"]?([^'\"\s#]+)")
_SERVED_KEY_RE = re.compile(r"(?m)^[ \t]*served_model_name:[ \t]*['\"]?([^'\"\s#]+)")
_SERVED_ARG_RE = re.compile(r"--served-model-name[ \t]+['\"]?([^'\"\s{]+)")
_MODS_KEY_RE = re.compile(r"^\s*mods:\s*$")
# Lane-local entries only: a scoped mod ("@pkg/mods/...") ships with its package.
_MOD_ENTRY_RE = re.compile(r"""^\s*-\s*["']?mods/([A-Za-z0-9][A-Za-z0-9._-]*)["']?\s*$""")
_HF_URL_RE = re.compile(
    r"https?://huggingface\.co/([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)"
)

_SIZE_RE = re.compile(r"^(?:[ae]?\d+(?:\.\d+)?)[bt]$")
_DATE_RE = re.compile(r"^\d{3,4}$")
_COUNT_RE = re.compile(r"^\d+(?:\.\d+)?[kmx]$")
_ROUTE_RE = re.compile(r"^(?:tp|pp|ep|dp)\d+$")
_SM_RE = re.compile(r"^sm\d+[a-z]?$")

# Tokens that describe how a model is quantized, served, or deployed, not which
# model family it is. Model-name words (flash, air, pro, mini, vl, coder) stay.
_STOP_TOKENS = frozenset(
    {
        # quantization
        "nvfp4", "nvfp4a", "mxfp4", "mxfp8", "fp4", "fp8", "fp16", "bf16",
        "int4", "int8", "exl3", "exl2", "awq", "gguf", "q4", "q5", "q6", "q8",
        "q4km", "w4a16", "w4a8", "4bit", "8bit", "quant", "quantized",
        "quantization",
        # runtime / engine
        "sglang", "vllm", "llamacpp", "llama", "cpp", "picom", "aneda",
        "tensorfold", "dsgb10", "dflash", "dflash2", "nextn", "trtllm", "mlx",
        "engine", "runtime", "inference", "server", "serve", "serving",
        "launcher", "deployment",
        # route / deployment wording
        "dgx", "spark", "gb10", "sm121", "context", "ctx", "long",
        "on", "for", "at", "with", "and", "the", "of", "in", "a", "an",
        "arm", "native", "official", "community", "checkpoint", "weights",
        "model", "models", "release", "build", "port", "ported", "support",
        "based", "via",
    }
)


@dataclass(frozen=True)
class RecipeArm:
    """One tracked recipe file and the model identity it serves."""

    path: str
    model: str
    revision: str
    served: str
    family: str
    archived: bool
    runtime: str = ""
    quant: str = ""

    @property
    def repo(self) -> str:
        return strip_org(self.model)

    @property
    def served_repo(self) -> str:
        return strip_org(self.served)


def strip_org(value: str) -> str:
    """``org/name`` -> ``name``, lowercased; a bare name is returned lowercased."""
    text = str(value or "").strip().lower()
    return text.rsplit("/", 1)[-1]


def _tokens(value: str) -> list[str]:
    text = str(value or "").lower()
    text = re.sub(r"[^a-z0-9.]+", "-", text)
    kept: list[str] = []
    for token in text.split("-"):
        if not token or token in _STOP_TOKENS:
            continue
        if _SIZE_RE.match(token) or _DATE_RE.match(token) or _COUNT_RE.match(token):
            continue
        if _ROUTE_RE.match(token) or _SM_RE.match(token):
            continue
        kept.append(token)
    return kept


def normalize_family(value: str) -> str:
    """The model-family key: org stripped, size/quant/runtime/route tokens removed."""
    return "-".join(_tokens(strip_org(value)))


def _contains(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    width = len(needle)
    return any(
        list(haystack[start : start + width]) == list(needle)
        for start in range(len(haystack) - width + 1)
    )


def _first(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group(1).strip() if match else ""


def served_name_of(text: str) -> str | None:
    """The served model name one recipe's text declares, or ``None``."""
    return _first(_SERVED_KEY_RE, str(text or "")) or _first(
        _SERVED_ARG_RE, str(text or "")
    ) or None


def recipe_mod_paths(text: str) -> list[str]:
    """Lane-local ``mods/<name>`` entries a recipe declares, deduped and in order.

    Entries are relative to the recipe's own directory; the caller joins them
    with the recipe path's parent. A scoped mod (``@pkg/mods/...``) ships with
    its package and is not listed.
    """
    found: list[str] = []
    in_mods = False
    for line in str(text or "").splitlines():
        if _MODS_KEY_RE.match(line):
            in_mods = True
            continue
        if not in_mods:
            continue
        match = _MOD_ENTRY_RE.match(line)
        if match:
            found.append(f"mods/{match.group(1)}")
            continue
        if line.strip() and not line.startswith((" ", "\t")):
            in_mods = False
    return list(dict.fromkeys(found))


def scan_recipe_arms(repo_dir: Path) -> list[RecipeArm]:
    """Read ``recipes/**/*.yaml`` and ``attic/**/*.yaml`` into identity records."""
    arms: list[RecipeArm] = []
    for subdir, archived in (("recipes", False), ("attic", True)):
        base = Path(repo_dir) / subdir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.yaml")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            model = _first(_TOP_MODEL_RE, text)
            if not model:
                model = _first(_HF_URL_RE, text)
            if not model:
                continue
            served = _first(_SERVED_KEY_RE, text) or _first(_SERVED_ARG_RE, text)
            arms.append(
                RecipeArm(
                    path=str(path.relative_to(repo_dir)),
                    model=model,
                    revision=_first(_TOP_REVISION_RE, text),
                    served=served,
                    family=normalize_family(model),
                    archived=archived,
                    runtime=_first(_TOP_RUNTIME_RE, text),
                    quant=_first(_QUANT_DTYPE_RE, text) or _first(_QUANT_KEY_RE, text),
                )
            )
    return arms


def match_candidate(
    candidate: Mapping[str, Any], arms: Iterable[RecipeArm]
) -> list[RecipeArm]:
    """Every tracked arm this candidate duplicates, best first.

    Shipped arms rank before archived ones; an exact repo/served/pair match ranks
    before a family-only match. The family is matched as a token sequence inside
    the candidate's model repo, title, or rationale, so a project repo that names
    the model in prose still matches.
    """
    repo = str(candidate.get("model_repo") or "").strip().lower()
    repo_bare = strip_org(repo)
    revision = str(candidate.get("model_revision") or "").strip().lower()
    texts = [
        _tokens(str(candidate.get(key) or ""))
        for key in ("model_repo", "title", "rationale")
    ]
    ranked: list[tuple[int, int, str, RecipeArm]] = []
    for arm in arms:
        exact = bool(repo_bare) and (
            repo_bare == arm.repo
            or (arm.served_repo and repo_bare == arm.served_repo)
            or repo == arm.model.lower()
        )
        pair = bool(
            repo_bare
            and revision
            and repo_bare == arm.repo
            and revision == arm.revision.lower()
        )
        family = bool(arm.family) and any(
            _contains(tokens, arm.family.split("-")) for tokens in texts
        )
        if not (exact or pair or family):
            continue
        ranked.append(
            (
                1 if arm.archived else 0,
                0 if (exact or pair) else 1,
                arm.path,
                arm,
            )
        )
    ranked.sort(key=lambda row: row[:3])
    return [row[3] for row in ranked]

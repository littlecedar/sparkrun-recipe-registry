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
_TOP_CONTAINER_RE = re.compile(r"(?m)^container:[ \t]*['\"]?([^'\"\s#]+)")
_TOP_DRAFT_RE = re.compile(r"(?m)^speculative_draft_model:[ \t]*['\"]?([^'\"\s#]+)")
_TOP_MIN_NODES_RE = re.compile(r"(?m)^min_nodes:[ \t]*['\"]?(\d+)")
_TOP_MAX_NODES_RE = re.compile(r"(?m)^max_nodes:[ \t]*['\"]?(\d+)")
_QUANT_DTYPE_RE = re.compile(r"(?m)^[ \t]*model_dtype:[ \t]*['\"]?([^'\"\s#]+)")
_QUANT_KEY_RE = re.compile(r"(?m)^[ \t]*quantization:[ \t]*['\"]?([^'\"\s#]+)")
_SERVED_KEY_RE = re.compile(r"(?m)^[ \t]*served_model_name:[ \t]*['\"]?([^'\"\s#]+)")
_SERVED_ARG_RE = re.compile(r"--served-model-name[ \t]+['\"]?([^'\"\s{]+)")
_METADATA_KEY_RE = re.compile(r"^metadata:[ \t]*$")
_META_SCALAR_RE = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_]*):[ \t]*(.*?)[ \t]*$")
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
    # The context window the recipe declares, empty when it declares none.
    context: str = ""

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


_QUANT_PREFIXES = (
    ("nvfp4", "nvfp4"), ("fp4", "nvfp4"), ("fp8", "fp8"),
    ("gguf-q4", "gguf-q4"), ("q4_k_", "gguf-q4"),
)


def normalize_quant(value: str) -> str:
    """One quant key for equality: ``fp4``/``nvfp4``, ``fp8*``, ``gguf-q4*``."""
    text = str(value or "").strip().lower()
    for prefix, canonical in _QUANT_PREFIXES:
        if text.startswith(prefix):
            return canonical
    return text


def normalize_runtime(value: str) -> str:
    """One runtime key for equality: ``llamacpp`` and ``vllm`` families."""
    text = str(value or "").strip().lower().replace("_", "-")
    if text in {"llamacpp", "llama-cpp", "llama.cpp"}:
        return "llamacpp"
    if text.startswith("vllm"):
        return "vllm"
    return text


def size_token(*values: str) -> str:
    """The first size token (``32b``, ``1.5t``) in the values, else ``""``."""
    for value in values:
        for token in re.split(r"[^a-z0-9.]+", str(value or "").lower()):
            if token and _SIZE_RE.match(token):
                return token
    return ""


def _scalar(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text[0] in "\"'":
        quote = text[0]
        end = text.find(quote, 1)
        return text[1:end] if end > 0 else text[1:]
    if " #" in text:
        text = text.split(" #", 1)[0]
    return text.strip()


def _metadata_block(text: str) -> dict[str, str]:
    """2-space scalars under a column-0 ``metadata:``; block scalars yield ``""``."""
    fields: dict[str, str] = {}
    inside = False
    for line in str(text or "").splitlines():
        if not inside:
            inside = bool(_METADATA_KEY_RE.match(line))
            continue
        if line and not line.startswith((" ", "\t")):
            break
        match = _META_SCALAR_RE.match(line)
        if not match:
            continue
        value = _scalar(match.group(2))
        if value in {"|", ">", "|-", ">-", "|+", ">+"}:
            value = ""
        fields[match.group(1)] = value
    return fields


def recipe_facts(text: str) -> dict[str, Any]:
    """Every recipe fact the census prints, from one recipe's text.

    Top-level keys win for identity/serving fields; ``metadata:`` carries the
    descriptive ones. ``license`` is ``unstated`` when absent, never inferred.
    """
    body = str(text or "")
    meta = _metadata_block(body)
    model = _first(_TOP_MODEL_RE, body) or _first(_HF_URL_RE, body)
    tags = [tag.strip() for tag in meta.get("tags", "").split(",") if tag.strip()]
    return {
        "model": model,
        "model_revision": _first(_TOP_REVISION_RE, body),
        "served": served_name_of(body) or "",
        "runtime": _first(_TOP_RUNTIME_RE, body),
        # ``quantization`` is the recipe's own word; the served dtype is the fallback.
        "quant": meta.get("quantization", "") or meta.get("model_dtype", ""),
        "model_params": meta.get("model_params", ""),
        "model_dtype": meta.get("model_dtype", ""),
        "kv_dtype": meta.get("kv_dtype", ""),
        # The context window an arm declares, when it declares one.
        "context": meta.get("context_length", "") or meta.get("context", ""),
        "tags": tags,
        "license": meta.get("license", "") or "unstated",
        "eval_only": meta.get("eval_only", "").lower() in {"true", "yes"},
        "base_model": meta.get("base_model", ""),
        "draft_model": meta.get("draft_model", "") or _first(_TOP_DRAFT_RE, body),
        "container": _first(_TOP_CONTAINER_RE, body),
        "min_nodes": int(_first(_TOP_MIN_NODES_RE, body) or 0),
        "max_nodes": int(_first(_TOP_MAX_NODES_RE, body) or 0),
        "family": normalize_family(model),
    }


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
            facts = recipe_facts(text)
            if not facts["model"]:
                continue
            arms.append(
                RecipeArm(
                    path=str(path.relative_to(repo_dir)),
                    model=facts["model"],
                    revision=facts["model_revision"],
                    served=facts["served"],
                    family=facts["family"],
                    archived=archived,
                    runtime=facts["runtime"],
                    quant=(
                        facts["quant"]
                        or _first(_QUANT_DTYPE_RE, text)
                        or _first(_QUANT_KEY_RE, text)
                    ),
                    context=facts["context"],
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

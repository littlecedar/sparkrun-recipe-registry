"""Deterministic bullshit score for one Discovery candidate.

No model, no network, no clock: the same card and the same tree always score
the same. Every point is a named signal with a human-readable detail, so a
refusal can say exactly why. Bands: ``clean`` < 25, ``caution`` 25-49,
``suppressed`` >= 50.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from autofactory.recipe_index import (
    RecipeArm,
    normalize_family,
    normalize_quant,
    normalize_runtime,
    size_token,
)

WEIGHTS: dict[str, int] = {
    "no_sources": 40,
    "model_without_repo": 30,
    "model_without_hub_url": 15,
    "no_weights_signal": 20,
    "claim_without_evidence": 25,
    "impossible_quant": 40,
    "quant_dtype_conflict": 30,
    "license_gap": 15,
    "license_conflict": 20,
    "thin_novelty": 10,
}

CLEAN_LIMIT = 25
SUPPRESS_LIMIT = 50

_KINDS_WITH_REPO = frozenset({"model", "combo", "repin"})
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HF_RE = re.compile(r"https?://(?:www\.)?huggingface\.co/", re.IGNORECASE)
_WEIGHTS_RE = re.compile(
    r"\b(weights?|files?|safetensors|gguf|checkpoints?|quantized)\b", re.IGNORECASE
)
_CLAIM_RE = re.compile(
    r"\b(beats?|outperforms?|faster\s+than|better\s+than|SOTA)\b", re.IGNORECASE
)
_EVIDENCE_RE = re.compile(
    r"\b(benchmark|arxiv|measured|receipt|leaderboard)\b|https?://", re.IGNORECASE
)
_BYTES_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:GiB|GB|G)\b", re.IGNORECASE)
_PARAMS_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([TtBb])(?![A-Za-z])")
_16BIT_RE = re.compile(r"\b(bf16|bfloat16|fp16)\b", re.IGNORECASE)
_FP8_RE = re.compile(r"\b(?:fp8|e4m3)\b", re.IGNORECASE)
_FP4_RE = re.compile(r"\b(?:fp4|e2m1)\b", re.IGNORECASE)
_LICENSE_CONFLICT_RE = re.compile(
    r"non[-\s]?commercial|research[-\s]?only|evaluation[-\s]?only|proprietary",
    re.IGNORECASE,
)
_VARIANT_WORDS = frozenset(
    {
        "nvfp4", "mxfp4", "fp4", "fp8", "bf16", "fp16", "int4", "int8", "awq",
        "exl3", "exl2", "gguf", "q3", "q4", "q5", "q6", "q8", "q4km", "q4_k_m",
        "sglang", "vllm", "llamacpp", "llama.cpp", "tensorfold", "picom", "aneda",
        "trtllm", "dflash", "dflash2", "nextn", "dspark", "spec",
    }
)


def band_for(score: int) -> str:
    """clean < 25, caution 25-49, suppressed >= 50."""
    if score >= SUPPRESS_LIMIT:
        return "suppressed"
    if score >= CLEAN_LIMIT:
        return "caution"
    return "clean"


def _text(value: Any) -> str:
    return str(value or "").strip()


def _sources(candidate: Mapping[str, Any]) -> list[str]:
    return [str(url) for url in (candidate.get("source_urls") or []) if str(url).strip()]


def _is_4bit(quant: str) -> bool:
    key = normalize_quant(quant)
    if key in {"nvfp4", "mxfp4", "fp4", "int4", "awq", "exl3", "gguf-q4"}:
        return True
    return bool(re.search(r"(?:4bit|q4|w4)", key))


def _claim_without_evidence(rationale: str) -> bool:
    return bool(_CLAIM_RE.search(rationale) and re.search(r"\d", rationale)
                and not _EVIDENCE_RE.search(rationale))


def _impossible_quant(quant: str, rationale: str) -> str:
    """The arithmetic detail when bytes/params >= 1.0, else ``""``."""
    if not _is_4bit(quant):
        return ""
    byte_match = _BYTES_RE.search(rationale)
    params = [
        float(value) * (1e12 if unit.lower() == "t" else 1e9)
        for value, unit in _PARAMS_RE.findall(rationale)
    ]
    if not byte_match or not params:
        return ""
    checkpoint_bytes = float(byte_match.group(1)) * 1e9
    parameters = max(params)
    ratio = checkpoint_bytes / parameters
    if ratio < 1.0:
        return ""
    return f"{checkpoint_bytes / 1e9:g} GB / {parameters / 1e9:g}B = {ratio:.2f} bytes/param"


def _shipped_families(arms: Iterable[RecipeArm], census: Mapping[str, Any] | None) -> set[str]:
    families = {arm.family for arm in arms if not arm.archived and arm.family}
    snapshot = (census or {}).get("snapshot") if isinstance(census, Mapping) else None
    for row in (snapshot or {}).get("families") or []:
        if isinstance(row, Mapping) and int(row.get("shipped") or 0) and row.get("family"):
            families.add(str(row["family"]))
    return families


def _names_variant(why: str) -> bool:
    if size_token(why):
        return True
    words = {token for token in re.split(r"[^a-z0-9._]+", why.lower()) if token}
    return bool(words & _VARIANT_WORDS)


def score_candidate(
    candidate: Mapping[str, Any],
    arms: Iterable[RecipeArm],
    census: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The score, its band, and one ``{code, weight, detail}`` per fired signal."""
    arms = list(arms)
    kind = _text(candidate.get("kind")).lower()
    title = _text(candidate.get("title"))
    rationale = _text(candidate.get("rationale"))
    model_repo = _text(candidate.get("model_repo"))
    quant = _text(candidate.get("quantization"))
    license_text = _text(candidate.get("license"))
    why = _text(candidate.get("why_not_duplicate"))
    sources = _sources(candidate)
    corpus = f"{title} {rationale}"
    signals: list[dict[str, Any]] = []

    def add(code: str, detail: str) -> None:
        signals.append({"code": code, "weight": WEIGHTS[code], "detail": detail})

    if not any(_URL_RE.match(url) for url in sources):
        add("no_sources", "no http(s) source URL")
    if kind in _KINDS_WITH_REPO and not _REPO_RE.match(model_repo):
        add("model_without_repo", f"kind {kind or 'unknown'} names no org/name repo")
    if kind == "model" and model_repo and not any(_HF_RE.match(url) for url in sources):
        add("model_without_hub_url", "model card cites no huggingface.co source")
    if kind == "model" and not _WEIGHTS_RE.search(" ".join([*sources, rationale])):
        add("no_weights_signal", "no source or rationale names weights, files or a checkpoint")
    if _claim_without_evidence(rationale):
        add("claim_without_evidence", "an improvement claim with no benchmark, arxiv, measured or receipt")
    impossible = _impossible_quant(quant, rationale)
    if impossible:
        add("impossible_quant", f"4-bit-class checkpoint math is impossible: {impossible}")
    # FP8 weights with FP4 experts is DeepSeek's documented hybrid, not a conflict.
    if _is_4bit(quant) and (
        _16BIT_RE.search(corpus) or (_FP8_RE.search(corpus) and not _FP4_RE.search(corpus))
    ):
        add("quant_dtype_conflict", f"{quant} card also names a 16/8-bit dtype")
    if not license_text or license_text.lower() == "unknown":
        add("license_gap", "license is empty or unknown")
    elif _LICENSE_CONFLICT_RE.search(license_text):
        add("license_conflict", f"license terms bar fleet use: {license_text}")
    families = _shipped_families(arms, census)
    family = normalize_family(title or model_repo)
    if family and family in families and not _names_variant(why):
        add("thin_novelty", f"family {family} already ships and why_not_duplicate names no variant")

    score = min(100, sum(signal["weight"] for signal in signals))
    return {"score": score, "band": band_for(score), "signals": signals}

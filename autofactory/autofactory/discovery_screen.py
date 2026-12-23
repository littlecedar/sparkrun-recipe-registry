"""Deterministic rejection of Discovery candidates that cannot be a new arm here.

The agent turn is allowed to judge licenses and fit; it is not allowed to propose a
model this fleet has already shipped or retired, is already working on, or cannot
deploy at all. This module answers that question with no LLM and one reason code
per rule, so the report can name why each candidate was refused.

Precedence, first match wins: ``already_published``, ``in_pipeline``,
``previously_refused``, ``ring_topology``, ``exceeds_tp6``, ``superseded_by``,
``deprecated_attic``.
A live recipe outranks everything; the hard deployment limits outrank the
retirement history (a switchless-only or > 6-node model is unusable whatever we
once tried).

The tensor-parallel arithmetic lives in the constants below: one fleet number,
one weight density, one overhead factor, one fleet cap. A test asserts the
computed node counts, so the numbers cannot drift apart in prose.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence

from autofactory.models import Item, ItemSource, TERMINAL_STAGES, http_urls
from autofactory.recipe_census import normalize_variant
from autofactory.recipe_index import (
    RecipeArm,
    capability_of_arm,
    capability_of_candidate,
    capabilities_overlap,
    checkpoint_token,
    checkpoints_in_text,
    is_feature_candidate,
    match_candidate,
    normalize_family,
    normalize_quant,
    normalize_runtime,
    scan_recipe_arms,
    size_token,
    strip_org,
)

# Fleet sizing. 121.69 GiB is the per-node usable budget the fit stage boots
# against; a 4-bit-class checkpoint is ~0.5 byte per parameter and the runtime
# needs ~15% on top for KV cache, activations and the engine's own buffers.
FLEET_USABLE_GIB_PER_NODE = 121.69
FOUR_BIT_BYTES_PER_PARAM = 0.5
RUNTIME_OVERHEAD_FACTOR = 1.15
FLEET_MAX_TP_NODES = 6

_GIB = 1024**3

# A switchless/ring interconnect cannot be built on the WOPR fabric (six nodes,
# switched 200 GbE CX7). "ring" alone is too common a word; require a fabric word
# or the known ring project name.
_RING_RE = re.compile(
    r"ringside|switch[-\s]?less|\bring[-\s](?:fabric|topology|interconnect|network)",
    re.IGNORECASE,
)

# Parameter count from a name or card, e.g. "70B", "1.42T". The lookarounds keep
# "A3B" (active parameters), "4bpw" and "TP4" out of it.
_PARAMS_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*([TtBb])(?![A-Za-z])")
_TP_RE = re.compile(r"(?<![A-Za-z0-9])(?:tensor[-\s]?parallel|tp)\s*[=:]?\s*(\d+)", re.IGNORECASE)
_NODES_RE = re.compile(r"(?<![A-Za-z0-9])(\d+)\s*(?:x\s*)?(?:nodes?|sparks?|gb10s?)\b", re.IGNORECASE)

_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9.]+")
_VERSION_TOKEN_RE = re.compile(r"^([a-z]*?)(v?\d+(?:\.\d+)*)$")
# A checkpoint build token at the end of a repo name: DeepSeek-V4.1-Flash-1214.
_CHECKPOINT_RE = re.compile(r"(?:^|[-_.])(\d{4})$")
_NON_FAMILY_RE = re.compile(
    r"^(?:\d+(?:\.\d+)?bpw|nvfp4|nvfp4a16|mxfp4|mxfp8|fp4|fp8|fp16|bf16|int4|int8|"
    r"awq|gguf|exl2|exl3|q\d+(?:k(?:m|s)?)?|w\d+a\d+|tp\d+|pp\d+|ep\d+|dp\d+|"
    r"a\d+(?:\.\d+)?b|pruned\d+|sm\d+[a-z]?)$"
)
# Wording that says how a model is quantized, packaged or deployed, or names a
# modality/variant — not which family it belongs to.
_NON_FAMILY_TOKENS = frozenset(
    {
        "exp", "experimental", "preview", "beta", "alpha", "rc",
        "vision", "vl", "multimodal", "image", "video", "audio",
        "instruct", "chat", "it", "base", "thinking", "reasoning", "tools", "tool",
        "distill", "distilled", "abliterated", "uncensored", "quant", "quantized",
        "model", "models", "official", "release", "checkpoint", "weights", "native",
        "serve", "server", "serving", "runtime", "engine", "launcher", "deployment",
        "sglang", "vllm", "llamacpp", "llama", "cpp", "picom", "aneda", "tensorfold",
        "dsgb10", "dflash", "dflash2", "nextn", "trtllm", "mlx",
        "dgx", "spark", "sparks", "gb10", "ctx", "context", "long", "moe",
        "and", "the", "of", "in", "on", "for", "at", "with", "a", "an",
    }
)


@dataclass(frozen=True)
class ScreenVerdict:
    accepted: bool = False
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class SupersedeVerdict:
    """Whether a Discovery card's ``supersedes`` link may replace the named recipe."""

    accepted: bool = False
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class ScreenReportRow:
    """One candidate's screen outcome, the report's line-per-candidate record."""

    title: str
    model_repo: str
    decision: str
    reason: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "title": self.title,
            "model_repo": self.model_repo,
            "decision": self.decision,
            "reason": self.reason,
            "detail": self.detail,
        }


def minimum_tp_nodes(params: float) -> int:
    """The nodes a 4-bit-class checkpoint needs at the fleet's own memory budget."""
    weight_gib = params * FOUR_BIT_BYTES_PER_PARAM / _GIB
    return max(1, math.ceil(weight_gib * RUNTIME_OVERHEAD_FACTOR / FLEET_USABLE_GIB_PER_NODE))


def _clean(value: str) -> str:
    """Lowercase, org kept, a GGUF/quant tag after ``:`` dropped."""
    return str(value or "").strip().lower().split(":", 1)[0]


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")


def _stem(path: str) -> str:
    stem = _slug(Path(path).stem)
    return stem[3:] if stem.startswith("zz-") else stem


def _identities(*values: str) -> set[str]:
    """Exact identity keys: the value, its org-stripped repo name, and its slug."""
    keys: set[str] = set()
    for value in values:
        text = _clean(value)
        if not text:
            continue
        bare = text.rsplit("/", 1)[-1]
        keys.update({text, bare, _slug(text), _slug(bare)})
    return keys


def _url_keys(urls: Any) -> set[str]:
    """Every source URL's raw lowercase key and any HF repo path it names."""
    keys: set[str] = set()
    for url in http_urls(urls):
        clean = url.strip().lower().rstrip("/")
        if not clean:
            continue
        keys.add(clean)
        match = re.search(
            r"huggingface\.co/([a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*)", clean
        )
        if match:
            keys.update(_identities(match.group(1)))
        match = re.search(r"github\.com/([a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*)", clean)
        if match:
            keys.update(_identities(match.group(1)))
    return keys


def _candidate_keys(candidate: Mapping[str, Any]) -> set[str]:
    model_repo = str(candidate.get("model_repo") or "")
    keys = _identities(model_repo, str(candidate.get("title") or ""))
    keys.update(_url_keys(candidate.get("source_urls")))
    return keys


def _arm_keys(arm: RecipeArm) -> set[str]:
    keys = _identities(arm.model, arm.served) | {_stem(arm.path)}
    if arm.vector_repo:
        keys.update(_identities(arm.vector_repo))
    return keys


def _item_keys(item: Item) -> set[str]:
    keys = _identities(item.model_repo, item.title)
    spec = item.spec if isinstance(item.spec, dict) else {}
    keys.update(_url_keys(spec.get("source_urls")))
    existing = str(spec.get("existing_recipe") or "").strip()
    if existing:
        keys.add(_stem(existing))
    return keys


def _candidate_text(candidate: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for value in candidate.values():
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (list, tuple)):
            parts.extend(str(entry) for entry in value if isinstance(entry, str))
    return " ".join(parts)


def _parse_family(text: str) -> tuple[list[tuple[str, tuple[int, ...] | None]], frozenset[str], tuple[int, ...] | None]:
    """Ordered name parts, family tokens, and the highest version token."""
    parts: list[tuple[str, tuple[int, ...] | None]] = []
    family: list[str] = []
    best: tuple[int, ...] | None = None
    for raw in _TOKEN_SPLIT_RE.split(str(text or "")):
        token = raw.lower()
        if not token:
            continue
        if token in _NON_FAMILY_TOKENS or _NON_FAMILY_RE.match(token):
            continue
        match = _VERSION_TOKEN_RE.match(token)
        if match:
            prefix, number = match.group(1), match.group(2).lstrip("v")
            components = tuple(int(part) for part in number.split("."))
            numeric_ok = all(len(part) <= 2 for part in number.split("."))
            version_shape = (
                not prefix
                or len(components) > 1
                or (len(components) == 1 and components[0] < 10)
            )
            if numeric_ok and version_shape:
                parts.append((raw, components))
                if best is None or components > best:
                    best = components
                if prefix:
                    family.append(prefix)
                continue
        if token.isdigit():
            continue  # build/date number
        parts.append((raw, None))
        family.append(token)
    return parts, frozenset(family), best


def _successor_name(parts: Sequence[tuple[str, tuple[int, ...] | None]], version: tuple[int, ...]) -> str:
    rendered = ".".join(str(part) for part in version)
    words: list[str] = []
    for raw, components in parts:
        if components is None:
            words.append(raw)
        else:
            prefix = raw[0] if raw[:1].lower() == "v" else ""
            words.append(f"{prefix}{rendered}")
    return "-".join(words)


def _checkpoint_token(value: Any) -> int | None:
    """The trailing 4-digit checkpoint token of a repo/name, else ``None``."""
    match = _CHECKPOINT_RE.search(strip_org(str(value or "")))
    return int(match.group(1)) if match else None


def _parameter_count(candidate: Mapping[str, Any]) -> float:
    name = " ".join(
        str(candidate.get(key) or "") for key in ("title", "model_repo")
    )
    text = name if _PARAMS_RE.search(name) else f"{name} {candidate.get('rationale') or ''}"
    sizes = []
    for value, unit in _PARAMS_RE.findall(text):
        scale = 1e12 if unit.lower() == "t" else 1e9
        sizes.append(float(value) * scale)
    return max(sizes, default=0.0)


def _stated_tp(candidate: Mapping[str, Any]) -> int:
    name = " ".join(str(candidate.get(key) or "") for key in ("title", "model_repo"))
    claims = [int(value) for value in _TP_RE.findall(name)]
    claims += [int(value) for value in _NODES_RE.findall(name)]
    return max(claims, default=0)


# Signals that mean a same-family candidate has not shown it is better than the
# arm that ships: no evidence, impossible math, or unavailable weights.
EVIDENCE_SIGNALS = frozenset(
    {
        "claim_without_evidence",
        "impossible_quant",
        "quant_dtype_conflict",
        "no_weights_signal",
        "model_without_hub_url",
        "model_without_repo",
    }
)


def _candidate_variant(candidate: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    return normalize_variant(
        normalize_family(str(candidate.get("title") or candidate.get("model_repo") or "")),
        size_token(str(candidate.get("title") or ""), str(candidate.get("model_repo") or "")),
        str(candidate.get("quantization") or ""),
        str(candidate.get("runtime_name") or ""),
    )


def _arm_variant(arm: RecipeArm) -> tuple[str, str, str, str] | None:
    return normalize_variant(
        arm.family,
        size_token(arm.model, arm.path),
        arm.quant,
        arm.runtime,
    )


def _item_variant(item: Item) -> tuple[str, str, str, str] | None:
    spec = item.spec if isinstance(item.spec, dict) else {}
    return normalize_variant(
        normalize_family(item.title or item.model_repo),
        size_token(item.title, item.model_repo),
        str(spec.get("quantization") or ""),
        str(getattr(item, "runtime_name", "") or spec.get("runtime_name") or ""),
    )


def _item_in_pipeline(item: Item) -> bool:
    stage = getattr(getattr(item, "stage", None), "value", "")
    spec = item.spec if isinstance(item.spec, dict) else {}
    return bool(
        stage in {"intake_new", "intake_repin", "pre_production", "inclusion_assessment"}
        or str(getattr(item, "recipe_path", "") or spec.get("recipe_path") or "").strip()
    )


def _item_candidate(item: Item) -> dict[str, Any]:
    """The card as a capability candidate, carrying its structured spec fields."""
    spec = item.spec if isinstance(item.spec, dict) else {}
    candidate: dict[str, Any] = {
        "title": item.title,
        "kind": item.kind.value,
        "model_repo": item.model_repo,
        "model_revision": item.model_revision,
        "runtime_name": item.runtime_name,
        "quantization": str(spec.get("quantization") or ""),
        "source_urls": list(spec.get("source_urls") or []),
        "existing_recipe": str(spec.get("existing_recipe") or ""),
        "why_not_duplicate": str(spec.get("why_not_duplicate") or ""),
        "rationale": str(spec.get("rationale") or ""),
    }
    for key in (
        "vector_repo",
        "vector_revision",
        "glp_vector",
        "capability",
        "plugin",
    ):
        if spec.get(key):
            candidate[key] = spec[key]
    return candidate


def capability_matches_for_candidate(
    candidate: Mapping[str, Any], arms: Iterable[RecipeArm]
) -> list[RecipeArm]:
    """Every arm whose model+vector steering capability the candidate matches."""
    cap = capability_of_candidate(candidate)
    if not cap.present:
        return []
    return [arm for arm in arms if capabilities_overlap(cap, capability_of_arm(arm))]


def capability_matches_for_item(item: Item, arms: Iterable[RecipeArm]) -> list[RecipeArm]:
    return capability_matches_for_candidate(_item_candidate(item), arms)


def _known_quant(value: Any) -> str:
    normalized = normalize_quant(str(value or ""))
    return "" if normalized in {"", "unknown", "none"} else normalized


def _candidate_checkpoints(candidate: Mapping[str, Any]) -> set[str]:
    parts = [
        str(candidate.get(key) or "")
        for key in (
            "model_repo",
            "model_revision",
            "title",
            "rationale",
            "existing_recipe",
        )
    ]
    urls = candidate.get("source_urls")
    if isinstance(urls, (list, tuple)):
        parts.extend(str(url) for url in urls if isinstance(url, str))
    found: set[str] = set()
    repo_checkpoint = checkpoint_token(str(candidate.get("model_repo") or ""))
    if repo_checkpoint:
        found.add(repo_checkpoint)
    for part in parts:
        found.update(checkpoints_in_text(part))
    return found


def delta_dimensions(candidate: Mapping[str, Any], arm: RecipeArm) -> set[str]:
    """The structured facts in which a candidate genuinely differs from one arm."""
    dims: set[str] = set()
    cand_cap = capability_of_candidate(candidate)
    arm_cap = capability_of_arm(arm)
    quant = _known_quant(candidate.get("quantization"))
    arm_quant = _known_quant(arm.quant)
    if quant and quant != arm_quant:
        dims.add("quant")
    checkpoints = _candidate_checkpoints(candidate)
    arm_checkpoint = arm.checkpoint or checkpoint_token(arm.model)
    if checkpoints and arm_checkpoint and any(
        point != arm_checkpoint for point in checkpoints
    ):
        dims.add("checkpoint")
    if checkpoints and not arm_checkpoint:
        dims.add("checkpoint")
    runtime = normalize_runtime(str(candidate.get("runtime_name") or ""))
    arm_runtime = normalize_runtime(arm.runtime)
    if runtime and arm_runtime and runtime != arm_runtime:
        dims.add("runtime")
    if cand_cap.vector_repo or cand_cap.vector_label:
        if not (arm_cap.vector_repo or arm_cap.vector_label):
            dims.add("vector")
        elif (
            (cand_cap.vector_repo and arm_cap.vector_repo and cand_cap.vector_repo != arm_cap.vector_repo)
            or (cand_cap.vector_label and arm_cap.vector_label and cand_cap.vector_label != arm_cap.vector_label)
            or (
                cand_cap.vector_revision
                and arm_cap.vector_revision
                and cand_cap.vector_revision != arm_cap.vector_revision
            )
        ):
            dims.add("vector")
    cand_size = size_token(
        str(candidate.get("title") or ""), str(candidate.get("model_repo") or "")
    )
    arm_size = size_token(arm.model, arm.path)
    if cand_size and arm_size and cand_size != arm_size:
        dims.add("size")
    return dims


def why_delta_status(
    candidate: Mapping[str, Any], matched: Sequence[RecipeArm]
) -> tuple[bool, list[str]]:
    """Whether the candidate proves a structured delta from every matched live arm."""
    if not matched:
        return True, []
    missing: list[str] = []
    for arm in matched:
        dims = delta_dimensions(candidate, arm)
        if not dims:
            missing.append(arm.path)
    return not missing, missing


def _why_text(candidate: Mapping[str, Any]) -> str:
    return str(candidate.get("why_not_duplicate") or "").strip()


def _why_mentions_runtime(candidate: Mapping[str, Any], why: str) -> bool:
    runtime = normalize_runtime(str(candidate.get("runtime_name") or ""))
    low = why.lower()
    words = {
        "runtime",
        "route",
        "engine",
        "plugin",
        "boot",
        "serving",
        "inference",
    }
    if runtime and runtime in low:
        return True
    if any(token in low for token in ("vllm", "sglang", "aneda", "flare-glp", "llamacpp")):
        return True
    if re.search(r"\b(runtime|route|engine|plugin)\b", low):
        return True
    return any(word in low for word in words if len(word) > 4)


def _why_claims_vector(why: str) -> bool:
    return bool(
        re.search(
            r"(?i)\b(?:new|newer|first|updated|later|additional|another)\b"
            r"(?:\s+\S+){0,3}\s+(?:vector|glp)\b",
            why,
        )
    )


def _why_claims_checkpoint(why: str) -> bool:
    return bool(
        re.search(
            r"(?i)\b(?:new|newer|first|updated|later|additional|another)\b"
            r"(?:\s+\S+){0,3}\s+(?:checkpoint|build|release|weights|model)\b|"
            r"\bcheckpoint\s+\d{4}\b",
            why,
        )
    )


def _capability_route_or_duplicate(
    candidate: Mapping[str, Any],
    live_matches: Sequence[RecipeArm],
    archived_matches: Sequence[RecipeArm],
    *,
    why: str,
) -> ScreenVerdict | None:
    """Classify a feature candidate against matched capabilities."""
    cap = capability_of_candidate(candidate)
    model_repo = str(candidate.get("model_repo") or "").strip()
    all_live_caps = [capability_of_arm(arm) for arm in live_matches]
    new_vector = any(
        (
            cap.vector_repo
            and arm.vector_repo
            and cap.vector_repo != arm.vector_repo
        )
        or (
            cap.vector_label
            and arm.vector_label
            and cap.vector_label != arm.vector_label
        )
        or (
            cap.vector_revision
            and arm.vector_revision
            and cap.vector_revision != arm.vector_revision
        )
        for arm in all_live_caps
    ) if live_matches else False
    new_checkpoint = any(
        cap.checkpoint and arm.checkpoint and cap.checkpoint != arm.checkpoint
        for arm in all_live_caps
    ) if live_matches else False
    if live_matches:
        paths = ", ".join(arm.path for arm in sorted(live_matches, key=lambda a: a.path))
        claims_vector = _why_claims_vector(why)
        claims_checkpoint = _why_claims_checkpoint(why)
        unverified: list[str] = []
        if claims_vector and not new_vector:
            unverified.append("vector")
        if claims_checkpoint and not new_checkpoint:
            unverified.append("checkpoint")
        if unverified:
            return ScreenVerdict(
                reason="duplicate_capability",
                detail=(
                    f"same model+vector steering capability already ships in {paths}; "
                    f"why_not_duplicate claims a new {' and '.join(unverified)} that the "
                    "candidate facts do not prove"
                ),
            )
        if not new_vector and not new_checkpoint:
            if model_repo and _why_mentions_runtime(candidate, why):
                return ScreenVerdict(
                    reason="owner_gate_required",
                    detail=(
                        f"same model+vector capability already ships in {paths}; "
                        f"runtime route {candidate.get('runtime_name') or 'unspecified'} "
                        "needs owner approval"
                    ),
                )
            return ScreenVerdict(
                reason="duplicate_capability",
                detail=f"same model+vector steering capability already ships in {paths}",
            )
    if archived_matches:
        paths = ", ".join(
            arm.path for arm in sorted(archived_matches, key=lambda a: a.path)
        )
        return ScreenVerdict(
            reason="deprecated_attic",
            detail=f"same model+vector steering capability is retired in {paths}",
        )
    return None


def screen_candidate(
    candidate: Mapping[str, Any],
    *,
    arms: Iterable[RecipeArm],
    items: Iterable[Item] = (),
    census: Mapping[str, Any] | None = None,
    quality: Mapping[str, Any] | None = None,
    refused: Iterable[str] = (),
) -> ScreenVerdict:
    """Return the first deterministic reason this candidate must not be queued.

    ``refused`` carries the keys of candidates a previous screen refused for good;
    an identical card is never re-offered.
    """
    arms = list(arms)
    items = list(items)
    keys = _candidate_keys(candidate)
    model_repo = str(candidate.get("model_repo") or "").strip()
    live = [arm for arm in arms if not arm.archived]
    archived = [arm for arm in arms if arm.archived]

    refused_keys = {str(key) for key in refused if str(key)}
    if keys & refused_keys:
        return ScreenVerdict(
            reason="previously_refused",
            detail="an earlier screen refused this candidate for good",
        )

    why = str(candidate.get("why_not_duplicate") or "").strip()
    feature = is_feature_candidate(candidate)
    capability_cleared = False
    if feature:
        cap = capability_of_candidate(candidate)
        identity_checkpoints: set[str] = set()
        repo_checkpoint = checkpoint_token(str(candidate.get("model_repo") or ""))
        if repo_checkpoint:
            identity_checkpoints.add(repo_checkpoint)
        for key in ("title", "rationale"):
            identity_checkpoints.update(
                checkpoints_in_text(str(candidate.get(key) or ""))
            )
        if len(identity_checkpoints) > 1:
            return ScreenVerdict(
                reason="identity_required",
                detail=(
                    "feature/runtime candidate names multiple checkpoints: "
                    + ", ".join(sorted(identity_checkpoints))
                ),
            )
        explicit_vector = str(candidate.get("vector_repo") or "").strip().lower()
        url_vectors: set[str] = set()
        for url in http_urls(candidate.get("source_urls")):
            match = re.search(
                r"huggingface\.co/([a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*)",
                str(url).lower(),
            )
            if match and re.search(
                r"glp|weightless|steer|abliterated", match.group(1).rsplit("/", 1)[-1]
            ):
                url_vectors.add(match.group(1))
        if explicit_vector:
            url_vectors = {repo for repo in url_vectors if repo != explicit_vector}
        if len(url_vectors) > 1:
            return ScreenVerdict(
                reason="identity_required",
                detail=(
                    "feature/runtime candidate names multiple vector repos: "
                    + ", ".join(sorted(url_vectors))
                ),
            )
        missing: list[str] = []
        if not cap.feature:
            missing.append("feature")
        if not cap.model_family or not (cap.checkpoint or model_repo):
            missing.append("model")
        if not (cap.vector_repo or cap.vector_label):
            missing.append("vector")
        if not cap.runtime:
            missing.append("runtime")
        if missing:
            return ScreenVerdict(
                reason="identity_required",
                detail=(
                    "a feature/runtime candidate needs structured capability identity; "
                    f"missing: {', '.join(missing)}"
                ),
            )
        live_caps = [
            arm for arm in live if capabilities_overlap(cap, capability_of_arm(arm))
        ]
        archived_caps = [
            arm for arm in archived if capabilities_overlap(cap, capability_of_arm(arm))
        ]
        item_caps = [
            item
            for item in items
            if item.stage not in TERMINAL_STAGES
            and capabilities_overlap(cap, capability_of_candidate(_item_candidate(item)))
        ]
        if item_caps:
            return ScreenVerdict(
                reason="in_pipeline",
                detail=(
                    "same steering capability already in the pipeline: "
                    + ", ".join(sorted(item.id for item in item_caps))
                ),
            )
        cap_verdict = _capability_route_or_duplicate(
            candidate, live_caps, archived_caps, why=why
        )
        if cap_verdict is not None:
            return cap_verdict
        capability_cleared = True

    # Non-feature candidates compare all their identity keys; a feature card
    # that proved a genuinely new model+vector capability skips exact model keys.
    if not capability_cleared:
        for arm in live:
            if keys & _arm_keys(arm):
                return ScreenVerdict(
                    reason="already_published", detail=f"live recipe: {arm.path}"
                )

    for item in items:
        if item.stage in TERMINAL_STAGES:
            continue
        if keys & _item_keys(item):
            return ScreenVerdict(
                reason="in_pipeline",
                detail=f"item {item.id} is at {item.stage.value}/{item.status.value}",
            )

    family_matches = match_candidate(candidate, live)
    family_arm = family_matches[0] if family_matches else None
    why_unverified = False
    runtime_route_only = False
    if family_arm is not None:
        if not why:
            if not capability_cleared:
                return ScreenVerdict(
                    reason="already_published", detail=f"already ships in {family_arm.path}"
                )
        else:
            delta_ok, missing_delta = why_delta_status(candidate, family_matches)
            if not delta_ok:
                why_unverified = True
            else:
                dims_per_match = [
                    delta_dimensions(candidate, arm) for arm in family_matches
                ]
                if dims_per_match and all(
                    dims and dims <= {"runtime"} for dims in dims_per_match
                ):
                    runtime_route_only = True

    variant = _candidate_variant(candidate)
    if variant is not None:
        for arm in live:
            if _arm_variant(arm) == variant:
                return ScreenVerdict(
                    reason="duplicate_variant",
                    detail=f"same family/size/quant/runtime as {arm.path}",
                )
        for item in items:
            if item.stage in TERMINAL_STAGES or not _item_in_pipeline(item):
                continue
            if _item_variant(item) == variant:
                return ScreenVerdict(
                    reason="duplicate_variant",
                    detail=f"same family/size/quant/runtime as item {item.id}",
                )

    if _RING_RE.search(_candidate_text(candidate)):
        return ScreenVerdict(
            reason="ring_topology",
            detail="needs a switchless/ring interconnect; WOPR is a switched 200 GbE CX7 fabric",
        )

    stated = _stated_tp(candidate)
    params = _parameter_count(candidate)
    computed = minimum_tp_nodes(params) if params else 0
    required = max(stated, computed)
    if required > FLEET_MAX_TP_NODES:
        if computed >= stated:
            detail = (
                f"{params:g} params at {FOUR_BIT_BYTES_PER_PARAM} B/param = "
                f"{params * FOUR_BIT_BYTES_PER_PARAM / _GIB:.1f} GiB; x{RUNTIME_OVERHEAD_FACTOR} "
                f"overhead = {params * FOUR_BIT_BYTES_PER_PARAM / _GIB * RUNTIME_OVERHEAD_FACTOR:.1f} GiB; "
                f"/ {FLEET_USABLE_GIB_PER_NODE} GiB/node = {required} nodes > {FLEET_MAX_TP_NODES}"
            )
        else:
            detail = f"model states TP={stated} (> {FLEET_MAX_TP_NODES} nodes)"
        return ScreenVerdict(reason="exceeds_tp6", detail=detail)

    name = str(candidate.get("title") or "") or model_repo
    parts, family, version = _parse_family(name)
    if family and version is not None:
        newer: list[tuple[tuple[int, ...], str, str]] = []
        for arm in live:
            _, arm_family, arm_version = _parse_family(strip_org(arm.model))
            if not arm_family or arm_version is None or arm_family != family:
                continue
            if arm_version > version:
                newer.append((arm_version, arm.path, arm.model))
        if newer:
            newest_version = max(row[0] for row in newer)
            _, path, model = min(
                (row for row in newer if row[0] == newest_version), key=lambda row: row[1]
            )
            successor = _successor_name(parts, newest_version)
            return ScreenVerdict(
                reason="superseded_by",
                detail=f"superseded_by {successor} (existing: {model})",
            )

    signals = {
        str(signal.get("code"))
        for signal in (quality or {}).get("signals") or []
        if isinstance(signal, Mapping)
    }
    if (quality or {}).get("band") == "suppressed":
        return ScreenVerdict(
            reason="low_confidence",
            detail="score "
            f"{(quality or {}).get('score')} suppressed: {', '.join(sorted(signals))}",
        )
    if family_arm is not None:
        checkpoint = _checkpoint_token(candidate.get("model_repo")) or _checkpoint_token(name)
        shipped_arms = [
            (_checkpoint_token(arm.model), arm)
            for arm in family_matches
            if _checkpoint_token(arm.model) is not None
        ]
        if checkpoint is not None and shipped_arms:
            newest_checkpoint = max(row[0] for row in shipped_arms if row[0] is not None)
            if checkpoint > newest_checkpoint:
                newest_arm = min(
                    (arm for point, arm in shipped_arms if point == newest_checkpoint),
                    key=lambda arm: arm.path,
                )
                return ScreenVerdict(
                    reason="supersede_required",
                    detail=(
                        f"checkpoint {checkpoint} is newer than {newest_arm.path}; "
                        "an accepted supersedes link is required"
                    ),
                )
    if signals & EVIDENCE_SIGNALS:
        if family_arm is not None:
            return ScreenVerdict(
                reason="existing_better",
                detail=(
                    f"{family_arm.path} already ships this family and the candidate "
                    f"does not prove it is better: {', '.join(sorted(signals & EVIDENCE_SIGNALS))}"
                ),
            )
    if why_unverified and family_arm is not None:
        paths = ", ".join(
            arm.path for arm in sorted(family_matches, key=lambda a: a.path)
        )
        return ScreenVerdict(
            reason="already_published",
            detail=(
                f"already ships in {family_arm.path}; why_not_duplicate proves no "
                f"new vector/checkpoint/quant/route against {paths}"
            ),
        )
    if runtime_route_only and family_arm is not None:
        paths = ", ".join(
            arm.path for arm in sorted(family_matches, key=lambda a: a.path)
        )
        if _why_mentions_runtime(candidate, why):
            return ScreenVerdict(
                reason="owner_gate_required",
                detail=(
                    f"same model capability already ships in {paths}; runtime route "
                    f"{candidate.get('runtime_name') or 'unspecified'} needs owner approval"
                ),
            )
        return ScreenVerdict(
            reason="already_published",
            detail=f"already ships in {family_arm.path}; only runtime differs",
        )

    candidate_family = normalize_family(name)
    live_families = {arm.family for arm in live if arm.family}
    for arm in archived:
        if not capability_cleared and keys & _arm_keys(arm):
            return ScreenVerdict(reason="deprecated_attic", detail=f"retired arm: {arm.path}")
        if (
            not capability_cleared
            and candidate_family
            and arm.family == candidate_family
            and candidate_family not in live_families
        ):
            return ScreenVerdict(reason="deprecated_attic", detail=f"only variant is retired: {arm.path}")

    return ScreenVerdict(accepted=True)


def _card_source(card: Any) -> str:
    if isinstance(card, Item):
        return card.source.value
    if isinstance(card, Mapping):
        return str(card.get("source") or ItemSource.DISCOVERY.value).strip().lower()
    return ""


def _card_recipe_path(card: Any) -> str:
    if isinstance(card, Item):
        return str(card.recipe_path or "").strip()
    if isinstance(card, Mapping):
        return str(card.get("recipe_path") or "").strip()
    return ""


def validate_supersede(
    link: Any,
    *,
    card: Any,
    repo_dir: Path,
    arms: Iterable[RecipeArm] | None = None,
    items: Iterable[Item] = (),
) -> SupersedeVerdict:
    """Check a Discovery card's ``supersedes`` link against the tree and the queue.

    First match wins. Only a live recipe that declares the exact served model
    name may be superseded, and only one non-terminal card may claim it.
    """
    if not isinstance(link, Mapping):
        return SupersedeVerdict(reason="malformed", detail="supersedes must be an object")
    path = link.get("recipe_path")
    served = link.get("served_model_name")
    if (
        not isinstance(path, str)
        or not path.strip()
        or not isinstance(served, str)
        or not served.strip()
    ):
        return SupersedeVerdict(
            reason="malformed",
            detail="supersedes needs a non-empty recipe_path and served_model_name",
        )
    path = path.strip()
    served = served.strip()
    if not str(link.get("why") or "").strip():
        return SupersedeVerdict(
            reason="missing_reason", detail=f"{path}: supersedes carries no why"
        )
    source = _card_source(card)
    if source != ItemSource.DISCOVERY.value:
        return SupersedeVerdict(
            reason="wrong_card_kind",
            detail=(
                "only Discovery cards may supersede a recipe; this card is "
                f"{source or 'unknown'}"
            ),
        )
    if path == _card_recipe_path(card):
        return SupersedeVerdict(
            reason="same_path", detail=f"supersedes names the card's own path: {path}"
        )
    arms = list(arms) if arms is not None else scan_recipe_arms(repo_dir)
    target = next((arm for arm in arms if arm.path == path), None)
    if target is None and not (Path(repo_dir) / path).is_file():
        return SupersedeVerdict(reason="missing_recipe", detail=f"no tracked recipe at {path}")
    if target is not None and target.archived:
        return SupersedeVerdict(
            reason="retired_only",
            detail=f"{path} is retired in attic/; a retired arm is not superseded again",
        )
    if target is None or not target.served:
        return SupersedeVerdict(
            reason="no_served_id", detail=f"{path} declares no served model name"
        )
    if served != target.served:
        return SupersedeVerdict(
            reason="served_mismatch",
            detail=f"{path} serves {target.served!r}, not {served!r}",
        )
    for item in items:
        if item.stage in TERMINAL_STAGES:
            continue
        claim = item.spec.get("supersedes") if isinstance(item.spec, dict) else None
        if isinstance(claim, Mapping) and str(claim.get("recipe_path") or "").strip() == path:
            return SupersedeVerdict(
                reason="claimed_elsewhere",
                detail=f"item {item.id} already supersedes {path}",
            )
    return SupersedeVerdict(accepted=True)

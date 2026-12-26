# SPDX-License-Identifier: AGPL-3.0-or-later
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

# Feature/runtime capability identity: weightless steering, GLP vectors and
# their plugins. A feature card without these facts is not a new model arm.
_FEATURE_RE = re.compile(
    r"weightless|steer(?:ing)?\b|abliterat|\bglp\b|projective\s+refusal|refusal[- ]steer",
    re.IGNORECASE,
)
_REPO_RE = re.compile(
    r"(?i)\b([a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*"
    r"(?:glp|weightless|abliterated|steer)[a-z0-9._-]*)"
)
_GLP_LABEL_RE = re.compile(r"(?i)\bglp[-_\s]?(?:l)?(\d+)\b")
_GLP_VERSION_RE = re.compile(r"(?i)\bglp[-_\s]?v(\d+(?:\.\d+)?)\b")
_ENV_VALUE_RE = re.compile(r"(?m)^[ \t]*([A-Z][A-Z0-9_]*):[ \t]*['\"]?([^'\"\s#]+)")
_DIST_ENTRY_RE = re.compile(
    r"(?m)^[ \t]*-[ \t]*name:[ \t]*['\"]?([^'\"\s#]+)"
)
_REVISION_LINE_RE = re.compile(r"(?m)^[ \t]*revision:[ \t]*['\"]?([^'\"\s#]+)")
_PLUGIN_REPO_RE = re.compile(
    r"(?i)\b((?:[a-z0-9][a-z0-9._-]*/)?weightless)\b"
)
_PLUGIN_REV_RE = re.compile(
    r"(?i)weightless(?:\.git)?[@\s](?:at\s+|commit\s+)?([0-9a-f]{6,40})\b"
)


@dataclass(frozen=True)
class CapabilityIdentity:
    """The normalized feature identity of one arm or Discovery candidate."""

    feature: str = ""
    model_family: str = ""
    checkpoint: str = ""
    vector_repo: str = ""
    vector_revision: str = ""
    vector_label: str = ""
    plugin: str = ""
    runtime: str = ""
    quant: str = ""

    @property
    def present(self) -> bool:
        return bool(self.feature or self.vector_repo or self.vector_label or self.plugin)


def checkpoint_token(value: Any) -> str:
    """The trailing 4-digit checkpoint token of a model repo or name, else ``''``."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    number = text.rsplit("/", 1)[-1].strip().strip("'\"")
    match = re.search(r"[-_.](\d{4})$", number)
    return match.group(1) if match else ""


def checkpoints_in_text(value: Any) -> frozenset[str]:
    """Checkpoint tokens from model-like words in prose (``...-1214``)."""
    text = str(value or "").lower()
    found: set[str] = set()
    for raw in text.split():
        token = raw.strip(".,;:()[]{}'\"")
        for part in token.split("/"):
            for index, char in enumerate(part):
                if char not in "-_.":
                    continue
                chunk = part[index + 1 : index + 5]
                if len(chunk) != 4 or not chunk.isdigit():
                    continue
                if chunk.startswith("20"):
                    continue
                if index + 5 < len(part) and part[index + 5].isalnum():
                    continue
                if index > 0 and (part[index - 1].isalnum() or part[index - 1] == "_"):
                    found.add(chunk)
    return frozenset(found)


def glp_label_in_text(value: Any) -> str:
    """The GLP vector label named in text (``GLP-L40`` -> ``glp-40``)."""
    text = str(value or "")
    match = _GLP_LABEL_RE.search(text)
    if match:
        return f"glp-{match.group(1)}"
    match = _GLP_VERSION_RE.search(text)
    if match:
        return f"glp-v{match.group(1)}"
    return ""


def _distribution_revisions(text: str) -> list[tuple[str, str]]:
    """``(repo, revision)`` pairs from simple distribution-config list entries."""
    rows: list[tuple[str, str]] = []
    for entry in _DIST_ENTRY_RE.finditer(text):
        repo = entry.group(1).strip()
        tail = text[entry.end() : entry.end() + 500]
        stop = _DIST_ENTRY_RE.search(tail)
        if stop:
            tail = tail[: stop.start()]
        revision = _REVISION_LINE_RE.search(tail)
        rows.append((repo.lower(), revision.group(1).strip() if revision else ""))
    return rows


def capability_from_text(text: str) -> dict[str, Any]:
    """Extract feature/model/vector/plugin/runtime facts from recipe or prose text."""
    body = str(text or "")
    env = {
        str(match.group(1)).upper(): match.group(2)
        for match in _ENV_VALUE_RE.finditer(body)
    }
    low = body.lower()
    feature = ""
    if "weightless" in low or "WEIGHTLESS_STEER" in env or "steered_model_name" in low:
        feature = "weightless"
    elif _FEATURE_RE.search(body):
        feature = "steering"

    distribution = _distribution_revisions(body)
    glp_repos = [
        repo
        for repo, _rev in distribution
        if "glp" in repo.rsplit("/", 1)[-1].lower()
    ]
    vector_repo = str(env.get("GLP_REPO") or "").strip().lower()
    vector_revision = str(env.get("GLP_REVISION") or "").strip().lower()
    if not vector_repo:
        candidates = glp_repos or [
            repo
            for repo, _rev in distribution
            if "abliterated" in repo or "steer" in repo
        ]
        if candidates:
            vector_repo = candidates[0]
    if vector_repo and not vector_revision:
        vector_revision = next(
            (rev.lower() for repo, rev in distribution if repo == vector_repo and rev),
            "",
        )
    if not vector_repo:
        matches = [
            match.group(1).lower()
            for match in _REPO_RE.finditer(body)
            if any(
                word in match.group(1).lower()
                for word in ("glp", "abliterated", "steer", "weightless")
            )
        ]
        # A GLP vector repo outranks a plugin repo (msuiche/weightless).
        preferred = [repo for repo in matches if "glp" in repo.rsplit("/", 1)[-1].lower()]
        if preferred:
            vector_repo = preferred[0]
        elif matches:
            non_plugin = [repo for repo in matches if not repo.endswith("weightless")]
            vector_repo = non_plugin[0] if non_plugin else ""
    raw_label_source = vector_repo or env.get("GLP_FILE", "") or body
    vector_label = glp_label_in_text(raw_label_source)
    if not vector_label:
        vector_label = glp_label_in_text(env.get("GLP_FILE", ""))
    if not vector_label and not vector_repo:
        vector_label = glp_label_in_text(body)
    plugin = ""
    plugin_match = _PLUGIN_REPO_RE.search(body)
    if plugin_match:
        repo = plugin_match.group(1).lower()
        plugin = repo
        rev_match = _PLUGIN_REV_RE.search(body)
        if rev_match:
            plugin = f"{repo}@{rev_match.group(1).lower()}"
    return {
        "feature": feature,
        "weightless": feature == "weightless",
        "steering": feature in {"weightless", "steering"},
        "glp": bool(vector_repo or vector_label or "glp" in low),
        "vector_repo": vector_repo,
        "vector_revision": vector_revision,
        "vector_label": vector_label,
        "plugin": plugin,
    }


def capability_of_arm(arm: "RecipeArm") -> CapabilityIdentity:
    feature = "weightless" if arm.weightless else ("steering" if arm.steering else "")
    return CapabilityIdentity(
        feature=feature,
        model_family=arm.family,
        checkpoint=arm.checkpoint or checkpoint_token(arm.model),
        vector_repo=arm.vector_repo,
        vector_revision=arm.vector_revision,
        vector_label=arm.vector_label,
        plugin=arm.plugin,
        runtime=normalize_runtime(arm.runtime),
        quant=normalize_quant(arm.quant),
    )


def _candidate_corpus(candidate: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "title",
        "model_repo",
        "model_revision",
        "rationale",
        "why_not_duplicate",
        "existing_recipe",
        "vector_repo",
        "vector_revision",
        "glp_vector",
        "capability",
        "plugin",
    ):
        value = candidate.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value)
    urls = candidate.get("source_urls")
    if isinstance(urls, (list, tuple)):
        parts.extend(str(url) for url in urls if isinstance(url, str))
    return " ".join(parts)


def capability_of_candidate(candidate: Mapping[str, Any]) -> CapabilityIdentity:
    corpus = _candidate_corpus(candidate)
    extracted = capability_from_text(corpus)
    explicit_feature = str(candidate.get("capability") or "").strip().lower()
    if explicit_feature:
        feature = (
            "weightless"
            if "weightless" in explicit_feature
            else ("steering" if _FEATURE_RE.search(explicit_feature) else extracted["feature"])
        )
        extracted["feature"] = feature
        extracted["weightless"] = feature == "weightless"
        extracted["steering"] = feature in {"weightless", "steering"}
    repo = str(candidate.get("model_repo") or "").strip().lower()
    family = normalize_family(repo) if repo else ""
    checkpoint = checkpoint_token(repo)
    if not family:
        # Derive a model identity from a model-like title/rationale word.
        for value in (
            candidate.get("title"),
            candidate.get("rationale"),
            candidate.get("existing_recipe"),
        ):
            for raw in re.split(r"[\s,;:()\[\]{}\"']+", str(value or "")):
                token = raw.strip()
                if (
                    "-" in token
                    and re.search(r"[A-Za-z]", token)
                    and re.search(r"\d", token)
                    and not _FEATURE_RE.search(token)
                    and not re.search(r"(?i)^(?:mods|recipes|attic)/", token)
                ):
                    candidate_family = normalize_family(token)
                    if candidate_family:
                        family = candidate_family
                        checkpoint = checkpoint or checkpoint_token(token) or next(
                            iter(checkpoints_in_text(token)), ""
                        )
                        break
            if family:
                break
    if not checkpoint:
        checkpoint = next(iter(_candidate_checkpoints(candidate)), "")
    if not family and candidate.get("model_repo"):
        family = normalize_family(str(candidate.get("model_repo")))
    vector_repo = str(candidate.get("vector_repo") or "").strip().lower()
    if not vector_repo:
        url_repos: list[str] = []
        urls = candidate.get("source_urls")
        if isinstance(urls, (list, tuple)):
            for url in urls:
                text = str(url or "").strip().lower()
                match = re.search(
                    r"huggingface\.co/([a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*)",
                    text,
                )
                if match:
                    url_repos.append(match.group(1))
        glp_urls = [repo for repo in url_repos if "glp" in repo.rsplit("/", 1)[-1]]
        if glp_urls:
            vector_repo = glp_urls[0]
    if not vector_repo:
        vector_repo = str(extracted["vector_repo"] or "").strip().lower()
    vector_revision = str(
        candidate.get("vector_revision") or extracted["vector_revision"] or ""
    ).strip().lower()
    if vector_repo and not vector_revision:
        # Allow an explicit repo@revision spelling in prose or a source URL.
        match = re.search(
            re.escape(vector_repo) + r"@([0-9a-f]{6,40})", corpus.lower()
        )
        if match:
            vector_revision = match.group(1)
    vector_label = extracted["vector_label"]
    if vector_repo:
        repo_label = glp_label_in_text(vector_repo)
        if repo_label:
            vector_label = repo_label
    plugin = str(candidate.get("plugin") or extracted["plugin"] or "").strip().lower()
    return CapabilityIdentity(
        feature=str(extracted["feature"] or ""),
        model_family=family,
        checkpoint=checkpoint,
        vector_repo=vector_repo,
        vector_revision=vector_revision,
        vector_label=vector_label,
        plugin=plugin,
        runtime=normalize_runtime(str(candidate.get("runtime_name") or "")),
        quant=normalize_quant(str(candidate.get("quantization") or "")),
    )


def _candidate_checkpoints(candidate: Mapping[str, Any]) -> frozenset[str]:
    values = [
        str(candidate.get(key) or "")
        for key in ("model_repo", "title", "rationale", "existing_recipe")
    ]
    urls = candidate.get("source_urls")
    if isinstance(urls, (list, tuple)):
        values.extend(str(url) for url in urls if isinstance(url, str))
    return frozenset().union(*(checkpoints_in_text(value) for value in values))


def is_feature_candidate(candidate: Mapping[str, Any]) -> bool:
    """A feature/runtime card naming steering, weightless, GLP or a plugin."""
    corpus = _candidate_corpus(candidate)
    if _FEATURE_RE.search(corpus):
        return True
    if any(
        str(candidate.get(key) or "").strip()
        for key in ("vector_repo", "vector_revision", "glp_vector", "plugin")
    ):
        return True
    capability = str(candidate.get("capability") or "").strip().lower()
    return bool(capability and capability not in {"model", "runtime", "other"})


def capabilities_overlap(candidate: CapabilityIdentity, arm: CapabilityIdentity) -> bool:
    """Whether two identities name the same model+vector steering capability."""
    if not candidate.present or not arm.present:
        return False
    if not candidate.feature or not arm.feature:
        return False
    if candidate.feature != arm.feature and "weightless" not in {
        candidate.feature,
        arm.feature,
    }:
        return False
    if not candidate.model_family or not arm.model_family:
        return False
    if candidate.model_family != arm.model_family:
        return False
    if candidate.checkpoint and arm.checkpoint and candidate.checkpoint != arm.checkpoint:
        return False
    vector_identity = bool(
        candidate.vector_repo
        or candidate.vector_label
        or arm.vector_repo
        or arm.vector_label
    )
    if not vector_identity:
        return False
    if candidate.vector_repo and arm.vector_repo:
        if candidate.vector_repo != arm.vector_repo:
            return False
    elif candidate.vector_label and arm.vector_label:
        if candidate.vector_label != arm.vector_label:
            return False
    if candidate.vector_revision and arm.vector_revision:
        if candidate.vector_revision != arm.vector_revision:
            return False
    return True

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
    checkpoint: str = ""
    steering: bool = False
    weightless: bool = False
    glp: bool = False
    vector_repo: str = ""
    vector_revision: str = ""
    vector_label: str = ""
    plugin: str = ""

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
    capability = capability_from_text(body)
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
        "checkpoint": checkpoint_token(model),
        "steering": capability["steering"],
        "weightless": capability["weightless"],
        "glp": capability["glp"],
        "vector_repo": capability["vector_repo"],
        "vector_revision": capability["vector_revision"],
        "vector_label": capability["vector_label"],
        "plugin": capability["plugin"],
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
                    checkpoint=facts["checkpoint"],
                    steering=bool(facts["steering"]),
                    weightless=bool(facts["weightless"]),
                    glp=bool(facts["glp"]),
                    vector_repo=str(facts["vector_repo"] or ""),
                    vector_revision=str(facts["vector_revision"] or ""),
                    vector_label=str(facts["vector_label"] or ""),
                    plugin=str(facts["plugin"] or ""),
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

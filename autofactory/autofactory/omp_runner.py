"""Stage-scoped stateless ``omp`` runner with strict JSON schema validation.

Every cognitive stage invokes ``omp -p --mode=json --no-context-files
--no-extensions --no-skills --no-tools --tools <allowlist> --max-cost <usd>
--max-time <sec>`` in an isolated working directory, hands the stage prompt over
on stdin (an argv prompt can outgrow ARG_MAX), persists full JSONL
session transcripts and spend metrics, and validates the extracted JSON
payload strictly against its stage contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any, Callable

from .config import OMP_STAGE_DEFAULTS
from .containerbuild import _PACKAGE_RE as CONTAINER_PACKAGE_RE, parse_image_ref
from .models import VALID_NODE_COSTS


PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

# A turn stopped at its wall clock leaves no assistant answer. One resumed,
# tool-free turn turns the evidence already gathered into the stage's JSON.
FINISH_TURN_MAX_TIME_S = 180
FINISH_PROMPT = (
    "This stage turn was stopped at its wall-clock limit before you produced an answer. "
    "Do not call tools. Using only the evidence you already gathered, emit the final JSON "
    "object the stage contract requires now: JSON only, no prose outside the object."
)

# A stage child inherits the operator's own omp config, including its bash
# interceptor, which refuses the read/grep calls the stage prompts teach, and
# its advisor runtime, whose second model spends the stage's --max-cost on
# headless one-shot turns.  The overlay disables exactly those two settings for
# the child and leaves everything else inherited; stage payloads are validated
# either way.
STAGE_CONFIG_NAME = "stage-config.yml"
STAGE_CONFIG_TEXT = "bashInterceptor:\n  enabled: false\nadvisor:\n  enabled: false\n"


def stage_config_overlay(session_dir: Path) -> Path:
    """Write the stage-only omp config overlay and return its path."""
    path = Path(session_dir) / STAGE_CONFIG_NAME
    path.write_text(STAGE_CONFIG_TEXT, encoding="utf-8")
    return path


class OmpRunnerError(Exception):
    """Base error for ``omp`` execution or output validation failures."""


class OmpSchemaError(OmpRunnerError):
    """Raised when the agent output fails strict stage JSON validation."""


@dataclass(frozen=True)
class OmpStageSpec:
    """Budget, tool allowlist, model role, and prompt template for one stage."""

    stage: str
    prompt_file: str
    tools: tuple[str, ...]
    max_cost_usd: float
    max_time_s: int
    model: str = ""


# Stage turns run with --no-tools, which is the flag that actually restricts
# tools: MCP, extension, and custom tools load regardless of --tools unless it
# is set. --tools then names the built-ins; unknown names make omp exit.
def _stage_spec(
    stage: str, prompt_file: str, tools: tuple[str, ...], *, model: str = ""
) -> OmpStageSpec:
    max_cost_usd, max_time_s = OMP_STAGE_DEFAULTS[stage]
    return OmpStageSpec(
        stage=stage,
        prompt_file=prompt_file,
        tools=tools,
        max_cost_usd=max_cost_usd,
        max_time_s=max_time_s,
        model=model,
    )


DEFAULT_STAGE_SPECS: dict[str, OmpStageSpec] = {
    "discovery": _stage_spec("discovery", "discovery.md", ("read", "web_search")),
    "fit": _stage_spec("fit", "fit.md", ("read", "web_search")),
    "preprod": _stage_spec(
        "preprod", "preprod.md", ("read", "write", "edit", "grep", "find", "bash")
    ),
    "inclusion": _stage_spec("inclusion", "inclusion.md", ("read", "grep", "find")),
    "troubleshooting": _stage_spec(
        "troubleshooting", "troubleshooting.md", ("read", "grep", "find")
    ),
    # Backlog plans routine maintenance, so it can locate the pin/Dockerfile a
    # plan will edit; authoring is where the edit and validation happen.
    "backlog": _stage_spec(
        "backlog", "support-backlog.md", ("read", "web_search", "grep", "find")
    ),
    "researching": _stage_spec(
        "researching",
        "support-researching.md",
        ("read", "web_search", "grep", "find"),
    ),
    "authoring": _stage_spec(
        "authoring",
        "support-authoring.md",
        ("read", "write", "edit", "grep", "find", "bash"),
    ),
    "verifying": _stage_spec(
        "verifying", "support-verifying.md", ("read", "grep", "find", "bash")
    ),
    # Reports what the deterministic census found; it may read a nominated URL.
    "updates": _stage_spec("updates", "updates.md", ("read", "web_search")),
    # Reads the pass's findings and may only name a closed repair or decline.
    "watch": _stage_spec("watch", "watch.md", ("read", "grep", "find")),
    "resolver": _stage_spec(
        "resolver",
        "resolver.md",
        ("read", "grep", "find", "bash", "edit", "write"),
    ),
    "resolver_review": _stage_spec(
        "resolver_review", "resolver-review.md", ("read", "grep", "find", "bash")
    ),
    # Read-only review of one Discovery card: no writes, no bash.
    "discovery_review": _stage_spec(
        "discovery_review", "discovery-review.md", ("read", "grep", "find", "web_search")
    ),
    # One adjudication of a deterministic screen refusal; the card, the fired
    # signals and the family's shipped arms are inline, so it may only read.
    "discovery_screen_review": _stage_spec(
        "discovery_screen_review", "discovery_review.md", ("read",)
    ),
}


@dataclass(frozen=True)
class OmpRunResult:
    """Structured result of one bounded ``omp`` stage turn."""

    ok: bool
    stage: str
    returncode: int | None
    payload: dict[str, Any] = field(default_factory=dict)
    raw_text: str = ""
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    provider: str = ""
    session_id: str = ""
    transcript_path: str = ""
    error_class: str = ""
    error_detail: str = ""
    command: tuple[str, ...] = ()
    truncations: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stage": self.stage,
            "returncode": self.returncode,
            "payload": self.payload,
            "cost_usd": round(self.cost_usd, 6),
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "model": self.model,
            "provider": self.provider,
            "session_id": self.session_id,
            "transcript_path": self.transcript_path,
            "error_class": self.error_class,
            "error_detail": self.error_detail,
            "truncations": list(self.truncations),
        }


def load_stage_prompt(stage: str) -> str:
    spec = DEFAULT_STAGE_SPECS.get(stage)
    if spec is None:
        raise OmpRunnerError(f"unknown omp stage: {stage!r}")
    path = PROMPTS_DIR / spec.prompt_file
    if not path.is_file():
        raise OmpRunnerError(f"missing stage prompt file: {path}")
    return path.read_text(encoding="utf-8")


def _extract_json_object(text: str) -> dict[str, Any]:
    """Extract a single JSON object from raw assistant text (plain or fenced)."""
    stripped = text.strip()
    if not stripped:
        raise OmpSchemaError("empty assistant response")
    # strict=False: a raw newline the model leaves unescaped inside a string must
    # not discard an otherwise complete payload (observed on deepseek-flash).
    # Try direct parse first.
    try:
        parsed = json.loads(stripped, strict=False)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    # Try ```json ... ``` fence.
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    for candidate in reversed(fenced):
        try:
            parsed = json.loads(candidate, strict=False)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    # Fallback: take the first complete JSON object in the text; a second object
    # or trailing prose must not poison an otherwise valid payload.
    decoder = json.JSONDecoder(strict=False)
    for match in re.finditer(r"\{", stripped):
        try:
            parsed, _ = decoder.raw_decode(stripped, match.start())
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise OmpSchemaError("no JSON object found in assistant response")


def _json_object_or_none(text: str) -> dict[str, Any] | None:
    """The payload in ``text``, or ``None`` when the turn produced no JSON object."""
    try:
        return _extract_json_object(text)
    except OmpSchemaError:
        return None


TRUNCATION_MARKER = "…[truncated]"
# Free-text support fields and the caps the stage contracts already enforce.
# The pre-pass runs before validation, so a verbose turn is shortened instead
# of failing the schema and burning a retry.
_SUPPORT_TEXT_LIMITS: dict[str, dict[tuple[str, ...], int]] = {
    "backlog": {("reason",): 500, ("plan",): 8000},
    "researching": {("findings",): 12000, ("conclusion",): 2000, ("reason",): 500},
    "authoring": {("summary",): 2000, ("reason",): 500},
    "verifying": {("reason",): 500, ("gate_outcome", "rationale"): 2000},
    "troubleshooting": {("reason",): 2000},
}
_SUPPORT_LIST_LIMITS: dict[str, dict[tuple[str, ...], int]] = {
    "backlog": {("acceptance",): 10, ("escalation", "options"): 10},
    "researching": {("sources",): 20, ("escalation", "options"): 10},
    "authoring": {("paths",): 50},
    "verifying": {("checks",): 20, ("escalation", "options"): 10},
}
_ESCALATION_STAGES = frozenset({"backlog", "researching", "verifying"})
_ESCALATION_KEYS = frozenset({"kind", "question", "options", "requirements"})
# A requirement's kind names the concrete step; the decision class follows it.
_REQUIREMENT_KINDS = frozenset(
    {
        "download",
        "build",
        "upload",
        "verify",
        "retry",
        "rerun",
        "boot",
        "spend",
        "money",
        "licence",
        "license",
        "external_access",
        "credentials",
        "deploy",
        "operational",
        "host",
        "constraint",
    }
)


def truncate_text(text: str, limit: int) -> tuple[str, bool]:
    """Cut ``text`` to ``limit`` at a sentence, then word, boundary (deterministic)."""
    if len(text) <= limit:
        return text, False
    budget = max(1, limit - len(TRUNCATION_MARKER))
    head = text[:budget]
    cut = 0
    for boundary in (". ", "! ", "? ", ".\n", "!\n", "?\n"):
        idx = head.rfind(boundary)
        if idx + 1 > cut:
            cut = idx + 1
    # Do not trade most of the budget for a single early sentence terminator.
    if cut < budget // 2:
        cut = max(head.rfind(" "), head.rfind("\n"))
    if cut <= 0:
        cut = budget
    kept = text[:cut].rstrip() + TRUNCATION_MARKER
    return (kept[:limit], True)


def _coerce_escalation(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep the escalation's contract keys and record the extras it carried.

    A stage that puts a deploy requirement beside an escalation's kind/question
    must not lose the whole escalation to a schema error; the extras are named
    in the truncation record so the drop is auditable.
    """
    value = payload.get("escalation")
    if not isinstance(value, dict):
        return []
    unknown = sorted(set(value) - _ESCALATION_KEYS)
    if not unknown:
        return []
    payload["escalation"] = {key: item for key, item in value.items() if key in _ESCALATION_KEYS}
    return [{"field": "escalation", "kind": "unknown-keys", "dropped_keys": unknown}]


def truncate_support_payload(
    stage: str, payload: Any
) -> tuple[Any, list[dict[str, Any]]]:
    """Shorten over-long free-text support fields in place, returning the records."""
    limits = _SUPPORT_TEXT_LIMITS.get(stage)
    if not isinstance(payload, dict) or not limits:
        return payload, []
    records: list[dict[str, Any]] = []
    for field_path, limit in limits.items():
        parent: Any = payload
        for key in field_path[:-1]:
            parent = parent.get(key) if isinstance(parent, dict) else None
        if not isinstance(parent, dict):
            continue
        value = parent.get(field_path[-1])
        if not isinstance(value, str):
            continue
        stripped = value.strip()
        if len(stripped) <= limit:
            continue
        kept, changed = truncate_text(stripped, limit)
        if changed:
            parent[field_path[-1]] = kept
            records.append(
                {
                    "field": ".".join(field_path),
                    "original_chars": len(stripped),
                    "kept_chars": len(kept),
                    "limit": limit,
                }
            )
    for field_path, limit in _SUPPORT_LIST_LIMITS.get(stage, {}).items():
        parent = payload
        for key in field_path[:-1]:
            parent = parent.get(key) if isinstance(parent, dict) else None
        if not isinstance(parent, dict):
            continue
        value = parent.get(field_path[-1])
        if not isinstance(value, list) or len(value) <= limit:
            continue
        parent[field_path[-1]] = value[:limit]
        records.append(
            {
                "field": ".".join(field_path),
                "kind": "list",
                "original_count": len(value),
                "kept_count": limit,
                "limit": limit,
            }
        )
    if stage in _ESCALATION_STAGES:
        records.extend(_coerce_escalation(payload))
    return payload, records


def validate_stage_payload(stage: str, payload: Any) -> dict[str, Any]:
    """Validate an ``omp`` JSON payload strictly against its stage contract."""
    if not isinstance(payload, dict):
        raise OmpSchemaError(f"{stage} payload must be a JSON object")

    if stage == "resolver":
        return _validate_resolver_payload(payload)
    if stage == "resolver_review":
        return _validate_resolver_review_payload(payload)
    if stage == "discovery_review":
        return _validate_discovery_review_payload(payload)
    if stage == "discovery_screen_review":
        return _validate_discovery_screen_review_payload(payload)

    if stage == "discovery":
        cands = payload.get("candidates")
        if not isinstance(cands, list):
            raise OmpSchemaError("discovery payload missing list field 'candidates'")
        for idx, c in enumerate(cands):
            if not isinstance(c, dict):
                raise OmpSchemaError(f"discovery candidates[{idx}] must be an object")
            for req in ("title", "kind", "rationale"):
                if not isinstance(c.get(req), str) or not c[req].strip():
                    raise OmpSchemaError(f"discovery candidates[{idx}] missing non-empty {req!r}")
            if c["kind"] not in {"model", "runtime", "combo", "repin", "maintenance"}:
                raise OmpSchemaError(f"discovery candidates[{idx}] invalid kind: {c['kind']!r}")
            repo = c.get("model_repo")
            if repo is not None and not isinstance(repo, str):
                raise OmpSchemaError(
                    f"discovery candidates[{idx}] invalid 'model_repo': {repo!r}"
                )
            if c["kind"] == "runtime":
                if not (repo or "").strip():
                    source_urls = c.get("source_urls")
                    if not isinstance(source_urls, list) or not any(
                        isinstance(u, str) and u.lower().startswith(("http://", "https://"))
                        for u in source_urls
                    ):
                        raise OmpSchemaError(
                            f"discovery candidates[{idx}] runtime with empty 'model_repo' "
                            "requires a http(s) 'source_urls' fallback identity"
                        )
            elif not (repo or "").strip():
                raise OmpSchemaError(f"discovery candidates[{idx}] missing non-empty 'model_repo'")
        return payload

    if stage == "updates":
        recs = payload.get("recommendations")
        if not isinstance(recs, list):
            raise OmpSchemaError("updates payload missing list field 'recommendations'")
        for idx, rec in enumerate(recs):
            if not isinstance(rec, dict):
                raise OmpSchemaError(f"updates recommendations[{idx}] must be an object")
            if not isinstance(rec.get("finding_id"), str) or not rec["finding_id"].strip():
                raise OmpSchemaError(
                    f"updates recommendations[{idx}] missing non-empty 'finding_id'")
            verdict = rec.get("recommendation")
            if verdict not in {"recommend", "decline"}:
                raise OmpSchemaError(
                    f"updates recommendations[{idx}] invalid 'recommendation': {verdict!r}")
            if not isinstance(rec.get("rationale"), str) or not rec["rationale"].strip():
                raise OmpSchemaError(
                    f"updates recommendations[{idx}] missing non-empty 'rationale'")
            if verdict == "decline" and (
                    not isinstance(rec.get("decline_reason"), str)
                    or not rec["decline_reason"].strip()):
                raise OmpSchemaError(
                    f"updates recommendations[{idx}] decline requires a 'decline_reason'")
            if verdict == "recommend":
                change = rec.get("proposed_change")
                if not (isinstance(change, str) and change.strip()) and not (
                        isinstance(change, dict) and change):
                    raise OmpSchemaError(
                        f"updates recommendations[{idx}] recommend requires a 'proposed_change'")
            if "update_kind" in rec and rec["update_kind"] not in {
                    "pin", "engine", "quant", "lint", "stale", "route"}:
                raise OmpSchemaError(
                    f"updates recommendations[{idx}] invalid 'update_kind': "
                    f"{rec['update_kind']!r}")
            urls = rec.get("evidence_urls")
            if urls is not None and (
                    not isinstance(urls, list)
                    or any(not isinstance(u, str) or not u.lower().startswith(("http://", "https://"))
                           for u in urls)):
                raise OmpSchemaError(
                    f"updates recommendations[{idx}] 'evidence_urls' must be http(s) URLs")
        return payload

    if stage == "fit":
        fit_val = payload.get("fit")
        if fit_val not in {"yes", "conditional", "no"}:
            raise OmpSchemaError(f"fit payload invalid 'fit': {fit_val!r}")
        node_cost = payload.get("node_cost")
        if isinstance(node_cost, bool) or node_cost not in VALID_NODE_COSTS:
            raise OmpSchemaError(f"fit payload invalid 'node_cost': {node_cost!r}")
        for int_key in ("tp", "pp"):
            val = payload.get(int_key)
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise OmpSchemaError(f"fit payload invalid {int_key!r}: {val!r}")
        if int(payload["tp"]) * int(payload["pp"]) != int(node_cost):
            raise OmpSchemaError("fit payload requires tp * pp == node_cost")
        for bool_key in ("memory_risky", "needs_download", "needs_container_build"):
            if not isinstance(payload.get(bool_key), bool):
                raise OmpSchemaError(f"fit payload missing boolean {bool_key!r}")
        est = payload.get("estimate_h")
        if isinstance(est, bool) or not isinstance(est, (int, float)) or float(est) <= 0.0:
            raise OmpSchemaError(f"fit payload invalid 'estimate_h': {est!r}")
        lic = payload.get("license_status")
        if lic not in {"unknown", "permissive", "gated", "non_commercial", "restricted"}:
            raise OmpSchemaError(f"fit payload invalid 'license_status': {lic!r}")
        for str_key in ("target_lane", "proposed_runtime", "rationale"):
            if not isinstance(payload.get(str_key), str) or not payload[str_key].strip():
                raise OmpSchemaError(f"fit payload missing non-empty {str_key!r}")
        if payload["needs_container_build"]:
            # A needs-build verdict without the executable block leaves pre-production
            # unable to run the build ("no structured requirement exists").
            block = payload.get("container_build")
            if not isinstance(block, dict):
                raise OmpSchemaError(
                    "fit payload with needs_container_build=true requires a structured "
                    "'container_build' object (package, dockerfile, tag, recipe_path, build_args)"
                )
            for key in ("package", "dockerfile", "tag", "recipe_path"):
                if not isinstance(block.get(key), str) or not block[key].strip():
                    raise OmpSchemaError(
                        f"fit container_build requires non-empty {key!r}"
                    )
            package = block["package"].strip()
            if not CONTAINER_PACKAGE_RE.match(package):
                # Accept a parseable image ref only because stored fits may carry one;
                # BuildSpec normalizes it to the bare package name, which must itself
                # satisfy the bare-package rule.
                parsed = parse_image_ref(package)
                if parsed is None or not CONTAINER_PACKAGE_RE.match(parsed.package):
                    raise OmpSchemaError(
                        "fit container_build 'package' must be the bare package name "
                        "(e.g. 'littlecedar-llamacpp'), not a registry/org ref; the "
                        f"factory prepends ghcr.io/<org>/: {block['package']!r}"
                    )
            if "context" in block and (
                not isinstance(block["context"], str) or not block["context"].strip()
            ):
                raise OmpSchemaError("fit container_build 'context' must be a non-empty string")
            if "build_args" in block:
                args = block["build_args"]
                if not isinstance(args, dict) or any(
                    not isinstance(k, str) or not isinstance(v, str)
                    for k, v in args.items()
                ):
                    raise OmpSchemaError(
                        "fit container_build 'build_args' must map names to strings"
                    )
            if "min_free_gb" in block:
                free = block["min_free_gb"]
                if isinstance(free, bool) or not isinstance(free, int) or free < 1:
                    raise OmpSchemaError(
                        "fit container_build 'min_free_gb' must be a positive integer"
                    )
            if "new_recipe" in block and not isinstance(block["new_recipe"], bool):
                raise OmpSchemaError("fit container_build 'new_recipe' must be a boolean")
        return payload

    if stage == "preprod":
        for req in ("recipe_path", "model_repo", "model_revision"):
            if not isinstance(payload.get(req), str) or not payload[req].strip():
                raise OmpSchemaError(f"preprod payload missing non-empty {req!r}")
        mods = payload.get("mod_paths", [])
        if not isinstance(mods, list) or any(not isinstance(m, str) for m in mods):
            raise OmpSchemaError("preprod payload 'mod_paths' must be a list of strings")
        return payload

    if stage == "backlog":
        return _validate_support_backlog(payload)

    if stage == "researching":
        return _validate_support_research(payload)

    if stage == "authoring":
        return _validate_support_authoring(payload)

    if stage == "verifying":
        return _validate_support_verifying(payload)

    if stage == "inclusion":
        rec = payload.get("recommendation")
        if rec not in {"ship", "retire", "retest"}:
            raise OmpSchemaError(f"inclusion payload invalid 'recommendation': {rec!r}")
        for req in ("target_lane", "summary"):
            if not isinstance(payload.get(req), str) or not payload[req].strip():
                raise OmpSchemaError(f"inclusion payload missing non-empty {req!r}")
        flags = payload.get("readme_flags", [])
        if not isinstance(flags, list) or any(not isinstance(f, str) for f in flags):
            raise OmpSchemaError("inclusion payload 'readme_flags' must be a list of strings")
        return payload

    if stage == "troubleshooting":
        return _validate_troubleshooting_payload(payload)

    if stage == "watch":
        return _validate_watch_payload(payload)

    raise OmpSchemaError(f"unsupported stage for schema validation: {stage!r}")


_WATCH_KEYS = frozenset(
    {"finding_key", "action", "reason", "evidence_keys", "confidence"}
)
_WATCH_CONFIDENCE = frozenset({"low", "medium", "high"})
_WATCH_KEY_RE = re.compile(r"[0-9a-f]{12}")


def _validate_watch_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """One decision over one finding: a closed repair, a decline, or refusal.

    The row-specific checks (the key names this finding; the action is the one
    its detector allows) live in ``watch/decisions.py``, where the row is known.
    """
    from autofactory.watch.repairs import REPAIRS

    unknown = sorted(set(payload) - _WATCH_KEYS)
    if unknown:
        raise OmpSchemaError(
            f"watch answer has unknown key(s) {unknown}; allowed keys are "
            f"{', '.join(sorted(_WATCH_KEYS))}"
        )
    key = payload.get("finding_key")
    if not isinstance(key, str) or _WATCH_KEY_RE.fullmatch(key.strip()) is None:
        raise OmpSchemaError(
            f"watch answer 'finding_key' must be the 12-character finding key, got {key!r}"
        )
    action = payload.get("action")
    allowed = (*REPAIRS, "decline")
    if action not in allowed:
        raise OmpSchemaError(
            f"watch answer 'action' must be one of {list(allowed)}, got {action!r}"
        )
    reason = payload.get("reason")
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > 500
    ):
        raise OmpSchemaError("watch answer 'reason' must be a non-empty string of at most 500 characters")
    evidence_keys = payload.get("evidence_keys")
    if not isinstance(evidence_keys, list) or len(evidence_keys) > 20:
        raise OmpSchemaError(
            "watch answer 'evidence_keys' must be a list of at most 20 keys"
        )
    for idx, item in enumerate(evidence_keys):
        if not isinstance(item, str) or not item.strip() or len(item) > 64:
            raise OmpSchemaError(
                f"watch answer evidence_keys[{idx}] must be a non-empty string of at most 64 characters"
            )
    confidence = payload.get("confidence")
    if confidence not in _WATCH_CONFIDENCE:
        raise OmpSchemaError(
            f"watch answer 'confidence' must be one of {sorted(_WATCH_CONFIDENCE)}, got {confidence!r}"
        )
    return payload


_TROUBLESHOOTING_KEYS = frozenset(
    {"action", "reason", "confidence", "edits", "target_stage", "retry_scope"}
)
_TROUBLESHOOTING_REASSESS_STAGES = frozenset(
    {
        "discovery",
        "fit_assessment",
        "pre_production",
        "backlog",
        "researching",
        "authoring",
        "verifying",
    }
)


_SUPPORT_BACKLOG_KEYS = frozenset(
    {
        "action",
        "next_stage",
        "plan",
        "acceptance",
        "reason",
        "boundary",
        "question",
        "why",
        "on_approval",
        "cost_usd",
        "duration_h",
        "escalation",
    }
)
_SUPPORT_RESEARCH_KEYS = frozenset(
    {"findings", "sources", "conclusion", "next_stage", "reason", "escalation"}
)
_SUPPORT_AUTHORING_KEYS = frozenset(
    {
        "paths",
        "summary",
        "request_boot",
        "verification_recipe",
        "reason",
        "requires",
        "cost_usd",
        "duration_h",
        "members",
    }
)
# One batch member's per-PR result; every one must be present or the card fails.
_SUPPORT_MEMBER_KEYS = frozenset(
    {"pr_number", "outcome", "reason", "evidence", "commit_sha"}
)
_SUPPORT_MEMBER_OUTCOMES = frozenset({"fixed", "dropped", "skipped"})


def _support_members(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate the batch authoring payload's per-PR outcomes."""
    raw = payload.get("members")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise OmpSchemaError("authoring payload 'members' must be a list")
    if not raw:
        # The output template shows ``members``; a non-batch turn that echoes it
        # as an empty list names no batch member, exactly like omitting it.
        return []
    if len(raw) > 8:
        raise OmpSchemaError("authoring payload 'members' exceeds 8 entries")
    members: list[dict[str, Any]] = []
    seen: set[int] = set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise OmpSchemaError(f"authoring members[{idx}] must be an object")
        unknown = set(entry) - _SUPPORT_MEMBER_KEYS
        if unknown:
            raise OmpSchemaError(
                f"authoring members[{idx}] has unknown key(s): {sorted(unknown)}"
            )
        number = entry.get("pr_number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise OmpSchemaError(f"authoring members[{idx}].pr_number must be positive")
        if number in seen:
            raise OmpSchemaError(f"authoring members[{idx}] repeats PR #{number}")
        seen.add(number)
        outcome = str(entry.get("outcome") or "")
        if outcome not in _SUPPORT_MEMBER_OUTCOMES:
            raise OmpSchemaError(
                f"authoring members[{idx}].outcome must be fixed, dropped or skipped"
            )
        reason = entry.get("reason") or ""
        if not isinstance(reason, str) or len(reason) > 500:
            raise OmpSchemaError(f"authoring members[{idx}].reason must be <= 500 chars")
        evidence = entry.get("evidence") or ""
        if not isinstance(evidence, str) or len(evidence) > 2000:
            raise OmpSchemaError(
                f"authoring members[{idx}].evidence must be <= 2000 chars"
            )
        if outcome in {"dropped", "skipped"} and not reason.strip():
            raise OmpSchemaError(
                f"authoring members[{idx}].reason is required for {outcome} PR #{number}"
            )
        if outcome == "fixed" and not evidence.strip():
            raise OmpSchemaError(
                f"authoring members[{idx}].evidence is required for fixed PR #{number}"
            )
        commit_sha = str(entry.get("commit_sha") or "")
        if len(commit_sha) > 40:
            raise OmpSchemaError(f"authoring members[{idx}].commit_sha exceeds 40 chars")
        members.append(
            {
                "pr_number": number,
                "outcome": outcome,
                "reason": reason.strip(),
                "evidence": evidence.strip(),
                "commit_sha": commit_sha.strip(),
            }
        )
    return members
# A ``kind: build`` requirement must be executable without guessing: the factory
# runs exactly this build (see ``autofactory.containerbuild.BuildSpec``).
_BUILD_REQUIREMENT_TEXT_KEYS = ("package", "image", "dockerfile", "tag", "recipe_path", "context")
_BUILD_REQUIREMENT_EXTRA_KEYS = ("build_args", "min_free_gb")
_SUPPORT_VERIFY_KEYS = frozenset(
    {"verdict", "checks", "next_stage", "reason", "gate_outcome", "escalation"}
)
_SUPPORT_ESCALATION_KINDS = frozenset(
    {"licence", "license", "spend", "external_access", "deploy"}
)
_SUPPORT_OWNER_BOUNDARIES = frozenset(
    {"licence", "license", "spend", "external_access"}
)
_SUPPORT_AFTER_BACKLOG = frozenset({"researching", "authoring", "verifying"})
_SUPPORT_AFTER_RESEARCH = frozenset({"authoring", "verifying", "backlog"})
_SUPPORT_AFTER_VERIFY = frozenset({"authoring", "researching", "backlog"})


_RESOLVER_KEYS = frozenset(
    {
        "insufficient_evidence",
        "recommendation",
        "reason",
        "symptom",
        "root_cause",
        "existing_paths_failed",
        "blast_radius",
        "rollback",
        "not_fixed",
        "verification",
        "diff",
        "base_sha",
        "anomaly_key",
    }
)
_REVIEW_KEYS = frozenset(
    {
        "verdict",
        "diagnosis",
        "diff_entails_diagnosis",
        "root_cause_supported",
        "verification_falsifies",
        "rollback_executable",
        "not_fixed_honest",
        "verification",
        "falsifier_tested",
        "reason",
        "disagreements",
        "inspected",
        "changeset_sha",
        "model",
    }
)


def _validate_resolver_payload(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _RESOLVER_KEYS
    if unknown:
        raise OmpSchemaError(f"resolver payload has unknown key(s): {sorted(unknown)}")
    recommendation = str(payload.get("recommendation") or "").strip()
    if recommendation:
        # A no-fix proposal: it carries no patch, so the reviewer decides it.
        if recommendation != "no_fix":
            raise OmpSchemaError("resolver recommendation must be 'no_fix'")
        if not str(payload.get("reason") or "").strip():
            raise OmpSchemaError("a no-fix recommendation requires a reason")
        for key in ("base_sha", "anomaly_key"):
            if not isinstance(payload.get(key), str) or not payload[key].strip():
                raise OmpSchemaError("resolver payload missing " + repr(key))
        return payload
    insufficient = payload.get("insufficient_evidence")
    if not isinstance(insufficient, bool):
        raise OmpSchemaError("resolver payload requires boolean 'insufficient_evidence'")
    if insufficient:
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            raise OmpSchemaError("insufficient evidence requires a reason")
        return payload
    for key in ("symptom", "root_cause", "existing_paths_failed", "blast_radius", "rollback"):
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise OmpSchemaError(f"resolver payload missing non-empty {key!r}")
        if len(value) > 4000:
            raise OmpSchemaError(f"resolver payload {key!r} exceeds 4000 characters")
    for key in ("base_sha", "anomaly_key"):
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            raise OmpSchemaError(f"resolver payload missing {key!r}")
    diff = payload.get("diff")
    if not isinstance(diff, str) or not diff.strip():
        raise OmpSchemaError("resolver payload requires a non-empty 'diff'")
    if len(diff.encode("utf-8")) > 200 * 1024:
        raise OmpSchemaError("resolver diff exceeds 200 KiB")
    noted = payload.get("not_fixed")
    if not isinstance(noted, list) or any(not isinstance(entry, str) for entry in noted):
        raise OmpSchemaError("resolver payload requires a list of strings 'not_fixed'")
    verification = payload.get("verification")
    if not isinstance(verification, list) or not verification:
        raise OmpSchemaError("resolver payload requires at least one verification entry")
    for entry in verification:
        if not isinstance(entry, dict):
            raise OmpSchemaError("verification entries must be objects")
        if not isinstance(entry.get("command"), str) or not entry["command"].strip():
            raise OmpSchemaError("verification command must be non-empty")
        code = entry.get("exit_code")
        if not isinstance(code, int) or isinstance(code, bool):
            raise OmpSchemaError("verification exit_code must be an integer")
    return payload


def _validate_resolver_review_payload(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _REVIEW_KEYS
    if unknown:
        raise OmpSchemaError(f"resolver_review payload has unknown key(s): {sorted(unknown)}")
    verdict = str(payload.get("verdict") or "")
    if verdict not in {
        "agree",
        "disagree",
        "insufficient_evidence",
        "no_fix",
    }:
        raise OmpSchemaError(
            "reviewer verdict must be agree, disagree, insufficient_evidence or no_fix"
        )
    if verdict == "no_fix":
        # A no-fix proposal has no patch: it is judged on its reason alone.
        for key in ("diagnosis", "reason", "model"):
            if not isinstance(payload.get(key), str) or not payload[key].strip():
                raise OmpSchemaError(f"resolver_review payload requires non-empty {key!r}")
        for key in ("disagreements", "inspected"):
            if not isinstance(payload.get(key), list):
                raise OmpSchemaError(f"resolver_review payload requires list {key!r}")
        return payload
    for key in ("diagnosis", "verification", "falsifier_tested", "reason", "model"):
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            raise OmpSchemaError(f"resolver_review payload requires non-empty {key!r}")
    for key in (
        "diff_entails_diagnosis",
        "root_cause_supported",
        "verification_falsifies",
        "rollback_executable",
        "not_fixed_honest",
    ):
        if not isinstance(payload.get(key), bool):
            raise OmpSchemaError(f"resolver_review payload requires boolean {key!r}")
    if not isinstance(payload.get("changeset_sha"), str) or not payload["changeset_sha"].strip():
        raise OmpSchemaError("resolver_review payload requires 'changeset_sha'")
    for key in ("disagreements", "inspected"):
        if not isinstance(payload.get(key), list):
            raise OmpSchemaError(f"resolver_review payload requires list {key!r}")
    return payload


_DISCOVERY_REVIEW_KEYS = frozenset(
    {
        "verdict",
        "reason",
        "rationale",
        "existing_recipe",
        "why_not_duplicate",
        "evidence",
    }
)
_DISCOVERY_REVIEW_VERDICTS = frozenset({"accepted", "rejected"})
_DISCOVERY_REVIEW_TEXT_LIMITS = {
    "reason": 2000,
    "rationale": 4000,
    "existing_recipe": 400,
    "why_not_duplicate": 2000,
}
_DISCOVERY_SCREEN_DECISIONS = frozenset({"admit", "supersede", "reject"})


def _validate_discovery_screen_review_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """One adjudication of a screen refusal: admit, supersede one arm, or reject."""
    decision = payload.get("decision")
    if decision not in _DISCOVERY_SCREEN_DECISIONS:
        raise OmpSchemaError(
            "discovery_screen_review 'decision' must be admit, supersede or reject"
        )
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise OmpSchemaError("discovery_screen_review payload missing non-empty 'reason'")
    if len(reason) > 400:
        raise OmpSchemaError("discovery_screen_review 'reason' exceeds 400 characters")
    supersedes = payload.get("supersedes")
    if decision == "supersede":
        if not isinstance(supersedes, str) or not supersedes.strip():
            raise OmpSchemaError(
                "discovery_screen_review supersede requires a 'supersedes' recipe path"
            )
    elif supersedes not in (None, ""):
        raise OmpSchemaError(
            "discovery_screen_review 'supersedes' is only for a supersede decision"
        )
    return payload


def _validate_discovery_review_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """One verdict on one Discovery card: cited accept or a cited reject."""
    unknown = set(payload) - _DISCOVERY_REVIEW_KEYS
    if unknown:
        raise OmpSchemaError(f"discovery_review payload has unknown key(s): {sorted(unknown)}")
    verdict = payload.get("verdict")
    if verdict not in _DISCOVERY_REVIEW_VERDICTS:
        raise OmpSchemaError("discovery_review verdict must be accepted or rejected")
    for key, limit in _DISCOVERY_REVIEW_TEXT_LIMITS.items():
        value = payload.get(key)
        if value is None:
            if key == "reason" or verdict == "accepted":
                raise OmpSchemaError(
                    f"discovery_review payload {verdict} requires string {key!r}"
                )
            continue
        if not isinstance(value, str):
            raise OmpSchemaError(f"discovery_review payload {key!r} must be a string")
        if len(value) > limit:
            raise OmpSchemaError(
                f"discovery_review payload {key!r} exceeds {limit} characters"
            )
    if verdict == "accepted":
        if not payload["rationale"].strip():
            raise OmpSchemaError(
                "discovery_review accepted payload requires a non-empty 'rationale'"
            )
        existing = payload["existing_recipe"].strip()
        why = payload["why_not_duplicate"].strip()
        if existing and not why:
            raise OmpSchemaError(
                "discovery_review accepted payload with 'existing_recipe' requires "
                "a non-empty 'why_not_duplicate'"
            )
        if why and not existing:
            raise OmpSchemaError(
                "discovery_review accepted payload with 'why_not_duplicate' requires "
                "an 'existing_recipe'"
            )
    if not payload["reason"].strip():
        raise OmpSchemaError("discovery_review payload requires a non-empty 'reason'")
    evidence = payload.get("evidence")
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8:
        raise OmpSchemaError("discovery_review payload requires 1-8 'evidence' entries")
    for idx, entry in enumerate(evidence):
        if not isinstance(entry, str) or not entry.strip():
            raise OmpSchemaError(
                f"discovery_review evidence[{idx}] must be a non-empty string"
            )
        if len(entry) > 500:
            raise OmpSchemaError(
                f"discovery_review evidence[{idx}] exceeds 500 characters"
            )
    return payload


def _support_text(payload: dict[str, Any], key: str, *, limit: int) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise OmpSchemaError(f"support payload missing non-empty {key!r}")
    if len(value.strip()) > limit:
        raise OmpSchemaError(f"support payload {key!r} exceeds {limit} characters")
    return value.strip()


def _support_path(path: Any, idx: int, *, key: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise OmpSchemaError(f"support {key}[{idx}] must be a non-empty string")
    clean = path.strip()
    if clean.startswith("/") or "\\" in clean:
        raise OmpSchemaError(f"support {key}[{idx}] must be workspace-relative: {clean!r}")
    if any(part in {"", ".", ".."} for part in clean.split("/")):
        raise OmpSchemaError(f"support {key}[{idx}] escapes the workspace: {clean!r}")
    return clean


def _support_string_list(value: Any, *, key: str, limit: int) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise OmpSchemaError(f"support {key} must be a list of at most {limit} strings")
    out: list[str] = []
    for idx, entry in enumerate(value):
        if not isinstance(entry, str) or not entry.strip():
            raise OmpSchemaError(f"support {key}[{idx}] must be a non-empty string")
        out.append(entry.strip())
    return out


def _support_sources(value: Any) -> list[str]:
    sources = _support_string_list(value, key="sources", limit=20)
    for idx, source in enumerate(sources):
        if not (source.startswith("http://") or source.startswith("https://")):
            raise OmpSchemaError(f"support sources[{idx}] must be an http(s) URL")
    return sources


def _support_escalation(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise OmpSchemaError(
            "support 'escalation' must be an object with kind/question/options; "
            f"got {type(value).__name__}: {str(value)[:120]!r}"
        )
    unknown = sorted(set(value) - _ESCALATION_KEYS)
    if unknown:
        raise OmpSchemaError(
            f"support escalation has unknown key(s) {unknown}; "
            "allowed keys are kind, question, options"
        )
    kind = value.get("kind")
    if kind not in _SUPPORT_ESCALATION_KINDS:
        raise OmpSchemaError(
            f"support escalation 'kind' must be one of "
            f"{sorted(_SUPPORT_ESCALATION_KINDS)}, got {kind!r}"
        )
    question = value.get("question")
    if not isinstance(question, str) or not question.strip():
        raise OmpSchemaError("support escalation requires a non-empty 'question'")
    options = _support_string_list(
        value.get("options", []), key="escalation.options", limit=10
    )
    requirements_raw = value.get("requirements", [])
    if not isinstance(requirements_raw, list) or len(requirements_raw) > 10:
        raise OmpSchemaError(
            "support escalation 'requirements' must be a list of at most 10 entries"
        )
    requirements: list[dict[str, str]] = []
    for idx, req in enumerate(requirements_raw):
        if not isinstance(req, dict) or set(req) - {"kind", "summary"}:
            raise OmpSchemaError(
                f"support escalation requirements[{idx}] must carry kind/summary only"
            )
        req_kind = str(req.get("kind") or "").strip().lower()
        summary = req.get("summary")
        if req_kind not in _REQUIREMENT_KINDS:
            raise OmpSchemaError(
                f"support escalation requirements[{idx}] kind {req_kind!r} is not a "
                f"known requirement kind: {sorted(_REQUIREMENT_KINDS)}"
            )
        if not isinstance(summary, str) or not summary.strip():
            raise OmpSchemaError(
                f"support escalation requirements[{idx}] summary must be non-empty"
            )
        requirements.append({"kind": req_kind, "summary": summary.strip()})
    return {
        "kind": kind,
        "question": question.strip(),
        "options": options,
        "requirements": requirements,
    }


def _support_gate_outcome(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {
        "decision",
        "rationale",
        "recommendation",
    }:
        raise OmpSchemaError(
            "support 'gate_outcome' must be an object with decision/rationale/recommendation"
        )
    decision = value.get("decision")
    if decision not in {"approve", "reject"}:
        raise OmpSchemaError(f"gate_outcome 'decision' must be approve or reject, got {decision!r}")
    rationale = value.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        raise OmpSchemaError("gate_outcome requires a non-empty 'rationale'")
    if len(rationale.strip()) > 2000:
        raise OmpSchemaError("gate_outcome 'rationale' exceeds 2000 characters")
    recommendation = str(value.get("recommendation") or "").strip()
    if recommendation and recommendation not in {"ship", "retire"}:
        raise OmpSchemaError(
            f"gate_outcome 'recommendation' must be ship or retire, got {recommendation!r}"
        )
    outcome = {"decision": decision, "rationale": rationale.strip()}
    if recommendation:
        outcome["recommendation"] = recommendation
    return outcome


def _support_optional_number(payload: dict[str, Any], key: str, *, maximum: float) -> float | None:
    value = payload.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OmpSchemaError(f"support {key!r} must be a number")
    number = float(value)
    if number < 0 or number > maximum:
        raise OmpSchemaError(f"support {key!r} must be between 0 and {maximum:g}")
    return number


def _validate_support_backlog(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _SUPPORT_BACKLOG_KEYS
    if unknown:
        raise OmpSchemaError(f"backlog payload has unknown key(s): {sorted(unknown)}")
    reason = _support_text(payload, "reason", limit=500)
    plan = _support_text(payload, "plan", limit=8000)
    acceptance = _support_string_list(payload.get("acceptance", []), key="acceptance", limit=10)
    if not acceptance:
        raise OmpSchemaError("backlog payload requires at least one acceptance item or option")
    escalation = _support_escalation(payload.get("escalation"))
    boundary = str(payload.get("boundary") or "").strip().lower()
    if boundary and boundary not in _SUPPORT_OWNER_BOUNDARIES:
        raise OmpSchemaError(
            f"backlog 'boundary' must be one of {sorted(_SUPPORT_OWNER_BOUNDARIES)}, "
            f"got {boundary!r}"
        )
    question = str(payload.get("question") or "").strip()
    why = str(payload.get("why") or "").strip()
    on_approval = str(payload.get("on_approval") or "").strip()
    cost_usd = _support_optional_number(payload, "cost_usd", maximum=100000.0)
    duration_h = _support_optional_number(payload, "duration_h", maximum=8760.0)
    action = payload.get("action")
    if escalation is not None and not action:
        action = "escalate"
    # `owner_decision` was the first name for the same card; keep it working.
    if action == "owner_decision":
        action = "ask_owner"
    if action not in {"dispatch", "ask_owner", "retry_source", "escalate"}:
        raise OmpSchemaError(f"backlog payload invalid 'action': {action!r}")
    if action == "ask_owner":
        if boundary not in _SUPPORT_OWNER_BOUNDARIES:
            raise OmpSchemaError(
                "backlog ask_owner must name a real owner boundary "
                f"({sorted(_SUPPORT_OWNER_BOUNDARIES)}); routine work is planned, not asked"
            )
        if not question:
            raise OmpSchemaError("backlog ask_owner requires a non-empty 'question'")
        if not why:
            raise OmpSchemaError("backlog ask_owner requires a non-empty 'why'")
        if not on_approval:
            raise OmpSchemaError("backlog ask_owner requires a non-empty 'on_approval'")
    next_stage = str(payload.get("next_stage") or "").strip()
    if action == "dispatch":
        if next_stage not in _SUPPORT_AFTER_BACKLOG:
            raise OmpSchemaError(
                f"backlog dispatch 'next_stage' must be one of {sorted(_SUPPORT_AFTER_BACKLOG)}, "
                f"got {next_stage!r}"
            )
    elif next_stage:
        raise OmpSchemaError(f"backlog {action} must not carry 'next_stage'")
    return {
        "action": action,
        "next_stage": next_stage,
        "plan": plan,
        "acceptance": acceptance,
        "reason": reason,
        "boundary": boundary,
        "question": question,
        "why": why,
        "on_approval": on_approval,
        "cost_usd": cost_usd,
        "duration_h": duration_h,
        "escalation": escalation,
    }


def _validate_support_research(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _SUPPORT_RESEARCH_KEYS
    if unknown:
        raise OmpSchemaError(f"researching payload has unknown key(s): {sorted(unknown)}")
    findings = _support_text(payload, "findings", limit=12000)
    conclusion = _support_text(payload, "conclusion", limit=2000)
    sources = _support_sources(payload.get("sources", []))
    reason = _support_text(payload, "reason", limit=500)
    next_stage = str(payload.get("next_stage") or "").strip()
    escalation = _support_escalation(payload.get("escalation"))
    if escalation is not None:
        next_stage = ""
    else:
        if next_stage not in _SUPPORT_AFTER_RESEARCH:
            raise OmpSchemaError(
                f"researching 'next_stage' must be one of {sorted(_SUPPORT_AFTER_RESEARCH)}, "
                f"got {next_stage!r}"
            )
    return {
        "findings": findings,
        "sources": sources,
        "conclusion": conclusion,
        "next_stage": next_stage,
        "reason": reason,
        "escalation": escalation,
    }


def _validate_support_authoring(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _SUPPORT_AUTHORING_KEYS
    if unknown:
        raise OmpSchemaError(f"authoring payload has unknown key(s): {sorted(unknown)}")
    members = _support_members(payload)
    paths_raw = payload.get("paths")
    if not isinstance(paths_raw, list):
        raise OmpSchemaError("authoring payload requires a 'paths' list")
    paths = [_support_path(p, idx, key="paths") for idx, p in enumerate(paths_raw)]
    if len(paths) > 50:
        raise OmpSchemaError("authoring payload 'paths' exceeds 50 entries")
    summary = _support_text(payload, "summary", limit=2000)
    reason = _support_text(payload, "reason", limit=500)
    request_boot = payload.get("request_boot")
    if not isinstance(request_boot, bool):
        raise OmpSchemaError("authoring payload requires boolean 'request_boot'")
    verification_recipe = str(payload.get("verification_recipe") or "").strip()
    if request_boot:
        verification_recipe = _support_path(
            verification_recipe, 0, key="verification_recipe"
        )
    elif verification_recipe:
        verification_recipe = _support_path(
            verification_recipe, 0, key="verification_recipe"
        )
    requires_raw = payload.get("requires", [])
    if not isinstance(requires_raw, list):
        raise OmpSchemaError("authoring payload 'requires' must be a list")
    requires: list[dict[str, str]] = []
    for idx, req in enumerate(requires_raw):
        if not isinstance(req, dict):
            raise OmpSchemaError(f"authoring requires[{idx}] must be an object")
        allowed = {"kind", "summary"}
        if req.get("kind") == "build":
            allowed |= set(_BUILD_REQUIREMENT_TEXT_KEYS) | set(_BUILD_REQUIREMENT_EXTRA_KEYS)
        if req.get("kind") == "download":
            allowed |= {"model_repo", "model_revision"}
        if not set(req) <= allowed or not {"kind", "summary"} <= set(req):
            raise OmpSchemaError(
                f"authoring requires[{idx}] must carry kind/summary"
                + (
                    " and only the build fields"
                    if req.get("kind") == "build"
                    else " and only the download identity fields"
                    if req.get("kind") == "download"
                    else ""
                )
            )
        if req["kind"] not in {"build", "download", "deploy", "retry", "verify"}:
            raise OmpSchemaError(
                f"authoring requires[{idx}] kind must be 'build', 'download', "
                "'retry', 'verify' or 'deploy'"
            )
        if not isinstance(req["summary"], str) or not req["summary"].strip():
            raise OmpSchemaError(f"authoring requires[{idx}] summary must be non-empty")
        entry: dict[str, Any] = {"kind": req["kind"], "summary": req["summary"].strip()}
        if req["kind"] == "build":
            for key in _BUILD_REQUIREMENT_TEXT_KEYS:
                if key not in req:
                    continue
                value = req[key]
                if not isinstance(value, str) or not value.strip():
                    raise OmpSchemaError(
                        f"authoring requires[{idx}].{key} must be a non-empty string"
                    )
                entry[key] = value.strip()
            if "build_args" in req:
                build_args = req["build_args"]
                if not isinstance(build_args, dict) or any(
                    not isinstance(k, str) or not isinstance(v, str)
                    for k, v in build_args.items()
                ):
                    raise OmpSchemaError(
                        f"authoring requires[{idx}].build_args must map names to strings"
                    )
                entry["build_args"] = dict(build_args)
            if "min_free_gb" in req:
                free = req["min_free_gb"]
                if isinstance(free, bool) or not isinstance(free, int) or free < 1:
                    raise OmpSchemaError(
                        f"authoring requires[{idx}].min_free_gb must be a positive integer"
                    )
                entry["min_free_gb"] = free
        if req["kind"] == "download":
            for key in ("model_repo", "model_revision"):
                if key not in req:
                    continue
                value = req[key]
                if not isinstance(value, str) or not value.strip():
                    raise OmpSchemaError(
                        f"authoring requires[{idx}].{key} must be a non-empty string"
                    )
                entry[key] = value.strip()
        requires.append(entry)
    return {
        "paths": paths,
        "summary": summary,
        "request_boot": request_boot,
        "verification_recipe": verification_recipe,
        "reason": reason,
        "requires": requires,
        "cost_usd": _support_optional_number(payload, "cost_usd", maximum=100000.0),
        "duration_h": _support_optional_number(payload, "duration_h", maximum=8760.0),
        "members": members,
    }


def _validate_support_verifying(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _SUPPORT_VERIFY_KEYS
    if unknown:
        raise OmpSchemaError(f"verifying payload has unknown key(s): {sorted(unknown)}")
    verdict = payload.get("verdict")
    if verdict not in {"pass", "fail", "inconclusive"}:
        raise OmpSchemaError(f"verifying payload invalid 'verdict': {verdict!r}")
    checks_raw = payload.get("checks")
    if not isinstance(checks_raw, list) or len(checks_raw) > 20:
        raise OmpSchemaError("verifying payload 'checks' must be a list of at most 20 items")
    checks: list[dict[str, str]] = []
    for idx, check in enumerate(checks_raw):
        if not isinstance(check, dict) or set(check) != {"name", "result", "evidence"}:
            raise OmpSchemaError(
                f"verifying checks[{idx}] must carry exactly name/result/evidence"
            )
        for key in ("name", "result", "evidence"):
            if not isinstance(check.get(key), str) or not check[key].strip():
                raise OmpSchemaError(f"verifying checks[{idx}].{key} must be non-empty")
        checks.append(
            {
                "name": check["name"].strip(),
                "result": check["result"].strip(),
                "evidence": check["evidence"].strip(),
            }
        )
    if verdict == "pass" and not checks:
        raise OmpSchemaError("verifying pass requires at least one check")
    reason = _support_text(payload, "reason", limit=500)
    next_stage = str(payload.get("next_stage") or "").strip()
    gate_outcome = _support_gate_outcome(payload.get("gate_outcome"))
    escalation = _support_escalation(payload.get("escalation"))
    if verdict == "pass" and next_stage:
        raise OmpSchemaError("verifying pass must not carry 'next_stage'")
    if next_stage and next_stage not in _SUPPORT_AFTER_VERIFY:
        raise OmpSchemaError(
            f"verifying 'next_stage' must be one of {sorted(_SUPPORT_AFTER_VERIFY)}, "
            f"got {next_stage!r}"
        )
    return {
        "verdict": verdict,
        "checks": checks,
        "next_stage": next_stage,
        "reason": reason,
        "gate_outcome": gate_outcome,
        "escalation": escalation,
    }


def _validate_edit_path(path: str, idx: int) -> str:
    if not path.strip():
        raise OmpSchemaError(f"troubleshooting edits[{idx}] path must be non-empty")
    if path.startswith("/") or "\\" in path:
        raise OmpSchemaError(f"troubleshooting edits[{idx}] path must be workspace-relative: {path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise OmpSchemaError(f"troubleshooting edits[{idx}] path escapes the workspace: {path!r}")
    return path


def _validate_troubleshooting_payload(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _TROUBLESHOOTING_KEYS
    if unknown:
        raise OmpSchemaError(f"troubleshooting payload has unknown key(s): {sorted(unknown)}")
    action = payload.get("action")
    if action not in {"retry", "reassess", "escalate"}:
        raise OmpSchemaError(f"troubleshooting payload invalid 'action': {action!r}")
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise OmpSchemaError("troubleshooting payload missing non-empty 'reason'")
    if len(reason.strip()) > 2000:
        raise OmpSchemaError("troubleshooting payload 'reason' exceeds 2000 characters")
    reason = reason.strip()
    confidence = payload.get("confidence")
    if confidence not in {"low", "medium", "high"}:
        raise OmpSchemaError(f"troubleshooting payload invalid 'confidence': {confidence!r}")
    target_stage = payload.get("target_stage", "") or ""
    if not isinstance(target_stage, str):
        raise OmpSchemaError("troubleshooting payload 'target_stage' must be a string")
    retry_scope = payload.get("retry_scope", "stage") or "stage"
    if retry_scope not in {"stage", "fresh_workspace"}:
        raise OmpSchemaError(
            f"troubleshooting payload invalid 'retry_scope': {retry_scope!r}"
        )
    edits_raw = payload.get("edits", [])
    if not isinstance(edits_raw, list):
        raise OmpSchemaError("troubleshooting payload 'edits' must be a list")
    edits: list[dict[str, str]] = []
    for idx, edit in enumerate(edits_raw):
        if not isinstance(edit, dict) or set(edit) != {"path", "find", "replace"}:
            raise OmpSchemaError(
                f"troubleshooting edits[{idx}] must carry exactly path/find/replace"
            )
        path = edit.get("path")
        find = edit.get("find")
        replace = edit.get("replace")
        if not isinstance(path, str) or not isinstance(find, str) or not isinstance(replace, str):
            raise OmpSchemaError(f"troubleshooting edits[{idx}] fields must be strings")
        if not find:
            raise OmpSchemaError(f"troubleshooting edits[{idx}] 'find' must be non-empty")
        edits.append({"path": _validate_edit_path(path, idx), "find": find, "replace": replace})

    if action == "retry":
        if edits or target_stage:
            raise OmpSchemaError("troubleshooting retry must carry no edits and no target_stage")
    elif action == "reassess":
        if not 1 <= len(edits) <= 5:
            raise OmpSchemaError("troubleshooting reassess requires 1-5 edits")
        if target_stage not in _TROUBLESHOOTING_REASSESS_STAGES:
            raise OmpSchemaError(
                f"troubleshooting reassess target_stage must be one of "
                f"{sorted(_TROUBLESHOOTING_REASSESS_STAGES)}, got {target_stage!r}"
            )
    else:  # escalate
        if edits:
            raise OmpSchemaError("troubleshooting escalate must carry no edits")

    return {
        "action": action,
        "reason": reason.strip(),
        "confidence": confidence,
        "edits": edits,
        "target_stage": target_stage,
        "retry_scope": retry_scope,
    }


def _content_text(content: Any) -> str:
    """Assistant text carried by a string or a list of ``text``/``output_text`` blocks."""
    if isinstance(content, str):
        return content if content.strip() else ""
    if isinstance(content, list):
        joined = "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") in {"text", "output_text"}
        )
        return joined if joined.strip() else ""
    return ""


def _event_text(ev: dict[str, Any]) -> str:
    """Extract assistant text (string or content blocks) from one ``omp`` JSON event."""
    if isinstance(ev.get("text"), str) and ev["text"].strip():
        return ev["text"]
    text = _content_text(ev.get("content"))
    if text:
        return text
    msg = ev.get("message")
    if isinstance(msg, dict):
        if isinstance(msg.get("text"), str) and msg["text"].strip():
            return msg["text"]
        return _content_text(msg.get("content"))
    return ""


def _stream_session_id(stdout: str) -> str:
    """Session id of the turn, read from omp's leading ``session`` event."""
    for raw_line in stdout.splitlines()[:20]:
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "session":
            return str(ev.get("id") or "")
    return ""


def _stream_tail(stdout: str, limit: int = 600) -> str:
    """Last few non-tool events of a stream, for an error detail that names the ending."""
    kept: list[str] = []
    for raw_line in stdout.strip().splitlines()[-40:]:
        line = raw_line.strip()
        if line.startswith("{"):
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            msg = ev.get("message") if isinstance(ev, dict) else None
            if isinstance(msg, dict) and msg.get("role") in {"toolResult", "user"}:
                continue  # tool output belongs in the transcript, not in the item log
        kept.append(line)
    return " ".join(kept[-6:])[-limit:]


# One rendered stream line is capped here; the marker names the bytes it lost.  Kept
# under the TUI's own 2000-char clip so the marker survives to the pane.
PROGRESS_LINE_CHARS = 1200

# Events whose payload the next event repeats (stream deltas, the whole message list
# at run end, the final answer already carried by its message_end).  Rendering them
# would duplicate the transcript; every other kind is rendered, unknown ones included.
_STRUCTURAL_EVENTS = frozenset(
    {
        "session",
        "agent_start",
        "agent_end",
        "agent_pause",
        "turn_start",
        "message_start",
        "message_update",
        "tool_execution_update",
        "tool_stream_update",
        "result",
        "final",
    }
)


def _forward(on_output: Callable[[str], None] | None, line: str) -> None:
    """Hand a runner-written line to a progress listener; a listener never breaks the turn."""
    if on_output is None:
        return
    try:
        on_output(line)
    except Exception:
        pass


def _cap_line(text: str) -> str:
    """One control-free line, capped with an explicit byte-count marker."""
    clean = "".join(ch if ch.isprintable() or ch.isspace() else " " for ch in str(text))
    flat = " ".join(clean.split())
    if len(flat) <= PROGRESS_LINE_CHARS:
        return flat
    dropped = len(flat[PROGRESS_LINE_CHARS:].encode("utf-8"))
    return f"{flat[:PROGRESS_LINE_CHARS]} [truncated {dropped} bytes]"


def _event_blocks(ev: dict[str, Any]) -> list[tuple[str, str]]:
    """(kind, text) for each assistant ``text``/``thinking`` block of one event."""
    msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
    content = msg.get("content")
    if isinstance(content, str):
        return [("assistant", content)] if content.strip() else []
    if not isinstance(content, list):
        return []
    blocks: list[tuple[str, str]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        block_type = str(part.get("type") or "")
        if block_type in {"text", "output_text"}:
            text = str(part.get("text") or "")
            kind = "assistant"
        elif block_type in {"thinking", "reasoning"}:
            text = str(part.get("thinking") or part.get("text") or "")
            kind = "thinking"
        else:
            continue  # tool calls are rendered by their own tool_execution_* events
        if text.strip():
            blocks.append((kind, text))
    return blocks


def _tool_result_text(result: Any) -> str:
    """The text a tool returned: its content blocks, else its details, else its JSON."""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        text = _content_text(result.get("content"))
        if text:
            return text
        details = result.get("details")
        if isinstance(details, str):
            return details
        if details is not None:
            return json.dumps(details, sort_keys=True, default=str)
        return json.dumps(result, sort_keys=True, default=str)
    return "" if result is None else str(result)


def render_omp_event(raw_line: str) -> list[tuple[str, str]] | None:
    """``(kind, rendered line)`` for one ``omp --mode=json`` stream line.

    ``None`` only for the structural events whose payload the next event repeats.
    Everything else is rendered with its kind: assistant text, thinking (marked),
    tool calls, tool results and errors, per-turn usage, session notices, runner
    boundaries, and — unlabelled before this — the child's stderr (its stderr is
    merged into this stream) and any unknown event type with its raw payload.
    """
    stripped = raw_line.strip()
    if not stripped:
        return None
    if stripped.startswith("#"):
        return [("runner", f"runner: {_cap_line(stripped.lstrip('# ').strip())}")]
    try:
        ev = json.loads(stripped)
    except ValueError:
        ev = None
    if not isinstance(ev, dict):
        return [("stderr", f"stderr: {_cap_line(stripped)}")]
    ev_type = str(ev.get("type") or "").strip()
    lowered = ev_type.lower()
    if not ev_type:
        return [("event", f"event: {_cap_line(stripped)}")]
    if lowered in _STRUCTURAL_EVENTS:
        return None

    if lowered in {"message_end", "assistant_message", "message"}:
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
        role = str(msg.get("role") or ev.get("role") or "")
        # User messages in this stream are the stage prompt; tool results have
        # their own tool_execution_end event.
        if role not in ("", "assistant"):
            return None
        blocks = _event_blocks(msg)
        if not blocks:
            flat = _event_text(ev)
            blocks = [("assistant", flat)] if flat.strip() else []
        return [(kind, f"{kind}: {_cap_line(text)}") for kind, text in blocks] or None

    if lowered == "tool_execution_start":
        tool = str(ev.get("toolName") or ev.get("tool_name") or "tool")
        args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
        detail = str(ev.get("intent") or args.get("command") or args.get("path") or "")
        return [("tool", f"tool: {_cap_line(f'{tool} {detail}'.rstrip())}")]

    if lowered == "tool_execution_end":
        tool = str(ev.get("toolName") or ev.get("tool_name") or "tool")
        text = _tool_result_text(ev.get("result"))
        if not text.strip():
            return None
        kind = "error" if ev.get("isError") else "result"
        suffix = " failed:" if ev.get("isError") else ""
        return [(kind, f"{kind}: {tool}{suffix} {_cap_line(text)}")]

    if lowered == "notice":
        level = str(ev.get("level") or "info")
        return [("notice", f"notice: {level}: {_cap_line(ev.get('message') or '')}")]

    if lowered == "turn_end":
        usage = ev.get("usage")
        message = ev.get("message")
        if not isinstance(usage, dict) and isinstance(message, dict):
            usage = message.get("usage")
        if not isinstance(usage, dict):
            return None
        tokens_in, tokens_out, cost_usd = _usage_totals(usage)
        return [
            (
                "usage",
                f"usage: tokens in={tokens_in} out={tokens_out} cost=${cost_usd:.6f}",
            )
        ]

    if "error" in lowered or isinstance(ev.get("error"), str):
        detail = ev.get("error") or ev.get("message") or ev_type
        return [("error", f"error: {_cap_line(detail)}")]

    payload = json.dumps(ev, sort_keys=True, default=str)
    return [(f"event:{ev_type}", f"event:{ev_type}: {_cap_line(payload)}")]


def format_omp_progress(raw_line: str) -> str | None:
    """Render one ``omp`` stream line as readable lines, or ``None`` for structural noise."""
    rendered = render_omp_event(raw_line)
    if not rendered:
        return None
    return "\n".join(line for _kind, line in rendered)


def _usage_totals(usage: dict[str, Any]) -> tuple[int, int, float]:
    """(input, output, cost_usd) from one omp usage block, flat or nested."""
    cost = usage.get("cost") if isinstance(usage.get("cost"), dict) else {}
    tokens_in = usage.get("input_tokens", usage.get("input"))
    tokens_out = usage.get("output_tokens", usage.get("output"))
    total = cost.get("total", usage.get("cost_usd"))
    return (
        tokens_in if isinstance(tokens_in, int) else 0,
        tokens_out if isinstance(tokens_out, int) else 0,
        float(total) if isinstance(total, (int, float)) else 0.0,
    )


def _stream_usage_cost(stdout: str) -> float:
    """Sum usage cost from every turn/message event (a killed turn has no result)."""
    total = 0.0
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        usage = event.get("usage")
        message = event.get("message")
        if not isinstance(usage, dict) and isinstance(message, dict):
            usage = message.get("usage")
        if isinstance(usage, dict):
            total += _usage_totals(usage)[2]
    return total


def parse_omp_json_stream(stdout: str) -> tuple[str, float, int, int, str, str]:
    """Parse ``omp --mode=json`` JSONL output.

    Returns ``(final_text, cost_usd, tokens_in, tokens_out, model, provider)``;
    model/provider are the first assistant ``message_start`` the turn reported.
    """
    final_texts: list[str] = []
    cost_usd = 0.0
    tokens_in = 0
    tokens_out = 0
    model = ""
    provider = ""

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue

        ev_type = str(ev.get("type") or "").lower()
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        role = msg.get("role")
        if ev_type == "message_start" and role == "assistant":
            # The stream names the model once per assistant message; the first
            # non-empty attribution is the stage turn's provider/model.
            model = model or str(msg.get("model") or "").strip()
            provider = provider or str(msg.get("provider") or "").strip()
        # omp reports per-message usage as {input, output, ..., cost: {..., total}};
        # turn_end repeats the same message, so only message_end is counted.
        if ev_type == "message_end":
            if role == "assistant" and isinstance(msg.get("usage"), dict):
                in_tokens, out_tokens, cost = _usage_totals(msg["usage"])
                tokens_in += in_tokens
                tokens_out += out_tokens
                cost_usd += cost
        elif ev_type not in {"turn_end", "message_start", "message_update"}:
            usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
            in_tokens, out_tokens, cost = _usage_totals(usage)
            tokens_in += in_tokens
            tokens_out += out_tokens
            cost_usd += cost
            for key in ("cost_usd", "total_cost_usd"):
                value = ev.get(key)
                if isinstance(value, (int, float)):
                    cost_usd += float(value)

        text = ""
        if ev_type in {"result", "final", "assistant_message"}:
            text = _event_text(ev)
        elif ev_type in {"message", "message_end"}:
            if role in (None, "assistant"):
                text = _event_text(ev)
        if text:
            final_texts.append(text)

    # No assistant text means the turn produced no answer (for example it hit
    # --max-time mid-browse); never parse tool output as if it were the answer.
    final_text = final_texts[-1] if final_texts else ""
    return final_text, cost_usd, tokens_in, tokens_out, model, provider


class OmpRunner:
    """Executes fresh, stage-scoped ``omp`` turns with strict isolation and JSON validation."""

    def __init__(
        self,
        *,
        omp_bin: str = "omp",
        model: str = "",
        stage_specs: dict[str, OmpStageSpec] | None = None,
    ) -> None:
        self._omp_bin = omp_bin
        self._model = model
        self._specs = dict(DEFAULT_STAGE_SPECS)
        if stage_specs:
            self._specs.update(stage_specs)
        # Attached by the runtime: live per-step slots outrank the flattened
        # config values above, so a roles-file change needs no restart.
        self.roles_store: Any = None
        # Attached by the runtime: the live per-turn money and wall clock, so a
        # budget edit applies to the next turn with no restart.
        self.budget_store: Any = None

    def ceiling_for(self, stage: str) -> tuple[float, int]:
        """This turn's money and wall clock right now; the spec pair is the fallback."""
        if self.budget_store is not None:
            resolved = self.budget_store.resolve_step(stage)
            return (
                float(resolved["max_cost_usd"]["value"]),
                int(resolved["max_time_s"]["value"]),
            )
        spec = self._specs.get(stage)
        if spec is None:
            raise OmpRunnerError(f"unknown omp stage: {stage!r}")
        return float(spec.max_cost_usd), int(spec.max_time_s)

    def model_for(self, stage: str) -> str:
        """The slot this stage resolves to right now; empty means no --model."""
        if self.roles_store is not None:
            return self.roles_store.resolve_stage(stage).model
        spec = self._specs.get(stage)
        return ((spec.model if spec is not None else "") or self._model).strip()

    def build_command(
        self,
        spec: OmpStageSpec,
        *,
        cwd: Path,
        session_dir: Path,
        max_cost_usd: float | None = None,
        max_time_s: int | None = None,
        tools: tuple[str, ...] | None = None,
        resume: str = "",
    ) -> tuple[str, ...]:
        cost = spec.max_cost_usd if max_cost_usd is None else max_cost_usd
        max_t = spec.max_time_s if max_time_s is None else max_time_s
        allowlist = spec.tools if tools is None else tools
        # The prompt is not in this argv: a stage input can outgrow ARG_MAX, so
        # _pump feeds it on stdin.  -p with no message makes omp read stdin.
        cmd: list[str] = [
            self._omp_bin,
            "-p",
            "--mode=json",
            "--no-context-files",
            "--no-extensions",
            "--no-skills",
            "--no-tools",
            "--tools",
            ",".join(allowlist),
            "--max-cost",
            f"{float(cost):.2f}",
            "--max-time",
            str(int(max_t)),
            "--session-dir",
            str(session_dir),
            "--cwd",
            str(cwd),
        ]
        if resume:
            cmd.extend(["--resume", resume])
        model = (
            self.roles_store.resolve_stage(spec.stage).model
            if self.roles_store is not None
            else (spec.model or self._model)
        )
        if model:
            cmd.extend(["--model", model])
        cmd.extend(["--config", str(stage_config_overlay(session_dir))])
        return tuple(cmd)

    @staticmethod
    def transcript_path(stage: str, run_id: str, transcript_dir: Path) -> Path:
        """Canonical transcript path shared by the runner and the stage handlers."""
        return transcript_dir / f"omp-{stage}-{run_id}.jsonl"

    def _pump(
        self,
        cmd: tuple[str, ...],
        cwd: Path,
        transcript_handle: Any,
        on_output: Callable[[str], None] | None,
        max_time_s: int,
        run_id: str,
        prompt_text: str,
        pid_path: Path | None = None,
    ) -> tuple[int | None, list[str], bool]:
        """Run one ``omp`` process, tee its stream into the transcript, and return its exit.

        The prompt goes to the child's stdin, never argv: a large stage input
        (the discovery census) exceeds ARG_MAX as a single argument.  A writer
        thread feeds it so a chatty child cannot deadlock the reader.

        The turn is bounded by omp's own ``--max-time``/``--max-cost`` only; there
        is no agent-turn allowance to count or kill on.
        """
        proc = subprocess.Popen(
            list(cmd),
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        if pid_path is not None:
            try:
                pid_path.write_text(str(proc.pid), encoding="utf-8")
            except OSError:
                pass  # liveness evidence is best-effort; the turn must still run
        stream = proc.stdout
        assert stream is not None
        stdout_lines: list[str] = []

        def _write_prompt() -> None:
            stdin = proc.stdin
            if stdin is None:
                return
            try:
                with stdin:
                    stdin.write(prompt_text)
            except OSError:
                pass  # the child exited before reading it; its exit status decides

        def _read() -> None:
            with stream:
                for line in stream:
                    stdout_lines.append(line)
                    try:
                        transcript_handle.write(line)
                        transcript_handle.flush()
                    except OSError:
                        pass  # a lost transcript write must not break the turn
                    if on_output is not None:
                        try:
                            on_output(line.rstrip("\n"))
                        except Exception:
                            pass  # a progress listener must never break the turn

        reader = threading.Thread(target=_read, name=f"omp-reader-{run_id}", daemon=True)
        reader.start()
        writer = threading.Thread(target=_write_prompt, name=f"omp-stdin-{run_id}", daemon=True)
        writer.start()
        timed_out = False
        try:
            try:
                proc.wait(timeout=max_time_s + 30)
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                proc.wait()
        finally:
            reader.join()
            writer.join()
            if pid_path is not None:
                try:
                    pid_path.unlink()
                except OSError:
                    pass
        return proc.returncode, stdout_lines, timed_out

    def run_stage(
        self,
        stage: str,
        *,
        context_block: str,
        cwd: Path,
        transcript_dir: Path,
        run_id: str,
        max_cost_usd: float | None = None,
        max_time_s: int | None = None,
        on_output: Callable[[str], None] | None = None,
        prompt_vars: dict[str, str] | None = None,
        item_id: str = "",
        max_prompt_chars: int | None = None,
    ) -> OmpRunResult:
        """Spawn a single isolated ``omp`` turn, persist its transcript, and validate JSON output."""
        spec = self._specs.get(stage)
        if spec is None:
            raise OmpRunnerError(f"unknown omp stage: {stage!r}")
        base_prompt = load_stage_prompt(stage)
        for key, value in (prompt_vars or {}).items():
            base_prompt = base_prompt.replace("{" + key + "}", str(value))
        live_cost, live_time = self.ceiling_for(stage)
        effective_time = int(live_time if max_time_s is None else max_time_s)
        effective_cost = float(live_cost if max_cost_usd is None else max_cost_usd)
        full_prompt = (
            f"{base_prompt.strip()}\n\n"
            f"## Wall clock\n\nYou have {effective_time} seconds of wall clock. The factory "
            "stops the turn at that deadline, and a turn that ends without the final JSON "
            "object is a failed turn: stop researching in time and emit the JSON object as "
            f"your answer.\n\n"
            f"## Stage Input\n\n{context_block.strip()}\n"
        )
        if max_prompt_chars is not None and len(full_prompt) > max_prompt_chars:
            # The prompt travels on stdin, so this is a context limit, not argv;
            # refuse rather than send a turn the model cannot read.
            return OmpRunResult(
                ok=False,
                stage=stage,
                returncode=None,
                transcript_path=str(self.transcript_path(stage, run_id, transcript_dir)),
                error_class="prompt_over_budget",
                error_detail=(
                    f"assembled prompt is {len(full_prompt)} chars, over the "
                    f"{max_prompt_chars}-char budget"
                ),
            )

        transcript_dir.mkdir(parents=True, exist_ok=True)
        session_dir = transcript_dir / f"omp-session-{run_id}"
        session_dir.mkdir(parents=True, exist_ok=True)
        transcript_path = self.transcript_path(stage, run_id, transcript_dir)

        cmd = self.build_command(
            spec,
            cwd=cwd,
            session_dir=session_dir,
            max_cost_usd=effective_cost,
            max_time_s=effective_time,
        )

        transcript_handle = transcript_path.open("w", encoding="utf-8")
        pid_path = transcript_path.with_suffix(".pid")
        started = time.monotonic()
        # Values the boundary line reports when the turn ends; a failed spawn never sets them.
        returncode: int | None = None
        stdout_lines: list[str] = []
        cost_usd = 0.0
        tokens_in = 0
        tokens_out = 0
        start_line = (
            f"# factory start stage={stage} item={item_id or '-'} run={run_id} "
            f"model={self.model_for(stage) or '-'} prompt_chars={len(full_prompt)} "
            f"tools={len(spec.tools)} max_time={effective_time}s "
            f"max_cost=${effective_cost:.2f}"
        )
        transcript_handle.write(start_line + "\n")
        _forward(on_output, start_line)
        try:
            try:
                returncode, stdout_lines, hard_timeout = self._pump(
                    cmd,
                    cwd,
                    transcript_handle,
                    on_output,
                    effective_time,
                    run_id,
                    full_prompt,
                    pid_path,
                )
            except OSError as exc:
                return OmpRunResult(
                    ok=False,
                    stage=stage,
                    returncode=None,
                    transcript_path=str(transcript_path),
                    error_class="exec_error",
                    error_detail=f"failed to execute {self._omp_bin}: {exc}",
                    command=cmd,
                )
            raw_out = "".join(stdout_lines)
            session_id = _stream_session_id(raw_out)
            if hard_timeout:
                return OmpRunResult(
                    ok=False,
                    stage=stage,
                    returncode=124,
                    session_id=session_id,
                    transcript_path=str(transcript_path),
                    error_class="timeout",
                    error_detail=f"omp timed out after {effective_time}s",
                    command=cmd,
                )

            final_text, cost_usd, tokens_in, tokens_out, model, provider = (
                parse_omp_json_stream(raw_out)
            )
            nudged = False
            # A turn that ends without the stage's JSON object (wall clock or a tool
            # loop) still has its evidence in the session: one tool-free resume turns
            # it into the answer.  A session that never started cannot be salvaged.
            if returncode in (0, 1) and _json_object_or_none(final_text) is None:
                if session_id:
                    finish_cmd = self.build_command(
                        spec,
                        cwd=cwd,
                        session_dir=session_dir,
                        max_cost_usd=max_cost_usd,
                        max_time_s=FINISH_TURN_MAX_TIME_S,
                        tools=(),
                        resume=session_id,
                    )
                    try:
                        _nrc, finish_lines, finish_timeout = self._pump(
                            finish_cmd,
                            cwd,
                            transcript_handle,
                            on_output,
                            FINISH_TURN_MAX_TIME_S,
                            run_id,
                            FINISH_PROMPT,
                            pid_path,
                        )
                    except OSError:
                        finish_lines, finish_timeout = [], True
                    if not finish_timeout:
                        nudged = True
                        raw_out += "".join(finish_lines)
                        (
                            final_text,
                            cost_usd,
                            tokens_in,
                            tokens_out,
                            model,
                            provider,
                        ) = parse_omp_json_stream(raw_out)
        finally:
            try:
                raw = "".join(stdout_lines)
                turns = 0
                for raw_line in stdout_lines:
                    if '"turn_end"' in raw_line:
                        try:
                            event = json.loads(raw_line)
                        except ValueError:
                            continue
                        if isinstance(event, dict) and event.get("type") == "turn_end":
                            turns += 1
                end_line = (
                    f"# factory end stage={stage} run={run_id} exit={returncode} "
                    f"duration={time.monotonic() - started:.1f}s turns={turns} "
                    f"tokens_in={tokens_in} tokens_out={tokens_out} "
                    f"cost=${max(cost_usd, _stream_usage_cost(raw)):.6f}"
                )
                transcript_handle.write(end_line + "\n")
                transcript_handle.flush()
                _forward(on_output, end_line)
            except OSError:
                pass  # a lost boundary write must not hide the turn's result
            transcript_handle.close()

        # rc is the stage turn's own exit code: a finish turn that answered does not
        # turn a completed turn into a failure, and one that failed does not hide it.
        cost_usd = max(cost_usd, _stream_usage_cost(raw_out))
        truncations: list[dict[str, Any]] = []
        try:
            payload_obj = _extract_json_object(final_text)
            payload_obj, truncations = truncate_support_payload(stage, payload_obj)
            validated = validate_stage_payload(stage, payload_obj)
        except OmpSchemaError as exc:
            failure = exc
        else:
            return OmpRunResult(
                ok=True,
                stage=stage,
                returncode=returncode,
                payload=validated,
                raw_text=final_text,
                cost_usd=cost_usd,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model=model,
                provider=provider,
                session_id=session_id,
                transcript_path=str(transcript_path),
                truncations=tuple(truncations),
                command=cmd,
            )

        detail = _stream_tail(raw_out) or "no output"
        if returncode == 124:
            return OmpRunResult(
                ok=False,
                stage=stage,
                returncode=124,
                raw_text=final_text,
                cost_usd=cost_usd,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model=model,
                provider=provider,
                session_id=session_id,
                transcript_path=str(transcript_path),
                truncations=tuple(truncations),
                error_class="timeout",
                error_detail=f"omp exited 124 (timeout): {detail}",
                command=cmd,
            )
        if returncode == 3:
            return OmpRunResult(
                ok=False,
                stage=stage,
                returncode=3,
                raw_text=final_text,
                cost_usd=cost_usd,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model=model,
                provider=provider,
                session_id=session_id,
                transcript_path=str(transcript_path),
                truncations=tuple(truncations),
                error_class="budget_exceeded",
                error_detail=f"omp exited 3 (max-cost exceeded): {detail}",
                command=cmd,
            )
        if returncode != 0:
            return OmpRunResult(
                ok=False,
                stage=stage,
                returncode=returncode,
                raw_text=final_text,
                cost_usd=cost_usd,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model=model,
                provider=provider,
                session_id=session_id,
                transcript_path=str(transcript_path),
                truncations=tuple(truncations),
                error_class="nonzero_exit",
                error_detail=f"omp exited {returncode}{' after a finish turn' if nudged else ''}: {detail}",
                command=cmd,
            )

        return OmpRunResult(
            ok=False,
            stage=stage,
            returncode=returncode,
            raw_text=final_text,
            cost_usd=cost_usd,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
            provider=provider,
            session_id=session_id,
            transcript_path=str(transcript_path),
            truncations=tuple(truncations),
            error_class="empty_response" if not final_text.strip() else "schema_error",
            error_detail=(
                f"{failure} (omp exited {returncode}, last events: {_stream_tail(raw_out, 300)})"
                if not final_text.strip()
                else str(failure)
            ),
            command=cmd,
        )

"""Adjudicate one deterministic screen refusal with a single bounded model turn.

``discovery_screen`` is deterministic and blunt: ``existing_better`` and
``low_confidence`` refuse a card on evidence signals without reading the model
card, and ``supersede_required`` names a refusal the screen cannot decide on its
own. This module gives one reviewer turn the card verbatim, the fired signals,
every shipped arm of the matched family, and a short census, and asks for one of
three verdicts.

``admit`` only lets the card proceed to the queue; it never ships anything. A
newer checkpoint of a shipped family is a ``supersede`` candidate and still
passes the re-pin evidence gate before it can replace an arm.

Fail-closed: an error, a timeout, or an unparseable answer returns the refusal,
with the raw response tail kept for the event payload.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import time
from typing import Any, Iterable, Mapping

from autofactory.discovery_screen import ScreenVerdict
from autofactory.omp_runner import OmpRunner
from autofactory.recipe_index import (
    RecipeArm,
    match_candidate,
    normalize_family,
)

# One adjudication turn; the stage's prompt is ``prompts/discovery_review.md``.
REVIEW_STAGE = "discovery_screen_review"
# The refusals one reviewer turn may overturn. ``supersede_required`` is reserved
# for a screener that cannot decide on its own.
REVIEWABLE_REASONS = frozenset({"existing_better", "low_confidence", "supersede_required"})
DECISIONS = frozenset({"admit", "supersede", "reject"})
CAP_SKIP_REASON = "review_skipped: cap"
# The card, its arms and the census brief are small; a card large enough to blow
# this is not one a reviewer can read in one turn, so the turn is refused.
PROMPT_BUDGET_CHARS = 40_000
# The event payload keeps only the tail: enough to see why a turn failed.
RAW_TAIL_CHARS = 600


@dataclass(frozen=True)
class ReviewContext:
    """Where one review turn runs: the runner, the tree, and the sweep's id."""

    omp: OmpRunner
    repo_dir: Path
    transcript_dir: Path
    run_id: str


@dataclass(frozen=True)
class RefusalReview:
    """One adjudication; ``reject`` is the fail-closed default."""

    decision: str = "reject"
    supersedes: str | None = None
    reason: str = ""
    model: str = ""
    cost_usd: float = 0.0
    duration_s: float = 0.0
    raw_tail: str = ""


def reviewable(verdict: ScreenVerdict) -> bool:
    """Only a refusal the reviewer may overturn is offered to one."""
    return not verdict.accepted and verdict.reason in REVIEWABLE_REASONS


def family_of(candidate: Mapping[str, Any]) -> str:
    """The candidate's family key, the same one the screen and census group by."""
    name = str(candidate.get("title") or candidate.get("model_repo") or "")
    return normalize_family(name)


def family_arms(candidate: Mapping[str, Any], arms: Iterable[RecipeArm]) -> list[RecipeArm]:
    """Every shipped arm of the family the screen matched, best first."""
    return [arm for arm in match_candidate(candidate, arms) if not arm.archived]


def _arm_card(arm: RecipeArm) -> dict[str, Any]:
    return {
        "path": arm.path,
        "model": arm.model,
        "model_revision": arm.revision,
        "served": arm.served,
        "family": arm.family,
        "quant": arm.quant,
        "runtime": arm.runtime,
        "context": arm.context,
    }


def census_brief(census: Mapping[str, Any] | None, family: str) -> dict[str, Any]:
    """A few counts, not the 120k census: what the reviewer needs to judge novelty."""
    document = census or {}
    snapshot = document.get("snapshot") or {}
    rows = snapshot.get("families") or []
    row = next(
        (
            item
            for item in rows
            if isinstance(item, Mapping) and item.get("family") == family
        ),
        None,
    )
    return {
        "counts": document.get("counts") or {},
        "stale": bool(document.get("stale")),
        "family": dict(row) if row is not None else None,
        "queued": len(document.get("queued") or []),
        "unlanded": len(document.get("unlanded") or []),
        "marker": str((document.get("summarised") or {}).get("marker") or ""),
    }


def review_payload(
    candidate: Mapping[str, Any],
    verdict: ScreenVerdict,
    quality: Mapping[str, Any] | None,
    arms: Iterable[RecipeArm],
    census: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The Stage Input one reviewer turn reads: the card verbatim and the screen's case."""
    return {
        "card": dict(candidate),
        "screen": {"reason": verdict.reason, "detail": verdict.detail},
        "quality": quality,
        "family_arms": [_arm_card(arm) for arm in family_arms(candidate, arms)],
        "census": census_brief(census, family_of(candidate)),
    }


def _tail(text: str) -> str:
    return str(text or "").strip()[-RAW_TAIL_CHARS:]


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")[:48] or "card"


def review_refusal(
    ctx: ReviewContext,
    cand: Mapping[str, Any],
    verdict: ScreenVerdict,
    quality: Mapping[str, Any] | None,
    arms: Iterable[RecipeArm],
    census: Mapping[str, Any] | None,
    limit_remaining: int,
) -> RefusalReview:
    """One bounded reviewer turn over one refused card; the refusal stands on any doubt."""
    if limit_remaining <= 0:
        return RefusalReview(reason=CAP_SKIP_REASON)
    if not reviewable(verdict):
        return RefusalReview(reason=f"not reviewable: {verdict.reason or 'accepted'}")
    arms = list(arms)
    key = str(cand.get("model_repo") or cand.get("title") or "").strip()
    started = time.monotonic()
    try:
        res = ctx.omp.run_stage(
            REVIEW_STAGE,
            context_block=json.dumps(
                review_payload(cand, verdict, quality, arms, census),
                indent=2,
                sort_keys=True,
            ),
            cwd=ctx.repo_dir,
            transcript_dir=ctx.transcript_dir,
            run_id=f"{ctx.run_id}-review-{_slug(key)}",
            max_prompt_chars=PROMPT_BUDGET_CHARS,
        )
    except Exception as exc:  # a reviewer crash must keep the refusal
        return RefusalReview(
            reason=f"{type(exc).__name__}: {exc}",
            duration_s=round(time.monotonic() - started, 1),
        )
    duration = round(time.monotonic() - started, 1)
    tail = _tail(getattr(res, "raw_text", ""))
    if not res.ok:
        return RefusalReview(
            reason=f"{res.error_class or 'review_failed'}: {res.error_detail or 'no answer'}",
            model=res.model,
            cost_usd=res.cost_usd,
            duration_s=duration,
            raw_tail=tail,
        )
    decision = str(res.payload.get("decision") or "").strip().lower()
    if decision not in DECISIONS:
        return RefusalReview(
            reason=f"unparseable decision {decision!r}",
            model=res.model,
            cost_usd=res.cost_usd,
            duration_s=duration,
            raw_tail=tail,
        )
    supersedes = str(res.payload.get("supersedes") or "").strip() or None
    if decision == "supersede":
        if not any(arm.path == supersedes and not arm.archived for arm in arms):
            return RefusalReview(
                reason=f"named no shipped arm ({supersedes or 'none'})",
                model=res.model,
                cost_usd=res.cost_usd,
                duration_s=duration,
                raw_tail=tail,
            )
    else:
        supersedes = None
    return RefusalReview(
        decision=decision,
        supersedes=supersedes,
        reason=str(res.payload.get("reason") or "").strip() or "no reason given",
        model=res.model,
        cost_usd=res.cost_usd,
        duration_s=duration,
    )

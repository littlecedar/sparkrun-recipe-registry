"""Stage 1: Discovery — bounded read-only MCP sweep with deterministic deduplication.

Novel candidates land on the discovery track's ``intake_new`` holding stage as ``queued``; the
scheduler never dispatches that stage, so a survivor moves to production ``fit_assessment`` by an
explicit operator promote or by the live ``intake_new`` policy in ``stage-policies.json`` (off until
a human enables it), which records every decision on the item under ``spec.intake``. A card that
supersedes a shipped arm — an accepted ``supersedes`` link for a newer checkpoint, or a reviewer
``supersede`` verdict — lands as a ``repin`` card at ``intake_repin`` instead, so the enabled
``intake_repin`` policy can schedule the re-pin.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any, Callable

from autofactory.config import DISCOVERY_REVIEW_PER_SWEEP
from autofactory.db import FactoryDB
from autofactory.discovery_screen import (
    ScreenReportRow,
    capability_matches_for_candidate,
    screen_candidate,
    validate_supersede,
)
from autofactory.discovery_sources import DiscoverySourcesError, load_sources
from autofactory.models import (
    ConflictError,
    GateType,
    Item,
    ItemKind,
    ItemSource,
    ItemStatus,
    RunnerKind,
    Stage,
    Track,
    holding_route_for,
    http_urls,
    utc_now_iso,
)
from autofactory.discovery_quality import score_candidate
from autofactory.discovery_review import (
    ReviewContext,
    review_refusal,
    reviewable,
)
from autofactory.omp_runner import OmpRunner, format_omp_progress
from autofactory.recipe_census import (
    CENSUS_BUDGET_CHARS,
    live_census,
    load_snapshot,
    snapshot_source_commit,
    summarised_census,
)
from autofactory.recipe_index import (
    capability_of_candidate,
    is_feature_candidate,
    match_candidate,
    scan_recipe_arms,
)
from autofactory.workspace import scan_text_hygiene


def _candidate_identity(model_repo: str, source_urls: Any) -> str:
    """A candidate's dedupe key: the model repo, else its first http(s) source URL."""
    repo = (model_repo or "").strip().lower()
    if repo:
        return repo
    urls = http_urls(source_urls)
    return urls[0].lower() if urls else ""


_URL_RE = re.compile(r"http[s]://[^\s<>\"']+")
# A recipe's top-level model line, the one ``collect_known_models`` reads.
_MODEL_LINE_RE = re.compile(r"(?m)^[ \t]*model:[ \t]*['\"]?([^'\"\s#]+)")
_URL_TRAILING = ".,;:!?)]}'\""
TARGETED_URL_CAP = 20
TARGETED_CONTEXT_MAX = 4000
# The census is capped at CENSUS_BUDGET_CHARS; the rest of the stage prompt
# (template, wall clock, sources, live arms, known models) gets this headroom.
# Total stays far inside the model context because the prompt rides on stdin.
DISCOVERY_PROMPT_HEADROOM_CHARS = 30_000
DISCOVERY_PROMPT_BUDGET_CHARS = CENSUS_BUDGET_CHARS + DISCOVERY_PROMPT_HEADROOM_CHARS


def extract_operator_urls(text: str, limit: int = TARGETED_URL_CAP) -> list[str]:
    """URLs a targeted run names, trailing punctuation stripped, deduped, capped."""
    found: list[str] = []
    for url in _URL_RE.findall(str(text or "")):
        clean = url.rstrip(_URL_TRAILING)
        if clean and clean not in found:
            found.append(clean)
        if len(found) >= limit:
            break
    return found


def _repo_head(repo_dir: Path) -> str:
    import subprocess

    try:
        return subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


@dataclass(frozen=True)
class DiscoverySweepResult:
    ok: bool
    discovered: tuple[Item, ...] = ()
    skipped_duplicates: tuple[str, ...] = ()
    screen_report: tuple[ScreenReportRow, ...] = ()
    # One entry per screen refusal handed to the reviewer, shaped for the
    # ``discovery.finished`` event payload.
    reviews: tuple[dict[str, Any], ...] = ()
    cost_usd: float = 0.0
    transcript_path: str = ""
    error: str = ""
    error_class: str = ""


def collect_refused_keys(db: FactoryDB) -> set[str]:
    """Keys a screening pass refused for good; the scout must never re-offer them."""
    return {
        str(row["key"])
        for row in db.list_discovery_refusals()
        if str(row.get("key") or "").strip()
    }


def collect_known_item_keys(db: FactoryDB) -> set[str]:
    """Identities of items already tracked in SQLite; the recipe tree is matched separately."""
    keys: set[str] = set()
    for item in db.list_items(include_dismissed=True):
        repo = str(item.model_repo or "").strip().lower()
        if repo:
            keys.add(repo)
        spec = getattr(item, "spec", None) or {}
        for url in http_urls(spec.get("source_urls") if isinstance(spec, dict) else None):
            clean = str(url or "").strip().lower().rstrip("/")
            if clean:
                keys.add(clean)
    return keys


def collect_known_models(repo_dir: Path, db: FactoryDB) -> set[str]:
    """Collect model repos already tracked in ``recipes/``, ``attic/``, or SQLite ``items``."""
    known: set[str] = set()
    for subdir in ("recipes", "attic"):
        base = repo_dir / subdir
        if not base.is_dir():
            continue
        for yf in base.rglob("*.yaml"):
            try:
                text = yf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in _MODEL_LINE_RE.finditer(text):
                known.add(m.group(1).strip().lower())
    # Dismissed items stay known: GC must not resurrect them as candidates.
    known.update(collect_known_item_keys(db))
    # A refused candidate is terminal: its key stays known to the scout.
    known.update(collect_refused_keys(db))
    return known


def run_discovery_sweep(
    db: FactoryDB,
    omp: OmpRunner,
    *,
    repo_dir: Path,
    transcript_dir: Path,
    run_id: str,
    focus_hint: str = "",
    actor: str = "discovery",
    on_progress: Callable[[str], None] | None = None,
    sources_path: Path | None = None,
    mode: str = "sweep",
    context: str = "",
    review_per_sweep: int = DISCOVERY_REVIEW_PER_SWEEP,
) -> DiscoverySweepResult:
    """Execute one bounded Discovery turn and insert novel candidates at ``discovery/queued``.

    ``sources_path`` names the operator's lead list; a malformed file fails the sweep
    before any ``omp`` turn is spent, and an absent or empty list leaves the context
    exactly as it was. A targeted run is the operator's request alone: it skips the
    sources file, refuses a blank prompt before any ``omp`` call, and carries the
    request and its URLs into the stage context. A refusal the reviewer may overturn
    (``discovery_review.REVIEWABLE_REASONS``) gets one bounded adjudication turn, at
    most ``review_per_sweep`` per sweep; the refusal stands on any doubt.
    """
    mode = str(mode or "sweep").strip().lower()
    request_text = str(context or "").strip()
    if mode == "targeted" and not request_text:
        return DiscoverySweepResult(
            ok=False,
            error="a targeted run needs a request",
            error_class="discovery_context_required",
        )
    if mode not in {"sweep", "targeted"}:
        mode = "sweep"
    operator_urls = extract_operator_urls(request_text) if mode == "targeted" else []
    last_line = ""

    def emit(line: str | None) -> None:
        nonlocal last_line
        if not line or line == last_line:
            return
        last_line = line
        if on_progress is not None:
            try:
                on_progress(line)
            except Exception:
                pass  # progress reporting must never abort the sweep

    sources: list[dict[str, Any]] = []
    if mode == "targeted":
        emit("targeted run: operator sources file skipped")
    elif sources_path is not None:
        try:
            sources = load_sources(sources_path)
        except DiscoverySourcesError as exc:
            return DiscoverySweepResult(ok=False, error=f"discovery_sources: {exc}")
        emit(f"operator sources: {len(sources)}")
    arms = scan_recipe_arms(repo_dir)
    item_keys = collect_known_item_keys(db)
    refused_keys = collect_refused_keys(db)
    known = {arm.model.lower() for arm in arms if arm.model}
    known.update(arm.served.lower() for arm in arms if arm.served)
    known.update(item_keys)
    known.update(refused_keys)
    emit(f"collecting known models: {len(known)}; tracked arms: {len(arms)}")
    live_arms = {
        arm.path: arm.served for arm in arms if not arm.archived and arm.served
    }
    snapshot = load_snapshot(repo_dir)
    stale = bool(snapshot) and snapshot_source_commit(snapshot) != _repo_head(repo_dir)
    if stale:
        emit(
            "census_stale: tools/recipe-census.json was generated at "
            f"{snapshot_source_commit(snapshot) or 'an unknown commit'}"
        )
    census = summarised_census(
        live_census(snapshot, db.list_items(include_dismissed=True), stale=stale)
    )
    if "summarised" in census:
        emit(str(census["summarised"]["marker"]))
    operator_request = {
        "mode": mode,
        "operator_request": request_text,
        "operator_urls": operator_urls,
    }
    context = {
        "existing_models_count": len(known),
        "existing_models": sorted(known),
        "census": census,
        "live_arms": live_arms,
        "focus_hint": focus_hint,
        **operator_request,
    }
    if sources:
        context["sources"] = {
            "urls": [row["value"] for row in sources if row["kind"] == "url"],
            "queries": [row["value"] for row in sources if row["kind"] == "query"],
        }
    emit("omp sweep starting")
    res = omp.run_stage(
        "discovery",
        context_block=json.dumps(context, indent=2, sort_keys=True),
        cwd=repo_dir,
        transcript_dir=transcript_dir,
        run_id=run_id,
        on_output=lambda raw_line: emit(format_omp_progress(raw_line)),
        max_prompt_chars=DISCOVERY_PROMPT_BUDGET_CHARS,
    )
    if not res.ok:
        return DiscoverySweepResult(
            ok=False,
            cost_usd=res.cost_usd,
            transcript_path=res.transcript_path,
            error=f"{res.error_class}: {res.error_detail}",
            error_class=res.error_class,
        )

    created: list[Item] = []
    skipped: list[str] = []
    report: list[ScreenReportRow] = []
    reviews: list[dict[str, Any]] = []
    review_cost = 0.0
    review_ctx = ReviewContext(
        omp=omp, repo_dir=repo_dir, transcript_dir=transcript_dir, run_id=run_id
    )
    seen_batch: set[str] = set()
    items = db.list_items(include_dismissed=True)

    def reject(title: str, model_repo: str, reason: str, detail: str) -> None:
        report.append(ScreenReportRow(title, model_repo, "rejected", reason, detail))
        label = model_repo or title or "unknown"
        emit(f"screened out: {label} ({reason}: {detail})")

    for cand in res.payload.get("candidates", []):
        title = str(cand.get("title") or "").strip()
        model_repo = str(cand.get("model_repo") or "").strip()
        source_urls = list(cand.get("source_urls") or [])
        key = _candidate_identity(model_repo, source_urls)
        raw_link = cand.get("supersedes")
        link = (
            validate_supersede(
                raw_link, card=cand, repo_dir=repo_dir, arms=arms, items=items
            )
            if raw_link is not None
            else None
        )
        extra: dict[str, Any] = {}
        if link is not None:
            if link.accepted:
                extra["supersedes"] = {
                    "recipe_path": str(raw_link["recipe_path"]).strip(),
                    "served_model_name": str(raw_link["served_model_name"]).strip(),
                    "why": str(raw_link.get("why") or "").strip(),
                }
            else:
                extra["supersede_refused"] = {
                    "reason": link.reason,
                    "detail": link.detail,
                }
                emit(
                    f"supersede link refused: {title or model_repo} "
                    f"({link.reason}: {link.detail})"
                )
        quality = score_candidate(cand, arms=arms, census=census)
        verdict = screen_candidate(
            cand,
            arms=arms,
            items=items,
            census=census,
            quality=quality,
            refused=refused_keys,
        )
        review: dict[str, Any] | None = None
        owner_gate = not verdict.accepted and verdict.reason == "owner_gate_required"
        # A card that supersedes a shipped arm replaces it, so it lands as a re-pin.
        repin = False
        if not verdict.accepted and not owner_gate and not (
            verdict.reason in {"already_published", "supersede_required"}
            and link is not None
            and link.accepted
        ):
            label = model_repo or title or "unknown"
            if reviewable(verdict):
                if len(reviews) < review_per_sweep:
                    outcome = review_refusal(
                        review_ctx,
                        cand,
                        verdict,
                        quality,
                        arms,
                        census,
                        review_per_sweep - len(reviews),
                    )
                    review_cost += outcome.cost_usd
                    review = {
                        "card_key": key or title or "unknown",
                        "screen_reason": verdict.reason,
                        "decision": outcome.decision,
                        "reason": outcome.reason,
                        "model": outcome.model,
                        "cost_usd": round(outcome.cost_usd, 6),
                        "duration_s": outcome.duration_s,
                        "supersedes": outcome.supersedes,
                    }
                    if outcome.raw_tail:
                        review["raw_tail"] = outcome.raw_tail
                    reviews.append(review)
                    emit(
                        f"screen review: {label} {verdict.reason} -> "
                        f"{outcome.decision} ({outcome.reason})"
                    )
                else:
                    emit(f"review_skipped: cap ({label} {verdict.reason})")
            if review is None or review["decision"] == "reject":
                detail = verdict.detail
                if review is not None:
                    detail = f"review: {review['reason']}; screen: {verdict.detail}"
                reject(title, model_repo, verdict.reason, detail)
                skipped.append(key or title or "unknown")
                continue
            if review["decision"] == "supersede":
                repin = True
                if "supersedes" not in extra:
                    target = next(arm for arm in arms if arm.path == review["supersedes"])
                    extra["supersedes"] = {
                        "recipe_path": target.path,
                        "served_model_name": target.served,
                        "why": review["reason"],
                    }
            # Intake re-runs the same screen; the recorded verdict is its excuse.
            extra["screen_review"] = review
        elif verdict.reason == "supersede_required":
            # The accepted link is the screen's own exemption: a newer checkpoint.
            repin = True
        if not key:
            reject(title, model_repo, "in_pipeline", "candidate carries no identity")
            continue
        if key in seen_batch:
            reject(title, model_repo, "duplicate", "repeated in this sweep")
            continue
        if not model_repo and key in item_keys:
            reject(title, model_repo, "in_pipeline", "an item already carries this URL")
            skipped.append(key)
            continue
        seen_batch.add(key)
        feature = is_feature_candidate(cand)
        matches = match_candidate(cand, arms)
        cap_matches = (
            capability_matches_for_candidate(cand, arms) if feature else []
        )
        all_matches: list[Any] = []
        seen_paths: set[str] = set()
        for arm in [*matches, *cap_matches]:
            if arm.path in seen_paths:
                continue
            seen_paths.add(arm.path)
            all_matches.append(arm)
        shipped = next((arm for arm in all_matches if not arm.archived), None)
        raw_why = cand.get("why_not_duplicate")
        why = raw_why.strip() if isinstance(raw_why, str) else ""
        if all_matches:
            extra["matched_recipes"] = [arm.path for arm in all_matches]
        if cap_matches:
            extra["capability_matches"] = [arm.path for arm in cap_matches]
        capability_identity = (
            asdict(capability_of_candidate(cand)) if feature else {}
        )
        if capability_identity:
            extra["capability"] = capability_identity
        if shipped is not None and why:
            extra.update(
                {"existing_recipe": shipped.path, "why_not_duplicate": why}
            )
        if owner_gate:
            extra["owner_gate_required"] = {
                "reason": verdict.reason,
                "detail": verdict.detail,
                "runtime_name": str(cand.get("runtime_name") or "").strip(),
                "matched_recipes": [arm.path for arm in all_matches],
                "capability": capability_identity,
            }
        kind = ItemKind.REPIN if repin else ItemKind(cand["kind"])
        route_track, route_stage = holding_route_for(kind, ItemSource.DISCOVERY)
        item = db.create_item(
            kind=kind,
            title=title,
            model_repo=model_repo,
            model_revision=str(cand.get("model_revision") or "").strip(),
            runtime_name=str(cand.get("runtime_name") or "").strip(),
            track=route_track,
            stage=route_stage,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={
                "source": "discovery",
                "quantization": str(cand.get("quantization") or "unknown"),
                "license": str(cand.get("license") or "unknown"),
                "source_urls": source_urls,
                "rationale": str(cand.get("rationale") or ""),
                "quality": quality,
                "discovery_mode": mode,
                "operator_request": request_text,
                "operator_urls": operator_urls,
                **extra,
            },
            actor=actor,
        )
        if owner_gate:
            runtime_name = str(cand.get("runtime_name") or "").strip() or "new"
            question = (
                f"Approve {runtime_name} route for already-served steering capability?"
            )
            db.open_gate(
                item.id,
                GateType.POST_FIT,
                "New runtime route for already-served capability",
                details={
                    "decision_kind": "cutover",
                    "boundary": "cutover",
                    "boundary_kind": "cutover",
                    "requires_owner_authority": True,
                    "question": question,
                    "why": verdict.detail,
                    "matched_recipes": [arm.path for arm in all_matches],
                    "capability": capability_identity,
                },
                actor=actor,
                pause_item=True,
                owner_only=True,
                force_pending=True,
            )
            item = db.get_item(item.id) or item
            created.append(item)
            report.append(
                ScreenReportRow(title, model_repo, "accepted", "owner_gate_required", verdict.detail)
            )
            emit(f"candidate owner gate: {item.title} ({verdict.reason}: {verdict.detail})")
            continue
        created.append(item)
        report.append(ScreenReportRow(title, model_repo, "accepted"))
        emit(f"candidate accepted: {item.title} ({model_repo or key})")

    emit(f"sweep complete: {len(created)} accepted, {len(skipped)} skipped")
    return DiscoverySweepResult(
        ok=True,
        discovered=tuple(created),
        skipped_duplicates=tuple(skipped),
        screen_report=tuple(report),
        reviews=tuple(reviews),
        cost_usd=res.cost_usd + review_cost,
        transcript_path=res.transcript_path,
    )


# One bounded review of one Discovery card: a new stage, not a stage an item
# can hold, and never dispatched by the scheduler.
REVIEW_STAGE = "discovery_review"
REVIEW_CONTEXT_LIMIT = 2000
REVIEW_FAILURE_LIMIT = 3
REVIEW_CONTENT_KEYS = ("rationale", "existing_recipe", "why_not_duplicate")


@dataclass(frozen=True)
class DiscoveryReviewResult:
    ok: bool
    item: Item | None = None
    verdict: str = ""
    retired: bool = False
    cost_usd: float = 0.0
    transcript_path: str = ""
    error: str = ""
    error_class: str = ""


def review_request_of(spec: Any) -> dict[str, Any]:
    """The card's last review state, or an empty one."""
    value = (spec or {}).get("review_request")
    return dict(value) if isinstance(value, dict) else {}


def _claim_spec(item: Item, *, actor: str, requested_at: str, state: str = "running") -> dict[str, Any]:
    """The claim carried by ``spec.review_request``; content keys untouched."""
    prior = review_request_of(item.spec)
    return {
        "state": state,
        "requested_by": str(prior.get("requested_by") or actor),
        "requested_at": str(prior.get("requested_at") or requested_at),
        "verdict": None,
        "reason": "",
        "error": "",
        "count": int(prior.get("count") or 0),
    }


def _superseded(db: FactoryDB, item: Item, run: Any, verdict: str, actor: str) -> None:
    db.append_event(
        "item",
        item.id,
        "discovery.review_superseded",
        actor=actor,
        payload={"verdict": verdict, "reason": "the card changed while its review ran"},
    )
    db.finish_stage_run(
        run.id,
        status="superseded",
        actor=actor,
        error_class="superseded",
        error_detail="the card changed while its review ran",
    )


def record_review_failure(
    db: FactoryDB,
    item: Item,
    *,
    error: str,
    error_class: str,
    actor: str = "operator",
) -> Item | None:
    """Leave the card's content untouched; record the failure and count it.

    At ``REVIEW_FAILURE_LIMIT`` the message says to decide manually; the card
    stays exactly where it was, so a fourth click is still possible.
    """
    claim = _claim_spec(item, actor=actor, requested_at=utc_now_iso(), state="failed")
    claim["count"] = int(claim["count"]) + 1
    claim["error"] = error[:2000]
    if claim["count"] >= REVIEW_FAILURE_LIMIT:
        claim["error"] += " - decide manually"
    new_spec = dict(item.spec or {})
    new_spec["review_request"] = claim
    try:
        updated = db.update_item(
            item.id, spec=new_spec, expected_version=item.version, actor=actor
        )
    except ConflictError:
        # The card moved on; a superseded review never writes its failure.
        return None
    db.append_event(
        "item",
        item.id,
        "discovery.review_failed",
        actor=actor,
        payload={
            "error": claim["error"],
            "error_class": error_class,
            "count": claim["count"],
            "decide_manually": claim["count"] >= REVIEW_FAILURE_LIMIT,
        },
    )
    return updated


def run_discovery_review(
    db: FactoryDB,
    omp: OmpRunner,
    item: Item,
    *,
    repo_dir: Path,
    transcript_dir: Path,
    context: str = "",
    actor: str = "operator",
) -> DiscoveryReviewResult:
    """One bounded read-only turn over one Discovery card; writes only on a verdict."""
    attempt = item.retry_count + 1
    run_id = db.new_run_id()
    run = db.create_stage_run(
        item_id=item.id,
        stage=item.stage,
        attempt=attempt,
        runner_kind=RunnerKind.OMP,
        run_id=run_id,
        log_path=str(omp.transcript_path(REVIEW_STAGE, run_id, transcript_dir)),
        actor=actor,
    )
    arms = scan_recipe_arms(repo_dir)
    live_arms = {arm.path: arm.served for arm in arms if not arm.archived and arm.served}
    spec = item.spec or {}
    card = {
        "title": item.title,
        "model_repo": item.model_repo,
        "kind": item.kind.value,
        "rationale": str(spec.get("rationale") or ""),
        "source_urls": list(spec.get("source_urls") or []),
        "existing_recipe": str(spec.get("existing_recipe") or ""),
        "why_not_duplicate": str(spec.get("why_not_duplicate") or ""),
    }
    snapshot = load_snapshot(repo_dir)
    stale = bool(snapshot) and snapshot_source_commit(snapshot) != _repo_head(repo_dir)
    payload_in = {
        "card": card,
        "operator_context": str(context or "")[:REVIEW_CONTEXT_LIMIT],
        "live_arms": live_arms,
        "census": summarised_census(
            live_census(snapshot, db.list_items(include_dismissed=True), stale=stale)
        ),
        "quality": spec.get("quality") if isinstance(spec.get("quality"), dict) else None,
    }
    res = omp.run_stage(
        REVIEW_STAGE,
        context_block=json.dumps(payload_in, indent=2, sort_keys=True),
        cwd=repo_dir,
        transcript_dir=transcript_dir,
        run_id=run.id,
        item_id=item.id,
        max_prompt_chars=DISCOVERY_PROMPT_BUDGET_CHARS,
    )
    if not res.ok:
        db.finish_stage_run(
            run.id,
            status="failed",
            cost_usd=res.cost_usd,
            tokens_in=res.tokens_in,
            tokens_out=res.tokens_out,
            model=res.model,
            provider=res.provider,
            log_path=res.transcript_path,
            error_class=res.error_class,
            error_detail=res.error_detail,
            actor=actor,
        )
        failure = res.error_detail or res.error_class or "review turn failed"
        record_review_failure(
            db, item, error=failure, error_class=res.error_class, actor=actor
        )
        return DiscoveryReviewResult(
            ok=False,
            item=item,
            cost_usd=res.cost_usd,
            transcript_path=res.transcript_path,
            error=failure,
            error_class=res.error_class,
        )

    payload = res.payload
    verdict = str(payload.get("verdict") or "")
    reason = str(payload.get("reason") or "").strip()
    evidence = [str(entry) for entry in payload.get("evidence") or []]
    before = {key: spec.get(key) for key in REVIEW_CONTENT_KEYS}

    def fail_guard(message: str) -> DiscoveryReviewResult:
        db.finish_stage_run(
            run.id,
            status="failed",
            cost_usd=res.cost_usd,
            tokens_in=res.tokens_in,
            tokens_out=res.tokens_out,
            model=res.model,
            provider=res.provider,
            output=payload,
            log_path=res.transcript_path,
            error_class="guard_refused",
            error_detail=message,
            actor=actor,
        )
        record_review_failure(
            db, item, error=message, error_class="guard_refused", actor=actor
        )
        return DiscoveryReviewResult(
            ok=False,
            item=item,
            verdict=verdict,
            cost_usd=res.cost_usd,
            transcript_path=res.transcript_path,
            error=message,
            error_class="guard_refused",
        )

    new_spec = dict(spec)
    if verdict == "accepted":
        rationale = str(payload.get("rationale") or "").strip()
        existing = str(payload.get("existing_recipe") or "").strip()
        why = str(payload.get("why_not_duplicate") or "").strip()
        if not rationale:
            return fail_guard("accepted review left the rationale empty")
        if existing and existing not in live_arms:
            return fail_guard(
                f"existing_recipe {existing!r} is not a scanned live arm"
            )
        if bool(existing) != bool(why):
            return fail_guard(
                "why_not_duplicate must be non-empty exactly when existing_recipe is"
            )
        for key, text in (
            ("rationale", rationale),
            ("existing_recipe", existing),
            ("why_not_duplicate", why),
        ):
            findings = scan_text_hygiene(f"discovery/{item.id}:{key}", text)
            if findings:
                return fail_guard(
                    f"{key} failed the prose hygiene scan: {findings[0].summary}"
                )
        new_spec["rationale"] = rationale
        if existing:
            new_spec["existing_recipe"] = existing
            new_spec["why_not_duplicate"] = why
        else:
            new_spec.pop("existing_recipe", None)
            new_spec.pop("why_not_duplicate", None)
        after = {key: new_spec.get(key) for key in REVIEW_CONTENT_KEYS}
    elif verdict == "rejected":
        after = before
    else:  # the validator refuses this, so it is a defensive refusal only
        return fail_guard(f"unknown review verdict {verdict!r}")

    claim = _claim_spec(item, actor=actor, requested_at=utc_now_iso(), state="reviewed")
    claim["verdict"] = verdict
    claim["reason"] = reason
    new_spec["review_request"] = claim
    event_payload = {
        "verdict": verdict,
        "reason": reason,
        "evidence": evidence,
        "requested_by": claim["requested_by"],
        "requested_at": claim["requested_at"],
        "applied_by": actor,
        "applied_at": utc_now_iso(),
        "before": before,
        "after": after,
    }
    retired = False
    try:
        if verdict == "rejected":
            updated = db.transition_item(
                item.id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                expected_version=item.version,
                actor=actor,
                reason=reason,
                updates={"spec": new_spec},
                allow_pending_gates=True,
            )
            retired = True
        else:
            updated = db.update_item(
                item.id, spec=new_spec, expected_version=item.version, actor=actor
            )
    except ConflictError:
        _superseded(db, item, run, verdict, actor)
        return DiscoveryReviewResult(
            ok=False,
            item=item,
            verdict=verdict,
            cost_usd=res.cost_usd,
            transcript_path=res.transcript_path,
            error="the card changed while its review ran",
            error_class="superseded",
        )

    db.finish_stage_run(
        run.id,
        status="succeeded",
        cost_usd=res.cost_usd,
        tokens_in=res.tokens_in,
        tokens_out=res.tokens_out,
        model=res.model,
        provider=res.provider,
        output=payload,
        log_path=res.transcript_path,
        actor=actor,
    )
    db.append_event(
        "item", item.id, "discovery.review_applied", actor=actor, payload=event_payload
    )
    return DiscoveryReviewResult(
        ok=True,
        item=updated,
        verdict=verdict,
        retired=retired,
        cost_usd=res.cost_usd,
        transcript_path=res.transcript_path,
    )

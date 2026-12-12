"""Stage 1: Discovery — bounded read-only MCP sweep with deterministic deduplication.

Novel candidates land in the ``Stage.DISCOVERY`` holding stage as ``queued``; the scheduler never
dispatches that stage, so a survivor moves to ``fit_assessment`` by an explicit operator promote or
by the ``[scheduler.intake]`` policy (``enabled``, ``per_tick``, ``per_day``, ``kinds``,
``min_age_s``, ``max_in_flight``; off until a human enables it), which records every decision on
the item under ``spec.intake``.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Callable

from autofactory.db import FactoryDB
from autofactory.discovery_screen import (
    ScreenReportRow,
    screen_candidate,
    validate_supersede,
)
from autofactory.discovery_sources import DiscoverySourcesError, load_sources
from autofactory.models import Item, ItemKind, ItemSource, ItemStatus, Stage, http_urls
from autofactory.omp_runner import OmpRunner, format_omp_progress
from autofactory.recipe_index import match_candidate, scan_recipe_arms


def _candidate_identity(model_repo: str, source_urls: Any) -> str:
    """A candidate's dedupe key: the model repo, else its first http(s) source URL."""
    repo = (model_repo or "").strip().lower()
    if repo:
        return repo
    urls = http_urls(source_urls)
    return urls[0].lower() if urls else ""


@dataclass(frozen=True)
class DiscoverySweepResult:
    ok: bool
    discovered: tuple[Item, ...] = ()
    skipped_duplicates: tuple[str, ...] = ()
    screen_report: tuple[ScreenReportRow, ...] = ()
    cost_usd: float = 0.0
    transcript_path: str = ""
    error: str = ""
    error_class: str = ""


def collect_known_item_keys(db: FactoryDB) -> set[str]:
    """Identities of items already tracked in SQLite; the recipe tree is matched separately."""
    keys: set[str] = set()
    for item in db.list_items(include_dismissed=True):
        identity = _candidate_identity(
            item.model_repo, (getattr(item, "spec", None) or {}).get("source_urls")
        )
        if identity:
            keys.add(identity)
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
) -> DiscoverySweepResult:
    """Execute one bounded Discovery turn and insert novel candidates at ``discovery/queued``.

    ``sources_path`` names the operator's lead list; a malformed file fails the sweep
    before any ``omp`` turn is spent, and an absent or empty list leaves the context
    exactly as it was.
    """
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
    if sources_path is not None:
        try:
            sources = load_sources(sources_path)
        except DiscoverySourcesError as exc:
            return DiscoverySweepResult(ok=False, error=f"discovery_sources: {exc}")
        emit(f"operator sources: {len(sources)}")
    arms = scan_recipe_arms(repo_dir)
    item_keys = collect_known_item_keys(db)
    known = {arm.model.lower() for arm in arms if arm.model}
    known.update(arm.served.lower() for arm in arms if arm.served)
    known.update(item_keys)
    emit(f"collecting known models: {len(known)}; tracked arms: {len(arms)}")
    live_arms = {
        arm.path: arm.served for arm in arms if not arm.archived and arm.served
    }
    context = {
        "existing_models_count": len(known),
        "existing_models_sample": sorted(known)[:80],
        "live_arms": live_arms,
        "focus_hint": focus_hint,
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
        verdict = screen_candidate(cand, arms=arms, items=items)
        if not verdict.accepted and not (
            verdict.reason == "already_published" and link is not None and link.accepted
        ):
            reject(title, model_repo, verdict.reason, verdict.detail)
            skipped.append(key or title or "unknown")
            continue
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
        matches = match_candidate(cand, arms)
        shipped = next((arm for arm in matches if not arm.archived), None)
        archived = next((arm for arm in matches if arm.archived), None)
        raw_why = cand.get("why_not_duplicate")
        why = raw_why.strip() if isinstance(raw_why, str) else ""
        if shipped is not None:
            if link is not None and link.accepted:
                # The valid supersede link is what makes the shipped match acceptable.
                pass
            elif not why:
                reject(title, model_repo, "already_published", f"already ships in {shipped.path}")
                skipped.append(key)
                continue
            else:
                extra.update(
                    {"existing_recipe": shipped.path, "why_not_duplicate": why}
                )
        elif archived is not None:
            reject(title, model_repo, "deprecated_attic", f"only variant is retired: {archived.path}")
            skipped.append(key)
            continue
        item = db.create_item(
            kind=ItemKind(cand["kind"]),
            title=title,
            model_repo=model_repo,
            model_revision=str(cand.get("model_revision") or "").strip(),
            runtime_name=str(cand.get("runtime_name") or "").strip(),
            stage=Stage.DISCOVERY,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={
                "source": "discovery",
                "quantization": str(cand.get("quantization") or "unknown"),
                "license": str(cand.get("license") or "unknown"),
                "source_urls": source_urls,
                "rationale": str(cand.get("rationale") or ""),
                **extra,
            },
            actor=actor,
        )
        created.append(item)
        report.append(ScreenReportRow(title, model_repo, "accepted"))
        emit(f"candidate accepted: {item.title} ({model_repo or key})")

    emit(f"sweep complete: {len(created)} accepted, {len(skipped)} skipped")
    return DiscoverySweepResult(
        ok=True,
        discovered=tuple(created),
        skipped_duplicates=tuple(skipped),
        screen_report=tuple(report),
        cost_usd=res.cost_usd,
        transcript_path=res.transcript_path,
    )

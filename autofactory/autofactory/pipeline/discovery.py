"""Stage 1: Discovery — bounded read-only MCP sweep with deterministic deduplication.

Novel candidates land in the ``Stage.DISCOVERY`` holding stage as ``queued``; the scheduler never
dispatches that stage, so an operator promotes each survivor to ``fit_assessment`` explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Callable

from autofactory.db import FactoryDB
from autofactory.discovery_sources import DiscoverySourcesError, load_sources
from autofactory.models import Item, ItemKind, ItemSource, ItemStatus, Stage, http_urls
from autofactory.omp_runner import OmpRunner, format_omp_progress


_MODEL_LINE_RE = re.compile(r"(?m)^\s*model\s*:\s*['\"]?([^'\"\s#]+)['\"]?")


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
    cost_usd: float = 0.0
    transcript_path: str = ""
    error: str = ""
    error_class: str = ""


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
    for item in db.list_items():
        identity = _candidate_identity(
            item.model_repo, (getattr(item, "spec", None) or {}).get("source_urls")
        )
        if identity:
            known.add(identity)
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
    known = collect_known_models(repo_dir, db)
    emit(f"collecting known models: {len(known)}")
    context = {
        "existing_models_count": len(known),
        "existing_models_sample": sorted(known)[:80],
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
    seen_batch: set[str] = set()

    for cand in res.payload.get("candidates", []):
        model_repo = str(cand.get("model_repo") or "").strip()
        source_urls = list(cand.get("source_urls") or [])
        key = _candidate_identity(model_repo, source_urls)
        if not key or key in known or key in seen_batch:
            label = key or str(cand.get("title") or "unknown")
            skipped.append(label)
            emit(f"duplicate skipped: {label}")
            continue
        seen_batch.add(key)
        item = db.create_item(
            kind=ItemKind(cand["kind"]),
            title=str(cand["title"]).strip(),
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
            },
            actor=actor,
        )
        created.append(item)
        emit(f"candidate accepted: {item.title} ({model_repo or key})")

    emit(f"sweep complete: {len(created)} accepted, {len(skipped)} skipped")
    return DiscoverySweepResult(
        ok=True,
        discovered=tuple(created),
        skipped_duplicates=tuple(skipped),
        cost_usd=res.cost_usd,
        transcript_path=res.transcript_path,
    )

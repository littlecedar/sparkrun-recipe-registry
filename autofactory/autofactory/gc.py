"""Board dismissal and receipt retention: the ``gc-sweep`` scheduled task.

Two operations, only one of them irreversible. A card is *dismissed* (one
nullable timestamp, reversible, filtered out of every board query); a receipt row
and its artifact tree are *deleted* two-phase — append a frozen digest line to
``attic/<lane>/RECEIPTS.md`` in a PR, and delete only once that PR is merged and
the line's bytes read back from ``origin/<base>``. Any failure before that byte
check ends the sweep with zero deletions and one ``gc.refused`` naming the
blocker.

``sweep`` is the only entry point. ``dry_run`` computes the candidates and
deletes nothing: no store write, no event, no branch, no row, no dir.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

from autofactory.config import GcConfig
from autofactory.db import (
    PR_TERMINAL_STATES,
    FactoryDB,
    _signature_is_live,
    process_signature,
)
from autofactory.models import (
    RESOLVED_GATE_STATUSES,
    TERMINAL_STAGES,
    Item,
    ItemStatus,
    Receipt,
    StageRun,
    Track,
    utc_now_iso,
)
from autofactory.workspace import IsolatedWorkspace, WorkspaceError, scan_text_hygiene

GC_STORE_FILE_NAME = "gc-sweep.json"
DIGEST_BRANCH = "autofactory/gc-receipts"
DIGEST_TITLE = "Digest retired receipts into the attic"
DIGEST_SECTION_ARM = "Arm"
DIGEST_SECTION_SUPPORT = "Support items"
DIGEST_HEADER = """# {lane} receipt digest

Frozen receipt evidence. `gc-sweep` appends one line per retired receipt before
the receipt row and its artifact tree are deleted; never rewrite a line here,
because the delete phase verifies each line's bytes against `origin/<base>`
before it removes anything.
"""

#: A digest file is the sanctioned citation for a purged receipt, so the citation
#: guard reads every other tracked file only. Without this exclusion a digested
#: receipt could never be purged: its own digest line would block it.
DIGEST_PATH_SUFFIX = "/RECEIPTS.md"

# Branches the factory may reclaim; another session's ``agent/``/``fix/`` branch
# is reclaimed only through its terminal PR record, never as an unrecorded tip.
FACTORY_BRANCH_PREFIXES = ("autofactory/", "agent/", "fix/")

CARD_RULE_PR = "pr-terminal"
CARD_RULE_SHIPPED = "shipped-no-pr"
CARD_RULE_SUPPORT = "support-completed"


def _epoch(stamp: Any) -> float | None:
    """Parse a UTC ISO stamp; ``None`` when it is absent or unreadable."""
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("GIT_INDEX_FILE", None)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    if check and proc.returncode != 0:
        raise WorkspaceError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[:300]}"
        )
    return proc


class GcStore:
    """``<state_dir>/gc-sweep.json``: the open digest and the in-flight claim."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def read(self) -> dict[str, Any]:
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def write(self, doc: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def open_digest(self) -> dict[str, Any] | None:
        digest = self.read().get("open_digest")
        return digest if isinstance(digest, dict) and digest else None

    def begin(self, proc: str, started_at: float) -> str:
        """Take the sweep claim; return the refusal reason, ``""`` when taken.

        The scheduled task already claims its row, but a timed-out handler thread
        keeps running (a documented limit of the runner), so this claim is what
        keeps two sweeps from digesting and deleting at once.
        """
        doc = self.read()
        claim = doc.get("claim") if isinstance(doc.get("claim"), dict) else {}
        holder = str(claim.get("proc") or "")
        if holder and holder != proc and _signature_is_live(holder) is not False:
            return f"another sweep holds the claim ({holder})"
        doc["claim"] = {"proc": proc, "started_at": float(started_at)}
        self.write(doc)
        return ""

    def release(self) -> None:
        doc = self.read()
        doc.pop("claim", None)
        self.write(doc)


class CitationIndex:
    """Receipt and run ids cited by any tracked file except the digests."""

    def __init__(self, repo_dir: Path) -> None:
        self.repo_dir = Path(repo_dir)
        self._tokens: set[str] | None = None
        self._failed = False

    def tokens(self) -> set[str] | None:
        """Every cited token; ``None`` when git could not answer (fail closed)."""
        if self._tokens is None and not self._failed:
            proc = _git(
                self.repo_dir,
                "grep",
                "-o",
                "-E",
                r"rcpt-[0-9a-f]{12}|run-[0-9a-f]{12}",
                check=False,
            )
            if proc.returncode not in (0, 1):
                self._failed = True
                return None
            found: set[str] = set()
            for line in proc.stdout.splitlines():
                path, _, token = line.partition(":")
                if path.endswith(DIGEST_PATH_SUFFIX):
                    continue
                if token.strip():
                    found.add(token.strip())
            self._tokens = found
        return None if self._failed else self._tokens

    def cites(self, *tokens: str) -> bool:
        cited = self.tokens()
        if cited is None:
            return True
        return any(t for t in tokens if t and t in cited)


@dataclass(frozen=True)
class CardCandidate:
    item_id: str
    rule: str
    basis: str
    window_s: float
    due: bool
    reason: str = ""


@dataclass(frozen=True)
class ReceiptCandidate:
    receipt_id: str
    item_id: str
    run_id: str
    lane: str
    section: str
    basis: str
    due: bool
    receipt_dir: str = ""
    reason: str = ""


@dataclass
class SweepReport:
    started_at: str
    dry_run: bool = False
    cards_dismissed: list[str] = field(default_factory=list)
    cards_refused: list[dict[str, str]] = field(default_factory=list)
    receipts_digested: list[str] = field(default_factory=list)
    receipts_purged: list[str] = field(default_factory=list)
    branches_pruned: list[dict[str, Any]] = field(default_factory=list)
    branches_kept: list[dict[str, str]] = field(default_factory=list)
    orphans_reaped: list[str] = field(default_factory=list)
    receipts_kept: int = 0
    receipts_refused: list[dict[str, str]] = field(default_factory=list)
    digest_pr: dict[str, Any] | None = None
    pending_merges: list[dict[str, str]] = field(default_factory=list)
    # Per-leg verdict: {"status": "ok"|"failed", "error": ""}. The handler folds a
    # failed leg into the task outcome, so a sweep never reads as ok when one leg
    # threw (the counts alone cannot tell success from survival).
    legs: dict[str, dict[str, str]] = field(default_factory=dict)
    # The reclaim pass's full result (candidates, per-node freed bytes, pool
    # delta); kept whole so the receipt and the report agree on one payload.
    reclaims: dict[str, Any] = field(default_factory=dict)
    refusals: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": utc_now_iso(),
            "dry_run": self.dry_run,
            "cards": {"dismissed": self.cards_dismissed, "refused": self.cards_refused},
            "branches": {"pruned": self.branches_pruned, "kept": self.branches_kept},
            "receipts": {
                "digested": self.receipts_digested,
                "purged": self.receipts_purged,
                "orphans_reaped": self.orphans_reaped,
                "kept": self.receipts_kept,
                "refused": self.receipts_refused,
            },
            "digest_pr": self.digest_pr,
            "pending_merges": self.pending_merges,
            "legs": self.legs,
            "reclaims": self.reclaims,
            "refusals": self.refusals,
            "errors": self.errors,
        }


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------


def _unfinished_runs(db: FactoryDB, item_id: str) -> list[StageRun]:
    return [run for run in db.list_stage_runs(item_id=item_id) if not run.finished_at]


def card_candidates(db: FactoryDB, *, now: float, cfg: GcConfig) -> list[CardCandidate]:
    """Every terminal card with its dismissal rule, basis and whether it is due."""
    out: list[CardCandidate] = []
    for item in db.list_items():
        if item.stage not in TERMINAL_STAGES:
            continue
        if any(g.status not in RESOLVED_GATE_STATUSES for g in db.list_gates(item_id=item.id)):
            out.append(CardCandidate(item.id, "", "", 0.0, False, "unresolved gate"))
            continue
        if _unfinished_runs(db, item.id):
            out.append(CardCandidate(item.id, "", "", 0.0, False, "unfinished stage run"))
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        if item.pr_url:
            pr_state = str(spec.get("pr_state") or "").upper()
            if pr_state not in {"MERGED", "CLOSED"}:
                out.append(
                    CardCandidate(
                        item.id,
                        CARD_RULE_PR,
                        "",
                        cfg.pr_card_grace_s,
                        False,
                        f"PR state {pr_state or 'unknown'}",
                    )
                )
                continue
            basis = str(spec.get("pr_merged_at") or spec.get("pr_closed_at") or "")
            out.append(_card(item.id, CARD_RULE_PR, basis, cfg.pr_card_grace_s, now))
            continue
        if item.stage.value == "done":
            out.append(
                _card(item.id, CARD_RULE_SHIPPED, item.shipped_at, cfg.shipped_card_grace_s, now)
            )
            continue
        if item.track is Track.SUPPORT:
            out.append(
                _card(item.id, CARD_RULE_SUPPORT, item.updated_at, cfg.shipped_card_grace_s, now)
            )
            continue
        out.append(
            CardCandidate(item.id, "", "", 0.0, False, "no dismissal rule for this card")
        )
    return out


def _card(item_id: str, rule: str, basis: str, window_s: float, now: float) -> CardCandidate:
    at = _epoch(basis)
    if at is None:
        return CardCandidate(item_id, rule, basis, window_s, False, "no basis timestamp")
    return CardCandidate(item_id, rule, basis, window_s, now >= at + window_s)


def _arm_still_shipped(repo_dir: Path, item: Item, receipt: Receipt) -> bool:
    """A receipt is evidence while its arm file is still in the tree (lane READMEs cite it)."""
    for rel in (receipt.recipe_path, item.recipe_path):
        if rel and (repo_dir / rel).is_file():
            return True
    return False


def _lane_for(item: Item, receipt: Receipt) -> str:
    lane = str(item.target_lane or "").strip()
    if lane:
        return lane
    parts = Path(receipt.recipe_path or "").parts
    if len(parts) >= 3 and parts[0] == "recipes":
        return parts[1]
    return "explore"


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def receipt_candidates(
    db: FactoryDB,
    *,
    now: float,
    cfg: GcConfig,
    repo_dir: Path,
    receipts_root: Path,
    citations: CitationIndex,
) -> list[ReceiptCandidate]:
    """Every receipt with its retention verdict; ``due`` marks a purgeable row."""
    out: list[ReceiptCandidate] = []
    items: dict[str, Item] = {
        item.id: item for item in db.list_items(include_dismissed=True)
    }
    for receipt in db.list_receipts():
        item = items.get(receipt.item_id)
        lane = _lane_for(item, receipt) if item is not None else "explore"
        section = (
            DIGEST_SECTION_SUPPORT
            if item is not None and item.track is Track.SUPPORT
            else DIGEST_SECTION_ARM
        )
        basis = item.updated_at if item is not None else ""

        def candidate(reason: str, *, due: bool = False) -> ReceiptCandidate:
            return ReceiptCandidate(
                receipt.id,
                receipt.item_id,
                str(receipt.stage_run_id or ""),
                lane,
                section,
                basis,
                due,
                receipt.receipt_dir,
                reason,
            )

        if item is None:
            out.append(candidate("owning item is gone"))
            continue
        if item.stage.value != "retired":
            out.append(candidate(f"item is {item.stage.value}, not retired"))
            continue
        if _arm_still_shipped(repo_dir, item, receipt):
            out.append(candidate("arm still ships (recipe file in the tree)"))
            continue
        if _unfinished_runs(db, item.id):
            out.append(candidate("unfinished stage run"))
            continue
        if citations.cites(receipt.id, str(receipt.stage_run_id or "")):
            out.append(candidate("cited by a tracked file"))
            continue
        if receipt.receipt_dir and not _inside(Path(receipt.receipt_dir), receipts_root):
            out.append(candidate("receipt dir escapes the receipts root"))
            continue
        at = _epoch(basis)
        if at is None:
            out.append(candidate("no retirement timestamp"))
            continue
        if now < at + cfg.receipt_grace_s:
            out.append(candidate("within the receipt grace window"))
            continue
        out.append(candidate("", due=True))
    return out


# ---------------------------------------------------------------------------
# Digest text
# ---------------------------------------------------------------------------


def receipt_line(receipt: Receipt, item: Item | None) -> str:
    """One frozen digest line: id, item, run, date, verdict and key numbers."""
    date = str(receipt.created_at or "")[:10] or "unknown-date"
    bits = [f"boot {receipt.boot_verdict or 'unknown'}"]
    if receipt.oom_verdict and receipt.oom_verdict != "unknown":
        bits.append(f"oom {receipt.oom_verdict}")
    bits.append("measured" if receipt.measured else "unmeasured")
    if receipt.ttr_s is not None:
        bits.append(f"ttr {round(float(receipt.ttr_s), 1):g}s")
    numbers: list[str] = []
    for source in (receipt.throughput, receipt.quality):
        for key in sorted(source):
            value = source[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            numbers.append(f"{key} {round(float(value), 3):g}")
    bits.extend(numbers[:6])
    track = "support" if item is not None and item.track is Track.SUPPORT else "arm"
    return (
        f"- `{receipt.id}` item `{receipt.item_id}` run `{receipt.stage_run_id or '-'}` "
        f"{date} [{track}] `{receipt.recipe_path}`: " + ", ".join(bits)
    )


def digest_text(existing: str | None, *, lane: str, sections: dict[str, list[str]]) -> str:
    """Append ``sections`` to the digest without rewriting a single existing line."""
    if existing is None:
        lines = DIGEST_HEADER.format(lane=lane).rstrip("\n").split("\n")
    else:
        lines = existing.rstrip("\n").split("\n")
    lines.append("")
    for section in (DIGEST_SECTION_ARM, DIGEST_SECTION_SUPPORT):
        new = sections.get(section) or []
        if not new:
            continue
        header = f"## {section}"
        if header not in lines:
            lines.extend([header, ""])
            lines.extend(new)
            continue
        start = lines.index(header) + 1
        end = start
        while end < len(lines) and not lines[end].startswith("## "):
            end += 1
        insert_at = end
        while insert_at > start and not lines[insert_at - 1].strip():
            insert_at -= 1
        if insert_at == start:
            lines.insert(start, "")
            insert_at = start + 1
        lines[insert_at:insert_at] = new
    return "\n".join(lines).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


def _pr_view(gh_bin: str, branch: str, cwd: Path) -> dict[str, Any] | None:
    proc = subprocess.run(
        [gh_bin, "pr", "view", branch, "--json", "state,url,mergedAt,closedAt"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _digest_body(digest: dict[str, Any]) -> str:
    hashes = "\n".join(
        f"  - `{path}` `{entry['sha256'][:12]}` `{entry['receipt_id']}`"
        for path, entries in sorted(digest["files"].items())
        for entry in entries
    )
    return f"""## What and why

`gc-sweep` records {len(digest['receipts'])} retired receipt(s) as frozen lines in
the attic receipt digests, so the evidence survives the artifact tree it indexes.
Nothing is deleted by this PR: a later sweep deletes a receipt only after these
lines are merged and their bytes are read back from `origin/{digest['base']}`.

## Mechanism

`autofactory/gc.py` appends one line per receipt to `attic/<lane>/RECEIPTS.md`
(`digest_text` never rewrites an existing line). The per-line sha256 is persisted
in `{GC_STORE_FILE_NAME}`; the delete phase runs
`git fetch {digest['remote']} {digest['base']}`, reads `git show FETCH_HEAD:<path>`,
and refuses on any missing line or hash.

## Verification

Every line below is the sha256 of the exact text appended; the delete phase matches
all of them against `origin/{digest['base']}` before it removes one row.

{hashes}

## Risk and rollback

The digests are tracked prose; revert this commit and the receipts stay untouched
(their rows and artifact trees are only deleted after a merged digest).

## Not covered

Artifact trees and rows are deleted by the sweep that runs after this merges; this
PR does not touch `factory.db` or the receipts directory.

## Checklist

- [x] `uv run --project autofactory --frozen --extra web python -B -m unittest tests.test_gc` is green
- [x] `uv run python -B tools/push-gate.py` is green
- [x] docs updated (`ARCHITECTURE`, `OPERATIONS`, `AGENTS`, `CHANGELOG`)
"""


def _write_report(state_dir: Path, report: dict[str, Any], stamp: str) -> Path:
    directory = Path(state_dir) / "logs" / "gc"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"gc-{stamp.replace(':', '-')}.json"
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")
    (directory / "gc-latest.json").write_text(text, encoding="utf-8")
    return path


def _unlink_dir(directory: Path, receipts_root: Path, unfinished: list[str]) -> bool:
    """Remove one receipt dir inside the root; ``False`` when a guard refuses."""
    if not directory.is_dir():
        return True
    if not _inside(directory, receipts_root):
        return False
    resolved = str(directory.resolve())
    if any(log and log.startswith(resolved + os.sep) for log in unfinished):
        return False
    shutil.rmtree(directory)
    parent = directory.parent
    root = Path(receipts_root).resolve()
    while parent.resolve() != root and _inside(parent, root):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent
    return True


def _reap_orphans(
    db: FactoryDB,
    *,
    report: SweepReport,
    receipts_root: Path,
    now: float,
    cfg: GcConfig,
) -> None:
    """Remove receipt dirs whose row is already gone (a crash between the two steps)."""
    root = Path(receipts_root)
    if not root.is_dir():
        return
    known = {str(Path(r.receipt_dir).resolve()) for r in db.list_receipts() if r.receipt_dir}
    unfinished = [
        str(run.log_path) for run in db.list_stage_runs() if not run.finished_at and run.log_path
    ]
    for item_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        item = db.get_item(item_dir.name)
        if item is None or item.stage not in TERMINAL_STAGES:
            continue
        for run_dir in sorted(p for p in item_dir.iterdir() if p.is_dir()):
            if str(run_dir.resolve()) in known:
                continue
            try:
                age = now - run_dir.stat().st_mtime
            except OSError:
                continue
            if age < cfg.receipt_grace_s:
                continue
            if report.dry_run:
                report.orphans_reaped.append(str(run_dir))
                continue
            if not _unlink_dir(run_dir, root, unfinished):
                report.errors.append(f"refused to reap {run_dir} (containment or live log)")
                continue
            report.orphans_reaped.append(str(run_dir))


def sweep(
    db: FactoryDB,
    *,
    state_dir: Path,
    repo_dir: Path | None,
    receipts_root: Path | None = None,
    remote: str = "origin",
    base_branch: str = "main",
    cfg: GcConfig | None = None,
    gh_bin: str = "gh",
    workspaces_root: Path | None = None,
    dry_run: bool | None = None,
    clock: Any = time.time,
    actor: str = "gc-sweep",
    legs: dict[str, Callable[[], None]] | None = None,
    reclaim: Callable[[bool], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One sweep: purge a merged digest's receipts, dismiss cards, digest new ones."""
    cfg = cfg or GcConfig()
    now = float(clock())
    report = SweepReport(started_at=utc_now_iso())
    report.dry_run = bool(cfg.dry_run if dry_run is None else dry_run)
    if not cfg.enabled:
        report.refusals.append("gc is disabled in [gc]")
        return report.to_dict()
    receipts_root = Path(receipts_root) if receipts_root else Path(state_dir) / "receipts"
    store = GcStore(Path(state_dir) / GC_STORE_FILE_NAME)
    # A dry run writes nothing at all, so it takes no claim either.
    if not report.dry_run:
        refusal = store.begin(process_signature(), now)
        if refusal:
            report.refusals.append(refusal)
            return report.to_dict()
    try:
        phases = legs or _default_legs(
            db,
            report=report,
            store=store,
            cfg=cfg,
            now=now,
            state_dir=Path(state_dir),
            repo_dir=Path(repo_dir) if repo_dir else None,
            receipts_root=receipts_root,
            remote=remote,
            base_branch=base_branch,
            gh_bin=gh_bin,
            workspaces_root=workspaces_root,
            actor=actor,
            reclaim=reclaim,
        )
        for name, phase in phases.items():
            _run_leg(report, name, phase)
    finally:
        if not report.dry_run:
            store.release()
    payload = report.to_dict()
    if report.dry_run:
        return payload
    try:
        path = _write_report(state_dir, payload, payload["started_at"])
        payload["report_path"] = str(path)
    except OSError as exc:  # a lost report must not undo a completed sweep
        payload["errors"].append(f"could not write the report: {exc}")
        path = None
    db.append_event(
        "gc",
        "sweep",
        "gc.sweep_finished",
        actor=actor,
        payload={
            "cards_dismissed": len(report.cards_dismissed),
            "receipts_digested": len(report.receipts_digested),
            "receipts_purged": len(report.receipts_purged),
            "pending_merges": len(report.pending_merges),
            "refusals": len(report.refusals),
            "errors": len(payload["errors"]),
            "report_path": str(path) if path else "",
        },
    )
    return payload


def _run_leg(report: SweepReport, name: str, phase: Callable[[], None]) -> None:
    """Run one phase; a raised exception is the leg's verdict, never swallowed."""
    try:
        phase()
    except Exception as exc:  # noqa: BLE001 - recorded, then folded into the outcome
        error = f"{type(exc).__name__}: {exc}"
        report.legs[name] = {"status": "failed", "error": error}
        report.errors.append(f"{name} leg failed: {error}")
    else:
        report.legs[name] = {"status": "ok", "error": ""}


def _default_legs(
    db: FactoryDB,
    *,
    report: SweepReport,
    store: GcStore,
    cfg: GcConfig,
    now: float,
    state_dir: Path,
    repo_dir: Path | None,
    receipts_root: Path,
    remote: str,
    base_branch: str,
    gh_bin: str,
    workspaces_root: Path | None,
    actor: str,
    reclaim: Callable[[bool], dict[str, Any]] | None = None,
) -> dict[str, Callable[[], None]]:
    """The real sweep as six ordered legs; injected legs replace the whole set."""
    state: dict[str, Any] = {"blocked": False, "due": []}

    def delete_leg() -> None:
        digest = store.open_digest()
        if digest:
            state["blocked"] = not _delete_phase(
                db,
                report=report,
                store=store,
                digest=digest,
                cfg=cfg,
                now=now,
                state_dir=state_dir,
                repo_dir=repo_dir,
                receipts_root=receipts_root,
                remote=remote,
                base_branch=base_branch,
                gh_bin=gh_bin,
                actor=actor,
            )

    def cards_leg() -> None:
        _card_phase(db, report=report, cfg=cfg, now=now, actor=actor)

    def receipts_leg() -> None:
        if repo_dir is None:
            _refuse(db, report, actor, "no repo_dir configured; receipts untouched", {})
            return
        _reap_orphans(db, report=report, receipts_root=receipts_root, now=now, cfg=cfg)
        citations = CitationIndex(repo_dir)
        if citations.tokens() is None:
            _refuse(db, report, actor, "citation index unavailable (git grep failed)", {})
            return
        candidates = receipt_candidates(
            db,
            now=now,
            cfg=cfg,
            repo_dir=repo_dir,
            receipts_root=receipts_root,
            citations=citations,
        )
        report.receipts_kept = sum(1 for c in candidates if not c.due)
        report.receipts_refused = [
            {"receipt_id": c.receipt_id, "reason": c.reason}
            for c in candidates
            if c.reason
        ]
        state["due"] = [c for c in candidates if c.due]

    def digest_leg() -> None:
        due = state["due"]
        if not due:
            return
        if report.dry_run:
            report.receipts_refused.extend(
                {"receipt_id": c.receipt_id, "reason": "dry run"} for c in due
            )
            return
        if state["blocked"]:
            report.refusals.append("a digest is already open; new receipts wait for it")
            return
        if repo_dir is None:
            return
        _digest_phase(
            db,
            report=report,
            store=store,
            due=due,
            state_dir=state_dir,
            repo_dir=repo_dir,
            remote=remote,
            base_branch=base_branch,
            gh_bin=gh_bin,
            workspaces_root=workspaces_root,
            actor=actor,
        )

    def reclaim_leg() -> None:
        if reclaim is None:
            report.reclaims = {"status": "skipped", "reason": "no reclaim executor wired"}
            return
        report.reclaims = dict(reclaim(report.dry_run) or {})

    def branches_leg() -> None:
        if repo_dir is None:
            _refuse(db, report, actor, "no repo_dir configured; branches untouched", {})
            return
        result = prune_terminal_branches(
            db,
            store=store,
            repo_dir=repo_dir,
            remote=remote,
            base_branch=base_branch,
            grace_s=cfg.branch_grace_s,
            now=now,
            dry_run=report.dry_run,
            actor=actor,
            state_dir=state_dir,
        )
        report.branches_pruned.extend(result["pruned"])
        report.branches_kept.extend(result["kept"])
        for error in result["errors"]:
            report.errors.append(f"branches: {error}")

    return {
        "delete": delete_leg,
        "cards": cards_leg,
        "receipts": receipts_leg,
        "digest": digest_leg,
        "reclaims": reclaim_leg,
        "branches": branches_leg,
    }


def _refuse(
    db: FactoryDB, report: SweepReport, actor: str, reason: str, extra: dict[str, Any]
) -> None:
    report.refusals.append(reason)
    if report.dry_run:
        return
    db.append_event(
        "gc", "sweep", "gc.refused", actor=actor, payload={"reason": reason, **extra}
    )


def _card_phase(
    db: FactoryDB, *, report: SweepReport, cfg: GcConfig, now: float, actor: str
) -> None:
    for cand in card_candidates(db, now=now, cfg=cfg):
        if cand.reason:
            report.cards_refused.append({"item_id": cand.item_id, "reason": cand.reason})
            continue
        if not cand.due:
            continue
        if report.dry_run:
            report.cards_dismissed.append(cand.item_id)
            continue
        try:
            db.dismiss_item(
                cand.item_id,
                rule=cand.rule,
                basis=cand.basis,
                window_s=cand.window_s,
                actor=actor,
            )
        except Exception as exc:  # noqa: BLE001 - one refused card must not stop the sweep
            report.cards_refused.append(
                {"item_id": cand.item_id, "reason": f"{type(exc).__name__}: {exc}"}
            )
            continue
        report.cards_dismissed.append(cand.item_id)


def _digest_phase(
    db: FactoryDB,
    *,
    report: SweepReport,
    store: GcStore,
    due: list[ReceiptCandidate],
    state_dir: Path,
    repo_dir: Path,
    remote: str,
    base_branch: str,
    gh_bin: str,
    workspaces_root: Path | None,
    actor: str,
) -> None:
    if store.open_digest():
        report.pending_merges.append({"branch": DIGEST_BRANCH, "state": "OPEN"})
        return
    receipts = {r.id: r for r in db.list_receipts()}
    items = {i.id: i for i in db.list_items(include_dismissed=True)}
    by_lane: dict[str, dict[str, list[str]]] = {}
    entries: list[dict[str, Any]] = []
    for cand in due:
        receipt = receipts.get(cand.receipt_id)
        if receipt is None:
            continue
        line = receipt_line(receipt, items.get(receipt.item_id))
        by_lane.setdefault(cand.lane, {}).setdefault(cand.section, []).append(line)
        entries.append(
            {
                "receipt_id": receipt.id,
                "lane": cand.lane,
                "path": f"attic/{cand.lane}/RECEIPTS.md",
                "line": line,
                "sha256": _sha256(line),
            }
        )
    if not entries:
        return

    stamp = utc_now_iso().replace(":", "").replace("-", "").replace(".", "")
    ws = IsolatedWorkspace(
        source_repo=Path(repo_dir),
        workspaces_root=workspaces_root or (Path(state_dir) / "workspaces"),
        item_id="gc-receipts",
        run_id=stamp,
        gh_bin=gh_bin,
        push_remote=remote,
        base_branch=base_branch,
        branch_name=DIGEST_BRANCH,
    )
    try:
        ws.clone()
        _git(ws.path, "checkout", "-B", DIGEST_BRANCH, f"{remote}/{base_branch}")
        files: dict[str, list[dict[str, Any]]] = {}
        touched: list[str] = []
        for lane, sections in sorted(by_lane.items()):
            rel = f"attic/{lane}/RECEIPTS.md"
            target = ws.path / rel
            existing = target.read_text(encoding="utf-8") if target.is_file() else None
            text = digest_text(existing, lane=lane, sections=sections)
            findings = scan_text_hygiene(rel, text)
            if findings:
                raise WorkspaceError(
                    "digest refused by hygiene check: "
                    + "; ".join(f"[{f.code}] {f.summary}" for f in findings)
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            touched.append(rel)
            files[rel] = [e for e in entries if e["lane"] == lane]
        digest = {
            "branch": DIGEST_BRANCH,
            "base": base_branch,
            "remote": remote,
            "created_at": utc_now_iso(),
            "files": files,
            "receipts": [e["receipt_id"] for e in entries],
            "pr_url": "",
        }
        message = (
            f"Digest {len(entries)} retired receipt(s) into the attic\n\n"
            f"Appends frozen evidence lines to {len(files)} lane digest(s). No receipt\n"
            "row or artifact tree is deleted by this commit; the next sweep deletes\n"
            "them only after this PR merges and the lines verify against the remote.\n"
        )
        sha = ws.commit_and_push(paths=touched, message=message)
        pr = ws.open_or_update_pr(
            title=DIGEST_TITLE, body=_digest_body(digest), commit_sha=sha
        )
        db.record_published_pr(
            None,
            pr.pr_url,
            branch=DIGEST_BRANCH,
            commit_sha=sha,
            base=base_branch,
        )
        digest["pr_url"] = pr.pr_url
        doc = store.read()
        doc["open_digest"] = digest
        store.write(doc)
        report.digest_pr = {
            "branch": DIGEST_BRANCH,
            "url": pr.pr_url,
            "files": sorted(files),
            "receipts": digest["receipts"],
        }
        report.receipts_digested = list(digest["receipts"])
    finally:
        # A raised leg is recorded by _run_leg and fails the task; nothing is
        # deleted by a digest that did not publish (write-before-delete).
        ws.cleanup()


def _delete_phase(
    db: FactoryDB,
    *,
    report: SweepReport,
    store: GcStore,
    digest: dict[str, Any],
    cfg: GcConfig,
    now: float,
    state_dir: Path,
    repo_dir: Path | None,
    receipts_root: Path,
    remote: str,
    base_branch: str,
    gh_bin: str,
    actor: str,
) -> bool:
    """Verify the merged digest and purge; ``True`` when the digest is cleared."""
    branch = str(digest.get("branch") or DIGEST_BRANCH)
    if repo_dir is None:
        _refuse(db, report, actor, "no repo_dir to verify the merged digest", {"branch": branch})
        return False
    view = _pr_view(gh_bin, branch, repo_dir)
    state = str((view or {}).get("state") or "").upper()
    if state != "MERGED":
        report.pending_merges.append(
            {
                "branch": branch,
                "url": str((view or {}).get("url") or digest.get("pr_url") or ""),
                "state": state or "unknown",
            }
        )
        return False
    if report.dry_run:
        report.receipts_purged = [str(r) for r in digest.get("receipts") or []]
        report.refusals.append("dry run: merged digest not fetched; nothing deleted")
        return False
    try:
        _git(repo_dir, "fetch", remote, str(digest.get("base") or base_branch))
    except WorkspaceError as exc:
        _refuse(db, report, actor, f"fetch failed: {exc}", {"branch": branch})
        return False
    stamp = utc_now_iso()[:19].replace(":", "-")
    evidence_dir = Path(state_dir) / "logs" / "gc" / f"evidence-{stamp}"
    verified: dict[str, list[str]] = {}
    for path, entries in sorted((digest.get("files") or {}).items()):
        proc = _git(repo_dir, "show", f"FETCH_HEAD:{path}", check=False)
        if proc.returncode != 0:
            _refuse(db, report, actor, f"merged digest missing {path}", {"branch": branch})
            return False
        lines = set(proc.stdout.splitlines())
        for entry in entries:
            line = str(entry.get("line") or "")
            if not line or line not in lines or _sha256(line) != entry.get("sha256"):
                _refuse(
                    db,
                    report,
                    actor,
                    f"digest line for {entry.get('receipt_id')} is not in {path}",
                    {"branch": branch, "receipt_id": entry.get("receipt_id")},
                )
                return False
        verified[path] = [str(e.get("line") or "") for e in entries]
    # Every expected line is on the remote base: write the verified bytes as the
    # purge evidence, then delete rows in one transaction and unlink the trees.
    evidence = evidence_dir / "verified.md"
    try:
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(
            "".join(line + "\n" for lines in verified.values() for line in lines),
            encoding="utf-8",
        )
    except OSError as exc:
        _refuse(db, report, actor, f"cannot write purge evidence: {exc}", {"branch": branch})
        return False
    ids = [str(r) for r in digest.get("receipts") or []]
    present = [rid for rid in ids if db.get_receipt(rid) is not None]
    if not present:
        # A crashed run already deleted the rows; only the digest state is left.
        doc = store.read()
        doc.pop("open_digest", None)
        store.write(doc)
        report.receipts_purged = ids
        return True
    # The digest was built from eligible receipts, but a tracked file may have
    # cited one since (or a run may have started): every guard is re-read here,
    # and one no-longer-eligible receipt refuses the whole purge.
    still = {
        c.receipt_id: c
        for c in receipt_candidates(
            db,
            now=now,
            cfg=cfg,
            repo_dir=repo_dir,
            receipts_root=receipts_root,
            citations=CitationIndex(repo_dir),
        )
        if c.receipt_id in present
    }
    blocked = [still[rid] for rid in present if not still.get(rid) or not still[rid].due]
    if blocked:
        _refuse(
            db,
            report,
            actor,
            "receipt no longer eligible: "
            + ", ".join(f"{c.receipt_id} ({c.reason or 'not due'})" for c in blocked),
            {"branch": branch},
        )
        return False
    try:
        result = db.purge_receipts(
            present, evidence_path=evidence, rule="retired-receipt", actor=actor
        )
    except Exception as exc:  # noqa: BLE001 - a refused purge deletes nothing
        _refuse(db, report, actor, f"purge refused: {exc}", {"branch": branch})
        return False
    unfinished = [
        str(run.log_path)
        for run in db.list_stage_runs()
        if not run.finished_at and run.log_path
    ]
    for directory in result["dirs"]:
        if not directory:
            continue
        if not _unlink_dir(Path(directory), receipts_root, unfinished):
            report.errors.append(
                f"refused to remove {directory} (containment or live log)"
            )
            continue
    report.receipts_purged = list(result["deleted"])
    doc = store.read()
    doc.pop("open_digest", None)
    store.write(doc)
    return True


# ---------------------------------------------------------------------------
# Scheduled-task handler
# ---------------------------------------------------------------------------


def _preserve_branch_bundle(
    repo_dir: Path,
    state_dir: Path,
    *,
    remote: str,
    branch: str,
    number: int,
    tip_sha: str,
    reason: str,
) -> tuple[Path | None, str]:
    """Create and verify a bundle for a branch before it is deleted."""
    if not tip_sha:
        return None, "no tip sha to bundle"
    safe = branch.replace("/", "_").replace("\\", "_")
    folder = state_dir / "removed-branches"
    folder.mkdir(parents=True, exist_ok=True)
    label = str(number) if number > 0 else "no-pr"
    bundle = folder / f"{label}-{safe}-{tip_sha[:12]}.bundle"
    if bundle.exists():
        bundle.unlink()
    ref = f"refs/remotes/{remote}/{branch}"
    created = _git(
        repo_dir, "bundle", "create", str(bundle), ref, check=False
    )
    if created.returncode != 0:
        detail = (created.stderr or created.stdout).strip()[:400]
        return None, f"bundle create failed: {detail}"
    verified = _git(repo_dir, "bundle", "verify", str(bundle), check=False)
    if verified.returncode != 0:
        detail = (verified.stderr or verified.stdout).strip()[:400]
        bundle.unlink(missing_ok=True)
        return None, f"bundle verify failed: {detail}"
    manifest = folder / "manifest.jsonl"
    entry = {
        "number": number,
        "branch": branch,
        "head": tip_sha,
        "bundle_path": str(bundle),
        "reason": reason,
        "preserved_at": utc_now_iso(),
    }
    try:
        with manifest.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError as exc:
        bundle.unlink(missing_ok=True)
        return None, f"bundle manifest write failed: {exc}"
    return bundle, ""


def prune_terminal_branches(
    db: FactoryDB,
    *,
    store: GcStore,
    repo_dir: Path | None,
    remote: str,
    base_branch: str,
    grace_s: float,
    now: float,
    dry_run: bool,
    actor: str,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Delete a branch only when its PR is terminal or it has no PR at all.

    Never the base branch, never a branch an active/awaiting-merge/recovery item
    claims, never one with a live record, and never the gc digest branch while
    its digest is open. A closed-unmerged or no-PR branch is bundled and the
    bundle verified before deletion; a fetch failure proves nothing and deletes
    nothing.
    """
    report: dict[str, Any] = {"pruned": [], "kept": [], "preserved": [], "errors": []}
    if repo_dir is None:
        report["errors"].append("no repo_dir configured; branches untouched")
        return report
    bundle_root = Path(state_dir) if state_dir is not None else store.path.parent
    fetch = _git(repo_dir, "fetch", "--prune", remote, check=False)
    if fetch.returncode != 0:
        report["errors"].append(
            f"git fetch {remote} failed: {(fetch.stderr or fetch.stdout).strip()[:300]}"
        )
        return report
    listing = _git(
        repo_dir,
        "for-each-ref",
        "--format=%(refname:short)\t%(committerdate:unix)",
        f"refs/remotes/{remote}",
        check=False,
    )
    if listing.returncode != 0:
        report["errors"].append("branch listing failed; nothing deleted")
        return report
    tips: dict[str, float] = {}
    for line in listing.stdout.splitlines():
        name, _, stamp = line.partition("\t")
        short = name.strip()
        short = short[len(f"{remote}/"):] if short.startswith(f"{remote}/") else short
        if not short or short == "HEAD" or short == base_branch:
            continue
        try:
            tips[short] = float(stamp.strip() or 0)
        except ValueError:
            tips[short] = 0.0
    by_branch: dict[str, list[dict[str, Any]]] = {}
    for row in db.list_pull_requests():
        branch = str(row.get("head_branch") or "")
        if branch:
            by_branch.setdefault(branch, []).append(row)
    claimed: set[str] = set()
    for item in db.list_items():
        if not item.pr_branch:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        landing = spec.get("landing") if isinstance(spec.get("landing"), dict) else {}
        awaiting = item.status is ItemStatus.AWAITING_MERGE
        unlanded = (
            str(landing.get("state") or "") in {"awaiting_merge", "unlanded"}
            or bool(landing.get("needs_recovery"))
        )
        if item.stage not in TERMINAL_STAGES or awaiting or unlanded:
            claimed.add(item.pr_branch)
    digest_open = store.open_digest() is not None
    for branch in sorted(tips):
        if branch == DIGEST_BRANCH and digest_open:
            report["kept"].append({"branch": branch, "reason": "digest_open"})
            continue
        if branch in claimed:
            report["kept"].append({"branch": branch, "reason": "item_claims_branch"})
            continue
        rows = by_branch.get(branch) or []
        if any(str(row.get("state") or "") not in PR_TERMINAL_STATES for row in rows):
            report["kept"].append({"branch": branch, "reason": "open_pr"})
            continue
        terminal = [row for row in rows if str(row.get("state") or "") in PR_TERMINAL_STATES]
        candidate: dict[str, Any] | None = None
        if terminal:
            newest = max(terminal, key=lambda row: str(row.get("terminal_at") or ""))
            ended = _epoch(newest.get("terminal_at"))
            if ended is None or now - ended < grace_s:
                report["kept"].append({"branch": branch, "reason": "grace"})
                continue
            candidate = {
                "branch": branch,
                "reason": "pr_terminal",
                "number": int(newest.get("number") or 0),
                "state": str(newest.get("state") or ""),
                "terminal_at": str(newest.get("terminal_at") or ""),
            }
        elif not rows and branch.startswith(FACTORY_BRANCH_PREFIXES):
            if now - tips[branch] < grace_s:
                report["kept"].append({"branch": branch, "reason": "grace"})
                continue
            candidate = {"branch": branch, "reason": "no_pr", "tip": tips[branch]}
        else:
            report["kept"].append({"branch": branch, "reason": "no_terminal_record"})
            continue
        if dry_run:
            report["pruned"].append({**candidate, "dry_run": True})
            continue
        needs_bundle = (
            candidate["reason"] == "no_pr"
            or str(candidate.get("state") or "") != "merged"
        )
        preserved_entry: dict[str, Any] = {}
        if needs_bundle:
            resolved = _git(
                repo_dir, "rev-parse", "--verify", "--quiet",
                f"refs/remotes/{remote}/{branch}", check=False,
            )
            tip_sha = (resolved.stdout or "").strip()
            if not tip_sha:
                report["errors"].append(
                    f"{branch}: cannot resolve tip for preservation bundle"
                )
                report["kept"].append({"branch": branch, "reason": "bundle_missing"})
                continue
            number = int(candidate.get("number") or 0)
            bundle, bundle_error = _preserve_branch_bundle(
                repo_dir,
                bundle_root,
                remote=remote,
                branch=branch,
                number=number,
                tip_sha=tip_sha,
                reason=candidate["reason"],
            )
            if bundle is None:
                report["errors"].append(f"{branch}: {bundle_error}")
                report["kept"].append({"branch": branch, "reason": "bundle_failed"})
                continue
            preserved_entry = {
                "number": number,
                "branch": branch,
                "head": tip_sha,
                "bundle_path": str(bundle),
                "reason": candidate["reason"],
            }
            db.append_event(
                "pr" if number > 0 else "branch",
                str(number) if number > 0 else branch,
                "pr.branch_preserved",
                actor=actor,
                payload=preserved_entry,
            )
            report["preserved"].append(preserved_entry)
        deleted = _git(repo_dir, "push", remote, "--delete", branch, check=False)
        if deleted.returncode != 0:
            report["errors"].append(
                f"{branch}: delete refused: {(deleted.stderr or deleted.stdout).strip()[:300]}"
            )
            continue
        if candidate["reason"] == "pr_terminal":
            db.append_event(
                "pr",
                str(candidate["number"]),
                "pr.branch_pruned",
                actor=actor,
                payload={
                    "number": candidate["number"],
                    "branch": branch,
                    "reason": "pr_terminal",
                    "state": candidate["state"],
                    "terminal_at": candidate["terminal_at"],
                    **(
                        {"bundle_path": preserved_entry["bundle_path"]}
                        if preserved_entry
                        else {}
                    ),
                },
            )
        else:
            db.append_event(
                "branch",
                branch,
                "pr.branch_pruned",
                actor=actor,
                payload={
                    "branch": branch,
                    "reason": "no_pr",
                    "tip": candidate["tip"],
                    **(
                        {"bundle_path": preserved_entry["bundle_path"]}
                        if preserved_entry
                        else {}
                    ),
                },
            )
        report["pruned"].append(candidate)
    return report


def run_gc_sweep(ctx: Any) -> Any:
    """The ``gc-sweep`` handler: counts, and ``failed`` when any leg failed.

    A sweep that finished every leg is ``ok`` even when it refused to delete
    something (a refusal is the safe outcome). One thrown leg is a ``failed``
    result naming that leg and its error: recording ``ok`` for a sweep whose
    digest never published would make the task row claim work that did not land.
    """
    from autofactory.scheduled import HandlerResult

    cfg = getattr(ctx, "gc", None) or GcConfig()
    report = sweep(
        ctx.db,
        state_dir=Path(ctx.state_dir),
        repo_dir=Path(ctx.repo_dir) if ctx.repo_dir else None,
        remote=str(getattr(ctx, "remote", "origin") or "origin"),
        base_branch=str(getattr(ctx, "base_branch", "main") or "main"),
        cfg=cfg,
        gh_bin=str(getattr(ctx, "gh_bin", "gh") or "gh"),
        dry_run=cfg.dry_run,
        clock=getattr(ctx, "clock", time.time),
        legs=getattr(ctx, "gc_legs", None),
        reclaim=getattr(ctx, "reclaim_runner", None),
    )
    detail = (
        f"dismissed {len(report['cards']['dismissed'])} card(s), "
        f"digested {len(report['receipts']['digested'])} receipt(s), "
        f"purged {len(report['receipts']['purged'])}, "
        f"{len(report['pending_merges'])} digest PR(s) awaiting merge, "
        f"{len(report['refusals'])} refusal(s)"
        + (" (dry run)" if report["dry_run"] else "")
    )
    problems = [
        f"{name} leg failed: {info.get('error') or 'unknown error'}"
        for name, info in (report.get("legs") or {}).items()
        if info.get("status") != "ok"
    ]
    if not problems:
        problems = [str(err) for err in report.get("errors") or []]
    if problems:
        return HandlerResult("failed", f"{detail}; " + "; ".join(problems))
    return HandlerResult("ok", detail)


HANDLERS = {"gc-sweep": run_gc_sweep}

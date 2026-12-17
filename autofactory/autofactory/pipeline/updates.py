"""Daily updates census: the deterministic tool, one bounded agent turn, Discovery cards.

The census is deterministic (``tools/recipe-updates.py``): it measures pins, quant
children, upstream ids, recipe lint and receipt ages. The agent turn only ranks the
top findings and may decline one with a reason. A triggered pin on a recipe YAML lands
a queued re-pin card at ``intake_repin``; a maintenance-source finding (quant, lint,
route, or a pin whose target is a mod script or other non-recipe file) is kept work
and lands queued at ``support/backlog`` (``spec.updates.routed``), where the support
dispatcher works it. A pin finding with no resolved old -> new diff has no
dispatcher to resolve it, so it lands already retired with ``spec.updates.verdict``
(``needs_agent``) and its key closed for dedupe. Nothing here edits a recipe or boots
a node.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable

from autofactory import repin
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemSource,
    ItemStatus,
    Stage,
    Track,
    holding_route_for,
    utc_now_iso,
)
from autofactory.omp_runner import OmpRunner

TOP_FINDINGS = 15
# Why a maintenance-source finding is routed to support at ingest: it maintains a
# shipped card's health, so it is kept work rather than retired.
ROUTED_TO_SUPPORT_AT_INGEST = (
    "the finding maintains a shipped card's health; it is kept work for the support "
    "backlog instead of retired"
)
NO_PIN_AT_INGEST = (
    "the finding carries no resolved old -> new pin and no dispatcher resolves one, "
    "so the card retires with its evidence"
)
#: update_kind -> card kind. `route` is reserved for a runtime finding.
CARD_KIND = {
    "pin": ItemKind.REPIN,
    "engine": ItemKind.REPIN,
    "stale": ItemKind.REPIN,
    "quant": ItemKind.MODEL,
    "route": ItemKind.RUNTIME,
    "lint": ItemKind.MAINTENANCE,
}
ESTIMATE_H = {"high": 1.0, "normal": 2.0, "low": 4.0}
TERMINAL_STATUSES = frozenset({ItemStatus.DONE.value, ItemStatus.RETIRED.value})
_TOOL_MODULES: dict[str, Any] = {}


@dataclass(frozen=True)
class LandResult:
    landed: tuple[str, ...] = ()
    routed: tuple[str, ...] = ()
    retired: tuple[str, ...] = ()
    skipped: tuple[dict[str, str], ...] = ()

    def skip_reasons(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.skipped:
            counts[row["reason"]] = counts.get(row["reason"], 0) + 1
        return counts


@dataclass(frozen=True)
class UpdatesSweepResult:
    ok: bool
    findings: int = 0
    landed: int = 0
    routed: int = 0
    retired: int = 0
    skipped: int = 0
    suppressed: int = 0
    unreviewed: int = 0
    cost_usd: float = 0.0
    report_path: str = ""
    transcript_path: str = ""
    error: str = ""
    error_class: str = ""
    agent_error: str = ""
    warnings: tuple[str, ...] = ()

    def detail(self) -> str:
        """The task row's ``last_detail``: every count the operator needs."""
        parts = [f"findings {self.findings}", f"landed {self.landed}",
                 f"routed {self.routed}", f"retired {self.retired}",
                 f"skipped {self.skipped}",
                 f"suppressed {self.suppressed}",
                 f"unreviewed {self.unreviewed}", f"cost ${self.cost_usd:.2f}"]
        if self.agent_error:
            parts.append(f"agent {self.agent_error}")
        return ", ".join(parts)


def _load_tool(repo_dir: Path):
    path = (Path(repo_dir) / "tools" / "recipe-updates.py").resolve()
    module = _TOOL_MODULES.get(str(path))
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location("recipe_updates_tool", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["recipe_updates_tool"] = module
    spec.loader.exec_module(module)
    _TOOL_MODULES[str(path)] = module
    return module


PIN_DRIFT_LABEL = "pin-drift"
PIN_DRIFT_ISSUE_TIMEOUT_S = 30.0


def fetch_pin_drift_issue(
    repo_dir: Path,
    *,
    gh_bin: str = "gh",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """The open pin-drift issue body; raises ``RuntimeError`` when unavailable.

    The nightly ``refresh-sweep`` workflow maintains one open issue labelled
    ``pin-drift`` in place. Reading it lets the census reuse the CI job's sweep
    instead of hitting every container/model/build probe again.
    """
    gh = gh_bin or os.environ.get("AUTOFACTORY_GH_BIN", "gh")
    argv = [gh, "issue", "list", "--label", PIN_DRIFT_LABEL, "--state", "open",
            "--limit", "1", "--json", "number,title,state,body"]
    try:
        result = runner(argv, cwd=str(repo_dir), capture_output=True, text=True,
                        timeout=PIN_DRIFT_ISSUE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"gh issue list failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "gh failed").strip()[:200]
        raise RuntimeError(detail or f"gh exited {result.returncode}")
    try:
        issues = json.loads(result.stdout or "[]")
    except ValueError as exc:
        raise RuntimeError(f"gh issue list returned invalid JSON: {exc}") from exc
    if not isinstance(issues, list) or not issues:
        raise RuntimeError(f"no open issue labelled {PIN_DRIFT_LABEL}")
    issue = issues[0]
    body = issue.get("body") if isinstance(issue, dict) else None
    if not isinstance(body, str) or not body.strip():
        raise RuntimeError("the pin-drift issue has an empty body")
    return body


def _recipe_models(root: Path, subdirs: tuple[str, ...] = ("recipes", "attic")) -> dict[str, str]:
    """model repo -> the file that ships it, for the tree's recipes and attic arms."""
    out: dict[str, str] = {}
    for subdir in subdirs:
        base = Path(root) / subdir
        if not base.is_dir():
            continue
        for yaml_file in sorted(base.rglob("*.yaml")):
            try:
                text = yaml_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                if line.startswith("model:"):
                    value = line.split(":", 1)[1].strip().strip("'\"")
                    repo = value.split(":", 1)[0].strip()
                    if repo and "{" not in repo:
                        out.setdefault(repo.lower(), str(yaml_file.relative_to(root)))
    return out


def collect_attic_models(repo_dir: Path) -> dict[str, set[str]]:
    """What the attic already carries: model repos, relative paths and bare filenames."""
    models = _recipe_models(repo_dir, ("attic",))
    paths = set(models.values())
    return {"models": set(models), "paths": paths,
            "names": {Path(p).name for p in paths}}


def open_update_keys(db: FactoryDB) -> set[str]:
    """Every key a live item carries, so a measured pin never re-lands.

    Two exceptions, both cases where the key must not block a later run: a re-pin
    retired with ``missing_security_evidence`` is an evidence outage rather than a
    measurement, so the next census may retry that pin; and a card born retired at
    ingest (``spec.updates.verdict``) is the finding's only record, so its key stays
    closed instead of re-landing the same finding every sweep.
    """
    retryable = {
        gate.item_id
        for gate in db.list_gates(
            gate_type=GateType.SHIP_OR_RETIRE, status=GateStatus.REJECTED
        )
        if str(
            ((gate.details.get("repin") or {}).get("refusal") or {}).get("code") or ""
        )
        == repin.MISSING_SECURITY_EVIDENCE
    }
    keys: set[str] = set()
    for item in db.list_items(include_dismissed=True):
        spec = getattr(item, "spec", None) or {}
        updates = spec.get("updates") if isinstance(spec, dict) else None
        key = str((updates or {}).get("key") or "").strip() if isinstance(updates, dict) else ""
        if not key:
            continue
        born_retired = isinstance(updates, dict) and isinstance(updates.get("verdict"), dict)
        if (
            item.status.value in TERMINAL_STATUSES
            and item.id not in retryable
            and not born_retired
        ):
            continue
        keys.add(key)
    return keys


def _recommendations(payload: dict[str, Any], findings: list[dict[str, Any]]) -> tuple[
        dict[str, dict[str, Any]], list[str]]:
    """Map finding_id -> recommendation; unknown and duplicate ids become warnings."""
    known = {finding["finding_id"] for finding in findings}
    out: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for rec in payload.get("recommendations", []):
        finding_id = str(rec.get("finding_id") or "").strip()
        if finding_id not in known:
            warnings.append(f"unknown finding_id {finding_id!r} ignored")
            continue
        if finding_id in out:
            warnings.append(f"duplicate finding_id {finding_id!r} ignored")
            continue
        out[finding_id] = rec
    return out, warnings


def _why_skip(finding: dict[str, Any], root: Path, open_keys: set[str],
              attic: dict[str, set[str]], tracked_models: set[str]) -> str:
    if finding["key"] in open_keys:
        return "open item carries this key"
    path = str(finding["recipe_path"])
    if Path(path).name in attic["names"] or path in attic["paths"]:
        return "the arm is in attic/"
    observed = str(finding["evidence"].get("observed") or "")
    target = Path(root) / path
    if observed and finding["update_kind"] in {"pin", "engine"} and target.is_file():
        try:
            if observed in target.read_text(encoding="utf-8", errors="replace"):
                return "the recipe already carries the observed pin (peer repin)"
        except OSError:
            pass
    if finding["update_kind"] == "quant" and observed.lower() in tracked_models:
        return "the quant child is already tracked"
    return ""


def _expected_delta(receipts: dict[str, Any], recipe_path: str) -> dict[str, Any]:
    receipt = receipts.get(recipe_path)
    if receipt is None:
        return {"kind": "unknown"}
    return {"kind": "measured_receipt", "measured_at": receipt.created_at,
            "throughput": dict(receipt.throughput or {})}


def _repin_trigger(finding: dict[str, Any], pin: dict[str, str] | None) -> dict[str, Any] | None:
    """The trigger a census finding earns, or ``None``: drift alone is report-only.

    A recipe's own ``metadata.security.cves`` (carried by check H as
    ``finding["security"]``) only widens a band; only a feed-supplied
    ``security_trigger`` may create a security proposal.
    """
    security = finding.get("security_trigger")
    if isinstance(security, dict) and security.get("cves"):
        return {
            "kind": "security",
            "ref": [str(cve) for cve in security["cves"]],
            "reason": str(security.get("reason") or "the advisory feed flags this pin"),
        }
    check_class = str(finding.get("check_class") or "")
    if check_class.endswith("-unresolvable"):
        return {
            "kind": "repair",
            "ref": str(finding.get("key") or finding.get("finding_id") or ""),
            "reason": f"{check_class}: the pinned ref no longer resolves",
        }
    return None


def land_findings(
    db: FactoryDB,
    findings: list[dict[str, Any]],
    *,
    recommendations: dict[str, dict[str, Any]] | None = None,
    report_run_id: str,
    repo_dir: Path,
    receipts: dict[str, Any] | None = None,
    actor: str = "recipe-updates",
) -> LandResult:
    """Create one Discovery card per new finding; the dedupe rules are §3's."""
    recos = recommendations or {}
    receipts = receipts if receipts is not None else db.latest_measured_receipts()
    open_keys = open_update_keys(db)
    attic = collect_attic_models(repo_dir)
    tracked = set(_recipe_models(repo_dir))
    tracked.update(str(item.model_repo or "").lower()
                   for item in db.list_items(include_dismissed=True) if item.model_repo)
    landed: list[str] = []
    routed: list[str] = []
    retired: list[str] = []
    skipped: list[dict[str, str]] = []
    seen: set[str] = set()
    for finding in findings:
        key = finding["key"]
        if key in seen:
            skipped.append({"key": key, "reason": "repeated key in this report"})
            continue
        seen.add(key)
        reason = _why_skip(finding, Path(repo_dir), open_keys, attic, tracked)
        if reason:
            skipped.append({"key": key, "reason": reason})
            continue
        rec = recos.get(finding["finding_id"]) or {}
        declined = rec.get("recommendation") == "decline"
        severity = "low" if declined else finding["severity"]
        update_kind = str(rec.get("update_kind") or finding["update_kind"])
        observed = str(finding["evidence"].get("observed") or "")
        model_repo = observed if finding["update_kind"] == "quant" else ""
        spec_updates = {
            "key": key,
            "update_kind": update_kind,
            "severity": finding["severity"],
            "recommendation": ("decline" if declined
                               else "recommend" if rec else "unreviewed"),
            "decline_reason": str(rec.get("decline_reason") or ""),
            "evidence": [finding["evidence"]],
            "proposed_change": rec.get("proposed_change") or finding.get("proposed_change") or {},
            "expected_delta": _expected_delta(receipts, finding["recipe_path"]),
            "report_run_id": report_run_id,
            "deterministic": finding,
        }
        if rec.get("evidence_urls"):
            spec_updates["evidence_urls"] = list(rec["evidence_urls"])
        if rec.get("rationale"):
            spec_updates["rationale"] = str(rec["rationale"])
        # The census carried the arm's own declaration; no fetch happens here.
        # It sits at spec.security, the block the decision reads.
        security = finding.get("security")
        spec_security = (
            {"cves": list(security["cves"])}
            if isinstance(security, dict) and security.get("cves")
            else None
        )
        # A re-pin card needs a resolved old -> new pin to be executable, and no
        # dispatcher in this build resolves one; a pin card without it retires at
        # once with that verdict instead of queueing for a turn that never runs.
        proposed = spec_updates.get("proposed_change")
        pin = (
            {
                "field": str(proposed.get("field") or ""),
                "from": str(proposed.get("from") or ""),
                "to": str(proposed.get("to") or ""),
            }
            if isinstance(proposed, dict)
            and proposed.get("from")
            and proposed.get("to")
            else None
        )
        spec_repin = (
            {"pin": pin}
            if pin
            else {
                "preparation": "agent_resolves_pin",
                "why": "the census finding carries no resolved old -> new pin",
            }
        )
        kind = CARD_KIND.get(update_kind, ItemKind.MAINTENANCE)
        verdict: dict[str, str] | None = None
        routed_to: dict[str, str] | None = None
        if kind is ItemKind.REPIN:
            trigger = _repin_trigger(finding, pin)
            if trigger is None:
                skipped.append({"key": key, "reason": "no trigger"})
                continue
            spec_repin["trigger"] = trigger
            if pin is None:
                verdict = {"code": "needs_agent", "reason": NO_PIN_AT_INGEST}
            elif not repin.is_recipe_path(str(finding["recipe_path"])):
                # A mod script or other non-recipe target maintains a shipped
                # card's health but the re-pin lane can only validate recipes.
                routed_to = {
                    "to_track": Track.SUPPORT.value,
                    "to_stage": Stage.BACKLOG.value,
                    "reason": (
                        f"{update_kind}: the finding targets {finding['recipe_path']}, "
                        "not a recipe YAML the re-pin lane can validate; kept as support "
                        "backlog work"
                    ),
                }
            track, stage = holding_route_for(kind, ItemSource.MAINTENANCE)
            status = ItemStatus.QUEUED
            if routed_to is not None:
                track, stage = Track.SUPPORT, Stage.BACKLOG
        else:
            # A maintenance-source finding maintains a shipped card's health: it
            # is kept work for the support backlog, never retired at ingest.
            routed_to = {
                "to_track": Track.SUPPORT.value,
                "to_stage": Stage.BACKLOG.value,
                "reason": f"{update_kind}: {ROUTED_TO_SUPPORT_AT_INGEST}",
            }
            track, stage, status = Track.SUPPORT, Stage.BACKLOG, ItemStatus.QUEUED
        if verdict is not None:
            # A card no lane can execute is born retired, with the verdict on it:
            # the key stays open (so the census never re-reviews it) and the evidence
            # stays readable instead of queueing forever where nothing promotes it.
            spec_updates["verdict"] = {**verdict, "at": utc_now_iso(), "by": actor}
            track, stage, status = Track.DISCOVERY, Stage.RETIRED, ItemStatus.RETIRED
        if routed_to is not None:
            spec_updates["routed"] = {**routed_to, "at": utc_now_iso(), "by": actor}
        card = db.create_item(
            kind=kind,
            title=(f"{finding['check']}: {finding['recipe_path']} — "
                   f"{finding.get('reason') or update_kind}")[:200],
            model_repo=model_repo,
            recipe_path=str(finding["recipe_path"]),
            priority_tier=30 if declined else 10,
            estimate_h=ESTIMATE_H.get(severity, 2.0),
            track=track,
            stage=stage,
            status=status,
            source=ItemSource.MAINTENANCE,
            spec={
                "source": "updates",
                "updates": spec_updates,
                "repin": spec_repin,
                **({"security": spec_security} if spec_security else {}),
            },
            actor=actor,
        )
        landed.append(card.id)
        if verdict:
            retired.append(card.id)
        elif routed_to:
            routed.append(card.id)
    return LandResult(
        landed=tuple(landed), routed=tuple(routed), retired=tuple(retired),
        skipped=tuple(skipped),
    )


def run_updates_sweep(
    db: FactoryDB,
    omp: OmpRunner | None,
    *,
    repo_dir: Path,
    state_dir: Path,
    run_id: str,
    now: float | None = None,
    agent: bool = True,
    receipts_path: Path | None = None,
    pin_drift_issue: str | None = None,
    gh_bin: str = "gh",
    tool_runner: Callable[[list[str]], tuple[int, dict[str, Any]]] | None = None,
) -> UpdatesSweepResult:
    """Phase 1 census, phase 2 the bounded review, phase 3 landing."""
    repo = Path(repo_dir)
    run_dir = Path(state_dir) / "updates" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if pin_drift_issue is None:
        try:
            pin_drift_issue = fetch_pin_drift_issue(repo, gh_bin=gh_bin)
        except RuntimeError as exc:
            return UpdatesSweepResult(
                ok=False, error_class="pin_drift_issue",
                error=f"pin-drift issue unavailable: {exc}",
            )
    issue_path = run_dir / "pin-drift-issue.md"
    try:
        issue_path.write_text(pin_drift_issue, encoding="utf-8")
    except OSError as exc:
        return UpdatesSweepResult(
            ok=False, error_class="pin_drift_issue",
            error=f"could not stage the pin-drift issue: {exc}",
        )
    report_json = run_dir / "report.json"
    report_md = run_dir / "report.md"
    argv = ["--repo", str(repo), "--json", str(report_json),
            "--markdown", str(report_md),
            "--pin-drift-issue", str(issue_path)]
    if now is not None:
        argv += ["--now", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))]
    if receipts_path is not None:
        argv += ["--receipts", str(receipts_path)]
    try:
        if tool_runner is not None:
            code, report = tool_runner(argv)
        else:
            code, report = _load_tool(repo).run(argv)
    except Exception as exc:  # noqa: BLE001 - a broken census is a recorded failure
        return UpdatesSweepResult(ok=False, error_class=type(exc).__name__,
                                  error=f"deterministic census crashed: {exc}")
    if code not in (0, 1):
        return UpdatesSweepResult(
            ok=False, error_class="deterministic", report_path=str(report_json),
            error=f"deterministic census exited {code}",
        )
    findings = list(report.get("findings") or [])
    suppressed = int((report.get("totals") or {}).get("suppressed") or 0)
    result = {"findings": len(findings), "suppressed": suppressed,
              "report_path": str(report_json)}
    if not findings or not agent or omp is None:
        land = land_findings(db, findings, report_run_id=run_id, repo_dir=repo)
        return UpdatesSweepResult(
            ok=True, landed=len(land.landed), routed=len(land.routed),
            retired=len(land.retired), skipped=len(land.skipped),
            unreviewed=len(findings), **result,
        )

    top = findings[:TOP_FINDINGS]
    context = {
        "report_path": str(report_json),
        "remaining_findings": max(0, len(findings) - len(top)),
        "findings": [
            {key: finding.get(key) for key in
             ("finding_id", "check", "recipe_path", "update_kind", "severity", "rank",
              "evidence", "proposed_change")}
            for finding in top
        ],
    }
    (run_dir / "agent-context.json").write_text(json.dumps(context, indent=2) + "\n")
    res = omp.run_stage(
        "updates",
        context_block=json.dumps(context, indent=2, sort_keys=True),
        cwd=repo,
        transcript_dir=Path(state_dir) / "sessions" / "updates",
        run_id=run_id,
        on_output=lambda raw: None,
    )
    warnings: list[str] = []
    recos: dict[str, dict[str, Any]] = {}
    agent_error = ""
    if not res.ok:
        agent_error = f"{res.error_class}: {res.error_detail}".strip(": ")
    else:
        recos, warnings = _recommendations(res.payload, findings)
    land = land_findings(db, findings, recommendations=recos, report_run_id=run_id,
                         repo_dir=repo)
    return UpdatesSweepResult(
        ok=True, landed=len(land.landed), routed=len(land.routed),
        retired=len(land.retired), skipped=len(land.skipped),
        unreviewed=sum(1 for f in findings if f["finding_id"] not in recos),
        cost_usd=res.cost_usd, transcript_path=res.transcript_path,
        agent_error=agent_error, warnings=tuple(warnings), **result,
    )

"""Full-parity Terminal CLI for ``autofactory`` talking to ``autofactoryd`` over HTTP/SSE."""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from autofactory import __version__


DEFAULT_API_URL = "http://127.0.0.1:8420"


class CLIError(Exception):
    """Raised when an API call returns a non-2xx status or transport failure."""

    def __init__(
        self, message: str, *, status: int | None = None, detail: str = ""
    ) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


def _error_detail(body: str) -> str:
    """The API's plain ``detail`` sentence; the raw body when it is not JSON."""
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    if isinstance(payload, dict) and payload.get("detail"):
        return str(payload["detail"])
    return body


def _interactive_terminal() -> bool:
    """True only on a human's terminal; an agent session has no tty to prove."""
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def _mint_resume_grant(
    *,
    actor: str = "operator",
    source: str = "cli",
    instruction: str = "",
    ttl_s: float | None = None,
) -> dict[str, Any]:
    """Mint a bounded resume grant in this terminal's process.

    No API route mints one: the token row is written straight to the daemon's
    database, so an unattended request has nothing to consume. Only
    `autofactory scheduler resume --grant` on a terminal reaches this.
    """
    if not _interactive_terminal():
        raise CLIError(
            "scheduler resume needs an interactive terminal: only a human at the "
            "daemon host can mint a resume grant."
        )
    from autofactory.db import FactoryDB

    cfg = _daemon_config()
    ttl = cfg.scheduler.resume_grant.ttl_s if ttl_s is None else float(ttl_s)
    if ttl <= 0.0:
        raise CLIError("--ttl-s must be positive")
    db = FactoryDB(cfg.paths.db_path)
    try:
        return db.mint_resume_intent(
            actor=actor,
            source=source,
            ttl_s=ttl,
            instruction=instruction,
        )
    finally:
        db.close()


def _mint_operator_token(*, actor: str = "operator", source: str = "cli") -> str:
    """Mint the one-time token `fleet reserve` spends on operator priority.

    A human's terminal only: the row is written straight to the daemon's
    database, so an agent process has nothing that grants it priority.
    """
    from autofactory.db import OPERATOR_TOKEN_TTL_S, FactoryDB

    db = FactoryDB(_daemon_config().paths.db_path)
    try:
        return str(
            db.mint_operator_token(
                actor=actor, source=source, ttl_s=OPERATOR_TOKEN_TTL_S
            )["token"]
        )
    finally:
        db.close()


def _daemon_config() -> Any:
    """The daemon host's config, so a terminal can mint straight into its DB."""
    from autofactory.config import default_config_dir, load_app_config

    config_path = default_config_dir() / "config.toml"
    try:
        return load_app_config(config_path, require_repo_exists=False)
    except Exception as exc:  # noqa: BLE001 - a missing config is an operator error
        raise CLIError(f"cannot read {config_path} to mint a token: {exc}") from exc


def _mint_resume_intent(*, actor: str = "operator", source: str = "cli") -> str:
    """Mint the 120 s click-through intent a bare `scheduler resume` consumes."""
    from autofactory.db import RESUME_INTENT_TTL_S

    return str(
        _mint_resume_grant(
            actor=actor, source=source, ttl_s=RESUME_INTENT_TTL_S
        )["token"]
    )


class FactoryClient:
    """Thin stdlib HTTP client for ``autofactoryd``."""

    def __init__(self, base_url: str = DEFAULT_API_URL, *, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        expect_text: bool = False,
        headers: dict[str, str] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        sent = {"Accept": "text/markdown, application/json", **(headers or {})}
        data: bytes | None = None
        if body is not None:
            sent["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=sent, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if expect_text:
                    return raw
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace").strip()
            raise CLIError(
                f"HTTP {exc.code}: {body}", status=exc.code, detail=_error_detail(body)
            ) from exc
        except Exception as exc:
            raise CLIError(
                f"request failed ({method} {url}): {exc}", detail=str(exc)
            ) from exc


def _emit(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))
    elif isinstance(data, str):
        print(data, end="" if data.endswith("\n") else "\n")
    else:
        print(json.dumps(data, indent=2, sort_keys=True))


def _print_autonomy(view: dict[str, Any]) -> None:
    """Human table from the one overview model; holdings name up to three cards."""
    if not view.get("available"):
        print("autonomy: the policy store is not available in this process")
        return
    if view.get("file_error"):
        print(f"policy file problem: {view['file_error']}")
    if view.get("ignored_keys"):
        names = ", ".join(str(name) for name in view["ignored_keys"])
        print(
            f"ignored policy keys: {names} — this build does not know them; they are "
            "kept and ignored, so upgrade the daemon to apply them"
        )
    for row in view.get("rows") or []:
        state = "on" if row.get("on") else "off"
        if not row.get("executable"):
            state += " · not executable"
        held = f"{row['held_count']} held" if row.get("held_count") else ""
        titles = ", ".join(row.get("held_titles") or ())
        if row.get("held_more"):
            titles += f" and {row['held_more']} more"
        print(
            f"{row['key']:<26} {row['label']:<20} {state:<20} "
            f"{row.get('enables', '')[:64]:<64} {held}{(': ' + titles) if titles else ''}".rstrip()
        )


def _apply_role_set(document: dict[str, Any], assignment: str) -> None:
    """Apply one ``key=slot`` assignment to a roles document."""
    key, sep, value = assignment.partition("=")
    key = key.strip()
    value = value.strip()
    if not sep or not key or not value:
        raise CLIError(f"--set wants key=slot, got {assignment!r}")
    if key == "default":
        document["default"] = value
    elif key.startswith("track.") and len(key) > 6:
        document.setdefault("track", {})[key[6:]] = value
    elif key.startswith("stage.") and len(key) > 6:
        document.setdefault("stage", {})[key[6:]] = value
    else:
        raise CLIError(
            f"unknown --set key {key!r}; use default, track.<name>, or stage.<name>"
        )


def _print_track(view: dict[str, Any]) -> None:
    if view.get("file_error"):
        print(f"policy file problem: {view['file_error']}")
    print(f"policy file: {view.get('file') or 'not configured (code defaults)'}")
    for stage in view.get("stages") or []:
        name = str(stage.get("stage"))
        enabled = "on" if stage.get("enabled") else "off"
        if stage.get("driver") == "scheduled":
            cadence = (
                f"daily at {stage['at_hour']}"
                if stage.get("at_hour")
                else f"every {stage.get('interval_s')} s"
            )
        else:
            every = float(stage.get("min_interval_s") or 0)
            cadence = "every tick" if every <= 0 else f"every {every:g} s"
        print(
            f"{name:<13} {enabled:<3} {cadence:<18} "
            f"last {stage.get('last_finished_at') or 'never'} "
            f"{stage.get('last_outcome') or '-'} depth {stage.get('depth', 0)}"
        )
    if view.get("screened_out"):
        print(f"screened out: {view['screened_out']}")
        for row in view.get("refused") or []:
            print(f"  {row.get('key')} — {row.get('reason')} ({row.get('at')})")


def _print_roles(view: dict[str, Any]) -> None:
    if view.get("file_error"):
        print(f"roles file problem: {view['file_error']}")
    print(f"roles file: {view.get('file') or 'not configured'}")
    choices = view.get("choices") or {}
    print(f"default: {choices.get('default') or '(none)'}")
    for name, row in (view.get("tracks") or {}).items():
        steps = ", ".join(row.get("steps") or [])
        print(f"{name}: {row.get('slot') or '(inherit)'}  [{steps}]")
    for stage, row in (view.get("stages") or {}).items():
        slot = row.get("slot") or "(no --model)"
        print(f"  {stage:<16} {slot:<20} [{row.get('source')}]")
    catalog = view.get("catalog") or {}
    if catalog.get("error"):
        print(f"slot list: {catalog['error']}")
    elif not catalog.get("slots"):
        print("slot list: not fetched; run `autofactory roles --refresh`")
    elif catalog.get("stale"):
        print("slot list: stale; run `autofactory roles --refresh`")


_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _iso_ts(value: str) -> float:
    """Absolute seconds from an ISO 8601 timestamp (a naive value reads as UTC)."""
    from datetime import datetime, timezone

    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _weekday_numbers(value: str | None) -> list[int] | None:
    """`mon,tue` → [0, 1]; an unreadable day is a CLI error, never a silent drop."""
    if not value:
        return None
    days: list[int] = []
    for raw in value.split(","):
        day = raw.strip().lower()[:3]
        if day not in _WEEKDAYS:
            raise CLIError(f"unknown weekday {raw.strip()!r}; use e.g. mon,tue")
        days.append(_WEEKDAYS.index(day))
    return days


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autofactory", description="Autofactory workstation control CLI.")
    parser.add_argument(
        "--url",
        default=os.environ.get("AUTOFACTORY_URL", DEFAULT_API_URL),
        help="autofactoryd base URL (default: http://127.0.0.1:8420)",
    )
    parser.add_argument(
        "--json",
        "--as-json",
        action="store_true",
        dest="as_json",
        help="Emit raw JSON output",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # serve
    p_serve = sub.add_parser("serve", help="Run autofactoryd HTTP/SSE daemon")
    p_serve.add_argument("--config-dir", default=None, help="Override config directory")
    p_serve.add_argument("--host", default=None, help="Bind host override")
    p_serve.add_argument("--port", type=int, default=None, help="Bind port override")

    # status
    p_st = sub.add_parser("status", help="Show live factory status")
    p_st.add_argument("--watch", action="store_true", help="Stream live SSE events")

    # health
    sub.add_parser(
        "health",
        help="Show stalled runs, starved items, stuck gates, and automatic actions",
    )

    # watch
    p_watch = sub.add_parser("watch", help="Headless board watch: run, findings, escalate")
    w_sub = p_watch.add_subparsers(dest="w_cmd", required=True)
    p_wrun = w_sub.add_parser("run", help="Run one watch pass")
    p_wrun.add_argument(
        "--dry-run",
        action="store_true",
        help="Read everything and write nothing except the pass report",
    )
    p_wrun.add_argument(
        "--apply",
        action="store_true",
        help="Apply the allowlisted repairs (report-only by default)",
    )
    p_wrun.add_argument("--config-dir", default=None, help="Override config directory")
    p_wfind = w_sub.add_parser("findings", help="List persisted watch findings")
    p_wfind.add_argument("--state", default="open", help="open|quiet|repaired|escalated|stale|closed|all")
    p_wfind.add_argument("--config-dir", default=None, help="Override config directory")
    p_wsup = w_sub.add_parser("suppress", help="Silence one finding key for N days")
    p_wsup.add_argument("--key", required=True, help="Finding key from `watch findings`")
    p_wsup.add_argument("--days", type=int, default=7, help="Days to silence (default 7)")
    p_wsup.add_argument("--reason", required=True, help="Why this pair is acknowledged")
    p_wsup.add_argument("--actor", default="operator")
    p_wsup.add_argument("--config-dir", default=None, help="Override config directory")
    p_wuns = w_sub.add_parser("unsuppress", help="Remove one operator suppression")
    p_wuns.add_argument("--key", required=True)
    p_wuns.add_argument("--config-dir", default=None, help="Override config directory")
    p_wlst = w_sub.add_parser("suppressions", help="List operator suppressions with expiry")
    p_wlst.add_argument("--config-dir", default=None, help="Override config directory")
    p_wesc = w_sub.add_parser("escalate", help="Open one resolver pair for a finding key")
    p_wesc.add_argument("key", help="Finding key from `watch findings`")
    p_wesc.add_argument("--dry-run", action="store_true", help="Print the pair that would open")
    p_wesc.add_argument("--config-dir", default=None, help="Override config directory")

    # tui (optional console viewer; the extra is imported lazily)
    p_tui = sub.add_parser("tui", help="Open the live queue viewer (needs the tui extra)")
    p_tui.add_argument(
        "--url",
        dest="url",
        default=argparse.SUPPRESS,
        help="autofactoryd base URL (overrides a top-level --url)",
    )

    # logs (bare: daemon log; "logs tail": job/run channel)
    p_logs = sub.add_parser("logs", help="Tail the daemon log, or `logs tail <job-id>`")
    p_logs.add_argument("sub", nargs="?", default=None, help='Optional "tail" subcommand')
    p_logs.add_argument("target", nargs="?", default=None, help="Job id for `logs tail`")
    p_logs.add_argument("--lines", type=int, default=200, help="Lines to show (default: 200)")
    p_logs.add_argument("--follow", "-f", action="store_true", dest="follow", help="Stream new lines")
    p_logs.add_argument("--since", type=int, default=0, help="Replay from sequence (logs tail)")
    p_logs.add_argument("--run-id", default=None, help="Boot-phase channel for a stage run")
    p_logs.add_argument(
        "--format", dest="log_format", choices=("auto", "progress", "raw"), default="auto"
    )

    # logs-daemon
    p_ld = sub.add_parser("logs-daemon", help="Run the loopback logging daemon")
    p_ld.add_argument("--config-dir", default=None, help="Override config directory")
    p_ld.add_argument("--host", default=None, help="Bind host override (loopback only)")
    p_ld.add_argument("--port", type=int, default=None, help="Bind port override")

    # runs
    p_runs = sub.add_parser("runs", help="Inspect stage-run logs")
    runs_sub = p_runs.add_subparsers(dest="runs_cmd", required=True)
    p_rl_run = runs_sub.add_parser("log", help="Show or follow one stage-run log")
    p_rl_run.add_argument("run_id")
    p_rl_run.add_argument(
        "--format", dest="log_format", choices=("auto", "progress", "raw"), default="auto"
    )
    p_rl_run.add_argument("--follow", "-f", action="store_true", dest="follow")
    p_rl_run.add_argument("--lines", type=int, default=200)

    # events
    p_ev = sub.add_parser("events", help="Inspect and prune factory events")
    ev_sub = p_ev.add_subparsers(dest="ev_cmd", required=True)
    p_evr = ev_sub.add_parser("recent", help="List recent events")
    p_evr.add_argument("--limit", type=int, default=200)
    p_evr.add_argument("--entity-type", default=None)
    p_evr.add_argument("--entity-id", default=None)
    p_evr.add_argument("--event-type", default=None)
    p_evr.add_argument("--search", default=None)
    p_evp = ev_sub.add_parser("prune", help="Prune volume events (percent.progress) with an audit row")
    p_evp.add_argument("--progress-days", type=float, default=7.0)
    p_evp.add_argument("--include-evidence", action="store_true")
    p_evp.add_argument("--keep-days", type=float, default=90.0)
    p_evp.add_argument("--dry-run", action="store_true")
    p_evp.add_argument("--yes", action="store_true")

    # discover
    p_disc = sub.add_parser("discover", help="Trigger an on-demand discovery sweep")
    p_disc.add_argument("--focus", default="", help="Optional focus hint")

    # review
    p_rev = sub.add_parser("review", help="Request one bounded review of a Discovery card")
    p_rev.add_argument("item_id", help="Discovery card id")
    p_rev.add_argument(
        "--context", default="", help="Optional operator context (max 2000 characters)"
    )
    p_rev.add_argument("--actor", default="operator", help="Actor recorded on the request")

    # repin
    p_repin = sub.add_parser("repin", help="Propose a re-pin card or reconcile the live ones")
    r_sub = p_repin.add_subparsers(dest="r_cmd", required=True)
    p_rpropose = r_sub.add_parser("propose", help="Propose one re-pin with its trigger")
    p_rpropose.add_argument("--recipe", required=True, help="Tracked recipe path")
    p_rpropose.add_argument("--field", default="container", help="The pin's YAML field")
    p_rpropose.add_argument("--from", dest="pin_from", required=True, help="Old pin value")
    p_rpropose.add_argument("--to", dest="pin_to", required=True, help="New pin value")
    p_rpropose.add_argument(
        "--kind", required=True, choices=["security", "improvement", "repair", "operator"]
    )
    p_rpropose.add_argument(
        "--ref", action="append", default=[],
        help="CVE/GHSA id (security), receipt id/finding key; repeatable",
    )
    p_rpropose.add_argument("--reason", required=True)
    p_rpropose.add_argument("--title", default="")
    p_rpropose.add_argument("--lane", default="")
    p_rpropose.add_argument("--actor", default="operator")
    p_rreconcile = r_sub.add_parser(
        "reconcile", help="Apply the re-pin policy to every queued/awaiting re-pin card"
    )
    p_rreconcile.add_argument(
        "--apply", action="store_true",
        help="write the dispositions; omit for a dry-run that writes nothing",
    )
    p_rreconcile.add_argument("--actor", default="operator")
    # scheduled (the schedules.toml document is the schedule authority)
    p_schedc = sub.add_parser(
        "scheduled", help="Edit a scheduled task's schedule document and apply it"
    )
    schedc_sub = p_schedc.add_subparsers(dest="scd_cmd", required=True)
    p_scd = schedc_sub.add_parser("set", help="Write schedules.toml and apply the row")
    p_scd.add_argument("name", help="Task name, e.g. discovery")
    p_scd.add_argument(
        "--enabled",
        dest="schedule_enabled",
        action="store_const",
        const=True,
        default=None,
        help="Enable the task (config-driven, applied at every start)",
    )
    p_scd.add_argument(
        "--disabled",
        dest="schedule_enabled",
        action="store_const",
        const=False,
        help="Disable the task",
    )
    p_scd.add_argument("--at-hour", default=None, help="Fixed local hour, HH:MM")
    p_scd.add_argument("--interval", dest="interval_s", type=int, default=None,
                       help="Interval in seconds (>= 60)")
    p_scd.add_argument("--actor", default="operator", help="Actor recorded on the event")
    p_scd.add_argument("--config-dir", default=None, help="Override config directory")

    # scheduler
    p_sch = sub.add_parser("scheduler", help="Control scheduler loop")
    sch_sub = p_sch.add_subparsers(dest="sch_cmd", required=True)
    p_pause = sch_sub.add_parser("pause", help="Pause scheduling")
    p_resume = sch_sub.add_parser("resume", help="Resume scheduling (needs a terminal)")
    p_resume.add_argument(
        "--grant",
        action="store_true",
        help="Mint a single-use resume grant for an agent and print its token; does not resume",
    )
    p_resume.add_argument(
        "--instruction", default="", help="Operator instruction recorded with the grant"
    )
    p_resume.add_argument(
        "--ttl-s",
        type=float,
        default=None,
        help="Grant lifetime in seconds (default: [scheduler.resume_grant] ttl_s)",
    )
    p_resume.add_argument(
        "--intent",
        default="",
        help="Consume this minted resume token instead of minting here",
    )
    p_pause.add_argument(
        "--actor",
        default="cli",
        help="Actor recorded for the pause (a worker may pause the factory)",
    )
    p_lim = sch_sub.add_parser(
        "limits", help="Show or set per-stage/per-track/global concurrency caps"
    )
    p_lim.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help=(
            "stage.authoring=2 | track.support=2 | max_parallel=6 | merge_repair=2 "
            "(repeatable; merge repair is unlimited by default)"
        ),
    )
    p_lim.add_argument(
        "--reseed",
        action="store_true",
        help="Re-apply the config seed (the support cap) into the caps section",
    )
    p_lim.add_argument(
        "--apply", action="store_true", help="With --reseed: write (default: report only)"
    )
    p_lim.add_argument("--config-dir", default=None, help="Override config directory")
    p_lim.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit raw JSON output",
    )

    # queue
    p_q = sub.add_parser("queue", help="Manage pipeline items and dependencies")
    q_sub = p_q.add_subparsers(dest="q_cmd", required=True)
    p_ql = q_sub.add_parser("list", help="List items")
    p_ql.add_argument("--stage", default=None)
    p_ql.add_argument("--status", default=None)
    p_ql.add_argument("--track", default=None, choices=("production", "support"))
    p_qa = q_sub.add_parser("add", help="Enqueue a new item")
    p_qa.add_argument("--title", required=True)
    p_qa.add_argument("--kind", default="model")
    p_qa.add_argument("--track", default="production", choices=("production", "support"))
    p_qa.add_argument("--source", default="operator", choices=("discovery", "operator", "maintenance"))
    p_qa.add_argument("--model-repo", default="")
    p_qa.add_argument("--model-revision", default="")
    p_qa.add_argument("--runtime", default="")
    p_qa.add_argument("--lane", default="")
    p_qa.add_argument("--nodes", type=int, default=1)
    p_qa.add_argument("--priority", type=int, default=10)
    p_qa.add_argument("--estimate-h", type=float, default=1.0)
    p_qs = q_sub.add_parser("show", help="Show item details")
    p_qs.add_argument("item_id")
    p_qp = q_sub.add_parser("priority", help="Update item priority tier")
    p_qp.add_argument("item_id")
    p_qp.add_argument("tier", type=int)
    for act in ("retry", "park", "cancel", "retest", "promote", "advance"):
        p_act = q_sub.add_parser(act, help=f"{act.capitalize()} an item")
        p_act.add_argument("item_id")
        p_act.add_argument("--reason", default="")
    p_stop = q_sub.add_parser(
        "stop-troubleshooting", help="Stop automatic troubleshooting and escalate to the operator"
    )
    p_stop.add_argument("item_id")
    p_stop.add_argument("--reason", default="")
    p_rea = q_sub.add_parser("reassess", help="Reclassify an item's track/stage/status")
    p_rea.add_argument("item_id")
    p_rea.add_argument("--track", default=None, choices=("production", "support"))
    p_rea.add_argument("--stage", default=None)
    p_rea.add_argument("--status", default=None)
    p_rea.add_argument("--source", default=None, choices=("discovery", "operator", "maintenance"))
    p_rea.add_argument("--reason", default="")
    p_qd = q_sub.add_parser("deps", help="Manage dependency edges")
    qd_sub = p_qd.add_subparsers(dest="deps_cmd", required=True)
    for dact in ("add", "rm"):
        p_da = qd_sub.add_parser(dact, help=f"{dact} blocker -> blocked edge")
        p_da.add_argument("blocker_id")
        p_da.add_argument("blocked_id")

    # graph
    sub.add_parser("graph", help="Show the state machine DAG")

    # gates
    p_g = sub.add_parser("gates", help="Inspect and resolve human approval gates")
    g_sub = p_g.add_subparsers(dest="g_cmd", required=True)
    p_gl = g_sub.add_parser("list", help="List gates")
    p_gl.add_argument("--status", default=None)
    p_gl.add_argument("--type", dest="gate_type", default=None)
    p_gs = g_sub.add_parser("show", help="Show one gate")
    p_gs.add_argument("gate_id")
    p_gr = g_sub.add_parser(
        "selfresolve",
        help="Self-repair, delegate or park every live technical gate",
    )
    p_gr.add_argument(
        "--dry-run", action="store_true", dest="dry_run", help="Report only (default)"
    )
    p_gr.add_argument(
        "--apply", action="store_false", dest="dry_run", help="Apply the self-resolution"
    )
    p_gr.add_argument("--actor", default="operator")
    p_gr.set_defaults(dry_run=True)
    p_grc = g_sub.add_parser(
        "reconcile",
        help="Repair gate-less awaiting rows, re-home technical escalations and settle budget overage cards",
    )
    p_grc.add_argument(
        "--dry-run", action="store_true", dest="dry_run", help="Report only (default)"
    )
    p_grc.add_argument(
        "--apply", action="store_false", dest="dry_run", help="Apply the reconciliation"
    )
    p_grc.add_argument("--actor", default="operator")
    p_grc.set_defaults(dry_run=True)
    for gact in ("approve", "reject", "defer"):
        p_ga = g_sub.add_parser(gact, help=f"{gact.capitalize()} a gate")
        p_ga.add_argument("gate_id")
        p_ga.add_argument("--note", default="")
        p_ga.add_argument(
            "--option",
            default="",
            help="The gate's agent_options token this decision carries",
        )
        p_ga.add_argument("--actor", default="operator")

    # retire
    p_ret = sub.add_parser(
        "retire", help="Rank arms for retirement and record holds/selections"
    )
    r_sub = p_ret.add_subparsers(dest="r_cmd", required=True)
    r_sub.add_parser("list", help="Lanes and arms ranked for retirement")
    p_rh = r_sub.add_parser("hold", help="Hold an arm or lane, or release it")
    p_rh.add_argument("target_kind", choices=("lane", "arm"))
    p_rh.add_argument("target")
    p_rh.add_argument("--release", action="store_true", help="Release the hold")
    p_rs = r_sub.add_parser(
        "select", help="Select or deselect a target for the next retirement batch"
    )
    p_rs.add_argument("target_kind", choices=("lane", "arm"))
    p_rs.add_argument("target")
    p_rs.add_argument("--deselect", action="store_true", help="Deselect instead of select")
    p_rs.add_argument("--note", default="", help="Required when selecting a lane")

    # autonomy
    p_au = sub.add_parser(
        "autonomy", help="Show or flip the gate-autonomy switches (gate types, switches, classes)"
    )
    au_sub = p_au.add_subparsers(dest="a_cmd")
    au_sub.add_parser("show", help="Show every switch with its effective value and holdings")
    p_aus = au_sub.add_parser("set", help="Flip one switch on or off by its key")
    p_aus.add_argument("key", help="Composite key, e.g. class:licence or gate_type:post_fit")
    p_aus.add_argument("state", choices=("on", "off"))

    # spend
    p_sp = sub.add_parser("spend", help="Inspect the spend budget and backfill attribution")
    sp_sub = p_sp.add_subparsers(dest="sp_cmd", required=True)
    sp_sub.add_parser("show", help="Show the live spend budget and window spend")
    p_spb = sp_sub.add_parser(
        "backfill", help="Fill model/provider on recorded runs from their transcripts"
    )
    p_spb.add_argument("--since", default=None, help="Only runs started at/after this ISO time")
    p_spb.add_argument("--actor", default="operator")

    # storage
    p_storage = sub.add_parser(
        "storage", help="Inspect and write the BeeGFS pool cap ledger"
    )
    st_sub = p_storage.add_subparsers(dest="st_cmd", required=True)
    p_sts = st_sub.add_parser(
        "status", help="Pool usage, per-node floors, sentinel and the last ledger rows"
    )
    p_sts.add_argument("--limit", type=int, default=20)
    p_stl = st_sub.add_parser("ledger", help="The append-only admission/free rows")
    p_stl.add_argument("--kind", choices=("admit", "free"), default=None)
    p_stl.add_argument("--limit", type=int, default=20)
    p_sta = st_sub.add_parser(
        "admit", help="Reserve bytes for a download; refused unless the ledger can pair it"
    )
    p_sta.add_argument("--subject", required=True, help="HF repo id or image ref")
    p_sta.add_argument("--bytes", type=int, required=True)
    p_sta.add_argument("--receipt", required=True, help="The item id or the retire receipt")
    p_sta.add_argument(
        "--models", type=int, default=None,
        help="1 when the repo enters the cache; default: 1 only when new to the ledger",
    )
    p_sta.add_argument("--item-id", default="")
    p_sta.add_argument("--note", default="")
    p_sta.add_argument("--actor", default="operator")
    p_stf = st_sub.add_parser("free", help="Record one measured free")
    p_stf.add_argument("--subject", required=True, help="The deleted repo id or image ref")
    p_stf.add_argument("--bytes", type=int, required=True, help="Measured df -B1 delta")
    p_stf.add_argument("--receipt", required=True, help="retire:<arm>@<sha> or a reclaim id")
    p_stf.add_argument("--models", type=int, default=0)
    p_stf.add_argument("--item-id", default="")
    p_stf.add_argument("--note", default="")
    p_stf.add_argument("--actor", default="operator")
    p_stc = st_sub.add_parser(
        "clear", help="Clear the head sentinel, close the critical, record the measurement"
    )
    p_stc.add_argument("--actor", default="operator")
    for p_st in (p_sts, p_stl, p_sta, p_stf, p_stc):
        p_st.add_argument("--config-dir", default=None, help="Override config directory")
        p_st.add_argument(
            "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS,
            help="Emit raw JSON output",
        )

    # roles
    p_roles = sub.add_parser("roles", help="Show or change the per-worker model slots")
    p_roles.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=SLOT",
        help="default=@slot, track.<name>=@slot, or stage.<name>=@slot (repeatable)",
    )
    p_roles.add_argument(
        "--refresh", action="store_true", help="Refresh omp's slot list (cached 12 hours)"
    )
    p_roles.add_argument("--actor", default="cli")
    p_roles.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS,
        help="Emit raw JSON output",
    )

    # track (the discovery-track stage policies; the scout keeps `scheduled set`)
    p_trk = sub.add_parser("track", help="Show or set the discovery-track stage policies")
    trk_sub = p_trk.add_subparsers(dest="trk_cmd", required=True)
    p_trk_show = trk_sub.add_parser("show", help="Show the three discovery stages")
    p_trk_show.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS,
        help="Emit raw JSON output",
    )
    p_trk_set = trk_sub.add_parser("set", help="Set one intake stage's policy")
    p_trk_set.add_argument("stage", choices=["intake_new", "intake_repin"])
    p_trk_set.add_argument(
        "--enabled", dest="enabled", action="store_true", default=None,
        help="Run the stage's tick pass",
    )
    p_trk_set.add_argument(
        "--no-enabled", dest="enabled", action="store_false",
        help="Stop the stage's tick pass",
    )
    p_trk_set.add_argument(
        "--min-interval-s", type=float, default=None,
        help="Seconds between passes (0 = every tick)",
    )
    p_trk_set.add_argument("--per-tick", type=int, default=None)
    p_trk_set.add_argument("--per-day", type=int, default=None)
    p_trk_set.add_argument("--max-in-flight", type=int, default=None)
    p_trk_set.add_argument("--min-age-s", type=float, default=None)
    p_trk_set.add_argument(
        "--kinds", default=None,
        help="Comma list for intake_new: model,runtime,combo",
    )
    p_trk_set.add_argument("--actor", default="cli")
    p_trk_set.add_argument(
        "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS,
        help="Emit raw JSON output",
    )

    # fleet
    p_f = sub.add_parser("fleet", help="Inspect fleet nodes and manage leases/fences")
    f_sub = p_f.add_subparsers(dest="f_cmd", required=True)
    f_sub.add_parser("status", help="Show nodes, active leases, and fences")
    f_sub.add_parser("probe", help="Trigger an immediate SSH fleet probe")
    p_fr = f_sub.add_parser(
        "reserve",
        help="Queue a reservation that fills as nodes free",
        description=(
            "Queue a reservation that fills as nodes free. On an interactive "
            "terminal it is operator-class and outranks every agent hold; a "
            "piped or agent session is agent-class. Operator-class records "
            "intent, not authority: any same-UID process can post to the "
            "loopback API, so it is not a security boundary."
        ),
    )
    p_fr.add_argument("nodes", nargs="*", help="Explicit nodes (omit for a shape reservation)")
    p_fr.add_argument("--holder", default="operator")
    p_fr.add_argument("--ttl", type=float, default=3600.0)
    p_fr.add_argument("--reason", default="manual reservation")
    p_fr.add_argument("--node-cost", type=int, default=None, help="Nodes for a shape reservation")
    p_fr.add_argument("--tp", type=int, default=1)
    p_fr.add_argument("--count", type=int, default=1)
    p_fr.add_argument("--for-item", default=None, help="Hold the nodes for this item only")
    p_frel = f_sub.add_parser("release", help="Release a lease by ID")
    p_frel.add_argument("lease_id")
    p_frel.add_argument("--reason", default="operator release")
    p_ff = f_sub.add_parser(
        "fence",
        help="Permanently fence nodes",
        description=(
            "Permanently fence nodes; the fence never evicts, it queues until "
            "its node set is free. On an interactive terminal it is "
            "operator-class and outranks agent holds while queued; a piped or "
            "agent session is agent-class. Operator-class records intent, not "
            "authority: any same-UID process can post to the loopback API, so "
            "it is not a security boundary."
        ),
    )
    p_ff.add_argument("nodes", nargs="+")
    p_ff.add_argument(
        "--workload",
        default="",
        help="What the reservation is for (free text); required without --recipe",
    )
    p_ff.add_argument(
        "--recipe",
        default="",
        help="Shipped recipe name from sparkrun's catalog (@littlecedar/...); "
        "the daemon derives the workload record",
    )
    p_ff.add_argument(
        "--cluster",
        default="",
        help="sparkrun cluster the recipe launch must name (required with --recipe)",
    )
    p_ff.add_argument("--reason", required=True)
    p_ff.add_argument(
        "--workload-kind",
        choices=("sparkrun", "systemd", "container"),
        default=None,
        help="Record the workload a gap must stop and restart (with the flags below)",
    )
    p_ff.add_argument("--workload-name", default="", help="Task id, unit or container name")
    p_ff.add_argument("--workload-stop", default="", help="Stop command")
    p_ff.add_argument("--workload-gone-check", default="", help="Command proving it is gone")
    p_ff.add_argument("--workload-start", default="", help="Start command")
    p_ff.add_argument(
        "--workload-healthy-check", default="", help="Command proving it is healthy"
    )
    p_ff.add_argument("--workload-port", type=int, default=None, help="Optional TCP port")
    p_fe = f_sub.add_parser(
        "fence-edit",
        help="Amend a fence's recorded stop/start commands",
        description=(
            "Amend the recorded start and stop commands of an existing fence "
            "without releasing it: the node set, workload and hold stay as they "
            "are, and the change is recorded in the fence audit log with its "
            "before and after values."
        ),
    )
    p_fe.add_argument("lease_id")
    p_fe.add_argument("--name", default=None, help="New recorded workload name")
    p_fe.add_argument("--start-command", default=None, help="New recorded start command")
    p_fe.add_argument("--stop-command", default=None, help="New recorded stop command")
    p_fe.add_argument("--gone-check", default=None, help="New recorded gone check")
    p_fe.add_argument("--healthy-check", default=None, help="New recorded healthy check")
    p_fe.add_argument(
        "--recipe",
        default=None,
        help="Record a shipped recipe replacement from sparkrun's catalog",
    )
    p_fe.add_argument(
        "--cluster",
        default=None,
        help="sparkrun cluster the replacement launch must name (with --recipe)",
    )
    p_fe.add_argument(
        "--apply",
        default=None,
        choices=("now", "next_gap"),
        help="Apply the recorded replacement now, or at the next gap (default)",
    )
    p_fe.add_argument("--reason", required=True)
    p_fuf = f_sub.add_parser("unfence", help="Remove a permanent fence")
    p_fuf.add_argument("--lease-id", default=None)
    p_fuf.add_argument("--nodes", nargs="*", default=None)
    p_fuf.add_argument("--reason", required=True)
    p_fuf.add_argument("--force", action="store_true")
    p_fgap = f_sub.add_parser("gap", help="Book, list or cancel a fence's scheduled gap windows")
    gap_sub = p_fgap.add_subparsers(dest="gap_cmd", required=True)
    p_gadd = gap_sub.add_parser("add", help="Book a window on one fence")
    p_gadd.add_argument("--fence", required=True, help="The fence lease id")
    p_gadd.add_argument("--start", required=True, help="Absolute start (ISO 8601)")
    p_gadd.add_argument("--end", required=True, help="Absolute end (ISO 8601)")
    p_gadd.add_argument("--reason", required=True)
    p_gadd.add_argument("--creator", default="operator")
    p_gadd.add_argument("--days", default=None, help="Recurrence weekdays, e.g. mon,tue")
    p_gadd.add_argument("--from", dest="recur_start", default=None, help="Local start HH:MM")
    p_gadd.add_argument("--to", dest="recur_end", default=None, help="Local end HH:MM")
    p_gadd.add_argument("--tz", dest="timezone", default=None, help="IANA timezone name")
    p_gadd.add_argument("--until", dest="recur_until", default=None, help="Last day (ISO 8601)")
    gap_sub.add_parser("list", help="List every booked gap and its state")
    p_gcancel = gap_sub.add_parser("cancel", help="Cancel a booked gap")
    p_gcancel.add_argument("gap_id")
    p_gcancel.add_argument("--reason", default="operator cancelled")

    # receipts
    p_r = sub.add_parser("receipts", help="Inspect receipts and stage logs")
    r_sub = p_r.add_subparsers(dest="r_cmd", required=True)
    p_rl = r_sub.add_parser("list", help="List receipts")
    p_rl.add_argument("--item-id", default=None)
    p_rs = r_sub.add_parser("show", help="Show one receipt")
    p_rs.add_argument("receipt_id")
    p_rlog = r_sub.add_parser("logs", help="Show stage run log (alias of `runs log`)")
    p_rlog.add_argument("run_id")
    p_rlog.add_argument(
        "--format", dest="log_format", choices=("auto", "progress", "raw"), default="auto"
    )
    p_rlog.add_argument("--follow", "-f", action="store_true", dest="follow")

    # pr
    p_pr = sub.add_parser("pr", help="Inspect active GitHub PRs")
    pr_sub = p_pr.add_subparsers(dest="pr_cmd", required=True)
    pr_sub.add_parser("status", help="List items with active PR branches/URLs")
    p_reconcile = pr_sub.add_parser(
        "reconcile",
        help="Classify every open factory PR (dry run), or apply the plan",
    )
    p_reconcile.add_argument(
        "--apply",
        action="store_true",
        help="Queue, repair, close and reconcile (default: read-only dry run)",
    )

    # merge-recovery
    p_mr = sub.add_parser(
        "merge-recovery",
        help="Audit or explicitly recover PRs closed by a merge-wait clock",
    )
    mr_sub = p_mr.add_subparsers(dest="mr_cmd", required=True)
    p_mra = mr_sub.add_parser("audit", help="Read-only audit of clock conflict-verdict closures")
    p_mra.add_argument("--config-dir", default=None, help="Override config directory")
    p_mra.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit raw JSON output",
    )
    p_mrr = mr_sub.add_parser(
        "recover",
        help="Recover one explicitly named closed PR (never a bulk reopen)",
    )
    p_mrr.add_argument("--pr", type=int, required=True, help="Closed PR number to recover")
    p_mrr.add_argument("--config-dir", default=None, help="Override config directory")
    p_mrr.add_argument("--dry-run", action="store_true", help="Report the recovery audit only")
    p_mrr.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit raw JSON output",
    )

    # deploy
    p_dep = sub.add_parser("deploy", help="Deploy-pending fence operations")
    dep_sub = p_dep.add_subparsers(dest="dep_cmd", required=True)
    p_dep_check = dep_sub.add_parser(
        "check",
        help=(
            "Compare the recorded deployed head with origin/main; writes "
            "deploy-pending.json when they differ (exit 1 = pending, 2 = cannot prove)"
        ),
    )
    p_dep_check.add_argument("--config-dir", default=None, help="Override config directory")
    p_dep_update = dep_sub.add_parser(
        "update",
        help="Deploy the pending update through autofactory-deploy --apply",
    )
    p_dep_update.add_argument("--config-dir", default=None, help="Override config directory")
    p_dep_update.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the pending target and what would be applied; change nothing",
    )

    # budget
    p_budget = sub.add_parser(
        "budget", help="Show or change the one live budget document"
    )
    budget_sub = p_budget.add_subparsers(dest="b_cmd", required=True)
    p_bshow = budget_sub.add_parser(
        "show", help="Every budget row: stored, effective and source"
    )
    p_bshow.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=argparse.SUPPRESS,
        help="Emit raw JSON output",
    )
    p_bset = budget_sub.add_parser(
        "set", help="Set row values, e.g. factory.allowed_usd=2.5"
    )
    p_bset.add_argument("values", nargs="+", metavar="FIELD=VALUE")
    p_bset.add_argument("--actor", default="cli")
    p_binh = budget_sub.add_parser(
        "inherit", help="Clear a stream row or a scope limit so it inherits"
    )
    p_binh.add_argument("fields", nargs="+", metavar="FIELD")
    p_binh.add_argument("--actor", default="cli")
    p_bres = budget_sub.add_parser(
        "reseed",
        help="Re-apply the seed from config.toml and the legacy files (dry run by default)",
    )
    p_bres.add_argument("--apply", action="store_true", help="Write (default: report only)")
    p_bres.add_argument("--config-dir", default=None, help="Override config directory")
    p_bres.add_argument("--actor", default="cli")
    budget_sub.add_parser("spend", help="Show the measured window spend")
    p_backfill = budget_sub.add_parser(
        "backfill",
        help=(
            "Write the stream default allowance on existing cards "
            "(read-only report unless --apply)"
        ),
    )
    p_backfill.add_argument("--apply", action="store_true", help="Write (default: report only)")
    p_backfill.add_argument("--config-dir", default=None, help="Override config directory")
    p_backfill.add_argument(
        "--allowed-h",
        type=float,
        default=None,
        dest="allowed_h",
        help="Target hours (default: the card's stream row)",
    )
    p_backfill.add_argument(
        "--allowed-usd",
        type=float,
        default=None,
        dest="allowed_usd",
        help="Target dollars (default: the card's stream row)",
    )
    p_backfill.add_argument(
        "--terminal",
        action="store_true",
        help="Also include done/retired cards (default: live cards only)",
    )
    p_backfill.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="ITEM_ID",
        help="Skip one item id (repeatable)",
    )

    # gc
    p_gc = sub.add_parser("gc", help="Board dismissal and receipt retention")
    gc_sub = p_gc.add_subparsers(dest="gc_cmd", required=True)
    gc_sub.add_parser("status", help="Show the open digest and the last sweep report")
    p_gc_run = gc_sub.add_parser("run", help="Run one sweep now (default: deletes what is due)")
    p_gc_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute every candidate; write nothing (no event, branch, row or dir)",
    )

    # export
    p_ex = sub.add_parser("export", help="Render point-in-time snapshot (never committed to git)")
    p_ex.add_argument("--format", dest="fmt", choices=("json", "md"), default="md")
    p_ex.add_argument("--output", default=None, help="Optional local file path")

    return parser


def _merge_limit_sets(current: dict[str, Any], raw_sets: list[str]) -> dict[str, Any]:
    """Merge ``--set stage.authoring=2`` pairs onto the current file overlay."""
    document = json.loads(json.dumps(current))
    stages = dict(document.get("stages") or {})
    tracks = dict(document.get("tracks") or {})
    for raw in raw_sets:
        key, sep, value = raw.partition("=")
        if not sep:
            raise CLIError(f"expected KEY=VALUE, got {raw!r}")
        key = key.strip().lower()
        try:
            cap = int(value.strip())
        except ValueError as exc:
            raise CLIError(f"{raw!r}: cap must be an integer") from exc
        if key in {"max_parallel", "max_parallel_runs", "global"}:
            document["max_parallel_runs"] = cap
        elif key in {"merge_repair", "repair"}:
            document["merge_repair"] = cap
        elif key.startswith("stage.") and len(key) > len("stage."):
            stages[key[len("stage.") :]] = cap
        elif key.startswith("track.") and len(key) > len("track."):
            tracks[key[len("track.") :]] = cap
        else:
            raise CLIError(
                f"{raw!r}: expected max_parallel=N, merge_repair=N, "
                "stage.<name>=N, or track.<name>=N"
            )
    if stages:
        document["stages"] = stages
    if tracks:
        document["tracks"] = tracks
    return document


def _logs_tail(args: Any, client: "FactoryClient") -> int:
    """Create a logging-daemon channel and print/follow it over the WebSocket."""
    from autofactory import logwire
    from autofactory.config import load_app_config, default_config_dir

    target = args.target or ""
    body: dict[str, Any] = {}
    if args.run_id:
        body["run_id"] = args.run_id
    elif target:
        body["job_id"] = target
    else:
        raise CLIError("logs tail requires a job id or --run-id")
    try:
        cfg = load_app_config(default_config_dir() / "config.toml", require_repo_exists=False)
        logs = cfg.logs
    except Exception:  # noqa: BLE001 - fall back to the default port
        from autofactory.config import LogsConfig

        logs = LogsConfig()
    host = "127.0.0.1" if logs.host in {"127.0.0.1", "localhost"} else "[::1]"
    base = f"http://{host}:{logs.port}"
    import urllib.request

    raw = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        base + "/channels", data=raw, method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        info = json.loads(response.read().decode("utf-8"))
    url = str(info.get("ws_url") or "")
    key = str(info.get("key") or "")
    if not url or not key:
        raise CLIError("logging daemon returned no channel")
    since = max(0, int(args.since or 0))
    if since:
        url = f"{url}?since={since}"
    with logwire.WSClient(url, key=key, timeout=30.0) as ws:
        try:
            while True:
                try:
                    for message in ws.messages(timeout=30.0):
                        kind = message.get("type")
                        if kind == "line":
                            print(message.get("line", ""), flush=True)
                        elif kind == "hello":
                            continue
                        elif kind == "end":
                            return 0
                        elif kind == "warn" and not args.as_json:
                            print(
                                f"[{message.get('code')}] {message.get('detail')}",
                                file=sys.stderr,
                                flush=True,
                            )
                        elif args.as_json:
                            print(json.dumps(message), flush=True)
                except TimeoutError:
                    continue
        except (KeyboardInterrupt, logwire.WSEnded):
            return 0
    return 0


def _runs_log(args: Any, client: "FactoryClient") -> int:
    """Print/follow one stage-run log via /api/runs/<id>/log (offset resume)."""
    run_id = urllib.parse.quote(args.run_id, safe="")
    path = f"/api/runs/{run_id}/log"
    if getattr(args, "log_format", "auto") in {"progress", "raw"}:
        path += f"?format={args.log_format}"
    data = client.request("GET", path)
    run = data.get("run") if isinstance(data, dict) else None
    fmt = getattr(args, "log_format", "auto")
    if fmt == "auto" and isinstance(run, dict) and run.get("runner_kind") == "omp":
        data = client.request("GET", path + ("&" if "?" in path else "?") + "format=progress")
        path = path + ("&" if "?" in path else "?") + "format=progress"
    log = str((data or {}).get("log") or "")
    sys.stdout.write(log)
    if log and not log.endswith("\n"):
        sys.stdout.write("\n")
    sys.stdout.flush()
    if not getattr(args, "follow", False):
        return 0
    offset = int((data or {}).get("next_offset") or 0)
    while True:
        try:
            time.sleep(1.0)
            sep = "&" if "?" in path else "?"
            chunk = client.request("GET", f"{path}{sep}offset={offset}")
            if chunk.get("reset"):
                print("[log reset]", flush=True)
            text = str(chunk.get("log") or "")
            if text:
                sys.stdout.write(text if text.endswith("\n") else text + "\n")
                sys.stdout.flush()
            offset = int(chunk.get("next_offset") or offset)
        except KeyboardInterrupt:
            return 0
        except CLIError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1


TUI_INSTALL_HINT = (
    "autofactory tui needs the optional textual dependency. From the autofactory/ "
    "directory, install and run it with:\n"
    "  uv sync --extra web --extra tui\n"
    "  uv run --extra web --extra tui bin/autofactory tui"
)


def _run_tui(url: str) -> int:
    """Start the viewer; the extra is checked before the terminal check."""
    try:
        import textual  # noqa: F401  # the extra's marker dependency
    except ImportError:
        print(TUI_INSTALL_HINT, file=sys.stderr)
        return 2
    from autofactory.config import default_config_dir, load_app_config
    from autofactory.tui import main as tui_main

    # The receipts view reads the daemon's own artifacts beside its state dir; a
    # workstation without a config simply has none to show.
    receipt_roots: list[Path] | None = None
    db_path: Path | None = None
    try:
        cfg = load_app_config(default_config_dir() / "config.toml", require_repo_exists=False)
        receipt_roots = [cfg.paths.receipts_dir]
        db_path = cfg.paths.db_path
    except Exception:  # noqa: BLE001 - the queue view works without a config
        receipt_roots = None

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "autofactory tui needs an interactive terminal: stdin and stdout must be a tty.",
            file=sys.stderr,
        )
        return 2
    return tui_main(url, receipt_roots, db_path)


def _watch_context(args: Any, *, initialize: bool):
    """The in-process context a watch verb needs, built from the live config."""
    import time as _time

    from autofactory import health
    from autofactory.config import load_factory_config
    from autofactory.db import FactoryDB
    from autofactory.identity import remote_branch_tip
    from autofactory.scheduled import ScheduledContext
    from autofactory.ssh import SSHClient

    cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
    db = FactoryDB(cfg.db_path)
    if initialize:
        db.initialize()
    state_dir = Path(cfg.app.paths.state_dir)
    repo_dir = Path(cfg.app.paths.repo_dir)
    remote = str(getattr(cfg.app.github, "remote", "origin") or "origin")
    base_branch = str(getattr(cfg.app.github, "base_branch", "main") or "main")
    # The local verb must be able to decide: the same runner and live roles
    # store the daemon builds, so `watch run --apply` makes the same calls.
    from autofactory.roles import ROLE_FILE_NAME, RolesStore
    from autofactory.runtime import build_omp_runner

    omp = build_omp_runner(cfg)
    omp.roles_store = RolesStore(state_dir / ROLE_FILE_NAME, omp=cfg.app.omp)
    ctx = ScheduledContext(
        db=db,
        state_dir=state_dir,
        repo_dir=repo_dir,
        remote=remote,
        base_branch=base_branch,
        deployed_head="",  # the deploy-state record is the deployed checkout, not this clone
        origin_tip=lambda: remote_branch_tip(repo_dir, remote, base_branch),
        worktree=lambda: health.worktree_status(repo_dir),
        clock=_time.time,
        cfg=cfg,
        transport=SSHClient(cfg.fleet),
        omp=omp,
    )
    return db, ctx


def _run_scheduled_set(args: Any) -> int:
    """`scheduled set`: the schedules.toml write plus the live row, same as the page."""
    from zoneinfo import ZoneInfo

    from autofactory import schedules as schedule_store
    from autofactory.config import load_factory_config
    from autofactory.db import FactoryDB
    from autofactory.scheduled import TASK_SPECS, next_due

    if args.schedule_enabled is None and args.at_hour is None and args.interval_s is None:
        raise CLIError("scheduled set needs at least one of --enabled/--disabled, --at-hour, --interval")
    if args.interval_s is not None and args.interval_s < 60:
        raise CLIError("--interval must be at least 60 seconds")
    if args.interval_s is not None and args.at_hour is not None:
        raise CLIError("choose --interval or --at-hour, not both")
    cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
    path = schedule_store.schedules_path(Path(cfg.app.source_path).parent)
    db = FactoryDB(cfg.db_path)
    try:
        try:
            document = schedule_store.write_schedule(
                path,
                args.name,
                schedule_store.TaskSchedule(
                    enabled=args.schedule_enabled,
                    interval_s=args.interval_s,
                    at_hour=args.at_hour,
                ),
                db=db,
                actor=args.actor,
                known=TASK_SPECS,
            )
        except schedule_store.ScheduleError as exc:
            raise CLIError(str(exc)) from exc
        merged = document[args.name]
        task = db.get_scheduled_task(args.name)
        if task is not None:
            enabled = task.enabled if merged.enabled is None else merged.enabled
            interval_s = task.interval_s if merged.interval_s is None else merged.interval_s
            at_hour = merged.at_hour or ""
            next_run = float(task.next_run_at)
            if at_hour and (str(task.at_hour or "") != at_hour or (enabled and not task.enabled)):
                next_run = next_due(
                    at_hour, interval_s, time.time(), ZoneInfo(cfg.app.scheduler.time_zone)
                )
            task = db.apply_scheduled_schedule(
                args.name,
                enabled=enabled,
                interval_s=interval_s,
                at_hour=at_hour,
                next_run_at=next_run,
                actor=args.actor,
            )
        _emit(task.to_dict() if task is not None else merged, as_json=args.as_json)
        if not args.as_json:
            print(f"{path} updated for {args.name}", flush=True)
        return 0
    finally:
        db.close()


def _watch_cli(args: Any) -> int:
    """`watch run|findings|escalate` against the live store (no daemon required)."""
    from autofactory.watch.handler import escalate_finding, run_watch

    if args.w_cmd in {"suppress", "unsuppress", "suppressions"}:
        from autofactory.config import load_factory_config
        from autofactory.watch import suppressions as supp

        cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
        path = supp.suppressions_path(cfg.state_dir)
        if args.w_cmd == "suppress":
            entry = supp.suppress(
                path, args.key, days=args.days, reason=args.reason, actor=args.actor
            )
            print(f"suppressed {args.key} until {entry['until']} ({entry['reason']})")
            return 0
        if args.w_cmd == "unsuppress":
            removed = supp.unsuppress(path, args.key)
            print(f"{'removed' if removed else 'no suppression for'} {args.key}")
            return 0 if removed else 1
        entries = supp.load(path)
        if args.as_json:
            _emit(entries, as_json=True)
            return 0
        if not entries:
            print("no operator suppressions")
            return 0
        for key, entry in sorted(entries.items()):
            print(f"{key}  until {entry['until']}  {entry['reason']} ({entry['actor']})")
        return 0

    if args.w_cmd == "findings":
        db, _ctx = _watch_context(args, initialize=False)
        try:
            state = None if args.state == "all" else args.state
            rows = [row.to_dict() for row in db.list_watch_findings(state=state)]
        except Exception as exc:  # noqa: BLE001 - schema 16 may not be applied yet
            print(f"watch findings: cannot read watch_findings: {exc}")
            return 2
        finally:
            db.close()
        if args.as_json:
            _emit(rows, as_json=True)
            return 0
        if not rows:
            print(f"no watch findings in state {args.state}")
            return 0
        for row in rows:
            evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
            print(
                f"{row['severity']:8s} {row['detector']:16s} {row['subject']:44s} "
                f"{row['state']:9s} {str(evidence.get('reason') or '')[:120]}"
            )
        return 0

    if args.w_cmd == "escalate":
        db, ctx = _watch_context(args, initialize=not args.dry_run)
        try:
            finding = db.get_watch_finding(args.key)
            if finding is None:
                print(f"watch escalate: unknown finding key {args.key!r}")
                return 2
            if args.dry_run:
                print(
                    f"would open one resolver pair for {finding.detector} on "
                    f"{finding.subject} (key {finding.key})"
                )
                return 0
            outcome = escalate_finding(ctx, finding)
            _emit(outcome, as_json=args.as_json)
            return 0 if outcome.get("escalated") else 1
        finally:
            db.close()

    db, ctx = _watch_context(args, initialize=not args.dry_run)
    try:
        result = run_watch(ctx, dry_run=args.dry_run, apply_repairs=args.apply)
    finally:
        db.close()
    if args.as_json:
        _emit(result.to_dict(), as_json=True)
        return 0
    print(f"watch {result.run_id}: {result.detail}")
    if result.suppressed:
        print(
            "  suppressed: "
            + ", ".join(f"{k} {v}" for k, v in sorted(result.suppressed.items()))
        )
    for finding in result.findings:
        evidence = finding.get("evidence") if isinstance(finding.get("evidence"), dict) else {}
        print(
            f"  {finding['severity']:8s} {finding['detector']:16s} "
            f"{finding['subject']:44s} {finding['state']:9s} "
            f"{str(evidence.get('reason') or '')[:160]}"
        )
    for row in result.repairs:
        print(f"  repair {row.get('repair')}: {'applied' if row.get('applied') else 'refused'} "
              f"{row.get('detail') or row.get('refusal')}")
    for row in result.escalations:
        if row.get("escalated"):
            print(
                f"  escalate {row.get('key')} -> {row.get('case_item_id')}"
                + (" (reused)" if row.get("deduped") else "")
            )
        elif row.get("refusal"):
            print(f"  escalate {row.get('key')} refused: {row.get('refusal')}")
    print(f"report: {result.report_path}")
    return 0


def _budget_store(cfg: Any) -> Any:
    """The live budget document for a command that runs without the daemon."""
    from autofactory.budgets import BUDGET_FILE_NAME, BudgetStore

    state_dir = Path(cfg.app.paths.state_dir)
    budget_file = str(getattr(cfg.app.budget, "file", "") or "")
    path = (
        Path(budget_file).expanduser()
        if budget_file
        else state_dir / BUDGET_FILE_NAME
    )
    if budget_file and not path.is_absolute():
        path = state_dir / path
    return BudgetStore(path, cfg=cfg.app, state_dir=state_dir)


def _budget_rows(report: dict[str, Any]) -> list[dict[str, str]]:
    from autofactory import budgetpage

    return [row for section in budgetpage.rows(report) for row in section["rows"]]


def _budget_fields(report: dict[str, Any]) -> dict[str, str]:
    return {row["field"]: row["value"] for row in _budget_rows(report)}


def _print_budgets(report: dict[str, Any]) -> None:
    """Sections and one line per row: label, stored, effective, source."""
    from autofactory import budgetpage

    file_error = str(report.get("file_error") or "")
    if file_error:
        print(f"budget file problem: {file_error} — the last good document is in force")
    for section in budgetpage.rows(report):
        print(section["label"])
        for row in section["rows"]:
            print(
                f"  {row['label']}  stored {row['value'] or '—'}  "
                f"effective {row['effective'] or '—'}  from {row['source'] or '—'}"
            )


def _budget_max_cap(cfg: Any) -> int:
    from autofactory.limits import MAX_LIMIT

    scheduler = cfg.app.scheduler
    return max(
        int(getattr(scheduler, "max_parallel_runs", MAX_LIMIT) or MAX_LIMIT),
        int(getattr(scheduler, "pool_capacity", MAX_LIMIT) or MAX_LIMIT),
    )


def _run_budget_set(client: "FactoryClient", args: Any) -> int:
    from autofactory import budgetpage

    report = client.request("GET", "/api/budget")
    fields = _budget_fields(report)
    for raw in args.values:
        field, sep, value = raw.partition("=")
        field = field.strip()
        if not sep or not field:
            raise CLIError(f"expected FIELD=VALUE, got {raw!r}")
        if field not in fields:
            raise CLIError(
                f"unknown budget field {field!r}; see `autofactory budget show`"
            )
        fields[field] = value.strip()
    document = budgetpage.document(fields)
    updated = client.request("PUT", "/api/budget", {**document, "actor": args.actor})
    _print_budgets(updated)
    return 0


def _run_budget_inherit(client: "FactoryClient", args: Any) -> int:
    from autofactory import budgetpage

    report = client.request("GET", "/api/budget")
    fields = _budget_fields(report)
    for field in args.fields:
        if field not in fields:
            raise CLIError(
                f"unknown budget field {field!r}; see `autofactory budget show`"
            )
        if not field.startswith(("stream.", "limit.")):
            raise CLIError(
                f"{field} is a stored row and cannot be cleared; a step or factory "
                "row always resolves, so set a value instead"
            )
        fields[field] = ""
    document = budgetpage.document(fields)
    updated = client.request("PUT", "/api/budget", {**document, "actor": args.actor})
    _print_budgets(updated)
    return 0


def _run_budget_reseed(client: "FactoryClient", args: Any) -> int:
    from autofactory.budgets import seed_document
    from autofactory.config import load_factory_config

    cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
    seed = seed_document(
        cfg.app, Path(cfg.app.paths.state_dir), max_cap=_budget_max_cap(cfg)
    )
    payload = {
        key: seed[key]
        for key in (
            "window",
            "total_usd",
            "thresholds",
            "pause_classes",
            "limits",
            "node_hour_usd",
            "levels",
        )
    }
    report = client.request("GET", "/api/budget")
    current = _budget_fields(report)
    seeded = _budget_fields({"document": payload})
    changes = [
        (field, current.get(field, ""), value)
        for field, value in seeded.items()
        if current.get(field, "") != value
    ]
    changes += [
        (field, value, "")
        for field, value in sorted(current.items())
        if field not in seeded and value
    ]
    if not changes:
        print("budget reseed: already at the seed")
        return 0
    for field, before, after in changes:
        print(f"reseed  {field}: {before or '—'} -> {after or '—'}")
    if not args.apply:
        print(f"budget reseed: {len(changes)} change(s) planned (dry run; --apply writes)")
        return 0
    updated = client.request("PUT", "/api/budget", {**payload, "actor": args.actor})
    _print_budgets(updated)
    return 0


def _flat_caps(document: dict[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {
        key: document[key]
        for key in ("max_parallel_runs", "merge_repair", "merge_lane_cap")
        if key in document
    }
    for name, cap in (document.get("stages") or {}).items():
        flat[f"stage.{name}"] = cap
    for name, cap in (document.get("tracks") or {}).items():
        flat[f"track.{name}"] = cap
    return flat


def _caps_seed(args: Any) -> dict[str, Any]:
    """The one-time caps seed: the legacy file plus the config support pair."""
    from autofactory.budgets import seed_document
    from autofactory.config import load_factory_config

    cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
    seed = dict(
        seed_document(
            cfg.app, Path(cfg.app.paths.state_dir), max_cap=_budget_max_cap(cfg)
        )["caps"]
    )
    tracks = dict(seed.get("tracks") or {})
    tracks["support"] = max(1, int(cfg.app.scheduler.support_max_runs)) + max(
        0, int(cfg.app.scheduler.support_overflow_runs)
    )
    seed["tracks"] = tracks
    return seed


def _run_limits_reseed(
    client: "FactoryClient", args: Any, report: dict[str, Any]
) -> int:
    seed = _caps_seed(args)
    current = _flat_caps(report.get("file_limits") or {})
    seeded = _flat_caps(seed)
    changes = [
        (key, current.get(key, "unset"), seeded.get(key, "unset"))
        for key in sorted(set(current) | set(seeded))
        if current.get(key, "unset") != seeded.get(key, "unset")
    ]
    if not changes:
        print("scheduler limits reseed: already at the seed")
        return 0
    for key, before, after in changes:
        print(f"reseed  {key}: {before} -> {after}")
    if not args.apply:
        print(
            f"scheduler limits reseed: {len(changes)} change(s) planned "
            "(dry run; --apply writes)"
        )
        return 0
    updated = client.request(
        "PUT", "/api/scheduler/limits", {"actor": "operator", "limits": seed}
    )
    _emit(updated, as_json=args.as_json)
    return 0


def _gb_text(value: Any) -> str:
    try:
        return f"{float(value) / 1e9:.1f} GB"
    except (TypeError, ValueError):
        return "unknown"


def _storage_row(entry: Any) -> str:
    data = entry.to_dict() if hasattr(entry, "to_dict") else dict(entry)
    return (
        f"{data.get('created_at')} {data.get('kind', ''):<5} "
        f"{int(data.get('bytes') or 0):>15} B {int(data.get('models') or 0)} model(s) "
        f"{data.get('subject')} paired={data.get('paired_id') or '-'} "
        f"receipt={data.get('receipt')}"
    )


def _print_storage_status(report: dict[str, Any]) -> None:
    if report.get("policy_error"):
        print(f"storage policy problem: {report['policy_error']}")
    used = report.get("measured_used")
    last = report.get("last_measured")
    measured = (
        _gb_text(used) if used is not None else f"unmeasured (last {_gb_text(last)})"
    )
    print(
        f"pool: {measured} used of {_gb_text(report.get('target_bytes'))} target "
        f"({_gb_text(report.get('cap_bytes'))} cap) -- {report.get('pool_status')}"
    )
    unpaired = report.get("unpaired") or {}
    print(
        f"unpaired: {_gb_text(unpaired.get('bytes'))} / {unpaired.get('models', 0)} "
        f"model(s) over {unpaired.get('rows', 0)} free row(s)"
    )
    sentinel = report.get("sentinel")
    if sentinel:
        print(
            f"sentinel: present since {sentinel.get('since') or '?'} -- "
            f"{sentinel.get('freeing') or ''}"
        )
    else:
        print("sentinel: absent")
    for node in report.get("nodes") or []:
        state = "below floor" if node.get("below_floor", True) else "ok"
        print(
            f"node {node.get('node_id')}: free {_gb_text(node.get('free_bytes'))} "
            f"(floor {_gb_text(node.get('floor_bytes'))}) {state}"
        )
        if node.get("freeing"):
            print(f"  freeing: {node['freeing']}")
    for entry in report.get("preauthorized") or []:
        print(
            f"preauthorized {entry.get('subject')}: "
            f"{'used' if entry.get('used') else 'unused'}"
        )
    task = report.get("last_warden") or {}
    if task:
        print(
            f"warden: {task.get('last_outcome') or 'not run'} "
            f"{task.get('last_finished_at') or ''} {task.get('last_detail') or ''}".rstrip()
        )
    ledger = report.get("ledger") or []
    print(f"ledger (last {len(ledger)}):")
    for entry in ledger:
        print("  " + _storage_row(entry))


def _run_storage(args: Any) -> int:
    """The pool ledger's local verbs; the daemon host holds the transport."""
    from autofactory import storage
    from autofactory.config import load_factory_config
    from autofactory.db import FactoryDB
    from autofactory.ssh import SSHClient

    cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
    db = FactoryDB(cfg.db_path)
    db.initialize()
    transport = SSHClient(cfg.fleet)
    repo_dir = Path(cfg.app.paths.repo_dir)
    try:
        if args.st_cmd == "status":
            report = storage.status(
                db,
                repo_dir=repo_dir,
                cfg=cfg,
                transport=transport,
                limit=max(0, int(args.limit)),
            )
            if getattr(args, "as_json", False):
                _emit(report, as_json=True)
            else:
                _print_storage_status(report)
            return 0
        if args.st_cmd == "ledger":
            entries = db.list_storage_entries(kind=args.kind, limit=max(0, int(args.limit)))
            if getattr(args, "as_json", False):
                _emit([entry.to_dict() for entry in entries], as_json=True)
            elif not entries:
                print("storage ledger: no rows")
            else:
                for entry in entries:
                    print(_storage_row(entry))
            return 0
        if args.st_cmd == "admit":
            entry = storage.admit(
                db,
                subject=args.subject,
                size_bytes=args.bytes,
                receipt=args.receipt,
                transport=transport,
                repo_dir=repo_dir,
                factory=storage.factory_overrides(cfg),
                item_id=args.item_id,
                note=args.note,
                models=args.models,
                actor=args.actor,
            )
            _emit(entry.to_dict(), as_json=getattr(args, "as_json", False))
            return 0
        if args.st_cmd == "free":
            entry = storage.free(
                db,
                subject=args.subject,
                bytes=args.bytes,
                receipt=args.receipt,
                models=args.models,
                item_id=args.item_id,
                note=args.note,
                actor=args.actor,
                transport=transport,
                cfg=cfg,
                repo_dir=repo_dir,
            )
            _emit(entry.to_dict(), as_json=getattr(args, "as_json", False))
            return 0
        if args.st_cmd == "clear":
            report = storage.clear_gate(
                db,
                transport=transport,
                repo_dir=repo_dir,
                cfg=cfg,
                actor=args.actor,
            )
            _emit(report, as_json=getattr(args, "as_json", False))
            return 0
        raise CLIError(f"unknown storage subcommand: {args.st_cmd}")
    except storage.StorageRefused as exc:
        print(f"storage admit refused: {exc.reason}: {exc.detail}", file=sys.stderr)
        return 1
    except (storage.PolicyError, ValueError) as exc:
        print(f"storage: {exc}", file=sys.stderr)
        return 2
    finally:
        db.close()


def _run_budget_backfill(args: Any) -> int:
    """The sanctioned one-off: put every live card on its stream's allowance.

    Dry run by default. The target is the card's stream row (the factory row when
    the stream has none), so a support card gets the support pair. Each written
    card keeps its prior pair (and the extensions the write replaced) in
    ``spec.budget.history``; ``item.budget_set`` carries the audit trail. A card
    already settled is skipped, so a rerun writes nothing.
    """
    from autofactory import estimates
    from autofactory.config import load_factory_config
    from autofactory.db import FactoryDB
    from autofactory.models import ConflictError, ItemStatus

    cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
    store = _budget_store(cfg)
    db = FactoryDB(
        cfg.db_path,
        item_budget_defaults={
            "allowed_h": cfg.app.budget.item_allowed_h,
            "allowed_usd": cfg.app.budget.item_allowed_usd,
        },
        item_budget_provider=lambda track: store.card_default(track),
    )
    db.initialize()
    skip = {str(value) for value in (args.skip or [])}
    terminal = {ItemStatus.DONE, ItemStatus.RETIRED}
    changed = unchanged = skipped = 0
    try:
        for item in db.list_items():
            if item.id in skip:
                skipped += 1
                continue
            if not args.terminal and item.status in terminal:
                continue
            level = store.card_default(item.track.value)
            allowed_h = level["allowed_h"] if args.allowed_h is None else args.allowed_h
            allowed_usd = (
                level["allowed_usd"] if args.allowed_usd is None else args.allowed_usd
            )
            plan = estimates.default_budget_backfill(item, allowed_h, allowed_usd)
            if plan is None:
                unchanged += 1
                continue
            before = estimates.item_budget(item)
            before_ext = (
                float((item.spec.get("budget") or {}).get("h_extension") or 0.0),
                float((item.spec.get("budget") or {}).get("usd_extension") or 0.0),
            )
            if not args.apply:
                print(
                    f"plan  {item.id}  {item.title[:60]}  "
                    f"{before['allowed_h']:.2f}h/${before['allowed_usd']:.2f} "
                    f"(ext {before_ext[0]:.2f}h/${before_ext[1]:.2f}) -> "
                    f"{plan['allowed_h']:.2f}h/${plan['allowed_usd']:.2f} "
                    f"(ext {plan['h_extension']:.2f}h/${plan['usd_extension']:.2f})"
                )
                changed += 1
                continue
            try:
                updated = db.set_item_budget(
                    item.id,
                    **plan,
                    actor="operator",
                    note="one-off item default budget",
                )
            except ConflictError:
                retry = db.get_item(item.id)
                plan = (
                    None
                    if retry is None
                    else estimates.default_budget_backfill(retry, allowed_h, allowed_usd)
                )
                if plan is None:
                    unchanged += 1
                    continue
                updated = db.set_item_budget(
                    item.id,
                    **plan,
                    actor="operator",
                    note="one-off item default budget",
                )
            after = estimates.item_budget(updated)
            print(
                f"set   {item.id}  {item.title[:60]}  "
                f"{before['allowed_h']:.2f}h/${before['allowed_usd']:.2f} -> "
                f"{after['allowed_h']:.2f}h/${after['allowed_usd']:.2f}"
            )
            changed += 1
    finally:
        db.close()
    verb = "set" if args.apply else "planned"
    print(
        f"budget backfill: {verb} {changed}, unchanged {unchanged}, skipped {skipped}, "
        "target each card's stream row"
    )
    return 0


def _run_deploy_update(args: Any) -> int:
    """Deploy the pending update by running the existing ``autofactory-deploy --apply``.

    The drain, backup, restart, verification and pause handling stay in that one
    script; this command proves an update is pending (the same comparison as
    ``deploy check``) and propagates the script's exit code.
    """
    from autofactory.config import load_factory_config
    from autofactory.deploy import update_pending

    cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
    result = update_pending(
        Path(cfg.app.paths.state_dir), Path(cfg.app.paths.repo_dir), refresh=True
    )
    pair = f"deployed {result.deployed[:12]}, main {result.target[:12]}"
    if not result.pending:
        if result.source == "none":
            print(f"deploy update: cannot prove: {result.reason or 'no revisions'}")
            return 2
        print(f"deploy update: no pending deploy ({pair})")
        return 2
    if result.source == "marker":
        print(
            "deploy update: revision check unavailable: "
            f"{result.reason or 'unknown'}; using the deploy marker"
        )
    script = Path(cfg.app.paths.repo_dir) / "autofactory" / "bin" / "autofactory-deploy"
    units = os.environ.get(
        "AUTOFACTORY_DEPLOY_UNITS", "autofactory-logs.service autofactory.service"
    )
    if args.dry_run:
        print(f"deploy update: pending ({pair})")
        print(f"deploy update: would run {script} --apply, restarting {units}")
        return 0
    if not script.is_file():
        print(f"deploy update: deploy tool not found at {script}")
        return 2
    print(f"deploy update: applying {result.target} via {script} --apply")
    return subprocess.run([str(script), "--apply"]).returncode


def _run_merge_recovery(args: Any) -> int:
    """Local-DB merge-recovery audit / explicit per-PR recovery."""
    from autofactory.config import default_config_dir, load_app_config
    from autofactory.db import FactoryDB
    from autofactory.recovery import audit_closed_merges, recover_closed_pr
    from autofactory.scheduler import reconcile_landing_state

    config_dir = Path(args.config_dir) if args.config_dir else default_config_dir()
    config_path = config_dir / "config.toml"
    try:
        app = load_app_config(config_path, require_repo_exists=False)
    except Exception as exc:  # noqa: BLE001
        raise CLIError(f"cannot read {config_path}: {exc}") from exc
    db_path = app.paths.db_path
    if not Path(db_path).exists():
        raise CLIError(f"factory database not found: {db_path}")
    read_only = args.mr_cmd == "audit" or (
        args.mr_cmd == "recover" and bool(getattr(args, "dry_run", False))
    )
    db = FactoryDB(db_path, read_only=read_only)
    try:
        if args.mr_cmd == "audit":
            audit = audit_closed_merges(
                db,
                state_dir=app.paths.state_dir,
                repo_dir=app.paths.repo_dir,
            )
            try:
                audit["landing_dry_run"] = reconcile_landing_state(db, dry_run=True)
            except Exception as exc:  # noqa: BLE001 - audit still useful
                audit["landing_dry_run"] = {"errors": [f"{type(exc).__name__}: {exc}"]}
            if args.as_json:
                _emit(audit, as_json=True)
            else:
                print(
                    f"closed clock/verdict records: {audit['count']}; "
                    f"needs recovery: {audit['needs_recovery']}; "
                    f"recoverable: {audit['recoverable']}"
                )
                for row in audit["records"]:
                    print(
                        f"  PR #{row['pr_number']}: {row['blocker_class']} "
                        f"record={row['record_state']} landed={row['landed_state']} "
                        f"ref={'yes' if row['ref_available'] else 'no'} "
                        f"bundle={'yes' if row['bundle_path'] else 'no'}"
                    )
            return 0
        if args.mr_cmd == "recover":
            if args.dry_run:
                audit = audit_closed_merges(
                    db,
                    state_dir=app.paths.state_dir,
                    repo_dir=app.paths.repo_dir,
                )
                target = next(
                    (
                        row
                        for row in audit["records"]
                        if int(row["pr_number"]) == int(args.pr)
                    ),
                    None,
                )
                _emit(
                    {
                        "dry_run": True,
                        "pr_number": int(args.pr),
                        "audit": target,
                    },
                    as_json=args.as_json,
                )
                return 0 if target is not None else 1
            import os

            github = getattr(app, "github", None)
            gh_bin = str(
                getattr(github, "gh_binary", "")
                or os.environ.get("AUTOFACTORY_GH_BIN", "gh")
            )
            result = recover_closed_pr(
                db,
                int(args.pr),
                repo_dir=Path(app.paths.repo_dir),
                state_dir=Path(app.paths.state_dir),
                gh_bin=gh_bin,
                actor="operator",
            )
            _emit(result, as_json=args.as_json)
            return 0 if result.get("ok") else 1
        raise CLIError(f"unknown merge-recovery subcommand: {args.mr_cmd}")
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "queue" and args.q_cmd == "reassess" and not any(
        (args.track, args.stage, args.status, args.source)
    ):
        parser.error("queue reassess requires at least one of --track/--stage/--status/--source")
    if args.cmd == "logs-daemon":
        from autofactory.config import load_factory_config
        from autofactory.logdaemon import LogDaemon
        from autofactory.ssh import SSHClient

        cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
        if args.host is not None or args.port is not None:
            from dataclasses import replace

            cfg = replace(
                cfg,
                app=replace(
                    cfg.app,
                    logs=replace(
                        cfg.app.logs,
                        host=args.host or cfg.app.logs.host,
                        port=args.port or cfg.app.logs.port,
                    ),
                ),
            )
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        daemon = LogDaemon(cfg, SSHClient(cfg.fleet))
        server = daemon.build_server()
        print(f"logs-daemon listening on {cfg.app.logs.host}:{cfg.app.logs.port}", flush=True)
        try:
            server.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
        finally:
            daemon.shutdown()
        return 0

    if args.cmd == "budget" and args.b_cmd == "backfill":
        return _run_budget_backfill(args)

    if args.cmd == "storage":
        return _run_storage(args)

    if args.cmd == "tui":
        return _run_tui(args.url)

    if args.cmd == "watch":
        return _watch_cli(args)

    if args.cmd == "merge-recovery":
        return _run_merge_recovery(args)

    if args.cmd == "deploy":
        if args.dep_cmd == "update":
            return _run_deploy_update(args)
        from autofactory.config import load_factory_config
        from autofactory.deploy import DeployCheckError, check_deploy_pending

        cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
        try:
            fence = check_deploy_pending(cfg.app.paths.state_dir, cfg.app.paths.repo_dir)
        except DeployCheckError as exc:
            print(f"deploy check: cannot prove: {exc}")
            return 2
        if fence.pending:
            print(
                "deploy check: update pending "
                f"(deployed {fence.deployed_head[:12]}, main {fence.main_head[:12]})"
            )
            return 1
        if not fence.deployed_head:
            # A live deploy window owns the fence; there is nothing to compare.
            print("deploy check: deploy window in progress; nothing checked")
            return 2
        if fence.deployed_head == fence.main_head:
            print(
                "deploy check: up to date "
                f"(deployed {fence.deployed_head[:12]} = origin/main)"
            )
        else:
            print(
                "deploy check: no deploy pending "
                f"(deployed {fence.deployed_head[:12]}, main {fence.main_head[:12]})"
            )
        return 0

    client = FactoryClient(args.url)

    try:
        if args.cmd == "serve":
            from autofactory import gaprunner, gc
            from autofactory.api import FactoryAPI
            from autofactory.config import load_factory_config
            from autofactory.db import FactoryDB
            from autofactory.runtime import FactoryRuntime
            import os
            import threading

            cfg = load_factory_config(Path(args.config_dir) if args.config_dir else None)
            from autofactory.logs import configure_logging, log_path_for_logs_dir

            log_path = log_path_for_logs_dir(cfg.app.paths.logs_dir)
            configure_logging(log_path)
            logger = logging.getLogger("autofactory.cli")
            from autofactory.identity import code_identity

            logger.info("code identity: %s", code_identity() or "unknown")
            db = FactoryDB(
                cfg.db_path,
                item_budget_defaults={
                    "allowed_h": cfg.app.budget.item_allowed_h,
                    "allowed_usd": cfg.app.budget.item_allowed_usd,
                },
            )
            db.initialize()
            orphaned = db.assert_stage_consumers()
            if orphaned:
                from autofactory.models import StageConsumerError

                for row in orphaned:
                    logger.error(
                        "item %s sits at %s/%s (%s %s-source) with no stage consumer",
                        row["item_id"],
                        row["track"],
                        row["stage"],
                        row["kind"],
                        row["source"],
                    )
                raise StageConsumerError(
                    f"{len(orphaned)} item(s) sit in a stage with no consumer",
                    rows=orphaned,
                )
            db.sync_nodes_from_fleet(cfg.fleet)
            runtime = FactoryRuntime.from_config(cfg, db)
            recovered = runtime.startup_recovery()
            if recovered:
                logger.info(
                    "recovered %d interrupted item(s) after launch reconcile", len(recovered)
                )
            wait_report = runtime.startup_wait_sweep() if hasattr(runtime, "startup_wait_sweep") else {}
            wait_resolved = (
                len(wait_report.get("resolved") or [])
                if isinstance(wait_report, dict)
                else 0
            )
            logger.info("startup wait sweep: resolved=%d", wait_resolved)
            try:
                from autofactory.gates import selfresolve_technical_gates

                report = selfresolve_technical_gates(
                    db, cfg=cfg, dry_run=False, actor="startup"
                )
                logger.info(
                    "startup gate selfresolve: resolved=%d owner=%d technical=%d delegated=%d self_repair=%d parked=%d escalated=%d story_backfilled=%d tier_capped=%d skipped=%d failed=%d",
                    report["reclassified"],
                    report["owner"],
                    report["technical"],
                    report["delegated"],
                    report["self_repair"],
                    report["parked"],
                    report["escalated"],
                    report["story_backfilled"],
                    report["tier_capped"],
                    report["skipped"],
                    report["failed"],
                )
            except Exception as exc:  # noqa: BLE001 - surfaced in the log, never fatal
                logger.info("startup gate selfresolve failed: %s", exc)

            def _startup_reconcile() -> None:
                try:
                    report = runtime.reconcile_cluster()
                    logger.info("startup reconcile: %s", report)
                except Exception as exc:  # noqa: BLE001 - surfaced in the log, never fatal
                    logger.info("startup reconcile failed: %s", exc)
                try:
                    runtime.probe()
                except Exception as exc:  # noqa: BLE001
                    logger.info("initial fleet probe failed: %s", exc)

            threading.Thread(target=_startup_reconcile, name="autofactory-reconcile", daemon=True).start()
            api = FactoryAPI(
                db,
                lease_manager=runtime.lease_manager,
                scheduler=runtime.scheduler,
                fleet_prober=runtime.probe,
                discovery_trigger=runtime.request_discovery,
                review_trigger=runtime.request_discovery_review,
                repo_dir=cfg.app.paths.repo_dir,
                log_path=log_path,
                health_provider=runtime.health_snapshot_cached,
                state_dir=Path(cfg.app.paths.state_dir),
                schedules_dir=Path(cfg.app.source_path).parent,
                stage_policies=runtime.stage_policies,
                time_zone=str(cfg.app.scheduler.time_zone),
                budget_store=runtime.budget_store,
                roles_store=runtime.roles_store,
                budgets_configured=bool(
                    getattr(cfg.app.omp, "configured_budgets", frozenset())
                ),
                factory_config=cfg,
                transport=runtime.transport,
                gc_runner=lambda dry: gc.sweep(
                    db,
                    state_dir=Path(cfg.app.paths.state_dir),
                    repo_dir=Path(cfg.app.paths.repo_dir),
                    remote=cfg.app.github.remote,
                    base_branch=cfg.app.github.base_branch,
                    cfg=cfg.app.gc,
                    gh_bin=cfg.app.github.gh_binary,
                    dry_run=dry,
                    reclaim=runtime.run_reclaim_pass,
                ),
                gap_cutover=lambda lease_id: gaprunner.cutover_now(
                    db,
                    runtime.transport,
                    lease_id,
                    repo_dir=Path(cfg.app.paths.repo_dir),
                ),
                watch_runner=runtime.run_watch_pass,
                watch_escalator=runtime.escalate_watch_finding,
            )
            worktree = api.worktree
            logger.info(
                "worktree: state=%s head=%s dirty=%d path=%s",
                worktree["state"],
                worktree["head"] or "unknown",
                worktree["count"],
                worktree["path"] or "unconfigured",
            )
            host = args.host or cfg.app.server.host
            port = args.port or cfg.app.server.port
            # Importing the ASGI module configures Django settings, so every env knob
            # settings reads must be final before that import.
            allowed = [
                item.strip()
                for item in os.environ.get("AUTOFACTORY_ALLOWED_HOSTS", "").split(",")
                if item.strip()
            ]
            for required in (host, "127.0.0.1", "localhost", "[::1]"):
                if required not in allowed:
                    allowed.append(required)
            os.environ["AUTOFACTORY_ALLOWED_HOSTS"] = ",".join(allowed)
            # Django settings resolve factory.db from this; pin it to the config this
            # process actually opened so a --config-dir override cannot disagree.
            os.environ["AUTOFACTORY_FACTORY_DB"] = str(cfg.db_path)

            # An imported app object rules out pre-fork: exactly one scheduler/loop set exists.
            from autofactory.webdjango.asgi import create_application
            import uvicorn

            class _ShutdownAwareServer(uvicorn.Server):
                """Flag the runtime as stopping before uvicorn records the exit signal."""

                def handle_exit(self, sig: int, frame: Any) -> None:
                    runtime.begin_shutdown()
                    super().handle_exit(sig, frame)

            app = create_application(
                api=api,
                runtime=runtime,
                scheduler_interval_s=cfg.app.scheduler.poll_interval_s,
                probe_interval_s=max(cfg.app.scheduler.fleet_probe_ttl_s, 30.0),
            )
            try:
                server = _ShutdownAwareServer(
                    uvicorn.Config(
                        app,
                        host=host,
                        port=port,
                        log_config=None,
                        access_log=False,
                        timeout_graceful_shutdown=5,
                    )
                )
                server.run()
            finally:
                runtime.shutdown()
            return 0

        if args.cmd == "status":
            if args.watch:
                req = urllib.request.Request(f"{client.base_url}/api/events", method="GET")
                with urllib.request.urlopen(req, timeout=None) as resp:
                    for raw_line in resp:
                        sys.stdout.write(raw_line.decode("utf-8", errors="replace"))
                        sys.stdout.flush()
                return 0
            data = client.request("GET", "/api/status")
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "health":
            data = client.request("GET", "/api/health")
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "logs" and args.sub == "tail":
            return _logs_tail(args, client)

        if args.cmd == "logs":
            if args.sub is not None:
                raise CLIError('usage: autofactory logs [--lines N] [--follow] | logs tail <job-id>')
            if args.follow:
                req = urllib.request.Request(
                    f"{client.base_url}/api/logs/stream?lines={args.lines}", method="GET"
                )
                try:
                    with urllib.request.urlopen(req, timeout=None) as resp:
                        for raw_line in resp:
                            line = raw_line.decode("utf-8", errors="replace").rstrip("\n")
                            if not line.startswith("data: "):
                                continue
                            try:
                                payload = json.loads(line[len("data: "):])
                            except ValueError:
                                continue
                            print(
                                json.dumps(payload) if args.as_json else payload.get("line", ""),
                                flush=True,
                            )
                except KeyboardInterrupt:
                    return 0
                return 0
            data = client.request("GET", f"/api/logs?lines={args.lines}")
            if args.as_json:
                _emit(data, as_json=True)
            else:
                lines = data.get("lines", []) if isinstance(data, dict) else []
                for line in lines:
                    print(line, flush=True)
            return 0

        if args.cmd == "scheduled":
            return _run_scheduled_set(args)

        if args.cmd == "discover":
            data = client.request("POST", "/api/discovery/run", body={"focus_hint": args.focus})
            if args.as_json:
                _emit(data, as_json=True)
                return 0
            result = data.get("result") if isinstance(data, dict) else None
            run_id = result.get("run_id") if isinstance(result, dict) else None
            if not run_id:
                _emit(data, as_json=False)
                return 0
            hint = result.get("focus_hint") or args.focus or "all"
            print(f"discovery run {run_id} queued (focus: {hint})", flush=True)
            qs = urllib.parse.urlencode(
                {"after_id": result.get("event_id") or 0, "entity_type": "discovery", "entity_id": run_id}
            )
            req = urllib.request.Request(f"{client.base_url}/api/events?{qs}", method="GET")
            finished: dict[str, Any] | None = None
            with urllib.request.urlopen(req, timeout=None) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\n")
                    if not line.startswith("data:"):
                        continue  # comments, blank lines, id:/event: frames
                    try:
                        event = json.loads(line[len("data:"):].strip())
                    except ValueError:
                        continue
                    payload = event.get("payload") or {}
                    event_type = event.get("event_type", "")
                    if event_type == "discovery.started":
                        print("discovery sweep started", flush=True)
                    elif event_type == "discovery.progress":
                        print(payload.get("line", ""), flush=True)
                    elif event_type == "discovery.finished":
                        finished = payload
                        print(
                            "discovery finished: ok={}, discovered={}, skipped={}, rejected={}, cost=${}, transcript={}".format(
                                payload.get("ok"),
                                len(payload.get("discovered") or []),
                                len(payload.get("skipped_duplicates") or []),
                                sum(
                                    1
                                    for row in payload.get("screen_report") or []
                                    if row.get("decision") == "rejected"
                                ),
                                payload.get("cost_usd"),
                                payload.get("transcript_path"),
                            ),
                            flush=True,
                        )
                        break
                    elif event_type == "discovery.failed":
                        print(f"error: discovery failed: {payload.get('error', '')}", file=sys.stderr, flush=True)
                        return 1
            if finished is None:
                print("error: discovery stream ended before finish", file=sys.stderr)
                return 1
            return 0 if finished.get("ok") else 1

        if args.cmd == "review":
            data = client.request(
                "POST",
                f"/api/items/{urllib.parse.quote(args.item_id, safe='')}/review",
                body={"context": args.context, "actor": args.actor},
            )
            if args.as_json:
                _emit(data, as_json=True)
                return 0
            if not isinstance(data, dict) or not data.get("ok"):
                _emit(data, as_json=False)
                return 1
            print(
                f"review queued for {data.get('item_id') or args.item_id} "
                f"at {data.get('requested_at') or 'now'}",
                flush=True,
            )
            return 0

        if args.cmd == "budget":
            if args.b_cmd == "reseed":
                return _run_budget_reseed(client, args)
            if args.b_cmd == "set":
                return _run_budget_set(client, args)
            if args.b_cmd == "inherit":
                return _run_budget_inherit(client, args)
            if args.b_cmd == "spend":
                _emit(client.request("GET", "/api/spend"), as_json=args.as_json)
                return 0
            data = client.request("GET", "/api/budget")
            if args.as_json:
                _emit(data, as_json=True)
            else:
                _print_budgets(data)
            return 0

        if args.cmd == "spend":
            if args.sp_cmd == "backfill":
                data = client.request(
                    "POST",
                    "/api/spend/backfill",
                    body={"actor": args.actor, "since": args.since},
                )
            else:
                data = client.request("GET", "/api/spend")
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "roles":
            data = client.request("GET", "/api/roles")
            catalog = data.get("catalog") or {}
            if args.refresh or (not args.set and catalog.get("stale")):
                data = client.request(
                    "POST", "/api/roles/refresh", body={"actor": args.actor}
                )
            if args.set:
                document = json.loads(json.dumps(data.get("choices") or {}))
                for assignment in args.set:
                    _apply_role_set(document, assignment)
                data = client.request(
                    "PUT",
                    "/api/roles",
                    body={"actor": args.actor, "roles": document},
                )
            if args.as_json:
                _emit(data, as_json=True)
            else:
                _print_roles(data)
            return 0

        if args.cmd == "track":
            if args.trk_cmd == "show":
                data = client.request("GET", "/api/discovery/track")
                if args.as_json:
                    _emit(data, as_json=True)
                else:
                    _print_track(data)
                return 0
            policy: dict[str, Any] = {}
            for key, value in (
                ("enabled", args.enabled),
                ("min_interval_s", args.min_interval_s),
                ("per_tick", args.per_tick),
                ("per_day", args.per_day),
                ("max_in_flight", args.max_in_flight),
                ("min_age_s", args.min_age_s),
            ):
                if value is not None:
                    policy[key] = value
            if args.kinds is not None:
                if args.stage != "intake_new":
                    raise CLIError(
                        "--kinds applies to intake_new; intake_repin promotes only re-pin cards"
                    )
                policy["kinds"] = [
                    kind.strip() for kind in args.kinds.split(",") if kind.strip()
                ]
            if not policy:
                raise CLIError("nothing to set; pass --enabled/--no-enabled or a value flag")
            data = client.request(
                "PUT",
                "/api/discovery/track",
                body={"actor": args.actor, "stage": args.stage, "policy": policy},
            )
            if args.as_json:
                _emit(data, as_json=True)
            else:
                _print_track(data)
            return 0

        if args.cmd == "scheduler":
            if args.sch_cmd == "limits":
                data = client.request("GET", "/api/scheduler/limits")
                if args.reseed:
                    return _run_limits_reseed(client, args, data)
                if args.set:
                    document = _merge_limit_sets(data.get("file_limits") or {}, args.set)
                    data = client.request(
                        "PUT",
                        "/api/scheduler/limits",
                        body={"actor": "operator", "limits": document},
                    )
                _emit(data, as_json=args.as_json)
                return 0
            if args.sch_cmd == "pause":
                body = {"actor": args.actor or "cli", "source": "cli"}
            elif args.sch_cmd == "resume" and args.grant:
                # Mint a bounded grant for an agent to spend later; this call
                # deliberately leaves the scheduler paused.
                data = _mint_resume_grant(
                    instruction=args.instruction,
                    ttl_s=args.ttl_s,
                )
                _emit(data, as_json=args.as_json)
                return 0
            elif args.sch_cmd == "resume" and args.intent:
                # An agent consumes a token an operator relayed to it.
                body = {"intent": args.intent, "source": "cli"}
            else:
                # A resume consumes a token minted right here on the terminal;
                # the recorded actor is the human, never a flag an agent can set.
                body = {"intent": _mint_resume_intent(source="cli")}
            data = client.request(
                "POST",
                f"/api/scheduler/{args.sch_cmd}",
                body=body,
            )
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "queue":
            if args.q_cmd == "list":
                qs = urllib.parse.urlencode(
                    {
                        k: v
                        for k, v in (
                            ("track", args.track),
                            ("stage", args.stage),
                            ("status", args.status),
                        )
                        if v
                    }
                )
                path = f"/api/items?{qs}" if qs else "/api/items"
                data = client.request("GET", path)
            elif args.q_cmd == "add":
                data = client.request(
                    "POST",
                    "/api/items",
                    body={
                        "title": args.title,
                        "kind": args.kind,
                        "track": args.track,
                        "source": args.source,
                        "model_repo": args.model_repo,
                        "model_revision": args.model_revision,
                        "runtime_name": args.runtime,
                        "target_lane": args.lane,
                        "node_cost": args.nodes,
                        "priority_tier": args.priority,
                        "estimate_h": args.estimate_h,
                    },
                )
            elif args.q_cmd == "show":
                data = client.request("GET", f"/api/items/{urllib.parse.quote(args.item_id, safe='')}")
            elif args.q_cmd == "priority":
                data = client.request(
                    "PATCH",
                    f"/api/items/{urllib.parse.quote(args.item_id, safe='')}",
                    body={"priority_tier": args.tier},
                )
            elif args.q_cmd in {
                "retry",
                "park",
                "cancel",
                "retest",
                "promote",
                "advance",
                "stop-troubleshooting",
            }:
                data = client.request(
                    "POST",
                    f"/api/items/{urllib.parse.quote(args.item_id, safe='')}/{args.q_cmd}",
                    body={"reason": args.reason},
                )
            elif args.q_cmd == "reassess":
                body: dict[str, Any] = {"reason": args.reason}
                for key, value in (
                    ("track", args.track),
                    ("stage", args.stage),
                    ("status", args.status),
                    ("source", args.source),
                ):
                    if value:
                        body[key] = value
                data = client.request(
                    "POST",
                    f"/api/items/{urllib.parse.quote(args.item_id, safe='')}/reassess",
                    body=body,
                )
            elif args.q_cmd == "deps":
                if args.deps_cmd == "add":
                    data = client.request(
                        "POST",
                        "/api/dependencies",
                        body={"blocker_id": args.blocker_id, "blocked_id": args.blocked_id},
                    )
                else:
                    qs = urllib.parse.urlencode({"blocker_id": args.blocker_id, "blocked_id": args.blocked_id})
                    data = client.request("DELETE", f"/api/dependencies?{qs}")
            else:
                raise CLIError(f"unknown queue subcommand: {args.q_cmd}")
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "graph":
            _emit(client.request("GET", "/api/graph"), as_json=args.as_json)
            return 0

        if args.cmd == "repin":
            if args.r_cmd == "propose":
                data = client.request(
                    "POST",
                    "/api/repin/propose",
                    body={
                        "recipe_path": args.recipe,
                        "field": args.field,
                        "from": args.pin_from,
                        "to": args.pin_to,
                        "kind": args.kind,
                        "ref": list(args.ref),
                        "reason": args.reason,
                        "title": args.title,
                        "target_lane": args.lane,
                        "actor": args.actor,
                    },
                )
            else:
                data = client.request(
                    "POST",
                    "/api/repin/reconcile",
                    body={"apply": bool(args.apply), "actor": args.actor},
                )
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "gates":
            if args.g_cmd == "list":
                qs = urllib.parse.urlencode(
                    {k: v for k, v in (("status", args.status), ("gate_type", args.gate_type)) if v}
                )
                data = client.request("GET", f"/api/gates?{qs}" if qs else "/api/gates")
            elif args.g_cmd == "show":
                data = client.request("GET", f"/api/gates/{urllib.parse.quote(args.gate_id, safe='')}")
            elif args.g_cmd == "selfresolve":
                data = client.request(
                    "POST",
                    "/api/gates/selfresolve",
                    body={"dry_run": bool(args.dry_run), "actor": args.actor},
                )
            elif args.g_cmd == "reconcile":
                data = client.request(
                    "POST",
                    "/api/gates/reconcile",
                    body={"dry_run": bool(args.dry_run), "actor": args.actor},
                )
            else:
                body = {"actor": args.actor, "note": args.note}
                if getattr(args, "option", ""):
                    body["option"] = args.option
                data = client.request(
                    "POST",
                    f"/api/gates/{urllib.parse.quote(args.gate_id, safe='')}/{args.g_cmd}",
                    body=body,
                )
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "retire":
            if args.r_cmd == "list":
                data = client.request("GET", "/api/lanes/arms")
            elif args.r_cmd == "hold":
                data = client.request(
                    "POST",
                    "/api/retirement/hold",
                    body={
                        "target_kind": args.target_kind,
                        "target": args.target,
                        "hold": not args.release,
                        "actor": "cli",
                    },
                )
            else:
                data = client.request(
                    "POST",
                    "/api/retirement/select",
                    body={
                        "target_kind": args.target_kind,
                        "target": args.target,
                        "selected": not args.deselect,
                        "note": args.note,
                        "actor": "cli",
                    },
                )
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "autonomy":
            data = client.request("GET", "/api/gates/autonomy")
            if args.a_cmd == "set":
                view = data.get("overview") or {}
                row = next(
                    (item for item in view.get("rows") or [] if item.get("key") == args.key),
                    None,
                )
                if row is None:
                    raise CLIError(f"unknown autonomy key {args.key!r}; run `autofactory autonomy`")
                if not row.get("executable"):
                    raise CLIError(
                        f"{row['label']} is not executable automatically: {row.get('enables', '')}"
                    )
                body: dict[str, Any] = {
                    "auto_approve": args.state == "on",
                    "actor": "cli",
                }
                if row.get("kind") == "class":
                    body["decision_class"] = row.get("name")
                else:
                    body["gate_type"] = row.get("name")
                data = client.request("POST", "/api/gates/autonomy", body=body)
            view = data.get("overview") or {}
            if args.as_json:
                _emit(view, as_json=True)
            else:
                _print_autonomy(view)
            return 0

        if args.cmd == "fleet":
            if args.f_cmd == "status":
                data = client.request("GET", "/api/fleet")
            elif args.f_cmd == "probe":
                data = client.request("POST", "/api/fleet/probe", body={})
            elif args.f_cmd == "reserve":
                if not args.nodes and args.node_cost is None:
                    parser.error("fleet reserve needs node ids or --node-cost")
                body: dict[str, Any] = {
                    "node_ids": args.nodes,
                    "holder": args.holder,
                    "ttl_s": args.ttl,
                    "reason": args.reason,
                    "node_cost": args.node_cost,
                    "tp": args.tp,
                    "count": args.count,
                    "holder_item_id": args.for_item,
                }
                # Operator priority is minted here, not inferred by the API from
                # the loopback transport; a piped (agent) session gets an agent hold.
                headers: dict[str, str] = {}
                if _interactive_terminal():
                    body["origin"] = "operator"
                    headers["X-Autofactory-Operator"] = _mint_operator_token()
                data = client.request(
                    "POST", "/api/leases", body=body, headers=headers
                )
            elif args.f_cmd == "release":
                data = client.request(
                    "DELETE",
                    f"/api/leases/{urllib.parse.quote(args.lease_id, safe='')}",
                    body={"reason": args.reason},
                )
            elif args.f_cmd == "fence":
                fence_body: dict[str, Any] = {
                    "node_ids": args.nodes,
                    "reason": args.reason,
                }
                if args.recipe:
                    if args.workload_kind is not None:
                        raise CLIError(
                            "fleet fence: --recipe derives the workload record; "
                            "do not also pass --workload-kind"
                        )
                    fence_body["recipe"] = args.recipe
                    if args.cluster:
                        fence_body["cluster"] = args.cluster
                else:
                    if not args.workload.strip():
                        raise CLIError(
                            "fleet fence: pass --workload or --recipe"
                        )
                    fence_body["workload"] = args.workload
                if args.workload_kind is not None:
                    spec: dict[str, Any] = {
                        "kind": args.workload_kind,
                        "name": args.workload_name,
                        "stop": args.workload_stop,
                        "gone_check": args.workload_gone_check,
                        "start": args.workload_start,
                        "healthy_check": args.workload_healthy_check,
                    }
                    if args.workload_port is not None:
                        spec["port"] = args.workload_port
                    fence_body["workload_spec"] = spec
                fence_headers: dict[str, str] = {}
                if _interactive_terminal():
                    fence_body["origin"] = "operator"
                    fence_headers["X-Autofactory-Operator"] = _mint_operator_token()
                data = client.request(
                    "POST", "/api/fences", body=fence_body, headers=fence_headers
                )
            elif args.f_cmd == "fence-edit":
                edit_body: dict[str, Any] = {"reason": args.reason, "actor": "cli"}
                for field in ("name", "start_command", "stop_command", "gone_check",
                              "healthy_check"):
                    value = getattr(args, field)
                    if value is not None:
                        edit_body[field] = value
                if args.recipe is not None:
                    edit_body["recipe"] = args.recipe
                if args.cluster is not None:
                    edit_body["cluster"] = args.cluster
                if args.apply is not None:
                    edit_body["apply"] = args.apply
                data = client.request(
                    "PATCH",
                    f"/api/fences/{urllib.parse.quote(args.lease_id, safe='')}",
                    body=edit_body,
                )
            elif args.f_cmd == "unfence":
                body: dict[str, Any] = {"reason": args.reason, "force": args.force}
                if args.lease_id:
                    body["lease_id"] = args.lease_id
                if args.nodes:
                    body["node_ids"] = args.nodes
                data = client.request("DELETE", "/api/fences", body=body)
            elif args.f_cmd == "gap":
                if args.gap_cmd == "add":
                    gap_body: dict[str, Any] = {
                        "fence_lease_id": args.fence,
                        "start_at": _iso_ts(args.start),
                        "end_at": _iso_ts(args.end),
                        "reason": args.reason,
                        "creator": args.creator,
                    }
                    days = _weekday_numbers(args.days)
                    if days is not None:
                        gap_body["weekdays"] = days
                        gap_body["recur_start"] = args.recur_start or ""
                        gap_body["recur_end"] = args.recur_end or ""
                        gap_body["timezone"] = args.timezone or ""
                        if args.recur_until:
                            gap_body["recur_until"] = _iso_ts(args.recur_until)
                    data = client.request("POST", "/api/gaps", body=gap_body)
                elif args.gap_cmd == "list":
                    fleet = client.request("GET", "/api/fleet")
                    data = {
                        "gaps": fleet.get("gaps") or [],
                        "gap_audit_log": fleet.get("gap_audit_log") or [],
                    }
                else:
                    data = client.request(
                        "DELETE",
                        f"/api/gaps/{urllib.parse.quote(args.gap_id, safe='')}",
                        body={"reason": args.reason},
                    )
            else:
                raise CLIError(f"unknown fleet subcommand: {args.f_cmd}")
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "receipts":
            if args.r_cmd == "list":
                qs = urllib.parse.urlencode({"item_id": args.item_id}) if args.item_id else ""
                data = client.request("GET", f"/api/receipts?{qs}" if qs else "/api/receipts")
            elif args.r_cmd == "show":
                data = client.request("GET", f"/api/receipts/{urllib.parse.quote(args.receipt_id, safe='')}")
            else:
                return _runs_log(args, client)
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "runs":
            return _runs_log(args, client)

        if args.cmd == "events":
            if args.ev_cmd == "recent":
                qs = urllib.parse.urlencode(
                    {
                        key: value
                        for key, value in {
                            "limit": args.limit,
                            "entity_type": args.entity_type,
                            "entity_id": args.entity_id,
                            "event_type": args.event_type,
                            "search": args.search,
                        }.items()
                        if value not in (None, "")
                    }
                )
                data = client.request("GET", f"/api/events/recent?{qs}")
                if args.as_json:
                    _emit(data, as_json=True)
                else:
                    for event in data.get("events", []):
                        print(
                            f"{event.get('ts', '')} {event.get('event_type', '')} "
                            f"{event.get('entity_type', '')}:{event.get('entity_id', '')} "
                            f"{(json.dumps(event.get('payload') or {}))[:160]}",
                            flush=True,
                        )
                return 0
            if not args.yes and not args.dry_run:
                raise CLIError("events prune is destructive; pass --yes (or use --dry-run)")
            body = {
                "progress_days": args.progress_days,
                "dry_run": args.dry_run,
                "include_evidence": args.include_evidence,
                "keep_days": args.keep_days,
                "actor": "operator",
            }
            data = client.request("POST", "/api/events/prune", body=body)
            _emit(data, as_json=args.as_json)
            return 0

        if args.cmd == "pr":
            if args.pr_cmd == "reconcile":
                method = "POST" if args.apply else "GET"
                _emit(
                    client.request(method, "/api/prs/reconcile"),
                    as_json=args.as_json,
                )
            else:
                _emit(client.request("GET", "/api/prs"), as_json=args.as_json)
            return 0

        if args.cmd == "gc":
            if args.gc_cmd == "status":
                _emit(client.request("GET", "/api/gc/state"), as_json=args.as_json)
            else:
                _emit(
                    client.request(
                        "POST", "/api/gc/sweep", body={"dry_run": bool(args.dry_run)}
                    ),
                    as_json=args.as_json,
                )
            return 0

        if args.cmd == "export":
            if args.fmt == "md":
                out = client.request("GET", "/api/export?format=md", expect_text=True)
            else:
                out = json.dumps(client.request("GET", "/api/export?format=json"), indent=2, sort_keys=True) + "\n"
            if args.output:
                Path(args.output).write_text(out, encoding="utf-8")
            else:
                sys.stdout.write(out)
            return 0

    except CLIError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

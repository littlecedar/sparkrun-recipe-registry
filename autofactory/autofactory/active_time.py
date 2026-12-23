"""Durable active-time accounting: factory downtime and blocks never age work.

Every timed decision (wait deadlines, lease/reservation TTLs, open stage runs,
watch/resolver ages) reads accrued *active* seconds from ``active_clocks``
instead of ``now - started_at``.  A clock row accrues only while its eligibility
predicate says the factory can make progress on it; offline gaps rebase every
row at process start, and pause freeze/rebases at the pause and resume instants.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

META_SCOPE = "meta"
PROCESS_KEY = "process"
ONLINE_SINCE_KEY = "online_since"
FLOOR_KEY = "new_clock_floor"


def parse_epoch(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(float(ts), timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def current_process() -> str:
    from .db import process_signature

    return process_signature()


@dataclass(frozen=True)
class ClockState:
    """One clock's accrued active time and current eligibility."""

    accrued_s: float
    budget_s: float | None
    running: bool
    reason: str


class ActiveClock:
    """SQLite-backed active-time ledger shared by waits, leases, runs and watches."""

    def __init__(self, db: Any, *, process: str | None = None) -> None:
        self._db = db
        self._fixed_process = process

    def _process(self) -> str:
        return self._fixed_process if self._fixed_process is not None else current_process()

    def _meta(self, key: str) -> str:
        row = self._db._conn().execute(
            "SELECT value FROM active_meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else ""

    def _set_meta(self, conn: Any, key: str, value: str, now: float) -> None:
        conn.execute(
            """
            INSERT INTO active_meta (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, _iso(now)),
        )

    def _meta_epoch(self, key: str) -> float:
        raw = self._meta(key)
        try:
            return float(raw) if raw else 0.0
        except ValueError:
            return 0.0

    def online_since(self) -> float:
        return self._meta_epoch(ONLINE_SINCE_KEY)

    def new_clock_floor(self) -> float:
        return self._meta_epoch(FLOOR_KEY)

    def mark_process_start(self, now: float, *, reason: str = "process_offline") -> None:
        """Cut every clock at process start: the downtime gap accrues zero."""
        ts = float(now)
        proc = self._process()
        with self._db.transaction() as conn:
            self._set_meta(conn, ONLINE_SINCE_KEY, str(ts), ts)
            self._set_meta(conn, FLOOR_KEY, str(ts), ts)
            self._set_meta(conn, PROCESS_KEY, proc, ts)
            conn.execute(
                """
                UPDATE active_clocks
                SET last_obs = ?, running = 0, proc = ?, reason = ?, updated_at = ?
                WHERE scope != ?
                """,
                (ts, proc, reason, _iso(ts), META_SCOPE),
            )

    def _row(self, scope: str, key: str) -> Any:
        return self._db._conn().execute(
            "SELECT * FROM active_clocks WHERE scope = ? AND clock_key = ?",
            (scope, key),
        ).fetchone()

    def observe(
        self,
        scope: str,
        key: str,
        *,
        now: float,
        eligible: bool,
        started: float | None = None,
        budget_s: float | None = None,
        reason: str = "",
    ) -> ClockState:
        """Accrue the interval since the last observation, then set eligibility."""
        ts = float(now)
        proc = self._process()
        row = self._row(scope, key)
        if row is None:
            online = self.online_since()
            floor = self.new_clock_floor()
            baseline = ts
            # Only a start proven to be after an online cut may accrue before
            # this first observation. With no process-start metadata, the
            # baseline is now, so a legacy row cannot charge downtime.
            if started is not None and online > 0.0:
                start = min(float(started), ts)
                if start >= max(online, floor):
                    baseline = start
            accrued = max(0.0, ts - baseline) if eligible else 0.0
            stored_budget = budget_s
        else:
            last_obs = float(row["last_obs"])
            accrued = float(row["accrued_s"])
            if ts >= last_obs:
                gap = ts - last_obs
                row_proc = str(row["proc"] or "")
                same_process = not row_proc or row_proc == proc
                if bool(row["running"]) and same_process:
                    accrued += gap
            stored_budget = (
                budget_s
                if budget_s is not None
                else (
                    None if row["budget_s"] is None else float(row["budget_s"])
                )
            )
        updated = _iso(ts)
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO active_clocks (
                  scope, clock_key, budget_s, accrued_s, last_obs,
                  running, reason, proc, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, clock_key) DO UPDATE SET
                  budget_s = excluded.budget_s,
                  accrued_s = excluded.accrued_s,
                  last_obs = excluded.last_obs,
                  running = excluded.running,
                  reason = excluded.reason,
                  proc = excluded.proc,
                  updated_at = excluded.updated_at
                """,
                (
                    scope,
                    key,
                    stored_budget,
                    accrued,
                    ts,
                    1 if eligible else 0,
                    reason,
                    proc,
                    updated,
                ),
            )
        return ClockState(
            accrued_s=accrued,
            budget_s=stored_budget,
            running=bool(eligible),
            reason=reason,
        )

    def seed_ttl(
        self,
        scope: str,
        key: str,
        *,
        now: float,
        budget_s: float,
        eligible: bool = True,
        reason: str = "",
    ) -> ClockState:
        """Start or reset a TTL clock (lease acquire, reservation create, renew)."""
        ts = float(now)
        budget = max(0.0, float(budget_s))
        proc = self._process()
        updated = _iso(ts)
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO active_clocks (
                  scope, clock_key, budget_s, accrued_s, last_obs,
                  running, reason, proc, updated_at
                ) VALUES (?, ?, ?, 0.0, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, clock_key) DO UPDATE SET
                  budget_s = excluded.budget_s,
                  accrued_s = 0.0,
                  last_obs = excluded.last_obs,
                  running = excluded.running,
                  reason = excluded.reason,
                  proc = excluded.proc,
                  updated_at = excluded.updated_at
                """,
                (
                    scope,
                    key,
                    budget,
                    ts,
                    1 if eligible else 0,
                    reason,
                    proc,
                    updated,
                ),
            )
        return ClockState(
            accrued_s=0.0,
            budget_s=budget,
            running=bool(eligible),
            reason=reason,
        )

    def freeze_all(self, now: float, *, reason: str = "factory_blocked") -> None:
        """Freeze every existing clock at this instant without crediting the gap."""
        ts = float(now)
        proc = self._process()
        rows = self._db._conn().execute(
            "SELECT * FROM active_clocks WHERE scope != ?", (META_SCOPE,)
        ).fetchall()
        with self._db.transaction() as conn:
            self._set_meta(conn, FLOOR_KEY, str(ts), ts)
            for row in rows:
                last_obs = float(row["last_obs"])
                accrued = float(row["accrued_s"])
                if ts >= last_obs:
                    row_proc = str(row["proc"] or "")
                    if bool(row["running"]) and (not row_proc or row_proc == proc):
                        accrued += ts - last_obs
                conn.execute(
                    """
                    UPDATE active_clocks
                    SET accrued_s = ?, last_obs = ?, running = 0, reason = ?,
                        proc = ?, updated_at = ?
                    WHERE scope = ? AND clock_key = ?
                    """,
                    (
                        accrued,
                        ts,
                        reason,
                        proc,
                        _iso(ts),
                        row["scope"],
                        row["clock_key"],
                    ),
                )

    def projected(self, scope: str, key: str, *, now: float) -> ClockState | None:
        """Read a clock's active seconds at ``now`` without changing eligibility."""
        row = self._row(scope, key)
        if row is None:
            return None
        accrued = float(row["accrued_s"])
        last_obs = float(row["last_obs"])
        proc = self._process()
        row_proc = str(row["proc"] or "")
        running = bool(row["running"])
        if running and float(now) >= last_obs and (not row_proc or row_proc == proc):
            accrued += float(now) - last_obs
        return ClockState(
            accrued_s=accrued,
            budget_s=None if row["budget_s"] is None else float(row["budget_s"]),
            running=running,
            reason=str(row["reason"] or ""),
        )

    def active_age(
        self,
        scope: str,
        key: str,
        *,
        now: float,
        started: float | None,
        eligible: bool,
        reason: str = "",
    ) -> float:
        """Advance and return active seconds for a wall-clock-start identity."""
        if started is None:
            return 0.0
        return self.observe(
            scope,
            key,
            now=now,
            eligible=eligible,
            started=started,
            reason=reason,
        ).accrued_s


def sync_open_runs(
    db: Any,
    *,
    now: float,
    eligible: bool,
    reason: str = "",
    process: str | None = None,
) -> None:
    """Advance every open stage run's active clock to ``now``."""
    clock = ActiveClock(db, process=process)
    for run in db.list_stage_runs():
        if getattr(run, "finished_at", "") or str(getattr(run, "status", "")) == "interrupted":
            continue
        started = parse_epoch(getattr(run, "started_at", ""))
        clock.observe(
            "run",
            str(run.id),
            now=now,
            eligible=eligible,
            started=started,
            reason=reason,
        )


def open_run_seconds(db: Any, run: Any, *, now: float, process: str | None = None) -> float | None:
    """Projected active seconds for an open run, or ``None`` with no clock row."""
    clock = ActiveClock(db, process=process)
    state = clock.projected("run", str(run.id), now=now)
    return None if state is None else state.accrued_s




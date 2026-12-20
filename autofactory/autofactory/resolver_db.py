#!/usr/bin/env python3
"""Read-only query tool for the resolver's SQLite snapshot.

Staged into a resolver workspace as ``.resolver/bin/resolver-db``.  It only
opens a ``.resolver/db-snapshot.db`` copy, as immutable read-only, and runs one
bounded SELECT/EXPLAIN statement at a time.  The live factory database is not
an accepted path, and writes, PRAGMA mutations, ATTACH and multi-statement SQL
are refused in code.

Run ``resolver-db --help`` for the subcommands.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Iterator, Sequence
from urllib.parse import quote

DEFAULT_DB_NAME = "db-snapshot.db"
DEFAULT_DB_PARENT = ".resolver"
MAX_ROWS = 500
DEFAULT_QUERY_LIMIT = 100
DEFAULT_EVENTS_LIMIT = 50
DEFAULT_RUNS_LIMIT = 50
RELATED_LIMIT = 20
MAX_OUTPUT_BYTES = 65536
MAX_STRING_CHARS = 1000
MAX_QUERY_CHARS = 10000
MAX_VM_STEPS = 5_000_000
PROGRESS_INTERVAL = 10_000

ITEM_JSON_COLUMNS = {
    "spec_json": "spec",
    "fit_json": "fit",
    "inclusion_json": "inclusion",
}
GATE_JSON_COLUMNS = {"details_json": "details"}
EVENT_JSON_COLUMNS = {"payload_json": "payload"}
RUN_JSON_COLUMNS = {"output_json": "output"}

_READ_ONLY_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _READ_ONLY_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)

# Functions that could reach outside the snapshot if an extension provided them.
_DENIED_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}
)

_LEADING_WORD = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)")


class ToolError(Exception):
    """A refused path, statement or usage error (exit status 2)."""


def _authorizer(action: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
    if action == sqlite3.SQLITE_FUNCTION:
        name = str(arg2 or "").lower()
        if name in _DENIED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
    if action in _READ_ONLY_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def resolve_snapshot_path(raw: str | None) -> Path:
    """Only a ``.resolver/db-snapshot.db`` regular file is accepted."""
    if raw:
        candidate = Path(raw).expanduser()
    else:
        script_db = Path(__file__).resolve().parent.parent / DEFAULT_DB_NAME
        if script_db.parent.name == DEFAULT_DB_PARENT and script_db.is_file():
            candidate = script_db
        else:
            candidate = Path.cwd() / DEFAULT_DB_PARENT / DEFAULT_DB_NAME
    resolved = Path(os.path.realpath(candidate))
    if resolved.name != DEFAULT_DB_NAME or resolved.parent.name != DEFAULT_DB_PARENT:
        raise ToolError(
            f"refused database path {raw or str(candidate)!r}: resolver-db only opens "
            f"a {DEFAULT_DB_PARENT}/{DEFAULT_DB_NAME} snapshot, never the live factory database"
        )
    if not resolved.is_file():
        raise ToolError(f"snapshot not found: {resolved}")
    return resolved


def open_snapshot(path: Path) -> sqlite3.Connection:
    """Open the snapshot immutable read-only with query_only and a read authorizer."""
    uri = f"file:{quote(str(path), safe='/')}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=1.0)
    conn.execute("PRAGMA query_only=ON")
    conn.set_authorizer(_authorizer)
    steps = {"ops": 0}

    def _progress() -> int:
        steps["ops"] += PROGRESS_INTERVAL
        return 1 if steps["ops"] > MAX_VM_STEPS else 0

    conn.set_progress_handler(_progress, PROGRESS_INTERVAL)
    return conn


@contextmanager
def _internal_pragmas(conn: sqlite3.Connection) -> Iterator[None]:
    """Fixed schema PRAGMAs only; user SQL always runs behind the authorizer."""
    conn.set_authorizer(None)
    try:
        yield
    finally:
        conn.set_authorizer(_authorizer)


def _strip_and_validate_sql(sql: str) -> str:
    """Return the one cleaned statement, refusing anything but SELECT/EXPLAIN."""
    if not isinstance(sql, str) or not sql.strip():
        raise ToolError("empty query")
    if len(sql) > MAX_QUERY_CHARS:
        raise ToolError(f"query is {len(sql)} chars; the ceiling is {MAX_QUERY_CHARS}")
    if "\x00" in sql:
        raise ToolError("refused: NUL byte in query")

    cleaned = list(sql)
    n = len(sql)
    i = 0
    semicolons: list[int] = []
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            fence = ch
            i += 1
            closed = False
            while i < n:
                if sql[i] == fence:
                    if i + 1 < n and sql[i + 1] == fence:
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ToolError("refused: unterminated quoted literal")
        elif ch == "[":
            end = sql.find("]", i + 1)
            if end < 0:
                raise ToolError("refused: unterminated quoted identifier")
            i = end + 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            end = n if end < 0 else end
            for k in range(i, end):
                cleaned[k] = " "
            i = end
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end < 0:
                raise ToolError("refused: unterminated block comment")
            end += 2
            for k in range(i, end):
                cleaned[k] = " "
            i = end
        elif ch == ";":
            semicolons.append(i)
            i += 1
        else:
            i += 1

    if semicolons:
        first = semicolons[0]
        trailing = "".join(cleaned[first + 1 :]).strip()
        if trailing:
            raise ToolError("refused: multiple SQL statements are not allowed")
        statement = "".join(cleaned[:first]).strip()
    else:
        statement = "".join(cleaned).strip()
    if not statement:
        raise ToolError("empty query")

    match = _LEADING_WORD.match(statement)
    head = match.group(1).upper() if match else ""
    if head not in {"SELECT", "WITH", "VALUES", "EXPLAIN"}:
        raise ToolError("refused: only a single read-only SELECT or EXPLAIN statement is allowed")
    if head == "EXPLAIN":
        rest = statement[match.end() :]
        word, rest = _next_word(rest)
        if word == "QUERY":
            word, rest = _next_word(rest)
            if word != "PLAN":
                raise ToolError("refused: only EXPLAIN [QUERY PLAN] SELECT is allowed")
            word, _rest = _next_word(rest)
        if word not in {"SELECT", "WITH", "VALUES"}:
            raise ToolError("refused: only EXPLAIN [QUERY PLAN] SELECT is allowed")
    return statement


def _next_word(text: str) -> tuple[str, str]:
    match = _LEADING_WORD.match(text.lstrip())
    if not match:
        return "", ""
    return match.group(1).upper(), text.lstrip()[match.end() :]


def _parse_limit(raw: Any, default: int, *, ceiling: int = MAX_ROWS) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ToolError(f"limit must be an integer, got {raw!r}") from None
    if value < 1 or value > ceiling:
        raise ToolError(f"limit must be between 1 and {ceiling}, got {value}")
    return value


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _shrink_value(value: Any, *, string_cap: int = MAX_STRING_CHARS, depth: int = 0) -> Any:
    if isinstance(value, str):
        if len(value) > string_cap:
            return value[:string_cap] + f"…[+{len(value) - string_cap} chars]"
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<blob {len(bytes(value))} bytes>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        if depth >= 5:
            return f"<object {len(value)} keys>"
        items = list(value.items())
        out = {
            str(key): _shrink_value(item, string_cap=string_cap, depth=depth + 1)
            for key, item in items[:500]
        }
        if len(items) > 500:
            out["…"] = f"…[+{len(items) - 500} keys]"
        return out
    if isinstance(value, (list, tuple)):
        if depth >= 5:
            return f"<array {len(value)} items>"
        items = list(value)
        out = [_shrink_value(item, string_cap=string_cap, depth=depth + 1) for item in items[:500]]
        if len(items) > 500:
            out.append(f"…[+{len(items) - 500} items]")
        return out
    return str(value)


def bounded_json(payload: dict[str, Any], *, max_bytes: int = MAX_OUTPUT_BYTES) -> str:
    """Serialize within the byte cap, shrinking long values until it fits."""
    for string_cap in (MAX_STRING_CHARS, 400, 150, 50, 16):
        shrunk = {
            key: _shrink_value(value, string_cap=string_cap)
            for key, value in payload.items()
        }
        text = _dumps(shrunk)
        if len((text + "\n").encode("utf-8")) <= max_bytes:
            return text + "\n"
    fallback = {
        "db": payload.get("db", ""),
        "truncated": True,
        "error": "output exceeded the byte cap; narrow the query or lower --limit",
    }
    return _dumps(fallback) + "\n"


def _fit_rows(
    base: dict[str, Any],
    key: str,
    rows: list[Any],
    *,
    truncated: bool = False,
    max_bytes: int = MAX_OUTPUT_BYTES,
) -> dict[str, Any]:
    """Keep whole rows that fit the byte cap; drop the rest and mark truncation."""
    base = dict(base)
    base.pop(key, None)
    empty_payload = {**base, key: [], "truncated": True}
    budget = max_bytes - len((_dumps(empty_payload) + "\n").encode("utf-8")) - 16
    kept: list[Any] = []
    used = 0
    cut = bool(truncated)
    for row in rows:
        shrunk = _shrink_value(row, string_cap=MAX_STRING_CHARS)
        row_text = _dumps(shrunk)
        addition = len(row_text.encode("utf-8")) + (1 if kept else 0)
        if used + addition > budget:
            # One oversized row is shrunk harder before it is dropped.
            for cap in (200, 64, 16):
                trial = _shrink_value(row, string_cap=cap)
                trial_text = _dumps(trial)
                trial_add = len(trial_text.encode("utf-8")) + (1 if kept else 0)
                if used + trial_add <= budget:
                    shrunk, row_text, addition = trial, trial_text, trial_add
                    break
            else:
                cut = True
                break
        kept.append(shrunk)
        used += addition
    payload = {**base, key: kept, "truncated": cut}
    text = _dumps(payload)
    while kept and len((text + "\n").encode("utf-8")) > max_bytes:
        kept.pop()
        payload[key] = kept
        payload["truncated"] = True
        text = _dumps(payload)
    return payload


def _fetch_named(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, tuple(params))
    columns = [item[0] for item in (cursor.description or [])]
    return [dict(zip(columns, row)) for row in cursor]


def _fetch_one(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()
) -> dict[str, Any] | None:
    rows = _fetch_named(conn, sql, params)
    return rows[0] if rows else None


def _decode_row(row: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column, value in row.items():
        if column in mapping:
            decoded: Any = value
            if isinstance(value, str) and value:
                try:
                    decoded = json.loads(value)
                except (TypeError, ValueError):
                    decoded = value
            out[mapping[column]] = decoded
        else:
            out[column] = value
    return out


def _display_path(path: Path) -> str:
    try:
        return path.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return str(path)


def _master_objects(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return _fetch_named(
        conn,
        "SELECT name, type, sql FROM sqlite_master "
        "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name",
    )


def _pragma_rows(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
    with _internal_pragmas(conn):
        return conn.execute(sql).fetchall()


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def cmd_tables(conn: sqlite3.Connection, db_label: str) -> dict[str, Any]:
    objects = _master_objects(conn)
    tables = []
    for row in objects:
        columns = len(_pragma_rows(conn, f"PRAGMA table_xinfo({_quote_ident(row['name'])})"))
        tables.append({"name": row["name"], "type": row["type"], "columns": columns})
    schema_version = None
    if any(row["name"] == "schema_migrations" for row in objects):
        got = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        schema_version = int(got[0]) if got and got[0] is not None else 0
    return {"db": db_label, "schema_version": schema_version, "tables": tables}


def cmd_describe(conn: sqlite3.Connection, db_label: str, table: str) -> dict[str, Any]:
    objects = {row["name"]: row for row in _master_objects(conn)}
    row = objects.get(table)
    if row is None:
        raise ToolError(f"no table or view named {table!r}")
    quoted = _quote_ident(table)
    columns = [
        {
            "cid": info[0],
            "name": info[1],
            "type": info[2],
            "notnull": bool(info[3]),
            "default": info[4],
            "pk": info[5],
            "hidden": info[6] if len(info) > 6 else 0,
        }
        for info in _pragma_rows(conn, f"PRAGMA table_xinfo({quoted})")
    ]
    foreign_keys = [
        {
            "id": info[0],
            "seq": info[1],
            "table": info[2],
            "from": info[3],
            "to": info[4],
            "on_update": info[5],
            "on_delete": info[6],
            "match": info[7],
        }
        for info in _pragma_rows(conn, f"PRAGMA foreign_key_list({quoted})")
    ]
    indexes = []
    for info in _pragma_rows(conn, f"PRAGMA index_list({quoted})"):
        index_name = str(info[1])
        index_columns = [
            {"seqno": col[0], "cid": col[1], "name": col[2]}
            for col in _pragma_rows(conn, f"PRAGMA index_info({_quote_ident(index_name)})")
        ]
        indexes.append(
            {
                "name": index_name,
                "unique": bool(info[2]),
                "origin": info[3],
                "partial": bool(info[4]),
                "columns": index_columns,
            }
        )
    triggers = _fetch_named(
        conn,
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ? "
        "ORDER BY name",
        (table,),
    )
    return {
        "db": db_label,
        "name": table,
        "type": row["type"],
        "sql": row["sql"],
        "columns": columns,
        "foreign_keys": foreign_keys,
        "indexes": indexes,
        "triggers": triggers,
    }


def cmd_item(conn: sqlite3.Connection, db_label: str, item_id: str) -> dict[str, Any]:
    row = _fetch_one(conn, "SELECT * FROM items WHERE id = ?", (item_id,))
    if row is None:
        raise ToolError(f"no item with id {item_id!r}")
    gates = _fetch_named(
        conn,
        "SELECT * FROM gates WHERE item_id = ? ORDER BY requested_at DESC, id DESC LIMIT ?",
        (item_id, RELATED_LIMIT + 1),
    )
    gates_truncated = len(gates) > RELATED_LIMIT
    gates = gates[:RELATED_LIMIT]
    runs = _fetch_named(
        conn,
        "SELECT * FROM stage_runs WHERE item_id = ? ORDER BY started_at DESC, id DESC LIMIT ?",
        (item_id, RELATED_LIMIT + 1),
    )
    runs_truncated = len(runs) > RELATED_LIMIT
    runs = runs[:RELATED_LIMIT]
    return {
        "db": db_label,
        "item": _decode_row(row, ITEM_JSON_COLUMNS),
        "gates": [_decode_row(gate, GATE_JSON_COLUMNS) for gate in gates],
        "stage_runs": [_decode_row(run, RUN_JSON_COLUMNS) for run in runs],
        "gates_truncated": gates_truncated,
        "stage_runs_truncated": runs_truncated,
    }


def cmd_gate(conn: sqlite3.Connection, db_label: str, gate_id: str) -> dict[str, Any]:
    row = _fetch_one(conn, "SELECT * FROM gates WHERE id = ?", (gate_id,))
    if row is None:
        raise ToolError(f"no gate with id {gate_id!r}")
    gate = _decode_row(row, GATE_JSON_COLUMNS)
    item = _fetch_one(
        conn,
        "SELECT id, kind, title, track, stage, status, model_repo, recipe_path, updated_at "
        "FROM items WHERE id = ?",
        (str(gate.get("item_id") or ""),),
    )
    return {"db": db_label, "gate": gate, "item": item}


def cmd_events(
    conn: sqlite3.Connection,
    db_label: str,
    *,
    entity_id: str | None,
    entity_type: str | None,
    event_type: str | None,
    limit: int,
    oldest: bool,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if entity_id:
        clauses.append("entity_id = ?")
        params.append(entity_id)
    if entity_type:
        clauses.append("entity_type = ?")
        params.append(entity_type)
    if event_type:
        clauses.append("event_type = ?")
        params.append(event_type)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    order = "ASC" if oldest else "DESC"
    rows = _fetch_named(
        conn,
        f"SELECT * FROM events{where} ORDER BY id {order} LIMIT ?",
        (*params, limit + 1),
    )
    truncated = len(rows) > limit
    rows = [_decode_row(row, EVENT_JSON_COLUMNS) for row in rows[:limit]]
    return {
        "db": db_label,
        "events": rows,
        "truncated": truncated,
    }


def cmd_runs(
    conn: sqlite3.Connection, db_label: str, item_id: str, *, limit: int
) -> dict[str, Any]:
    rows = _fetch_named(
        conn,
        "SELECT * FROM stage_runs WHERE item_id = ? "
        "ORDER BY started_at DESC, id DESC LIMIT ?",
        (item_id, limit + 1),
    )
    truncated = len(rows) > limit
    rows = [_decode_row(row, RUN_JSON_COLUMNS) for row in rows[:limit]]
    return {"db": db_label, "item_id": item_id, "runs": rows, "truncated": truncated}


def cmd_case(conn: sqlite3.Connection, db_label: str, ident: str) -> dict[str, Any]:
    row = _fetch_one(
        conn,
        "SELECT * FROM items WHERE id = ? AND "
        "CASE WHEN json_valid(spec_json) THEN json_extract(spec_json, '$.resolver_case') END "
        "IS NOT NULL",
        (ident,),
    )
    if row is None:
        row = _fetch_one(
            conn,
            "SELECT * FROM items WHERE "
            "CASE WHEN json_valid(spec_json) "
            "THEN json_extract(spec_json, '$.resolver_case.key') END = ? "
            "ORDER BY updated_at DESC, id DESC LIMIT 1",
            (ident,),
        )
    if row is None:
        raise ToolError(f"no resolver case with item id or anomaly key {ident!r}")
    item = _decode_row(row, ITEM_JSON_COLUMNS)
    spec = item.get("spec")
    case: Any = {}
    if isinstance(spec, dict):
        case = spec.get("resolver_case") if isinstance(spec.get("resolver_case"), dict) else {}
        item["spec"] = {key: value for key, value in spec.items() if key != "resolver_case"}
    affected_ids = [str(value) for value in (case.get("affected") or [])]
    affected: list[dict[str, Any]] = []
    for affected_id in affected_ids:
        summary = _fetch_one(
            conn,
            "SELECT id, kind, title, track, stage, status, model_repo, recipe_path, "
            "last_error_sig, retry_count, updated_at FROM items WHERE id = ?",
            (affected_id,),
        )
        affected.append(summary if summary is not None else {"id": affected_id, "missing": True})
    return {"db": db_label, "item": item, "case": case, "affected": affected}


def cmd_query(
    conn: sqlite3.Connection,
    db_label: str,
    sql: str,
    *,
    limit: int,
    params: Sequence[str] = (),
) -> dict[str, Any]:
    statement = _strip_and_validate_sql(sql)
    try:
        cursor = conn.execute(statement, tuple(params))
    except sqlite3.Error as exc:
        raise _query_error(exc) from exc
    if cursor.description is None:
        raise ToolError("refused: only a single read-only SELECT or EXPLAIN statement is allowed")
    columns = [item[0] for item in cursor.description]
    rows: list[dict[str, Any]] = []
    truncated = False
    try:
        for raw_row in cursor:
            if len(rows) >= limit:
                truncated = True
                break
            values = [_shrink_value(value) for value in raw_row]
            rows.append(dict(zip(columns, values)))
    except sqlite3.Error as exc:
        raise _query_error(exc) from exc
    finally:
        cursor.close()
    return {
        "db": db_label,
        "columns": columns,
        "rows": rows,
        "truncated": truncated,
    }


def _query_error(exc: sqlite3.Error) -> ToolError:
    message = str(exc)
    if "not authorized" in message:
        return ToolError("refused: only a single read-only SELECT or EXPLAIN statement is allowed")
    if "interrupted" in message:
        return ToolError(f"query exceeded the execution budget ({MAX_VM_STEPS} VM steps)")
    return ToolError(f"query failed: {message}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="resolver-db",
        description=(
            "Read-only query tool for the resolver's .resolver/db-snapshot.db. "
            "Opens the snapshot immutable read-only, runs one SELECT/EXPLAIN statement, "
            "and bounds rows and output bytes."
        ),
        epilog=(
            "Examples:\n"
            "  resolver-db tables\n"
            "  resolver-db describe events\n"
            "  resolver-db item item-0123456789ab\n"
            "  resolver-db gate gate-0123456789ab\n"
            "  resolver-db events item-0123456789ab --limit 20\n"
            "  resolver-db runs item-0123456789ab\n"
            "  resolver-db case item-resolver-0123456789ab\n"
            '  resolver-db query "SELECT id, stage, status FROM items WHERE status = ?" '
            "--param running\n"
            "Every command prints bounded JSON. Writes, ATTACH, PRAGMA mutations and "
            "multiple statements are refused."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--db",
        default=None,
        help="snapshot path (must be .resolver/db-snapshot.db; default: beside this tool)",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    tables = sub.add_parser("tables", aliases=["schema"], help="list tables and views")
    tables.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    describe = sub.add_parser("describe", help="describe one table or view")
    describe.add_argument("table")
    describe.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    item = sub.add_parser("item", help="item row with its gates and recent stage runs")
    item.add_argument("item_id")
    item.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    gate = sub.add_parser("gate", help="gate row with its item summary")
    gate.add_argument("gate_id")
    gate.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    events = sub.add_parser("events", help="recent events, filterable by entity and type")
    events.add_argument("entity_id", nargs="?")
    events.add_argument("--entity-type", default="")
    events.add_argument("--type", dest="event_type", default="")
    events.add_argument("--limit", default=str(DEFAULT_EVENTS_LIMIT))
    events.add_argument("--oldest", action="store_true", help="oldest first instead of newest first")
    events.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    runs = sub.add_parser("runs", help="stage runs for one item")
    runs.add_argument("item_id")
    runs.add_argument("--limit", default=str(DEFAULT_RUNS_LIMIT))
    runs.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    case = sub.add_parser("case", help="resolver case by item id or anomaly key")
    case.add_argument("ident")
    case.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    query = sub.add_parser("query", help="one read-only SELECT or EXPLAIN statement")
    query.add_argument("sql")
    query.add_argument("--limit", default=str(DEFAULT_QUERY_LIMIT))
    query.add_argument(
        "--param",
        action="append",
        default=[],
        help="bind a positional parameter (repeat in order)",
    )
    query.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_label = ""
    try:
        path = resolve_snapshot_path(getattr(args, "db", None))
        db_label = _display_path(path)
        conn = open_snapshot(path)
        try:
            if args.command in ("tables", "schema"):
                payload = cmd_tables(conn, db_label)
            elif args.command == "describe":
                payload = cmd_describe(conn, db_label, args.table)
            elif args.command == "item":
                payload = cmd_item(conn, db_label, args.item_id)
            elif args.command == "gate":
                payload = cmd_gate(conn, db_label, args.gate_id)
            elif args.command == "events":
                payload = cmd_events(
                    conn,
                    db_label,
                    entity_id=args.entity_id,
                    entity_type=args.entity_type or None,
                    event_type=args.event_type or None,
                    limit=_parse_limit(args.limit, DEFAULT_EVENTS_LIMIT),
                    oldest=bool(args.oldest),
                )
                payload = _fit_rows(
                    payload,
                    "events",
                    payload["events"],
                    truncated=bool(payload.get("truncated")),
                )
            elif args.command == "runs":
                payload = cmd_runs(
                    conn,
                    db_label,
                    args.item_id,
                    limit=_parse_limit(args.limit, DEFAULT_RUNS_LIMIT),
                )
                payload = _fit_rows(
                    payload,
                    "runs",
                    payload["runs"],
                    truncated=bool(payload.get("truncated")),
                )
            elif args.command == "case":
                payload = cmd_case(conn, db_label, args.ident)
            elif args.command == "query":
                limit = _parse_limit(args.limit, DEFAULT_QUERY_LIMIT)
                payload = cmd_query(
                    conn, db_label, args.sql, limit=limit, params=args.param
                )
                payload = _fit_rows(
                    payload,
                    "rows",
                    payload["rows"],
                    truncated=bool(payload.get("truncated")),
                )
            else:
                raise ToolError(f"unknown command {args.command!r}")
        finally:
            conn.close()
        sys.stdout.write(bounded_json(payload))
        return 0
    except ToolError as exc:
        print(f"resolver-db: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"resolver-db: query failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

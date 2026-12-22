"""PostgreSQL 18 board-scoped Kanban backend adapter (ADR-324 P2).

Opt-in via ``HERMES_KANBAN_DATABASE_URL`` (or ``HERMES_KANBAN_DATABASE_URL_FILE``).
When unset (or when ``HERMES_KANBAN_BACKEND=sqlite``), 100% of existing SQLite
paths run unchanged.

Design:
- Maps each Hermes board slug to ``board = '<slug>'`` inside the shared
  ``hermes_kanban`` schema on Cloud SQL PostgreSQL 18.
- Preserves sqlite3-style API surface (``execute``, ``executescript``, ``row_factory``,
  ``in_transaction``, ``PgRow``, ``PgCursor``, ``lastrowid``, ``rowcount``) so
  ``kanban_db.py`` and sibling modules run without duplicating business logic.
- Compatible with DML-only role ``hermes_kanban_app`` (no runtime DDL when tables
  already exist, no ``CREATE TEMP VIEW``).
- Uses ``psycopg`` / ``psycopg2`` when available (unless
  ``HERMES_KANBAN_PG_DRIVER=wire``), and automatically falls back to the stdlib
  PostgreSQL v3 wire client (``hermes_cli.kanban_pg_wire``) so Hermes' Python
  3.14.9 runtime works with zero new dependencies.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Optional, Sequence

from hermes_cli.kanban_pg_wire import (
    PgConnectParams,
    PgDatabaseError,
    PgIntegrityError,
    PgOperationalError,
    WireConnection,
    map_pg_error,
    parse_pg_dsn,
)

DEFAULT_PG_SCHEMA = "hermes_kanban"
_SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Canonical non-`board` column lists aligned with SCHEMA_SQL, CONTINUITY_SCHEMA_SQL,
# OBSERVATION_SCHEMA_STATEMENTS, and docs/operations/adr324-p2-kanban-pg18-schema.sql.
PG_BOARD_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "tasks": (
        "id", "title", "body", "assignee", "status", "priority", "created_by",
        "created_at", "started_at", "completed_at", "workspace_kind", "workspace_path",
        "branch_name", "project_id", "claim_lock", "claim_expires", "tenant", "result",
        "idempotency_key", "consecutive_failures", "worker_pid", "worker_started_at",
        "last_failure_error", "max_runtime_seconds", "last_heartbeat_at", "current_run_id",
        "workflow_template_id", "current_step_key", "skills", "model_override",
        "provider_override", "reasoning_effort", "max_retries", "goal_mode",
        "goal_max_turns", "completion_contract", "session_id", "block_kind",
        "block_recurrences", "scheduled_until",
    ),
    "task_links": ("parent_id", "child_id"),
    "task_comments": ("id", "task_id", "author", "body", "created_at"),
    "task_events": ("id", "task_id", "run_id", "kind", "payload", "created_at"),
    "task_runs": (
        "id", "task_id", "profile", "step_key", "status", "claim_lock", "claim_expires",
        "worker_pid", "worker_started_at", "max_runtime_seconds", "last_heartbeat_at",
        "started_at", "ended_at", "outcome", "summary", "metadata", "error",
    ),
    "task_attachments": (
        "id", "task_id", "filename", "stored_path", "content_type", "size",
        "uploaded_by", "created_at",
    ),
    "kanban_notify_subs": (
        "task_id", "platform", "chat_id", "thread_id", "user_id", "user_id_alt",
        "chat_type", "notifier_profile", "delivery_mode", "delivery_metadata",
        "created_at", "last_event_id", "last_ping_event_id",
    ),
    "task_checkpoints": (
        "id", "task_id", "run_id", "tenant", "owner_token", "payload_json",
        "digest", "created_at",
    ),
    "task_outcome_receipts": (
        "id", "task_id", "run_id", "tenant", "owner_token", "input_digest",
        "idempotency_key", "disposition", "payload_json", "state", "accepted_at",
        "reconciled_at", "transition_run_id",
    ),
    "task_outcome_observations": (
        "id", "receipt_id", "task_id", "event_type", "sequence_no", "source",
        "payload_json", "dedupe_key", "trace_id", "span_id", "observed_at",
    ),
}

IDENTITY_TABLES = frozenset({
    "task_comments",
    "task_events",
    "task_runs",
    "task_attachments",
    "task_checkpoints",
    "task_outcome_receipts",
    "task_outcome_observations",
})

_TABLE_NAMES_SORTED = tuple(sorted(PG_BOARD_TABLE_COLUMNS, key=len, reverse=True))
_TABLE_CACHE_LOCK = threading.RLock()
_KNOWN_EXISTING_TABLES: dict[tuple[str, str], set[str]] = {}
_KNOWN_BOARDS_EXIST: set[tuple[str, str, str]] = set()
_BOARD_META_KNOWN_KEYS = frozenset({
    "slug", "name", "description", "icon", "color", "default_workdir",
    "default_assignee", "project_id", "owner_host", "archived", "created_at", "updated_at",
})


# --- Configuration ---


_log = logging.getLogger(__name__)


def kanban_postgres_dsn() -> Optional[str]:
    """Return configured PostgreSQL DSN for Kanban, or ``None`` when SQLite is active."""
    backend = os.environ.get("HERMES_KANBAN_BACKEND", "").strip().lower()  # health: allow HX002 -- ADR-324 opt-in backend selector
    if backend == "sqlite":
        return None
    dsn = os.environ.get("HERMES_KANBAN_DATABASE_URL", "").strip()  # health: allow HX002 -- ADR-324 Postgres DSN credential
    if dsn:
        return dsn
    dsn_file = os.environ.get("HERMES_KANBAN_DATABASE_URL_FILE", "").strip()  # health: allow HX002 -- ADR-324 Postgres DSN secret file path
    if dsn_file:
        p = Path(dsn_file).expanduser()
        if p.is_file():
            try:
                content = p.read_text(encoding="utf-8-sig").strip()
            except OSError:
                return None
            if content:
                return content
    return None


def kanban_postgres_enabled() -> bool:
    """True when the Kanban backend should use PostgreSQL 18."""
    return kanban_postgres_dsn() is not None


def maybe_pg_board_exists(slug: str) -> Optional[bool]:
    """Return PG board existence when PG mode is active, else ``None``."""
    return pg_board_exists(slug) if kanban_postgres_enabled() else None


def open_other_board_for_count(slug: str, current_slug: str, current_path: Optional[str], kb_mod: Any, kbc_mod: Any) -> Any:
    """Open a sibling board connection for running-task counts, or ``None`` to skip."""
    if kanban_postgres_enabled():
        return None if slug == current_slug else kbc_mod.connect_readonly(board=slug)
    path = kb_mod.kanban_db_path(board=slug).expanduser()
    if current_path is not None and str(path.resolve()) == current_path:
        return None
    return kbc_mod.connect(board=slug) if path.exists() else None


def kanban_postgres_schema() -> str:
    raw = os.environ.get("HERMES_KANBAN_PG_SCHEMA", DEFAULT_PG_SCHEMA).strip() or DEFAULT_PG_SCHEMA  # health: allow HX002 -- ADR-324 schema override for isolated test DBs
    if not _SCHEMA_NAME_RE.match(raw):
        raise ValueError(f"Invalid HERMES_KANBAN_PG_SCHEMA: {raw!r}")
    return raw


def _dsn_cache_key(dsn: str, schema: str) -> tuple[str, str]:
    # Hash DSN so credentials never sit as dict keys in memory dumps.
    digest = hashlib.sha256(dsn.encode("utf-8")).hexdigest()[:16]
    return (digest, schema)


def clear_pg_caches() -> None:
    """Reset table/board existence caches (for tests and reconnects)."""
    with _TABLE_CACHE_LOCK:
        _KNOWN_EXISTING_TABLES.clear()
        _KNOWN_BOARDS_EXIST.clear()


def _sql_quote_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def resolve_board_slug(db_path: Optional[Path] = None, board: Optional[str] = None) -> str:
    """Resolve the board slug from explicit ``board``, synthetic ``db_path``, or context."""
    from hermes_cli import kanban_db as _kb

    if board is not None and not _kb._explicit_board_intent_pinned():
        return _kb._slug_or_default(board)
    if db_path is not None and not _kb._explicit_board_intent_pinned():
        p = Path(db_path)
        if p.name == "kanban.db" and p.parent.parent.name == "boards":
            return _kb._slug_or_default(p.parent.name)
        if p.name == "kanban.db":
            return _kb.DEFAULT_BOARD
    return _kb._slug_or_default(board if board is not None else _kb.get_current_board())


def _synthetic_db_path(board_slug: str) -> Path:
    from hermes_cli import kanban_db as _kb

    if board_slug == _kb.DEFAULT_BOARD:
        return _kb.kanban_home() / "kanban.db"
    return _kb.boards_root() / board_slug / "kanban.db"


# --- Row & Cursor types ---


class PgRow:
    """``sqlite3.Row``-compatible row object supporting positional, slice, and key access."""

    __slots__ = ("_columns", "_index", "_values")

    def __init__(self, columns: tuple[str, ...], values: tuple[Any, ...]) -> None:
        self._columns = columns
        self._values = values
        self._index: dict[str, int] | None = None

    def _build_index(self) -> dict[str, int]:
        if self._index is None:
            idx: dict[str, int] = {}
            for i, col in enumerate(self._columns):
                idx.setdefault(col, i)
                idx.setdefault(col.lower(), i)
            self._index = idx
        return self._index

    def keys(self) -> list[str]:
        return list(self._columns)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        idx_map = self._build_index()
        pos = idx_map.get(key)
        if pos is None and isinstance(key, str):
            pos = idx_map.get(key.lower())
        if pos is None:
            raise IndexError(f"No item with that key: {key!r}")
        return self._values[pos]

    def __contains__(self, item: object) -> bool:
        return item in self._values

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, PgRow):
            return self._columns == other._columns and self._values == other._values
        if isinstance(other, tuple):
            return self._values == other
        return NotImplemented

    def __repr__(self) -> str:
        return f"PgRow({dict(zip(self._columns, self._values))!r})"


class PgCursor:
    """``sqlite3.Cursor``-compatible cursor over materialized query results."""

    def __init__(
        self,
        columns: Sequence[str] = (),
        rows: Sequence[tuple[Any, ...]] = (),
        *,
        rowcount: int = -1,
        lastrowid: int | None = None,
        use_pg_row: bool = True,
    ) -> None:
        self._columns = tuple(columns)
        self._raw_rows = list(rows)
        self._use_pg_row = use_pg_row
        self._pos = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.description = tuple((name, None, None, None, None, None, None) for name in self._columns) if self._columns else None

    def _wrap(self, row: tuple[Any, ...]) -> Any:
        if self._use_pg_row:
            return PgRow(self._columns, row)
        return row

    def fetchone(self) -> Any:
        if self._pos >= len(self._raw_rows):
            return None
        row = self._raw_rows[self._pos]
        self._pos += 1
        return self._wrap(row)

    def fetchmany(self, size: int = 1) -> list[Any]:
        end = min(len(self._raw_rows), self._pos + max(0, size))
        chunk = [self._wrap(r) for r in self._raw_rows[self._pos : end]]
        self._pos = end
        return chunk

    def fetchall(self) -> list[Any]:
        chunk = [self._wrap(r) for r in self._raw_rows[self._pos :]]
        self._pos = len(self._raw_rows)
        return chunk

    def __iter__(self):
        return iter(self.fetchall())

    def close(self) -> None:
        self._pos = len(self._raw_rows)


# --- SQL Lexer & Board-Scoped Translator ---


def _iter_sql_segments(sql: str) -> list[tuple[str, str]]:
    """Tokenize SQL into ``('code'|'str'|'ident'|'comment', text)`` segments."""
    out: list[tuple[str, str]] = []
    i = 0
    n = len(sql)
    code_start = 0

    def flush_code(end: int) -> None:
        if end > code_start:
            out.append(("code", sql[code_start:end]))

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "'":
            flush_code(i)
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(("str", sql[i:j]))
            i = j
            code_start = i
        elif ch == '"':
            flush_code(i)
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(("ident", sql[i:j]))
            i = j
            code_start = i
        elif ch == "-" and nxt == "-":
            flush_code(i)
            j = sql.find("\n", i + 2)
            j = n if j < 0 else j + 1
            out.append(("comment", sql[i:j]))
            i = j
            code_start = i
        elif ch == "/" and nxt == "*":
            flush_code(i)
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(("comment", sql[i:j]))
            i = j
            code_start = i
        else:
            i += 1
    flush_code(n)
    return out


def _strip_comments(sql: str) -> str:
    return "".join(" " if kind == "comment" else text for kind, text in _iter_sql_segments(sql))


def _code_only_text(sql: str) -> str:
    return "".join(text if kind == "code" else " " for kind, text in _iter_sql_segments(sql))


def _referenced_board_tables(sql: str, *, exclude: str | None = None) -> list[str]:
    """Return canonical board table names referenced as unquoted SQL identifiers."""
    code = _code_only_text(sql)
    found: list[str] = []
    for tbl in _TABLE_NAMES_SORTED:
        if tbl == exclude:
            continue
        # Match table name appearing in FROM / JOIN context (not column aliases/strings).
        if re.search(rf"\b(?:FROM|JOIN)\s+{re.escape(tbl)}\b", code, re.IGNORECASE):
            found.append(tbl)
    return found


def _build_ctes(tables: Sequence[str], schema: str, board_slug: str) -> str:
    board_lit = _sql_quote_str(board_slug)
    parts = [
        f"{tbl} AS (SELECT {', '.join(PG_BOARD_TABLE_COLUMNS[tbl])} FROM {schema}.{tbl} WHERE board = {board_lit})"
        for tbl in tables
    ]
    return ", ".join(parts)


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_where(clause: str) -> tuple[str, str | None]:
    """Split ``clause`` at the first top-level ``WHERE`` keyword outside quotes/parens."""
    depth = 0
    i = 0
    n = len(clause)
    while i < n:
        ch = clause[i]
        if ch == "'":
            i += 1
            while i < n:
                if clause[i] == "'":
                    if i + 1 < n and clause[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if clause[i] == '"':
                    if i + 1 < n and clause[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and clause[i : i + 5].upper() == "WHERE":
            before = clause[i - 1] if i > 0 else " "
            after = clause[i + 5] if i + 5 < n else " "
            if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
                return clause[:i].rstrip(), clause[i + 5 :].strip()
        i += 1
    return clause.rstrip(), None


def _split_top_level_csv(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _detect_grok_bot_plane(cols: Sequence[str], exprs: Sequence[str], params: Sequence[Any]) -> str:
    """Infer ``execution_plane`` (ADR-324 D7) for an INSERT INTO tasks."""
    # Map each `?` position across exprs to its parameter value.
    q_idx = 0
    col_values: dict[str, Any] = {}
    for col, expr in zip(cols, exprs):
        q_count = _code_only_text(expr).count("?")
        if q_count == 1 and expr.strip() == "?" and q_idx < len(params):
            col_values[col.lower()] = params[q_idx]
        else:
            col_values[col.lower()] = expr
        q_idx += q_count
    for field in ("title", "body", "skills"):
        val = col_values.get(field)
        if val is not None and "execution=grok-bot" in str(val).lower():
            return "grok-bot"
    return "hermes"


def replace_placeholders(
    sql: str,
    params: Sequence[Any] | dict[str, Any],
    *,
    style: str = "dollar",
) -> tuple[str, list[Any]]:
    """Replace ``?`` or ``:name`` placeholders outside quotes/comments.

    ``None`` values are emitted as literal ``NULL`` so PostgreSQL never sees
    ambiguous untyped ``$N IS NULL`` parameters in Extended Query mode.
    PostgreSQL ``::type`` casts are preserved untouched.
    """
    if not params:
        return sql, []
    if isinstance(params, dict):
        out: list[str] = []
        bound: list[Any] = []
        for kind, text in _iter_sql_segments(sql):
            if kind != "code":
                out.append(text)
                continue

            def _sub_named(match: re.Match[str]) -> str:
                key = match.group(1)
                if key not in params:
                    return match.group(0)
                val = params[key]
                if val is None:
                    return "NULL"
                bound.append(val)
                return f"${len(bound)}" if style == "dollar" else "%s"

            out.append(re.sub(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)", _sub_named, text))
        return "".join(out), bound
    out = []
    bound = []
    p_idx = 0
    for kind, text in _iter_sql_segments(sql):
        if kind != "code":
            out.append(text)
            continue
        buf: list[str] = []
        for ch in text:
            if ch == "?" and p_idx < len(params):
                val = params[p_idx]
                p_idx += 1
                if val is None:
                    buf.append("NULL")
                else:
                    bound.append(val)
                    if style == "dollar":
                        buf.append(f"${len(bound)}")
                    else:
                        buf.append("%s")
            else:
                buf.append(ch)
        out.append("".join(buf))
    return "".join(out), bound


def _translate_select_sql(cleaned: str, upper: str, params: Sequence[Any], schema: str, board_slug: str, style: str) -> tuple[str, list[Any], bool]:
    tables = _referenced_board_tables(cleaned)
    if not tables:
        pg_sql, pg_params = replace_placeholders(cleaned, params, style=style)
        return pg_sql, pg_params, False
    ctes = _build_ctes(tables, schema, board_slug)
    if upper.startswith("WITH RECURSIVE "):
        rewritten = f"WITH RECURSIVE {ctes}, {cleaned[len('WITH RECURSIVE '):]}"
    elif upper.startswith("WITH "):
        rewritten = f"WITH {ctes}, {cleaned[len('WITH '):]}"
    else:
        rewritten = f"WITH {ctes} {cleaned}"
    pg_sql, pg_params = replace_placeholders(rewritten, params, style=style)
    return pg_sql, pg_params, False


def _rewrite_insert_values(tbl: str, cols: list[str], after_cols: str, board_lit: str, params: Sequence[Any]) -> tuple[str, str, str]:
    val_part = after_cols[6:].lstrip()
    if not val_part.startswith("("):
        return f"VALUES {val_part}", "", ""
    v_close = _find_matching_paren(val_part, 0)
    if v_close < 0:
        return after_cols, "", ""
    inner, tail = val_part[1:v_close], val_part[v_close + 1 :]
    extra_cols = extra_vals = ""
    if tbl == "tasks" and "execution_plane" not in {c.lower() for c in cols}:
        plane = _detect_grok_bot_plane(cols, _split_top_level_csv(inner), params)
        if plane != "hermes":
            extra_cols, extra_vals = ", execution_plane", f", {_sql_quote_str(plane)}"
    return f"VALUES ({board_lit}, {inner}{extra_vals}){tail}", extra_cols, ""


def _translate_insert_sql(m_ins: re.Match[str], params: Sequence[Any], schema: str, board_slug: str, board_lit: str, style: str) -> Optional[tuple[str, list[Any], bool]]:
    ignore_conflict = bool(m_ins.group(1))
    tbl, rest = m_ins.group(2).lower(), m_ins.group(3)
    if tbl not in PG_BOARD_TABLE_COLUMNS:
        return None
    if rest.startswith("("):
        close_idx = _find_matching_paren(rest, 0)
        if close_idx < 0:
            raise PgDatabaseError(f"Unclosed column list in INSERT INTO {tbl}")
        cols = [c.strip().strip('"') for c in rest[1:close_idx].split(",") if c.strip()]
        after_cols = rest[close_idx + 1 :].lstrip()
    else:
        cols, after_cols = list(PG_BOARD_TABLE_COLUMNS[tbl]), rest.lstrip()
    after_upper = after_cols.upper()
    prefix_cte = extra_cols = ""
    body_sql = after_cols
    if after_upper.startswith("VALUES"):
        body_sql, extra_cols, prefix_cte = _rewrite_insert_values(tbl, cols, after_cols, board_lit, params)
    elif after_upper.startswith(("SELECT ", "SELECT\n", "WITH ")):
        ref_tables = _referenced_board_tables(after_cols)
        prefix_cte = f"WITH {_build_ctes(ref_tables, schema, board_slug)} " if ref_tables else ""
        m_sel = re.match(r"^SELECT\s+", after_cols, re.IGNORECASE)
        if m_sel:
            body_sql = f"SELECT {board_lit}, {after_cols[m_sel.end():]}"
    code_upper = _code_only_text(body_sql).upper()
    if ignore_conflict and "ON CONFLICT" not in code_upper:
        body_sql = f"{body_sql} ON CONFLICT DO NOTHING"
    expects_id = tbl in IDENTITY_TABLES and "RETURNING " not in code_upper
    if expects_id:
        body_sql = f"{body_sql} RETURNING id"
    rewritten = f"{prefix_cte}INSERT INTO {schema}.{tbl} (board, {', '.join(cols)}{extra_cols}) {body_sql}"
    pg_sql, pg_params = replace_placeholders(rewritten, params, style=style)
    return pg_sql, pg_params, expects_id


def _translate_update_sql(m_upd: re.Match[str], params: Sequence[Any], schema: str, board_slug: str, board_lit: str, style: str) -> Optional[tuple[str, list[Any], bool]]:
    tbl, alias_candidate, rest = m_upd.group(1).lower(), m_upd.group(2), m_upd.group(3)
    if tbl not in PG_BOARD_TABLE_COLUMNS:
        return None
    alias = None if (alias_candidate and alias_candidate.upper() == "SET") else alias_candidate
    set_clause, where_clause = _split_top_level_where(rest)
    qualifier = alias or f"{schema}.{tbl}"
    target_sql = f"{schema}.{tbl} {alias}" if alias else f"{schema}.{tbl}"
    sub_tables = _referenced_board_tables(f"{set_clause} {where_clause or ''}")
    prefix_cte = f"WITH {_build_ctes(sub_tables, schema, board_slug)} " if sub_tables else ""
    where_sql = f"{qualifier}.board = {board_lit} AND ({where_clause})" if where_clause else f"{qualifier}.board = {board_lit}"
    pg_sql, pg_params = replace_placeholders(f"{prefix_cte}UPDATE {target_sql} SET {set_clause} WHERE {where_sql}", params, style=style)
    return pg_sql, pg_params, False


def _translate_delete_sql(m_del: re.Match[str], params: Sequence[Any], schema: str, board_slug: str, board_lit: str, style: str) -> Optional[tuple[str, list[Any], bool]]:
    tbl, alias_candidate, rest = m_del.group(1).lower(), m_del.group(2), m_del.group(3).strip()
    if tbl not in PG_BOARD_TABLE_COLUMNS:
        return None
    if alias_candidate and alias_candidate.upper() == "WHERE":
        alias, rest = None, f"WHERE {rest}"
    else:
        alias = alias_candidate
    _, where_clause = _split_top_level_where(rest)
    qualifier = alias or f"{schema}.{tbl}"
    target_sql = f"{schema}.{tbl} {alias}" if alias else f"{schema}.{tbl}"
    sub_tables = _referenced_board_tables(where_clause or "")
    prefix_cte = f"WITH {_build_ctes(sub_tables, schema, board_slug)} " if sub_tables else ""
    where_sql = f"{qualifier}.board = {board_lit} AND ({where_clause})" if where_clause else f"{qualifier}.board = {board_lit}"
    pg_sql, pg_params = replace_placeholders(f"{prefix_cte}DELETE FROM {target_sql} WHERE {where_sql}", params, style=style)
    return pg_sql, pg_params, False


def translate_kanban_sql(
    sql: str,
    params: Sequence[Any],
    *,
    schema: str,
    board_slug: str,
    style: str = "dollar",
) -> tuple[str, list[Any], bool]:
    """Translate one board-scoped SQLite Kanban statement to PostgreSQL 18.

    Returns ``(pg_sql, pg_params, expects_returning_id)``.
    """
    cleaned = _strip_comments(sql).strip().rstrip(";").strip()
    if not cleaned:
        return "", [], False
    upper = cleaned.upper()
    if upper in ("BEGIN IMMEDIATE", "BEGIN EXCLUSIVE", "BEGIN DEFERRED"):
        return "BEGIN", [], False
    if f"{schema}." in cleaned:
        pg_sql, pg_params = replace_placeholders(cleaned, params, style=style)
        return pg_sql, pg_params, False
    if upper.startswith(("SELECT ", "SELECT\n", "WITH ")):
        return _translate_select_sql(cleaned, upper, params, schema, board_slug, style)
    board_lit = _sql_quote_str(board_slug)
    for pattern, handler in (
        (r"^INSERT\s+(OR\s+IGNORE\s+)?INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*(.*)$", _translate_insert_sql),
        (r"^UPDATE\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*))?\s+SET\s+(.*)$", _translate_update_sql),
        (r"^DELETE\s+FROM\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*))?(.*)$", _translate_delete_sql),
    ):
        match = re.match(pattern, cleaned, re.IGNORECASE | re.DOTALL)
        if match and (translated := handler(match, params, schema, board_slug, board_lit, style)) is not None:
            return translated
    pg_sql, pg_params = replace_placeholders(cleaned, params, style=style)
    return pg_sql, pg_params, False


# --- Low-level raw transport wrappers ---


class _Psycopg2Transport:
    """Thin wrapper over ``psycopg2`` in autocommit mode (sqlite3 isolation_level=None parity)."""

    param_style = "percent"

    def __init__(self, dsn: str, psycopg2_mod: Any) -> None:
        self._psycopg2 = psycopg2_mod
        params = parse_pg_dsn(dsn)
        kwargs: dict[str, Any] = {
            "dbname": params.dbname,
            "user": params.user,
            "password": params.password,
            "host": params.host,
            "port": params.port,
            "connect_timeout": int(params.connect_timeout),
            "application_name": "hermes_kanban",
        }
        if not params.host.startswith("/"):
            kwargs["sslmode"] = params.sslmode
        try:
            self._conn = psycopg2_mod.connect(**kwargs)
        except Exception as exc:
            raise map_pg_error(str(exc), sqlstate=getattr(exc, "pgcode", None)) from exc
        self._conn.autocommit = True
        self._lock = threading.RLock()
        self.closed = False

    @property
    def in_transaction(self) -> bool:
        if self.closed or self._conn.closed:
            return False
        # psycopg2.extensions.TRANSACTION_STATUS_IDLE == 0
        return self._conn.info.transaction_status != 0

    def execute_query(self, sql: str, params: Sequence[Any] = ()) -> tuple[list[str], list[tuple[Any, ...]], int]:
        with self._lock:
            if self.closed:
                raise PgOperationalError("PostgreSQL connection is closed")
            cur = self._conn.cursor()
            try:
                if params:
                    cur.execute(sql, tuple(params))
                else:
                    cur.execute(sql)
                cols = [d.name for d in cur.description] if cur.description else []
                rows = cur.fetchall() if cur.description else []
                rc = cur.rowcount if cur.rowcount is not None else -1
                return cols, [tuple(r) for r in rows], rc
            except Exception as exc:
                raise map_pg_error(str(exc), sqlstate=getattr(exc, "pgcode", None)) from exc
            finally:
                cur.close()

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            try:
                self._conn.close()
            except Exception:  # health: allow BLE001 -- closing a possibly broken driver connection
                _log.debug("Ignoring psycopg2 close failure", exc_info=True)


class _WireTransport:
    param_style = "dollar"

    def __init__(self, dsn: str) -> None:
        self._wire = WireConnection(parse_pg_dsn(dsn))

    @property
    def in_transaction(self) -> bool:
        return self._wire.in_transaction

    @property
    def closed(self) -> bool:
        return self._wire.closed

    def execute_query(self, sql: str, params: Sequence[Any] = ()) -> tuple[list[str], list[tuple[Any, ...]], int]:
        return self._wire.execute_query(sql, params)

    def close(self) -> None:
        self._wire.close()


def _open_raw_transport(dsn: str) -> Any:
    choice = os.environ.get("HERMES_KANBAN_PG_DRIVER", "auto").strip().lower()  # health: allow HX002 -- ADR-324 transport driver selector
    if choice != "wire":
        try:
            import psycopg2  # type: ignore[import-not-found]
        except ImportError:
            psycopg2 = None
        if psycopg2 is not None:
            return _Psycopg2Transport(dsn, psycopg2)
    return _WireTransport(dsn)


# --- Public SQLite-compatible Connection ---


def _existing_tables(transport: Any, dsn: str, schema: str) -> set[str]:
    key = _dsn_cache_key(dsn, schema)
    with _TABLE_CACHE_LOCK:
        cached = _KNOWN_EXISTING_TABLES.get(key)
        if cached is not None:
            return cached
    _cols, rows, _rc = transport.execute_query(
        f"SELECT tablename FROM pg_tables WHERE schemaname = {_sql_quote_str(schema)}"
    )
    found = {str(r[0]) for r in rows}
    with _TABLE_CACHE_LOCK:
        _KNOWN_EXISTING_TABLES[key] = found
    return found


def _create_observations_sql(schema: str) -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS {schema}.task_outcome_observations ("
        f"board TEXT NOT NULL REFERENCES {schema}.kanban_boards(slug), "
        "id BIGINT GENERATED BY DEFAULT AS IDENTITY, "
        "receipt_id BIGINT NOT NULL, "
        "task_id TEXT NOT NULL, "
        "event_type TEXT NOT NULL, "
        "sequence_no INTEGER NOT NULL, "
        "source TEXT NOT NULL, "
        "payload_json TEXT NOT NULL, "
        "dedupe_key TEXT NOT NULL, "
        "trace_id TEXT, "
        "span_id TEXT, "
        "observed_at BIGINT NOT NULL, "
        "PRIMARY KEY (board, id), "
        "UNIQUE (board, dedupe_key), "
        "UNIQUE (board, receipt_id, sequence_no)"
        "); "
        f"CREATE INDEX IF NOT EXISTS idx_observation_receipt ON {schema}.task_outcome_observations (board, receipt_id, sequence_no);"
    )


class PgKanbanConnection:
    """SQLite-compatible connection pinned to one board inside PostgreSQL 18."""

    is_postgres = True

    def __init__(
        self,
        *,
        dsn: str,
        schema: str,
        board_slug: str,
        readonly: bool = False,
        ensure_board: bool = True,
    ) -> None:
        self._dsn = dsn
        self.schema = schema
        self.board_slug = board_slug
        self.readonly = readonly
        self.synthetic_db_path = _synthetic_db_path(board_slug)
        self.row_factory: Any = PgRow
        self.text_factory: Any = None
        self._transport = _open_raw_transport(dsn)
        try:
            self._transport.execute_query(f"SET search_path TO {schema}, public")
            if readonly:
                self._transport.execute_query("SET default_transaction_read_only = on")
            elif ensure_board:
                self._ensure_or_check_board()
        except Exception:
            self._transport.close()
            raise

    @property
    def in_transaction(self) -> bool:
        return self._transport.in_transaction

    @property
    def closed(self) -> bool:
        return self._transport.closed

    def _ensure_or_check_board(self) -> None:
        key = (*_dsn_cache_key(self._dsn, self.schema), self.board_slug)
        with _TABLE_CACHE_LOCK:
            if key in _KNOWN_BOARDS_EXIST:
                return
        _cols, rows, _rc = self._transport.execute_query(
            f"SELECT archived FROM {self.schema}.kanban_boards WHERE slug = {_sql_quote_str(self.board_slug)}"
        )
        if not rows:
            if self.board_slug == "default":
                now = int(time.time())
                self._transport.execute_query(
                    f"INSERT INTO {self.schema}.kanban_boards (slug, name, created_at, updated_at) "
                    f"VALUES ('default', 'Default', {now}, {now}) ON CONFLICT (slug) DO NOTHING"
                )
            else:
                raise ValueError(
                    f"kanban board {self.board_slug!r} does not exist; "
                    f"create it with `hermes kanban boards create {self.board_slug}`"
                )
        elif bool(rows[0][0]):
            raise ValueError(
                f"kanban board {self.board_slug!r} is archived; refusing to recreate its database"
            )
        with _TABLE_CACHE_LOCK:
            _KNOWN_BOARDS_EXIST.add(key)

    def _handle_meta_or_ddl(self, sql: str, params: Sequence[Any]) -> Optional[PgCursor]:
        cleaned = _strip_comments(sql).strip().rstrip(";").strip()
        upper = cleaned.upper()

        # PRAGMA emulation.
        if upper.startswith("PRAGMA "):
            body = cleaned[7:].strip()
            body_upper = body.upper()
            if body_upper.startswith("DATABASE_LIST"):
                return PgCursor(
                    ("seq", "name", "file"),
                    [(0, "main", str(self.synthetic_db_path))],
                    rowcount=1,
                    use_pg_row=self.row_factory is not None,
                )
            if body_upper.startswith("INTEGRITY_CHECK") or body_upper.startswith("QUICK_CHECK"):
                self._transport.execute_query("SELECT 1")
                return PgCursor(("integrity_check",), [("ok",)], rowcount=1, use_pg_row=self.row_factory is not None)
            if body_upper.startswith("JOURNAL_MODE"):
                return PgCursor(("journal_mode",), [("wal",)], rowcount=1, use_pg_row=self.row_factory is not None)
            m_info = re.match(r"TABLE_INFO\s*\(\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*\)", body, re.IGNORECASE)
            if m_info:
                tbl = m_info.group(1).lower()
                cols, rows, rc = self._transport.execute_query(
                    f"SELECT (ordinal_position - 1)::int AS cid, column_name AS name, UPPER(data_type) AS type, "
                    f"CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS \"notnull\", "
                    f"column_default AS dflt_value, "
                    f"CASE WHEN column_name = 'id' THEN 1 ELSE 0 END AS pk "
                    f"FROM information_schema.columns "
                    f"WHERE table_schema = {_sql_quote_str(self.schema)} "
                    f"AND table_name = {_sql_quote_str(tbl)} "
                    f"AND column_name != 'board' "
                    f"ORDER BY ordinal_position"
                )
                return PgCursor(cols, rows, rowcount=rc, use_pg_row=self.row_factory is not None)
            return PgCursor(("ok",), [("ok",)], rowcount=1, use_pg_row=self.row_factory is not None)

        # sqlite_master table existence checks.
        if "SQLITE_MASTER" in upper:
            m_name = re.search(r"name\s*=\s*'([^']+)'", cleaned, re.IGNORECASE)
            tbl = m_name.group(1).lower() if m_name else (str(params[0]).lower() if params else "")
            existing = _existing_tables(self._transport, self._dsn, self.schema)
            if tbl in existing:
                return PgCursor(("name",), [(tbl,)], rowcount=1, use_pg_row=self.row_factory is not None)
            return PgCursor(("name",), [], rowcount=0, use_pg_row=self.row_factory is not None)

        # CREATE TABLE / INDEX / TRIGGER IF NOT EXISTS -> skip when already provisioned (DML-only safe).
        m_ct = re.match(r"^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", cleaned, re.IGNORECASE)
        if m_ct:
            tbl = m_ct.group(1).lower()
            existing = _existing_tables(self._transport, self._dsn, self.schema)
            if tbl in existing:
                return PgCursor(rowcount=0, use_pg_row=self.row_factory is not None)
            if tbl == "task_outcome_observations":
                self._transport.execute_query(_create_observations_sql(self.schema))
                key = _dsn_cache_key(self._dsn, self.schema)
                with _TABLE_CACHE_LOCK:
                    _KNOWN_EXISTING_TABLES.setdefault(key, set()).add(tbl)
                return PgCursor(rowcount=0, use_pg_row=self.row_factory is not None)
            raise PgOperationalError(
                f"PostgreSQL schema {self.schema!r} is missing table {tbl!r}; apply adr324-p2-kanban-pg18-schema.sql"
            )

        if upper.startswith("CREATE INDEX ") or upper.startswith("CREATE UNIQUE INDEX ") or upper.startswith("CREATE TRIGGER "):
            # Indexes and triggers are managed by the PG18 schema migration, never DML-only runtime.
            return PgCursor(rowcount=0, use_pg_row=self.row_factory is not None)

        return None

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> PgCursor:
        meta = self._handle_meta_or_ddl(sql, parameters)
        if meta is not None:
            return meta
        pg_sql, pg_params, expects_id = translate_kanban_sql(
            sql,
            parameters,
            schema=self.schema,
            board_slug=self.board_slug,
            style=self._transport.param_style,
        )
        if not pg_sql:
            return PgCursor(rowcount=0, use_pg_row=self.row_factory is not None)
        cols, rows, rc = self._transport.execute_query(pg_sql, pg_params)
        lastrowid = int(rows[0][0]) if (expects_id and rows and rows[0][0] is not None) else None
        return PgCursor(
            cols,
            rows,
            rowcount=rc,
            lastrowid=lastrowid,
            use_pg_row=self.row_factory is not None,
        )

    def executescript(self, script: str) -> PgCursor:
        for stmt in script.split(";"):
            if stmt.strip():
                self.execute(stmt)
        return PgCursor(rowcount=0, use_pg_row=self.row_factory is not None)

    def commit(self) -> None:
        if self.in_transaction:
            self._transport.execute_query("COMMIT")

    def rollback(self) -> None:
        if self.in_transaction:
            self._transport.execute_query("ROLLBACK")

    def close(self) -> None:
        self._transport.close()

    def __enter__(self) -> PgKanbanConnection:
        return self

    def __exit__(self, exc_type, _exc, _tb) -> None:
        if not self.in_transaction:
            return
        if exc_type is None:
            # Like sqlite3: a commit that did not happen must reach the caller.
            self.commit()
            return
        # The body's own exception is already propagating; a failed rollback must not replace it.
        with contextlib.suppress(sqlite3.Error):
            self.rollback()


def is_postgres_connection(conn: Any) -> bool:
    return bool(getattr(conn, "is_postgres", False))


def open_pg_kanban(
    *,
    db_path: Optional[Path] = None,
    board: Optional[str] = None,
    readonly: bool = False,
    ensure_board: bool = True,
) -> PgKanbanConnection:
    dsn = kanban_postgres_dsn()
    if not dsn:
        raise PgOperationalError("HERMES_KANBAN_DATABASE_URL is not configured")
    schema = kanban_postgres_schema()
    slug = resolve_board_slug(db_path=db_path, board=board)
    return PgKanbanConnection(
        dsn=dsn,
        schema=schema,
        board_slug=slug,
        readonly=readonly,
        ensure_board=ensure_board,
    )


def connect_readonly(db_path: Optional[Path] = None, *, board: Optional[str] = None):
    """Open a read-only Kanban connection (PostgreSQL when enabled, else SQLite ``?mode=ro``)."""
    if kanban_postgres_enabled():
        return open_pg_kanban(db_path=db_path, board=board, readonly=True, ensure_board=False)
    from hermes_cli import kanban_db as _kb

    path = Path(db_path) if db_path is not None else _kb.kanban_db_path(board=board)
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.text_factory = _kb._lossy_text
    return conn


def board_storage_exists(db_path: Optional[Path] = None, *, board: Optional[str] = None) -> bool:
    """True when board backing storage exists (PG ``kanban_boards`` row or SQLite file)."""
    if kanban_postgres_enabled():
        slug = resolve_board_slug(db_path=db_path, board=board)
        return pg_board_exists(slug)
    from hermes_cli import kanban_db as _kb

    path = Path(db_path) if db_path is not None else _kb.kanban_db_path(board=board)
    return path.exists()


# --- Cross-host PostgreSQL advisory dispatch lock ---


@contextlib.contextmanager
def pg_dispatch_tick_lock(board_slug: str):
    """Non-blocking session-level PostgreSQL advisory lock per board slug."""
    dsn = kanban_postgres_dsn()
    if not dsn:
        yield True
        return
    transport = None
    acquired = False
    try:
        transport = _open_raw_transport(dsn)
        _cols, rows, _rc = transport.execute_query(
            f"SELECT pg_try_advisory_lock(hashtext('hermes_kanban_dispatch'), hashtext({_sql_quote_str(board_slug)}))"
        )
        acquired = bool(rows and rows[0][0])
    except Exception:  # health: allow BLE001 -- fail closed to acquired=False when PG lock probe errors
        _log.debug("PostgreSQL advisory tick lock failed for %s", board_slug, exc_info=True)
        acquired = False
    try:
        yield acquired
    finally:
        if transport is not None:
            try:
                if acquired:
                    transport.execute_query(
                        f"SELECT pg_advisory_unlock(hashtext('hermes_kanban_dispatch'), hashtext({_sql_quote_str(board_slug)}))"
                    )
            except Exception:  # health: allow BLE001 -- best-effort unlock before closing the session
                _log.debug("PostgreSQL advisory unlock failed for %s", board_slug, exc_info=True)
            finally:
                transport.close()


# --- Board metadata CRUD backed by hermes_kanban.kanban_boards ---


def _board_meta_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    (
        slug, name, description, icon, color, default_workdir, default_assignee,
        project_id, owner_host, archived, metadata_json, created_at, _updated_at,
    ) = row
    extra: dict[str, Any] = {}
    if isinstance(metadata_json, dict):
        extra = dict(metadata_json)
    elif isinstance(metadata_json, str) and metadata_json:
        try:
            parsed = json.loads(metadata_json)
            if isinstance(parsed, dict):
                extra = parsed
        except json.JSONDecodeError:
            extra = {}
    meta: dict[str, Any] = {
        "slug": slug,
        "name": name or slug,
        "description": description or "",
        "icon": icon or "",
        "color": color or "",
        "default_workdir": default_workdir,
        "default_assignee": default_assignee,
        "project_id": project_id,
        "project_profile": extra.pop("project_profile", None),
        "owner_host": owner_host,
        "created_at": int(created_at) if created_at is not None else None,
        "archived": bool(archived),
    }
    meta.update(extra)
    meta["db_path"] = str(_synthetic_db_path(slug))
    return meta


_BOARD_SELECT_COLS = (
    "slug, name, description, icon, color, default_workdir, default_assignee, "
    "project_id, owner_host, archived, metadata_json, created_at, updated_at"
)


def pg_board_exists(slug: str) -> bool:
    dsn = kanban_postgres_dsn()
    if not dsn:
        return False
    schema = kanban_postgres_schema()
    transport = _open_raw_transport(dsn)
    try:
        _cols, rows, _rc = transport.execute_query(
            f"SELECT archived FROM {schema}.kanban_boards WHERE slug = {_sql_quote_str(slug)}"
        )
        return bool(rows and not bool(rows[0][0]))
    finally:
        transport.close()


def pg_read_board_metadata(slug: str) -> dict[str, Any]:
    from hermes_cli.kanban_db_boards import _default_board_display_name

    dsn = kanban_postgres_dsn()
    assert dsn
    schema = kanban_postgres_schema()
    transport = _open_raw_transport(dsn)
    try:
        _cols, rows, _rc = transport.execute_query(
            f"SELECT {_BOARD_SELECT_COLS} FROM {schema}.kanban_boards WHERE slug = {_sql_quote_str(slug)}"
        )
        if rows:
            return _board_meta_from_row(rows[0])
    finally:
        transport.close()
    return {
        "slug": slug,
        "name": _default_board_display_name(slug),
        "description": "",
        "icon": "",
        "color": "",
        "default_workdir": None,
        "project_id": None,
        "project_profile": None,
        "created_at": None,
        "archived": False,
        "db_path": str(_synthetic_db_path(slug)),
    }


def pg_write_board_metadata(
    slug: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    icon: Optional[str] = None,
    color: Optional[str] = None,
    archived: Optional[bool] = None,
    default_workdir: Optional[str] = None,
    project_id: Optional[str] = None,
    project_profile: Optional[str] = None,
) -> dict[str, Any]:
    from hermes_cli.kanban_db_boards import _default_board_display_name

    dsn = kanban_postgres_dsn()
    assert dsn
    schema = kanban_postgres_schema()
    current = pg_read_board_metadata(slug)
    current.pop("db_path", None)
    if name is not None:
        current["name"] = str(name).strip() or _default_board_display_name(slug)
    for key, value in (("description", description), ("icon", icon), ("color", color)):
        if value is not None:
            current[key] = str(value)
    if archived is not None:
        current["archived"] = bool(archived)
    if project_id is not None and project_profile is None:
        project_profile = ""
    for key, value in (
        ("default_workdir", default_workdir),
        ("project_id", project_id),
        ("project_profile", project_profile),
    ):
        if value is not None:
            current[key] = str(value) if value else None

    now = int(time.time())
    created_at = int(current.get("created_at") or now)
    extra_meta = {k: v for k, v in current.items() if k not in _BOARD_META_KNOWN_KEYS and v is not None}
    meta_json_str = json.dumps(extra_meta, ensure_ascii=False, sort_keys=True)

    transport = _open_raw_transport(dsn)
    try:
        param_values = [
            slug,
            current["name"],
            current["description"],
            current["icon"],
            current["color"],
            current.get("default_workdir"),
            current.get("default_assignee"),
            current.get("project_id"),
            current.get("owner_host"),
            bool(current.get("archived", False)),
            meta_json_str,
            created_at,
            now,
        ]
        sql = (
            f"INSERT INTO {schema}.kanban_boards "
            "(slug, name, description, icon, color, default_workdir, default_assignee, "
            "project_id, owner_host, archived, metadata_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?::jsonb, ?, ?) "
            "ON CONFLICT (slug) DO UPDATE SET "
            "name = EXCLUDED.name, description = EXCLUDED.description, icon = EXCLUDED.icon, "
            "color = EXCLUDED.color, default_workdir = EXCLUDED.default_workdir, "
            "default_assignee = EXCLUDED.default_assignee, project_id = EXCLUDED.project_id, "
            "owner_host = EXCLUDED.owner_host, archived = EXCLUDED.archived, "
            "metadata_json = EXCLUDED.metadata_json, updated_at = EXCLUDED.updated_at"
        )
        pg_sql, pg_params = replace_placeholders(sql, param_values, style=transport.param_style)
        transport.execute_query(pg_sql, pg_params)
    finally:
        transport.close()

    cache_key = (*_dsn_cache_key(dsn, schema), slug)
    with _TABLE_CACHE_LOCK:
        if current.get("archived"):
            _KNOWN_BOARDS_EXIST.discard(cache_key)
        else:
            _KNOWN_BOARDS_EXIST.add(cache_key)
    current["created_at"] = created_at
    current["db_path"] = str(_synthetic_db_path(slug))
    return current


def pg_list_boards(*, include_archived: bool = True) -> list[dict[str, Any]]:
    dsn = kanban_postgres_dsn()
    assert dsn
    schema = kanban_postgres_schema()
    transport = _open_raw_transport(dsn)
    try:
        where = "" if include_archived else "WHERE archived = FALSE"
        _cols, rows, _rc = transport.execute_query(
            f"SELECT {_BOARD_SELECT_COLS} FROM {schema}.kanban_boards {where} "
            "ORDER BY CASE WHEN slug = 'default' THEN 0 ELSE 1 END, LOWER(slug)"
        )
        out = [_board_meta_from_row(r) for r in rows]
    finally:
        transport.close()
    if not any(b["slug"] == "default" for b in out):
        out.insert(0, pg_read_board_metadata("default"))
    return out


def pg_remove_board(slug: str, *, archive: bool = True) -> dict[str, Any]:
    from hermes_cli import kanban_db as _kb

    if slug == _kb.DEFAULT_BOARD:
        raise ValueError("the 'default' board cannot be removed")
    dsn = kanban_postgres_dsn()
    assert dsn
    schema = kanban_postgres_schema()
    if archive:
        pg_write_board_metadata(slug, archived=True)
        return {"slug": slug, "action": "archived", "new_path": f"{schema}.kanban_boards:{slug}"}
    transport = _open_raw_transport(dsn)
    try:
        transport.execute_query("BEGIN")
        try:
            for tbl in reversed(tuple(PG_BOARD_TABLE_COLUMNS)):
                if tbl in _existing_tables(transport, dsn, schema):
                    transport.execute_query(f"DELETE FROM {schema}.{tbl} WHERE board = {_sql_quote_str(slug)}")
            transport.execute_query(f"DELETE FROM {schema}.kanban_boards WHERE slug = {_sql_quote_str(slug)}")
            transport.execute_query("COMMIT")
        except Exception:
            transport.execute_query("ROLLBACK")
            raise
    finally:
        transport.close()
    with _TABLE_CACHE_LOCK:
        _KNOWN_BOARDS_EXIST.discard((*_dsn_cache_key(dsn, schema), slug))
    return {"slug": slug, "action": "deleted", "new_path": ""}

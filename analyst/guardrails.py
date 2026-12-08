"""Safety layer. Enforced in CODE, never in the prompt.

Three independent defenses (any one failing should not be a disaster):
  1. The connection is opened read-only at the SQLite level.
  2. The SQL is parsed and must be exactly one SELECT-type statement.
  3. Queries have a row cap and a time limit.
"""
import json
import sqlite3
import time
from pathlib import Path

import sqlglot
from sqlglot import exp


class PolicyError(Exception):
    """Raised when a query violates the rules. The message goes back to the model."""


def open_readonly(path) -> sqlite3.Connection:
    path = Path(path).resolve(strict=True)
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_048_576)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 32_768)
    conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
    return conn


def check_select_only(sql: str) -> None:
    if len(sql.encode()) > 32_768:
        raise PolicyError("SQL exceeds the size limit.")
    try:
        statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise PolicyError(f"Could not parse the SQL: {e}") from e

    if len(statements) != 1:
        raise PolicyError("Send exactly one SQL statement.")
    stmt = statements[0]
    if not isinstance(stmt, exp.Query):  # Select / Union / etc.
        raise PolicyError("Only SELECT queries are allowed.")
    forbidden = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Into)
    if stmt.find(*forbidden):
        raise PolicyError("Data-modifying statements are not allowed.")


def run_readonly_query(
    conn, sql, max_rows, timeout_s, params=(), *, max_bytes=None, deadline=None, cancelled=None,
):
    """Returns (columns, rows, was_truncated)."""
    check_select_only(sql)
    if max_rows < 1 or timeout_s <= 0:
        raise ValueError("Query row limit and timeout must be positive.")

    deadline = min(float("inf") if deadline is None else deadline, time.monotonic() + timeout_s)
    def stopped():
        return time.monotonic() >= deadline or (cancelled is not None and cancelled.is_set())
    if stopped():
        raise PolicyError("Run stopped before query execution.")
    # Called every N SQLite VM steps; returning 1 aborts the query.
    conn.set_progress_handler(lambda: int(stopped()), 1000)
    cur = None
    try:
        cur = conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        rows, truncated = [], False
        used = len(json.dumps(cols).encode())
        if max_bytes is not None and used > max_bytes:
            raise PolicyError("Result columns exceed the byte limit. Select fewer columns.")
        for _ in range(max_rows + 1):
            row = cur.fetchone()
            if row is None:
                break
            try:
                size = len(json.dumps(row, ensure_ascii=False, allow_nan=False).encode()) + 2
            except (TypeError, ValueError) as exc:
                raise PolicyError("Return finite numbers and text; binary results are unsupported.") from exc
            if len(rows) == max_rows or (max_bytes is not None and used + size > max_bytes):
                truncated = True
                break
            rows.append(row)
            used += size
    finally:
        if cur is not None:
            cur.close()
        conn.set_progress_handler(None, 0)

    return cols, rows, truncated

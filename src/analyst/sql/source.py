"""Analytical database boundary. Driver-specific SQL and safety stay in adapters."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Protocol

from analyst.sql.guardrails import open_readonly, run_readonly_query


class QueryError(Exception):
    """A driver/query failure, distinct from a policy rejection."""


class AnalyticalSource(Protocol):
    dialect: str
    key: str

    def validate_state_path(self, path: Path) -> None: ...
    def connect(self) -> Any: ...
    def version_values(self) -> dict[str, str]: ...
    def query(self, conn, sql: str, max_rows: int, timeout_s: float,
              params=(), **bounds) -> tuple: ...
    def catalog_sql(self) -> str: ...
    def columns_sql(self, table: str) -> tuple[str, tuple]: ...
    def sample_sql(self, table: str) -> str: ...
    def schema_sql(self) -> str: ...
    def foreign_keys_sql(self) -> str: ...
    def interrupt(self, conn) -> None: ...
    def close(self, conn) -> None: ...


class SQLiteSource:
    dialect = "SQLite"

    def __init__(self, path: Path):
        self.path = path.resolve(strict=True)
        self.key = str(self.path)

    def validate_state_path(self, path: Path) -> None:
        if path == self.path or (path.exists() and path.samefile(self.path)):
            raise ValueError("Session storage and analytical data must be separate files.")

    def connect(self):
        return open_readonly(self.path)

    def version_values(self) -> dict[str, str]:
        stat = self.path.stat()
        with closing(self.connect()) as conn:
            schema = conn.execute("SELECT sql FROM sqlite_schema ORDER BY name").fetchall()
        return {"schema": json.dumps(schema), "dataset": f"{stat.st_size}:{stat.st_mtime_ns}"}

    @staticmethod
    def query(conn, sql, max_rows, timeout_s, params=(), **bounds):
        try:
            return run_readonly_query(conn, sql, max_rows, timeout_s, params, **bounds)
        except sqlite3.Error as exc:
            raise QueryError(str(exc)) from exc

    @staticmethod
    def catalog_sql() -> str:
        return ("SELECT name FROM sqlite_master WHERE type IN ('table','view') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name")

    @staticmethod
    def columns_sql(table: str) -> tuple[str, tuple]:
        return "SELECT name, type FROM pragma_table_info(?)", (table,)

    @staticmethod
    def sample_sql(table: str) -> str:
        quoted = '"' + table.replace('"', '""') + '"'
        return f"SELECT * FROM {quoted} LIMIT 3"

    @staticmethod
    def schema_sql() -> str:
        return ("SELECT m.name AS table_name, p.name AS column_name, p.type AS data_type, "
                "p.pk AS primary_key_position FROM sqlite_master m "
                "JOIN pragma_table_info(m.name) p "
                "WHERE m.type IN ('table','view') AND m.name NOT LIKE 'sqlite_%' "
                "ORDER BY m.name, p.cid")

    @staticmethod
    def foreign_keys_sql() -> str:
        return ('SELECT m.name AS from_table, f.id AS constraint_id, f.seq AS position, '
                'f."from" AS from_column, f."table" AS to_table, f."to" AS to_column '
                'FROM sqlite_master m JOIN pragma_foreign_key_list(m.name) f '
                "WHERE m.type='table' AND m.name NOT LIKE 'sqlite_%' "
                'ORDER BY m.name, f.id, f.seq')

    @staticmethod
    def interrupt(conn) -> None:
        conn.interrupt()

    @staticmethod
    def close(conn) -> None:
        conn.close()

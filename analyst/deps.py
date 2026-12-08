"""Harness state injected into every tool call (the course's AgentDeps pattern).

Tools never open the DB themselves or read global config. They receive what they
need through `ctx.deps`. Later you add: current user, permission gate, event sink.
"""
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from analyst import config
from analyst.models import QueryRecord
from analyst.context_adapter import ConversationContext
from analyst.database import AnalyticalSource
from analyst.schema import SchemaCatalog


def ignore_event(kind: str, details: dict) -> None:
    pass


def ignore_query(record: QueryRecord) -> None:
    pass


@dataclass
class Deps:
    conn: Any  # Driver connection, used only by the analytical source adapter.
    source: AnalyticalSource
    max_rows: int = config.MAX_ROWS
    timeout_s: int = config.QUERY_TIMEOUT_S
    executed_queries: dict[str, str] = field(default_factory=dict)
    deadline: float | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    query_lock: threading.RLock = field(default_factory=threading.RLock)
    max_result_bytes: int = 32_768
    max_context_bytes: int = 262_144
    instruction_bytes: int = 0
    emit: Callable[[str, dict], None] = ignore_event
    record_query: Callable[[QueryRecord], None] = ignore_query
    context: ConversationContext | None = None
    schema_metadata: dict = field(default_factory=dict)
    schema: SchemaCatalog | None = None
    python: Any = None  # Per-run PythonAnalysis; absent for direct SQL-only agent use.

    def read(self, sql: str, params=(), max_rows=None, max_bytes=None):
        """Shared bounded read path for SQL tools and metadata inspection."""
        with self.query_lock:
            return self.source.query(
                self.conn, sql, self.max_rows if max_rows is None else max_rows,
                self.timeout_s, params, max_bytes=self.max_result_bytes if max_bytes is None else max_bytes,
                deadline=self.deadline, cancelled=self.cancelled,
            )

    def get_schema(self) -> SchemaCatalog:
        if self.schema is None:
            self.schema = SchemaCatalog.inspect(self.source, self.read, self.schema_metadata)
        return self.schema

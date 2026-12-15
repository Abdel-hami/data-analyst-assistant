"""Reusable deterministic models and runtime fixtures for offline tests."""

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from analyst.config import RunLimits
from analyst.runtime import Runtime


def response(name, arguments):
    return ModelResponse(
        parts=[ToolCallPart(name, arguments, tool_call_id=uuid4().hex)],
        usage=RequestUsage(input_tokens=100, output_tokens=20),
    )


def count_orders(messages, info):
    start = max(i for i, message in enumerate(messages) if any(
        isinstance(part, UserPromptPart) for part in message.parts
    ))
    turn = messages[start:]
    called = {part.tool_name for message in turn for part in message.parts
              if isinstance(part, ToolReturnPart)}
    if "list_tables" not in called:
        return response("list_tables", {})
    if "describe_table" not in called:
        return response("describe_table", {"table": "orders"})
    sql = "SELECT COUNT(*) FROM orders"
    if "run_sql" not in called:
        return response("run_sql", {"query": sql})
    return response(info.output_tools[0].name,
                    {"value": "3", "explanation": "Counted all orders.", "sql": sql})


class RuntimeFixture:
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.db_path, self.glossary_path, self.state_path = (
            root / "data.db", root / "glossary.md", root / "sessions.db"
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript("CREATE TABLE orders(id INTEGER); INSERT INTO orders VALUES(1),(2),(3);")
            conn.commit()
        self.glossary_path.write_text("Order count = COUNT(*) FROM orders.", encoding="utf-8")
        self.patch = patch.object(models, "ALLOW_MODEL_REQUESTS", False)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.runtime = self.make_runtime()
        self.session = self.runtime.store.create_session("Test conversation")

    def make_runtime(self, function=count_orders, **limit_overrides):
        return Runtime(
            db_path=self.db_path, glossary_path=self.glossary_path, state_path=self.state_path,
            limits=RunLimits(timeout_s=5, **limit_overrides), model=FunctionModel(function),
        )



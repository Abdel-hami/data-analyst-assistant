"""Offline regression checks. Run: python -m unittest discover -s tests -v."""

import io
import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai import ModelRetry, models
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel

from analyst import cli, config
from analyst.agent.factory import build_agent
from analyst.agent.deps import Deps
from analyst.sql.source import SQLiteSource
from analyst.errors import PolicyError
from analyst.sql.guardrails import open_readonly, run_readonly_query
from evals.run_evals import gold_answer
from evals.scoring import is_correct


class FixTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "data #1.db"
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript('''
                CREATE TABLE orders(id INTEGER);
                INSERT INTO orders VALUES (1), (2), (3);
                CREATE TABLE "odd""name"(value TEXT);
                INSERT INTO "odd""name" VALUES ('example');
                CREATE VIEW slow_view AS
                    WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t)
                    SELECT SUM(n) AS total FROM t;
            ''')
            conn.commit()
        self.deps = Deps(conn=open_readonly(self.path), source=SQLiteSource(self.path))
        self.ctx = SimpleNamespace(deps=self.deps, run_id="test-run")
        self.agent = build_agent(TestModel())

    def tearDown(self):
        self.deps.conn.close()
        self.directory.cleanup()

    def tool(self, name):
        return self.agent._function_toolset.tools[name].function

    def test_root_and_glossary_paths(self):
        self.assertEqual(config.ROOT, Path(__file__).resolve().parents[1])
        self.assertEqual(config.project_path("data/olist.db"), config.ROOT / "data/olist.db")
        self.assertTrue(config.Settings.from_env().glossary_path.is_file())

    def test_missing_or_empty_glossary_fails(self):
        path = Path(self.directory.name) / "glossary.md"
        settings = config.Settings.from_env().model_copy(update={"glossary_path": path})
        with self.assertRaises(FileNotFoundError):
            build_agent(TestModel(), settings=settings)
        path.write_text("   ", encoding="utf-8")
        with self.assertRaises(ValueError):
            build_agent(TestModel(), settings=settings)

    def test_query_row_cap_and_readonly_connection(self):
        _, rows, truncated = run_readonly_query(self.deps.conn, "SELECT * FROM orders", 2, 1)
        self.assertEqual(rows, [(1,), (2,)])
        self.assertTrue(truncated)
        with self.assertRaises(sqlite3.OperationalError):
            self.deps.conn.execute("DELETE FROM orders")

    def test_rejects_writes_and_multiple_statements(self):
        for sql in ("DELETE FROM orders", "SELECT 1; SELECT 2", "SELECT * INTO x FROM orders"):
            with self.subTest(sql=sql), self.assertRaises(PolicyError):
                run_readonly_query(self.deps.conn, sql, 100, 1)

    def test_query_timeout_does_not_break_next_query(self):
        with self.assertRaises(sqlite3.OperationalError):
            run_readonly_query(self.deps.conn, "SELECT * FROM slow_view", 100, 0.01)
        self.assertEqual(run_readonly_query(self.deps.conn, "SELECT 1", 100, 1)[1], [(1,)])

    def test_catalog_does_not_count_every_table(self):
        statements = []
        self.deps.conn.set_trace_callback(statements.append)
        result = self.tool("list_tables")(self.ctx)
        self.assertIn("orders", result)
        self.assertFalse(any("COUNT(" in sql.upper() for sql in statements))

    def test_schema_identifiers_and_catalog_limits(self):
        result = self.tool("describe_table")(self.ctx, 'odd"name')
        self.assertIn("value TEXT", result)
        self.assertIn("example", result)
        self.deps.max_rows = 1
        with self.assertRaises(ModelRetry):
            self.tool("describe_table")(self.ctx, "orders")

    def test_sample_reads_observe_timeout(self):
        self.deps.timeout_s = 0.01
        with self.assertRaises(ModelRetry):
            self.tool("describe_table")(self.ctx, "slow_view")

    def test_only_complete_queries_are_recorded(self):
        self.deps.max_rows = 1
        self.tool("run_sql")(self.ctx, "SELECT * FROM orders")
        self.assertEqual(self.deps.executed_queries, {})
        sql = "SELECT COUNT(*) FROM orders"
        self.tool("run_sql")(self.ctx, sql)
        self.assertEqual(self.deps.executed_queries, {sql: "test-run"})

    def test_query_errors_are_not_reported_as_policy_rejections(self):
        events = []
        self.deps.emit = lambda kind, details: events.append((kind, details))
        for sql, rejected in (("SELECT * FROM missing_table", False), ("DELETE FROM orders", True)):
            with self.subTest(sql=sql), self.assertRaises(ModelRetry):
                self.tool("run_sql")(self.ctx, sql)
            self.assertEqual(events[-1][0], "tool_failed")
            self.assertEqual(events[-1][1]["policy_rejection"], rejected)

    def test_counts_are_exact(self):
        self.assertTrue(is_correct("integer", "99441", "99441"))
        self.assertFalse(is_correct("integer", "99441", "99540"))
        self.assertFalse(is_correct("integer", "99441", "99441 orders"))
        self.assertFalse(is_correct("integer", "9007199254740993", "9007199254740992"))

    def test_numeric_tolerances_are_explicit(self):
        self.assertFalse(is_correct("number", "12.56", "12.57"))
        self.assertTrue(is_correct("number", "12.56", "12.57", absolute_tolerance=0.01))
        self.assertFalse(is_correct("number", "12.56", "12.58", absolute_tolerance=0.01))
        self.assertFalse(is_correct("number", "12.56", "NaN"))
        self.assertFalse(is_correct("number", "12.56", None))

    def test_reference_sql_requires_one_scalar(self):
        self.assertEqual(gold_answer(self.deps.conn, "SELECT COUNT(*) FROM orders"), "3")
        for sql in ("SELECT * FROM orders", "SELECT 1, 2", "SELECT id FROM orders WHERE 0"):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                gold_answer(self.deps.conn, sql)

    def test_cli_shuts_down_runtime_on_exit(self):
        from unittest.mock import AsyncMock, MagicMock
        runtime = MagicMock()
        runtime.shutdown = AsyncMock()
        runtime.store.create_session.return_value.id = "ses_test"
        with (patch.object(cli, "Runtime", return_value=runtime),
              patch("sys.argv", ["main.py"]), patch("builtins.input", side_effect=EOFError),
              redirect_stdout(io.StringIO())):
            cli.main()
        runtime.shutdown.assert_awaited_once()

    def test_agent_rejects_unexecuted_or_previous_run_sql(self):
        def fabricate(messages, info):
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
                "value": "3", "explanation": "Counted orders.", "sql": "SELECT COUNT(*) FROM orders"
            })])

        self.deps.executed_queries["SELECT COUNT(*) FROM orders"] = "previous-run"
        with patch.object(models, "ALLOW_MODEL_REQUESTS", False):
            with self.assertRaises(UnexpectedModelBehavior):
                asyncio.run(build_agent(FunctionModel(fabricate)).run("Count orders", deps=self.deps))

    def test_agent_accepts_executed_sql(self):
        sql = "SELECT COUNT(*) FROM orders"

        def respond(messages, info):
            queried = any(isinstance(p, ToolReturnPart) and p.tool_name == "run_sql"
                          for message in messages for p in message.parts)
            if not queried:
                return ModelResponse(parts=[ToolCallPart("run_sql", {"query": sql})])
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
                "value": "3", "explanation": "Counted orders.", "sql": sql
            })])

        with patch.object(models, "ALLOW_MODEL_REQUESTS", False):
            result = asyncio.run(build_agent(FunctionModel(respond)).run("Count orders", deps=self.deps))
        self.assertEqual(result.output.value, "3")
        self.assertEqual(result.output.sql, sql)

    def test_agent_can_request_clarification_without_fabricating_sql(self):
        def clarify(messages, info):
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
                "value": None, "explanation": "Which time period do you mean?", "sql": ""
            })])

        with patch.object(models, "ALLOW_MODEL_REQUESTS", False):
            result = asyncio.run(build_agent(FunctionModel(clarify)).run("Compare performance", deps=self.deps))
        self.assertIsNone(result.output.value)
        self.assertEqual(result.output.sql, "")


if __name__ == "__main__":
    unittest.main()

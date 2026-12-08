"""Offline lifecycle tests using real tools and deterministic Pydantic AI models."""

import asyncio
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from pydantic_ai import models
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from analyst.config import RunLimits
from analyst.errors import CapacityExceeded, NotFound, SessionBusy
from analyst.guardrails import open_readonly
from analyst.models import Usage
from analyst.runtime import Runtime
from evals.run_evals import evaluate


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


class RuntimeTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    async def test_success_has_usage_queries_versions_and_events(self):
        run = await self.runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(run.answer.value, "3")
        self.assertEqual(run.queries[0].rows, [[3]])
        self.assertEqual(run.answer.sql, run.queries[0].sql)
        self.assertEqual(run.usage.requests, 4)
        self.assertGreater(run.usage.input_tokens, 0)
        self.assertIsNone(run.usage.estimated_cost_usd)
        self.assertTrue({"prompt", "glossary", "schema", "dataset", "limits"} <= run.versions.keys())
        kinds = {event["kind"] for event in self.runtime.store.events(run.id)}
        self.assertTrue({"run_started", "model_request", "model_response", "tool_started",
                         "tool_completed", "query_completed", "run_finished"} <= kinds)

    async def test_sessions_resume_after_restart_and_stay_separate(self):
        first = await self.runtime.run_analysis(self.session.id, "First question")
        previous = json.loads(self.runtime.store.history(self.session.id))
        restored = self.make_runtime()
        second = await restored.run_analysis(self.session.id, "Follow-up question")
        self.assertEqual(second.status, "succeeded")
        self.assertGreater(len(json.loads(restored.store.history(self.session.id))), len(previous))
        another = restored.store.create_session("Separate conversation")
        self.assertEqual(restored.store.history(another.id), "[]")
        self.assertEqual(first.session_id, second.session_id)

    async def test_failure_has_safe_error_and_does_not_append_history(self):
        def broken(messages, info):
            raise RuntimeError("DO-NOT-EXPOSE-THIS-SECRET")
        runtime = self.make_runtime(broken)
        with self.assertLogs("analyst", level="INFO") as logs:
            run = await runtime.run_analysis(self.session.id, "Question")
        self.assertEqual(run.status, "failed")
        self.assertEqual(runtime.store.history(self.session.id), "[]")
        self.assertNotIn("DO-NOT-EXPOSE", "\n".join(logs.output))
        self.assertNotIn("DO-NOT-EXPOSE", json.dumps(runtime.store.events(run.id)))

    async def test_telemetry_failures_preserve_success_and_saved_history(self):
        for sinks in [("logger",), ("event_store",), ("logger", "event_store")]:
            with self.subTest(sinks=sinks):
                runtime = self.make_runtime()
                session = runtime.store.create_session("Telemetry outage")
                with ExitStack() as stack:
                    if "logger" in sinks:
                        stack.enter_context(patch(
                            "analyst.runtime.log_event",
                            side_effect=RuntimeError("DO-NOT-EXPOSE-LOGGER-SECRET"),
                        ))
                    if "event_store" in sinks:
                        stack.enter_context(patch.object(
                            runtime.store, "event",
                            side_effect=sqlite3.OperationalError("DO-NOT-EXPOSE-STORE-SECRET"),
                        ))
                    if "logger" not in sinks:
                        logs = stack.enter_context(self.assertLogs("analyst", level="INFO"))
                    run = await runtime.run_analysis(session.id, "Count orders")

                self.assertEqual(run.status, "succeeded")
                self.assertEqual(run.answer.value, "3")
                self.assertEqual(run.queries[0].rows, [[3]])
                self.assertNotEqual(runtime.store.history(session.id), "[]")
                self.assertFalse(runtime._tasks)
                if "event_store" not in sinks:
                    events = runtime.store.events(run.id)
                    self.assertTrue(any(
                        event["kind"] == "telemetry_failed"
                        and event["details"]["sink"] == "logger" for event in events
                    ))
                    self.assertNotIn("DO-NOT-EXPOSE", json.dumps(events))
                elif "logger" not in sinks:
                    self.assertIn("telemetry_failed", "\n".join(logs.output))
                    self.assertNotIn("DO-NOT-EXPOSE", "\n".join(logs.output))

                again = await runtime.run_analysis(session.id, "Count again")
                self.assertEqual(again.status, "succeeded")

    async def test_telemetry_outage_does_not_mask_analysis_failure(self):
        def broken(messages, info):
            raise ValueError("DO-NOT-EXPOSE-MODEL-SECRET")
        runtime = self.make_runtime(broken)
        with (patch("analyst.runtime.log_event", side_effect=RuntimeError("Logger unavailable")),
              patch.object(runtime.store, "event", side_effect=sqlite3.OperationalError("Unavailable"))):
            run = await runtime.run_analysis(self.session.id, "Question")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_code, "analysis_failed")
        self.assertIsNone(run.answer)
        self.assertEqual(runtime.store.history(self.session.id), "[]")
        self.assertFalse(runtime._tasks)

    async def test_core_persistence_failure_is_not_silently_ignored(self):
        with patch.object(self.runtime.store, "finish_run",
                          side_effect=sqlite3.OperationalError("Could not commit run")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "Could not commit run"):
                await self.runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(self.runtime.store.history(self.session.id), "[]")
        self.assertFalse(self.runtime._tasks)

    async def test_each_usage_budget_is_enforced(self):
        for field, value in [("model_requests", 1), ("tool_calls", 1), ("input_tokens", 1),
                             ("output_tokens", 1), ("request_tokens", 1), ("context_bytes", 1024)]:
            with self.subTest(field=field):
                runtime = self.make_runtime(**{field: value})
                session = runtime.store.create_session(field)
                run = await runtime.run_analysis(session.id, "Count orders")
                self.assertEqual(run.status, "budget_exceeded")
                self.assertEqual(runtime.store.history(session.id), "[]")

    async def test_timeout_during_sql_closes_connections(self):
        def infinite(messages, info):
            return response("run_sql", {"query":
                "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t) SELECT SUM(n) FROM t"})
        runtime = self.make_runtime(infinite)
        runtime.limits = runtime.limits.model_copy(update={"timeout_s": 0.08, "query_timeout_s": 1})
        connections = []
        def track(path):
            conn = open_readonly(path)
            connections.append(conn)
            return conn
        with patch("analyst.database.open_readonly", side_effect=track):
            run = await asyncio.wait_for(runtime.run_analysis(self.session.id, "Run query"), 2)
        self.assertEqual(run.status, "timed_out")
        for conn in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        self.assertEqual(runtime.store.history(self.session.id), "[]")

    async def test_api_cancellation_is_persisted_and_session_is_reusable(self):
        entered = asyncio.Event()
        async def slow(messages, info):
            entered.set()
            await asyncio.sleep(20)
        runtime = self.make_runtime(slow)
        task = asyncio.create_task(runtime.run_analysis(self.session.id, "Question"))
        await asyncio.wait_for(entered.wait(), 2)
        run_id = runtime.store.list_runs(self.session.id)[0].id
        runtime.store.request_cancel(run_id)
        run = await asyncio.wait_for(task, 2)
        self.assertEqual(run.status, "cancelled")
        self.assertEqual(runtime.store.history(self.session.id), "[]")
        again = await self.runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(again.status, "succeeded")

    async def test_parent_cancellation_and_shutdown_release_runs(self):
        entered = asyncio.Event()
        async def slow(messages, info):
            entered.set()
            await asyncio.sleep(20)
        runtime = self.make_runtime(slow)
        task = asyncio.create_task(runtime.run_analysis(self.session.id, "Question"))
        await asyncio.wait_for(entered.wait(), 2)
        await runtime.shutdown()
        self.assertTrue(task.cancelled())
        self.assertEqual(runtime.store.list_runs(self.session.id)[0].status, "cancelled")

    async def test_two_workers_cannot_overwrite_one_session(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(messages, info):
            entered.set()
            await release.wait()
            return response(info.output_tools[0].name,
                            {"value": None, "explanation": "Cannot answer.", "sql": ""})
        runtime = self.make_runtime(slow)
        task = asyncio.create_task(runtime.run_analysis(self.session.id, "Question"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with self.assertRaises(SessionBusy):
                await self.runtime.run_analysis(self.session.id, "Other question")
        finally:
            release.set()
            await task

    async def test_global_active_run_cap(self):
        entered = asyncio.Event()
        async def slow(messages, info):
            entered.set()
            await asyncio.sleep(20)
        runtime = self.make_runtime(slow, active_runs=1)
        task = asyncio.create_task(runtime.run_analysis(self.session.id, "Question"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            another = runtime.store.create_session("Another session")
            with self.assertRaises(CapacityExceeded):
                await runtime.run_analysis(another.id, "Question")
        finally:
            await runtime.shutdown()
        self.assertTrue(task.cancelled())

    async def test_evaluations_use_runtime_and_isolated_sessions(self):
        cases = [{"id": "count", "type": "integer", "question": "Count orders",
                  "gold_sql": "SELECT COUNT(*) FROM orders"}]
        with redirect_stdout(io.StringIO()):
            report = await evaluate(self.runtime, cases)
        self.assertEqual(report["score"], 1)
        self.assertEqual(report["cases"][0]["run"]["status"], "succeeded")
        self.assertNotEqual(report["cases"][0]["run"]["session_id"], self.session.id)

    async def test_result_byte_budget_does_not_accept_partial_answer(self):
        def huge(messages, info):
            return response("run_sql", {"query": "SELECT printf('%05000d', 1)"})
        runtime = self.make_runtime(huge, result_bytes=1024, model_requests=2)
        run = await runtime.run_analysis(self.session.id, "Large result")
        self.assertEqual(run.status, "budget_exceeded")
        self.assertTrue(run.queries[0].truncated)
        self.assertEqual(run.queries[0].rows, [])

    async def test_estimated_cost_uses_explicit_prices(self):
        runtime = self.make_runtime(input_price_per_million=1, output_price_per_million=2)
        run = await runtime.run_analysis(self.session.id, "Count orders")
        self.assertAlmostEqual(run.usage.estimated_cost_usd, (400 + 2 * 80) / 1_000_000)

    async def test_policy_rejections_are_visible_in_events(self):
        def write(messages, info):
            return response("run_sql", {"query": "DELETE FROM orders"})
        runtime = self.make_runtime(write, model_requests=2)
        run = await runtime.run_analysis(self.session.id, "Delete orders")
        events = runtime.store.events(run.id)
        self.assertTrue(any(event["details"].get("policy_rejection") for event in events))
        with closing(open_readonly(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 3)

    async def test_completed_response_cannot_commit_after_cancel_request(self):
        store = self.runtime.store
        run_id = store.begin_run(self.session.id, "Question", {}, 5, 4)
        store.request_cancel(run_id)
        status = store.finish_run(run_id, "succeeded", Usage(), 1, history_json='["late"]')
        self.assertEqual(status, "cancelled")
        self.assertEqual(store.history(self.session.id), "[]")


class StoreTests(RuntimeFixture, unittest.TestCase):
    def test_source_and_session_database_must_differ(self):
        with self.assertRaises(ValueError):
            Runtime(db_path=self.db_path, glossary_path=self.glossary_path, state_path=self.db_path)
        with closing(open_readonly(self.db_path)) as conn:
            self.assertIsNone(conn.execute(
                "SELECT name FROM sqlite_master WHERE name='sessions'"
            ).fetchone())

    def test_expired_run_is_recovered_and_stale_worker_cannot_write(self):
        store = self.runtime.store
        old = store.begin_run(self.session.id, "old", {}, 1, 4)
        with store.connect() as conn:
            conn.execute("UPDATE runs SET expires_at='2000-01-01' WHERE id=?", (old,))
        new = store.begin_run(self.session.id, "new", {}, 1, 4)
        store.finish_run(old, "succeeded", Usage(), 1, history_json='["stale"]')
        self.assertEqual(store.get_run(old).status, "interrupted")
        self.assertEqual(store.history(self.session.id), "[]")
        store.finish_run(new, "failed", Usage(), 1)

    def test_sessions_remain_bound_to_their_source(self):
        other = self.db_path.with_name("other.db")
        with closing(sqlite3.connect(other)) as conn:
            conn.execute("CREATE TABLE other_data(id)")
        runtime = Runtime(db_path=other, state_path=self.state_path,
                          glossary_path=self.glossary_path)
        with self.assertRaises(NotFound):
            runtime.store.get_session(self.session.id)
        self.assertEqual(runtime.store.list_sessions(), [])

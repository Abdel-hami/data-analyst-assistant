"""Offline context-policy checks and real runtime/tool integration."""

import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from pydantic_ai.messages import (
    ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart,
    ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

from analyst.context.policy import ContextBuilder, ContextSettings, Turn
from analyst.context.messages import ConversationContext, message_bytes
from analyst.sql.source import SQLiteSource
from analyst.runtime import Runtime
from tests.support import RuntimeFixture, count_orders, response


def archived_turn(index, question=None, payload="x" * 2000):
    run_id = f"run_{index}"
    sql = "SELECT COUNT(*) FROM orders"
    return [
        ModelRequest(parts=[UserPromptPart(question or f"Count orders {index}")],
                     instructions="OLD INSTRUCTIONS", run_id=run_id),
        ModelResponse(parts=[ToolCallPart("run_sql", {"query": sql}, f"q{index}")], run_id=run_id),
        ModelRequest(parts=[ToolReturnPart("run_sql", payload, f"q{index}")], run_id=run_id),
        ModelResponse(parts=[ToolCallPart("final_result", {
            "value": "3", "explanation": "Counted orders.", "sql": sql,
        }, f"a{index}")], run_id=run_id),
        ModelRequest(parts=[ToolReturnPart("final_result", "Processed", f"a{index}")], run_id=run_id),
    ]


def assert_pairs(test, messages):
    pending = set()
    for message in messages:
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                pending.add(part.tool_call_id)
            elif isinstance(part, ToolReturnPart):
                test.assertIn(part.tool_call_id, pending)
                pending.remove(part.tool_call_id)
    test.assertFalse(pending)


class ContextTests(unittest.TestCase):
    def test_short_context_keeps_whole_history_and_live_turn(self):
        history = archived_turn(1)
        original = deepcopy(history)
        current = ModelRequest(parts=[UserPromptPart("And in 2017?")], run_id="current")
        context = ConversationContext(history, "And in 2017?", "current", ContextSettings())
        messages, stats = context.prepare(history + [current], 20000)
        self.assertEqual(stats["recent_turns"], 1)
        self.assertEqual(stats["summarized_turns"], 0)
        self.assertEqual(history, original)
        self.assertEqual(messages[-1], current)
        self.assertTrue(all(m.instructions is None for m in messages[:-1] if isinstance(m, ModelRequest)))
        assert_pairs(self, messages)

    def test_long_history_summarizes_old_turns_without_splitting_tool_pairs(self):
        history = sum((archived_turn(i) for i in range(10)), [])
        current = archived_turn("current", "Repeat the original count", payload="live result")
        context = ConversationContext(history, "Repeat the original count", "run_current",
                                      ContextSettings(history_bytes=7000, recent_turns=1, summary_bytes=3000))
        selected, stats = context.prepare(history + current, 12000)
        self.assertEqual(stats["archive_turns"], 10)
        self.assertEqual(stats["recent_turns"], 1)
        self.assertGreater(stats["summarized_turns"], 0)
        self.assertLess(message_bytes(selected), message_bytes(history + current))
        self.assertEqual(selected[-len(current):], current)
        assert_pairs(self, selected)
        # First-turn instructions and source SQL remain as exact extracts.
        notes = "\n".join(p.content for m in selected for p in m.parts if isinstance(p, TextPart))
        self.assertIn('"turn_id":"run_0"', notes)
        self.assertIn("SELECT COUNT(*) FROM orders", notes)

    def test_live_turn_is_never_trimmed_even_when_it_exceeds_budget(self):
        history = archived_turn(0)
        current = archived_turn("current", payload="L" * 10000)
        context = ConversationContext(history, "Count", "run_current", ContextSettings(history_bytes=1024))
        selected, _ = context.prepare(history + current, 500)
        self.assertEqual(selected[-len(current):], current)
        self.assertGreater(message_bytes(selected), 500)  # Runtime must reject before calling a model.

    def test_recall_is_relevant_bounded_and_session_scoped(self):
        history = archived_turn(0, "Delivered revenue in 2017") + archived_turn(1, "Freight in 2018")
        context = ConversationContext(history, "Repeat", "current", ContextSettings())
        result = context.recall("delivered revenue 2017", 1024)
        self.assertLessEqual(len(result.encode()), 1024)
        found = json.loads(result)
        self.assertEqual(found["turns"][0]["question"], "Delivered revenue in 2017")
        isolated = ConversationContext([], "Repeat", "other", ContextSettings())
        self.assertEqual(json.loads(isolated.recall("revenue", 1024))["turns"], [])
        with self.assertRaises(ValueError):
            context.recall(" ", 1024)

    def test_explicit_full_history_mode_and_settings_validation(self):
        turns = [Turn(str(i), "question", "answer", "sql", 5000) for i in range(10)]
        plan = ContextBuilder(ContextSettings(enabled=False)).build(turns, "question", 1024)
        self.assertEqual(len(plan.recent_ids), 10)
        with patch.dict("os.environ", {"CONTEXT_ENABLED": "false", "CONTEXT_RECENT_TURNS": "2"}):
            settings = ContextSettings.from_env()
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.recent_turns, 2)
        with self.assertRaises(ValueError):
            ContextSettings(history_bytes=0)


class ContextRuntimeTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    def configured_runtime(self, settings, function=count_orders, **kwargs):
        return Runtime(db_path=self.db_path, glossary_path=self.glossary_path, state_path=self.state_path,
                       context_settings=settings, model=FunctionModel(function), **kwargs)

    async def test_compaction_preserves_archive_across_restart_and_every_request(self):
        seen = []
        def inspect(messages, info):
            seen.append(deepcopy(messages))
            return count_orders(messages, info)
        settings = ContextSettings(history_bytes=3500, summary_bytes=1500, recent_turns=1)
        runtime = self.configured_runtime(settings, inspect)
        previous = []
        for index in range(6):
            run = await runtime.run_analysis(self.session.id, f"Count orders, question {index}")
            self.assertEqual(run.status, "succeeded")
            stored = json.loads(runtime.store.history(self.session.id))
            self.assertEqual(stored[:len(previous)], previous)
            previous = stored
        user_questions = [p.content for m in ModelMessagesTypeAdapter.validate_json(json.dumps(previous))
                          for p in m.parts if isinstance(p, UserPromptPart)]
        self.assertEqual(len(user_questions), 6)
        self.assertFalse(any("archived conversation notes" in q for q in user_questions))
        events = runtime.store.events(run.id)
        prepared = [e["details"] for e in events if e["kind"] == "context_prepared"]
        self.assertEqual(len(prepared), 4)
        self.assertTrue(all(e["archive_turns"] == 5 for e in prepared))
        self.assertTrue(all(e["summarized_turns"] > 0 for e in prepared))
        for messages in seen:
            assert_pairs(self, messages)
        restarted = self.configured_runtime(settings)
        followup = await restarted.run_analysis(self.session.id, "Count again")
        self.assertEqual(followup.status, "succeeded")
        self.assertEqual(json.loads(restarted.store.history(self.session.id))[:len(previous)], previous)

    async def test_history_larger_than_hard_budget_can_be_compacted(self):
        history = sum((archived_turn(i, payload="x" * 30000) for i in range(3)), [])
        with self.runtime.store.connect() as conn:
            conn.execute("UPDATE sessions SET history_json=? WHERE id=?",
                         (ModelMessagesTypeAdapter.dump_json(history).decode(), self.session.id))
        runtime = self.configured_runtime(ContextSettings(history_bytes=3500, recent_turns=0))
        runtime.limits = runtime.limits.model_copy(update={"context_bytes": 16000})
        run = await runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(ModelMessagesTypeAdapter.validate_json(runtime.store.history(self.session.id))[:len(history)], history)
        raw = self.configured_runtime(ContextSettings(enabled=False))
        raw.limits = runtime.limits
        failed = await raw.run_analysis(self.session.id, "Count orders again")
        self.assertEqual(failed.status, "budget_exceeded")
        self.assertEqual(failed.usage.requests, 0)
        self.assertNotEqual(run.versions["context"], failed.versions["context"])

    async def test_recall_tool_works_after_restart_and_does_not_grant_query_provenance(self):
        await self.runtime.run_analysis(self.session.id, "Count delivered orders in 2017")
        def recalling(messages, info):
            recent = messages[-1].parts
            if any(isinstance(p, UserPromptPart) and p.content == "Recall year" for p in recent):
                return response("recall_history", {"query": "delivered 2017"})
            recalls = [p for m in messages for p in m.parts
                       if isinstance(p, ToolReturnPart) and p.tool_name == "recall_history"]
            self.assertTrue(recalls)
            self.assertIn("2017", recalls[-1].content)
            # Citing historical SQL without executing it must still fail validation.
            return response(info.output_tools[0].name, {
                "value": "3", "explanation": "Remembered count.", "sql": "SELECT COUNT(*) FROM orders",
            })
        runtime = self.configured_runtime(ContextSettings(), recalling)
        before = runtime.store.history(self.session.id)
        run = await runtime.run_analysis(self.session.id, "Recall year")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_code, "invalid_output")
        self.assertEqual(runtime.store.history(self.session.id), before)

    async def test_runtime_accepts_storage_and_source_adapters(self):
        class Source(SQLiteSource):
            dialect = "SQLite test adapter"
            def query(self, *args, **kwargs):
                calls.append("query")
                return super().query(*args, **kwargs)
        calls = []
        source = Source(self.db_path)
        runtime = Runtime(source=source, store=self.runtime.store, glossary_path=self.glossary_path,
                          state_path=self.state_path, model=FunctionModel(count_orders))
        self.assertIs(runtime.store, self.runtime.store)
        run = await runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(run.status, "succeeded")
        self.assertGreater(len(calls), 0)


if __name__ == "__main__":
    unittest.main()

"""The chat stream exposes public activity while preserving runtime validation."""

import asyncio
import json
import unittest

from fastapi.testclient import TestClient
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.messages import ToolReturnPart

from analyst.api import create_app
from analyst.models import Usage
from analyst.streaming import analysis_events
from tests.support import RuntimeFixture, count_orders, response


def streamed(function):
    async def model(messages, info):
        part = function(messages, info).parts[0]
        yield {0: DeltaToolCall(name=part.tool_name, json_args="", tool_call_id=part.tool_call_id)}
        payload = part.args_as_json_str()
        for offset in range(0, len(payload), 6):
            yield {0: DeltaToolCall(json_args=payload[offset:offset + 6])}
            await asyncio.sleep(0)
    return FunctionModel(function, stream_function=model)


def frames(text):
    return [(frame.splitlines()[0].removeprefix("event: "), json.loads(frame.split("data: ", 1)[1]))
            for frame in text.strip().split("\n\n") if frame.startswith("event:")]


class StreamingApiTests(RuntimeFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.runtime.model = streamed(count_orders)
        self.client = self.enterContext(TestClient(create_app(self.runtime)))

    def ask(self):
        return self.client.post(f"/sessions/{self.session.id}/messages/stream", json={"question": "Count orders"})

    def test_public_stream_has_real_activity_and_no_internal_trace_or_previews(self):
        result = self.ask()
        self.assertTrue(result.headers["content-type"].startswith("text/event-stream"))
        events = frames(result.text)
        self.assertEqual({kind for kind, _ in events}, {"started", "activity", "query", "answer", "result"})
        activities = [data for kind, data in events if kind == "activity"]
        self.assertEqual([data["tool"] for data in activities if data["state"] == "loading"],
                         ["list_tables", "describe_table", "run_sql"])
        self.assertGreater(len([1 for kind, _ in events if kind == "answer"]), 1)
        final = events[-1][1]
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["answer"]["value"], "3")
        self.assertEqual(set(final["queries"][0]), {"id", "sql"})
        for hidden in ("duration_ms", "context_bytes", "model_request", "tool_call_id", "input_tokens", '"rows"'):
            self.assertNotIn(hidden, result.text)
        saved = self.runtime.get_run(final["id"])
        self.assertEqual(saved.queries[0].rows, [[3]])
        self.assertEqual(saved.usage.requests, 4)
        self.assertTrue(self.runtime.store.history(self.session.id))

    def test_rejected_draft_is_retracted_and_existing_sql_validator_still_runs(self):
        first = True
        def retry(messages, info):
            nonlocal first
            if first:
                first = False
                return response(info.output_tools[0].name, {
                    "value": "999", "sql": "SELECT 999", "explanation": "Unverified answer.",
                })
            return count_orders(messages, info)
        self.runtime.model = streamed(retry)
        events = frames(self.ask().text)
        texts = [data["explanation"] for kind, data in events if kind == "answer"]
        self.assertIn("Unverified answer.", texts)
        rejected = texts.index("Unverified answer.")
        self.assertEqual(texts[rejected + 1], "")
        self.assertEqual(events[-1][1]["answer"]["value"], "3")
        self.assertEqual(events[-1][1]["queries"][0]["sql"], "SELECT COUNT(*) FROM orders")

    def test_invalid_question_missing_session_and_busy_session(self):
        self.assertEqual(self.client.post("/sessions/missing/messages/stream", json={"question": "Count"}).status_code, 404)
        self.assertEqual(self.client.post(f"/sessions/{self.session.id}/messages/stream", json={"question": " "}).status_code, 422)
        run_id = self.runtime.store.begin_run(self.session.id, "Busy", {}, 5, 4)
        try:
            events = frames(self.ask().text)
            self.assertEqual(events[-1][0], "error")
        finally:
            self.runtime.store.finish_run(run_id, "cancelled", Usage(), 1)

    def test_failed_validation_never_returns_an_answer(self):
        def invalid(messages, info):
            return response(info.output_tools[0].name, {"value": "999", "explanation": "Incorrect.", "sql": "SELECT 999"})
        self.runtime.model = streamed(invalid)
        final = frames(self.ask().text)[-1][1]
        self.assertEqual(final["status"], "failed")
        self.assertIsNone(final["answer"])
        self.assertEqual(self.runtime.store.history(self.session.id), "[]")

    def test_python_stream_announces_only_saved_charts_and_preserves_artifacts(self):
        from tests.test_python_analysis import FakeExecutor
        def python_model(messages, info):
            results = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
            exports = [part for part in results if part.tool_name == "run_sql"]
            sql = "SELECT id FROM orders ORDER BY id"
            if not exports:
                return response("run_sql", {"query": sql, "export": True})
            dataset = json.loads(exports[-1].content)["id"]
            executions = [part.content for part in results if part.tool_name == "execute_python"]
            if not executions:
                return response("execute_python", {"code": "print(df.describe()); plt.show()", "dataset_ids": [dataset]})
            execution = executions[-1]
            return response(info.output_tools[0].name, {
                "value": "6", "explanation": "Analyzed the exported orders.", "sql": sql,
                "execution_ids": [execution["id"]], "artifact_ids": [dataset] + execution["artifact_ids"],
            })
        self.runtime.model = streamed(python_model)
        self.runtime.executor_factory = FakeExecutor
        events = frames(self.ask().text)
        activities = [data for kind, data in events if kind == "activity"]
        self.assertIn({"tool": "execute_python", "state": "loading"}, activities)
        self.assertIn({"tool": "execute_python", "state": "completed"}, activities)
        self.assertIn({"tool": "visualization", "state": "completed"}, activities)
        final = events[-1][1]
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(len(final["charts"]), 1)
        saved = self.runtime.get_run(final["id"])
        self.assertEqual({artifact.kind for artifact in saved.artifacts}, {"dataset", "chart"})
        chart = final["charts"][0]
        self.assertEqual(self.client.get(f"/sessions/{self.session.id}/artifacts/{chart['id']}").headers["content-type"], "image/png")


class StreamingRuntimeTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    async def test_events_arrive_before_completion_and_disconnect_cancels(self):
        blocked = asyncio.Event()
        async def waiting(messages, info):
            yield {0: DeltaToolCall(name="run_sql", json_args='{"query": "SELECT COUNT(*) FROM orders"}')}
            await blocked.wait()
        self.runtime.model = FunctionModel(stream_function=waiting)
        stream = analysis_events(self.runtime, self.session.id, "Count orders")
        kind, data = frames(await anext(stream))[0]
        self.assertEqual(kind, "started")
        self.assertEqual(self.runtime.get_run(data["run_id"]).status, "running")
        await stream.aclose()
        self.assertEqual(self.runtime.get_run(data["run_id"]).status, "cancelled")
        run = self.runtime.store.begin_run(self.session.id, "Next question", {}, 5, 4)
        self.runtime.store.finish_run(run, "cancelled", Usage(), 1)

    async def test_ui_delivery_failure_does_not_break_persistence(self):
        self.runtime.model = streamed(count_orders)
        def disconnected(kind, data):
            raise RuntimeError("UI unavailable")
        run = await self.runtime.run_analysis(self.session.id, "Count orders", on_event=disconnected)
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(run.answer.value, "3")

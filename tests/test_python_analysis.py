"""Offline Python/data/artifact integration. Generated Python never runs on the host."""

import asyncio
import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pandas as pd
from fastapi.testclient import TestClient
from pydantic_ai.messages import ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from analyst.api import create_app
from analyst.persistence.artifacts import ArtifactStore
from analyst.config import PythonLimits, RunLimits
from analyst.python.datasets import export_dataset
from analyst.errors import NotFound
from analyst.errors import PolicyError
from analyst.python.executor import E2BExecutor, ExecutionResult, OutputFile
from analyst.runtime import Runtime
from analyst.ids import new_id
from tests.support import RuntimeFixture, response

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
)
SQL = "SELECT id FROM orders ORDER BY id"


class FakeExecutor:
    def __init__(self, limits, run_id):
        self.sandbox_id, self.template_id = "fake-sandbox", "fake-template"
        self.uploaded = {}
        self.closed = False
        self.calls = 0
        self.behavior = "success"
        self.entered = asyncio.Event()

    async def upload(self, dataset_id, body):
        self.uploaded[dataset_id] = body

    async def execute(self, code, dataset_ids, timeout_s):
        self.calls += 1
        self.entered.set()
        if self.behavior == "wait":
            await asyncio.Event().wait()
        if self.behavior == "error" and self.calls == 1:
            return ExecutionResult(error="NameError: fix the variable")
        if self.behavior == "html":
            return ExecutionResult(
                files=[OutputFile("unsafe.html", b"<script>bad()</script>")]
            )
        frame = pd.read_json(
            io.StringIO(self.uploaded[dataset_ids[0]].decode()), orient="table"
        )
        return ExecutionResult(
            stdout=f"rows={len(frame)}; total={frame['id'].sum()}",
            files=[OutputFile("plot.png", PNG)],
        )

    async def close(self):
        self.closed = True


class DataArtifactTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ArtifactStore(Path(directory.name))
        self.session, self.run = new_id("ses"), new_id("run")

    def test_export_executes_once_preserves_types_and_keeps_preview_separate(self):
        calls, queries = [], []

        def read(sql, **kwargs):
            calls.append(sql)
            return ["key", "amount"], [("001", None), ("002", 3.5)], False

        artifact = export_dataset(
            read,
            self.store,
            self.session,
            self.run,
            "SELECT example",
            {},
            PythonLimits(),
            1,
            queries.append,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(queries[0].rows), 1)
        self.assertTrue(queries[0].truncated)
        self.assertEqual(queries[0].dataset_id, artifact.id)
        _, body = self.store.read(self.session, artifact.id, 10000)
        frame = pd.read_json(io.StringIO(body.decode()), orient="table")
        self.assertEqual(frame["key"].tolist(), ["001", "002"])
        self.assertEqual(frame["amount"].isna().sum(), 1)
        self.assertEqual(artifact.metadata["rows"], 2)
        self.assertTrue(artifact.metadata["complete"])

    def test_large_cells_are_excluded_from_preview_but_preserved_in_dataset(self):
        queries = []
        artifact = export_dataset(
            lambda *a, **k: (["description"], [("x" * 2000,)], False),
            self.store,
            self.session,
            self.run,
            "SELECT example",
            {},
            PythonLimits(),
            5,
            queries.append,
            preview_bytes=1024,
        )
        self.assertEqual(queries[0].rows, [])
        self.assertTrue(queries[0].truncated)
        self.assertEqual(artifact.metadata["preview"], [])
        self.assertEqual(artifact.metadata["rows"], 1)
        _, body = self.store.read(self.session, artifact.id, 10_000)
        self.assertIn("x" * 2000, body.decode())

    def test_partial_exports_and_duplicate_columns_are_rejected(self):
        for columns, truncated in ((["id"], True), (["id", "id"], False)):
            with self.subTest(columns=columns), self.assertRaises(PolicyError):
                export_dataset(
                    lambda *a, **k: (columns, [], truncated),
                    self.store,
                    self.session,
                    self.run,
                    "SELECT example",
                    {},
                    PythonLimits(),
                    1,
                    lambda q: None,
                )
        self.assertEqual(self.store.list_run(self.session, self.run), ([], []))

    def test_artifacts_cannot_cross_sessions_or_escape_directories(self):
        artifact = self.store.save(
            self.session, self.run, "dataset", "data.json", "application/json", b"{}"
        )
        with self.assertRaises(NotFound):
            self.store.get(new_id("ses"), artifact.id)
        for bad in ("../secret", "art_../../secret", "/etc/passwd"):
            with self.subTest(bad=bad), self.assertRaises(NotFound):
                self.store.get(self.session, bad)
        _, path = self.store.get(self.session, artifact.id)
        path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.store.read(self.session, artifact.id, 1000)


class PythonRuntimeTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    def configured(
        self, behavior="success", limits=None, previous_dataset=None, forge=False
    ):
        self.backends = []

        def factory(limits, run_id):
            backend = FakeExecutor(limits, run_id)
            backend.behavior = behavior
            self.backends.append(backend)
            return backend

        def model(messages, info):
            start = max(
                i
                for i, m in enumerate(messages)
                if any(isinstance(p, UserPromptPart) for p in m.parts)
            )
            returns = [
                p
                for m in messages[start:]
                for p in m.parts
                if isinstance(p, ToolReturnPart)
            ]
            sql_results = [p for p in returns if p.tool_name == "run_sql"]
            if previous_dataset is None and not sql_results:
                return response("run_sql", {"query": SQL, "export": True})
            dataset = previous_dataset or json.loads(sql_results[-1].content)["id"]
            executions = [p.content for p in returns if p.tool_name == "execute_python"]
            if not executions or executions[-1]["status"] != "succeeded":
                return response(
                    "execute_python",
                    {
                        "code": "print(df.describe()); plt.show()",
                        "dataset_ids": [dataset],
                    },
                )
            execution = executions[-1]
            return response(
                info.output_tools[0].name,
                {
                    "value": "6",
                    "explanation": "Total from Python over the complete exported data.",
                    "sql": SQL if previous_dataset is None else "",
                    "execution_ids": ["py_fabricated" if forge else execution["id"]],
                    "artifact_ids": [dataset] + execution["artifact_ids"],
                },
            )

        return Runtime(
            db_path=self.db_path,
            glossary_path=self.glossary_path,
            state_path=self.state_path,
            limits=RunLimits(timeout_s=5, max_rows=2),
            python_limits=limits or PythonLimits(),
            executor_factory=factory,
            model=FunctionModel(model),
        )

    async def test_export_python_chart_provenance_and_durable_records(self):
        runtime = self.configured()
        run = await runtime.run_analysis(self.session.id, "Plot and summarize orders")
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(run.usage.requests, 3)
        self.assertEqual(len(run.queries), 1)
        self.assertTrue(
            run.queries[0].truncated
        )  # Only stored preview; dataset is complete.
        self.assertEqual(len(run.queries[0].rows), 2)
        self.assertEqual(run.artifacts[0].session_id, self.session.id)
        self.assertEqual({a.kind for a in run.artifacts}, {"dataset", "chart"})
        self.assertEqual(run.python_executions[0].stdout, "rows=3; total=6")
        self.assertTrue(self.backends[0].closed)
        restored = runtime.get_run(run.id)
        self.assertEqual(
            restored.python_executions[0].code, "print(df.describe()); plt.show()"
        )
        with self.assertRaises(ValueError):
            runtime.artifacts.read(self.session.id, run.artifacts[0].id, 1)

    async def test_program_error_can_be_repaired_with_same_sandbox(self):
        runtime = self.configured("error")
        run = await runtime.run_analysis(self.session.id, "Analyze orders")
        self.assertEqual(run.status, "succeeded")
        self.assertEqual([e.status for e in run.python_executions].count("failed"), 1)
        self.assertEqual(
            [e.status for e in run.python_executions].count("succeeded"), 1
        )
        self.assertEqual(len(self.backends), 1)
        successful = next(e for e in run.python_executions if e.status == "succeeded")
        self.assertEqual(len(successful.previous_execution_ids), 1)
        self.assertTrue(self.backends[0].closed)

    async def test_timeout_terminates_run_and_closes_sandbox(self):
        runtime = self.configured("wait", limits=PythonLimits(timeout_s=0.02))
        run = await runtime.run_analysis(self.session.id, "Analyze orders")
        self.assertEqual(run.status, "timed_out")
        self.assertEqual(run.python_executions[0].status, "timed_out")
        self.assertTrue(self.backends[0].closed)

    async def test_python_call_budget_is_enforced(self):
        runtime = self.configured("error", limits=PythonLimits(calls=1))
        run = await runtime.run_analysis(self.session.id, "Analyze orders")
        self.assertEqual(run.status, "budget_exceeded")
        self.assertEqual(self.backends[0].calls, 1)
        self.assertTrue(self.backends[0].closed)

    async def test_unsupported_output_is_not_published_or_accepted_as_evidence(self):
        runtime = self.configured("html", limits=PythonLimits(calls=1))
        run = await runtime.run_analysis(self.session.id, "Analyze orders")
        self.assertEqual(run.status, "budget_exceeded")
        self.assertEqual(run.python_executions[0].status, "failed")
        self.assertIn("Only PNG", run.python_executions[0].error)
        self.assertEqual(run.python_executions[0].artifact_ids, [])
        self.assertEqual({a.kind for a in run.artifacts}, {"dataset"})
        self.assertTrue(self.backends[0].closed)

    async def test_fabricated_execution_cannot_support_an_answer(self):
        runtime = self.configured(forge=True)
        run = await runtime.run_analysis(self.session.id, "Analyze orders")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_code, "invalid_output")

    async def test_followup_reuses_saved_dataset_in_a_new_run(self):
        runtime = self.configured()
        first = await runtime.run_analysis(self.session.id, "Analyze orders")
        dataset = next(a.id for a in first.artifacts if a.kind == "dataset")
        followup = self.configured(previous_dataset=dataset)
        second = await followup.run_analysis(
            self.session.id, "Plot that saved dataset again"
        )
        self.assertEqual(second.status, "succeeded")
        self.assertEqual(second.queries, [])
        self.assertEqual(second.answer.sql, "")
        self.assertIn(dataset, {a.id for a in second.artifacts})
        self.assertTrue(self.backends[0].closed)

    async def test_dataset_from_another_source_is_rejected_before_sandbox_creation(
        self,
    ):
        runtime = self.configured()
        first = await runtime.run_analysis(self.session.id, "Analyze orders")
        dataset = next(a for a in first.artifacts if a.kind == "dataset")
        _, body = runtime.artifacts.read(self.session.id, dataset.id, 10_000)
        dataset.metadata["versions"]["source"] = "another-source"
        followup = self.configured(previous_dataset=dataset.id)
        with patch.object(followup.artifacts, "read", return_value=(dataset, body)):
            run = await followup.run_analysis(self.session.id, "Plot saved data")
        self.assertEqual(run.status, "failed")
        self.assertEqual(self.backends, [])
        self.assertEqual(run.python_executions, [])

    async def test_cancellation_saves_execution_and_kills_backend(self):
        runtime = self.configured("wait")
        task = asyncio.create_task(
            runtime.run_analysis(self.session.id, "Analyze orders")
        )
        while not self.backends:
            await asyncio.sleep(0.01)
        await self.backends[0].entered.wait()
        await runtime.shutdown()
        with self.assertRaises(asyncio.CancelledError):
            await task
        run = runtime.store.list_runs(self.session.id)[0]
        self.assertEqual(run.status, "cancelled")
        self.assertEqual(
            runtime.get_run(run.id).python_executions[0].status, "cancelled"
        )
        self.assertTrue(self.backends[0].closed)


class ArtifactApiTests(RuntimeFixture, unittest.TestCase):
    def test_artifact_download_is_scoped_and_has_correct_media_type(self):
        run_id = self.runtime.store.begin_run(self.session.id, "test", {}, 5, 4)
        artifact = self.runtime.artifacts.save(
            self.session.id, run_id, "chart", "plot.png", "image/png", PNG
        )
        self.assertEqual(
            self.runtime.artifacts.get(self.session.id, artifact.id)[1].suffix, ".png"
        )
        with (
            patch("analyst.api.logging.basicConfig"),
            TestClient(create_app(self.runtime)) as client,
        ):
            response_ = client.get(
                f"/sessions/{self.session.id}/artifacts/{artifact.id}"
            )
            self.assertEqual(response_.status_code, 200)
            self.assertEqual(response_.content, PNG)
            self.assertEqual(response_.headers["content-type"], "image/png")
            other = self.runtime.store.create_session()
            self.assertEqual(
                client.get(f"/sessions/{other.id}/artifacts/{artifact.id}").status_code,
                404,
            )


class E2BPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_creation_disables_network_and_close_kills_sandbox(self):
        sandbox = type(
            "Sandbox",
            (),
            {"sandbox_id": "fake", "template_id": "fake", "kill": AsyncMock()},
        )()
        with patch(
            "e2b_code_interpreter.AsyncSandbox.create",
            new_callable=AsyncMock,
            return_value=sandbox,
        ) as create:
            executor = E2BExecutor(PythonLimits(), new_id("run"))
            await executor._ensure()
            self.assertFalse(create.call_args.kwargs["allow_internet_access"])
            self.assertFalse(create.call_args.kwargs["network"]["allow_public_traffic"])
            self.assertEqual(
                create.call_args.kwargs["lifecycle"], {"on_timeout": "kill"}
            )
            self.assertNotIn("_", create.call_args.kwargs["idempotency_key"])
            await executor.close()
            sandbox.kill.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()

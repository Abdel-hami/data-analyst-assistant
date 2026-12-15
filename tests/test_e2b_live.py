"""Opt-in, paid E2B integration using synthetic data and no model API requests.

Set RUN_E2B_TESTS=1, then run unittest discovery for this file. Each run destroys
its sandbox and cleans up its local temporary artifacts.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pydantic_ai import models
from pydantic_ai.messages import ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from analyst.config import PythonLimits, RunLimits
from analyst.python.executor import E2BExecutor
from analyst.runtime import Runtime
from tests.support import response

CODE = """print({'rows': len(df), 'missing': int(df['revenue'].isna().sum()),
       'total': float(df['revenue'].sum())})
clean = df.dropna(subset=['revenue'])
clean.plot.bar(x='month', y='revenue', title='Synthetic monthly revenue')
plt.xlabel('Month')
plt.ylabel('Revenue')
plt.tight_layout()
plt.show()
clean.to_csv(OUTPUT_DIR / 'clean.csv', index=False)
"""


@unittest.skipUnless(os.getenv("RUN_E2B_TESTS") == "1", "Opt-in E2B cloud test")
class E2BLiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_sql_export_eda_chart_download_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, glossary = root / "data.db", root / "glossary.md"
            with closing(sqlite3.connect(source)) as conn:
                conn.executescript("""
                    CREATE TABLE monthly(month TEXT,revenue REAL);
                    INSERT INTO monthly VALUES ('Jan',100),('Feb',NULL),('Mar',300);
                """)
                conn.commit()
            glossary.write_text(
                "Synthetic monthly data; no business filters needed.", encoding="utf-8"
            )
            backends = []

            def factory(limits, run_id):
                backend = E2BExecutor(limits, run_id)
                backends.append(backend)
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
                query = "SELECT month,revenue FROM monthly ORDER BY month"
                if not sql_results:
                    return response("run_sql", {"query": query, "export": True})
                dataset = json.loads(sql_results[-1].content)["id"]
                executions = [
                    p.content for p in returns if p.tool_name == "execute_python"
                ]
                if not executions:
                    return response(
                        "execute_python", {"code": CODE, "dataset_ids": [dataset]}
                    )
                execution = executions[-1]
                if execution["status"] != "succeeded":
                    raise RuntimeError(execution["error"])
                return response(
                    info.output_tools[0].name,
                    {
                        "value": "400",
                        "explanation": "One missing revenue excluded from the chart; total is 400.",
                        "sql": query,
                        "execution_ids": [execution["id"]],
                        "artifact_ids": [dataset] + execution["artifact_ids"],
                    },
                )

            runtime = Runtime(
                db_path=source,
                glossary_path=glossary,
                state_path=root / "state.db",
                limits=RunLimits(timeout_s=120, max_rows=2),
                python_limits=PythonLimits(timeout_s=40),
                executor_factory=factory,
                model=FunctionModel(model),
            )
            try:
                with patch.object(models, "ALLOW_MODEL_REQUESTS", False):
                    session = runtime.store.create_session(
                        "Live synthetic Python check"
                    )
                    run = await runtime.run_analysis(
                        session.id, "Profile data and plot nonmissing revenue"
                    )
                self.assertEqual(
                    run.status, "succeeded", [e.error for e in run.python_executions]
                )
                self.assertEqual(run.usage.requests, 3)
                self.assertEqual(len(run.queries), 1)
                record = run.python_executions[0]
                self.assertIn("'missing': 1", record.stdout)
                self.assertIn("400", record.stdout)
                self.assertEqual(
                    {a.kind for a in run.artifacts}, {"dataset", "chart", "table"}
                )
                chart = next(a for a in run.artifacts if a.kind == "chart")
                _, body = runtime.artifacts.read(session.id, chart.id, 5_242_880)
                self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertIsNone(backends[0].sandbox)
                self.assertTrue(
                    any(
                        e["kind"] == "sandbox_closed"
                        for e in runtime.store.events(run.id)
                    )
                )
            finally:
                await runtime.shutdown()


if __name__ == "__main__":
    unittest.main()

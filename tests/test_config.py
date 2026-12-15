"""Workspace configuration and installed entry-point behavior."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.models.function import FunctionModel

from analyst.config import Settings
from analyst.agent.deps import make_deps
from analyst.agent.factory import build_agent
from analyst.runtime import Runtime
from tests.support import RuntimeFixture, count_orders


class SettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / ".env").write_text(
            "DB_PATH=data/custom.db\nMODEL=test:configured\nIMPORT_SENTINEL=loaded\n",
            encoding="utf-8",
        )

    def test_explicit_workspace_resolves_all_input_and_state_paths(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env(self.root)
        self.assertEqual(settings.root, self.root)
        self.assertEqual(settings.db_path, self.root / "data/custom.db")
        self.assertEqual(settings.glossary_path, self.root / "data/glossary.md")
        self.assertEqual(settings.state_db_path, self.root / "var/sessions.db")
        self.assertEqual(settings.schema_catalog_path, self.root / "data/schema_catalog.json")
        self.assertEqual(settings.sql_examples_path, self.root / "data/sql_examples.json")
        self.assertEqual(settings.model, "test:configured")

    def test_environment_overrides_workspace_dotenv(self):
        external = self.root / "external.db"
        with patch.dict(os.environ, {"DB_PATH": str(external), "MODEL": "test:environment"}, clear=True):
            settings = Settings.from_env(self.root)
        self.assertEqual(settings.db_path, external)
        self.assertEqual(settings.model, "test:environment")

    def test_analyst_home_resolves_paths_independently_of_working_directory(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        with patch.dict(os.environ, {"ANALYST_HOME": str(self.root)}, clear=True), chdir(elsewhere):
            settings = Settings.from_env()
        self.assertEqual(settings.root, self.root)
        self.assertEqual(settings.db_path, self.root / "data/custom.db")

    def test_import_does_not_load_workspace_dotenv(self):
        environment = dict(os.environ, ANALYST_HOME=str(self.root))
        environment.pop("IMPORT_SENTINEL", None)
        result = subprocess.run(
            [sys.executable, "-c",
             "import os; import analyst.config; assert 'IMPORT_SENTINEL' not in os.environ"],
            cwd=self.root, env=environment, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_and_api_import_outside_checkout(self):
        result = subprocess.run(
            [sys.executable, "-m", "analyst.cli", "--help"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--list-sessions", result.stdout)
        result = subprocess.run(
            [sys.executable, "-c",
             "from analyst.api import app; assert app.title == 'Data Analyst Assistant'"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ConfiguredRuntimeTests(RuntimeFixture, unittest.IsolatedAsyncioTestCase):
    def configured_settings(self):
        root = Path(self.directory.name)
        schema = root / "schema.json"
        examples = root / "examples.json"
        schema.write_text(json.dumps({"tables": {}, "relationships": [], "marker": "injected"}))
        examples.write_text(json.dumps({"dialect": "SQLite", "examples": []}))
        return Settings.from_env().model_copy(update={
            "root": root, "db_path": self.db_path, "glossary_path": self.glossary_path,
            "state_db_path": self.state_path, "schema_catalog_path": schema,
            "sql_examples_path": examples,
        })

    async def test_runtime_uses_injected_paths_and_reference_catalogs(self):
        settings = self.configured_settings()
        runtime = Runtime(settings=settings, model=FunctionModel(count_orders))
        self.assertEqual(runtime.schema_metadata["marker"], "injected")
        self.assertEqual(runtime.examples.examples, [])
        self.assertEqual(runtime.source.path, self.db_path)
        run = await runtime.run_analysis(self.session.id, "Count orders")
        self.assertEqual(run.status, "succeeded")
        self.assertEqual(run.answer.value, "3")
        await runtime.shutdown()

    async def test_standalone_agent_uses_the_same_configured_source(self):
        settings = self.configured_settings()
        deps = make_deps(settings=settings)
        self.addCleanup(deps.source.close, deps.conn)
        agent = build_agent(FunctionModel(count_orders), settings=settings)
        result = await agent.run("Count orders", deps=deps)
        self.assertEqual(result.output.value, "3")
        self.assertEqual(deps.schema_metadata["marker"], "injected")

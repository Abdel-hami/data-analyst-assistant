"""One bounded analysis path for CLI, API and evaluations."""

import asyncio
import hashlib
import json
import time
from importlib.metadata import version
from dataclasses import asdict
from pathlib import Path

from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.usage import RunUsage, UsageLimits

from analyst import config
from analyst.agent import build_agent, instructions_for
from analyst.deps import Deps
from analyst.context import ContextSettings
from analyst.context_adapter import ConversationContext
from analyst.database import AnalyticalSource, QueryError, SQLiteSource
from analyst.examples import ExampleCatalog
from analyst.guardrails import PolicyError
from analyst.models import AskQuestion, RunRecord, Usage
from analyst.observability import log_event
from analyst.sessions import SessionStore
from analyst.storage import SessionRepository
from analyst.artifacts import ArtifactStore
from analyst.python_analysis import PythonAnalysis
from analyst.python_executor import E2BExecutor


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


class RunCancelled(Exception):
    """A cancellation requested through the local API."""


class Runtime:
    def __init__(
        self, *, db_path: Path | None = None, glossary_path: Path | None = None,
        state_path: Path | None = None, limits: config.RunLimits | None = None, model=None,
        context_settings: ContextSettings | None = None,
        store: SessionRepository | None = None,
        source: AnalyticalSource | None = None,
        example_catalog: ExampleCatalog | None = None,
        python_limits: config.PythonLimits | None = None,
        executor_factory=E2BExecutor,
    ):
        self.source = source if source is not None else SQLiteSource(db_path or config.DB_PATH)
        self.state_path = (state_path or config.STATE_DB_PATH).resolve()
        self.source.validate_state_path(self.state_path)
        self.glossary = (glossary_path or config.GLOSSARY_PATH).read_text(encoding="utf-8")
        if not self.glossary.strip():
            raise ValueError("A nonempty business glossary is required.")
        self.limits = limits or config.RunLimits.from_env()
        self.context_settings = context_settings or ContextSettings.from_env()
        self.python_limits = python_limits or config.PythonLimits.from_env()
        self.executor_factory = executor_factory
        self.artifacts = ArtifactStore(self.state_path.with_suffix(".artifacts"))
        self.model = model or config.MODEL
        self.schema_metadata = json.loads(config.SCHEMA_CATALOG_PATH.read_text(encoding="utf-8"))
        self.examples = example_catalog if example_catalog is not None else ExampleCatalog.load(config.SQL_EXAMPLES_PATH)
        self.store: SessionRepository = store if store is not None else SessionStore(
            self.state_path, fingerprint(self.source.key),
        )
        self.store.initialize()
        self._tasks: set[asyncio.Task] = set()

    def versions(self) -> dict[str, str]:
        return {
            "application": "0.1.0", "model": getattr(self.model, "model_name", str(self.model)),
            "prompt": fingerprint(instructions_for("", self.source.dialect)),
            "glossary": fingerprint(self.glossary),
            **{key: fingerprint(value) for key, value in self.source.version_values().items()},
            "limits": fingerprint(self.limits.model_dump_json()),
            "context": fingerprint(json.dumps({"policy": "extractive-v1", **asdict(self.context_settings)})),
            "examples": self.examples.version,
            "schema_catalog": fingerprint(json.dumps(self.schema_metadata, sort_keys=True)),
            "python_limits": fingerprint(self.python_limits.model_dump_json()),
            "e2b_sdk": version("e2b-code-interpreter"),
            "source": fingerprint(self.source.key),
        }

    async def run_analysis(self, session_id: str, question: str) -> RunRecord:
        question = AskQuestion(question=question).question
        limits = self.limits
        versions = self.versions()
        run_id = self.store.begin_run(
            session_id, question, versions, limits.timeout_s, limits.active_runs,
        )
        parent = asyncio.current_task()
        self._tasks.add(parent)
        started, usage = time.monotonic(), RunUsage()
        status, error_code, answer, history_json = "failed", None, None, None
        deps, work = None, None

        def emit(kind: str, details: dict) -> None:
            # Telemetry is best effort. Query/result/history writes remain mandatory.
            failures = []
            try:
                self.store.event(run_id, kind, details)
            except Exception as exc:
                failures.append(("event_store", type(exc).__name__))
            try:
                log_event(run_id, kind, details)
            except Exception as exc:
                failures.append(("logger", type(exc).__name__))
            for sink, error_type in failures:
                diagnostic = {"sink": sink, "event_kind": kind, "error_type": error_type}
                try:
                    if sink == "logger":
                        self.store.event(run_id, "telemetry_failed", diagnostic)
                    else:
                        log_event(run_id, "telemetry_failed", diagnostic)
                except Exception:
                    pass

        try:
            emit("run_started", {"session_id": session_id})
            async with asyncio.timeout(limits.timeout_s):
                deps = Deps(
                    conn=self.source.connect(), source=self.source, max_rows=limits.max_rows,
                    timeout_s=limits.query_timeout_s, deadline=started + limits.timeout_s,
                    max_result_bytes=limits.result_bytes, max_context_bytes=limits.context_bytes,
                    instruction_bytes=len(instructions_for(self.glossary, self.source.dialect).encode()),
                    emit=emit, record_query=lambda query: self.store.record_query(run_id, query),
                    schema_metadata=self.schema_metadata,
                )
                deps.python = PythonAnalysis(
                    artifacts=self.artifacts, session_id=session_id, run_id=run_id,
                    versions=versions, limits=self.python_limits, read=deps.read,
                    record_query=deps.record_query, emit=emit, deadline=started+limits.timeout_s,
                    preview_rows=limits.max_rows, preview_bytes=limits.result_bytes,
                    executor_factory=self.executor_factory,
                )
                stored_history = self.store.history(session_id)
                history = ModelMessagesTypeAdapter.validate_json(stored_history)
                examples = []
                if self.examples.examples and self.source.dialect.casefold() == self.examples.dialect.casefold():
                    try:
                        examples = self.examples.search(question, deps.get_schema(), self.source.dialect)
                    except (PolicyError, QueryError) as exc:
                        # Optional retrieval must not bypass budgets or prevent an
                        # analysis that can proceed through targeted schema tools.
                        emit("examples_unavailable", {"error_type": type(exc).__name__})
                emit("examples_retrieved", {"example_ids": [e["id"] for e in examples]})
                deps.context = ConversationContext(history, question, run_id, self.context_settings, examples=examples)
                agent = build_agent(self.model, glossary=self.glossary, dialect=self.source.dialect)
                work = asyncio.create_task(agent.run(
                    question, deps=deps, message_history=history, run_id=run_id, usage=usage,
                    usage_limits=UsageLimits(
                        request_limit=limits.model_requests, tool_calls_limit=limits.tool_calls,
                        input_tokens_limit=limits.input_tokens, output_tokens_limit=limits.output_tokens,
                        per_request_input_tokens_limit=limits.request_tokens,
                        count_tokens_before_request=limits.precount_tokens,
                    ),
                    model_settings={"max_tokens": limits.output_tokens},
                ))
                while not work.done():
                    await asyncio.wait({work}, timeout=0.1)
                    if self.store.cancellation_requested(run_id):
                        raise RunCancelled()
                result = await work
                answer = result.output
                # Context assembly changes only the model's view, never the archive.
                history_json = ModelMessagesTypeAdapter.dump_json(
                    history + result.new_messages(),
                ).decode()
                status = "succeeded"
        except UsageLimitExceeded:
            status, error_code = "budget_exceeded", "usage_limit"
        except TimeoutError:
            status, error_code = "timed_out", "run_timeout"
        except RunCancelled:
            status, error_code = "cancelled", "run_cancelled"
        except asyncio.CancelledError:
            status, error_code = "cancelled", "run_cancelled"
            raise
        except Exception as exc:
            error_code = "invalid_output" if isinstance(exc, UnexpectedModelBehavior) else "analysis_failed"
            emit("run_error", {"error_type": type(exc).__name__})
        finally:
            if deps is not None:
                deps.cancelled.set()
                self.source.interrupt(deps.conn)
            if work is not None:
                if not work.done():
                    work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            if deps is not None and deps.python is not None:
                await asyncio.shield(deps.python.close())
            if deps is not None:
                def close_connection():
                    with deps.query_lock:
                        self.source.close(deps.conn)
                await asyncio.shield(asyncio.to_thread(close_connection))
            measured = Usage(
                requests=usage.requests, tool_calls=usage.tool_calls,
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
            )
            if (limits.input_price_per_million is not None
                    and limits.output_price_per_million is not None):
                measured.estimated_cost_usd = (
                    usage.input_tokens * limits.input_price_per_million
                    + usage.output_tokens * limits.output_price_per_million
                ) / 1_000_000
            duration = round((time.monotonic()-started)*1000, 2)
            try:
                status = self.store.finish_run(
                    run_id, status, measured, duration, answer, history_json, error_code,
                )
                emit("run_finished", {"status": status, "duration_ms": duration,
                                      "error_code": error_code, **measured.model_dump()})
            finally:
                self._tasks.discard(parent)
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> RunRecord:
        run = self.store.get_run(run_id)
        run.artifacts, run.python_executions = self.artifacts.list_run(run.session_id, run.id)
        if run.answer:
            known = {artifact.id for artifact in run.artifacts}
            for artifact_id in run.answer.artifact_ids:
                if artifact_id not in known:
                    artifact, _ = self.artifacts.get(run.session_id, artifact_id)
                    run.artifacts.append(artifact)
                    known.add(artifact_id)
        return run

    async def shutdown(self) -> None:
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

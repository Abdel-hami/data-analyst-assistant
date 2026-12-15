"""One run's dataset handoff, Python budget, audit trail and output validation."""

import asyncio
import json
import re
import struct
import time
from pathlib import PurePosixPath

from pydantic_ai.exceptions import UsageLimitExceeded

from analyst.python.datasets import export_dataset
from analyst.models import PythonExecution
from analyst.python.executor import E2BExecutor
from analyst.ids import new_id


class PythonAnalysis:
    def __init__(
        self,
        *,
        artifacts,
        session_id,
        run_id,
        versions,
        limits,
        read,
        record_query,
        emit,
        deadline,
        preview_rows=100,
        preview_bytes=32_768,
        executor_factory=E2BExecutor,
    ):
        self.artifacts, self.session_id, self.run_id = artifacts, session_id, run_id
        self.versions, self.limits, self.read = versions, limits, read
        self.record_query, self.emit, self.deadline = record_query, emit, deadline
        self.preview_rows, self.factory = preview_rows, executor_factory
        self.preview_bytes = preview_bytes
        self.executor = None
        self.dataset_ids, self.artifact_ids, self.successful = set(), set(), set()
        self.executions = []
        self.exports = self.calls = self.outputs = 0

    def export(self, query: str):
        if self.exports >= self.limits.datasets:
            raise UsageLimitExceeded("Dataset export count exhausted.")
        self.exports += 1
        artifact = export_dataset(
            self.read,
            self.artifacts,
            self.session_id,
            self.run_id,
            query,
            self.versions,
            self.limits,
            self.preview_rows,
            self.record_query,
            self.preview_bytes,
        )
        self.artifact_ids.add(artifact.id)
        self.emit(
            "dataset_exported",
            {
                "artifact_id": artifact.id,
                "rows": artifact.metadata["rows"],
                "size_bytes": artifact.size_bytes,
            },
        )
        return artifact

    def _save_output(self, output, execution_id):
        if (
            len(output.body) > self.limits.artifact_bytes
            or self.outputs >= self.limits.artifacts
        ):
            raise ValueError("Generated artifacts exceed the output budget.")
        name = PurePosixPath(output.name).name
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name):
            raise ValueError("Unsupported output filename.")
        if name.endswith(".png"):
            if len(output.body) < 24 or output.body[:8] != b"\x89PNG\r\n\x1a\n":
                raise ValueError("Chart is not a PNG image.")
            width, height = struct.unpack(">II", output.body[16:24])
            if not width or not height or width * height > 20_000_000:
                raise ValueError("Chart dimensions exceed the pixel budget.")
            kind, media = "chart", "image/png"
        elif name.endswith(".json"):
            json.loads(output.body)
            kind, media = "table", "application/json"
        elif name.endswith(".csv"):
            output.body.decode("utf-8")
            kind, media = "table", "text/csv"
        else:
            raise ValueError("Only PNG, UTF-8 CSV and JSON outputs are supported.")
        artifact = self.artifacts.save(
            self.session_id,
            self.run_id,
            kind,
            name,
            media,
            output.body,
            {"execution_id": execution_id, "dataset_ids": sorted(self.dataset_ids)},
        )
        self.outputs += 1
        if kind == "chart":
            self.emit("chart_created", {"artifact_id": artifact.id})
        return artifact

    async def execute(self, code: str, dataset_ids: list[str]) -> dict:
        if not code.strip() or len(code) > self.limits.code_chars:
            raise ValueError("Python code is empty or exceeds its character budget.")
        if not 1 <= len(dataset_ids) <= self.limits.datasets or len(
            set(dataset_ids)
        ) != len(dataset_ids):
            raise ValueError(
                "Provide distinct dataset IDs within the input count budget."
            )
        inputs = []
        for dataset_id in dataset_ids:
            artifact, body = self.artifacts.read(
                self.session_id, dataset_id, self.limits.dataset_bytes
            )
            if (
                artifact.kind != "dataset"
                or artifact.metadata.get("versions", {}).get("source")
                != self.versions["source"]
            ):
                raise ValueError(
                    "Input must be a dataset exported from this session's data source."
                )
            inputs.append((artifact, body))
        if self.calls >= self.limits.calls:
            raise UsageLimitExceeded("Python execution count exhausted.")
        self.calls += 1
        self.dataset_ids.update(dataset_ids)
        self.artifact_ids.update(dataset_ids)
        record = PythonExecution(
            id=new_id("py"),
            session_id=self.session_id,
            run_id=self.run_id,
            code=code,
            dataset_ids=sorted(self.dataset_ids),
            previous_execution_ids=list(self.executions),
            status="failed",
        )
        started = time.monotonic()
        self.emit(
            "python_started", {"execution_id": record.id, "dataset_ids": dataset_ids}
        )
        try:
            if self.executor is None:
                self.executor = self.factory(self.limits, self.run_id)
            timeout = min(self.limits.timeout_s, self.deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError()
            async with asyncio.timeout(timeout):
                for artifact, body in inputs:
                    await self.executor.upload(artifact.id, body)
                result = await self.executor.execute(code, dataset_ids, timeout)
            record.stdout = result.stdout[: self.limits.output_bytes]
            record.stderr = result.stderr[: self.limits.output_bytes]
            record.error = result.error
            if result.error is None:
                outputs = [
                    self._save_output(output, record.id) for output in result.files
                ]
                record.artifact_ids = [a.id for a in outputs]
                self.artifact_ids.update(record.artifact_ids)
                record.status = "succeeded"
                self.successful.add(record.id)
        except TimeoutError:
            record.status, record.error = "timed_out", "Python execution timed out."
            raise
        except asyncio.CancelledError:
            record.status, record.error = "cancelled", "Python execution cancelled."
            raise
        except Exception as exc:
            record.error = f"{type(exc).__name__}: Python execution could not complete."
            if isinstance(exc, ValueError):
                record.error = str(exc)[: self.limits.output_bytes]
            if self.executor:
                record.sandbox_id = self.executor.sandbox_id
                record.template_id = self.executor.template_id
                await self.close()
                self.executor = (
                    None  # A transport/output failure may leave code running.
                )
        finally:
            if self.executor:
                record.sandbox_id = self.executor.sandbox_id
                record.template_id = self.executor.template_id
            record.duration_ms = round((time.monotonic() - started) * 1000, 2)
            self.executions.append(record.id)
            self.artifacts.save_execution(record)
            self.emit(
                "python_finished",
                {
                    "execution_id": record.id,
                    "status": record.status,
                    "duration_ms": record.duration_ms,
                    "artifact_ids": record.artifact_ids,
                },
            )
        return record.model_dump(
            exclude={"code", "session_id", "run_id", "previous_execution_ids"}
        )

    async def close(self):
        if self.executor is not None:
            try:
                async with asyncio.timeout(8):
                    await self.executor.close()
                self.emit("sandbox_closed", {"sandbox_id": self.executor.sandbox_id})
            except Exception as exc:
                self.emit(
                    "sandbox_cleanup_failed",
                    {
                        "sandbox_id": self.executor.sandbox_id,
                        "error_type": type(exc).__name__,
                    },
                )

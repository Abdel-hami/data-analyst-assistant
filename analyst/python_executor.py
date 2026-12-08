"""E2B adapter. The agent receives a Python tool, not shell/host-file access."""

import asyncio
import base64
import json
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class OutputFile:
    name: str
    body: bytes


@dataclass
class ExecutionResult:
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    files: list[OutputFile] = field(default_factory=list)


class PythonExecutor(Protocol):
    sandbox_id: str | None
    template_id: str | None

    async def upload(self, dataset_id: str, body: bytes) -> None: ...
    async def execute(
        self, code: str, dataset_ids: list[str], timeout_s: float
    ) -> ExecutionResult: ...
    async def close(self) -> None: ...


class E2BExecutor:
    def __init__(self, limits, run_id: str):
        self.limits, self.run_id = limits, run_id
        self.sandbox = None
        self.creating = None
        self.sandbox_id = None
        self.template_id = limits.template
        self.uploaded = set()

    async def _ensure(self):
        if self.sandbox is None:
            from e2b_code_interpreter import AsyncSandbox

            if self.creating is None:
                options = {
                    "timeout": self.limits.sandbox_lifetime_s,
                    "allow_internet_access": False,
                    "network": {"allow_public_traffic": False},
                    "lifecycle": {"on_timeout": "kill"},
                    "request_timeout": 10,
                    "metadata": {
                        "application": "data-analyst-assistant",
                        "run_id": self.run_id,
                    },
                    "idempotency_key": self.run_id.replace("_", "-"),
                }
                if self.limits.template:
                    options["template"] = self.limits.template
                self.creating = asyncio.create_task(AsyncSandbox.create(**options))
            self.sandbox = await asyncio.shield(self.creating)
            self.sandbox_id = self.sandbox.sandbox_id
            self.template_id = getattr(
                self.sandbox,
                "template_id",
                self.limits.template or "code-interpreter-v1",
            )
        return self.sandbox

    async def upload(self, dataset_id: str, body: bytes) -> None:
        if dataset_id not in self.uploaded:
            sandbox = await self._ensure()
            await sandbox.files.write(
                f"/home/user/analyst-data/{dataset_id}.json", body, request_timeout=10
            )
            self.uploaded.add(dataset_id)


    async def execute(
        self, code: str, dataset_ids: list[str], timeout_s: float
    ) -> ExecutionResult:
        sandbox = await self._ensure()
        result = ExecutionResult()
        used = 0

        def log(line, target):
            nonlocal used
            line = str(line)
            used += len(line.encode())
            if used > self.limits.output_bytes:
                raise ValueError(
                    "Python output limit exceeded; print smaller summaries."
                )
            setattr(result, target, getattr(result, target) + line)

        def rich(value):
            if value.png:
                if len(value.png) > self.limits.artifact_bytes * 4 // 3 + 8:
                    raise ValueError("Chart exceeds the artifact byte limit.")
                if len(result.files) >= self.limits.artifacts:
                    raise ValueError("Too many output artifacts.")
                result.files.append(
                    OutputFile(
                        f"chart_{len(result.files) + 1}.png",
                        base64.b64decode(value.png, validate=True),
                    )
                )
            elif value.text:
                log(value.text, "stdout")

        setup = """import json
from pathlib import Path
import pandas as pd
import numpy as np
import matplotlib
matplotlib.use('module://matplotlib_inline.backend_inline')
import matplotlib.pyplot as plt
plt.close('all')
OUTPUT_DIR = Path('/home/user/analyst-output')
OUTPUT_DIR.mkdir(exist_ok=True)
for _old in OUTPUT_DIR.iterdir():
    if _old.is_file() or _old.is_symlink():
        _old.unlink()
datasets = {key: pd.read_json('/home/user/analyst-data/' + key + '.json', orient='table')
            for key in DATASET_IDS}
df = datasets[DATASET_IDS[0]]
"""
        execution = await sandbox.run_code(
            "DATASET_IDS = " + json.dumps(dataset_ids) + "\n" + setup + "\n" + code,
            timeout=timeout_s,
            request_timeout=min(10, timeout_s),
            on_stdout=lambda m: log(m.line, "stdout"),
            on_stderr=lambda m: log(m.line, "stderr"),
            on_result=rich,
        )
        if execution.error:
            result.error = (execution.error.name + ": " + execution.error.value)[
                : self.limits.output_bytes
            ]
            return result
        for entry in await sandbox.files.list(
            "/home/user/analyst-output", request_timeout=10
        ):
            if entry.name.endswith((".png", ".csv", ".json")) and str(
                entry.type
            ).lower().endswith("file"):
                if (
                    entry.size > self.limits.artifact_bytes
                    or len(result.files) >= self.limits.artifacts
                ):
                    raise ValueError("Output artifacts exceed configured limits.")
                body = bytearray()
                stream = await sandbox.files.read(
                    entry.path, format="stream", request_timeout=10
                )
                async with stream:
                    async for chunk in stream:
                        if len(body) + len(chunk) > self.limits.artifact_bytes:
                            raise ValueError(
                                "Output file grew beyond the artifact byte limit."
                            )
                        body.extend(chunk)
                result.files.append(OutputFile(entry.name, bytes(body)))
        return result

    async def close(self) -> None:
        if self.sandbox is None and self.creating is not None:
            if self.creating.done() and (
                self.creating.cancelled() or self.creating.exception() is not None
            ):
                return  # Creation failed before a sandbox handle was returned.
            self.sandbox = await asyncio.shield(self.creating)
            self.sandbox_id = self.sandbox.sandbox_id
        if self.sandbox is not None:
            await self.sandbox.kill(request_timeout=5)
            self.sandbox = None

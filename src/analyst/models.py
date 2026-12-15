"""Contracts shared by the agent, runtime, session store and API."""

from typing import Literal
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Answer(BaseModel):
    value: str | None = Field(
        description="The scalar answer without units, or null for charts/EDA without a single scalar or an unanswered question."
    )
    explanation: str = Field(min_length=1, max_length=2000)
    sql: str = Field(description="Exact SQL executed this run, or empty for unanswered questions or Python analysis of a saved dataset.")
    execution_ids: list[str] = Field(default_factory=list, description="Successful current-run Python executions supporting the answer.")
    artifact_ids: list[str] = Field(default_factory=list, description="Dataset/chart/table IDs returned by tools; never invent IDs.")


RunStatus = Literal[
    "running", "succeeded", "failed", "timed_out", "budget_exceeded", "cancelled", "interrupted"
]


class Session(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str


class Usage(BaseModel):
    requests: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None


class QueryRecord(BaseModel):
    id: str
    sql: str
    columns: list[str]
    rows: list[list[str | int | float | None]]
    truncated: bool
    duration_ms: float
    dataset_id: str | None = None


class Artifact(BaseModel):
    id: str
    session_id: str
    run_id: str
    kind: Literal["dataset", "chart", "table"]
    filename: str
    media_type: str
    size_bytes: int
    sha256: str
    metadata: dict = Field(default_factory=dict)


class PythonExecution(BaseModel):
    id: str
    session_id: str
    run_id: str
    code: str
    started_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    dataset_ids: list[str]
    previous_execution_ids: list[str] = Field(default_factory=list)
    status: Literal["succeeded", "failed", "timed_out", "cancelled"]
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    duration_ms: float = 0
    sandbox_id: str | None = None
    template_id: str | None = None


class RunSummary(BaseModel):
    id: str
    session_id: str
    question: str
    status: RunStatus
    started_at: str
    finished_at: str | None = None
    duration_ms: float | None = None
    answer: Answer | None = None
    usage: Usage = Field(default_factory=Usage)
    error_code: str | None = None


class RunRecord(RunSummary):
    versions: dict[str, str] = Field(default_factory=dict)
    queries: list[QueryRecord] = Field(default_factory=list)
    artifacts: list[Artifact] = Field(default_factory=list)
    python_executions: list[PythonExecution] = Field(default_factory=list)


class CreateSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="New analysis", min_length=1, max_length=200)

    @field_validator("title")
    @classmethod
    def nonblank_title(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Session title cannot be blank.")
        return value.strip()


class AskQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=8000)

    @field_validator("question")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Question cannot be blank.")
        return value.strip()

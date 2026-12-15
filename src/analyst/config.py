"""Explicit workspace settings and validated execution limits."""
import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

def default_root() -> Path:
    """Preserve editable-checkout defaults; installed applications use their workspace."""
    if configured := os.getenv("ANALYST_HOME"):
        return Path(configured).expanduser().resolve()
    package = Path(__file__).resolve().parent
    for parent in package.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "analyst") == package:
            return parent
    return Path.cwd().resolve()


# Useful for checkout tooling; importing configuration does not load .env.
ROOT = default_root()


def project_path(value: str, root: Path | None = None) -> Path:
    path = Path(value).expanduser()
    return ((root or default_root()) / path).resolve()


class Settings(BaseModel):
    """Resolved application inputs; a runtime may inject its own workspace settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: Path
    db_path: Path
    glossary_path: Path
    state_db_path: Path
    schema_catalog_path: Path
    sql_examples_path: Path
    model: str

    @classmethod
    def from_env(cls, root: Path | None = None) -> "Settings":
        workspace = (root or default_root()).expanduser().resolve()
        load_dotenv(workspace / ".env")
        paths = {
            "db_path": ("DB_PATH", "data/olist.db"),
            "glossary_path": ("GLOSSARY_PATH", "data/glossary.md"),
            "state_db_path": ("STATE_DB_PATH", "var/sessions.db"),
            "schema_catalog_path": ("SCHEMA_CATALOG_PATH", "data/schema_catalog.json"),
            "sql_examples_path": ("SQL_EXAMPLES_PATH", "data/sql_examples.json"),
        }
        return cls(
            root=workspace,
            model=os.getenv("MODEL", "openai:gpt-4o"),
            **{name: project_path(os.getenv(key, default), workspace)
               for name, (key, default) in paths.items()},
        )

MAX_ROWS = 100          # rows returned to the model per query
QUERY_TIMEOUT_S = 10    # kill slow queries
MAX_CELL_CHARS = 80     # truncate long text cells


class RunLimits(BaseModel):
    """Explicit application budgets, injectable in tests without changing global settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timeout_s: float = Field(default=60, gt=0, le=600)
    query_timeout_s: float = Field(default=QUERY_TIMEOUT_S, gt=0, le=60)
    model_requests: int = Field(default=12, ge=1, le=100)
    tool_calls: int = Field(default=20, ge=1, le=200)
    input_tokens: int = Field(default=100_000, ge=1)
    output_tokens: int = Field(default=8_000, ge=1)
    request_tokens: int = Field(default=24_000, ge=1)
    context_bytes: int = Field(default=262_144, ge=1024, le=4_194_304)
    max_rows: int = Field(default=MAX_ROWS, ge=1, le=1000)
    result_bytes: int = Field(default=32_768, ge=1024, le=1_048_576)
    active_runs: int = Field(default=4, ge=1, le=32)
    precount_tokens: bool = False
    input_price_per_million: float | None = Field(default=None, ge=0)
    output_price_per_million: float | None = Field(default=None, ge=0)

    @classmethod
    def from_env(cls) -> "RunLimits":
        names = {
            "timeout_s": "RUN_TIMEOUT_S", "query_timeout_s": "QUERY_TIMEOUT_S",
            "model_requests": "MAX_MODEL_REQUESTS", "tool_calls": "MAX_TOOL_CALLS",
            "input_tokens": "MAX_INPUT_TOKENS", "output_tokens": "MAX_OUTPUT_TOKENS",
            "request_tokens": "MAX_REQUEST_TOKENS", "context_bytes": "MAX_CONTEXT_BYTES",
            "max_rows": "MAX_ROWS", "result_bytes": "MAX_RESULT_BYTES",
            "active_runs": "MAX_ACTIVE_RUNS", "precount_tokens": "PRECOUNT_TOKENS",
            "input_price_per_million": "INPUT_PRICE_PER_MILLION",
            "output_price_per_million": "OUTPUT_PRICE_PER_MILLION",
        }
        return cls.model_validate({
            field: os.environ[name] for field, name in names.items() if name in os.environ
        })


class PythonLimits(BaseModel):
    """Separate data/export and remote-execution budgets. SQL previews stay small."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    dataset_rows: int = Field(default=50_000, ge=1, le=500_000)
    dataset_bytes: int = Field(default=10_485_760, ge=1024, le=52_428_800)
    datasets: int = Field(default=3, ge=1, le=10)
    calls: int = Field(default=3, ge=1, le=10)
    timeout_s: float = Field(default=20, gt=0, le=120)
    sandbox_lifetime_s: int = Field(default=180, ge=30, le=600)
    output_bytes: int = Field(default=12_000, ge=1024, le=65_536)
    code_chars: int = Field(default=20_000, ge=1, le=100_000)
    artifact_bytes: int = Field(default=5_242_880, ge=1024, le=20_971_520)
    artifacts: int = Field(default=5, ge=1, le=20)
    template: str | None = None

    @classmethod
    def from_env(cls):
        names = {name: "PYTHON_" + name.upper() for name in cls.model_fields}
        names["template"] = "E2B_TEMPLATE"
        return cls.model_validate({key: os.environ[name] for key, name in names.items()
                                   if os.environ.get(name)})

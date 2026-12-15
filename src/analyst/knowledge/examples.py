"""Read-only, in-memory retrieval of curated SQL patterns. No model or vector calls."""

import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from analyst.sql.guardrails import check_select_only
from analyst.knowledge.retrieval import terms


class SQLExample(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str
    question: str = Field(min_length=1, max_length=2000)
    patterns: list[str]
    grain: str
    assumptions: list[str]
    required_schema: dict[str, list[str]]
    sql: str = Field(min_length=1, max_length=32768)


class ExampleCatalog:
    def __init__(self, examples: list[SQLExample], dialect: str = "SQLite"):
        if len({example.id for example in examples}) != len(examples):
            raise ValueError("SQL example IDs must be unique.")
        for example in examples:
            check_select_only(example.sql)
        self.examples, self.dialect = examples, dialect
        self.documents = [(e, terms(e.question + " " + " ".join(e.patterns)),
                           terms(e.grain + " " + " ".join(e.assumptions))) for e in examples]
        self.version = hashlib.sha256(json.dumps({"dialect": dialect, "examples": [
            e.model_dump() for e in examples]}, sort_keys=True).encode()).hexdigest()[:16]

    @classmethod
    def load(cls, path: Path):
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(TypeAdapter(list[SQLExample]).validate_python(data["examples"]), data["dialect"])

    def search(self, question: str, schema, dialect: str, limit: int = 2) -> list[dict]:
        if dialect.casefold() != self.dialect.casefold():
            return []
        query = terms(question)
        ranked = []
        for example, title, detail in self.documents:
            score = 3 * len(query & title) + len(query & detail)
            if score and schema.supports(example.required_schema):
                ranked.append((score, example))
        ranked.sort(key=lambda item: (-item[0], item[1].id))
        return [example.model_dump(exclude={"required_schema"})
                for _, example in ranked[:max(0, min(limit, 2))]]

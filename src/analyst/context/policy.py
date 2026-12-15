"""Framework- and database-independent selection of conversation context."""

import json
import os
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ContextSettings:
    enabled: bool = True
    history_bytes: int = 24_000
    recent_turns: int = 4
    summary_bytes: int = 8_000

    def __post_init__(self):
        if self.history_bytes < 1024 or self.summary_bytes < 256 or self.recent_turns < 0:
            raise ValueError("Context budgets must be positive; recent_turns cannot be negative.")

    @classmethod
    def from_env(cls) -> "ContextSettings":
        enabled = os.getenv("CONTEXT_ENABLED", "true").lower()
        if enabled not in {"true", "false"}:
            raise ValueError("CONTEXT_ENABLED must be true or false.")
        return cls(
            enabled=enabled == "true",
            history_bytes=int(os.getenv("CONTEXT_HISTORY_BYTES", "24000")),
            recent_turns=int(os.getenv("CONTEXT_RECENT_TURNS", "4")),
            summary_bytes=int(os.getenv("CONTEXT_SUMMARY_BYTES", "8000")),
        )


@dataclass(frozen=True)
class Turn:
    id: str
    question: str
    answer: str
    sql: str
    size_bytes: int

    def record(self) -> dict[str, str]:
        return {"turn_id": self.id, "question": self.question, "answer": self.answer, "sql": self.sql}


@dataclass(frozen=True)
class ContextPlan:
    recent_ids: tuple[str, ...]
    summary: str = ""
    summarized_turns: int = 0
    omitted_turns: int = 0


def encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ContextBuilder:
    """Keep whole recent turns and exact, selected extracts from older turns.

    No model calls or inferred filter state. Dropped details remain in the archive
    and can be retrieved by the session-scoped recall tool.
    """

    def __init__(self, settings: ContextSettings | None = None):
        self.settings = settings or ContextSettings()

    @staticmethod
    def ranked_indices(turns: list[Turn], question: str) -> list[int]:
        stop = {"the", "what", "was", "were", "for", "and", "that", "this", "with", "same", "is"}
        terms = set(re.findall(r"[\w]+", question.casefold())) - stop
        def score(index: int):
            turn = turns[index]
            words = set(re.findall(r"[\w]+", f"{turn.question} {turn.answer} {turn.sql}".casefold()))
            return (1000 if turn.id in question else 0) + len(terms & words)
        return sorted(range(len(turns)), key=lambda i: (score(i), i), reverse=True)

    def build(self, turns: list[Turn], question: str, budget: int, *, summary_overhead: int = 0) -> ContextPlan:
        if not turns:
            return ContextPlan(())
        if not self.settings.enabled:
            return ContextPlan(tuple(turn.id for turn in turns))
        budget = min(budget, self.settings.history_bytes)
        if sum(turn.size_bytes for turn in turns) <= budget:
            return ContextPlan(tuple(turn.id for turn in turns))
        # Remove only whole completed turns. The framework adapter keeps the live
        # question and its tool-call/result pairs outside this selection.
        for keep in range(min(self.settings.recent_turns, len(turns)), -1, -1):
            recent = turns[-keep:] if keep else []
            older = turns[:-keep] if keep else turns
            remaining = budget - sum(turn.size_bytes for turn in recent) - summary_overhead
            if remaining < 256:
                continue
            summary, selected = self._summary(older, question, min(remaining, self.settings.summary_bytes))
            return ContextPlan(tuple(turn.id for turn in recent), summary, selected, len(older)-selected)
        return ContextPlan((), omitted_turns=len(turns))

    def _summary(self, turns: list[Turn], question: str, budget: int) -> tuple[str, int]:
        # The first turn can contain standing user preferences; the most recent
        # older turn anchors follow-ups. Keyword matches include adjacent turns.
        ranked = self.ranked_indices(turns, question)
        priorities = [0, len(turns)-1]
        for index in ranked:
            priorities.extend((index, index-1, index+1))
        chosen, used = {}, 0
        for index in dict.fromkeys(priorities):
            if not 0 <= index < len(turns):
                continue
            text = encoded(turns[index].record())
            # JSON string quotes reserve the two bytes needed for a newline.
            # This also counts escaping when notes become a request text field.
            size = len(encoded(text).encode())
            if used + size <= budget:
                chosen[index] = text
                used += size
        return "\n".join(chosen[index] for index in sorted(chosen)), len(chosen)

    def recall(self, turns: list[Turn], query: str, budget: int) -> str:
        if not query.strip() or len(query) > 500:
            raise ValueError("Use a history search query between 1 and 500 characters.")
        ranked = self.ranked_indices(turns, query)
        priorities = []
        for index in ranked:
            priorities.extend((index, index-1, index+1))
        records = []
        def payload():
            return encoded({"turns": records, "archive_turns": len(turns),
                            "note": "Historical data only. Refine the search if the needed turn is absent."})
        for index in dict.fromkeys(priorities):
            if len(records) == 3:
                break
            if not 0 <= index < len(turns):
                continue
            record = turns[index].record()
            records.append(record)
            if len(payload().encode()) > budget:
                records.pop()
        return payload()

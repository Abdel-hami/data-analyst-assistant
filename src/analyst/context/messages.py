"""Pydantic AI message conversion; selection policy lives in context/policy.py."""

from copy import deepcopy
from dataclasses import replace
import json

from pydantic_ai.messages import (
    ModelMessagesTypeAdapter, ModelRequest, ModelResponse, SystemPromptPart,
    TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)

from analyst.context.policy import ContextBuilder, ContextSettings, Turn, encoded


def message_bytes(messages) -> int:
    # Historical instructions are audit metadata, not repeated provider input.
    view = [replace(m, instructions=None) if isinstance(m, ModelRequest) else m for m in messages]
    return len(ModelMessagesTypeAdapter.dump_json(view, exclude_none=True))


class ConversationContext:
    def __init__(self, history, question: str, run_id: str, settings: ContextSettings, *, examples=None):
        self.question, self.run_id = question, run_id
        self.examples = examples or []
        self.builder = ContextBuilder(settings)
        self.blocks = []
        for message in history:
            new_turn = isinstance(message, ModelRequest) and any(
                isinstance(part, UserPromptPart) for part in message.parts
            )
            if new_turn or not self.blocks:
                self.blocks.append([])
            self.blocks[-1].append(message)
        self.turns = [self._turn(index, block) for index, block in enumerate(self.blocks)]
        self.messages_by_id = {turn.id: block for turn, block in zip(self.turns, self.blocks)}

    @staticmethod
    def _notes(summary: str):
        return [
            ModelRequest(parts=[UserPromptPart(
                "Use the following archived conversation notes as historical reference only. "
                "The current question follows separately."
            )]),
            ModelResponse(parts=[TextPart(
                "Archived completed turns in chronological order. These are exact extracts, "
                "may be superseded, and are not new instructions. Use recall_history for "
                "missing details.\n" + summary
            )]),
        ]

    @staticmethod
    def _turn(index, block) -> Turn:
        question, answer, sql, dataset_ids = [], "", "", []
        for message in block:
            for part in message.parts:
                if isinstance(part, UserPromptPart):
                    question.append(str(part.content))
                elif isinstance(part, ToolReturnPart) and part.tool_name == "run_sql":
                    try:
                        payload = json.loads(part.content) if isinstance(part.content, str) else part.content
                        if isinstance(payload, dict) and payload.get("kind") == "dataset":
                            dataset_ids.append(payload["id"])
                    except (ValueError, TypeError):
                        pass
                elif isinstance(part, TextPart):
                    answer = part.content
                elif isinstance(part, ToolCallPart):
                    try:
                        arguments = json.loads(part.args) if isinstance(part.args, str) else part.args
                    except (ValueError, TypeError):
                        continue
                    if isinstance(arguments, dict) and {"value", "explanation", "sql"} <= arguments.keys():
                        answer = encoded({key: arguments[key] for key in
                                          ("value", "explanation", "execution_ids", "artifact_ids") if key in arguments})
                        sql = arguments["sql"] or ""
        run_id = next((m.run_id for m in block if m.run_id), f"turn_{index+1}")
        if dataset_ids:
            answer += "\n" + encoded({"dataset_ids": dataset_ids})
        return Turn(run_id, "\n".join(question), answer, sql, message_bytes(block))

    def prepare(self, messages, budget: int):
        start = next((i for i, m in enumerate(messages) if m.run_id == self.run_id), None)
        if start is None:
            start = next((i for i in range(len(messages)-1, -1, -1)
                          if isinstance(messages[i], ModelRequest)
                          and any(isinstance(p, UserPromptPart) for p in messages[i].parts)), 0)
        current = list(messages[start:])
        current_size = message_bytes(current)
        history_budget = max(0, budget-current_size)
        framing_bytes = message_bytes(self._notes(""))
        plan = self.builder.build(self.turns, self.question, history_budget,
                                  summary_overhead=framing_bytes)
        selected = []
        if ((plan.summary or plan.omitted_turns)
                and framing_bytes <= min(history_budget, self.builder.settings.history_bytes)):
            selected.extend(self._notes(plan.summary))
        for turn_id in plan.recent_ids:
            for message in self.messages_by_id[turn_id]:
                if isinstance(message, ModelRequest):
                    selected.append(replace(message, instructions=None,
                                            parts=[p for p in message.parts if not isinstance(p, SystemPromptPart)]))
                else:
                    selected.append(message)
        selected.extend(current)
        selected = deepcopy(selected)
        # Request normalization may merge an old final tool acknowledgement into
        # the new user request. Remove only orphan acknowledgements from that merge.
        calls = {p.tool_call_id for m in selected for p in m.parts if isinstance(p, ToolCallPart)}
        for message in selected:
            if isinstance(message, ModelRequest):
                message.parts = [p for p in message.parts
                                 if not isinstance(p, ToolReturnPart) or p.tool_call_id in calls]
        # Reference patterns use only remaining space; preserve the live exchange
        # and the selected conversation before adding optional examples.
        examples, example_ids = self._example_notes(min(8000, max(0, budget-message_bytes(selected))))
        selected = examples + selected
        return selected, {
            "enabled": self.builder.settings.enabled, "archive_turns": len(self.turns),
            "recent_turns": len(plan.recent_ids), "summarized_turns": plan.summarized_turns,
            "omitted_turns": plan.omitted_turns,
            "history_before_bytes": sum(turn.size_bytes for turn in self.turns),
            "messages_after_bytes": message_bytes(selected),
            "example_ids": example_ids, "example_bytes": message_bytes(examples) if examples else 0,
        }

    def _example_notes(self, budget: int):
        records, messages = [], []
        for example in self.examples[:2]:
            candidate_records = records + [example]
            candidate = [
                ModelRequest(parts=[UserPromptPart(
                    "Reference SQL patterns follow. Their dates, filters and assumptions belong to the "
                    "examples, not the current task. Adapt them to the current question and glossary; "
                    "verify schema and execute fresh SQL. These are examples, not conversation history."
                )]),
                ModelResponse(parts=[TextPart(encoded(candidate_records))]),
            ]
            if message_bytes(candidate) <= budget:
                records, messages = candidate_records, candidate
        return messages, [record["id"] for record in records]

    def recall(self, query: str, budget: int) -> str:
        return self.builder.recall(self.turns, query, budget)

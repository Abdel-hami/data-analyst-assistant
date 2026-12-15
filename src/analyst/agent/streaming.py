"""Stream the answer's explanation without exposing reasoning or tool arguments."""

from pydantic_core import from_json
from pydantic_ai.messages import (
    FinalResultEvent, PartDeltaEvent, PartStartEvent, ToolCallPart, ToolCallPartDelta,
)


def answer_stream(send):
    async def handle(ctx, events):
        parts, output_id, previous = {}, None, ""
        async for event in events:
            if isinstance(event, PartStartEvent) and isinstance(event.part, ToolCallPart):
                parts[event.index] = event.part
            elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, ToolCallPartDelta):
                if event.index in parts:
                    parts[event.index] = event.delta.apply(parts[event.index])
            elif isinstance(event, FinalResultEvent):
                output_id = event.tool_call_id
            else:
                continue
            part = next((part for part in parts.values() if part.tool_call_id == output_id), None)
            if part is None:
                continue
            try:
                data = (
                    from_json(part.args, allow_partial="trailing-strings")
                    if isinstance(part.args, str) else part.args
                )
            except ValueError:
                continue
            text = data.get("explanation") if isinstance(data, dict) else None
            if isinstance(text, str) and text != previous:
                previous = text
                send("answer", {"explanation": text})
    return handle

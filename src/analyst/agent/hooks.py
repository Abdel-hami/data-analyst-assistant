"""Mandatory context preparation and request limits, with model timing events."""

import json
import time

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UsageLimitExceeded

from analyst.agent.deps import Deps
from analyst.context.messages import message_bytes


class AgentRequestPolicy(AbstractCapability[Deps]):
    async def wrap_model_request(self, ctx, *, request_context, handler):
        parameters = request_context.model_request_parameters
        definitions = [{"name": tool.name, "description": tool.description,
                        "parameters": tool.parameters_json_schema}
                       for tool in parameters.function_tools + parameters.output_tools]
        fixed_bytes = ctx.deps.instruction_bytes + len(json.dumps(definitions).encode())
        if ctx.deps.context is not None:
            request_context.messages, stats = ctx.deps.context.prepare(
                request_context.messages, ctx.deps.max_context_bytes - fixed_bytes,
            )
            ctx.deps.emit("context_prepared", {
                "request": ctx.usage.requests + 1, **stats, "fixed_bytes": fixed_bytes,
            })
        size = message_bytes(request_context.messages) + fixed_bytes
        if size > ctx.deps.max_context_bytes:
            raise UsageLimitExceeded("Conversation exceeds the configured byte budget.")
        started = time.monotonic()
        ctx.deps.emit("model_request", {"request": ctx.usage.requests + 1, "context_bytes": size})
        try:
            response = await handler(request_context)
        except Exception as exc:
            ctx.deps.emit("model_failed", {"error_type": type(exc).__name__})
            raise
        ctx.deps.emit("model_response", {
            "duration_ms": round((time.monotonic()-started)*1000, 2),
            "input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens,
        })
        return response

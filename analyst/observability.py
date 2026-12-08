"""Model/tool timing and safe JSON logs. Full SQL/results stay in local trace storage."""

import json
import logging
import time
from functools import wraps

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UsageLimitExceeded

from analyst.deps import Deps
from analyst.context_adapter import message_bytes
from analyst.guardrails import PolicyError

logger = logging.getLogger("analyst")


def log_event(run_id: str, kind: str, details: dict) -> None:
    logger.info(json.dumps({"run_id": run_id, "event": kind, **details}))


def observed_tool(function):
    @wraps(function)
    def wrapped(ctx, *args, **kwargs):
        started = time.monotonic()
        ctx.deps.emit("tool_started", {"tool": function.__name__})
        try:
            result = function(ctx, *args, **kwargs)
        except Exception as exc:
            cause = exc.__cause__ or exc
            ctx.deps.emit("tool_failed", {
                "tool": function.__name__, "error_type": type(cause).__name__,
                "policy_rejection": isinstance(cause, PolicyError),
                "duration_ms": round((time.monotonic()-started)*1000, 2),
            })
            raise
        ctx.deps.emit("tool_completed", {
            "tool": function.__name__, "duration_ms": round((time.monotonic()-started)*1000, 2),
        })
        return result
    return wrapped


class RunTelemetry(AbstractCapability[Deps]):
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

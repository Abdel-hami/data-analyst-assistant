"""Model/tool timing and safe JSON logs. Full SQL/results stay in local trace storage."""

import json
import logging
import time
from functools import wraps

from analyst.errors import PolicyError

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

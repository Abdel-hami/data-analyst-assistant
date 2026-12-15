"""Public chat events. Internal traces remain in their existing storage/API."""

import asyncio
import json

from analyst.errors import ServiceError


VISIBLE_TOOLS = {"search_schema", "list_tables", "describe_table", "get_relationships", "run_sql"}


def public_run(run):
    return {
        "id": run.id, "session_id": run.session_id, "question": run.question,
        "status": run.status,
        "answer": run.answer.model_dump(include={"value", "explanation"}) if run.answer else None,
        "queries": [{"id": query.id, "sql": query.sql} for query in run.queries],
        "charts": [{"id": artifact.id, "filename": artifact.filename}
                   for artifact in run.artifacts if artifact.kind == "chart"],
    }


async def analysis_events(service, session_id: str, question: str):
    loop, queue = asyncio.get_running_loop(), asyncio.Queue()
    draft = ""

    def send(kind, data):
        loop.call_soon_threadsafe(queue.put_nowait, (kind, data))

    def forward(kind, data):
        nonlocal draft
        if kind == "run_started":
            send("started", {"run_id": data["run_id"]})
        elif kind in {"tool_started", "tool_completed", "tool_failed"}:
            if data["tool"] in VISIBLE_TOOLS:
                state = {"tool_started": "loading", "tool_completed": "completed", "tool_failed": "failed"}[kind]
                send("activity", {"tool": data["tool"], "state": state})
        elif kind in {"python_started", "python_finished"}:
            state = "loading" if kind == "python_started" else (
                "completed" if data["status"] == "succeeded" else "failed"
            )
            send("activity", {"tool": "execute_python", "state": state})
        elif kind == "chart_created":
            send("activity", {"tool": "visualization", "state": "completed"})
        elif kind == "query":
            send("query", {"id": data["id"], "sql": data["sql"]})
        elif kind == "answer":
            draft = data["explanation"]
            send("answer", {"explanation": draft})
        elif kind == "model_request" and draft:
            draft = ""  # Retract an output rejected by the existing validator.
            send("answer", {"explanation": ""})

    async def run():
        try:
            result = await service.run_analysis(session_id, question, on_event=forward)
            send("result", public_run(result))
        except ServiceError as exc:
            send("error", {"detail": str(exc)})
        except Exception:
            send("error", {"detail": "The analysis could not be completed. Please try again."})

    task = asyncio.create_task(run())
    try:
        while True:
            try:
                kind, data = await asyncio.wait_for(queue.get(), timeout=15)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            if kind in {"result", "error"}:
                break
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

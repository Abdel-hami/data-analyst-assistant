"""Local API for sessions, analysis runs and traces. User authentication is deferred."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from analyst.errors import ServiceError
from analyst.models import AskQuestion, CreateSession, RunRecord, RunSummary, Session
from analyst.runtime import Runtime
from analyst.streaming import analysis_events


def create_app(runtime: Runtime | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        app.state.runtime = runtime or Runtime()
        try:
            yield
        finally:
            await app.state.runtime.shutdown()

    app = FastAPI(title="Data Analyst Assistant", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError):
        headers = {"Retry-After": "1"} if exc.status_code == 429 else {}
        return JSONResponse(status_code=exc.status_code,
                            content={"error": exc.code, "detail": str(exc)}, headers=headers)

    def get_runtime(request: Request) -> Runtime:
        return request.app.state.runtime

    Service = Annotated[Runtime, Depends(get_runtime)]
    Limit = Annotated[int, Query(ge=1, le=100)]
    Offset = Annotated[int, Query(ge=0)]

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.post("/sessions", response_model=Session, status_code=201)
    def create_session(body: CreateSession, service: Service):
        return service.store.create_session(body.title)

    @app.get("/sessions", response_model=list[Session])
    def list_sessions(service: Service, limit: Limit = 50, offset: Offset = 0):
        return service.store.list_sessions(limit, offset)

    @app.get("/sessions/{session_id}", response_model=Session)
    def get_session(session_id: str, service: Service):
        return service.store.get_session(session_id)

    @app.get("/sessions/{session_id}/runs", response_model=list[RunSummary])
    def list_runs(session_id: str, service: Service, limit: Limit = 50, offset: Offset = 0):
        return service.store.list_runs(session_id, limit, offset)

    @app.post("/sessions/{session_id}/messages", response_model=RunRecord)
    async def ask(session_id: str, body: AskQuestion, service: Service):
        run = await service.run_analysis(session_id, body.question)
        status = {"failed": 502, "timed_out": 504, "budget_exceeded": 429,
                  "cancelled": 409, "interrupted": 503}.get(run.status, 200)
        return JSONResponse(status_code=status, content=run.model_dump(mode="json"),
                            headers={"Location": f"/runs/{run.id}"})

    @app.get("/runs/{run_id}", response_model=RunRecord)
    def get_run(run_id: str, service: Service):
        return service.get_run(run_id)

    @app.post("/sessions/{session_id}/messages/stream")
    async def ask_stream(session_id: str, body: AskQuestion, service: Service):
        service.store.get_session(session_id)
        return StreamingResponse(
            analysis_events(service, session_id, body.question), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/sessions/{session_id}/artifacts/{artifact_id}")
    def get_artifact(session_id: str, artifact_id: str, service: Service):
        service.store.get_session(session_id)
        artifact, path = service.artifacts.get(session_id, artifact_id)
        return FileResponse(path, media_type=artifact.media_type, filename=artifact.filename,
                            content_disposition_type="inline" if artifact.kind == "chart" else "attachment",
                            headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/runs/{run_id}/events")
    def events(run_id: str, service: Service, limit: Limit = 100, after: Offset = 0):
        return service.store.events(run_id, limit, after)

    @app.post("/runs/{run_id}/cancel", status_code=202)
    def cancel(run_id: str, service: Service):
        service.store.request_cancel(run_id)
        return {"run_id": run_id, "cancel_requested": True}

    frontend = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if (frontend / "index.html").is_file():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="frontend")

    return app


app = create_app()

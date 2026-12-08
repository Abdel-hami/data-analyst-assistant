"""Local conversation and trace storage, separate from the analytical database."""
# ses_cd13693f92d34578986c6cc2b8961583
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from analyst.errors import CapacityExceeded, NotFound, SessionBusy
from analyst.models import Answer, QueryRecord, RunRecord, RunStatus, RunSummary, Session, Usage

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, dataset_key TEXT NOT NULL, title TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    history_json TEXT NOT NULL DEFAULT '[]', active_run_id TEXT
);
CREATE INDEX IF NOT EXISTS sessions_dataset ON sessions(dataset_key, updated_at);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
    question TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL, finished_at TEXT, duration_ms REAL, error_code TEXT,
    answer_json TEXT, usage_json TEXT NOT NULL DEFAULT '{}', versions_json TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS runs_session ON runs(session_id, started_at);
CREATE INDEX IF NOT EXISTS runs_status ON runs(status, expires_at);
CREATE TABLE IF NOT EXISTS queries (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), record_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS queries_run ON queries(run_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(id),
    kind TEXT NOT NULL, details_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
"""


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class SessionStore:
    def __init__(self, path: Path, dataset_key: str):
        self.path = path.resolve()
        self.dataset_key = dataset_key

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=2)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise RuntimeError("Session database is newer than this application.")
            if version == 0:
                conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version=1; COMMIT;")
            self._recover(conn)

    @staticmethod
    def _recover(conn) -> None:
        now = timestamp()
        conn.execute(
            "UPDATE runs SET status='interrupted', error_code='worker_lost', finished_at=? "
            "WHERE status='running' AND expires_at<?", (now, now),
        )
        conn.execute(
            "UPDATE sessions SET active_run_id=NULL WHERE active_run_id IN "
            "(SELECT id FROM runs WHERE status='interrupted')"
        )

    def _session(self, conn, session_id: str):
        row = conn.execute(
            "SELECT * FROM sessions WHERE id=? AND dataset_key=?", (session_id, self.dataset_key)
        ).fetchone()
        if row is None:
            raise NotFound("Session not found.")
        return row

    def create_session(self, title: str = "New analysis") -> Session:
        if not title.strip() or len(title) > 200:
            raise ValueError("Session title must contain 1 to 200 characters.")
        session = Session(id=new_id("ses"), title=title, created_at=timestamp(), updated_at=timestamp())
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO sessions(id,dataset_key,title,created_at,updated_at) VALUES (?,?,?,?,?)",
                (session.id, self.dataset_key, title, session.created_at, session.updated_at),
            )
        return session

    def get_session(self, session_id: str) -> Session:
        with self.connect() as conn:
            return Session.model_validate(dict(self._session(conn, session_id)))

    def list_sessions(self, limit: int = 50, offset: int = 0) -> list[Session]:
        with self.connect() as conn:
            return [Session.model_validate(dict(row)) for row in conn.execute(
                "SELECT * FROM sessions WHERE dataset_key=? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (self.dataset_key, limit, offset),
            )]

    def history(self, session_id: str) -> str:
        with self.connect() as conn:
            return self._session(conn, session_id)["history_json"]

    def begin_run(
        self, session_id: str, question: str, versions: dict, timeout_s: float, active_limit: int,
    ) -> str:
        run_id = new_id("run")
        expires = (datetime.now(UTC) + timedelta(seconds=timeout_s + 10)).isoformat()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._recover(conn)
            if self._session(conn, session_id)["active_run_id"]:
                raise SessionBusy("This conversation already has a running analysis.")
            count = conn.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0]
            if count >= active_limit:
                raise CapacityExceeded("Too many active analyses. Try again shortly.")
            conn.execute(
                "INSERT INTO runs(id,session_id,question,status,started_at,expires_at,versions_json) "
                "VALUES (?,?,?,'running',?,?,?)",
                (run_id, session_id, question, timestamp(), expires, json.dumps(versions)),
            )
            conn.execute("UPDATE sessions SET active_run_id=? WHERE id=?", (run_id, session_id))
        return run_id

    def finish_run(
        self, run_id: str, status: RunStatus, usage: Usage, duration_ms: float,
        answer: Answer | None = None, history_json: str | None = None, error_code: str | None = None,
    ) -> RunStatus:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None or row["status"] != "running":
                return row["status"] if row else "interrupted"
            if row["cancel_requested"] and status == "succeeded":
                status, answer, history_json, error_code = "cancelled", None, None, "run_cancelled"
            conn.execute(
                "UPDATE runs SET status=?,finished_at=?,usage_json=?,duration_ms=?,answer_json=?, "
                "error_code=? WHERE id=?",
                (status, timestamp(), usage.model_dump_json(), duration_ms,
                 answer.model_dump_json() if answer else None, error_code, run_id),
            )
            if status == "succeeded" and history_json is not None:
                conn.execute(
                    "UPDATE sessions SET history_json=?,updated_at=? WHERE id=? AND active_run_id=?",
                    (history_json, timestamp(), row["session_id"], run_id),
                )
            conn.execute(
                "UPDATE sessions SET active_run_id=NULL WHERE id=? AND active_run_id=?",
                (row["session_id"], run_id),
            )
        return status

    def record_query(self, run_id: str, record: QueryRecord) -> None:
        with self.connect() as conn:
            conn.execute("INSERT INTO queries VALUES (?,?,?)",
                         (record.id, run_id, record.model_dump_json()))

    def event(self, run_id: str, kind: str, details: dict) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO events(run_id,kind,details_json,created_at) VALUES (?,?,?,?)",
                (run_id, kind, json.dumps(details), timestamp()),
            )

    @staticmethod
    def _summary(row) -> RunSummary:
        data = dict(row)
        data["answer"] = json.loads(row["answer_json"]) if row["answer_json"] else None
        data["usage"] = json.loads(row["usage_json"])
        return RunSummary.model_validate(data)

    def get_run(self, run_id: str) -> RunRecord:
        with self.connect() as conn:
            self._recover(conn)
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise NotFound("Run not found.")
            self._session(conn, row["session_id"])
            queries = [QueryRecord.model_validate_json(q[0]) for q in conn.execute(
                "SELECT record_json FROM queries WHERE run_id=? ORDER BY rowid", (run_id,)
            )]
        return RunRecord(**self._summary(row).model_dump(),
                         versions=json.loads(row["versions_json"]), queries=queries)

    def list_runs(self, session_id: str, limit: int = 50, offset: int = 0) -> list[RunSummary]:
        with self.connect() as conn:
            self._recover(conn)
            self._session(conn, session_id)
            return [self._summary(row) for row in conn.execute(
                "SELECT * FROM runs WHERE session_id=? ORDER BY started_at DESC LIMIT ? OFFSET ?",
                (session_id, limit, offset),
            )]

    def events(self, run_id: str, limit: int = 100, after: int = 0) -> list[dict]:
        self.get_run(run_id)
        with self.connect() as conn:
            return [{"id": row["id"], "kind": row["kind"], "created_at": row["created_at"],
                     "details": json.loads(row["details_json"])} for row in conn.execute(
                "SELECT * FROM events WHERE run_id=? AND id>? ORDER BY id LIMIT ?",
                (run_id, after, limit),
            )]

    def request_cancel(self, run_id: str) -> None:
        self.get_run(run_id)
        with self.connect() as conn:
            changed = conn.execute(
                "UPDATE runs SET cancel_requested=1 WHERE id=? AND status='running'", (run_id,)
            ).rowcount
            if not changed:
                raise SessionBusy("Run has already finished.")

    def cancellation_requested(self, run_id: str) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT cancel_requested FROM runs WHERE id=?", (run_id,)).fetchone()
            return row is not None and bool(row[0])

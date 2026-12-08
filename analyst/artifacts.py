"""Local durable artifacts and Python audit records, scoped to a conversation.

Only this component knows local paths. Replace it for object storage later.
"""

import hashlib
import re
from pathlib import Path
from uuid import uuid4

from analyst.errors import NotFound
from analyst.models import Artifact, PythonExecution

_EXTENSIONS = {"application/json": ".json", "text/csv": ".csv", "image/png": ".png"}


class ArtifactStore:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def run_dir(self, session_id: str, run_id: str) -> Path:
        if not re.fullmatch(r"ses_[a-f0-9]{32}", session_id) or not re.fullmatch(
            r"run_[a-f0-9]{32}", run_id
        ):
            raise NotFound("Artifact not found.")
        path = self.root / session_id / run_id
        if not path.resolve().is_relative_to(self.root):
            raise NotFound("Artifact not found.")
        return path

    def save(
        self, session_id, run_id, kind, filename, media_type, body: bytes, metadata=None
    ) -> Artifact:
        artifact_id = f"art_{run_id[4:]}_{uuid4().hex}"
        artifact = Artifact(
            id=artifact_id,
            session_id=session_id,
            run_id=run_id,
            kind=kind,
            filename=filename,
            media_type=media_type,
            size_bytes=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
            metadata=metadata or {},
        )
        directory = self.run_dir(session_id, run_id) / artifact_id
        directory.mkdir(parents=True)
        (directory / ("content" + _EXTENSIONS[media_type])).write_bytes(body)
        (directory / "metadata.json").write_text(
            artifact.model_dump_json(), encoding="utf-8"
        )
        return artifact

    def get(self, session_id: str, artifact_id: str) -> tuple[Artifact, Path]:
        match = re.fullmatch(r"art_([a-f0-9]{32})_[a-f0-9]{32}", artifact_id)
        if match is None:
            raise NotFound("Artifact not found.")
        directory = self.run_dir(session_id, "run_" + match[1]) / artifact_id
        if (
            not directory.resolve().is_relative_to(self.root)
            or not (directory / "metadata.json").is_file()
        ):
            raise NotFound("Artifact not found.")
        artifact = Artifact.model_validate_json(
            (directory / "metadata.json").read_text(encoding="utf-8")
        )
        path = directory / ("content" + _EXTENSIONS[artifact.media_type])
        if (
            artifact.session_id != session_id
            or not path.resolve().is_relative_to(self.root)
            or not path.is_file()
        ):
            raise NotFound("Artifact not found.")
        return artifact, path

    def read(self, session_id, artifact_id, max_bytes: int) -> tuple[Artifact, bytes]:
        artifact, path = self.get(session_id, artifact_id)
        if path.stat().st_size > max_bytes:
            raise ValueError("Artifact exceeds the input byte budget.")
        body = path.read_bytes()
        if (
            len(body) != artifact.size_bytes
            or hashlib.sha256(body).hexdigest() != artifact.sha256
        ):
            raise ValueError("Artifact content does not match its recorded checksum.")
        return artifact, body

    def save_execution(self, execution: PythonExecution) -> None:
        directory = self.run_dir(execution.session_id, execution.run_id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{execution.id}.json").write_text(
            execution.model_dump_json(), encoding="utf-8"
        )

    def list_run(
        self, session_id, run_id
    ) -> tuple[list[Artifact], list[PythonExecution]]:
        directory = self.run_dir(session_id, run_id)
        artifacts = [
            Artifact.model_validate_json(p.read_text(encoding="utf-8"))
            for p in sorted(directory.glob("art_*/metadata.json"))
        ]
        executions = [
            PythonExecution.model_validate_json(p.read_text(encoding="utf-8"))
            for p in sorted(directory.glob("py_*.json"))
        ]
        return artifacts, sorted(
            executions, key=lambda record: (record.started_at, record.id)
        )

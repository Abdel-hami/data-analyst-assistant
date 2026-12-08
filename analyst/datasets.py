"""Complete, bounded SQL results exported once as typed pandas JSON tables."""

import json
import time

import pandas as pd

from analyst.guardrails import PolicyError
from analyst.models import QueryRecord
from analyst.sessions import new_id


def export_dataset(
    read,
    artifacts,
    session_id,
    run_id,
    query,
    versions,
    limits,
    preview_rows,
    record_query,
    preview_bytes=32_768,
):
    started = time.monotonic()
    columns, rows, truncated = read(
        query, max_rows=limits.dataset_rows, max_bytes=limits.dataset_bytes
    )
    if truncated:
        raise PolicyError(
            "Dataset export is incomplete: aggregate/filter the query or increase export budgets."
        )
    if len(columns) != len(set(columns)):
        raise PolicyError("Use unique column aliases before exporting a dataset.")
    frame = pd.DataFrame.from_records(rows, columns=columns)
    # Avoid pandas 3-specific string extension metadata in older sandbox images.
    for column in frame.select_dtypes(include="str").columns:
        frame[column] = frame[column].astype(object)
    body = frame.to_json(orient="table", index=False, date_format="iso").encode()
    if len(body) > limits.dataset_bytes:
        raise PolicyError("Serialized dataset exceeds the export byte budget.")
    preview, used = [], 0
    for row in rows[:preview_rows]:
        used += len(json.dumps(list(row), ensure_ascii=False).encode()) + 2
        if used > preview_bytes:
            break
        preview.append(list(row))
    query_id = new_id("qry")
    artifact = artifacts.save(
        session_id,
        run_id,
        "dataset",
        "dataset.json",
        "application/json",
        body,
        {
            "query_id": query_id,
            "sql": query,
            "versions": versions,
            "rows": len(frame),
            "columns": columns,
            "dtypes": {c: str(t) for c, t in frame.dtypes.items()},
            "complete": True,
            "preview": preview[:5],
            "preview_truncated": len(rows) > min(5, len(preview)),
        },
    )
    record_query(
        QueryRecord(
            id=query_id,
            sql=query,
            columns=columns,
            rows=preview,
            truncated=len(rows) > len(preview),
            duration_ms=round((time.monotonic() - started) * 1000, 2),
            dataset_id=artifact.id,
        )
    )
    return artifact

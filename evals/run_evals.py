"""Runs every question through the agent and scores it.

    python -m evals.run_evals            # all questions
    python -m evals.run_evals q04 q06    # only these ids

Compare accuracy, latency, and failures after changes; improvements can affect any of them.
Each run is saved to evals/results/ so you can compare runs and debug failures.
"""
import json
import sys
import asyncio
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

from analyst import config
from analyst.guardrails import run_readonly_query
from analyst.runtime import Runtime
from analyst.sessions import new_id

HERE = Path(__file__).parent


def gold_answer(conn, sql: str) -> str:
    cols, rows, truncated = run_readonly_query(conn, sql, 1, config.QUERY_TIMEOUT_S)
    if truncated or len(rows) != 1 or len(cols) != 1:
        raise ValueError("Reference SQL must return exactly one row and one column.")
    return str(rows[0][0])


def to_number(s: str) -> Decimal | None:
    try:
        value = Decimal(s.strip())
        return value if value.is_finite() else None
    except InvalidOperation:
        return None


def is_correct(
    kind: str, gold: str, got: str | None, *,
    absolute_tolerance: float = 0, relative_tolerance: float = 0,
) -> bool:
    if got is None:
        return False
    if kind in {"integer", "number"}:
        expected, actual = to_number(gold), to_number(got)
        if expected is None or actual is None:
            return False
        if kind == "integer":
            return expected == actual and actual == actual.to_integral_value()
        tolerance = max(
            Decimal(str(absolute_tolerance)), abs(expected) * Decimal(str(relative_tolerance))
        )
        return abs(expected - actual) <= tolerance
    return gold.strip().casefold() == got.strip().casefold()


async def evaluate(runtime: Runtime, cases: list[dict]) -> dict:
    results, passed = [], 0
    try:
        conn = runtime.source.connect()
        try:
            for case in cases:
                cols, rows, truncated = runtime.source.query(conn, case["gold_sql"], 1,
                                                            config.QUERY_TIMEOUT_S)
                if truncated or len(rows) != 1 or len(cols) != 1:
                    raise ValueError("Reference SQL must return exactly one row and one column.")
                gold = str(rows[0][0])
                session = runtime.store.create_session(case["id"])
                run = await runtime.run_analysis(session.id, case["question"])
                answer = run.answer
                got = answer.value if answer else None
                ok = run.status == "succeeded" and is_correct(
                    case["type"], gold, got,
                    absolute_tolerance=case.get("absolute_tolerance", 0),
                    relative_tolerance=case.get("relative_tolerance", 0),
                )
                passed += ok
                print(f"{'PASS' if ok else 'FAIL'}  {case['id']} [{run.status}]  gold={gold}  got={got}")
                results.append({
                    **case, "gold": gold, "got": got, "passed": ok,
                    "agent_sql": answer.sql if answer else None,
                    "error": run.error_code, "seconds": (run.duration_ms or 0) / 1000,
                    "run": run.model_dump(mode="json"),
                    "context": [event["details"] for event in runtime.store.events(run.id)
                                if event["kind"] == "context_prepared"],
                })
        finally:
            runtime.source.close(conn)
    finally:
        await runtime.shutdown()
    return {"score": passed, "total": len(cases), "cases": results}


def main() -> None:
    only = set(sys.argv[1:])
    cases = yaml.safe_load((HERE / "questions.yaml").read_text(encoding="utf-8"))
    unknown = only - {case["id"] for case in cases}
    if unknown:
        raise SystemExit(f"Unknown evaluation IDs: {', '.join(sorted(unknown))}")
    if only:
        cases = [case for case in cases if case["id"] in only]
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"{new_id('eval')}.json"
    runtime = Runtime(state_path=path.with_suffix(".db"))
    report = asyncio.run(evaluate(runtime, cases))
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nScore: {report['score']}/{report['total']}")
    print(f"Saved {path}")
    raise SystemExit(0 if report["score"] == report["total"] else 1)


if __name__ == "__main__":
    main()

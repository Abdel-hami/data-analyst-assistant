"""Evaluate ordered follow-ups in one fresh session, optionally with context off/on.

    python -m evals.run_conversation --check-references  # no model calls
    python -m evals.run_conversation                     # context enabled
    python -m evals.run_conversation --context off
    python -m evals.run_conversation --compare
"""

import argparse
import asyncio
import json
from dataclasses import asdict, replace
from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp

from analyst import config
from analyst.context.policy import ContextSettings
from analyst.sql.source import QueryError, SQLiteSource
from analyst.errors import PolicyError
from analyst.runtime import Runtime
from analyst.ids import new_id
from datetime import UTC, datetime
from evals.scoring import is_correct

HERE = Path(__file__).parent


def load_conversation(path: Path | None = None) -> dict:
    return yaml.safe_load((path or HERE / "conversations.yaml").read_text(encoding="utf-8"))


def correct_value(case: dict, value: str | None) -> bool:
    return is_correct(case["type"], case["expected_answer"], value,
                      absolute_tolerance=case.get("absolute_tolerance", 0))


def order_scope(sql: str) -> str:
    """Project the participating order IDs before aggregation, keeping FROM/WHERE.

    This supports direct SELECTs over orders, including joins, date ranges and IN
    subqueries. Reject shapes we cannot safely audit rather than guessing a scope.
    """
    query = sqlglot.parse_one(sql, read="sqlite")
    if not isinstance(query, exp.Select) or any(
        query.args.get(key) is not None for key in ("group", "having", "qualify")
    ):
        raise ValueError("Scope audit requires a SELECT without GROUP BY, HAVING or QUALIFY.")
    orders = [table for table in query.find_all(exp.Table)
              if table.name.casefold() == "orders" and table.find_ancestor(exp.Select) is query]
    if len(orders) != 1:
        raise ValueError("Scope audit requires one direct orders table in the outer SELECT.")
    query.set("expressions", [exp.column("order_id", table=orders[0].alias_or_name, quoted=True)])
    query.set("distinct", exp.Distinct())
    for key in ("order", "limit", "offset"):
        query.set(key, None)
    return query.sql(dialect="sqlite")


def expected_order_scope(scope: dict) -> str:
    """All turns concern delivered orders with items; null means no year/state filter."""
    conditions = ["o.order_status = " + exp.Literal.string(scope["order_status"]).sql()]
    if scope["year"] is not None:
        conditions.append("strftime('%Y', o.order_purchase_timestamp) = "
                          + exp.Literal.string(str(int(scope["year"]))).sql())
    if scope["customer_state"] is not None:
        conditions.append("c.customer_state = " + exp.Literal.string(scope["customer_state"]).sql())
    if scope.get("month_start") is not None:
        conditions.append("CAST(strftime('%m', o.order_purchase_timestamp) AS INTEGER) >= "
                          + str(int(scope["month_start"])))
    if scope.get("month_end") is not None:
        conditions.append("CAST(strftime('%m', o.order_purchase_timestamp) AS INTEGER) <= "
                          + str(int(scope["month_end"])))
    if scope.get("require_delivery_dates"):
        conditions.extend(("o.order_delivered_customer_date IS NOT NULL",
                           "o.order_estimated_delivery_date IS NOT NULL"))
    return (
        "SELECT DISTINCT o.order_id FROM orders o "
        "JOIN customers c ON c.customer_id = o.customer_id "
        "WHERE EXISTS (SELECT 1 FROM order_items i WHERE i.order_id = o.order_id) AND "
        + " AND ".join(conditions)
    )


def check_scope(source, conn, sql: str, scope: dict, timeout_s: float) -> dict:
    """Compare effective order sets on the current dataset, not SQL spelling.

    Scope agreement does not prove metric or join-cardinality correctness; the
    independent scalar-answer check is also required. Unsupported SQL fails closed.
    """
    try:
        actual, expected = order_scope(sql), expected_order_scope(scope)
        audit = f"""
            WITH eval_actual_orders AS ({actual}), eval_expected_orders AS ({expected})
            SELECT
              (SELECT COUNT(*) FROM (
                SELECT order_id FROM eval_expected_orders
                EXCEPT SELECT order_id FROM eval_actual_orders)) AS missing_orders,
              (SELECT COUNT(*) FROM (
                SELECT order_id FROM eval_actual_orders
                EXCEPT SELECT order_id FROM eval_expected_orders)) AS unexpected_orders
        """
        _, rows, truncated = source.query(conn, audit, 1, timeout_s, max_bytes=1024)
        if truncated or len(rows) != 1:
            raise ValueError("Scope audit did not return one complete result.")
        missing, unexpected = rows[0]
        return {"passed": missing == 0 and unexpected == 0,
                "missing_orders": missing, "unexpected_orders": unexpected, "error": None}
    except (ValueError, sqlglot.errors.ParseError, PolicyError, QueryError) as exc:
        return {"passed": False, "missing_orders": None, "unexpected_orders": None,
                "error": f"{type(exc).__name__}: {exc}"}


def check_references(source, conn, cases: list[dict], timeout_s: float) -> None:
    """Fail before model calls if dataset answers or reference scopes have changed."""
    for case in cases:
        cols, rows, truncated = source.query(conn, case["gold_sql"], 1, timeout_s)
        if truncated or len(cols) != 1 or len(rows) != 1:
            raise ValueError(f"{case['id']}: reference SQL must return one scalar.")
        got = str(rows[0][0])
        if not correct_value(case, got):
            raise ValueError(f"{case['id']}: reference returned {got}; expected {case['expected_answer']}.")
        scope = check_scope(source, conn, case["gold_sql"], case["expected_scope"], timeout_s)
        if not scope["passed"]:
            raise ValueError(f"{case['id']}: reference scope disagrees with expected_scope: {scope}")


async def evaluate_conversation(runtime: Runtime, conversation: dict) -> dict:
    """Create ONE session; pass only each question to the real runtime, in order."""
    results = []
    conn = None
    try:
        if runtime.source.dialect != "SQLite":
            raise ValueError("This Olist scope audit currently supports the SQLite source only.")
        conn = runtime.source.connect()
        timeout = runtime.limits.query_timeout_s
        check_references(runtime.source, conn, conversation["turns"], timeout)
        session = runtime.store.create_session(conversation["name"])
        for case in conversation["turns"]:
            run = await runtime.run_analysis(session.id, case["question"])
            answer = run.answer
            answer_ok = run.status == "succeeded" and correct_value(case, answer.value if answer else None)
            scope = (check_scope(runtime.source, conn, answer.sql, case["expected_scope"], timeout)
                     if run.status == "succeeded" and answer and answer.sql else
                     {"passed": False, "missing_orders": None, "unexpected_orders": None,
                      "error": "No successful SQL answer."})
            events = runtime.store.events(run.id)
            ok = answer_ok and scope["passed"]
            print(f"{'PASS' if ok else 'FAIL'} {case['id']} [{run.status}] "
                  f"expected={case['expected_answer']} got={answer.value if answer else None} "
                  f"scope={'PASS' if scope['passed'] else 'FAIL'}")
            results.append({
                **case, "passed": ok, "answer_correct": answer_ok, "scope_check": scope,
                "run": run.model_dump(mode="json"),
                "context": [e["details"] for e in events if e["kind"] == "context_prepared"],
                "recall_calls": sum(e["kind"] == "tool_started" and
                                    e["details"].get("tool") == "recall_history" for e in events),
            })
        usages = [case["run"]["usage"] for case in results]
        costs = [usage["estimated_cost_usd"] for usage in usages]
        return {
            "session_id": session.id, "context_settings": asdict(runtime.context_settings),
            "score": sum(case["passed"] for case in results), "total": len(results),
            "answer_score": sum(case["answer_correct"] for case in results),
            "scope_score": sum(case["scope_check"]["passed"] for case in results),
            "usage": {key: sum(usage[key] for usage in usages)
                      for key in ("requests", "tool_calls", "input_tokens", "output_tokens")},
            "estimated_cost_usd": sum(costs) if costs and all(c is not None for c in costs) else None,
            "duration_ms": round(sum(case["run"]["duration_ms"] or 0 for case in results), 2),
            "recall_calls": sum(case["recall_calls"] for case in results), "cases": results,
        }
    finally:
        try:
            if conn is not None:
                runtime.source.close(conn)
        finally:
            await runtime.shutdown()


async def run_evaluation(conversation: dict, path: Path, modes: list[str]) -> dict:
    app_settings = config.Settings.from_env()
    settings = ContextSettings.from_env()
    report = {"name": conversation["name"], "created_at": datetime.now(UTC).isoformat(), "variants": {}}
    for mode in modes:
        print(f"\nContext {mode}: one fresh session, {len(conversation['turns'])} ordered questions")
        state_path = path.with_name(f"{path.stem}_{mode}.db")
        runtime = Runtime(state_path=state_path, context_settings=replace(settings, enabled=mode == "on"),
                          settings=app_settings)
        result = await evaluate_conversation(runtime, conversation)
        result["trace_database"] = str(state_path.resolve())
        report["variants"][mode] = result
        # Preserve a completed baseline even if the second variant cannot finish.
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Score: {result['score']}/{result['total']} "
              f"(answers {result['answer_score']}, scopes {result['scope_score']})")
        print(f"Input tokens: {result['usage']['input_tokens']}; "
              f"agent duration: {result['duration_ms']/1000:.2f}s")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path,
                        help="Conversation YAML path; defaults to evals/conversations.yaml.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--context", choices=("on", "off"), default="on")
    group.add_argument("--compare", action="store_true", help="Run off, then on, with separate fresh sessions.")
    group.add_argument("--check-references", action="store_true", help="Verify gold SQL/scopes without model calls.")
    args = parser.parse_args()
    conversation = load_conversation(args.fixture)
    if args.check_references:
        source = SQLiteSource(config.Settings.from_env().db_path)
        conn = source.connect()
        try:
            check_references(source, conn, conversation["turns"], config.RunLimits.from_env().query_timeout_s)
        finally:
            source.close(conn)
        print(f"Verified {len(conversation['turns'])} reference answers and scopes; no model calls.")
        return
    directory = HERE / "results"
    directory.mkdir(exist_ok=True)
    path = directory / f"{new_id('conversation')}.json"
    report = asyncio.run(run_evaluation(conversation, path, ["off", "on"] if args.compare else [args.context]))
    print(f"Saved {path}")
    raise SystemExit(0 if all(r["score"] == r["total"] for r in report["variants"].values()) else 1)


if __name__ == "__main__":
    main()

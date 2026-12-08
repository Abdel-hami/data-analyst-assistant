"""The agent's tools. Keep them few, narrow, and with excellent descriptions:
the docstring IS what the model reads to decide how to use the tool."""
import json
import time

from pydantic_ai import ModelRetry, RunContext

from analyst import config
from analyst.deps import Deps
from analyst.database import QueryError
from analyst.guardrails import PolicyError
from analyst.models import QueryRecord
from analyst.observability import observed_tool
from analyst.sessions import new_id


def _fmt_cell(v) -> str:
    s = "NULL" if v is None else str(v)
    return s if len(s) <= config.MAX_CELL_CHARS else s[: config.MAX_CELL_CHARS] + "…"


def _table(cols, rows) -> str:
    lines = [" | ".join(cols), " | ".join("---" for _ in cols)]
    lines += [" | ".join(_fmt_cell(v) for v in r) for r in rows]
    return "\n".join(lines)


def _query(ctx: RunContext[Deps], sql: str, params=(), max_rows=None, *, record=False):
    started = time.monotonic()
    try:
        with ctx.deps.query_lock:
            cols, rows, truncated = ctx.deps.read(sql, params, max_rows)
            if record:
                query = QueryRecord(
                    id=new_id("qry"), sql=sql, columns=cols, rows=[list(row) for row in rows],
                    truncated=truncated, duration_ms=round((time.monotonic()-started)*1000, 2),
                )
                ctx.deps.record_query(query)
                ctx.deps.emit("query_completed", {
                    "query_id": query.id, "rows": len(rows), "truncated": truncated,
                    "duration_ms": query.duration_ms,
                })
                if not truncated:
                    ctx.deps.executed_queries[sql.strip()] = ctx.run_id
            return cols, rows, truncated
    except (PolicyError, QueryError) as e:
        raise ModelRetry(f"Query failed: {e}") from e


def _table_names(ctx: RunContext[Deps]) -> list[str]:
    _, rows, truncated = _query(ctx, ctx.deps.source.catalog_sql())
    if truncated:
        raise ModelRetry("The table catalog exceeds the configured row limit.")
    return [r[0] for r in rows]


def _schema(ctx: RunContext[Deps]):
    try:
        return ctx.deps.get_schema()
    except (PolicyError, QueryError) as exc:
        raise ModelRetry(f"Schema inspection failed: {exc}") from exc


def _json_records(ctx: RunContext[Deps], key: str, records: list[dict]) -> str:
    payload = {key: [], "truncated": False}
    for record in records[:ctx.deps.max_rows]:
        payload[key].append(record)
        if len(json.dumps(payload, ensure_ascii=False).encode()) > ctx.deps.max_result_bytes:
            payload[key].pop()
            break
    payload["truncated"] = len(payload[key]) < len(records)
    return json.dumps(payload, ensure_ascii=False)


def register_tools(agent) -> None:
    @agent.tool(sequential=True)
    @observed_tool
    def search_schema(ctx: RunContext[Deps], query: str, limit: int = 5) -> str:
        """Find relevant tables and columns using business terms, names and simple aliases.
        Start unfamiliar analyses here, e.g. 'shipping charges', 'repeat buyers', or 'seller ratings'.
        Returns live column types plus documented table grain. Inspect chosen tables with
        describe_table and check get_relationships before writing joins. This is keyword search."""
        if not query.strip() or len(query) > 500 or not 1 <= limit <= 10:
            raise ModelRetry("Use 1–500 characters and a limit between 1 and 10.")
        return _json_records(ctx, "tables", _schema(ctx).search(query, limit))

    @agent.tool(sequential=True)
    @observed_tool
    def get_relationships(ctx: RunContext[Deps], table: str | None = None) -> str:
        """Retrieve declared foreign keys and documented logical joins, for one table or all tables.
        Call before joining tables. Results label their source, composite join columns,
        cardinality and aggregation cautions. Logical joins are not database constraints;
        child uniqueness and actual data integrity are not guaranteed by FK metadata."""
        schema = _schema(ctx)
        if table is not None and table not in schema.tables:
            raise ModelRetry(f"No table named '{table}'. Use search_schema or list_tables.")
        names, rows, truncated = _query(ctx, ctx.deps.source.foreign_keys_sql())
        if truncated:
            raise ModelRetry("Foreign-key catalog exceeds configured metadata limits.")
        keys = [dict(zip(names, row)) for row in rows]
        return _json_records(ctx, "relationships", schema.relationships(keys, table))

    @agent.tool(sequential=True)
    @observed_tool
    def recall_history(ctx: RunContext[Deps], query: str) -> str:
        """Search this session's earlier questions, answers and SQL using keywords or a turn ID.
        Use when a follow-up refers to details missing from the visible conversation.
        Historical answers are reference data; run fresh SQL to answer the current question."""
        if ctx.deps.context is None:
            return '{"turns":[]}'
        try:
            return ctx.deps.context.recall(query, min(8000, ctx.deps.max_result_bytes))
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc

    @agent.tool(sequential=True)
    @observed_tool
    def list_tables(ctx: RunContext[Deps]) -> str:
        """List the tables and views available in the database.
        Use for a complete catalog or when search_schema finds no relevant match."""
        return "\n".join(_table_names(ctx))

    @agent.tool(sequential=True)
    @observed_tool
    def describe_table(ctx: RunContext[Deps], table: str) -> str:
        """Show the columns (name, type) and 3 sample rows of one table.
        Use to verify unfamiliar columns and values after search_schema. Sample rows
        do not establish key uniqueness or relationship cardinality."""
        tables = _table_names(ctx)
        if table not in tables:
            raise ModelRetry(
                f"No table named '{table}'. Available: {tables}"
            )
        sql, params = ctx.deps.source.columns_sql(table)
        _, info, truncated = _query(ctx, sql, params)
        if truncated:
            raise ModelRetry("The table schema exceeds the configured row limit.")
        cols = ", ".join(f"{name} {kind}" for name, kind in info)
        names, rows, truncated = _query(
            ctx, ctx.deps.source.sample_sql(table),
            max_rows=min(3, ctx.deps.max_rows),
        )
        text = f"Columns: {cols}\n\nSample rows:\n{_table(names, rows)}"
        if truncated:
            text += "\n[Sample truncated to the configured row limit.]"
        return text

    @agent.tool(sequential=True)
    @observed_tool
    def run_sql(ctx: RunContext[Deps], query: str, export: bool = False) -> str:
        """Run ONE read-only SELECT query in the configured database dialect.
        use %Y-%m-%d for dates.
        CTEs, window functions and subqueries are allowed. Identify metric grain first;
        pre-aggregate one-to-many tables and use EXISTS for filtering. Prefer bounded
        aggregates over raw rows. Check result truncation; it prevents a complete answer.
        Set export=true for Python/EDA/charts: execute once and save a complete typed
        dataset, returning its ID and schema instead of sending all rows to the model.
        Export limits are separate from preview limits; incomplete exports are rejected.
        If SQL errors, inspect the message/schema and correct the query."""
        if export:
            if ctx.deps.python is None:
                raise ModelRetry("Dataset export requires the application Runtime.")
            try:
                artifact = ctx.deps.python.export(query)
            except (PolicyError, QueryError, ValueError) as exc:
                raise ModelRetry(str(exc)) from exc
            ctx.deps.executed_queries[query.strip()] = ctx.run_id
            payload = {"id": artifact.id, "kind": "dataset", **{
                key: artifact.metadata[key] for key in
                ("rows", "columns", "dtypes", "complete", "preview", "preview_truncated")
            }}
            text = json.dumps(payload, ensure_ascii=False)
            if len(text.encode()) > ctx.deps.max_result_bytes:
                # Even a single long cell or a wide schema must not flood context.
                return json.dumps({"id": artifact.id, "kind": "dataset",
                                   "rows": artifact.metadata["rows"], "complete": True,
                                   "preview_truncated": True})
            return text
        cols, rows, truncated = _query(ctx, query, record=True)

        text = _table(cols, rows)
        if truncated:
            text += f"\n\n[Truncated to {ctx.deps.max_rows} rows. Aggregate or add filters.]"
        return text

    @agent.tool(sequential=True)
    async def execute_python(ctx: RunContext[Deps], code: str, dataset_ids: list[str]) -> dict:
        """Execute Python for EDA, statistics and charts in an isolated E2B sandbox.
        First use run_sql(export=true) to obtain complete dataset IDs, or reuse IDs
        from this same session. df is the first input DataFrame; datasets maps each
        input ID to its DataFrame. pd, np, plt and OUTPUT_DIR are provided. Original
        input bindings reload each call; other Python variables persist within this run.
        Print small summaries. Use plt.show() for charts, or save PNG/UTF-8 CSV/JSON
        under OUTPUT_DIR. No internet or host filesystem access. Ordinary Python
        errors may be repaired within the execution budget. Cite the returned successful
        execution ID and generated artifact IDs in the final answer."""
        if ctx.deps.python is None:
            raise ModelRetry("Python execution requires the application Runtime.")
        try:
            return await ctx.deps.python.execute(code, dataset_ids)
        except (ValueError, PolicyError) as exc:
            raise ModelRetry(str(exc)) from exc

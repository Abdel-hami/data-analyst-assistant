# Data Analyst Assistant

A read-only SQLite analyst with a shared run service, persistent local conversations,
a FastAPI API, five schema/SQL tools, a session-history recall tool, ten single-question
evaluation cases, and a 20-question medium/hard conversation evaluation.

Python, EDA and charts run in an E2B sandbox through one additional tool. SQL exports
complete datasets once; Python reads those saved datasets and returns PNG/CSV/JSON
artifacts. See [the Python analysis walkthrough](docs/python-analysis.md) for the flow,
components, limits, observability and examples.

Conversation context is now selected and compacted before each model call. The original
successful messages remain in session storage. See [the context engineering walkthrough](docs/context-engineering.md)
for the implementation steps, settings, comparison procedure and future backend changes.

See [architecture and ownership](docs/architecture.md) for the package boundaries,
dependency rules, configuration, and migration validation.

## Setup

Requires Python 3.12+ and uv. From the project directory:

```powershell
uv sync --locked
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set `MODEL` and the corresponding provider API key in `.env`. Relative paths are
resolved from the workspace root. An editable checkout uses the project directory,
regardless of your working directory. For an installed wheel, set `ANALYST_HOME` in
the shell to your data/configuration workspace; otherwise the current directory is used.
The runtime loads that workspace's `.env` at startup. Importing the package does not load it.
The default dataset is `data/olist.db`. The glossary is required and cannot be empty.

To build the database from Olist CSVs, place them in `data/olist_data/` and run:

```powershell
uv run python scripts/load_olist.py
```

This replaces the database. Keep `.env`, database files, CSVs, and eval results out of Git.

## Run

### Chat interface

The React chat shows grouped tool activities, streams the assistant's answer, and
displays executed SQL and charts. It omits model iterations, reasoning, execution
times, dataset previews and raw tool outputs. History opens saved conversations;
the interface does not poll for updates.

For development, start the API and frontend in separate terminals:

```powershell
uv run uvicorn analyst.api:app --host 127.0.0.1 --port 8000
```

```powershell
cd frontend
npm ci
npm run dev
```

Use Node.js 22.12+ or 24+. Vite forwards `/api` to port 8000; set
`ANALYST_API_URL` to use a different backend address. For a single-server build,
run `npm run build` inside `frontend`, restart the API and open
`http://127.0.0.1:8000`. FastAPI serves `frontend/dist` when present.
`VITE_API_BASE_URL` optionally overrides the frontend API base; separate-origin
deployments must configure CORS at their reverse proxy.

`POST /sessions/{session_id}/messages/stream` adds an SSE transport to the existing
run service. It sends only tool activity, answer text, executed SQL and the final
public result. Output validation still runs to completion; rejected drafts are
retracted and a failed run never publishes a final answer. Stop uses the existing
cancellation endpoint. Disconnecting cancels and finalizes the run, retaining its
trace. The JSON API, CLI, limits, session history and artifact storage are unchanged.

Run `npm test` and `npm run build` inside `frontend` for frontend checks.

### CLI

```powershell
uv run python main.py
# Equivalent:
uv run python -m analyst.cli
# Installed console entry point:
uv run analyst
# Resume the session ID printed by the CLI:
uv run python main.py --session ses_your_session_id
uv run python main.py --list-sessions
# Print safe JSON model/tool/run events to stderr:
uv run python main.py --verbose
```

Conversation history persists in `STATE_DB_PATH` (default `var/sessions.db`). Each SQL answer must match
a successful, untruncated query executed for that question. Python answers cite successful
current-run execution IDs and may reuse a saved dataset from the same session.
This checks execution provenance;
the model must still check analytical correctness. Unanswerable questions can return a null
value and empty SQL with an explanation.

SQL, schema inspection, and sample reads share the same timeout and row-limit enforcement.
Tools run sequentially on a separate read-only connection for each run. The runtime interrupts
unfinished SQL and closes the connection on success, failure, timeout, or cancellation.

## Schema discovery and SQL patterns

For unfamiliar data, the agent can call `search_schema(query)` to find relevant tables and
columns by business terms, descriptions and a small alias map. `describe_table` verifies
column values; `get_relationships(table=None)` supplies join keys, cardinality notes and
aggregation cautions. Declared foreign keys and documented logical joins have separate
source labels. Olist was imported without declared foreign keys, so its logical joins
and table grains are documented in `data/schema_catalog.json` and checked against the live
schema before being returned. Matching column names alone never create inferred joins.

The runtime loads `data/sql_examples.json` once per instance and retrieves at most two
compatible examples for each question. The 14 examples cover CTEs, multiple CTEs, LAG/LEAD,
ROW_NUMBER, DENSE_RANK, running totals, rolling windows, conditional aggregation, cohorts,
RFM, Pareto thresholds, self joins, EXISTS and anti joins. Each includes its question,
SQL, required columns, grain and assumptions; its question differs from the evaluation
questions. This is curated reference material, with no automatic learning or answer cache.

Retrieval uses deterministic keyword overlap and aliases in memory. It makes no model or
embedding calls and uses no vector database. It is not a general semantic search engine;
short follow-ups without metric keywords may retrieve no examples. Normal conversation
context and history recall still apply. Examples with missing required tables/columns or
a different SQL dialect are excluded.

Reference examples enter only the model's working context, use at most 8,000 serialized
bytes, and never displace already-selected history or the live exchange. Whole examples
that do not fit are omitted. Examples apply with either history-compaction setting, so
`--compare` continues comparing context selection with the same catalog in both variants.
Example dates/filters are historical parameters to adapt, not current user requirements.
Fresh current-run SQL execution remains mandatory, and original history is preserved.

`examples_retrieved` events list candidate IDs; each `context_prepared` event records the
actual `example_ids` and `example_bytes` included for that request. Run versions fingerprint
the example catalog and schema descriptions as well as prompt/glossary changes. SQL example
content and schema tool results stay outside routine logs. If metadata retrieval exceeds
the configured limits, optional examples are skipped; targeted `describe_table` remains
available. Schema/FK tool queries share SQL deadlines, row limits and result-byte limits,
and bounded JSON responses explicitly report truncation. Metadata is cached per run.

Configure alternative approved catalogs with `SCHEMA_CATALOG_PATH` and `SQL_EXAMPLES_PATH`;
defaults are the two files above. Restart after editing them. For another dataset/backend,
provide matching descriptions/examples and implement the source adapter's schema/FK SQL;
the retrieval and context code remain separate from the driver. The bundled patterns use
SQLite. Some examples return multiple rows; the existing final-answer contract is unchanged.

All 14 example queries were executed read-only against Olist within the default query and
result limits. Offline tests also check calendar gaps, threshold-crossing Pareto inclusion,
real-person identity, cohort history, RFM order grain and unbiased seller-order reviews.
These are checks of the reference material and mechanics; rerun the conversation evaluation
with the same model to measure whether agent accuracy improves. Existing scope-audit query
shape limitations still apply to valid queries that aggregate behind an outer CTE.

## Evaluate

These commands call your configured model and may incur API charges:

```powershell
uv run python -m evals.run_evals
uv run python -m evals.run_evals q04 q06
```

Counts compare exactly. Money and averages have explicit tolerances in `evals/questions.yaml`.
Reference SQL must produce exactly one scalar; independently verify the reference definitions.
Reports are saved to `evals/results/`, with a separate trace database beside each report.
Each case uses a fresh session through the same runtime as the CLI and API. Evaluations
do not write to your normal session database. Reports include run IDs, queries, versions,
usage and duration. Failed cases produce a nonzero exit code.

The conversation evaluation uses 20 ordered follow-ups in `evals/conversations.yaml`:
8 medium and 12 hard questions. They cover six-month scopes, weighted ratios, payment
reconciliation, repeat customers, year-over-year growth, delivery eligibility and historical
scope restoration. The original 15-turn fixture remains in `evals/conversation.yaml`.
All questions run in **one fresh session**, retaining history between turns. Expected
answers, reference SQL and year/state/status scopes stay outside the agent's input.

```powershell
# Verify the 20 reference answers and scopes against Olist; no model calls.
uv run python -m evals.run_conversation --check-references
# Evaluate one conversation with context selection enabled (calls your configured model).
uv run python -m evals.run_conversation
# Compare two fresh sessions: context off, then on (40 questions total).
uv run python -m evals.run_conversation --compare
# Or run only the baseline:
uv run python -m evals.run_conversation --context off
# Replay the original 15-turn baseline when comparing with historical results:
uv run python -m evals.run_conversation --fixture evals/conversation.yaml --compare
```

The script checks references before making model calls. Each turn must pass both its
numeric answer check and its SQL scope check. Scope checks compare the actual selected
order IDs with the expected order IDs, accepting equivalent date ranges, aliases and state
subqueries. Unsupported SQL shapes are reported as failures requiring review, rather than
treated as correct. See [the evaluation guide](docs/conversation-evals.md) for details.
Scope checks also cover inclusive purchase-month windows and required delivery dates.
The new fixture has a different report name; its scores are not directly comparable to
the original 15-turn baseline.

Reports go to `evals/results/conversation_<id>.json`, with separate `_off.db`/`_on.db`
trace databases. They include answer/scope scores, run IDs, SQL, context events, token
usage, optional estimated cost and total agent duration. Your normal sessions are untouched.
Comparison mode prints each variant's totals; it exits nonzero if either variant has a
failed turn. Repeat comparisons when assessing model variability.

Run offline regression checks without model credentials or API calls:

```powershell
uv run python -m unittest discover -s tests -v
```

## Why add a run service?

The agent decides which tools to use and what answer to produce. The runtime manages the
execution of one question. A **run** is one attempt to answer a question; a **session** is
a conversation containing multiple runs.

For example, asking "What is revenue?" creates one run. Asking "And in 2017?" creates
another run in the same session. Both questions receive the same business definitions,
database restrictions and budgets.

Previously, the CLI called the agent directly. Adding an API with its own agent call would
duplicate history handling, limits, logging and cleanup. Now every entry point calls
`Runtime.run_analysis(session_id, question)`:

```text
CLI -----------+
Local API -----+--> Runtime --> Agent --> Guarded SQL tools --> Read-only Olist
Evaluation ----+       |
                      +--> Session history, run records, query records, events
```

The runtime owns the lifecycle: validate the question, claim the session, load its history,
open the analytical connection, execute the agent within budgets, record the outcome, save
successful history, release the session claim, and close the connection. These steps are
useful even with one user. They give future context assembly and memory a single place to attach.

### Bounded execution

An agent can keep calling tools or retrying errors. Query timeouts alone do not limit the
whole question. Application budgets prevent a single analysis from continuing indefinitely:

| Environment setting | Default | Purpose |
|---|---:|---|
| `RUN_TIMEOUT_S` | 60 | Overall model/tool execution deadline |
| `QUERY_TIMEOUT_S` | 10 | Deadline for an individual SQL/schema/sample read |
| `MAX_MODEL_REQUESTS` | 12 | Maximum model calls in a run |
| `MAX_TOOL_CALLS` | 20 | Maximum successful tool calls in a run |
| `MAX_INPUT_TOKENS` | 100000 | Cumulative input-token budget |
| `MAX_OUTPUT_TOKENS` | 8000 | Cumulative output budget and per-response output cap |
| `MAX_REQUEST_TOKENS` | 24000 | Input-token budget per model request |
| `MAX_CONTEXT_BYTES` | 262144 | Preflight conversation/instruction byte budget |
| `MAX_ROWS` | 100 | Maximum returned rows per query |
| `MAX_RESULT_BYTES` | 32768 | Maximum returned SQL row/column payload size |
| `MAX_ACTIVE_RUNS` | 4 | Concurrent analyses sharing the state database |

Set these in `.env`; `RunLimits` validates them at startup. The runtime passes limits to
Pydantic AI and makes SQL observe the remaining run deadline. SQL timing is cooperative
through SQLite's progress handler; this is not an operating-system sandbox for arbitrary code.

By default, token limits use provider-reported usage, so the response that crosses a token
budget may already have been billed. The transcript byte budget is checked before each call.
`PRECOUNT_TOKENS=true` enables preflight token counting for providers that support it; other
providers fail clearly if it is enabled. These limits are not a guaranteed dollar spending cap.

Runs end with `succeeded`, `failed`, `timed_out`, `budget_exceeded`, `cancelled`, or
`interrupted`. Failed or cancelled runs keep their diagnostics but do not replace the last
successful conversation history. Older completed turns can be compacted to make room for
the current question. If the live question/tool exchange alone exceeds the remaining budget,
the run stops before sending that model request. Long-term memory remains a future step.

### Observable execution

A final answer alone does not explain a failure. A run ID connects the question to its
model/tool events, actual executed SQL, bounded result rows, usage, timing, and safe error code.
For example, you can distinguish a query error from a model-request budget being exhausted.
The same trace format is used in real requests and evaluations.

Routine JSON logs contain IDs, timings, counts, status and error categories. Full questions,
SQL, rows and conversation history remain in the local state database, rather than routine
logs. Treat that database as application data. Run records also include fingerprints for the
prompt, glossary, schema, dataset and limits, plus the configured model name. The dataset
fingerprint uses size/mtime; it is not a retained cryptographic snapshot or a replay system.

Event recording and logging are best effort: a failure in either sink does not change the
analysis outcome. When possible, the other sink records a `telemetry_failed` event containing
only the failed sink, original event kind and exception type. If both sinks fail, events may
be missing. Failures saving run results, query records or conversation history still surface.

Cost is `null` unless both `INPUT_PRICE_PER_MILLION` and `OUTPUT_PRICE_PER_MILLION` are
configured. When provided, cost is estimated from token counts using those flat prices.
It does not account for provider-specific cache discounts or guarantee the invoice amount.

## Why add persistent sessions?

A session keeps related questions and their successful history together. Persistence lets
you close the CLI, restart it, and continue the same conversation. Separate session IDs keep
independent analyses from mixing their filters and answers.

The local session store binds conversations to the configured database path. It stores its
own tables in a separate file; the agent's SQL connection cannot read session storage.
Using the same file for session storage and analytical data is rejected before any schema
creation. Replace datasets and restart the app when changing the configured source or glossary.

Before execution, a transaction claims the session. A second simultaneous question for that
conversation receives `409 session_busy`, preventing competing history updates. Expired run
claims become `interrupted` after the run deadline plus ten seconds, when inspected or when
another runtime starts a run. A stale worker cannot overwrite the recovered conversation.
This supports local recovery, not durable background-job execution.

There are deliberately **no users, login, authentication, or user-ownership checks** in this
version. All sessions belong to the local application workspace and are accessible through
its API. When adding users, introduce session ownership and enforce access in the store/API
before loading history or running analysis. A random session ID is not an authorization rule.

## Why add a minimal API?

The API lets a future web interface or another local program create conversations, submit
questions and inspect results without depending on the CLI. FastAPI handles HTTP validation
and routing; the runtime continues to handle execution. API requests cannot choose database
paths, user identities, limits or model-message histories.

Start it locally:

```powershell
uv run uvicorn analyst.api:app --host 127.0.0.1 --port 8000
```

Open [interactive API documentation](http://127.0.0.1:8000/docs).
Because authentication is deferred, keep the service bound to `127.0.0.1`.
Anyone who can reach this API can read its sessions and submit analyses.

```powershell
$session = Invoke-RestMethod http://127.0.0.1:8000/sessions -Method Post `
  -ContentType application/json -Body '{"title":"Revenue analysis"}'
$run = Invoke-RestMethod "http://127.0.0.1:8000/sessions/$($session.id)/messages" -Method Post `
  -ContentType application/json -Body '{"question":"What is total revenue?"}'
$run.answer
Invoke-RestMethod "http://127.0.0.1:8000/runs/$($run.id)/events"
```

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Process liveness |
| `POST /sessions` | Create a local conversation |
| `GET /sessions?limit=50&offset=0` | List conversations |
| `GET /sessions/{id}` | Conversation metadata |
| `POST /sessions/{id}/messages` | Answer a question synchronously |
| `GET /sessions/{id}/runs` | Paginated question/answer summaries |
| `GET /runs/{id}` | Full result, actual queries, usage and versions |
| `GET /sessions/{id}/artifacts/{artifact_id}` | View a PNG or download a dataset/table |
| `GET /runs/{id}/events?limit=100&after=0` | Paginated execution events |
| `POST /runs/{id}/cancel` | Request cancellation of an active analysis |

While a message request is running, another client can list its session's runs to get the
active run ID and request cancellation. Cancellation is polled during execution and checked
again before history is committed. Requests are synchronous; no job queue is introduced.

The API returns 404 for missing resources, 409 for a busy session or finished cancellation
target, 429 for capacity/budget exhaustion, 502 for analysis failures, and 504 for timeouts.
Run responses carry a `Location: /runs/{id}` header, including execution failures.
Shutdown cancels active runs and cleans up their database connections.

## Code map

| File | Responsibility |
|---|---|
| `src/analyst/agent/factory.py` | Agent instructions, tools, answer validation |
| `src/analyst/runtime.py` | One question's execution lifecycle |
| `src/analyst/persistence/sqlite.py` | Local sessions, history, run records and traces |
| `src/analyst/telemetry.py` | Best-effort safe JSON events and tool timing |
| `src/analyst/agent/hooks.py` | Mandatory request context preparation, byte budget and model timing |
| `src/analyst/models.py` | Shared answer/session/run/API contracts |
| `src/analyst/agent/tools.py` | SQL exploration/execution and session-history recall tools |
| `src/analyst/python/datasets.py` | Complete SQL results exported as typed datasets with small previews |
| `src/analyst/python/analysis.py` | Python budgets, input checks, output validation and execution records |
| `src/analyst/python/executor.py` | Executor contract and E2B code interpreter adapter |
| `src/analyst/persistence/artifacts.py` | Session-scoped dataset/output storage and Python audit records |
| `src/analyst/context/policy.py` | Framework-independent history selection and exact extracts |
| `src/analyst/context/messages.py` | Pydantic AI messages converted into a bounded working view |
| `src/analyst/persistence/protocols.py` | Session repository contract; SQLite implementation in sessions.py |
| `src/analyst/sql/source.py` | Analytical source contract and SQLite adapter |
| `src/analyst/knowledge/schema.py` | Live schema search and declared/documented relationship assembly |
| `src/analyst/knowledge/examples.py` | Validated SQL example catalog and compatible in-memory retrieval |
| `src/analyst/knowledge/retrieval.py` | Shared keyword normalization and small business alias map |
| `src/analyst/sql/guardrails.py` | Read-only SQL and query/result limits |
| `src/analyst/agent/deps.py` | Per-run connection, deadline, cancellation and callbacks |
| `src/analyst/config.py` | Paths, model configuration and validated run limits |
| `src/analyst/ids.py` / `src/analyst/errors.py` | Shared identifiers and semantic exceptions |
| `src/analyst/api.py` | Local HTTP endpoints |
| `src/analyst/cli.py` | Interactive terminal interface |

SQLite WAL stores local application state with a versioned initial schema. Back it up with
SQLite's online backup API while the service is running. This version is intended for a
local/single-host workspace. User ownership/authentication, distributed workers, automatic
retention and long-term memory remain later steps. Python execution is isolated in E2B;
artifacts are stored locally beside the state database.

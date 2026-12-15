# Python analysis and E2B

The existing agent can now use SQL to prepare data, then execute Python for EDA,
statistics and charts. SQL-only questions keep their existing path and do not create
a sandbox. The existing session, runtime, CLI and API remain the entry points.

## 1. SQL produces a dataset once

`run_sql(query, export=true)` uses the same read-only database adapter and SQL
guardrails. It executes the query once, then saves the complete result as a typed
pandas JSON table. It returns a dataset ID, row count, columns, types and up to five
preview rows. A wide schema or large cells can reduce that preview further.

There is no second SQL execution or separate conversion tool call. An ordinary
`run_sql` request still returns a small Markdown table. For Python work, the agent
chooses export mode on the original request.

The export has separate row and byte limits. If it would exceed them, the tool
rejects it instead of letting Python analyze a silently truncated extract. The agent
must narrow or aggregate its SQL. The saved query record contains only a bounded
preview and its `dataset_id`; `truncated=true` on that preview does not mean the
saved dataset is incomplete. Its artifact metadata records `complete=true`.

The table JSON format preserves values such as string identifiers with leading
zeroes and nulls. Pandas is already a project dependency, so this avoids adding a
Parquet engine. SQL date strings remain strings until Python explicitly parses them.
For large analytical extracts, a different dataset format can be added here later.

## 2. One narrow Python tool

`execute_python(code, dataset_ids)` checks that each input belongs to the current
session and database source, verifies its checksum and uploads it to E2B. The agent
cannot supply a host filename or database credential to this tool.

The first Python call creates a sandbox. Subsequent calls within the same run reuse
it, including repairs after ordinary Python errors. Each dataset is uploaded once
per sandbox. The adapter provides:

| Name | Meaning |
|---|---|
| `df` | First input dataset as a DataFrame |
| `datasets` | Dictionary of input dataset IDs to DataFrames |
| `pd`, `np`, `plt` | Pandas, NumPy and Matplotlib |
| `OUTPUT_DIR` | Sandbox directory for generated PNG, UTF-8 CSV and JSON files |

Input DataFrames are reloaded from their original snapshots on every call. Other
Python variables persist within the run. Figures and the output directory are
cleared before each execution so earlier outputs are not published again.

Use `print(...)` for small summaries, `plt.show()` for charts, or write supported
files under `OUTPUT_DIR`. For example, after exporting monthly revenue:

```python
print(df.dtypes)
print(df.isna().sum())
df.plot.bar(x="month", y="revenue", title="Monthly merchandise revenue")
plt.ylabel("Revenue (BRL)")
plt.tight_layout()
plt.show()
df.to_csv(OUTPUT_DIR / "monthly_revenue.csv", index=False)
```

The Python code executes inside E2B. The agent and model calls stay in your
application. Host environment variables, including model keys and `E2B_API_KEY`,
are not passed into the sandbox. Only selected query results are uploaded, rather
than the entire database. Those extracts are processed by the E2B service.

The user-linked [Pydantic AI integration guide](https://docs.e2b.dev/agents/pydantic-ai)
shows the broader coding-agent harness. This application uses the
[E2B Code Interpreter SDK](https://github.com/e2b-dev/code-interpreter)
through a normal Pydantic AI tool, keeping the data-analysis interface small rather
than adding shell and general filesystem tools to the agent.

## 3. Basic EDA lives in the existing agent

The prompt tells the agent to inspect shape, data types, missing values and summary
statistics for an EDA request, then choose relevant charts. It must explain filtering,
cleaning and exclusions. It should not silently impute or drop values. A direct
chart request can go straight to the relevant calculation and plot.

This is prompt guidance, not a deterministic EDA pipeline or a guarantee of analytical
correctness. Dedicated EDA conversation evaluations are a useful next addition.
No extra agent, memory system or analysis framework is introduced.

## 4. Results and provenance

Datasets and generated outputs receive artifact IDs. Their manifests contain type,
media type, byte size and SHA-256 checksum. Dataset metadata includes the SQL, query
ID, schema, row count and source/configuration fingerprints. Generated outputs
reference their Python execution and input datasets.

Each execution records its code, stdout, stderr, error, status, timestamps, duration,
sandbox/template ID, input IDs, output IDs and preceding executions. Inputs accumulate
in that lineage because code can reuse variables from earlier calls in the same run.
This preserves the path from SQL to data to Python to output.

`RunRecord` now includes `artifacts` and `python_executions`. `Answer` adds optional
`execution_ids` and `artifact_ids`; old SQL answers remain compatible. The answer
validator rejects invented artifact IDs and unsuccessful or earlier-run execution
IDs. An analysis without one scalar can use `value=null`. A follow-up using a saved
dataset can use empty SQL when supported by a successful current-run Python execution.
These checks establish execution provenance, not mathematical correctness.

The CLI prints file locations and IDs for cited artifacts. The API returns artifact
metadata in the run and exposes:

```text
GET /sessions/{session_id}/artifacts/{artifact_id}
```

PNG charts are served inline; datasets and tables are attachments. HTML is not a
supported output. Filenames, byte sizes and PNG dimensions are checked before
publishing. Files have their corresponding `.png`, `.csv` or `.json` extension,
so the CLI's printed paths can be opened directly.

Local files are stored beside the application state database:

```text
var/sessions.artifacts/
  ses_.../
    run_.../
      art_.../content.png  # or .csv / .json
      art_.../metadata.json
      py_....json
```

The directory follows `STATE_DB_PATH`, replacing `.db` with `.artifacts`. No session
database migration is needed. Existing context summaries retain dataset/output
references so the agent can find them in follow-ups or through `recall_history`.
Datasets remain snapshots; ask for fresh data when that is what you intend.

## 5. Bounds and cleanup

The defaults below are configured by `PythonLimits` and documented in `.env.example`.
These are per run unless stated otherwise.

| Environment variable | Default | Purpose |
|---|---:|---|
| `PYTHON_DATASET_ROWS` | 50,000 | Rows per complete export |
| `PYTHON_DATASET_BYTES` | 10 MiB | Bytes per dataset, including serialized size |
| `PYTHON_DATASETS` | 3 | Export attempts per run and input datasets per Python call |
| `PYTHON_CALLS` | 3 | Python calls, including repairs |
| `PYTHON_TIMEOUT_S` | 20 | Seconds per call, including startup, upload and execution |
| `PYTHON_SANDBOX_LIFETIME_S` | 180 | Maximum sandbox lifetime; kill on expiry |
| `PYTHON_OUTPUT_BYTES` | 12,000 | Combined streamed stdout/stderr budget per call |
| `PYTHON_CODE_CHARS` | 20,000 | Code length per call |
| `PYTHON_ARTIFACT_BYTES` | 5 MiB | Bytes per output artifact |
| `PYTHON_ARTIFACTS` | 5 | Generated output artifacts per run |
| `E2B_TEMPLATE` | SDK default | Optional pinned code-interpreter template |

The existing total run deadline, model/token/tool limits and SQL timeout also apply.
For a longer EDA question, you can explicitly set `RUN_TIMEOUT_S=120`; raising it
does not raise the individual Python timeout or other budgets.

E2B outbound internet and public sandbox traffic are disabled. The selected template
must already include the packages you need; the tested default contains Pandas,
NumPy and Matplotlib. Use a pinned custom template for reproducible package versions
or additional packages. The application does not install packages during a run.
CPU and memory allocation come from the E2B template/provider, separate from these
application budgets.

On success, failure, timeout or cancellation, the runtime attempts to kill the
sandbox. Cleanup has its own short timeout. If the provider cannot be reached, a
`sandbox_cleanup_failed` event records the sandbox ID and the hard lifetime is the
fallback. A new question gets a new sandbox and may reload a saved dataset from the
same session. Python variables do not persist between questions.

Routine events include `dataset_exported`, `python_started`, `python_finished` and
`sandbox_closed` or `sandbox_cleanup_failed`. They contain IDs, counts, status and
timing; full code, data and outputs are in the local audit/artifact files rather than
routine event logs. Inspect runs and events through the existing API or use CLI
`--verbose`. SDK version and Python configuration fingerprints are recorded per run.
The existing cost estimate covers configured model-token prices; it does not include
E2B compute charges. Sandbox IDs and timings support checking those separately.

Back up the artifact directory with your state database. Files currently remain until
you remove them; automatic retention and distributed/object storage are future work.
The API remains local and unauthenticated, as requested earlier. Session scoping
prevents accidental cross-session dataset use; it is not user authorization.

## 6. Components and future changes

| Component | Responsibility |
|---|---|
| `src/analyst/python/datasets.py` | Bounded SQL-to-typed-dataset conversion and previews |
| `src/analyst/python/executor.py` | Small executor contract; E2B creation, uploads, code, downloads and kill |
| `src/analyst/python/analysis.py` | Per-run budgets, input checks, output validation and audit records |
| `src/analyst/persistence/artifacts.py` | Local bytes/manifests, checksum verification and execution persistence |
| `src/analyst/runtime.py` | Wiring, existing run lifecycle and cleanup |
| `src/analyst/agent/tools.py` / `src/analyst/agent/factory.py` | Model-facing tools, instructions and result reference validation |
| `src/analyst/models.py` / `src/analyst/api.py` / `src/analyst/cli.py` | Shared contracts and exposing saved results |

The analytical source contract is unchanged, so a future PostgreSQL adapter can
produce the same datasets. Changing sandbox providers goes through the executor
contract. Moving files to object storage changes the artifact component and download
delivery. Adding users still requires authorization before loading sessions or
artifacts; it does not require replacing Python execution or the dataset flow.

## 7. Run and verify

Your existing `.env` is not rewritten. With `E2B_API_KEY` and your model key set:

```powershell
uv sync --locked
uv run python main.py --verbose
```

Try these in one session:

1. "For delivered orders purchased in 2017, calculate monthly item revenue excluding
   freight. Plot it and export the monthly data as CSV."
2. "Using that saved monthly dataset, show month-over-month growth. Explain missing
   months or undefined growth values."
3. "For delivered orders purchased in 2017, inspect order-level item revenue, freight
   and delivery days. Report missingness and distributions, and visualize the
   relationship between revenue and delivery days. Explain any exclusions."

The existing SQL/conversation eval files and scoring are unchanged. New offline tests
use a fake executor and scripted model responses, covering complete exports, data
types, size limits, session/source boundaries, follow-up reuse, output references,
repair, timeout, cancellation, API downloads and sandbox policy. Generated Python is
never executed on the host by these tests:

```powershell
uv run python -m unittest discover -s tests -v
```

An opt-in integration test uses real E2B compute with synthetic data and no model API
requests. It verifies SQL export, missing-value inspection, a PNG, a CSV, downloads
and sandbox cleanup. It uses your E2B account and may incur sandbox charges:

```powershell
$env:RUN_E2B_TESTS = "1"
try {
    uv run python -m unittest discover -s tests -p test_e2b_live.py -v
} finally {
    Remove-Item Env:RUN_E2B_TESTS
}
```

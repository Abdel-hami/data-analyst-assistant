# Conversation context engineering

The runtime now gives the model a bounded working view of the conversation. It retains
the full successful conversation separately, so compaction does not erase the audit trail.
There are no new dependencies, model calls for summarization, database migrations, users,
or structured metric/year/filter state objects.

## One question, step by step

```text
CLI / FastAPI / evaluation
          |
   Runtime.run_analysis(session_id, question)
          |
   claim session; load its original successful history
          |
   ConversationContext indexes completed turns once for this run
          |
   before EACH model request:
       ContextBuilder selects history within the available byte budget
       current instructions + glossary + tools + selected history + live exchange
          |
   model -> guarded SQL tools or session-scoped recall_history
          |
   validate answer; save original history + this run's new messages
```

1. **Write — preserve the source conversation.** `SessionStore` retains the successful
   questions, responses and tool messages. The runtime appends `result.new_messages()`
   to the original archive. Synthetic context notes are never saved as original messages.
   Failed and cancelled attempts remain visible through run/query/event records and do
   not become successful conversation history. As before, partial failed model transcripts
   are not persisted.

2. **Select — keep useful history.** `ConversationContext` converts the stored framework
   messages into completed turns. `ContextBuilder` keeps all history when it fits. Once
   it grows past the target, the builder keeps up to the configured number of recent
   complete turns and selects older extracts. The first and most recent older turns get
   priority, followed by keyword matches to the current question and neighboring turns.
   Selected extracts are shown chronologically. This is a simple lexical heuristic;
   it does not guarantee semantic relevance or preserve every old preference.

3. **Compress — extract earlier questions, answers and SQL.** Older tool traces and sample
   rows are replaced in the model view by exact question/answer/SQL extracts with their
   originating run IDs. There is no second model generating a summary, so no extra
   summarizer cost or invented summary facts. Extracts can still omit needed information.
   Whole records too large for the available summary budget are skipped.

4. **Isolate — assemble context for one session and one run.** Each run receives a new
   `ConversationContext` built only from its session's archive. The `recall_history(query)`
   tool searches those earlier extracts, returning at most three bounded records using
   keywords or an originating run ID. It cannot search other sessions. Historical SQL
   does not count as execution: the answer validator still requires fresh successful SQL
   from the current run. This isolation does not provide user authorization; ownership
   checks must be added before loading session data when users are introduced.

`AgentRequestPolicy` applies the view before **every** model request. The active question and
its live tool calls/results stay intact. Selection removes whole completed turns, avoiding
broken tool-call/result pairs. The small, approved business glossary stays in the current
instructions; database schemas remain available on demand through the SQL tools.

Old framework instruction metadata is omitted from the working view and byte estimate;
the current instructions are counted once. Original archived metadata is preserved.
Pydantic AI already manages which instructions are effective; this change avoids counting
historical audit metadata as repeated prompt text.

## Files and boundaries

| File | What it owns | Why it is separate |
|---|---|---|
| `src/analyst/context/policy.py` | `ContextSettings`, `Turn`, `ContextPlan`, `ContextBuilder` | Selection policy has no framework or database dependency |
| `src/analyst/context/messages.py` | Pydantic AI turn extraction and request assembly | A different agent framework needs a new adapter, not a new selection policy |
| `src/analyst/runtime.py` | Loading history, run lifecycle, assembling dependencies, saving raw messages | CLI, HTTP and evaluation follow the same path |
| `src/analyst/persistence/protocols.py` | `SessionRepository` protocol | Runtime depends on storage behavior, not SQLite statements |
| `src/analyst/persistence/sqlite.py` | SQLite session/run/query/event persistence | Existing data format and session IDs remain compatible |
| `src/analyst/sql/source.py` | `AnalyticalSource` protocol and `SQLiteSource` | Connections, catalog SQL, dialect, query safety and interruption belong to the data adapter |
| `src/analyst/agent/hooks.py` | Mandatory context preparation and preflight byte limit | Applied before every model request |
| `src/analyst/telemetry.py` | Safe events and tool timing | Best-effort sinks remain separate from request policy |
| `src/analyst/agent/tools.py` | Narrow model-facing tools | Tools receive the scoped run dependencies |

A `Protocol` is a description of required methods. Adapters do not need to inherit from
it, and there is no dependency-injection framework. `Runtime(store=..., source=...)`
accepts alternative implementations; defaults continue using SQLite.

## Settings

Existing `.env` files work without changes. These optional settings have defaults:

| Setting | Default | Meaning |
|---|---:|---|
| `CONTEXT_ENABLED` | `true` | Enable selection/extracts; `false` sends full history for comparison |
| `CONTEXT_HISTORY_BYTES` | `24000` | Target serialized byte budget for prior conversation, including notes |
| `CONTEXT_RECENT_TURNS` | `4` | Maximum recent complete turns retained when compaction is necessary |
| `CONTEXT_SUMMARY_BYTES` | `8000` | Maximum older-extract content within the history budget |
| `MAX_CONTEXT_BYTES` | `262144` | Hard preflight budget for messages, current instructions and tool definitions |

Small conversations keep all turns, even when there are more than `CONTEXT_RECENT_TURNS`.
Recent turns can be reduced further when they cannot fit. The current live exchange uses
the remaining hard budget; if that alone is too large, the run returns `budget_exceeded`.
Recall results are limited to the smaller of 8,000 bytes and `MAX_RESULT_BYTES`; oversized
whole records can be absent from recall too. Their original content remains in storage.

Bytes are a practical preflight estimate of serialized content, not the provider's exact
wire format or tokenizer. Provider-reported tokens remain the useful cost measure.
`MAX_REQUEST_TOKENS`, cumulative token budgets and optional provider token pre-counting
continue to apply. Restart the CLI/API after changing environment settings.

## See what happened

Run the existing CLI with event logging:

```powershell
uv run python main.py --verbose
```

For every model step, `context_prepared` records:

- `enabled`, `request` and `archive_turns`;
- `recent_turns`, `summarized_turns` and `omitted_turns`;
- `history_before_bytes`, `messages_after_bytes` and `fixed_bytes`.

`history_before_bytes` estimates the entire original archive before selection.
`messages_after_bytes` includes selected history and the live question/tool exchange.
`fixed_bytes` covers instructions and tool definitions. Together the last two form the
preflight request estimate, also recorded as `model_request.context_bytes`.
These counters contain no question text, SQL or result rows. Events remain best effort;
event/logging failures do not fail an analysis. Mandatory result/history writes still do.

With the API running, inspect a run using the ID printed by the CLI or returned by the API:

```powershell
$runId = 'run_your_run_id'
$run = Invoke-RestMethod "http://127.0.0.1:8000/runs/$runId"
$run.usage
$run.duration_ms
$events = Invoke-RestMethod "http://127.0.0.1:8000/runs/$runId/events?limit=100"
$events | Where-Object kind -eq 'context_prepared' | ForEach-Object details
```

The API must use the same `STATE_DB_PATH` as the CLI. Events are paginated; for more than
100 events, fetch the next page with `after=<last event id>`. The raw archive remains in
`sessions.history_json` in that state database. Run/query records expose the original
question, answer and executed SQL. Each run's `versions.context` fingerprints the policy
and settings; `versions.prompt` also reflects the configured database dialect.

## Compare before and after

The default 20-question medium/hard conversation has an automated runner:

```powershell
uv run python -m evals.run_conversation --check-references
uv run python -m evals.run_conversation --compare
```

The first command verifies local SQL references without model calls. The second calls
your configured model, replaying all questions in one fresh session per variant, and saves
answer/scope checks plus usage and traces. See [the conversation evaluation guide](conversation-evals.md).
The original 15-turn fixture is retained and can be selected with
`--fixture evals/conversation.yaml` for historical comparisons.
The manual procedure below remains useful for exploring additional questions.

Your earlier 10/10 single-question evaluation remains useful for SQL regression testing.
Because each case starts a new session, it cannot measure long-conversation compaction.
For context, replay the same sequence of follow-up questions in two **fresh** sessions:

```powershell
# Baseline: start a fresh conversation and ask your fixed question sequence.
$env:CONTEXT_ENABLED = 'false'
uv run python main.py --verbose

# After leaving the first CLI, start another fresh conversation with the same sequence.
$env:CONTEXT_ENABLED = 'true'
uv run python main.py --verbose

# Remove this shell override when finished; defaults/.env apply again.
Remove-Item Env:CONTEXT_ENABLED
```

Keep model, dataset, glossary and other budgets the same. Include changes of year/filter,
corrections, a new topic, and a return to an earlier topic. Inspect the actual SQL to check
which filters were used. Compare correctness first, then total provider input/output tokens,
duration, failures and recall calls. Run records retain estimated cost if prices are set.
An older baseline also differs in prompt/tool definitions; the switch above isolates the
selection policy using the current prompt and tools. Small conversations may not trigger
compaction at all; check `summarized_turns` before drawing conclusions. A lower
`CONTEXT_HISTORY_BYTES` can help exercise compaction during a controlled test.

The existing `uv run python -m evals.run_evals` command still runs through `Runtime`.
Reports now include per-request context counters alongside each saved run's accuracy,
usage and latency. This command uses the configured real model and can incur charges.
The regression suite uses deterministic local models with network requests disabled:

```powershell
uv run python -m unittest discover -s tests -v
```

Tests cover compaction/restart, immutable archive prefixes, recall isolation, current-run
SQL provenance, complete tool pairs, full-history comparison mode and existing run limits.
They validate mechanics, not a real model's ability to interpret every follow-up.

## Later changes

**PostgreSQL for application state:** implement `SessionRepository`, provide migrations,
and inject the repository into `Runtime`. Preserve atomic session claims, stale-worker
fencing, cancellation-at-commit and source scoping. SQL statements, pooling and deployment
configuration change in that adapter; the context policy and tools continue unchanged.

**PostgreSQL for analytical data:** implement `AnalyticalSource` with a read-only role,
backend-appropriate SELECT validation, statement timeout, bounded results, cancellation,
catalog queries and source/schema version values. Inject that source into `Runtime`.
The prompt receives its dialect. SQLite's guardrails are not automatically valid for
PostgreSQL, and dataset-specific glossary/reference SQL may need adaptation.

**Multiple users:** authenticate requests at the API boundary, add ownership in persistence,
and authorize every session/run/read/recall/cancel operation before data is loaded. The
same session/run structure and context policy remain useful. No user IDs are inferred
from model input, and the current local API still has no authentication.

**Another HTTP or agent framework:** another entry point calls the same runtime. Replacing
Pydantic AI requires its message/agent adapter and serialized-history migration or conversion;
the plain `Turn`/`ContextBuilder` selection policy and storage responsibilities remain.

This remains a local, single-host implementation. Loading and saving the full JSON archive
costs work proportional to its size. For very long sessions, evolve the repository to store
indexed turns and load a recent window plus searchable extracts; add retention and pooling
when measured load calls for them. That is a storage optimization, not a reason to add
vectors, long-term memory, a job queue or a new framework now.

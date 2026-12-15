# Architecture and ownership

The application is a single Python package. CLI, HTTP, and evaluation entry points
share Runtime.run_analysis; they do not implement separate agent loops.

## Capability boundaries

| Owner | Responsibility | Dependency direction |
|---|---|---|
| Runtime | Assemble capabilities and coordinate one bounded run | Agent, source, context, execution, and storage |
| Agent integration | Instructions, tool adapters, answer provenance, mandatory request hooks | Scoped dependencies and capability contracts |
| Conversation context | Select complete turns and translate framework messages | Selection policy has no framework or database dependency |
| Knowledge | Interpret live schema, approved descriptions, and reference patterns | Source metadata and SQL validation |
| SQL source | Read-only connections, bounded queries, catalog SQL, interruption | Driver and shared exceptions |
| Python analysis | Complete datasets, execution budgets, lineage, output validation | Bounded read callback, executor, and supplied artifact storage |
| Persistence | Atomic session claims, fenced commits, recovery, traces, and artifacts | Shared models, errors, and identifiers |
| Telemetry | Best-effort safe events and tool timing | Shared policy exception; no agent dependency |

Shared models remain together because they are small, cohesive contracts consumed
by the runtime, agent, storage, and API. Existing source, session repository, and
Python executor protocols provide injection without a container or registry.

## Source map

Application source is installed from src/analyst:

- agent/: factory, scoped dependencies, tools, and mandatory request hooks.
- context/: policy and Pydantic AI message conversion.
- knowledge/: schema catalog, SQL examples, and keyword retrieval.
- sql/: source contract, SQLite adapter, and read-only guardrails.
- python/: datasets, per-run analysis, and the executor contract/E2B adapter.
- persistence/: session repository contract, SQLite state, and artifact storage.

Runtime, API, CLI, configuration, shared models, errors, IDs, and telemetry remain
at the package root. The documented analyst.api:app and analyst.cli entry points,
Runtime.run_analysis, and serialized models retain their existing contracts.
Internal callers use the new owners directly; the old flat modules are removed.
The standalone SQL dependency constructor lives in agent/deps.py.

## Configuration and installation

The project has an explicit build backend and installs its package during
uv sync --locked. The existing main.py launcher and python -m analyst.cli work;
uv run analyst is an additional console entry point.

Settings.from_env loads configuration explicitly when constructing a runtime or
standalone agent. Relative paths resolve from an explicitly supplied settings
root, ANALYST_HOME, or the editable checkout root. A wheel installation falls
back to the current directory when ANALYST_HOME is unset. The root must contain
the configured data/reference inputs and .env; mutable state remains outside
the installed Python package.

Environment values take precedence over .env, and constructor arguments retain
precedence over settings. A caller can inject Settings to select separate database,
glossary, schema catalog, SQL examples, and session paths. Importing the API or
configuration module does not load .env or initialize session storage.

## Rules to preserve

- The runtime owns connection and sandbox cleanup, deadlines, cancellation,
  usage accounting, and the attempted run outcome.
- Session persistence owns transactional claims, cancellation-at-commit,
  stale-worker fencing, and recovery. A stale run cannot replace newer history.
- Context selection changes the model's working view. Original successful
  conversation messages remain the archive.
- Request preparation and the hard byte budget are mandatory agent hooks.
  Logging sinks remain best effort and cannot disable those rules.
- SQL answers cite successful, complete execution from the current run.
  Schema inspection, examples, and recalled history do not grant provenance.
- Dataset export rejects incomplete results. Its stored preview may be truncated
  while the saved dataset remains complete.
- Python execution may reuse a saved dataset from the same session and source.
  Its sandbox is scoped to one run; artifacts and execution records are durable.
- Session databases and analytical databases remain separate. Artifact IDs,
  manifests, checksums, media types, storage paths, and serialized models retain
  their existing formats.

## Dependency discipline

The runtime is the composition point. Lower-level capabilities must not import
the runtime, API, CLI, or agent. In particular, context conversion must not import
the agent request hook, and source adapters must not import knowledge catalogs.
Package initializers contain no eager application re-exports.

Run the static dependency check with:

    uv run python scripts/check_architecture.py

The checker parses source without loading environment credentials, opening
databases, or making model calls. It rejects import cycles, upward dependencies,
and application imports from development tooling.

## Intentional limits

This remains a local, single-host application with SQLite state, local artifact
files, synchronous requests, and no user ownership layer. Full successful history
is loaded per run. Add indexed history, retention, object storage, another backend,
or user authorization when a concrete requirement calls for it; package grouping
alone does not require those changes.

See [refactor validation](refactor-validation.md) for the baseline, completed
migration slices, exact check commands, and observed evaluation failures.

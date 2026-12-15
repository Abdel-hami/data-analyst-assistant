# Refactor validation

Work was performed on the existing refactoring branch, starting from commit
8e0541021ed80c1883adc6df86f660798e2457bd. Changes remain in the working tree;
no commits or pushes were made and the master reference is unchanged.

## Migration slices

1. Extract shared IDs and policy errors; separate mandatory agent request hooks
   from best-effort telemetry; move agent/context owners; extract reused test
   fixtures and numeric evaluation scoring. All real consumers were cut over.
2. Move SQL, knowledge, Python execution, and persistence into their capability
   packages. Remove the original flat modules.
3. Install from src/analyst with an explicit build backend and console entry
   point; load workspace configuration explicitly; retain existing launchers,
   runtime arguments and API/model contracts. Add seven workspace/entry-point tests.

The current ownership map and dependency rules are in [architecture.md](architecture.md).

## Tests

The baseline and first two migrations passed all 94 existing tests. The final
package passed 101 tests, including seven added configuration/entry-point checks
and the real E2B sandbox integration.

## Evaluations

Both conversation columns show context off, then context on. Conversation scores
require both a correct scalar answer and the existing SQL scope audit.
Every test checkpoint enabled the real E2B integration test.

| Checkpoint | Tests, including E2B | Single question | 20-turn off, on | 15-turn off, on | Contract/state compatibility |
|---|---|---|---|---|---|
| Baseline | 94 passed | 10/10 | 9/20, 11/20 | 12/15, 14/15 | Passed |
| 1. Agent/context and shared ownership | 94 passed | 9/10 | 8/20, 12/20 | 13/15, 14/15 | Passed |
| 2. Data/execution/storage packages | 94 passed | 10/10 | 10/20, 9/20 | 13/15, 10/15 | Passed |
| 3. Installed src package and settings | 101 passed | 10/10 | 13/20, 12/20 | 13/15, 14/15 | Passed |

The baseline already had conversation failures. Scope audits reject unsupported
SQL shapes, including some valid aggregate/CTE formulations; some model answers
also use incorrect metrics or historical scopes. These checks and their thresholds
were preserved. Scores vary between model runs; this refactor does not establish
an improvement in model accuracy.

The first migration's single-question run missed q01 by counting order_items
instead of orders. An immediate targeted repeat passed 1/1. The original result
is retained above, rather than replaced with the repeat.

The first final-package conversation attempts stopped during c02 reference checks
with QueryError: interrupted while other evaluations were running. They were
repeated sequentially with the original query/run limits. Initial attempt logs
are retained in the local checkpoint directory.


## Final conversation diagnostics

| Fixture | Context | Scalar answers | Scope audit | Combined |
|---|---|---|---|---|
| 20-turn | off | 15/20 | 13/20 | 13/20 |
| 20-turn | on | 17/20 | 12/20 | 12/20 |
| 15-turn | off | 14/15 | 13/15 | 13/15 |
| 15-turn | on | 14/15 | 14/15 | 14/15 |

## Preserved contracts and additional checks

- Original OpenAPI, shared model schemas, seven tool schemas/descriptions,
  system prompt, SQLite DDL, default paths and default model compare equal to
  snapshots taken before refactoring.
- A session created by the original code, its run/history, Python execution
  record and PNG artifact remain readable. The refactored runtime resumes the
  conversation while preserving the archived prefix.
- SHA-256 checks confirm the 24 existing normal analytical/state/artifact files
  captured before migration remain unchanged. Evaluation state is separate.
- AST comparisons confirm 51 existing functions/classes across 18 migrated
  modules retain their definitions. Runtime changes concern wiring and explicit
  startup settings. All 13 live-run version fingerprints match the baseline.
- Static dependency checks cover 32 application modules with no import cycles
  or prohibited upward dependencies.
- All locked runtime dependency versions are unchanged.
- Source distribution and wheel build successfully. The wheel contains all
  32 application source modules and excludes runtime databases and bytecode.
- An isolated wheel installation imports outside the checkout, preserves OpenAPI,
  reopens pre-refactor state, serves the original PNG, executes SQL, and resumes
  history. The installed console entry point works outside the checkout.
- Git whitespace checks pass. No lint/type-check command was configured in
  the original project; AST parsing and unused-import inspection also passed.

## Reproduce the checks

Run from the checkout after installation:

    uv sync --locked
    uv run --locked python -m unittest discover -s tests -v
    uv run --locked python scripts/check_architecture.py
    uv build
    git diff --check

For the full suite including real E2B, set RUN_E2B_TESTS=1 in the shell before
the unittest command. This uses the configured E2B account.

Run the live model evaluations sequentially:

    uv run --locked python -m evals.run_evals
    uv run --locked python -m evals.run_conversation --compare
    uv run --locked python -m evals.run_conversation --fixture evals/conversation.yaml --compare

These evaluations call the configured model. Reference validation can be run
without model calls:

    uv run --locked python -m evals.run_conversation --check-references
    uv run --locked python -m evals.run_conversation --fixture evals/conversation.yaml --check-references

Local pre-migration snapshots, checkpoint logs, and compatibility checks are under
the ignored var/refactor-validation directory. Live reports are in the ignored
evals/results directory. These are local evidence, not committed fixtures.

## Live report filenames

- Baseline, single: eval_76f7fed89b1548f3a9eb0a25d37799d3.json
- Baseline, conversation: conversation_755160c1b34747b892c91681b53a6b6a.json
- Baseline, legacy: conversation_194a5d8bcd5145aab2c0e5142df5addd.json
- 1. Agent/context and shared ownership, single: eval_13f152db38a046e89e6e1a0368a43f52.json
- 1. Agent/context and shared ownership, conversation: conversation_0bd8429715d94f218d7c577cf163a843.json
- 1. Agent/context and shared ownership, legacy: conversation_cc804a979e304511a56665ca59fd0d80.json
- 2. Data/execution/storage packages, single: eval_6e70bb01572d46498f24b044ab860c09.json
- 2. Data/execution/storage packages, conversation: conversation_7985ad1af3734f50844b23028f74dd3a.json
- 2. Data/execution/storage packages, legacy: conversation_4f9ad1d7066c46079f35e4fbd3560e12.json
- 3. Installed src package and settings, single: eval_2c31af49d68c497cbbabeba84c2d616c.json
- 3. Installed src package and settings, conversation: conversation_040ee5f21b8349ce932a802b7691eeaf.json
- 3. Installed src package and settings, legacy: conversation_ecadbf2a1cd0405d9d01dddeb0799874.json

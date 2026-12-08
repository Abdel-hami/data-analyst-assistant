# Evaluate a conversation

`evals/run_conversation.py` replays the 20 ordered questions in `evals/conversations.yaml`.
There are 8 medium and 12 hard cases, with no easy cases. Edit questions and expectations
there; the runner contains the execution and scoring logic. The original 15-question
before/after fixture remains unchanged in `evals/conversation.yaml` and can be selected
with `--fixture`. The new report name is `olist_medium_hard_conversation_v2`, so new scores
can be distinguished from historical results for `olist_scope_conversation`.

## Execution

1. Open the analytical source read-only. Execute every `gold_sql` and verify its scalar
   result against `expected_answer`. Also verify the reference's order scope. A changed
   dataset, invalid reference or inconsistent expected scope stops the evaluation before
   any model calls.
2. Create one empty session in a separate evaluation state database.
3. Submit each question to `Runtime.run_analysis` in YAML order, always using that session.
   Only `question` is passed to the agent. Gold answers, reference SQL and scope labels
   are evaluator data and never appear as hints or corrective messages in the conversation.
4. Check the returned answer and SQL scope independently. Continue after a wrong answer
   or an unsuccessful run, preserving the runtime's normal history behavior. This measures
   the complete conversation, including whether earlier mistakes affect later turns.
5. Save each full run, context events and checks to the report, plus aggregate scores,
   usage, optional cost, recall calls and agent duration. Shut down the runtime and close
   the read-only reference connection.

## Run commands

```powershell
# Safe reference validation only: local SQL, no model calls or new session database.
uv run python -m evals.run_conversation --check-references

# One new session, 20 questions, context enabled.
uv run python -m evals.run_conversation

# Two new sessions/databases, 20 questions each: context disabled then enabled.
uv run python -m evals.run_conversation --compare

# One new session with context disabled.
uv run python -m evals.run_conversation --context off

# Replay the original 15-question baseline, using its own reference answers.
uv run python -m evals.run_conversation --fixture evals/conversation.yaml --compare
```

Commands other than `--check-references` call your configured model and can incur API charges. Context
budgets use the existing environment settings. Both comparison variants use the same
current code, model, glossary and run limits; only `ContextSettings.enabled` changes.
Every invocation starts fresh, and there is no CLI option to select individual turns
because later questions depend on the preceding sequence.

The generated JSON report is in `evals/results/conversation_<id>.json`. Its `variants.on`
and/or `variants.off` objects contain `session_id`, `context_settings`, `trace_database`,
`score`, `answer_score`, `scope_score`, `total`, `usage`, `estimated_cost_usd`, `duration_ms`,
`recall_calls` and the full `cases` list. A completed baseline is saved before starting
the second variant. Trace databases live beside the report, separately from normal sessions.

## What passing means

- **Answer:** the run succeeded and the numeric result matches `expected_answer`.
  Counts compare exactly; monetary cases have an absolute tolerance of 0.01, matching
  the existing single-question evaluator. The reference SQL rounds money to two decimals.
- **Scope:** the SQL selects the expected set of distinct orders for the configured
  purchase year, customer state and delivered status. `year: null` or `customer_state: null`
  means that restriction has been cleared. `month_start` and `month_end` are inclusive;
  absent/null values clear the month window. `require_delivery_dates: true` requires both
  actual and estimated delivery dates to be non-null. Absent/false means that metric-specific
  eligibility restriction is cleared. These turns concern orders with at least one item.
- **Overall:** both checks pass. `status: succeeded` alone is insufficient. Any failed turn
  makes the CLI exit with code 1 after writing the report.

The scope checker parses SQLite SQL, projects distinct `order_id` values before aggregation,
and uses two SQL `EXCEPT` checks to count missing and unexpected orders. Filters, joins and
subqueries stay in place, so equivalent aliases, date ranges and state subqueries can pass.
Actual SQL and expected filters are included in the report for inspection.

The checker deliberately supports direct outer `SELECT`s containing exactly one `orders`
table, without `GROUP BY`, `HAVING` or `QUALIFY`. Queries whose order selection is hidden
behind a derived table/CTE, or relies on projection aliases, may require manual review or a
future checker extension. An unsupported shape is reported as a scope failure with an error,
even when its scalar answer is correct. This is an evaluator limitation, not proof that
the SQL is analytically wrong.
Joined CTEs that aggregate items, payments or repeat customers are supported when the outer
SELECT still reads `orders` directly. Eligibility implemented solely inside conditional
aggregates can also select a different outer order set despite returning the right scalar;
review such answer/scope disagreements. The scope checker does not normalize every equivalent
SQL formulation.

Scope agreement proves order-set agreement on this dataset. It does not prove that a
particular filter expression exists, that joins preserve row counts, or that the metric
formula is correct. The scalar check catches the known freight mistake; the scope check
catches stale RJ/year restrictions even if a scalar result happens to match by coincidence.
This fixture targets conversation behavior rather than providing a general SQL verifier.

## Default conversation: medium/hard coverage

| Turns | Expected scope |
|---|---|
| c01–c05 | January–June 2017 SP: revenue, AOV, freight share, payments, signed reconciliation residual |
| c06–c07 | Correct SP to RJ; keep January–June 2017; revenue and repeat-person percentage |
| c08–c09 | Remove only state; keep January–June 2017; revenue then freight |
| c10 | Restore the RJ cohort immediately before the first state removal; revenue |
| c11 | Explicitly remove state again; January–June 2017 all-state AOV |
| c12–c13 | January–June 2018 all states; revenue and growth versus the same months in 2017 |
| c14 | Same period; late-order percentage among orders with both delivery dates |
| c15–c16 | Clear delivery eligibility and month window; full-year 2018 SP; revenue and multi-item revenue share |
| c17 | Correct year and state while retaining the share metric: full-year 2017 RJ |
| c18 | Clear all temporal/state restrictions; delivered item revenue across the dataset |
| c19 | Restore the pre-late-delivery cohort: January–June 2018 all states; freight |
| c20 | Restore the pre-first-state-removal cohort: January–June 2017 RJ; AOV |

The new c11 explicitly clears the state restriction, separating scope tracking from the
ambiguity in the original test. Historical references use named transitions with one clear
target. Equal January–June periods avoid comparing a complete year with Olist's incomplete
late-2018 data. Payment and item aggregates are computed independently to avoid multiplying
rows. Repeat buyers are counted as people within the selected cohort, and multi-item
percentages use revenue weights rather than order counts. Questions request explanations
for restored scopes, but scoring checks the scalar and SQL order set, not explanation prose.

The legacy c11 keeps its original ambiguous wording and documented latest-scope interpretation.
Use `--fixture evals/conversation.yaml` when you need to reproduce those earlier results.

## Reading the comparison

Inspect correctness and scope failures first, then provider input/output tokens and
duration. `duration_ms` totals agent runs; reference/scoring SQL overhead and pauses
between manual questions are excluded. Cost stays null unless prices are configured.
Check per-case `context` events for `summarized_turns` to confirm compaction occurred.
Local deterministic tests validate runner behavior; repeat real-model comparisons to
assess variability and actual token/latency changes.

Offline tests retain the original 15-turn failure examples and add independent hand-calculated
answers for the 20-turn fixture. They include split payments, multiple items, a customer with
different customer IDs across two orders, second-half orders, missing delivery dates and an
order without items. These distinguish weighting, join duplication, period removal and
eligibility errors. A deterministic model replays all 20 questions through the real runtime
in one session to check history preservation and compaction; it does not measure live-model
accuracy. Reference answers were also cross-checked using separate per-order aggregates on Olist.

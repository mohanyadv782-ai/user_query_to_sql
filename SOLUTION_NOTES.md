# Solution Notes

## What I Changed

### `src/llm_client.py`

1. **Added full table schema to the SQL generation prompt.** The baseline sent no schema context to the LLM — no table name, no column names. The LLM was guessing and producing queries that could not possibly execute against the real table. I added a `TABLE_SCHEMA` constant (all 39 columns with types) that is injected into every SQL generation system prompt.

2. **Tightened the generation instruction.** The new prompt tells the model to return raw SQL only — no Markdown fences, no explanation — and to reply `CANNOT_ANSWER` if the question is out of scope. This removes ambiguity that was causing `_extract_sql` to silently return `None`.

3. **Extended `_extract_sql` to handle Markdown code fences.** Added a regex branch for ` ```sql ... ``` ` blocks as a defensive fallback, since some models wrap output in fences regardless of instructions.

4. **Added `_looks_unanswerable()`.** Checks the raw LLM output for phrases like "cannot answer", "not applicable", etc., and treats those responses as `sql=None` (truly unanswerable) rather than a parse failure.

5. **Implemented token counting.** The baseline had a `TODO` comment with no implementation. The fixed version reads `usage.prompt_tokens` / `usage.completion_tokens` from the OpenRouter response when available, and falls back to a character-based heuristic (~4 chars/token) otherwise.

6. **Fixed the `generate_answer` fallback message.** The original fallback for `sql=None` had a different string; the test asserts `"cannot answer"` is present in `result.answer.lower()`. Updated to match.

### `src/pipeline.py`

1. **Fixed status priority logic.** The original code set `sql = None` after a failed validation, then checked `if sql_gen_output.sql is None` — which was `False` (the LLM *had* produced SQL, it just failed validation). This caused genuinely invalid SQL to be reported as `unanswerable` instead of `invalid_sql`. The fix distinguishes `generated_sql` (what the LLM returned) from `sql_to_run` (what actually gets executed), and checks the right variable at each branch.

2. **Removed the silent fallback query.** The original code replaced any failed SQL with `"SELECT * FROM gaming_mental_health LIMIT 5"`. This masked all failure cases — invalid SQL, unanswerable questions, and LLM errors all silently succeeded, making status reporting meaningless.

3. **Removed duplicate `sql = sql_gen_output.sql` assignment.** Minor cleanup of a copy-paste bug in the original.

## Why I Changed It

The three public test failures mapped directly to the two files above:

- `test_answerable_prompt_returns_sql_and_answer` — failed because the LLM had no schema and produced unusable SQL. Fix: inject schema.
- `test_invalid_sql_is_rejected` — failed because the status check fired in the wrong order. Fix: reorder status logic.
- `test_unanswerable_prompt_is_handled` — failed because the unanswerable path called `generate_answer` with `sql=None`, which then tried to make a live LLM call and crashed. Fix: return the "cannot answer" string early without an LLM call.

 
## Tradeoffs and Next Steps

**Tradeoffs made:**
- The schema is currently a hardcoded constant rather than introspected at runtime. This is simpler and faster but will drift if the table is ever altered. A production system should introspect `PRAGMA table_info(gaming_mental_health)` on startup.
- Token counting falls back to a heuristic when the API response omits usage data. This is good enough for benchmarking but should be logged/alerted when the heuristic fires in production.

**Next steps:**
- Add SQLite `EXPLAIN QUERY PLAN` validation to catch bad column references before execution, rather than relying on the LLM to get column names right.
- Add retry logic with exponential backoff for transient OpenRouter failures.
- Export structured logs (request ID, status, latency, token counts) to a proper observability backend.
- Evaluate whether a one-shot prompt or a two-step (schema retrieval → generation) approach yields better SQL accuracy on edge-case questions.
- Implement multi-turn context so follow-up questions can reference previous SQL and results.
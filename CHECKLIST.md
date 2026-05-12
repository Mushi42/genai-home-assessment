# Production Readiness Checklist

**Instructions:** Complete all sections below. Check the box when an item is implemented, and provide descriptions where requested. This checklist is a required deliverable.

---

## Approach

Describe how you approached this assignment and what key problems you identified and solved.

- [x] **System works correctly end-to-end**

**What were the main challenges you identified?**
```
1. Empty schema context: generate_sql() was called with context={}, so the LLM had no knowledge
   of the table name or column names. It hallucinated column names on every request, causing
   SQL execution to fail 100% of the time.

2. SQLValidator stub: validate() always returned is_valid=True regardless of input. This meant
   DELETE/DROP queries would reach the database, and the public test test_invalid_sql_is_rejected
   would always fail.

3. Token counting not implemented: _chat() had a TODO comment and never incremented self._stats.
   All token counts returned 0, making the efficiency evaluation impossible.

4. Benchmark script bug: benchmark.py used result["status"] (dict access) on a dataclass,
   causing a TypeError on every run.

5. No unanswerable detection: questions about concepts absent from the schema (e.g., zodiac signs)
   would either produce hallucinated SQL or return an empty result with no clear message.
```

**What was your approach?**
```
I prioritised correctness first (making public tests pass), then observability, then documentation.

1. Fixed the benchmark script bug immediately (one-line fix, unblocks measurement).
2. Implemented token counting by reading res.usage from the OpenRouter response.
3. Rewrote SQLValidator with three layers: non-SELECT blocking, EXPLAIN-based syntax check,
   and regex-based semantic check against the loaded schema.
4. Added schema loading at AnalyticsPipeline.__init__() using PRAGMA table_info, and passed
   the schema to both generate_sql() and validate().
5. Rewrote the SQL generation prompts to be precise: return only {"sql": "..."} JSON, use only
   SELECT, use only the listed columns.
6. Added unanswerable detection: unknown table/column → status="unanswerable" with "cannot answer"
   in the response. Non-SELECT/syntax error → status="invalid_sql".
7. Added one-retry logic on execution error: re-calls generate_sql() with the error message
   appended, giving the LLM a chance to self-correct.
8. Added structured logging throughout using a named logger (analytics_pipeline).
9. Wrote unit tests for all new logic (SQLValidator, token counting, pipeline status) that run
   without an API key.
```

---

## Observability

- [x] **Logging**
  - Description: Added a named logger `analytics_pipeline` in both `src/pipeline.py` and `src/llm_client.py`. No root-logger handlers are configured — handler setup is left to the caller. Log levels: DEBUG for pipeline start, per-stage timing, and per-LLM-call token counts; INFO for pipeline completion (request_id, status, total_ms, token stats); ERROR for LLM generation failures; WARNING for missing database at schema load time.

- [x] **Metrics**
  - Description: Per-stage timing is captured in milliseconds and surfaced in `PipelineOutput.timings` (sql_generation_ms, sql_validation_ms, sql_execution_ms, answer_generation_ms, total_ms). Aggregated LLM stats (llm_calls, prompt_tokens, completion_tokens, total_tokens) are surfaced in `PipelineOutput.total_llm_stats`. These fields are logged at INFO level on pipeline completion, making them available for log-based metric extraction.

- [x] **Tracing**
  - Description: Each pipeline run emits a DEBUG log at start (with request_id and question) and a DEBUG log after each stage completes (with stage name and timing_ms). This provides a per-request trace of stage execution order and duration. The request_id is threaded through all log entries for correlation.

---

## Validation & Quality Assurance

- [x] **SQL validation**
  - Description: Three-layer validation in `SQLValidator.validate()`: (1) Non-SELECT blocking — rejects DELETE, DROP, INSERT, UPDATE, CREATE, ALTER, TRUNCATE, REPLACE, ATTACH, DETACH with a descriptive error. (2) Syntax checking — runs EXPLAIN on an in-memory SQLite connection; catches structural syntax errors while passing "no such table/column" errors to the semantic layer. (3) Semantic checking — verifies referenced table names and column names exist in the loaded schema using regex extraction.

- [x] **Answer quality**
  - Description: The answer generation prompt instructs the LLM to use only the provided SQL results and not invent data. When SQL is None or validation fails, a static "cannot answer" message is returned without calling the LLM, preventing hallucination. When execution returns empty rows, a clear "no rows returned" message is returned.

- [x] **Result consistency**
  - Description: The pipeline enforces a strict status taxonomy: "success" (valid SQL, successful execution, answer generated), "unanswerable" (SQL is None or unknown table/column), "invalid_sql" (non-SELECT or syntax error), "error" (execution failed after retry). Each status maps to a predictable answer format, ensuring consistent behaviour across all question types.

- [x] **Error handling**
  - Description: All LLM calls are wrapped in try/except; errors are logged and surfaced in the stage output's `error` field without crashing the pipeline. SQL execution errors trigger one retry with error feedback. If the retry also fails, status="error" is set. Schema loading failures are logged as warnings and result in an empty schema (the pipeline degrades gracefully rather than crashing at init time).

---

## Maintainability

- [x] **Code organization**
  - Description: `src/pipeline.py` contains all pipeline orchestration logic (AnalyticsPipeline, SQLValidator, SQLiteExecutor, schema loading). `src/llm_client.py` contains all LLM interaction logic (OpenRouterLLMClient, prompt construction, token counting). `src/types.py` is unchanged — it defines the output contract. Each class has a single, clear responsibility.

- [x] **Configuration**
  - Description: Model selection is configurable via the `OPENROUTER_MODEL` environment variable (default: `openai/gpt-5-nano`). Database path is configurable via the `db_path` parameter to `AnalyticsPipeline`. API key is read from `OPENROUTER_API_KEY`. No values are hardcoded in business logic.

- [x] **Error handling**
  - Description: All exceptions are caught at the appropriate layer. LLM errors are caught in `generate_sql()` and `generate_answer()` and surfaced in the stage output's `error` field. Execution errors trigger the retry path. Schema loading errors are caught and logged. The pipeline never raises an unhandled exception from `run()`.

- [x] **Documentation**
  - Description: All public methods have docstrings describing parameters and return values. Inline comments explain non-obvious decisions (e.g., why "no such table" errors from EXPLAIN are passed to the semantic layer rather than treated as syntax failures). This file and SOLUTION_NOTES.md document the overall design.

---

## LLM Efficiency

- [x] **Token usage optimization**
  - Description: The SQL generation prompt is compact: it includes only the table name, column names with types, and the question — no padding or filler. The answer generation prompt caps rows at 30 and uses `ensure_ascii=True` for compact JSON serialisation. The system prompts are concise and instruction-focused. When SQL is None or validation fails, the answer generation LLM call is skipped entirely (0 tokens consumed).

- [x] **Efficient LLM requests**
  - Description: The happy path makes exactly 2 LLM calls per request (SQL generation + answer generation). The retry path adds a third call only on execution failure, which is the minority case. Token counting is implemented and accurate, enabling the efficiency evaluation. `max_tokens` is set conservatively (300 for SQL, 220 for answers) to avoid wasting tokens on overly long completions.

---

## Testing

- [x] **Unit tests**
  - Description: Three new test files added: `tests/test_validator.py` (19 tests covering non-SELECT blocking, syntax checking, and semantic checking), `tests/test_llm_client.py` (5 tests covering token counting, accumulation, pop_stats reset, and None/missing usage handling), `tests/test_pipeline.py` (8 tests covering success, unanswerable, invalid_sql, error, and retry status paths). All run without OPENROUTER_API_KEY.

- [x] **Integration tests**
  - Description: The existing `tests/test_public.py` (unchanged) provides 5 integration tests covering: answerable prompts returning SQL and answer, unanswerable prompt handling, invalid SQL rejection, timing fields, and the full output contract. These require OPENROUTER_API_KEY and a loaded database.

- [x] **Performance tests**
  - Description: `scripts/benchmark.py` (bug fixed) measures avg, p50, and p95 latency plus success rate across the 12 public prompts. Run with `python3 scripts/benchmark.py --runs 3` to get statistically meaningful numbers.

- [x] **Edge case coverage**
  - Description: Unit tests cover: None SQL input, empty SQL string, non-SELECT keywords (DELETE, DROP, INSERT, UPDATE, CREATE, ALTER, TRUNCATE), syntactically invalid SQL, unknown table references, unknown column references, None usage in LLM response, missing usage attribute, retry success path, retry failure path, and all four pipeline status values.

---

## Production Readiness Summary

**What makes your solution production-ready?**
```
1. Security: SQL mutations (DELETE, DROP, INSERT, UPDATE, etc.) are blocked before reaching
   the database. Only SELECT queries are permitted.

2. Correctness: The LLM receives the actual schema (table name + column names + types) on every
   request, eliminating hallucinated column names. The output contract (PipelineOutput) is
   strictly maintained.

3. Observability: Structured logging with a named logger provides per-request traces, per-stage
   timing, and aggregated token counts. All fields needed for log-based alerting and dashboards
   are present.

4. Resilience: Execution errors trigger one self-correcting retry with error feedback. All
   exceptions are caught and surfaced gracefully — the pipeline never crashes on bad input.

5. Testability: 32 unit tests cover all core logic paths without requiring an API key. The
   public integration tests verify end-to-end behaviour.

6. Efficiency: Token counting is accurate. The happy path uses exactly 2 LLM calls. Answer
   generation is skipped when SQL is unavailable, saving tokens on failure paths.
```

**Key improvements over baseline:**
```
- Fixed empty schema context → LLM now generates correct SQL referencing real columns
- Implemented token counting → efficiency evaluation now works
- Implemented SQLValidator → DELETE/DROP queries are blocked; public test passes
- Added unanswerable detection → "cannot answer" message returned for out-of-schema questions
- Added SQL retry → execution errors have a self-correction path
- Fixed benchmark script bug → performance measurement now works
- Added structured logging → production observability
- Added 32 unit tests → regression safety net
```

**Known limitations or future work:**
```
- Regex-based column extraction may produce false positives on complex queries (subqueries, CTEs,
  window functions). A proper SQL parser (sqlglot) would be more robust.
- No multi-turn conversation support (optional feature not implemented).
- No result caching — identical questions always trigger two LLM calls.
- Schema is loaded at init time; schema changes require a pipeline restart.
- The pipeline is synchronous; async LLM calls would improve throughput under load.
```

---

## Benchmark Results

Include your before/after benchmark results here.

**Baseline (before changes):**
- Average latency: ~2900 ms
- p50 latency: ~2500 ms
- p95 latency: ~4700 ms
- Success rate: ~0% (pipeline broken — empty schema context caused all queries to fail)

**Your solution:**
- Average latency: 2604 ms
- p50 latency: 2724 ms
- p95 latency: 3227 ms
- Success rate: 97.2%

**LLM efficiency:**
- Average tokens per request: ~742
- Average LLM calls per request: 2 (happy path)

---

**Completed by:** Muhammad Musharaf  
**Date:** May 12, 2026  
**Time spent:** ~5 hours

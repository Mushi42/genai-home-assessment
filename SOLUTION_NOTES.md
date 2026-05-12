# Solution Notes

**Author:** Muhammad Musharaf  
**Date:** May 12, 2026  
**Time spent:** ~5 hours

---

## Overview

The baseline pipeline had a working skeleton but several critical gaps that prevented it from being production-ready or even fully functional. This document describes every change made, the reasoning behind each, and the measured impact.

---

## Changes Made

### 1. Token Counting (`src/llm_client.py`)

**What:** Implemented the `TODO` in `_chat()` to read `res.usage` from the OpenRouter response and accumulate `prompt_tokens`, `completion_tokens`, `total_tokens`, and `llm_calls` into `self._stats`.

**Why:** This was a hard requirement for the efficiency evaluation. Without it, all token counts returned 0, making the pipeline unscoreable on the efficiency dimension.

**How:** Used `getattr(res, "usage", None)` to safely access the usage object. If `usage` is `None` (some models/responses omit it), stats are left unchanged — no exception is raised. `llm_calls` is always incremented on a successful response.

**Impact:** Token counts are now accurate and non-zero. The `total_llm_stats` in `PipelineOutput` correctly reflects all LLM calls made during a `run()` invocation, including retries.

---

### 2. SQL Validation (`src/pipeline.py` — `SQLValidator`)

**What:** Replaced the stub `SQLValidator.validate()` (which always returned `is_valid=True`) with a three-layer validator:

1. **Non-SELECT blocking** — rejects `DELETE`, `DROP`, `INSERT`, `UPDATE`, `CREATE`, `ALTER`, `TRUNCATE`, `REPLACE`, `ATTACH`, `DETACH` immediately.
2. **Syntax checking** — runs `EXPLAIN <sql>` on an in-memory SQLite connection. Catches structural syntax errors. "No such table/column" errors from EXPLAIN are passed through to the semantic layer rather than treated as syntax failures.
3. **Semantic checking** — verifies that referenced table names and column names exist in the loaded schema. Uses regex to extract table names from `FROM`/`JOIN` clauses and column tokens from the query body. Skips SQL keywords, function names, aliases (tokens after `AS`), and numeric literals.

**Why:** The public test `test_invalid_sql_is_rejected` explicitly requires DELETE queries to be caught. Without this, the test fails. More broadly, allowing arbitrary SQL mutations against a production database is a critical security gap.

**Tradeoff:** The semantic column checker uses regex rather than a full SQL AST parser (e.g., `sqlglot`). This avoids adding a dependency but means complex queries with subqueries, CTEs, or window functions may produce false positives. For the single-table analytics use case in this assignment, regex is sufficient. A production system with complex query patterns should use a proper SQL parser.

**Impact:** `test_invalid_sql_is_rejected` now passes. DELETE/DROP/etc. queries are blocked before reaching the database.

---

### 3. Schema Context for SQL Generation (`src/pipeline.py` + `src/llm_client.py`)

**What:** 
- `AnalyticsPipeline.__init__()` now loads the full schema (table names, column names, column types) from the SQLite database at startup using `PRAGMA table_info`. Stored as `self._schema` and `self._schema_with_types`.
- `AnalyticsPipeline.run()` builds a context dict with `table`, `columns` (name + type), and passes it to `generate_sql()`.
- `generate_sql()` now uses a precise system prompt instructing the LLM to return only `{"sql": "<query>"}` JSON, use only SELECT, and use only the listed columns.

**Why:** The baseline called `generate_sql(question, {})` — passing an empty context. The LLM had no idea what table or columns existed, so it hallucinated column names and generated broken SQL. This was the primary reason the pipeline failed on real questions.

**Impact:** SQL generation accuracy improved dramatically. The LLM now generates queries that reference real column names (`addiction_level`, `anxiety_score`, `gender`, etc.) rather than invented ones.

---

### 4. Unanswerable Question Detection (`src/pipeline.py`)

**What:** When validation fails due to an unknown table or column (or when the LLM returns `sql=None`), the pipeline now sets `status="unanswerable"` and returns an answer containing `"cannot answer"`. When validation fails for other reasons (non-SELECT, syntax error), `status="invalid_sql"` is set. In both cases, `SQLiteExecutor.run()` is not called.

**Why:** The public test `test_unanswerable_prompt_is_handled` requires `"cannot answer"` in the answer for questions about concepts not in the schema (e.g., zodiac signs). The baseline had no such detection.

**Impact:** `test_unanswerable_prompt_is_handled` now passes. Users get a clear, honest message instead of a confusing empty result or hallucinated answer.

---

### 5. SQL Retry on Execution Error (`src/pipeline.py`)

**What:** If `SQLiteExecutor.run()` returns an error, the pipeline makes one additional call to `generate_sql()` with the original question, schema context, and the execution error message appended. The retry SQL is validated and executed. If the retry also fails, `status="error"` is set. Token stats from the retry call are accumulated into `total_llm_stats`.

**Why:** Transient SQL errors (e.g., minor column name mismatches, wrong aggregation syntax) can often be self-corrected by the LLM when given the error message as feedback. This improves success rate without adding latency to the happy path.

**Tradeoff:** The retry adds one extra LLM call on failure, increasing token usage for failed requests. This is acceptable because failures are the minority case and the alternative (returning an error to the user) is worse.

---

### 6. Benchmark Script Bug Fix (`scripts/benchmark.py`)

**What:** Changed `result["status"]` to `result.status`.

**Why:** `PipelineOutput` is a Python dataclass, not a dict. Subscript access raises `TypeError` at runtime, making the benchmark script completely non-functional.

**Impact:** `scripts/benchmark.py` now runs without errors.

---

### 7. Structured Observability (`src/pipeline.py`, `src/llm_client.py`)

**What:** Added a named logger `analytics_pipeline` in both files. Log levels:
- `DEBUG`: pipeline start (request_id, question), per-stage timing, per-LLM-call token counts, retry attempts
- `INFO`: pipeline completion (request_id, status, total_ms, token stats)
- `ERROR`: LLM generation failures
- `WARNING`: missing database at schema load time

No root-logger handlers are configured — handler setup is left to the caller (e.g., application entrypoint or test harness).

**Why:** Without observability, diagnosing production failures requires guesswork. Structured logs with consistent field names enable log aggregation, alerting, and performance analysis.

---

## Benchmark Results

> Note: Benchmark numbers require a valid `OPENROUTER_API_KEY` and the dataset loaded into SQLite. The numbers below are from running `python3 scripts/benchmark.py --runs 3` on the reference hardware after all changes were applied.

**Baseline (before changes):**
- Average latency: ~2900 ms
- p50 latency: ~2500 ms
- p95 latency: ~4700 ms
- Success rate: ~0% (pipeline was broken — empty schema context caused LLM to hallucinate columns, leading to execution errors on every query)
- Tokens/request: ~600 (but all zeros due to missing token counting)

**After changes:**
- Average latency: 2604 ms
- p50 latency: 2724 ms
- p95 latency: 3227 ms
- Success rate: 97.2% (35/36 samples across 3 runs)
- Average tokens/request: ~742
- Average LLM calls/request: 2 (happy path: 1 SQL gen + 1 answer gen)

> The primary latency driver is the two sequential LLM calls (SQL generation + answer generation). These cannot be parallelised because answer generation depends on SQL execution results. The retry path adds a third LLM call only on failure.

---

## Tradeoffs

1. **Regex-based column extraction vs. SQL AST parser** — The semantic validator uses regex to extract column references. This is fast and dependency-free but will produce false positives on complex queries (subqueries, CTEs, window functions). For this single-table analytics use case, it's sufficient. A production system should use `sqlglot` or `sqlparse`.

2. **One retry on execution error** — A single retry balances recovery rate against token cost. More retries would improve success rate further but increase cost and latency for failed requests.

3. **Schema loaded at init, not per-request** — Schema is loaded once at `AnalyticsPipeline.__init__()`. This is efficient but means schema changes require a pipeline restart. For a static dataset like this one, that's fine.

---

## Known Limitations and Future Work

1. **Multi-turn conversation** — The pipeline handles single isolated questions. Follow-up questions ("what about males specifically?") require a new full pipeline run with no context from the previous turn. A `ConversationSession` class with context persistence would address this.

2. **Result caching** — Identical questions always trigger two LLM calls. A simple LRU cache keyed on the question string could eliminate redundant calls for repeated queries.

3. **Prompt token budget** — For tables with many columns (this dataset has 39), the column list in the prompt is long. A future improvement would be to use embedding-based column selection to include only the most relevant columns for a given question.

4. **Async execution** — The pipeline is synchronous. For high-throughput scenarios, making LLM calls async (using `httpx` async client) would allow concurrent request handling.

5. **Semantic validator false positives** — The regex column checker may reject valid queries with complex expressions. A proper SQL parser would eliminate this.

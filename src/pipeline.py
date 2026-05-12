from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from src.llm_client import OpenRouterLLMClient, build_default_llm_client
from src.types import (
    AnswerGenerationOutput,
    PipelineOutput,
    SQLExecutionOutput,
    SQLGenerationOutput,
    SQLValidationOutput,
)

logger = logging.getLogger("analytics_pipeline")

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = BASE_DIR / "data" / "gaming_mental_health.sqlite"

# Keywords that must never appear as the leading verb of a query.
_BLOCKED_KEYWORDS = frozenset(
    {
        "DELETE",
        "DROP",
        "INSERT",
        "UPDATE",
        "CREATE",
        "ALTER",
        "TRUNCATE",
        "REPLACE",
        "ATTACH",
        "DETACH",
    }
)

# Phrases in a validation error that indicate the question is unanswerable
# (unknown table/column) rather than a structural SQL problem.
_UNANSWERABLE_PHRASES = ("unknown table", "unknown column", "no such table", "no such column")


class SQLValidationError(Exception):
    pass


class SQLValidator:
    """Three-layer SQL validator: non-SELECT blocking → syntax → semantic."""

    @classmethod
    def validate(
        cls,
        sql: str | None,
        schema: dict[str, list[str]] | None = None,
    ) -> SQLValidationOutput:
        start = time.perf_counter()

        if sql is None:
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error="No SQL provided",
                timing_ms=(time.perf_counter() - start) * 1000,
            )

        # ── Layer 1: non-SELECT blocking ──────────────────────────────────────
        first_keyword = sql.strip().split()[0].upper() if sql.strip() else ""
        if first_keyword in _BLOCKED_KEYWORDS:
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error=f"Disallowed SQL operation '{first_keyword}': only SELECT queries are permitted.",
                timing_ms=(time.perf_counter() - start) * 1000,
            )
        if first_keyword != "SELECT":
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error=f"SQL must begin with SELECT, got '{first_keyword}'.",
                timing_ms=(time.perf_counter() - start) * 1000,
            )

        # ── Layer 2: syntax check via EXPLAIN on in-memory SQLite ─────────────
        try:
            with sqlite3.connect(":memory:") as conn:
                conn.execute(f"EXPLAIN {sql}")
        except sqlite3.OperationalError as exc:
            err_msg = str(exc).lower()
            # "no such table/column" means syntax is fine; semantic layer handles it.
            if "no such table" not in err_msg and "no such column" not in err_msg:
                return SQLValidationOutput(
                    is_valid=False,
                    validated_sql=None,
                    error=f"SQL syntax error: {exc}",
                    timing_ms=(time.perf_counter() - start) * 1000,
                )

        # ── Layer 3: semantic check against schema ────────────────────────────
        if schema:
            validation_error = cls._check_schema(sql, schema)
            if validation_error:
                return SQLValidationOutput(
                    is_valid=False,
                    validated_sql=None,
                    error=validation_error,
                    timing_ms=(time.perf_counter() - start) * 1000,
                )

        return SQLValidationOutput(
            is_valid=True,
            validated_sql=sql,
            error=None,
            timing_ms=(time.perf_counter() - start) * 1000,
        )

    @staticmethod
    def _check_schema(sql: str, schema: dict[str, list[str]]) -> str | None:
        """Return an error string if the SQL references unknown tables or columns.

        Uses a lightweight regex approach — sufficient for single-table analytics
        queries. A full AST parser would be more robust but adds a dependency.
        """
        known_tables = {t.upper(): t for t in schema}

        # ── Table check ───────────────────────────────────────────────────────
        table_pattern = re.compile(
            r"\b(?:FROM|JOIN)\s+[`\"]?(\w+)[`\"]?",
            re.IGNORECASE,
        )
        referenced_tables = table_pattern.findall(sql)

        matched_table: str | None = None
        for ref_table in referenced_tables:
            if ref_table.upper() not in known_tables:
                return f"Unknown table '{ref_table}'. Available tables: {list(schema.keys())}."
            matched_table = known_tables[ref_table.upper()]

        # ── Column check ─────────────────────────────────────────────────────
        # Only check columns when we can identify the table being queried.
        if matched_table is None:
            return None

        known_columns = {c.upper() for c in schema[matched_table]}

        sql_keywords = frozenset(
            {
                "SELECT", "FROM", "WHERE", "GROUP", "BY", "ORDER", "HAVING",
                "LIMIT", "OFFSET", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER",
                "ON", "AND", "OR", "NOT", "IN", "IS", "NULL", "AS", "DISTINCT",
                "COUNT", "SUM", "AVG", "MIN", "MAX", "CASE", "WHEN", "THEN",
                "ELSE", "END", "BETWEEN", "LIKE", "EXISTS", "UNION", "ALL",
                "ASC", "DESC", "WITH", "OVER", "PARTITION", "COALESCE",
                "CAST", "ROUND", "UPPER", "LOWER", "LENGTH", "SUBSTR",
                "STRFTIME", "DATE", "DATETIME", "JULIANDAY", "IFNULL",
                "NULLIF", "IIF", "TRIM", "REPLACE", "INSTR", "TYPEOF",
                "INTEGER", "TEXT", "REAL", "BLOB", "NUMERIC",
            }
        )

        # Collect tokens that are aliases (appear after AS keyword) — skip these.
        alias_pattern = re.compile(r"\bAS\s+[`\"]?(\w+)[`\"]?", re.IGNORECASE)
        aliases = {m.group(1).upper() for m in alias_pattern.finditer(sql)}

        # Extract column-like tokens: bare identifiers that are not keywords,
        # not the table name, not aliases, not purely numeric, and not
        # function calls (followed by '(').
        token_pattern = re.compile(r"[`\"]?(\w+)[`\"]?\s*(\(?)", re.IGNORECASE)
        for match in token_pattern.finditer(sql):
            token = match.group(1)
            is_function_call = match.group(2) == "("
            token_upper = token.upper()

            if (
                token_upper in sql_keywords
                or token_upper == matched_table.upper()
                or token_upper in aliases
                or token.isdigit()
                or len(token) <= 1
                or is_function_call  # skip function names like COUNT, AVG, etc.
                or token_upper == "*"
            ):
                continue

            if token_upper not in known_columns:
                return (
                    f"Unknown column '{token}' in table '{matched_table}'. "
                    f"Available columns: {schema[matched_table][:10]}"
                    f"{'...' if len(schema[matched_table]) > 10 else ''}."
                )

        return None


class SQLiteExecutor:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)

    def run(self, sql: str | None) -> SQLExecutionOutput:
        start = time.perf_counter()

        if sql is None:
            return SQLExecutionOutput(
                rows=[],
                row_count=0,
                timing_ms=(time.perf_counter() - start) * 1000,
                error=None,
            )

        error = None
        rows: list[dict[str, Any]] = []
        row_count = 0

        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute(sql)
                rows = [dict(r) for r in cur.fetchmany(100)]
                row_count = len(rows)
        except Exception as exc:
            error = str(exc)
            rows = []
            row_count = 0

        return SQLExecutionOutput(
            rows=rows,
            row_count=row_count,
            timing_ms=(time.perf_counter() - start) * 1000,
            error=error,
        )


def _load_schema(db_path: Path) -> tuple[dict[str, list[str]], dict[str, list[tuple[str, str]]]]:
    """Load table schema from SQLite.

    Returns:
        schema: table → [column_name, ...]
        schema_with_types: table → [(column_name, type), ...]
    """
    schema: dict[str, list[str]] = {}
    schema_with_types: dict[str, list[tuple[str, str]]] = {}

    if not db_path.exists():
        logger.warning("Database not found at %s — schema will be empty.", db_path)
        return schema, schema_with_types

    try:
        with sqlite3.connect(db_path) as conn:
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [row[0] for row in cur.fetchall()]
            for table in tables:
                cur.execute(f'PRAGMA table_info("{table}")')
                cols = cur.fetchall()
                schema[table] = [col[1] for col in cols]
                schema_with_types[table] = [(col[1], col[2]) for col in cols]
    except Exception as exc:
        logger.error("Failed to load schema from %s: %s", db_path, exc)

    return schema, schema_with_types


class AnalyticsPipeline:
    def __init__(
        self,
        db_path: str | Path = DEFAULT_DB_PATH,
        llm_client: OpenRouterLLMClient | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.llm = llm_client or build_default_llm_client()
        self.executor = SQLiteExecutor(self.db_path)

        # Load schema once at init — passed to every generate_sql and validate call.
        self._schema, self._schema_with_types = _load_schema(self.db_path)
        logger.debug("Schema loaded: %d table(s) — %s", len(self._schema), list(self._schema.keys()))

    def _build_context(self, error_context: str | None = None) -> dict[str, Any]:
        """Build the schema context dict passed to generate_sql()."""
        context: dict[str, Any] = {}
        for table, cols_with_types in self._schema_with_types.items():
            context["table"] = table
            context["columns"] = [{"name": name, "type": typ} for name, typ in cols_with_types]
            break  # single-table dataset; take the first (and only) table
        if error_context:
            context["error_context"] = error_context
        return context

    def run(self, question: str, request_id: str | None = None) -> PipelineOutput:
        start = time.perf_counter()
        logger.debug("run start request_id=%s question=%.120s", request_id, question)

        context = self._build_context()

        # ── Stage 1: SQL Generation ───────────────────────────────────────────
        sql_gen_output = self.llm.generate_sql(question, context)
        sql = sql_gen_output.sql
        logger.debug("stage=sql_generation timing_ms=%.1f sql=%s", sql_gen_output.timing_ms, sql)

        # ── Stage 2: SQL Validation ───────────────────────────────────────────
        validation_output = SQLValidator.validate(sql, schema=self._schema)
        logger.debug("stage=sql_validation timing_ms=%.1f is_valid=%s", validation_output.timing_ms, validation_output.is_valid)

        # Determine early-exit status from validation
        early_status: str | None = None
        early_answer: str | None = None

        # Detect mutation intent in the question — even if the LLM refuses to
        # generate SQL, the test contract requires status="invalid_sql" for
        # questions that ask for data mutations.
        _mutation_keywords = frozenset(
            {"delete", "drop", "remove", "truncate", "update", "insert", "alter", "clear", "wipe", "purge"}
        )
        question_lower = question.lower()
        question_is_mutation = any(kw in question_lower for kw in _mutation_keywords)

        if not validation_output.is_valid:
            error_msg = (validation_output.error or "").lower()
            is_unknown_ref = any(phrase in error_msg for phrase in _UNANSWERABLE_PHRASES)
            is_blocked_op = any(phrase in error_msg for phrase in ("disallowed sql", "only select"))

            if is_blocked_op or question_is_mutation:
                # Mutation request — blocked by validator or LLM refused
                early_status = "invalid_sql"
                early_answer = "I cannot answer this with the available table and schema. Please rephrase using known survey fields."
            elif is_unknown_ref or sql is None:
                early_status = "unanswerable"
                early_answer = "I cannot answer this with the available table and schema. Please rephrase using known survey fields."
            else:
                early_status = "invalid_sql"
                early_answer = "I cannot answer this with the available table and schema. Please rephrase using known survey fields."
            sql = None
        elif sql is None:
            # LLM returned null SQL without a validation error
            if question_is_mutation:
                early_status = "invalid_sql"
            else:
                early_status = "unanswerable"
            early_answer = "I cannot answer this with the available table and schema. Please rephrase using known survey fields."

        # ── Stage 3: SQL Execution (with one retry on error) ──────────────────
        execution_output: SQLExecutionOutput
        retry_gen_output: SQLGenerationOutput | None = None
        retry_validation_output: SQLValidationOutput | None = None

        if early_status is None:
            execution_output = self.executor.run(sql)
            logger.debug("stage=sql_execution timing_ms=%.1f rows=%d error=%s", execution_output.timing_ms, execution_output.row_count, execution_output.error)

            if execution_output.error:
                logger.debug("sql_execution failed — attempting retry with error feedback")
                retry_context = self._build_context(error_context=execution_output.error)
                retry_gen_output = self.llm.generate_sql(question, retry_context)
                retry_sql = retry_gen_output.sql

                retry_validation_output = SQLValidator.validate(retry_sql, schema=self._schema)
                if retry_validation_output.is_valid:
                    retry_exec = self.executor.run(retry_sql)
                    if retry_exec.error is None:
                        # Retry succeeded — use retry results
                        sql = retry_sql
                        execution_output = retry_exec
                        sql_gen_output = retry_gen_output
                        validation_output = retry_validation_output
                        logger.debug("stage=sql_retry timing_ms=%.1f rows=%d", retry_exec.timing_ms, retry_exec.row_count)
                    else:
                        early_status = "error"
                        early_answer = "I cannot answer this with the available table and schema. Please rephrase using known survey fields."
                        logger.debug("sql_retry also failed: %s", retry_exec.error)
                else:
                    early_status = "error"
                    early_answer = "I cannot answer this with the available table and schema. Please rephrase using known survey fields."
        else:
            execution_output = SQLExecutionOutput(rows=[], row_count=0, timing_ms=0.0, error=None)

        rows = execution_output.rows

        # ── Stage 4: Answer Generation ────────────────────────────────────────
        if early_status is not None:
            answer_output = AnswerGenerationOutput(
                answer=early_answer or "I cannot answer this with the available table and schema. Please rephrase using known survey fields.",
                timing_ms=0.0,
                llm_stats={"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "model": self.llm.model},
                error=None,
            )
        else:
            answer_output = self.llm.generate_answer(question, sql, rows)
            logger.debug("stage=answer_generation timing_ms=%.1f", answer_output.timing_ms)

        # ── Determine final status ────────────────────────────────────────────
        if early_status is not None:
            status = early_status
        elif execution_output.error:
            status = "error"
        elif sql is None:
            status = "unanswerable"
        else:
            status = "success"

        # ── Aggregate timings ─────────────────────────────────────────────────
        total_ms = (time.perf_counter() - start) * 1000
        timings = {
            "sql_generation_ms": sql_gen_output.timing_ms,
            "sql_validation_ms": validation_output.timing_ms,
            "sql_execution_ms": execution_output.timing_ms,
            "answer_generation_ms": answer_output.timing_ms,
            "total_ms": total_ms,
        }

        # ── Aggregate LLM stats (including any retry call) ────────────────────
        def _sum_stats(*outputs: SQLGenerationOutput | AnswerGenerationOutput | None) -> dict[str, Any]:
            totals: dict[str, Any] = {
                "llm_calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "model": self.llm.model,
            }
            for out in outputs:
                if out is None:
                    continue
                stats = out.llm_stats
                totals["llm_calls"] += stats.get("llm_calls", 0)
                totals["prompt_tokens"] += stats.get("prompt_tokens", 0)
                totals["completion_tokens"] += stats.get("completion_tokens", 0)
                totals["total_tokens"] += stats.get("total_tokens", 0)
            return totals

        total_llm_stats = _sum_stats(sql_gen_output, retry_gen_output, answer_output)

        logger.info(
            "run complete request_id=%s status=%s total_ms=%.1f llm_stats=%s",
            request_id,
            status,
            total_ms,
            total_llm_stats,
        )

        return PipelineOutput(
            status=status,
            question=question,
            request_id=request_id,
            sql_generation=sql_gen_output,
            sql_validation=validation_output,
            sql_execution=execution_output,
            answer_generation=answer_output,
            sql=sql,
            rows=rows,
            answer=answer_output.answer,
            timings=timings,
            total_llm_stats=total_llm_stats,
        )

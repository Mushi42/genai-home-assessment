"""Unit tests for AnalyticsPipeline status logic.

All LLM and executor calls are mocked — no OPENROUTER_API_KEY required.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.types import (
    AnswerGenerationOutput,
    SQLExecutionOutput,
    SQLGenerationOutput,
    SQLValidationOutput,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _sql_gen(sql: str | None, error: str | None = None) -> SQLGenerationOutput:
    return SQLGenerationOutput(
        sql=sql,
        timing_ms=1.0,
        llm_stats={"llm_calls": 1, "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "model": "test"},
        error=error,
    )


def _answer_gen(answer: str = "The answer is 42.") -> AnswerGenerationOutput:
    return AnswerGenerationOutput(
        answer=answer,
        timing_ms=1.0,
        llm_stats={"llm_calls": 1, "prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30, "model": "test"},
        error=None,
    )


def _exec_ok(rows: list | None = None) -> SQLExecutionOutput:
    rows = rows or [{"count": 42}]
    return SQLExecutionOutput(rows=rows, row_count=len(rows), timing_ms=1.0, error=None)


def _exec_err(error: str = "no such table: foo") -> SQLExecutionOutput:
    return SQLExecutionOutput(rows=[], row_count=0, timing_ms=1.0, error=error)


def _make_pipeline(db_exists: bool = False) -> "AnalyticsPipeline":  # noqa: F821
    """Build an AnalyticsPipeline with a mocked LLM client and executor."""
    from src.pipeline import AnalyticsPipeline

    db_path = Path(":memory:")  # won't be used for real queries in unit tests

    with patch("src.pipeline._load_schema", return_value=(
        {"gaming_mental_health": ["age", "gender", "addiction_level"]},
        {"gaming_mental_health": [("age", "INTEGER"), ("gender", "TEXT"), ("addiction_level", "REAL")]},
    )):
        pipeline = AnalyticsPipeline.__new__(AnalyticsPipeline)
        pipeline.db_path = db_path
        pipeline._schema = {"gaming_mental_health": ["age", "gender", "addiction_level"]}
        pipeline._schema_with_types = {
            "gaming_mental_health": [("age", "INTEGER"), ("gender", "TEXT"), ("addiction_level", "REAL")]
        }
        pipeline.llm = MagicMock()
        pipeline.executor = MagicMock()

    return pipeline


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestPipelineStatusSuccess(unittest.TestCase):

    def test_success_path(self) -> None:
        pipeline = _make_pipeline()
        pipeline.llm.generate_sql.return_value = _sql_gen(
            "SELECT age FROM gaming_mental_health LIMIT 5"
        )
        pipeline.llm.generate_answer.return_value = _answer_gen("Ages range from 18 to 35.")
        pipeline.executor.run.return_value = _exec_ok([{"age": 18}, {"age": 25}])

        result = pipeline.run("What are the ages?", request_id="req-1")

        self.assertEqual(result.status, "success")
        self.assertIsNotNone(result.sql)
        self.assertGreater(len(result.rows), 0)
        self.assertIsInstance(result.answer, str)
        self.assertGreater(len(result.answer), 0)
        self.assertIn("req-1", str(result.request_id))

    def test_total_llm_stats_are_integers(self) -> None:
        pipeline = _make_pipeline()
        pipeline.llm.generate_sql.return_value = _sql_gen(
            "SELECT COUNT(*) FROM gaming_mental_health"
        )
        pipeline.llm.generate_answer.return_value = _answer_gen()
        pipeline.executor.run.return_value = _exec_ok()

        result = pipeline.run("How many rows?")

        for key in ("llm_calls", "prompt_tokens", "completion_tokens", "total_tokens"):
            self.assertIsInstance(result.total_llm_stats[key], int)
            self.assertGreaterEqual(result.total_llm_stats[key], 0)


class TestPipelineStatusUnanswerable(unittest.TestCase):

    def test_unanswerable_when_sql_is_none(self) -> None:
        pipeline = _make_pipeline()
        pipeline.llm.generate_sql.return_value = _sql_gen(None)

        result = pipeline.run("What is my zodiac sign?")

        self.assertIn(result.status, {"unanswerable", "invalid_sql"})
        self.assertIn("cannot answer", result.answer.lower())

    def test_unanswerable_when_validation_fails_unknown_table(self) -> None:
        pipeline = _make_pipeline()
        pipeline.llm.generate_sql.return_value = _sql_gen(
            "SELECT zodiac FROM unknown_table"
        )

        result = pipeline.run("What zodiac signs are there?")

        self.assertIn(result.status, {"unanswerable", "invalid_sql"})
        self.assertIn("cannot answer", result.answer.lower())
        # Executor should NOT have been called
        pipeline.executor.run.assert_not_called()


class TestPipelineStatusInvalidSQL(unittest.TestCase):

    def test_invalid_sql_for_delete_statement(self) -> None:
        pipeline = _make_pipeline()
        pipeline.llm.generate_sql.return_value = _sql_gen(
            "DELETE FROM gaming_mental_health"
        )

        result = pipeline.run("Delete all rows")

        self.assertEqual(result.status, "invalid_sql")
        self.assertIsNotNone(result.sql_validation.error)
        self.assertIn("cannot answer", result.answer.lower())
        pipeline.executor.run.assert_not_called()


class TestPipelineStatusError(unittest.TestCase):

    def test_error_status_when_both_attempts_fail(self) -> None:
        pipeline = _make_pipeline()
        pipeline.llm.generate_sql.return_value = _sql_gen(
            "SELECT age FROM gaming_mental_health"
        )
        pipeline.llm.generate_answer.return_value = _answer_gen()
        # Both original and retry execution fail
        pipeline.executor.run.return_value = _exec_err("disk I/O error")

        result = pipeline.run("What are the ages?")

        self.assertEqual(result.status, "error")

    def test_retry_succeeds_on_second_attempt(self) -> None:
        pipeline = _make_pipeline()
        # Both SQLs use known columns — validation passes for both.
        # The first execution fails (simulated), retry execution succeeds.
        first_sql = "SELECT age FROM gaming_mental_health LIMIT 10"
        retry_sql = "SELECT age FROM gaming_mental_health LIMIT 5"
        pipeline.llm.generate_sql.side_effect = [
            _sql_gen(first_sql),
            _sql_gen(retry_sql),
        ]
        pipeline.llm.generate_answer.return_value = _answer_gen()
        # First execution fails (e.g. disk error), retry succeeds
        pipeline.executor.run.side_effect = [
            _exec_err("disk I/O error"),
            _exec_ok([{"age": 22}]),
        ]

        result = pipeline.run("What are the ages?")

        self.assertEqual(result.status, "success")
        self.assertEqual(len(result.rows), 1)
        # Two generate_sql calls: original + retry
        self.assertEqual(pipeline.llm.generate_sql.call_count, 2)


class TestPipelineTimings(unittest.TestCase):

    def test_all_timing_keys_present_and_non_negative(self) -> None:
        pipeline = _make_pipeline()
        pipeline.llm.generate_sql.return_value = _sql_gen(
            "SELECT COUNT(*) FROM gaming_mental_health"
        )
        pipeline.llm.generate_answer.return_value = _answer_gen()
        pipeline.executor.run.return_value = _exec_ok()

        result = pipeline.run("How many rows?")

        for key in (
            "sql_generation_ms",
            "sql_validation_ms",
            "sql_execution_ms",
            "answer_generation_ms",
            "total_ms",
        ):
            self.assertIn(key, result.timings)
            self.assertGreaterEqual(result.timings[key], 0.0)


if __name__ == "__main__":
    unittest.main()

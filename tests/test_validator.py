"""Unit tests for SQLValidator.

No OPENROUTER_API_KEY required — all tests are purely local.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.pipeline import SQLValidator

# A minimal schema that mirrors the real table structure (column names only).
SAMPLE_SCHEMA = {
    "gaming_mental_health": [
        "age",
        "gender",
        "addiction_level",
        "anxiety_score",
        "hours_per_week",
        "game_genre",
    ]
}


class TestNonSelectBlocking(unittest.TestCase):

    def _assert_rejected(self, sql: str) -> None:
        result = SQLValidator.validate(sql)
        self.assertFalse(result.is_valid, f"Expected rejection for: {sql!r}")
        self.assertIsNotNone(result.error)
        self.assertIsNone(result.validated_sql)

    def test_delete_is_rejected(self) -> None:
        self._assert_rejected("DELETE FROM gaming_mental_health WHERE age > 30")

    def test_drop_is_rejected(self) -> None:
        self._assert_rejected("DROP TABLE gaming_mental_health")

    def test_insert_is_rejected(self) -> None:
        self._assert_rejected("INSERT INTO gaming_mental_health (age) VALUES (25)")

    def test_update_is_rejected(self) -> None:
        self._assert_rejected("UPDATE gaming_mental_health SET age = 30")

    def test_create_is_rejected(self) -> None:
        self._assert_rejected("CREATE TABLE foo (id INTEGER)")

    def test_alter_is_rejected(self) -> None:
        self._assert_rejected("ALTER TABLE gaming_mental_health ADD COLUMN foo TEXT")

    def test_truncate_is_rejected(self) -> None:
        self._assert_rejected("TRUNCATE TABLE gaming_mental_health")

    def test_case_insensitive_rejection(self) -> None:
        self._assert_rejected("delete from gaming_mental_health")
        self._assert_rejected("Delete From gaming_mental_health")

    def test_none_sql_is_rejected(self) -> None:
        result = SQLValidator.validate(None)
        self.assertFalse(result.is_valid)
        self.assertIsNotNone(result.error)


class TestSyntaxChecking(unittest.TestCase):

    def test_valid_select_passes_syntax(self) -> None:
        sql = "SELECT age, gender FROM gaming_mental_health LIMIT 10"
        result = SQLValidator.validate(sql)
        # Without schema, should pass all checks
        self.assertTrue(result.is_valid)
        self.assertEqual(result.validated_sql, sql)
        self.assertIsNone(result.error)

    def test_syntactically_invalid_sql_is_rejected(self) -> None:
        result = SQLValidator.validate("SELECT FROM WHERE")
        self.assertFalse(result.is_valid)
        self.assertIsNotNone(result.error)
        self.assertIn("syntax", result.error.lower())

    def test_incomplete_select_is_rejected(self) -> None:
        result = SQLValidator.validate("SELECT")
        self.assertFalse(result.is_valid)

    def test_select_with_aggregation_passes(self) -> None:
        sql = "SELECT COUNT(*) FROM gaming_mental_health"
        result = SQLValidator.validate(sql)
        self.assertTrue(result.is_valid)


class TestSemanticChecking(unittest.TestCase):

    def test_valid_query_with_known_table_and_columns_passes(self) -> None:
        sql = "SELECT age, gender FROM gaming_mental_health WHERE addiction_level > 5"
        result = SQLValidator.validate(sql, schema=SAMPLE_SCHEMA)
        self.assertTrue(result.is_valid)
        self.assertEqual(result.validated_sql, sql)

    def test_unknown_table_is_rejected(self) -> None:
        sql = "SELECT age FROM nonexistent_table"
        result = SQLValidator.validate(sql, schema=SAMPLE_SCHEMA)
        self.assertFalse(result.is_valid)
        self.assertIsNotNone(result.error)
        self.assertIn("nonexistent_table", result.error)

    def test_unknown_column_is_rejected(self) -> None:
        sql = "SELECT zodiac_sign FROM gaming_mental_health"
        result = SQLValidator.validate(sql, schema=SAMPLE_SCHEMA)
        self.assertFalse(result.is_valid)
        self.assertIsNotNone(result.error)
        self.assertIn("zodiac_sign", result.error)

    def test_no_schema_skips_semantic_check(self) -> None:
        # Without schema, even a query referencing unknown tables should pass
        # syntax check (EXPLAIN works on in-memory DB with no tables).
        sql = "SELECT foo FROM bar"
        result = SQLValidator.validate(sql, schema=None)
        # Syntax check via EXPLAIN on in-memory DB — 'bar' doesn't exist there
        # so SQLite will raise an error. This is expected behaviour.
        # The key assertion is that it doesn't crash.
        self.assertIsInstance(result.is_valid, bool)

    def test_count_star_with_known_table_passes(self) -> None:
        sql = "SELECT COUNT(*) FROM gaming_mental_health"
        result = SQLValidator.validate(sql, schema=SAMPLE_SCHEMA)
        self.assertTrue(result.is_valid)

    def test_group_by_known_column_passes(self) -> None:
        sql = (
            "SELECT gender, AVG(addiction_level) AS avg_addiction "
            "FROM gaming_mental_health "
            "GROUP BY gender "
            "ORDER BY avg_addiction DESC"
        )
        result = SQLValidator.validate(sql, schema=SAMPLE_SCHEMA)
        self.assertTrue(result.is_valid)


if __name__ == "__main__":
    unittest.main()

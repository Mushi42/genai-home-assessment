"""Unit tests for OpenRouterLLMClient token counting logic.

These tests mock the OpenRouter SDK and do NOT require OPENROUTER_API_KEY.
"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.llm_client import OpenRouterLLMClient


def _make_client() -> OpenRouterLLMClient:
    """Build a client with a mocked OpenRouter SDK."""
    with patch("src.llm_client.OpenRouterLLMClient.__init__", lambda self, api_key, model=None: None):
        client = OpenRouterLLMClient.__new__(OpenRouterLLMClient)

    client.model = "test-model"
    client._stats = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    client._client = MagicMock()
    return client


def _make_response(prompt_tokens: int, completion_tokens: int, total_tokens: int) -> MagicMock:
    """Build a fake OpenRouter response with usage and one choice."""
    usage = MagicMock()
    usage.prompt_tokens = prompt_tokens
    usage.completion_tokens = completion_tokens
    usage.total_tokens = total_tokens

    message = MagicMock()
    message.content = "SELECT 1"

    choice = MagicMock()
    choice.message = message

    response = MagicMock()
    response.usage = usage
    response.choices = [choice]
    return response


class TestTokenCounting(unittest.TestCase):

    def test_stats_incremented_on_successful_call(self) -> None:
        client = _make_client()
        client._client.chat.send.return_value = _make_response(100, 50, 150)

        client._chat([{"role": "user", "content": "hi"}], temperature=0.0, max_tokens=100)

        self.assertEqual(client._stats["prompt_tokens"], 100)
        self.assertEqual(client._stats["completion_tokens"], 50)
        self.assertEqual(client._stats["total_tokens"], 150)
        self.assertEqual(client._stats["llm_calls"], 1)

    def test_stats_accumulate_across_multiple_calls(self) -> None:
        client = _make_client()
        client._client.chat.send.return_value = _make_response(100, 50, 150)

        client._chat([{"role": "user", "content": "first"}], temperature=0.0, max_tokens=100)
        client._chat([{"role": "user", "content": "second"}], temperature=0.0, max_tokens=100)

        self.assertEqual(client._stats["prompt_tokens"], 200)
        self.assertEqual(client._stats["completion_tokens"], 100)
        self.assertEqual(client._stats["total_tokens"], 300)
        self.assertEqual(client._stats["llm_calls"], 2)

    def test_pop_stats_returns_accumulated_and_resets(self) -> None:
        client = _make_client()
        client._client.chat.send.return_value = _make_response(80, 40, 120)

        client._chat([{"role": "user", "content": "q"}], temperature=0.0, max_tokens=100)
        stats = client.pop_stats()

        self.assertEqual(stats["prompt_tokens"], 80)
        self.assertEqual(stats["completion_tokens"], 40)
        self.assertEqual(stats["total_tokens"], 120)
        self.assertEqual(stats["llm_calls"], 1)

        # After pop, stats should be reset to zero
        reset = client._stats
        self.assertEqual(reset["prompt_tokens"], 0)
        self.assertEqual(reset["completion_tokens"], 0)
        self.assertEqual(reset["total_tokens"], 0)
        self.assertEqual(reset["llm_calls"], 0)

    def test_none_usage_does_not_raise_and_leaves_stats_at_zero(self) -> None:
        client = _make_client()

        message = MagicMock()
        message.content = "SELECT 1"
        choice = MagicMock()
        choice.message = message
        response = MagicMock()
        response.usage = None
        response.choices = [choice]
        client._client.chat.send.return_value = response

        # Should not raise
        result = client._chat([{"role": "user", "content": "q"}], temperature=0.0, max_tokens=100)

        self.assertEqual(result, "SELECT 1")
        # Token counts stay zero; llm_calls still increments
        self.assertEqual(client._stats["prompt_tokens"], 0)
        self.assertEqual(client._stats["completion_tokens"], 0)
        self.assertEqual(client._stats["total_tokens"], 0)
        self.assertEqual(client._stats["llm_calls"], 1)

    def test_missing_usage_attribute_does_not_raise(self) -> None:
        client = _make_client()

        message = MagicMock()
        message.content = "SELECT 2"
        choice = MagicMock()
        choice.message = message
        # response has no 'usage' attribute at all
        response = MagicMock(spec=["choices"])
        response.choices = [choice]
        client._client.chat.send.return_value = response

        result = client._chat([{"role": "user", "content": "q"}], temperature=0.0, max_tokens=100)

        self.assertEqual(result, "SELECT 2")
        self.assertEqual(client._stats["prompt_tokens"], 0)
        self.assertEqual(client._stats["llm_calls"], 1)


if __name__ == "__main__":
    unittest.main()

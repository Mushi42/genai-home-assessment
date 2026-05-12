from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from src.types import SQLGenerationOutput, AnswerGenerationOutput

DEFAULT_MODEL = "openai/gpt-4o-mini"

logger = logging.getLogger("analytics_pipeline")


class OpenRouterLLMClient:
    """LLM client using the OpenRouter SDK for chat completions."""

    provider_name = "openrouter"

    def __init__(self, api_key: str, model: str | None = None) -> None:
        try:
            from openrouter import OpenRouter
        except ModuleNotFoundError as exc:
            raise RuntimeError("Missing dependency: install 'openrouter'.") from exc
        self.model = model or os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL)
        self._client = OpenRouter(api_key=api_key)
        self._stats = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _chat(self, messages: list[dict[str, str]], temperature: float, max_tokens: int) -> str:
        res = self._client.chat.send(
            messages=messages,
            model=self.model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
        )

        choices = getattr(res, "choices", None) or []
        if not choices:
            raise RuntimeError("OpenRouter response contained no choices.")
        content = getattr(getattr(choices[0], "message", None), "content", None)

        # Some models return content as a list of content blocks (e.g. [{"type": "text", "text": "..."}])
        # Normalise to a plain string.
        if isinstance(content, list):
            text_parts = [
                block.get("text", "") if isinstance(block, dict) else str(block)
                for block in content
            ]
            content = "".join(text_parts)

        if not isinstance(content, str):
            raise RuntimeError(f"OpenRouter response content is not text (got {type(content).__name__}).")

        # Token counting — read usage from response, accumulate stats.
        # usage may be None on some models/responses; handle gracefully.
        usage = getattr(res, "usage", None)
        if usage is not None:
            self._stats["prompt_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
            self._stats["completion_tokens"] += getattr(usage, "completion_tokens", 0) or 0
            self._stats["total_tokens"] += getattr(usage, "total_tokens", 0) or 0
        self._stats["llm_calls"] += 1

        logger.debug(
            "llm_chat prompt_tokens=%d completion_tokens=%d total_tokens=%d",
            self._stats["prompt_tokens"],
            self._stats["completion_tokens"],
            self._stats["total_tokens"],
        )

        return content.strip()

    @staticmethod
    def _extract_sql(text: str) -> str | None:
        maybe_json = text.strip()
        if maybe_json.startswith("{") and maybe_json.endswith("}"):
            try:
                parsed = json.loads(maybe_json)
                sql = parsed.get("sql")
                if isinstance(sql, str) and sql.strip():
                    return sql.strip()
                return None
            except json.JSONDecodeError:
                pass
        lower = text.lower()
        idx = lower.find("select ")
        if idx >= 0:
            return text[idx:].strip()
        return None

    def generate_sql(self, question: str, context: dict) -> SQLGenerationOutput:
        """Generate a SELECT SQL query from a natural language question.

        context must contain:
            table   (str)  — table name
            columns (list) — [{"name": ..., "type": ...}, ...]
        Optional:
            error_context (str) — previous execution error for retry prompts
        """
        table = context.get("table", "")
        columns = context.get("columns", [])
        error_context = context.get("error_context")

        # Build a compact column list: "col_name (TYPE), ..."
        col_list = ", ".join(f"{c['name']} ({c['type']})" for c in columns) if columns else "(schema unavailable)"

        system_prompt = (
            "You are a SQLite SQL expert. "
            "Your only job is to return a valid SQLite SELECT query as a JSON object.\n"
            "Rules:\n"
            "- Return ONLY a JSON object in this exact format: {\"sql\": \"<your SELECT query>\"}\n"
            "- Use only SELECT statements — never DELETE, UPDATE, INSERT, DROP, or any other mutation.\n"
            "- Use only the table and columns listed below — do not invent column names.\n"
            "- If the question cannot be answered with the available columns, return: {\"sql\": null}"
        )

        user_parts = [
            f"Table: {table}",
            f"Columns: {col_list}",
            f"Question: {question}",
        ]
        if error_context:
            user_parts.append(
                f"\nThe previous SQL attempt failed with this error:\n{error_context}\n"
                "Please fix the query and return a corrected version."
            )
        user_prompt = "\n".join(user_parts)

        start = time.perf_counter()
        error = None
        sql = None

        try:
            text = self._chat(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
                max_tokens=300,
            )
            sql = self._extract_sql(text)
        except Exception as exc:
            error = str(exc)
            logger.error("generate_sql failed: %s", exc)

        timing_ms = (time.perf_counter() - start) * 1000
        llm_stats = self.pop_stats()
        llm_stats["model"] = self.model

        return SQLGenerationOutput(
            sql=sql,
            timing_ms=timing_ms,
            llm_stats=llm_stats,
            error=error,
        )

    def generate_answer(self, question: str, sql: str | None, rows: list[dict[str, Any]]) -> AnswerGenerationOutput:
        if not sql:
            return AnswerGenerationOutput(
                answer="I cannot answer this with the available table and schema. Please rephrase using known survey fields.",
                timing_ms=0.0,
                llm_stats={"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "model": self.model},
                error=None,
            )
        if not rows:
            return AnswerGenerationOutput(
                answer="Query executed, but no rows were returned.",
                timing_ms=0.0,
                llm_stats={"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "model": self.model},
                error=None,
            )

        system_prompt = (
            "You are a concise analytics assistant. "
            "Use only the provided SQL results. Do not invent data."
        )
        user_prompt = (
            f"Question:\n{question}\n\nSQL:\n{sql}\n\n"
            f"Rows (JSON):\n{json.dumps(rows[:30], ensure_ascii=True)}\n\n"
            "Write a concise answer in plain English."
        )

        start = time.perf_counter()
        error = None
        answer = ""

        try:
            answer = self._chat(
                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                temperature=0.2,
                max_tokens=220,
            )
        except Exception as exc:
            error = str(exc)
            answer = f"Error generating answer: {error}"

        timing_ms = (time.perf_counter() - start) * 1000
        llm_stats = self.pop_stats()
        llm_stats["model"] = self.model

        return AnswerGenerationOutput(
            answer=answer,
            timing_ms=timing_ms,
            llm_stats=llm_stats,
            error=error,
        )

    def pop_stats(self) -> dict[str, Any]:
        out = dict(self._stats or {})
        self._stats = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        return out


def build_default_llm_client() -> OpenRouterLLMClient:
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is required.")
    return OpenRouterLLMClient(api_key=api_key)

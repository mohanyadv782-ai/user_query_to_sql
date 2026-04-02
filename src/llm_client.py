from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from dotenv import load_dotenv

from src.types import SQLGenerationOutput, AnswerGenerationOutput

DEFAULT_MODEL = "openai/gpt-5-nano"

load_dotenv()

# Phrases the LLM might use to signal it cannot answer
_UNANSWERABLE_PHRASES = [
    "cannot answer",
    "can't answer",
    "unable to answer",
    "don't know",
    "no sql",
    "not possible",
    "unanswerable",
    "cannot generate",
    "not applicable",
    "insufficient",
]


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
        self._stats: dict[str, Any] = {
            "llm_calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self._disabled_reason: str | None = None

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        # Lightweight approximation that behaves better than raw char/4
        # for short prompts and structured JSON payloads.
        token_like_parts = re.findall(r"\w+|[^\w\s]", text, flags=re.UNICODE)
        return max(1, int(len(token_like_parts) * 1.15))

    def _chat(self, messages: list[dict[str, str]], temperature: float, max_tokens: int) -> str:
        if self._disabled_reason is not None:
            raise RuntimeError(f"LLM client disabled: {self._disabled_reason}")

        try:
            res = self._client.chat.send(
                messages=messages,
                model=self.model,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=False,
            )
        except Exception as exc:
            message = str(exc)
            network_markers = (
                "10061",
                "actively refused",
                "name or service not known",
                "temporary failure in name resolution",
                "nodename nor servname provided",
                "connection aborted",
                "connection refused",
            )
            if any(marker in message.lower() for marker in network_markers):
                self._disabled_reason = message
            raise

        # Token counting — read from the usage field when available,
        # fall back to a character-based heuristic so the field is never zero.
        usage = getattr(res, "usage", None)
        if usage is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        else:
            prompt_text = "".join(m.get("content", "") for m in messages)
            prompt_tokens = self._estimate_tokens(prompt_text)
            completion_tokens = max(1, max_tokens // 3)

        self._stats["llm_calls"] += 1
        self._stats["prompt_tokens"] += prompt_tokens
        self._stats["completion_tokens"] += completion_tokens
        self._stats["total_tokens"] += prompt_tokens + completion_tokens

        choices = getattr(res, "choices", None) or []
        if not choices:
            raise RuntimeError("OpenRouter response contained no choices.")
        content = getattr(getattr(choices[0], "message", None), "content", None)
        if not isinstance(content, str):
            raise RuntimeError("OpenRouter response content is not text.")
        return content.strip()

    # ------------------------------------------------------------------
    # SQL extraction helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_sql(text: str) -> str | None:
        """Pull a SELECT statement out of raw LLM output."""
        # JSON envelope: {"sql": "SELECT ..."}
        maybe_json = text.strip()
        if maybe_json.startswith("{") and maybe_json.endswith("}"):
            try:
                parsed = json.loads(maybe_json)
                sql = parsed.get("sql")
                if isinstance(sql, str) and sql.strip().lower().startswith("select"):
                    return sql.strip()
            except json.JSONDecodeError:
                pass

        # Markdown code block: ```sql ... ``` or ``` ... ```
        code_block = re.search(r"```(?:sql)?\s*(SELECT[\s\S]+?)```", text, re.IGNORECASE)
        if code_block:
            return code_block.group(1).strip()

        # Bare SELECT anywhere in the response
        lower = text.lower()
        idx = lower.find("select ")
        if idx >= 0:
            return text[idx:].strip()

        return None

    @staticmethod
    def _looks_unanswerable(text: str) -> bool:
        """Return True if the LLM indicated it cannot produce SQL."""
        lower = text.lower()
        return any(phrase in lower for phrase in _UNANSWERABLE_PHRASES)

    @staticmethod
    def _build_schema_prompt(context: dict[str, Any]) -> str:
        table_name = context.get("table_name", "gaming_mental_health")
        columns: list[dict[str, Any]] = context.get("schema_columns", [])

        if not columns:
            return f"Table: {table_name}\nColumns: [schema unavailable]"

        formatted_columns = "\n".join(
            f"  - {column['name']} ({column['type']})" for column in columns
        )
        return f"Table: {table_name}\nColumns:\n{formatted_columns}"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate_sql(self, question: str, context: dict) -> SQLGenerationOutput:
        schema_prompt = self._build_schema_prompt(context)
        system_prompt = (
            "You are a SQL expert. Generate a valid SQLite SELECT query for the "
            "given question using ONLY the table and columns listed below.\n\n"
            f"Schema:\n{schema_prompt}\n\n"
            "Rules:\n"
            "- Use only SELECT statements (no INSERT/UPDATE/DELETE/DROP).\n"
            "- Query exactly one table unless the schema explicitly lists more.\n"
            "- Reference only the columns listed above.\n"
            "- Use SQLite syntax.\n"
            "- Prefer explicit column lists or simple aggregates over SELECT *.\n"
            "- If the question asks for age groups or addiction ranges, create sensible CASE buckets.\n"
            "- Return ONLY the raw SQL query, no explanation, no markdown fences.\n"
            "- If the question cannot be answered from this table, reply exactly: "
            "CANNOT_ANSWER"
        )
        user_prompt = f"Question: {question}"

        start = time.perf_counter()
        error: str | None = None
        sql: str | None = None

        try:
            text = self._chat(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
                max_tokens=300,
            )

            if self._looks_unanswerable(text) or text.strip().upper() == "CANNOT_ANSWER":
                sql = None  # signal unanswerable
            else:
                sql = self._extract_sql(text)
                if sql is not None:
                    sql = sql.rstrip(";").strip()

        except Exception as exc:
            error = str(exc)

        timing_ms = (time.perf_counter() - start) * 1000
        llm_stats = self.pop_stats()
        llm_stats["model"] = self.model

        return SQLGenerationOutput(
            sql=sql,
            timing_ms=timing_ms,
            llm_stats=llm_stats,
            error=error,
        )

    def generate_answer(
        self,
        question: str,
        sql: str | None,
        rows: list[dict[str, Any]],
    ) -> AnswerGenerationOutput:
        # Guard: no SQL means we cannot answer
        if not sql:
            return AnswerGenerationOutput(
                answer=(
                    "I cannot answer this question with the available table and schema. "
                    "Please rephrase using known survey fields."
                ),
                timing_ms=0.0,
                llm_stats={
                    "llm_calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "model": self.model,
                },
                error=None,
            )

        if not rows:
            return AnswerGenerationOutput(
                answer="The query executed successfully but returned no rows.",
                timing_ms=0.0,
                llm_stats={
                    "llm_calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "model": self.model,
                },
                error=None,
            )

        system_prompt = (
            "You are a concise analytics assistant. "
            "Use ONLY the SQL results provided. Do not invent data. "
            "Answer in plain English, 1-3 sentences."
        )
        user_prompt = (
            f"Question:\n{question}\n\n"
            f"SQL:\n{sql}\n\n"
            f"Results (JSON, up to 30 rows):\n{json.dumps(rows[:30], ensure_ascii=True)}\n\n"
            "Write a concise answer."
        )

        start = time.perf_counter()
        error: str | None = None
        answer = ""

        try:
            answer = self._chat(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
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
        out = dict(self._stats)
        self._stats = {
            "llm_calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        return out


def build_default_llm_client() -> OpenRouterLLMClient:
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is required.")
    return OpenRouterLLMClient(api_key=api_key)

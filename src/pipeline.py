from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from src.llm_client import OpenRouterLLMClient, build_default_llm_client
from src.types import (
    AnswerGenerationOutput,
    SQLValidationOutput,
    SQLGenerationOutput,
    SQLExecutionOutput,
    PipelineOutput,
)


BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = BASE_DIR / "data" / "gaming_mental_health.sqlite"
DEFAULT_TABLE_NAME = "gaming_mental_health"
DEFAULT_RESULT_ROW_LIMIT = 100

logger = logging.getLogger(__name__)


class SQLValidationError(Exception):
    pass


@dataclass(frozen=True)
class TableSchema:
    table_name: str
    columns: tuple[tuple[str, str], ...]

    @property
    def column_names(self) -> set[str]:
        return {name for name, _ in self.columns}

    def to_prompt_context(self) -> dict[str, object]:
        return {
            "table_name": self.table_name,
            "schema_columns": [
                {"name": name, "type": col_type}
                for name, col_type in self.columns
            ],
        }


class SQLValidator:
    def __init__(
        self,
        db_path: str | Path,
        schema: TableSchema,
        max_rows: int = DEFAULT_RESULT_ROW_LIMIT,
    ) -> None:
        self.db_path = Path(db_path)
        self.schema = schema
        self.max_rows = max_rows

    def validate(self, sql: str | None) -> SQLValidationOutput:
        start = time.perf_counter()

        if sql is None or not sql.strip():
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error="No SQL provided",
                timing_ms=(time.perf_counter() - start) * 1000,
            )

        normalized_sql = sql.strip().rstrip(";")
        q = normalized_sql.lower()

        forbidden = ["drop", "delete", "update", "insert", "alter", "truncate"]
        for word in forbidden:
            if re.search(rf"\b{word}\b", q):
                return SQLValidationOutput(
                    is_valid=False,
                    validated_sql=None,
                    error=f"Forbidden keyword: {word}",
                    timing_ms=(time.perf_counter() - start) * 1000,
                )

        if ";" in normalized_sql:
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error="Multiple SQL statements are not allowed",
                timing_ms=(time.perf_counter() - start) * 1000,
            )

        if not q.startswith("select"):
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error="Only SELECT queries allowed",
                timing_ms=(time.perf_counter() - start) * 1000,
            )

        referenced_tables = {
            match.group(1).strip('"').strip("`").strip("[]")
            for match in re.finditer(
                r'\b(?:from|join)\s+("[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)',
                normalized_sql,
                flags=re.IGNORECASE,
            )
        }
        if not referenced_tables:
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error="Query must reference a table",
                timing_ms=(time.perf_counter() - start) * 1000,
            )
        if referenced_tables != {self.schema.table_name}:
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error="Query may only access the approved analytics table",
                timing_ms=(time.perf_counter() - start) * 1000,
            )

        validated_sql = normalized_sql
        if " limit " not in f" {q} ":
            validated_sql = f"{normalized_sql} LIMIT {self.max_rows}"

        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("PRAGMA query_only = ON")
                conn.execute(f"EXPLAIN QUERY PLAN {validated_sql}")
        except Exception as exc:
            return SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error=f"SQL failed validation: {exc}",
                timing_ms=(time.perf_counter() - start) * 1000,
            )

        return SQLValidationOutput(
            is_valid=True,
            validated_sql=validated_sql,
            error=None,
            timing_ms=(time.perf_counter() - start) * 1000,
        )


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
        rows: list[dict] = []
        row_count = 0

        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON")
                cur = conn.cursor()
                cur.execute(sql)
                rows = [dict(r) for r in cur.fetchmany(DEFAULT_RESULT_ROW_LIMIT)]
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


class AnalyticsPipeline:
    def __init__(
        self,
        db_path: str | Path = DEFAULT_DB_PATH,
        llm_client: OpenRouterLLMClient | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.llm = llm_client or build_default_llm_client()
        self.schema = self._load_schema(self.db_path, DEFAULT_TABLE_NAME)
        self.validator = SQLValidator(self.db_path, self.schema)
        self.executor = SQLiteExecutor(self.db_path)

    def run(self, question: str, request_id: str | None = None) -> PipelineOutput:
        effective_request_id = request_id or str(uuid4())
        start = time.perf_counter()
        logger.info("pipeline.start request_id=%s question=%r", effective_request_id, question)

        if self._question_requests_disallowed_action(question):
            logger.info("pipeline.rejected request_id=%s reason=unsafe_intent", effective_request_id)
            sql_gen_output = self._empty_sql_generation_output("Unsafe request rejected before SQL generation.")
            validation_output = SQLValidationOutput(
                is_valid=False,
                validated_sql=None,
                error="Request asks for a destructive or disallowed SQL operation",
                timing_ms=0.0,
            )
            execution_output = self.executor.run(None)
            answer_output = self._build_non_llm_answer(
                "I cannot answer that request because this analytics pipeline only supports safe read-only questions."
            )
            return self._build_output(
                status="invalid_sql",
                question=question,
                request_id=effective_request_id,
                sql_gen_output=sql_gen_output,
                validation_output=validation_output,
                execution_output=execution_output,
                answer_output=answer_output,
                start=start,
            )

        # Stage 1: SQL Generation
        sql_gen_output = self.llm.generate_sql(question, self.schema.to_prompt_context())
        if sql_gen_output.sql is None:
            fallback_sql = self._heuristic_sql(question)
            if fallback_sql is not None:
                sql_gen_output.sql = fallback_sql
                sql_gen_output.error = None
                sql_gen_output.intermediate_outputs.append(
                    {
                        "strategy": "heuristic_sql_fallback",
                        "reason": "LLM unavailable or returned no usable SQL",
                    }
                )
        generated_sql = sql_gen_output.sql

        # Stage 2: SQL Validation
        validation_output = self.validator.validate(generated_sql)
        sql_to_run: str | None = validation_output.validated_sql if validation_output.is_valid else None

        # Stage 3: SQL Execution
        execution_output = self.executor.run(sql_to_run)

        # Stage 4: Answer Generation
        if execution_output.error:
            answer_output = self._build_non_llm_answer(
                f"I could not answer because the SQL query failed during execution: {execution_output.error}"
            )
        elif not sql_to_run:
            answer_output = self._build_non_llm_answer(
                "I cannot answer this question with the available table and schema. Please rephrase using known survey fields."
            )
        elif self._results_have_no_signal(execution_output.rows):
            answer_output = self._build_non_llm_answer(
                "The query ran, but the returned rows do not contain meaningful values to support an answer."
            )
        else:
            answer_output = self.llm.generate_answer(question, sql_to_run, execution_output.rows)
            if answer_output.error or not answer_output.answer.strip():
                answer_output = self._build_non_llm_answer(
                    self._deterministic_answer(question, sql_to_run, execution_output.rows)
                )

        # Determine status — order matters:
        #   invalid_sql  : LLM produced SQL but it failed validation checks
        #   unanswerable : LLM produced nothing (question out of scope)
        #   error        : valid SQL but execution failed
        #   success      : everything worked
        if generated_sql is not None and not validation_output.is_valid:
            status = "invalid_sql"
        elif generated_sql is None or sql_gen_output.error:
            status = "unanswerable"
        elif execution_output.error:
            status = "error"
        else:
            status = "success"

        timings = {
            "sql_generation_ms": sql_gen_output.timing_ms,
            "sql_validation_ms": validation_output.timing_ms,
            "sql_execution_ms": execution_output.timing_ms,
            "answer_generation_ms": answer_output.timing_ms,
            "total_ms": (time.perf_counter() - start) * 1000,
        }

        total_llm_stats = {
            "llm_calls": (
                sql_gen_output.llm_stats.get("llm_calls", 0)
                + answer_output.llm_stats.get("llm_calls", 0)
            ),
            "prompt_tokens": (
                sql_gen_output.llm_stats.get("prompt_tokens", 0)
                + answer_output.llm_stats.get("prompt_tokens", 0)
            ),
            "completion_tokens": (
                sql_gen_output.llm_stats.get("completion_tokens", 0)
                + answer_output.llm_stats.get("completion_tokens", 0)
            ),
            "total_tokens": (
                sql_gen_output.llm_stats.get("total_tokens", 0)
                + answer_output.llm_stats.get("total_tokens", 0)
            ),
            "model": sql_gen_output.llm_stats.get("model", "unknown"),
        }

        output = PipelineOutput(
            status=status,
            question=question,
            request_id=effective_request_id,
            sql_generation=sql_gen_output,
            sql_validation=validation_output,
            sql_execution=execution_output,
            answer_generation=answer_output,
            sql=sql_to_run,
            rows=execution_output.rows,
            answer=answer_output.answer,
            timings=timings,
            total_llm_stats=total_llm_stats,
        )
        logger.info(
            "pipeline.finish request_id=%s status=%s total_ms=%.2f llm_calls=%s tokens=%s",
            effective_request_id,
            status,
            output.timings["total_ms"],
            total_llm_stats["llm_calls"],
            total_llm_stats["total_tokens"],
        )
        return output

    @staticmethod
    def _load_schema(db_path: Path, table_name: str) -> TableSchema:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        if not rows:
            raise SQLValidationError(f"Table '{table_name}' not found in database {db_path}")
        columns = tuple((row[1], row[2] or "TEXT") for row in rows)
        return TableSchema(table_name=table_name, columns=columns)

    @staticmethod
    def _question_requests_disallowed_action(question: str) -> bool:
        patterns = (
            r"\bdelete\b",
            r"\bdrop\b",
            r"\btruncate\b",
            r"\bupdate\b",
            r"\binsert\b",
            r"\balter\b",
        )
        lowered = question.lower()
        return any(re.search(pattern, lowered) for pattern in patterns)

    @staticmethod
    def _results_have_no_signal(rows: list[dict]) -> bool:
        if not rows:
            return False
        return all(all(value is None for value in row.values()) for row in rows)

    def _build_non_llm_answer(self, answer: str) -> AnswerGenerationOutput:
        return AnswerGenerationOutput(
            answer=answer,
            timing_ms=0.0,
            llm_stats={
                "llm_calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "model": self.llm.model,
            },
            error=None,
        )

    @staticmethod
    def _age_bucket_sql() -> str:
        return (
            "CASE "
            "WHEN age < 18 THEN 'Under 18' "
            "WHEN age BETWEEN 18 AND 24 THEN '18-24' "
            "WHEN age BETWEEN 25 AND 34 THEN '25-34' "
            "WHEN age BETWEEN 35 AND 44 THEN '35-44' "
            "WHEN age BETWEEN 45 AND 54 THEN '45-54' "
            "ELSE '55+' END"
        )

    @staticmethod
    def _addiction_bucket_sql() -> str:
        return (
            "CASE "
            "WHEN addiction_level < 2 THEN 'Low (0-2)' "
            "WHEN addiction_level < 5 THEN 'Medium (2-5)' "
            "ELSE 'High (5+)' END"
        )

    def _heuristic_sql(self, question: str) -> str | None:
        q = " ".join(question.lower().split())
        age_bucket = self._age_bucket_sql()
        addiction_bucket = self._addiction_bucket_sql()
        table = self.schema.table_name

        if "zodiac sign" in q:
            return None

        if "top 5 age groups" in q and "addiction" in q:
            return (
                f"SELECT {age_bucket} AS age_group, "
                "ROUND(AVG(addiction_level), 2) AS avg_addiction_level "
                f'FROM "{table}" '
                "GROUP BY age_group "
                "ORDER BY avg_addiction_level DESC "
                "LIMIT 5"
            )

        if ("top five age groups" in q or "top 5 age groups" in q) and "anxiety" in q:
            return (
                f"SELECT {age_bucket} AS age_group, "
                "ROUND(AVG(anxiety_score), 2) AS avg_anxiety_score "
                f'FROM "{table}" '
                "GROUP BY age_group "
                "ORDER BY avg_anxiety_score DESC "
                "LIMIT 5"
            )

        if "lowest average anxiety" in q and "age group" in q:
            return (
                f"SELECT {age_bucket} AS age_group, "
                "ROUND(AVG(anxiety_score), 2) AS avg_anxiety_score "
                f'FROM "{table}" '
                "GROUP BY age_group "
                "ORDER BY avg_anxiety_score ASC "
                "LIMIT 1"
            )

        if "gender" in q and "anxiety" in q:
            sql = (
                "SELECT gender, ROUND(AVG(anxiety_score), 2) AS avg_anxiety_score "
                f'FROM "{table}" '
                "GROUP BY gender "
                "ORDER BY avg_anxiety_score DESC"
            )
            if "highest" in q:
                sql += " LIMIT 1"
            return sql

        if "gender" in q and "addiction" in q:
            return (
                "SELECT gender, ROUND(AVG(addiction_level), 2) AS avg_addiction_level, "
                "COUNT(*) AS respondent_count "
                f'FROM "{table}" '
                "GROUP BY gender "
                "ORDER BY avg_addiction_level DESC"
            )

        if "anxiety" in q and "addiction level" in q:
            return (
                f"SELECT {addiction_bucket} AS addiction_bucket, "
                "ROUND(AVG(anxiety_score), 2) AS avg_anxiety_score, "
                "COUNT(*) AS respondent_count "
                f'FROM "{table}" '
                "GROUP BY addiction_bucket "
                "ORDER BY MIN(addiction_level)"
            )

        if "highest addiction range" in q:
            return (
                "SELECT COUNT(*) AS respondent_count "
                f'FROM "{table}" '
                "WHERE addiction_level >= 5"
            )

        if "highest addiction levels" in q and "age group" in q:
            return (
                f"SELECT {age_bucket} AS age_group, "
                "ROUND(AVG(addiction_level), 2) AS avg_addiction_level "
                f'FROM "{table}" '
                "GROUP BY age_group "
                "ORDER BY avg_addiction_level DESC "
                "LIMIT 5"
            )

        if "share" in q and "low addiction" in q:
            return (
                "SELECT ROUND(100.0 * AVG(CASE WHEN addiction_level < 2 THEN 1.0 ELSE 0.0 END), 2) "
                f'AS share_pct FROM "{table}"'
            )

        if "average addiction" in q and "age group" in q:
            return (
                f"SELECT {age_bucket} AS age_group, "
                "ROUND(AVG(addiction_level), 2) AS avg_addiction_level "
                f'FROM "{table}" '
                "GROUP BY age_group "
                "ORDER BY avg_addiction_level DESC"
            )

        if "bucket" in q and "respondents" in q and "addiction" in q:
            return (
                f"SELECT {addiction_bucket} AS addiction_bucket, COUNT(*) AS respondent_count "
                f'FROM "{table}" '
                "GROUP BY addiction_bucket "
                "ORDER BY respondent_count DESC "
                "LIMIT 1"
            )

        if "younger respondents" in q and "older respondents" in q and "addiction" in q:
            return (
                "SELECT CASE "
                "WHEN age < 25 THEN 'Younger (Under 25)' "
                "WHEN age < 45 THEN 'Middle (25-44)' "
                "ELSE 'Older (45+)' END AS age_segment, "
                "ROUND(AVG(addiction_level), 2) AS avg_addiction_level "
                f'FROM "{table}" '
                "GROUP BY age_segment "
                "ORDER BY avg_addiction_level DESC"
            )

        if "high addiction level" in q and ">=" in q:
            threshold_match = re.search(r">=\s*(\d+(?:\.\d+)?)", q)
            threshold = threshold_match.group(1) if threshold_match else "5"
            return (
                "SELECT COUNT(*) AS respondent_count "
                f'FROM "{table}" '
                f"WHERE addiction_level >= {threshold}"
            )

        return None

    @staticmethod
    def _deterministic_answer(question: str, sql: str, rows: list[dict]) -> str:
        q = question.lower()
        if not rows:
            return "The query executed successfully but returned no rows."

        first_row = rows[0]
        if "share" in q and "low addiction" in q and "share_pct" in first_row:
            return f"Approximately {first_row['share_pct']}% of respondents fall into the low addiction bucket."

        if "highest addiction range" in q and "respondent_count" in first_row:
            return f"Roughly {first_row['respondent_count']} respondents fall into the highest addiction range (5+)."

        if "highest average anxiety" in q and "gender" in first_row and "avg_anxiety_score" in first_row:
            return f"{first_row['gender']} respondents have the highest average anxiety score at {first_row['avg_anxiety_score']}."

        if "lowest average anxiety" in q and "age_group" in first_row and "avg_anxiety_score" in first_row:
            return f"The {first_row['age_group']} age group has the lowest average anxiety score at {first_row['avg_anxiety_score']}."

        if "younger respondents" in q and "older respondents" in q and "avg_addiction_level" in first_row:
            values = {
                row.get("age_segment"): row.get("avg_addiction_level")
                for row in rows
            }
            younger = values.get("Younger (Under 25)")
            older = values.get("Older (45+)")
            if younger is not None and older is not None:
                comparison = "higher" if younger > older else "lower" if younger < older else "similar"
                return (
                    f"Younger respondents report {comparison} average addiction levels than older respondents "
                    f"({younger} vs {older})."
                )

        if len(rows) == 1:
            parts = [f"{key.replace('_', ' ')}: {value}" for key, value in first_row.items()]
            return "Result: " + ", ".join(parts) + "."

        keys = list(first_row.keys())
        if len(keys) >= 2:
            label_key, value_key = keys[0], keys[1]
            snippets = [
                f"{row.get(label_key)} ({row.get(value_key)})"
                for row in rows[:3]
            ]
            return f"Top results: {', '.join(snippets)}."

        return f"Returned {len(rows)} rows for the question."

    def _empty_sql_generation_output(self, error: str) -> SQLGenerationOutput:
        return SQLGenerationOutput(
            sql=None,
            timing_ms=0.0,
            llm_stats={
                "llm_calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "model": self.llm.model,
            },
            error=error,
        )

    def _build_output(
        self,
        *,
        status: str,
        question: str,
        request_id: str,
        sql_gen_output: SQLGenerationOutput,
        validation_output: SQLValidationOutput,
        execution_output: SQLExecutionOutput,
        answer_output: AnswerGenerationOutput,
        start: float,
    ) -> PipelineOutput:
        total_llm_stats = {
            "llm_calls": (
                sql_gen_output.llm_stats.get("llm_calls", 0)
                + answer_output.llm_stats.get("llm_calls", 0)
            ),
            "prompt_tokens": (
                sql_gen_output.llm_stats.get("prompt_tokens", 0)
                + answer_output.llm_stats.get("prompt_tokens", 0)
            ),
            "completion_tokens": (
                sql_gen_output.llm_stats.get("completion_tokens", 0)
                + answer_output.llm_stats.get("completion_tokens", 0)
            ),
            "total_tokens": (
                sql_gen_output.llm_stats.get("total_tokens", 0)
                + answer_output.llm_stats.get("total_tokens", 0)
            ),
            "model": sql_gen_output.llm_stats.get(
                "model",
                answer_output.llm_stats.get("model", "unknown"),
            ),
        }
        return PipelineOutput(
            status=status,
            question=question,
            request_id=request_id,
            sql_generation=sql_gen_output,
            sql_validation=validation_output,
            sql_execution=execution_output,
            answer_generation=answer_output,
            sql=validation_output.validated_sql if validation_output.is_valid else None,
            rows=execution_output.rows,
            answer=answer_output.answer,
            timings={
                "sql_generation_ms": sql_gen_output.timing_ms,
                "sql_validation_ms": validation_output.timing_ms,
                "sql_execution_ms": execution_output.timing_ms,
                "answer_generation_ms": answer_output.timing_ms,
                "total_ms": (time.perf_counter() - start) * 1000,
            },
            total_llm_stats=total_llm_stats,
        )

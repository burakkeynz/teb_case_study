"""Model SQL'ini denetler, çalıştırır ve sonucu denetler. Başka çalıştırma yolu yoktur."""

from pathlib import Path

from kuzey.config import QueryLimits
from kuzey.database.executor import execute_query
from kuzey.guardrails.privacy import check_rows, check_text
from kuzey.guardrails.sql_validator import validate_sql
from kuzey.models import QueryResult


def run_query(db: Path, sql: str, limits: QueryLimits) -> QueryResult:
    """Güvenli sonucu döndürür, aksi halde nedenini taşıyan QueryError verir."""
    check_text(sql)
    validate_sql(sql, limits.max_sql_bytes)
    result = execute_query(db, sql, limits)
    check_rows(result.rows)
    return result

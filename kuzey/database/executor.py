"""Denetlenmiş SQL'i yetki ve kaynak sınırları içinde çalıştırır."""

import re
import sqlite3
import time
from pathlib import Path

from kuzey.config import QueryLimits
from kuzey.database.authorizer import Authorizer
from kuzey.database.catalog import find_missing, list_tables
from kuzey.database.connection import open_database
from kuzey.errors import ErrorCode, QueryError
from kuzey.models import Cell, QueryResult, is_json_cell

_STEPS_BETWEEN_CHECKS = 1000
_NUMBER_BYTES = 8

_MISSING_NAME = re.compile(r"(?:no such (?:column|table|function)|ambiguous column name): (.+)")

_CODES = {
    sqlite3.SQLITE_ERROR: ErrorCode.SYNTAX,
    sqlite3.SQLITE_AUTH: ErrorCode.AUTHORIZATION,
    sqlite3.SQLITE_INTERRUPT: ErrorCode.TIMEOUT,
    sqlite3.SQLITE_TOOBIG: ErrorCode.LIMIT,
    sqlite3.SQLITE_NOMEM: ErrorCode.LIMIT,
    sqlite3.SQLITE_FULL: ErrorCode.LIMIT,
}


class Deadline:
    """Süre dolunca SQLite'a sorguyu kesmesini söyler."""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds

    def __call__(self) -> bool:
        return time.monotonic() >= self._end


def execute_query(db: Path, sql: str, limits: QueryLimits) -> QueryResult:
    """Sorguyu kendi bağlantısında çalıştırır. SQL'in önceden denetlendiğini varsaymaz."""
    deadline = Deadline(limits.timeout_seconds)
    authorizer = None
    try:
        with open_database(db, limits) as (connection, schema):
            # Şema denetimi ve sorgu veritabanının aynı sürümünü görmeli.
            connection.execute("BEGIN")
            if find_missing(connection, schema) is not None:
                raise QueryError(ErrorCode.DATABASE)  # SQL'i yeniden yazmak çözmez
            authorizer = Authorizer(list_tables(connection, schema))
            # Bu satırdan sonra bağlantı ayarları SQL ile değiştirilemez.
            connection.set_authorizer(authorizer)
            connection.set_progress_handler(deadline, _STEPS_BETWEEN_CHECKS)
            cursor = connection.execute(sql)
            return _read_result(cursor, limits, deadline)
    except (sqlite3.Error, MemoryError) as exc:
        denial = authorizer.denial if authorizer else None
        # SQLite'ın mesajı veri veya SQL parçası içerebileceği için zincire eklenmez.
        raise _translate(exc, denial) from None


def _read_result(cursor: sqlite3.Cursor, limits: QueryLimits, deadline: Deadline) -> QueryResult:
    if cursor.description is None:
        raise QueryError(ErrorCode.SYNTAX)  # Boş metin veya yalnız yorum
    columns = [column[0] for column in cursor.description]
    rows: list[tuple[Cell, ...]] = []
    result_bytes = 0
    truncated = False
    for row in cursor:
        if deadline():
            raise QueryError(ErrorCode.TIMEOUT)
        if not all(is_json_cell(cell) for cell in row):
            raise QueryError(ErrorCode.DATABASE)
        result_bytes += sum(_cell_bytes(cell) for cell in row)
        if len(rows) == limits.max_rows or result_bytes > limits.max_result_bytes:
            truncated = True
            break
        rows.append(row)
    # Kısa veya boş sonuçta yukarıdaki denetimlerin hiçbiri çalışmamış olabilir.
    if deadline():
        raise QueryError(ErrorCode.TIMEOUT)
    if truncated and not rows:
        # Tek satır bile sığmadı ve boş liste kayıt yok sanılırdı.
        raise QueryError(ErrorCode.LIMIT)
    return QueryResult(columns, rows, truncated)


def _cell_bytes(cell: Cell) -> int:
    return len(cell.encode("utf-8")) if isinstance(cell, str) else _NUMBER_BYTES


def _translate(exc: sqlite3.Error | MemoryError, denial: ErrorCode | None) -> QueryError:
    if denial is not None:
        return QueryError(denial)
    if isinstance(exc, MemoryError):
        return QueryError(ErrorCode.LIMIT)
    if isinstance(exc, sqlite3.ProgrammingError):
        return QueryError(ErrorCode.POLICY)  # Birden çok ifade veya bağlanmamış parametre
    missing = _MISSING_NAME.search(str(exc))
    if missing:
        return QueryError(ErrorCode.SCHEMA, missing[1])
    # Genişletilmiş kodların son baytı ana hata kodudur.
    primary_code = getattr(exc, "sqlite_errorcode", sqlite3.SQLITE_INTERNAL) & 0xFF
    return QueryError(_CODES.get(primary_code, ErrorCode.DATABASE))

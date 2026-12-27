"""SQLite'ın sorguyu hazırlarken sorduğu izinlere cevap verir."""

import sqlite3
from collections.abc import Iterable

from kuzey.errors import ErrorCode
from kuzey.guardrails.policy import can_call, can_read, is_readable_table


class Authorizer:
    """Açıkça izin verilmeyen her işlemi reddeder ve ilk reddin türünü saklar."""

    def __init__(self, database_tables: Iterable[str]) -> None:
        self._blocked_tables = {
            table.lower() for table in database_tables if not is_readable_table(table)
        }
        self.denial: ErrorCode | None = None

    def __call__(
        self,
        action: int,
        first: str | None,
        second: str | None,
        database: str | None,
        source: str | None,
    ) -> int:
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            allowed = self._can_read(first or "", second or "", database, source)
            return self._answer(allowed, ErrorCode.AUTHORIZATION)
        if action == sqlite3.SQLITE_FUNCTION:
            return self._answer(can_call(second or ""), ErrorCode.AUTHORIZATION)
        return self._answer(False, ErrorCode.POLICY)

    def _can_read(self, table: str, column: str, database: str | None, source: str | None) -> bool:
        if not column:
            # COUNT(*) ve CTE başvuruları boş kolon adıyla gelir ve hiçbir değer okumaz.
            name = table.lower()
            return name not in self._blocked_tables and not name.startswith("sqlite_")
        # Asıl tablo yalnız kendi adını taşıyan view üzerinden okunabilir. SQLite view adını
        # sorguda yazıldığı gibi bildirir.
        through_view = database == "temp" or (source or "").lower() == table.lower()
        return through_view and can_read(table, column)

    def _answer(self, allowed: bool, code: ErrorCode) -> int:
        if allowed:
            return sqlite3.SQLITE_OK
        self.denial = self.denial or code
        return sqlite3.SQLITE_DENY

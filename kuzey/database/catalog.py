"""Verilen dosyanın beklenen şemada bir SQLite veritabanı olduğunu denetler."""

import sqlite3
from pathlib import Path

from kuzey.config import QueryLimits
from kuzey.database.connection import open_database
from kuzey.errors import InputError
from kuzey.guardrails.policy import READABLE_COLUMNS


def check_database(db: Path, limits: QueryLimits) -> None:
    """Dosya açılamıyorsa veya gereken tablo ve kolonlar yoksa InputError verir."""
    try:
        with open_database(db, limits) as (connection, schema):
            missing = find_missing(connection, schema)
    except sqlite3.Error as exc:
        reason = exc.sqlite_errorname if hasattr(exc, "sqlite_errorname") else "bilinmiyor"
        raise InputError(f"Veritabanı açılamadı veya geçerli değil ({reason}).") from None
    if missing is not None:
        raise InputError(f"Veritabanında beklenen tablo veya kolon yok: {missing}")


def find_missing(connection: sqlite3.Connection, schema: str) -> str | None:
    """Beklenen ama dosyada bulunmayan ilk tablo veya kolonun adı.

    Fazladan tablo ve kolonlar izin listesinde olmadığı için okunamaz ve sorun çıkarmaz.
    """
    for table, columns in READABLE_COLUMNS.items():
        # View izinli bir kolon adı altında kısıtlı veriyi gösterebileceği için kabul edilmez.
        kind = connection.execute(
            "SELECT type FROM pragma_table_list WHERE schema = ? AND name = ?", (schema, table)
        ).fetchone()
        if kind != ("table",):
            return table
        rows = connection.execute("SELECT name FROM pragma_table_info(?, ?)", (table, schema))
        existing = {name.lower() for (name,) in rows}
        for column in columns:
            if column not in existing:
                return f"{table}.{column}"
    return None


def list_tables(connection: sqlite3.Connection, schema: str) -> list[str]:
    """Dosyadaki bütün tablo ve view adları."""
    rows = connection.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type IN ('table', 'view')"
    )
    return [name for (name,) in rows]

"""Salt okunur bağlantının güvenilir kurulumu ve kapanışı."""

import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from kuzey.config import QueryLimits
from kuzey.database.functions import tr_key
from kuzey.guardrails.policy import READABLE_COLUMNS


@contextmanager
def open_database(db: Path, limits: QueryLimits) -> Iterator[tuple[sqlite3.Connection, str]]:
    """Dosyayı salt okunur açar, bağlantıyı ve dosyanın şema adını verir, çıkışta kapatır.

    Şema adı her bağlantıda rastgele seçilir. SQLite USING ve NATURAL JOIN ile okunan
    kolonu authorizer'a bildirmediği için ad bilinseydi main.customers yazan bir sorgu
    kısıtlı kolona bu yoldan ulaşabilirdi.

    Buradaki komutlar güvenilir uygulama kodudur. Model SQL'i ancak authorizer
    bağlandıktan sonra çalıştırılmalıdır.
    """
    connection = sqlite3.connect(
        ":memory:",
        uri=True,
        timeout=limits.lock_timeout_seconds,
        isolation_level=None,
    )
    schema = f"db_{secrets.token_hex(16)}"
    with closing(connection):
        _harden(connection)
        connection.execute(f"ATTACH DATABASE ? AS {schema}", (f"{db.resolve().as_uri()}?mode=ro",))
        _apply_limits(connection, limits)
        _create_views(connection, schema)
        connection.create_function("tr_key", 1, tr_key, deterministic=True)
        connection.execute("PRAGMA query_only = ON")
        yield connection, schema


def _harden(connection: sqlite3.Connection) -> None:
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
    # Kapalıyken "Ankara" gibi çift tırnaklı bir değer sessizce metin sayılmaz, hata verir.
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
    # Bellekte sıralama tek adımda yapılır ve süre sınırı onu kesemez.
    connection.execute("PRAGMA temp_store = FILE")


def _apply_limits(connection: sqlite3.Connection, limits: QueryLimits) -> None:
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, limits.max_value_bytes)
    connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, limits.max_sql_bytes)
    connection.setlimit(sqlite3.SQLITE_LIMIT_LIKE_PATTERN_LENGTH, limits.max_like_pattern_bytes)
    connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)


def _create_views(connection: sqlite3.Connection, schema: str) -> None:
    """Tablo adlarını yalnız izinli kolonları içeren geçici view'lara bağlar."""
    for table, columns in READABLE_COLUMNS.items():
        connection.execute(
            f"CREATE TEMP VIEW {table} AS SELECT {', '.join(columns)} FROM {schema}.{table}"
        )

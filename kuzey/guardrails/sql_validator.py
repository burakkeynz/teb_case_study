"""Model SQL'ini veritabanına dokunmadan denetler.

Sözdizimi (parse_query) ve yetki (check_access) ayrı adımlardır. Yetkisi kesin
belirlenemeyen sorgu reddedilir.
"""

import logging
import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects.sqlite import SQLite
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.parsers.sqlite import SQLiteParser

from kuzey.errors import ErrorCode, QueryError
from kuzey.guardrails.policy import (
    READABLE_COLUMNS,
    RESTRICTED_COLUMNS,
    can_call,
    can_read,
    is_readable_table,
)

# SQLGlot tanımadığı SQL'i olduğu gibi loga yazar. SQL metni kişisel veri taşıyabilir.
logging.getLogger("sqlglot").setLevel(logging.CRITICAL)

# Denetimin süresi sorgunun karmaşıklığıyla büyür ve SQLite'ın süre sınırı burada işlemez.
# "a1+a1 AS a2, a2+a2 AS a3" gibi kısa bir takma ad zinciri bile üstel açılır.
_MAX_AST_NODES = 5000
# SQLite'ın tek bir birleştirmede kabul ettiği tablo sayısı.
_MAX_TABLES = 64

# SQLGlot bunları işlev sayar, SQL'de ise sözdizimidir.
_SYNTAX_NODES = (exp.And, exp.Or, exp.Case, exp.Cast, exp.Exists)


class _LiteralSQLite(SQLite):
    """İşlev adlarını çevirmeden bırakan SQLite lehçesi.

    SQLGlot normalde strftime'ı TimeToStr gibi genel bir türe çevirir. İzin listesinin
    authorizer ile aynı adları görmesi için yazıldığı gibi kalmaları gerekir.
    """

    class Parser(SQLiteParser):
        FUNCTIONS = {}


def validate_sql(sql: str, max_bytes: int) -> None:
    """Sorgu izinli, tek ve salt okunur değilse QueryError verir."""
    if len(sql.encode("utf-8", errors="replace")) > max_bytes:
        raise QueryError(ErrorCode.LIMIT)
    try:
        query = parse_query(sql)
        check_access(query)
    except RecursionError:
        raise QueryError(ErrorCode.LIMIT) from None


def parse_query(sql: str) -> exp.Query:
    """Metni tek bir okuma sorgusuna ayrıştırır."""
    try:
        parsed = sqlglot.parse(sql, read=_LiteralSQLite)
    except SqlglotError:
        # Kütüphanenin mesajı SQL parçası içerdiği için zincire eklenmez.
        raise QueryError(ErrorCode.SYNTAX) from None
    statements = [node for node in parsed if node and not isinstance(node, exp.Semicolon)]
    if not statements:
        raise QueryError(ErrorCode.SYNTAX)
    if len(statements) > 1:
        raise QueryError(ErrorCode.POLICY)

    query = statements[0]
    _check_complexity(query)
    if isinstance(query, (exp.Alias, exp.Condition, exp.Subquery)):
        # "SELEC x" hatasız ayrıştırılır ama bir ifade parçasıdır, sorgu değildir.
        raise QueryError(ErrorCode.SYNTAX)
    if not isinstance(query, (exp.Select, exp.SetOperation)):
        raise QueryError(ErrorCode.POLICY)
    if query.find(exp.DDL, exp.DML, exp.Command, exp.Into):
        raise QueryError(ErrorCode.POLICY)
    if query.find(exp.Placeholder, exp.Parameter):
        raise QueryError(ErrorCode.SYNTAX)
    return query


def _check_complexity(statement: exp.Expr) -> None:
    node_count = 0
    table_count = 0
    for node in statement.walk():
        node_count += 1
        table_count += isinstance(node, exp.Table)
    if node_count > _MAX_AST_NODES or table_count > _MAX_TABLES:
        raise QueryError(ErrorCode.LIMIT)


def check_access(query: exp.Query) -> None:
    """Bütün işlev, tablo ve kolonları izin listesine göre denetler."""
    _check_functions(query)
    _check_tables(query)
    _check_columns(query)


def _check_functions(query: exp.Query) -> None:
    for node in query.find_all(exp.Func):
        if isinstance(node, _SYNTAX_NODES):
            continue
        if isinstance(node, exp.If) and isinstance(node.parent, exp.Case):
            continue  # CASE içindeki WHEN dalı
        name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
        if not can_call(name):
            raise QueryError(ErrorCode.AUTHORIZATION, name)


def _check_tables(query: exp.Query) -> None:
    checked = set()
    for scope in traverse_scope(query):
        for table in scope.tables:
            checked.add(id(table))
            # CTE'ye başvuran ad fiziksel tablo değildir ve CTE'nin gövdesi ayrıca denetlenir.
            if not isinstance(scope.sources.get(table.alias_or_name), Scope):
                _check_table(table)
    if any(id(table) not in checked for table in query.find_all(exp.Table)):
        raise QueryError(ErrorCode.AUTHORIZATION)


def _check_table(table: exp.Table) -> None:
    if not isinstance(table.this, exp.Identifier):
        raise QueryError(ErrorCode.AUTHORIZATION)  # json_each(...) gibi tablo işlevi
    if table.db or table.catalog:
        # Şema adı, kolonları kısıtlayan view'ı atlayıp asıl tabloya gitmenin yoludur.
        raise QueryError(ErrorCode.AUTHORIZATION, f"{table.db}.{table.name}")
    if not is_readable_table(table.name):
        raise QueryError(ErrorCode.SCHEMA, table.name)


def _check_columns(query: exp.Query) -> None:
    resolved = resolve_columns(query)
    checked = set()
    for scope in traverse_scope(resolved):
        for column in scope.columns:
            source = scope.sources.get(column.table)
            if source is None:
                continue  # Dış sorgunun kolonu olabilir, aşağıda yeniden bakılır.
            checked.add(id(column))
            if isinstance(source, exp.Table) and not can_read(source.name, column.name):
                raise QueryError(ErrorCode.AUTHORIZATION, f"{source.name}.{column.name}")
    for column in resolved.find_all(exp.Column):
        # Tablosuz kalan ad, ORDER BY içinde denetlenmiş bir SELECT takma adıdır.
        if column.table and id(column) not in checked:
            raise QueryError(ErrorCode.AUTHORIZATION, column.name)


def resolve_columns(query: exp.Query) -> exp.Expr:
    """Her kolonu tablosuna bağlar ve "*", USING ile NATURAL JOIN'i açık kolonlara çevirir."""
    try:
        return qualify(
            query.copy(),
            schema=_known_schema(),
            dialect=_LiteralSQLite,
            quote_identifiers=False,
            identify=False,
            max_nodes=_MAX_AST_NODES,
        )
    except OptimizeError as exc:
        unresolved = re.search(r"Column '(\w+)'", str(exc))
        raise QueryError(ErrorCode.SCHEMA, unresolved and unresolved[1]) from None
    except SqlglotError:
        raise QueryError(ErrorCode.SYNTAX) from None


def _known_schema() -> dict[str, object]:
    schema: dict[str, object] = {}
    for table, columns in READABLE_COLUMNS.items():
        known = (*columns, *RESTRICTED_COLUMNS.get(table, ()))
        # Yalnız adlar kullanılıyor ama SQLGlot bir tür de bekliyor.
        schema[table] = dict.fromkeys(known, "TEXT")
    return schema

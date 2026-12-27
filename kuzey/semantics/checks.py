"""Sorgu güvenlik denetiminden geçtikten sonra iş kurallarını kontrol eder.

Yalnız kesin ihlaller onarımı tetikler. Belirsiz kararlar ayrıca kaydedilir.
"""

import logging
import re

from sqlglot import exp

from kuzey.guardrails.sql_validator import parse_query, resolve_columns
from kuzey.llm.reply import Metric, ModelReply
from kuzey.semantics.coverage import (
    CustomerScope,
    asked_customers,
    check_customers,
    check_named_statuses,
    unrequested_customer_fields,
)
from kuzey.semantics.facts import proven_facts, reads_returns
from kuzey.semantics.filters import COMPARISONS, EQUAL, NOT_EQUAL, literal_text
from kuzey.semantics.known_values import KnownValues
from kuzey.semantics.lineage import QueryColumns, is_in_condition
from kuzey.semantics.metric import contradicts_question, effective_metric
from kuzey.semantics.outputs import describe_outputs, hidden_rankings
from kuzey.semantics.period import TO_LOCAL, TO_UTC, check_period
from kuzey.semantics.revenue import check_revenue
from kuzey.semantics.review import SemanticReview, Verdict
from kuzey.semantics.wording import requests_exception

logger = logging.getLogger(__name__)


_REVENUE_METRICS = {"revenue", "net_revenue", "average_basket"}


_DATE_FUNCTIONS = {"date", "datetime", "julianday", "strftime", "time", "unixepoch"}
_DAY_FORMAT = re.compile(r"(?:%[YmdjwWuUVGgFe]|[^%])*")
_UTC_DAY_LIMIT = re.compile(r"\d{4}(?:-\d\d){0,2}(?:[ T](?:00:00(?::00)?|23:59(?::59)?))?")
_LOCAL_DAY_LIMIT = re.compile(r"\d{4}-\d\d-\d\d[ T](?:21:00(?::00)?|20:59(?::59)?)")


def find_violations(reply: ModelReply, question: str, known_values: KnownValues) -> list[str]:
    """Yalnızca kesin ihlallerin kural adlarını döndürür."""
    review = review_query(reply, question, known_values)
    return review.violations if review is not None else []


def review_query(
    reply: ModelReply, question: str, known_values: KnownValues
) -> SemanticReview | None:
    """Sorguyu iş kurallarına, istenen istisnalara ve döneme göre inceler."""
    if reply.sql is None:
        return None
    query = QueryColumns(resolve_columns(parse_query(reply.sql)))
    metric = effective_metric(reply.metric, question, query)
    exceptions = _requested_exceptions(reply, question)
    verdicts = {"distinct_values": _check_distinct_values(query, known_values)}
    if contradicts_question(query, question):
        verdicts["metric"] = Verdict.VIOLATION

    facts = set(proven_facts(query))
    in_utc = "local_time" in exceptions
    local_time = _check_local_time(query)
    if local_time is not None:
        verdicts["local_time"] = _opposite(local_time) if in_utc else local_time
        if verdicts["local_time"] is Verdict.OK:
            facts.add("utc_time" if in_utc else "local_time")

    verdicts |= _metric_verdicts(query, question, metric, exceptions)
    period = check_period(query, question, reply, known_values, in_utc)
    if period.verdict is not None:
        verdicts["period"] = period.verdict
    rankings: tuple[str, ...] = ()
    if reads_returns(query):
        # "En çok iade edilen kategori" ölçüye, kategori düzeyine ve döneme göre değişir.
        rankings = hidden_rankings(query, metric)
        levels = {"own_category_only", "subcategories_included"}
        if query.uses_of("categories.name") and facts.isdisjoint(levels):
            verdicts["category_level"] = Verdict.UNKNOWN
    review = SemanticReview(
        metric=metric,
        verdicts=verdicts,
        exceptions=frozenset(exceptions),
        period=period.expected if period.verdict is Verdict.OK else None,
        asked_period=period.asked,
        facts=frozenset(facts),
        columns=describe_outputs(query, metric),
        hidden_rankings=rankings,
        unrequested_customer_fields=unrequested_customer_fields(query, question),
    )
    for rule in review.undecided:
        logger.info("Semantik denetim karar veremedi: %s", rule)
    return review


def _metric_verdicts(
    query: QueryColumns,
    question: str,
    metric: Metric,
    exceptions: set[str],
) -> dict[str, Verdict]:
    """Müşteri sayımında exceptions kümesini sorunun kapsamına göre günceller."""
    if metric in _REVENUE_METRICS:
        return check_revenue(query, question, metric, exceptions)
    if metric == "customer_count":
        scope = asked_customers(question)
        if scope in {CustomerScope.DELETED, CustomerScope.ALL}:
            exceptions.add("exclude_deleted_customers")
        else:
            exceptions.discard("exclude_deleted_customers")
        return {"exclude_deleted_customers": check_customers(query, scope)}
    counts = query.counts_and_sums()
    if metric == "order_count" or (metric == "other" and _counts_orders(query, counts)):
        statuses = check_named_statuses(query, counts, question, is_sales=False)
        return {"order_status": statuses} if statuses is not None else {}
    if query.sums_of("order_items.unit_price"):
        logger.info("Semantik denetim: satış tutarı toplanıyor ama ölçü %s", metric)
    return {}


def _counts_orders(query: QueryColumns, counts: list[exp.Anonymous]) -> bool:
    counted = {leaf.name for node in counts for leaf in query.leaves(node) or []}
    return bool(counted) and counted <= {"orders.*", "orders.order_id", "order_items.order_id"}


def _opposite(verdict: Verdict) -> Verdict:
    return {Verdict.OK: Verdict.VIOLATION, Verdict.VIOLATION: Verdict.OK}.get(verdict, verdict)


def _requested_exceptions(reply: ModelReply, question: str) -> set[str]:
    """Kullanıcının soruda açıkça istediği istisnalar. Her biri yalnız kendi kuralını etkiler."""
    accepted: set[str] = set()
    for exception in reply.rule_exceptions:
        if requests_exception(exception.rule, exception.user_words, question):
            accepted.add(exception.rule)
            logger.info("Kullanıcının istediği kural istisnası: %s", exception.rule)
        else:
            logger.warning("Soruda dayanağı olmayan istisna yok sayıldı: %s", exception.rule)
    return accepted


def _check_local_time(query: QueryColumns) -> Verdict | None:
    """order_ts gün, ay veya dönem için kullanılıyorsa önce UTC+3'e çevrilmeli.

    None, sipariş zamanının böyle bir hesapta hiç kullanılmadığını bildirir.
    """
    verdicts = []
    wrong_outside_filter = False
    for column in query.uses_of("orders.order_ts"):
        if _only_shows_value(column):
            continue
        verdict = _check_time_use(column)
        verdicts.append(verdict)
        if verdict is Verdict.VIOLATION and not is_in_condition(column, query.tree):
            wrong_outside_filter = True
    if not verdicts:
        return None
    if wrong_outside_filter:
        return Verdict.VIOLATION
    if Verdict.VIOLATION in verdicts:
        # Doğru filtrenin yanındaki kaba bir ön filtre sonucu değiştirmeyebilir.
        return Verdict.UNKNOWN if Verdict.OK in verdicts else Verdict.VIOLATION
    return Verdict.UNKNOWN if Verdict.UNKNOWN in verdicts else Verdict.OK


def _only_shows_value(column: exp.Column) -> bool:
    parent = column.parent
    if isinstance(parent, exp.Anonymous):
        return parent.name.lower() in {"min", "max", "count"}
    return isinstance(parent, (exp.Alias, exp.Select, exp.Ordered))


def _check_time_use(column: exp.Column) -> Verdict:
    parent = column.parent
    if isinstance(parent, exp.Anonymous):
        return _check_time_function(parent, column)
    if isinstance(parent, exp.Like):
        pattern = literal_text(parent.expression) or ""
        is_day = _UTC_DAY_LIMIT.fullmatch(pattern.rstrip("%-"))
        return Verdict.VIOLATION if is_day else Verdict.UNKNOWN
    if isinstance(parent, COMPARISONS):
        return _check_time_limits(parent, column)
    return Verdict.UNKNOWN


def _check_time_function(function: exp.Anonymous, column: exp.Column) -> Verdict:
    name = function.name.lower()
    arguments = function.expressions
    if name in {"substr", "substring"}:
        # substr(order_ts, 1, 7) UTC ayını verir.
        bounds = [literal_text(argument) for argument in arguments[1:]]
        is_day = bounds in (["1", "4"], ["1", "7"], ["1", "10"])
        return Verdict.VIOLATION if is_day else Verdict.UNKNOWN
    if name not in _DATE_FUNCTIONS:
        return Verdict.UNKNOWN

    position = next(i for i, argument in enumerate(arguments) if argument is column)
    return _check_date_modifiers(name, arguments, position)


def _check_date_modifiers(name: str, arguments: list[exp.Expr], position: int) -> Verdict:
    """UTC+3 kayması gün veya ay hesaplanmadan önce uygulanmalı."""
    modifiers = [literal_text(argument) for argument in arguments[position + 1 :]]
    if None in modifiers or "localtime" in modifiers:
        return Verdict.UNKNOWN
    shifts = [bool(TO_LOCAL.fullmatch((text or "").strip().lower())) for text in modifiers]
    if any(shifts):
        # 'start of month' önce gelirse ay UTC'ye göre bulunmuş olur.
        return Verdict.OK if shifts[0] else Verdict.UNKNOWN
    loses_time = name == "date" or (
        name == "strftime" and _DAY_FORMAT.fullmatch(literal_text(arguments[0]) or "%H") is not None
    )
    # datetime(order_ts) saati koruduğu için kayma dışarıda eklenmiş olabilir.
    return Verdict.VIOLATION if loses_time else Verdict.UNKNOWN


def _check_time_limits(comparison: exp.Expr, column: exp.Column) -> Verdict:
    """Ham UTC değeri ancak UTC'ye çevrilmiş bir sınırla karşılaştırılabilir."""
    if isinstance(comparison, exp.Between):
        limits = [comparison.args["low"], comparison.args["high"]]
    else:
        limits = [comparison.expression if comparison.this is column else comparison.this]
    verdicts = [_check_time_limit(limit) for limit in limits]
    for verdict in (Verdict.UNKNOWN, Verdict.VIOLATION):
        if verdict in verdicts:
            return verdict
    return Verdict.OK


def _check_time_limit(limit: exp.Expr) -> Verdict:
    if isinstance(limit, exp.Anonymous) and limit.name.lower() in _DATE_FUNCTIONS:
        texts = [literal_text(argument) or "" for argument in limit.expressions]
        shifted = any(TO_UTC.fullmatch(text.strip().lower()) for text in texts)
        return Verdict.OK if shifted else Verdict.UNKNOWN
    text = literal_text(limit) or ""
    if _LOCAL_DAY_LIMIT.fullmatch(text):
        return Verdict.OK
    return Verdict.VIOLATION if _UTC_DAY_LIMIT.fullmatch(text) else Verdict.UNKNOWN


def _check_distinct_values(query: QueryColumns, known_values: KnownValues) -> Verdict:
    """tr_key, sözlükte ayrı duran kategori veya iade nedenlerini birleştirmemeli."""
    verdict = Verdict.OK
    for name in ("categories.name", "returns.reason"):
        for column in query.uses_of(name):
            key = column.parent
            if not isinstance(key, exp.Anonymous) or key.name.lower() != "tr_key":
                continue
            if name not in known_values.values:
                verdict = Verdict.UNKNOWN
            elif _merges_values(key, name, known_values):
                return Verdict.VIOLATION
    return verdict


def _merges_values(key: exp.Anonymous, name: str, known_values: KnownValues) -> bool:
    test = key.parent
    texts: list[str | None] = [None]
    if isinstance(test, exp.In) and test.expressions:
        texts = [literal_text(item) for item in test.expressions]
    elif isinstance(test, (*EQUAL, *NOT_EQUAL)):
        texts = [literal_text(test.expression if test.this is key else test.this)]
    if None in texts:
        # Gruplama veya kolonlar arası eşleştirme bütün benzer değerleri etkiler.
        return bool(known_values.similar_values(name))
    return any(len(known_values.spellings(name, text or "")) > 1 for text in texts)

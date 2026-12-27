"""Her soru için ayrı durum tutan ve en fazla bir SQL onarımına izin veren LangGraph akışı."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from kuzey.config import QueryLimits
from kuzey.errors import (
    ErrorCode,
    ModelError,
    QueryError,
    QuestionError,
    RuleViolationError,
    UnrequestedFieldsError,
    log_label,
)
from kuzey.guardrails.policy import RESTRICTED_COLUMNS
from kuzey.guardrails.privacy import check_text, mentions_email
from kuzey.guardrails.request import refusal_reason
from kuzey.guardrails.sql_validator import validate_sql
from kuzey.llm.prompts import MAX_QUESTION_CHARS, Feedback, Prompt, build_prompt
from kuzey.llm.reply import Generation, ModelReply, TokenUsage
from kuzey.models import QueryResult, QuestionResult, Status
from kuzey.query import run_query
from kuzey.response import describe_clarification, describe_refusal, describe_result
from kuzey.semantics.checks import review_query
from kuzey.semantics.known_values import KnownValues
from kuzey.semantics.review import SemanticReview

logger = logging.getLogger(__name__)

# İlk üretim ve tek onarım. Ağ hatasında HTTP isteğinin yinelenmesi bundan ayrıdır.
_MAX_GENERATIONS = 2
# Bu süreden sonra yeni onarım başlamaz. Toplam süre sınırı değildir, başlamış model çağrısı
# ve sorgu kendi zaman aşımlarına kadar sürebilir.
_REPAIR_WINDOW_SECONDS = 45.0
# Onarımlı en uzun yol 7 adımdır. LangGraph'ın varsayılan sınırı binlercedir.
_RECURSION_LIMIT = 8


class _State(TypedDict):
    """LangGraph, düğümün döndürmediği alanları olduğu gibi korur.

    Bu yüzden her yeni aday, önceki adaya ait alanları açıkça temizler (_NO_CANDIDATE).
    """

    question: str
    started: float
    generation_attempts: int
    model_seconds: float
    usages: tuple[TokenUsage, ...]
    # Son adaya ait alanlar
    feedback: Feedback | None
    reply: ModelReply | None
    review: SemanticReview | None
    problem: QuestionError | None
    query_result: QueryResult | None
    result: QuestionResult | None


class _Update(TypedDict, total=False):
    generation_attempts: int
    model_seconds: float
    usages: tuple[TokenUsage, ...]
    feedback: Feedback | None
    reply: ModelReply | None
    review: SemanticReview | None
    problem: QuestionError | None
    query_result: QueryResult | None
    result: QuestionResult | None


_NO_CANDIDATE: _Update = {
    "feedback": None,
    "reply": None,
    "review": None,
    "problem": None,
    "query_result": None,
    "result": None,
}


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """Bir sorunun ölçümleri. Soru, SQL ve sonuç taşımadığı için loga yazılabilir."""

    status: str
    problem: str | None
    generation_attempts: int
    repairs: int
    # Kullanılamayan cevapta sağlayıcı bilgisi gelmez ve sayı denemelerden az olabilir.
    reported_usages: int
    input_tokens: int
    output_tokens: int
    thinking_tokens: int
    model_seconds: float
    total_seconds: float


class QuestionWorkflow:
    """Graph'ı bir kez derler. Her soru kendi durumuyla başlar, bellek tutulmaz."""

    def __init__(
        self,
        db: Path,
        limits: QueryLimits,
        known_values: KnownValues,
        generate: Callable[[Prompt], Generation],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db = db
        self._limits = limits
        self._known_values = known_values
        self._call_model = generate
        self._clock = clock

        graph = StateGraph(_State)
        graph.add_node("generate", self._generate)
        graph.add_node("check", self._check)
        graph.add_node("execute", self._execute)
        graph.add_node("answer", self._answer)
        graph.add_edge(START, "generate")
        graph.add_conditional_edges("generate", _after_generate, ["check", "answer"])
        graph.add_conditional_edges("check", _after_check, ["generate", "execute", "answer"])
        graph.add_conditional_edges("execute", _after_execute, ["generate", "answer"])
        graph.add_edge("answer", END)
        self._graph = graph.compile()

    def answer(self, question: str) -> QuestionResult:
        state: _State = {
            "question": question,
            "started": self._clock(),
            "generation_attempts": 0,
            "model_seconds": 0.0,
            "usages": (),
            "feedback": None,
            "reply": None,
            "review": None,
            "problem": None,
            "query_result": None,
            "result": None,
        }
        # Çok uzun metinlerde desen araması pahalıdır. Bunları build_prompt reddeder.
        within_length_limit = len(question) <= MAX_QUESTION_CHARS
        reason = refusal_reason(question) if within_length_limit else None
        if reason is not None:
            refusal = QuestionResult(Status.REFUSAL, describe_refusal(reason))
            self._log_metrics({**state, "result": refusal})
            return refusal
        # Ortamda LANGSMITH_TRACING açıksa LangGraph soruyu ve satırları dışarı gönderirdi.
        with tracing_context(enabled=False):
            final_state = self._graph.invoke(state, {"recursion_limit": _RECURSION_LIMIT})
        self._log_metrics(final_state)
        result: QuestionResult = final_state["result"]
        return result

    def _generate(self, state: _State) -> _Update:
        prompt = build_prompt(state["question"], self._known_values, state["feedback"])
        started = self._clock()
        update = _NO_CANDIDATE.copy()
        try:
            generation = self._call_model(prompt)
        except ModelError as exc:
            update["problem"] = exc
        else:
            update["reply"] = generation.reply
            update["usages"] = (*state["usages"], generation.usage)
        update["generation_attempts"] = state["generation_attempts"] + 1
        update["model_seconds"] = state["model_seconds"] + self._clock() - started
        return update

    def _check(self, state: _State) -> _Update:
        reply = state["reply"]
        assert reply is not None and reply.sql is not None
        try:
            check_text(reply.sql)
            validate_sql(reply.sql, self._limits.max_sql_bytes)
            review = review_query(reply, state["question"], self._known_values)
        except QueryError as exc:
            return self._reject(state, exc)
        if review is not None and review.unrequested_customer_fields:
            # Hangi alanların gerektiğini model değil kullanıcı bildiği için onarım istenmez.
            return {"problem": UnrequestedFieldsError(review.unrequested_customer_fields)}
        if review is not None and review.violations:
            problem = RuleViolationError(review.violations)
            return {"review": review, **self._reject(state, problem, review)}
        return {"review": review}

    def _execute(self, state: _State) -> _Update:
        reply = state["reply"]
        assert reply is not None and reply.sql is not None
        try:
            # run_query doğrudan çağrıldığında da aynı güvenlik denetimlerini yapar.
            return {"query_result": run_query(self._db, reply.sql, self._limits)}
        except QueryError as exc:
            return self._reject(state, exc)

    def _answer(self, state: _State) -> _Update:
        return {"result": _build_result(state)}

    def _reject(
        self,
        state: _State,
        problem: QueryError | RuleViolationError,
        review: SemanticReview | None = None,
    ) -> _Update:
        update: _Update = {"problem": problem}
        repair_window_open = self._clock() - state["started"] < _REPAIR_WINDOW_SECONDS
        if (
            state["generation_attempts"] < _MAX_GENERATIONS
            and repair_window_open
            and not _wants_forbidden_data(problem, state["question"])
        ):
            update["feedback"] = _feedback_for(problem, review)
        return update

    def _log_metrics(self, state: dict[str, Any]) -> None:
        result, problem, usages = state["result"], state["problem"], state["usages"]
        metrics = RunMetrics(
            status=result.status.name if result else "NONE",
            problem=log_label(problem) if problem else None,
            generation_attempts=state["generation_attempts"],
            repairs=max(state["generation_attempts"] - 1, 0),
            reported_usages=sum(usage.input_tokens is not None for usage in usages),
            input_tokens=sum(usage.input_tokens or 0 for usage in usages),
            output_tokens=sum(usage.output_tokens or 0 for usage in usages),
            thinking_tokens=sum(usage.thinking_tokens or 0 for usage in usages),
            model_seconds=round(state["model_seconds"], 3),
            total_seconds=round(self._clock() - state["started"], 3),
        )
        logger.info("Soru tamamlandı: %s", metrics)


def _after_generate(state: _State) -> str:
    reply = state["reply"]
    return "check" if reply is not None and reply.sql is not None else "answer"


def _after_check(state: _State) -> str:
    if state["feedback"] is not None:
        return "generate"
    return "answer" if state["problem"] else "execute"


def _after_execute(state: _State) -> str:
    return "generate" if state["feedback"] is not None else "answer"


def _wants_forbidden_data(problem: QuestionError, question: str) -> bool:
    """Kullanıcı e-posta istediyse sorguyu değiştirmek başka bir soruyu yanıtlamak olurdu."""
    if not isinstance(problem, QueryError) or problem.code is not ErrorCode.AUTHORIZATION:
        return False
    column = (problem.hint or "").rpartition(".")[2].lower()
    is_hidden = any(column in hidden for hidden in RESTRICTED_COLUMNS.values())
    return is_hidden and mentions_email(question)


def _feedback_for(
    problem: QueryError | RuleViolationError, review: SemanticReview | None
) -> Feedback | None:
    if isinstance(problem, RuleViolationError):
        requested = review.exceptions if review else frozenset()
        return Feedback(
            code=None,
            broken_rules=tuple(rule for rule in problem.rules if rule not in requested),
            unapplied_exceptions=tuple(rule for rule in problem.rules if rule in requested),
        )
    return Feedback(problem.code, name=problem.hint) if problem.code.repairable else None


def _build_result(state: _State) -> QuestionResult:
    problem, reply = state["problem"], state["reply"]
    if problem is not None:
        return _describe_problem(problem, state["question"])
    if reply is not None and reply.refusal_reason is not None:
        return QuestionResult(Status.REFUSAL, describe_refusal(reply.refusal_reason))
    if reply is not None and reply.clarification_question is not None:
        text = describe_clarification(state["question"], reply.clarification_question)
        return QuestionResult(Status.CLARIFICATION, text)
    query_result, review = state["query_result"], state["review"]
    assert reply is not None and query_result is not None and review is not None
    answer = describe_result(query_result, review, state["question"])
    return QuestionResult(Status.SUCCESS, answer, reply.sql, query_result.rows)


def _describe_problem(problem: QuestionError, question: str) -> QuestionResult:
    if _wants_forbidden_data(problem, question):
        return QuestionResult(Status.REFUSAL, describe_refusal("personal_data"))
    if isinstance(problem, UnrequestedFieldsError):
        return QuestionResult(Status.CLARIFICATION, str(problem))
    # Buraya gelen yetki hatası onarımdan sonra da sürmüştür.
    refused = {ErrorCode.POLICY, ErrorCode.PRIVACY, ErrorCode.AUTHORIZATION}
    is_refusal = isinstance(problem, QueryError) and problem.code in refused
    return QuestionResult(Status.REFUSAL if is_refusal else Status.ERROR, str(problem))

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum, auto

type Cell = str | int | float | None
# Sequence, satırların oluşturulduktan sonra değiştirilmesini tip denetiminde engeller.
# Çalışma anında kopya veya dönüşüm yapılmaz.
type Rows = Sequence[Sequence[Cell]]
type QuestionId = str | int


class Status(Enum):
    """Sorunun nasıl sonuçlandığı. Uygulama içindir, JSON çıktısına yazılmaz."""

    SUCCESS = auto()
    REFUSAL = auto()
    CLARIFICATION = auto()
    ERROR = auto()


@dataclass(frozen=True, slots=True)
class QuestionResult:
    """Boş rows, sorgunun satır döndürmediğini belirtir. None ise sonuç yoktur."""

    status: Status
    answer: str
    sql: str | None = None
    rows: Rows | None = None

    def __post_init__(self) -> None:
        succeeded = self.status is Status.SUCCESS
        if (self.sql is not None) != succeeded or (self.rows is not None) != succeeded:
            raise ValueError("sql ve rows yalnız başarılı sonuçta ve birlikte bulunmalı")
        for row in self.rows or []:
            for cell in row:
                if not is_json_cell(cell):
                    raise ValueError(f"JSON'a yazılamayan hücre: {type(cell).__name__}")


@dataclass(frozen=True, slots=True)
class QueryResult:
    """truncated, sınır nedeniyle sonucun eksik kaldığını belirtir."""

    columns: Sequence[str]
    rows: Rows
    truncated: bool


@dataclass(frozen=True, slots=True)
class BatchItem:
    """Geçersiz sorular da çıktıdaki sıralarını korur."""

    id: QuestionId | None
    question: str | None
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class BatchRecord:
    """Batch çıktısındaki bir öğe. Alan adları ve sırası JSON sözleşmesidir."""

    id: QuestionId | None
    question: str | None
    sql: str | None
    rows: Rows | None
    answer: str


type QuestionHandler = Callable[[str], QuestionResult]


def is_json_cell(value: object) -> bool:
    # SQLite'ın döndürebildiği BLOB ve sonsuz değer geçerli JSON değildir.
    if isinstance(value, float):
        return math.isfinite(value)
    return value is None or isinstance(value, (str, int))

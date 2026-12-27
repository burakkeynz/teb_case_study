"""Bir koşunun manifest.json ve events.jsonl dosyalarındaki kaydı.

Her model çağrısı ve her sorunun sonucu ayrı satırdır ve hemen diske yazılır. Koşu yarıda
kesilirse tamamlanan sorular yeniden çalıştırılmaz, yarım kalan sorunun harcaması da kaybolmaz.
"""

import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

type Event = dict[str, Any]

EVAL_DIR = Path(__file__).parent
FROZEN_FILE = EVAL_DIR / "frozen.json"
# Modele ulaşılamadığını gösterir, modelin yanlış cevabı değildir.
UNAVAILABLE = ("HTTP_", "NETWORK", "MODEL_TIMEOUT")


class RunError(Exception):
    """Koşu başlatılamaz veya sürdürülemez. Mesaj kullanıcıya gösterilir."""


class RunFolder:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._manifest = path / "manifest.json"
        self._events = path / "events.jsonl"

    def open(self, manifest: Mapping[str, Any]) -> None:
        """Yeni koşuyu başlatır. Var olan koşu ancak aynı koşullarla sürdürülebilir."""
        if self._manifest.exists():
            saved = self.manifest()
            changed = [key for key, value in manifest.items() if saved.get(key) != value]
            if changed:
                raise RunError(f"Koşu farklı koşullarla başlamış: {', '.join(changed)}")
            self._drop_partial_line()
            return
        if self.path.exists() and any(self.path.iterdir()):
            raise RunError(f"Klasör boş değil ve bir koşuya ait değil: {self.path}")
        self.path.mkdir(parents=True, exist_ok=True)
        text = json.dumps(manifest, ensure_ascii=False, indent=2)
        self._manifest.write_text(text + "\n", encoding="utf-8")

    def manifest(self) -> dict[str, Any]:
        try:
            loaded: dict[str, Any] = json.loads(self._manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise RunError(f"Koşu kaydı okunamadı: {self._manifest}") from None
        return loaded

    def append(self, event: Event) -> None:
        with self._events.open("a", encoding="utf-8") as file:
            file.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
            file.flush()
            os.fsync(file.fileno())

    def events(self) -> list[Event]:
        if not self._events.exists():
            return []
        lines = self._events.read_text(encoding="utf-8").split("\n")
        # Son satır sonu yoksa yazma yarıda kalmıştır.
        return [json.loads(line) for line in lines[:-1]]

    def _drop_partial_line(self) -> None:
        if not self._events.exists():
            return
        content = self._events.read_bytes()
        complete = content[: content.rfind(b"\n") + 1]
        if complete != content:
            self._events.write_bytes(complete)


def results_by_id(events: Iterable[Event]) -> dict[str, Event]:
    """Her sorunun son sonucu. Yeniden denenen soruda son deneme geçerlidir."""
    return {event["id"]: event for event in events if event["type"] == "question"}


def is_unavailable(error: str | None) -> bool:
    return error is not None and error.startswith(UNAVAILABLE)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_digest(root: Path) -> str:
    """Uygulama kodunun özeti. Koşu ile puanlama arasındaki değişikliği gösterir."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def read_questions(path: Path) -> dict[str, str]:
    """Yalnız id ve question alanlarını alır. Resmî dosyadaki beklenen cevaplar burada elenir."""
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
        questions = {str(item["id"]): str(item["question"]) for item in items}
    except (OSError, ValueError, KeyError, TypeError):
        raise RunError(f"Soru dosyası okunamadı: {path}") from None
    if len(questions) != len(items):
        raise RunError(f"Soru dosyasında yinelenen id var: {path}")
    return questions


def questions_of(set_name: str, official: Path | None) -> dict[str, str]:
    own = read_questions(EVAL_DIR / f"questions_{set_name}.json")
    return {**read_questions(official), **own} if official else own


def check_frozen() -> dict[str, str]:
    """Soru, referans ve karşılaştırma dosyaları dondurulduğu gibi mi? Özetlerini döndürür."""
    if not FROZEN_FILE.exists():
        raise RunError("Referanslar henüz dondurulmadı: python -m eval.freeze")
    files: dict[str, str] = json.loads(FROZEN_FILE.read_text(encoding="utf-8"))["files"]
    changed = [name for name, digest in files.items() if file_digest(EVAL_DIR / name) != digest]
    if changed:
        raise RunError(f"Dondurulmuş dosya değişmiş: {', '.join(changed)}")
    return files

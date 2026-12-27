"""Dosya yolu denetimleri. Hiçbir işlev dosya oluşturmaz veya değiştirmez."""

import os
from collections.abc import Iterable
from pathlib import Path

from kuzey.errors import InputError

# SQLite'ın veritabanının yanında tuttuğu dosyalar. Üzerlerine yazmak veriyi bozabilir.
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def resolve_input(path: Path, label: str) -> Path:
    """Girdinin gerçek yolunu döndürür. Dosya yoksa InputError verir."""
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise InputError(f"{label} bulunamadı veya açılamıyor: {path}") from exc
    if not resolved.is_file():
        raise InputError(f"{label} bir dosya değil: {path}")
    return resolved


def database_files(db: Path) -> list[Path]:
    """Veritabanı ve ona ait yan dosyalar."""
    return [db, *(db.with_name(db.name + suffix) for suffix in _SQLITE_SIDECARS)]


def resolve_output(path: Path, protected: Iterable[Path]) -> Path:
    """Çıktının gerçek yolunu döndürür. Yazılamaz veya korunan bir dosyaysa InputError verir."""
    try:
        output = path.resolve()
        if not output.parent.is_dir():
            raise InputError(f"Çıktı klasörü yok: {path.parent}")
        # Atomik yazma aynı klasörde geçici dosya açtığı için izin eksikliği baştan bilinmeli.
        if not os.access(output.parent, os.W_OK):
            raise InputError(f"Çıktı klasörüne yazma izni yok: {path.parent}")
        if output.exists() and not output.is_file():
            raise InputError(f"Çıktı yolu normal bir dosya değil: {path}")
        if any(_same_file(output, other) for other in protected):
            raise InputError(f"Çıktı yolu veritabanı veya girdi dosyasıyla aynı: {path}")
    except (OSError, RuntimeError) as exc:
        raise InputError(f"Çıktı yolu kullanılamıyor: {path}") from exc
    return output


def _same_file(left: Path, right: Path) -> bool:
    if left == right:
        return True
    # samefile, hard link'i ve büyük/küçük harf duyarsız dosya sistemini de yakalar.
    return left.exists() and right.exists() and left.samefile(right)

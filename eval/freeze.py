"""Referansları doğrular ve soru, referans, karşılaştırma dosyalarının özetini dondurur.

    python -m eval.freeze --db DB --gold gold.json

Canlı koşudan önce bir kez çalıştırılır. Dondurulmuş bir dosya değiştiyse durur. Yeniden
dondurmak için eval/frozen.json bilerek silinmelidir.
"""

import argparse
import contextlib
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from eval.compare import compare_rows
from eval.records import EVAL_DIR, FROZEN_FILE, RunError, check_frozen, file_digest, read_questions
from eval.references import HOLDOUT, MAIN, REFERENCES, reference_rows
from kuzey.models import Rows

_FILES = ("questions_main.json", "questions_holdout.json", "references.py", "compare.py")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eval.freeze", allow_abbrev=False)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--gold", type=Path, required=True, help="Ana kümenin beklenen satırları")
    args = parser.parse_args(argv)
    try:
        verify(args.db, json.loads(args.gold.read_text(encoding="utf-8")))
        if FROZEN_FILE.exists():
            check_frozen()
            print("Referanslar doğrulandı. Dondurulmuş dosyalar değişmemiş.")
            return 0
    except (RunError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 1
    frozen = {
        "frozen_on": date.today().isoformat(),
        "db_sha256": file_digest(args.db),
        "files": {name: file_digest(EVAL_DIR / name) for name in _FILES},
    }
    FROZEN_FILE.write_text(json.dumps(frozen, indent=2) + "\n", encoding="utf-8")
    print(f"Referanslar doğrulandı ve donduruldu: {FROZEN_FILE}")
    return 0


def verify(db: Path, gold: Mapping[str, Rows]) -> None:
    """Ana küme gold ile, yeni sorular SQL kullanmayan ikinci bir hesapla karşılaştırılır."""
    for set_name, references in REFERENCES.items():
        questions = read_questions(EVAL_DIR / f"questions_{set_name}.json")
        # Resmî sorular repoda durmadığı için yalnız onların referansı fazladır.
        missing = {key for key in references if not key.startswith("V")} ^ set(questions)
        if missing:
            raise RunError(f"Soru ve referans kimlikleri farklı: {sorted(missing)}")
    recomputed = recompute_holdout(db)
    for expected_by_id, references in ((gold, MAIN), (recomputed, HOLDOUT)):
        needed = {key for key, item in references.items() if item.group == "result"}
        if not needed <= set(expected_by_id):
            raise RunError(f"Karşılaştırma değeri yok: {sorted(needed - set(expected_by_id))}")
        for key, expected in expected_by_id.items():
            reference = references[key]
            actual = reference_rows(db, reference)
            match = compare_rows(actual, expected, reference.columns, reference.ordered)
            if not match.is_correct:
                raise RunError(f"{key} referansı doğrulanamadı: {match.value}")


def recompute_holdout(db: Path) -> dict[str, Rows]:
    """Yeni soruların sonuçlarını satır satır Python ile, tutarları Decimal ile hesaplar."""
    tables = _read_tables(db)
    orders = {row["order_id"]: row for row in tables["orders"]}
    products = {row["product_id"]: row for row in tables["products"]}
    categories = {row["category_id"]: row for row in tables["categories"]}
    deleted = {row["customer_id"] for row in tables["customers"] if row["is_deleted"]}

    def lineage(category_id: int | None) -> set[str]:
        names: set[str] = set()
        while category_id is not None:
            names.add(categories[category_id]["name"])
            category_id = categories[category_id]["parent_id"]
        return names

    second_half = Decimal(0)
    phone_sales: dict[str, Decimal] = defaultdict(Decimal)
    bought: dict[int, set[str]] = defaultdict(set)
    for item in tables["order_items"]:
        order = orders[item["order_id"]]
        day = _local_day(order["order_ts"])
        if order["status"] == "cancelled" or day.year != 2025:
            continue
        price, discount = Decimal(str(item["unit_price"])), Decimal(str(item["discount_amount"]))
        amount = item["quantity"] * price - discount
        product = products[item["product_id"]]
        names = lineage(product["category_id"])
        if day.month >= 7:
            second_half += amount
        if "Telefon" in names:
            phone_sales[product["name"]] += amount
        if order["customer_id"] not in deleted:
            bought[order["customer_id"]] |= names

    reasons = Counter(
        row["reason"] for row in tables["returns"] if row["return_date"].startswith("2025")
    )
    on_sale = [
        product
        for product in products.values()
        if product["is_active"] and "Ev & Yaşam" in lineage(product["category_id"])
    ]
    top_phones = sorted(phone_sales.items(), key=lambda item: item[1], reverse=True)[:3]
    both = sum({"Moda", "Elektronik"} <= names for names in bought.values())
    by_deleted = sum(
        order["customer_id"] in deleted and _local_day(order["order_ts"]).year == 2025
        for order in orders.values()
    )
    return {
        "H01": [[sum(row["parent_id"] is None for row in categories.values())]],
        "H02": [[len(on_sale)]],
        "H03": [[float(second_half)]],
        "H04": [list(pair) for pair in reasons.most_common(1)],
        "H05": [[name, float(amount)] for name, amount in top_phones],
        "H06": [[both]],
        "H12": [[by_deleted]],
    }


def _read_tables(db: Path) -> dict[str, list[dict[str, Any]]]:
    names = ("categories", "customers", "products", "orders", "order_items", "returns")
    uri = db.resolve().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return {
            name: [dict(row) for row in connection.execute(f"SELECT * FROM {name}")]
            for name in names
        }


def _local_day(timestamp: str) -> date:
    return (datetime.fromisoformat(timestamp) + timedelta(hours=3)).date()


if __name__ == "__main__":
    sys.exit(main())

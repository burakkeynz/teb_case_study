"""Model SQL'inin neye erişebileceği. AST denetimi, view'lar ve authorizer bunu kullanır."""

READABLE_COLUMNS = {
    "customers": ("customer_id", "full_name", "city", "signup_date", "is_deleted"),
    "orders": (
        "order_id",
        "customer_id",
        "order_ts",
        "status",
        "coupon_code",
        "shipping_fee",
    ),
    "order_items": (
        "order_item_id",
        "order_id",
        "product_id",
        "quantity",
        "unit_price",
        "discount_amount",
    ),
    "products": (
        "product_id",
        "name",
        "category_id",
        "list_price",
        "is_active",
        "description",
    ),
    "categories": ("category_id", "name", "parent_id"),
    "returns": (
        "return_id",
        "order_item_id",
        "return_date",
        "quantity",
        "reason",
        "refund_amount",
    ),
}

# Var olduğu bilinen ama okunamayan kolonlar. "SELECT *" bunları da kapsadığı için
# denetimin onlardan haberdar olması gerekir.
RESTRICTED_COLUMNS = {"customers": ("email",)}

# Listede olmayan her işlev reddedilir. char, hex, random ve load_extension gibi
# raporlamada gerekmeyen işlevler bu yüzden yoktur.
CALLABLE_FUNCTIONS = frozenset(
    # Toplama
    "avg count group_concat max min sum total "
    # Pencere
    "cume_dist dense_rank first_value lag last_value lead nth_value ntile percent_rank "
    "rank row_number "
    # Tarih ve saat
    "current_date current_time current_timestamp date datetime julianday strftime time "
    "unixepoch "
    # Sayı
    "abs ceil ceiling floor mod pow power round sign sqrt "
    # Metin
    "glob instr length like lower ltrim replace rtrim substr substring trim upper "
    # Koşul ve biçim
    "coalesce format if ifnull iif nullif printf "
    # Uygulamanın tanımladığı (kuzey/database/functions.py)
    "tr_key".split()
)


def can_read(table: str, column: str) -> bool:
    return column.lower() in READABLE_COLUMNS.get(table.lower(), ())


def is_readable_table(table: str) -> bool:
    return table.lower() in READABLE_COLUMNS


def can_call(function: str) -> bool:
    return function.lower() in CALLABLE_FUNCTIONS

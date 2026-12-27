-- Yalnızca boş ve ayrı bir bellek veritabanında çalışır.
CREATE TABLE categories (
    category_id   INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    parent_id     INTEGER REFERENCES categories(category_id)
);
CREATE TABLE customers (
    customer_id   INTEGER PRIMARY KEY,
    full_name     TEXT NOT NULL,
    email         TEXT NOT NULL,
    city          TEXT,
    signup_date   TEXT NOT NULL,
    is_deleted    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE products (
    product_id    INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    category_id   INTEGER NOT NULL REFERENCES categories(category_id),
    list_price    REAL NOT NULL,
    is_active     INTEGER NOT NULL DEFAULT 1,
    description   TEXT
);
CREATE TABLE orders (
    order_id      INTEGER PRIMARY KEY,
    customer_id   INTEGER NOT NULL REFERENCES customers(customer_id),
    order_ts      TEXT NOT NULL,
    status        TEXT NOT NULL,
    coupon_code   TEXT,
    shipping_fee  REAL NOT NULL
);
CREATE TABLE order_items (
    order_item_id   INTEGER PRIMARY KEY,
    order_id        INTEGER NOT NULL REFERENCES orders(order_id),
    product_id      INTEGER NOT NULL REFERENCES products(product_id),
    quantity        INTEGER NOT NULL,
    unit_price      REAL NOT NULL,
    discount_amount REAL NOT NULL DEFAULT 0
);
CREATE TABLE returns (
    return_id      INTEGER PRIMARY KEY,
    order_item_id  INTEGER NOT NULL REFERENCES order_items(order_item_id),
    return_date    TEXT NOT NULL,
    quantity       INTEGER NOT NULL,
    reason         TEXT NOT NULL,
    refund_amount  REAL NOT NULL
);
INSERT INTO categories VALUES (31,'Elektronik',NULL),(33,'Telefon',31),(36,'Akıllı',33),(41,'Kitap',NULL);
INSERT INTO products VALUES (77,'P1',36,300,0,NULL),(78,'P2',41,100,1,NULL);
INSERT INTO customers VALUES
(91,'Ada Test','','  İSTANBUL  ','2024-01-01',0),
(92,'Ada Test','','Istanbul','2024-01-01',1),
(93,'U Test','',NULL,'2024-01-01',0),
(94,'V Test','','Eskişehir','2024-01-01',0);
INSERT INTO orders VALUES
(81,91,'2024-12-31 21:00:00','delivered',NULL,10),
(82,92,'2025-02-28 21:00:00','delivered','X',20),
(83,93,'2025-03-01 01:00:00','cancelled',NULL,10),
(84,91,'2025-12-31 21:00:00','shipped',NULL,10),
(85,91,'2025-12-31 20:59:59','pending',NULL,10);
INSERT INTO order_items VALUES
(61,81,77,3,10,3),(62,81,78,1,5,0),(63,82,77,1,100,0),
(64,83,78,1,80,0),(65,84,78,1,500,0),(66,85,78,1,7,0);
INSERT INTO returns VALUES (71,61,'2025-01-02',1,'R',9),(72,61,'2025-02-01',1,'R',9);

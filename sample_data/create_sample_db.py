"""Create a small *sample* SQLite shop database for trying DBUniverse.

Usage:  python sample_data/create_sample_db.py [output.db]
This is a fixture generator only — DBUniverse itself contains no demo data;
everything it shows comes from the file you open.
Also creates <name>_nofk.db: same shape WITHOUT foreign keys, to demo
inferred-relationship suggestions.
"""
from __future__ import annotations
import sqlite3, sys
from pathlib import Path

SCHEMA_WITH_FK = """
CREATE TABLE customers(
  customer_id INTEGER PRIMARY KEY, first_name TEXT NOT NULL, last_name TEXT,
  email TEXT UNIQUE, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE products(
  product_id INTEGER PRIMARY KEY, name TEXT NOT NULL, price REAL NOT NULL CHECK(price>=0),
  stock INTEGER NOT NULL DEFAULT 0);
CREATE INDEX idx_products_name ON products(name);
CREATE TABLE orders(
  order_id INTEGER PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
  order_date TEXT NOT NULL, total REAL NOT NULL DEFAULT 0, status TEXT DEFAULT 'OPEN');
CREATE INDEX idx_orders_customer ON orders(customer_id);
CREATE TABLE order_items(
  item_id INTEGER PRIMARY KEY,
  order_id INTEGER NOT NULL REFERENCES orders(order_id) ON DELETE CASCADE,
  product_id INTEGER NOT NULL REFERENCES products(product_id),
  quantity INTEGER NOT NULL DEFAULT 1, unit_price REAL NOT NULL);
CREATE TABLE reviews(
  review_id INTEGER PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
  product_id INTEGER NOT NULL REFERENCES products(product_id),
  rating INTEGER CHECK(rating BETWEEN 1 AND 5), comment TEXT);
CREATE VIEW order_summary AS
  SELECT o.order_id, o.order_date, o.total, c.first_name, c.last_name
  FROM orders o JOIN customers c ON c.customer_id=o.customer_id;
"""
SCHEMA_NO_FK = SCHEMA_WITH_FK.replace(" REFERENCES customers(customer_id) ON DELETE CASCADE", "") \
    .replace(" REFERENCES orders(order_id) ON DELETE CASCADE", "") \
    .replace(" REFERENCES products(product_id)", "") \
    .replace(" REFERENCES customers(customer_id)", "")

DATA = [
    ("INSERT INTO customers VALUES (1,'Ada','Lovelace','ada@example.com','2024-01-01')"),
    ("INSERT INTO customers VALUES (2,'Alan','Turing','alan@example.com','2024-01-02')"),
    ("INSERT INTO customers VALUES (3,'Grace','Hopper',NULL,'2024-01-03')"),
    ("INSERT INTO products VALUES (1,'Analytical Engine',199.99,10)"),
    ("INSERT INTO products VALUES (2,'Enigma Manual',49.50,25)"),
    ("INSERT INTO products VALUES (3,'Compiler Book',79.00,0)"),
    ("INSERT INTO orders VALUES (1,1,'2024-02-01',249.49,'PAID')"),
    ("INSERT INTO orders VALUES (2,2,'2024-02-02',49.50,'OPEN')"),
    ("INSERT INTO order_items VALUES (1,1,1,1,199.99)"),
    ("INSERT INTO order_items VALUES (2,1,2,1,49.50)"),
    ("INSERT INTO order_items VALUES (3,2,2,1,49.50)"),
    ("INSERT INTO reviews VALUES (1,1,2,5,'Superb manual')"),
    ("INSERT INTO reviews VALUES (2,3,3,4,NULL)"),
]


def build(path: str, schema_sql: str):
    p = Path(path)
    if p.exists():
        p.unlink()
    conn = sqlite3.connect(p)
    conn.executescript(schema_sql)
    for stmt in DATA:
        conn.execute(stmt)
    conn.commit()
    conn.close()
    return p


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "sample_shop.db"
    print(build(out, SCHEMA_WITH_FK))
    nofk = str(Path(out).with_name(Path(out).stem + "_nofk.db"))
    print(build(nofk, SCHEMA_NO_FK))
    print("Open with:  python main.py", out)

"""Order and event are stored in one transaction. A retry returns no new receipt."""
import sqlite3

db = sqlite3.connect(":memory:")
db.executescript("""
CREATE TABLE orders (id INTEGER PRIMARY KEY);
CREATE TABLE outbox (event TEXT, order_id INTEGER);
""")


def submit(order):
    with db:
        if db.execute("SELECT 1 FROM orders WHERE id = ?", (order,)).fetchone():
            return False, None
        db.execute("INSERT INTO orders VALUES (?)", (order,))
        db.execute("INSERT INTO outbox VALUES (?, ?)", ("submitted", order))
        return True, order

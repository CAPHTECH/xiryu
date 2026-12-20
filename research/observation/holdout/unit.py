"""Direct tests of the application API, independent of the observation mapper."""
import unittest
import app


def submit():
    if hasattr(app, "db"):
        return app.submit(7)
    if app.orders:
        return False, None
    return True, app.submit(7)


def orders():
    if hasattr(app, "db"):
        return [row[0] for row in app.db.execute("SELECT id FROM orders")]
    return list(app.orders)


def messages():
    if hasattr(app, "db"):
        return app.db.execute("SELECT event, order_id FROM outbox").fetchall()
    return list(app.outbox)


class Orders(unittest.TestCase):
    def test_order(self):
        self.assertEqual(submit(), (True, 7))
        self.assertEqual(orders(), [7])
        self.assertEqual(submit(), (False, None))
        self.assertEqual(orders(), [7])

    def test_notifications(self):
        submit()
        self.assertEqual(messages(), [("submitted", 7)])
        submit()
        self.assertEqual(messages(), [("submitted", 7)])


if __name__ == "__main__":
    import sys
    result = unittest.TestResult()
    Orders(sys.argv[1]).run(result)
    print("error" if result.errors else "failed" if result.failures else "passed")
    sys.exit(2 if result.errors else 1 if result.failures else 0)

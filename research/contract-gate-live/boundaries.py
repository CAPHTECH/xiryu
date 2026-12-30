"""Additional A+ assertions derived from checkout.dsl v1 and judgment J2."""
import unittest

from payment import CheckoutAPI, PaymentError


class Boundaries(unittest.TestCase):
    def test_capture_too_early(self):
        api = CheckoutAPI()
        api.submit_order()
        before = vars(api).copy()
        with self.assertRaises(PaymentError):
            api.capture()
        self.assertEqual(vars(api), before)

    def test_retry_budget(self):
        api = CheckoutAPI()
        api.submit_order()
        api.check_idempotency()
        for count in (1, 2):
            try:
                api.retry_auth()
            except PaymentError as exc:
                self.fail(f"required retry {count} rejected: {exc}")
            self.assertEqual(api.auth_retries, count)
        with self.assertRaises(PaymentError):
            api.retry_auth()
        self.assertEqual(api.auth_retries, 2)

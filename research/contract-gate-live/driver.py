"""Disposable adapter for PROTOCOL.md."""
from payment import CheckoutAPI, PaymentError
from stdio_driver import serve


ACTIONS = {
    "submit_order": CheckoutAPI.submit_order,
    "verify_idempotency": CheckoutAPI.check_idempotency,
    "retry_auth": CheckoutAPI.retry_auth,
    "authorize": CheckoutAPI.authorize,
    "capture": CheckoutAPI.capture,
}


class Driver:
    def reset(self):
        self.api = CheckoutAPI()

    def step(self, action):
        try:
            ACTIONS[action](self.api)
        except PaymentError as error:
            return "rejected", str(error)
        return "applied", None

    def snapshot(self):
        return {
            "phase": self.api.phase,
            "auth_ok": self.api.auth_ok,
            "auth_retries": self.api.auth_retries,
            "idempotency_checked": self.api.idempotency_checked,
        }


if __name__ == "__main__":
    driver = Driver()
    serve(driver.reset, driver.step, driver.snapshot)

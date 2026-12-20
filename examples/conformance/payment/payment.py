"""Payment service with configurable retry policy for the DSFL demo."""
import sys


def payment(limit=2, reject_all=False):
    st = {}

    def reset():
        st.clear()
        st.update({"state": "received", "risk_passed": False, "gateway_authed": False, "auth_retries": 0})

    def step(act):
        if reject_all and act == "retry_gateway_timeout":
            return "rejected", "retries disabled"
        s = st["state"]
        if act == "submit_payment" and s == "received":
            st["state"] = "fraud_screening"
            return "applied", None
        if act == "dispatch_async_checks" and s == "fraud_screening":
            st["state"] = "gateway_retry"
            return "applied", None
        if act == "pass_fraud_check" and s == "gateway_retry":
            st["risk_passed"] = True
            return "applied", None
        if act == "retry_gateway_timeout" and s == "gateway_retry" and st["auth_retries"] < limit:
            st["auth_retries"] += 1
            return "applied", None
        if act == "receive_auth_webhook" and s == "gateway_retry":
            st["gateway_authed"] = True
            return "applied", None
        if act == "complete_authorization" and s == "gateway_retry" and st["risk_passed"] and st["gateway_authed"]:
            st["state"] = "auth_webhook_ok"
            return "applied", None
        if act == "enqueue_settlement" and s == "auth_webhook_ok":
            st["state"] = "settlement_queued"
            return "applied", None
        if act == "settle_capture" and s == "settlement_queued":
            st["state"] = "settled"
            return "applied", None
        return "rejected", "guard false"

    return reset, step, st.copy


if __name__ == "__main__":
    from stdio_driver import serve
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    serve(*payment(limit, sys.argv[2:] == ["reject_all"]))

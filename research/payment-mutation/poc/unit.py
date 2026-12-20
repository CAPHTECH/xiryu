import os,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'examples/conformance/payment'))
from payment import payment

def test_unit():
    reset, step, snapshot = payment()
    reset()
    assert step("submit_payment")[0] == "applied"
    assert step("retry_gateway_timeout")[0] == "rejected"
    assert step("dispatch_async_checks")[0] == "applied"
    assert step("retry_gateway_timeout")[0] == "applied"
    assert snapshot()["auth_retries"] == 1
    if os.getenv("STRONG"):
        assert step("retry_gateway_timeout")[0] == "applied"
        assert step("retry_gateway_timeout")[0] == "rejected"
        assert snapshot()["auth_retries"] == 2
    if os.getenv("RESET_TEST"):
        reset()
        assert snapshot()["auth_retries"] == 0

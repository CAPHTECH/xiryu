import os
import sys
from pathlib import Path
from xiryu_testing.plugin import plan_test

here = Path(__file__).resolve().parent
test_payment = plan_test(here.parent / "bridge.py",
                         os.getenv("XIRYU_SUITE", here.parent / "contracts/payment.json"),
                         [sys.executable, "-B", here / "payment_driver.py"])

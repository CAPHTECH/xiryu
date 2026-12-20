import os
from pathlib import Path
import sys

from xiryu_testing import serve

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples/conformance/payment"))
from payment import payment

serve(*payment(limit=int(os.getenv("PAYMENT_LIMIT", "2"))))

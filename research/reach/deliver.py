"""Record actual state and response without access to the proposed expectations."""
import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution-conditions"))
from service import Service


def trace(now, fault=None):
    with TemporaryDirectory() as folder:
        service = Service(Path(folder) / "ledger", fault)
        service.now = now
        before = dict(now=service.now, ledger=list(service.ledger))
        key = "A"
        reply = service.deliver(key)
        return [dict(call="deliver", args=dict(key=key), before=before,
                     after=dict(reply=reply, ledger=service.ledger))]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("now", type=int)
    parser.add_argument("--late", action="store_true")
    args = parser.parse_args()
    print(json.dumps(trace(args.now, "late" if args.late else None)))

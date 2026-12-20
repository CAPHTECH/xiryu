"""Explicit scenarios, no extensions to the SDK or stdio protocol."""
from pathlib import Path
import sys
import tempfile
from service import Service

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/"examples/conformance/payment"))
from stdio_driver import serve


def reset():
    global service, wrong
    path = Path(folder)/"ledger"
    path.unlink(missing_ok=True)
    service = Service(path, sys.argv[1])
    wrong = False


def step(action):
    global wrong
    s = service
    if action in ("before_expiry", "at_expiry", "after_expiry"):
        s.now = {"before_expiry": 9, "at_expiry": 10, "after_expiry": 11}[action]
        result = s.deliver("A")
        wrong = (result, s.ledger) != (("committed", ["A"]) if s.now == 9 else ("expired", []))
    elif action == "redelivery":
        # Scheduled B, A, delayed B. Stop at virtual time 9, before expiry.
        replies = []
        for s.now, key in [(1, "B"), (3, "A"), (9, "B")]:
            replies.append(s.deliver(key))
        wrong = replies != ["committed", "committed", "duplicate"] or s.ledger != ["B", "A"]
    elif action in ("before", "after"):
        reply = s.deliver("A", action)
        if s.injected != [action] or reply != "interrupted":
            return "error", "fault not injected"
        s.reload()
        committed = action == "after"
        wrong = s.ledger != (["A"] if committed else [])
        retry = s.deliver("A")
        wrong |= retry != ("duplicate" if committed else "committed")
        wrong |= s.ledger != ["A"] or s.attempts != 2
    else:
        return "error", "unsupported scenario"
    return "applied", None


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        serve(reset, step, lambda: dict(wrong=wrong, unavailable=service is None))

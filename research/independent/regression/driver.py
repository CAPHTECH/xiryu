"""Post-disclosure probes. Only the expected invalid-size exception is handled."""
from pathlib import Path
import sys
import more_itertools as lib
from stdio_driver import serve

assert Path(lib.__file__).resolve().parent == Path(__file__).resolve().parent/"more_itertools"
api = sys.argv[1]


def reset():
    global state
    state = dict(rejected=False, retained=False, bounded=False)


def step(action):
    if action == "negative_size":
        try:
            list(getattr(lib, api)([7, 8, 9], -2))
        except ValueError as exc:
            state["rejected"] = api == "sliced" or "n must be at least 0" in str(exc)
    elif action == "repeat_peek_without_cache":
        seq = lib.seekable(range(4), maxlen=0)
        state["retained"] = seq.peek() == seq.peek() == 0 and list(seq) == list(range(4))
    elif action == "reverse_prefix":
        source = iter(range(20))
        seq = lib.peekable(source)
        state["bounded"] = seq[3::-1] == [3, 2, 1, 0] and next(source, None) == 4
    else:
        return "error", "unknown scenario"
    return "applied", None


serve(reset, step, lambda: state)

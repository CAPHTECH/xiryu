"""Follow-up probes written AFTER unblinding. Never score them as predictions."""
from enum import IntEnum
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from transitions import Machine, MachineError

if not Path(sys.modules["transitions.core"].__file__).resolve().is_relative_to(Path.cwd()):
    raise RuntimeError("wrong implementation")


class Mark(IntEnum):
    ZERO = 0
    ONE = 1


class Interrupt(BaseException):
    pass


class Item:
    pass


def fail():
    raise Interrupt


def observe():
    m = Machine(states=Mark, initial=Mark.ONE, auto_transitions=False)
    m.add_transition("go", Mark.ONE, Mark.ZERO)
    m.go()
    yield "zero", m.state.name

    log = []
    m = Machine(states=["A", "B"], initial="B", finalize_event=lambda: log.append("final"))
    m.add_transition("go", "A", "B")
    try:
        m.go()
    except MachineError:
        yield "invalid", log
    else:
        raise ValueError("missing MachineError")

    m = Machine(states=["A", "B"], initial="A", queued=True)
    m.add_transition("first", "A", "B", before=fail)
    m.add_transition("second", "A", "B")
    try:
        m.first()
    except Interrupt:
        m.second()
        yield "queue", m.state
    else:
        raise ValueError("missing interrupt")

    a, b = Item(), Item()
    m = Machine(model=a, states=["A", "B", "C"], initial="A", ignore_invalid_triggers=True)
    m.add_model(b, initial="B")
    m.add_transition("go", "B", "C")
    yield "dispatch", [m.dispatch("go"), a.state, b.state]


print(json.dumps(dict(observe())))

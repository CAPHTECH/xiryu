"""One isolated snapshot. Compare actual Machine effects per step, including callback order."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from transitions import Machine
from transitions.core import MachineError

if not Path(sys.modules["transitions.core"].__file__).resolve().is_relative_to(Path.cwd()):
    raise RuntimeError("wrong implementation")


class Stop(Exception):
    pass


def trial(word, witness):
    log = []

    def record(label, raises=False):
        def callback():
            log.append(label)
            if raises:
                raise Stop
            return label != "condition"
        return callback

    states = [dict(name=s, on_enter=record("enter"), on_exit=record("exit")) for s in "AB"]
    machine = Machine(states=states, initial="A", auto_transitions=False,
                      prepare_event=record("event"), finalize_event=record("final"))
    for c, dest in zip("FGIRCEL", ("B", "A", None, "=", "B", "B", "A")):
        machine.add_transition(c, {"F": "A", "G": "B"}.get(c, ["A","B"]), dest,
                               prepare=record("prepare"), before=record("before", c == "E"),
                               after=record("after", c == "L"),
                               conditions=record("condition") if c == "C" else None)
    state = "A"
    failures = []
    for step, c in enumerate(word):
        invalid = (state, c) in (("A", "G"), ("B", "F"))
        error = "invalid" if invalid else "raised" if c in "EL" else "blocked" if c == "C" else "ok"
        if witness:
            beta, rejected = witness[step]
            state = "AB"[beta]
            if rejected != (error != "ok"):
                raise ValueError("status oracle disagreement")
        else:
            state = "B" if c == "F" else "A" if c in "GL" else state
        expected = ["event", "prepare"]
        if c == "C":
            expected.append("condition")
        else:
            expected.append("before")
            if c != "E":
                if c != "I":
                    expected.extend(["exit", "enter"])
                expected.append("after")
        expected.append("final")
        log.clear()
        try:
            actual = "ok" if getattr(machine, c)() else "blocked"
        except MachineError:
            actual = "invalid"
        except Stop:
            actual = "raised"
        # Callback applicability to an invalid event is not explicit in this contract.
        if state != machine.state or actual != error or (not invalid and log != expected):
            failures.append([word[:step+1], state, machine.state, error, actual,
                             None if invalid else expected, log.copy()])
            break
    return failures


plans = json.loads(Path(__file__).with_name("plans.json").read_text())
results = {}
for arm in "APX":
    failures = []
    for word in plans[arm]:
        failures.extend(trial(word, plans["witness"][word] if arm == "X" else None))
    results[arm] = failures
print(json.dumps(results))

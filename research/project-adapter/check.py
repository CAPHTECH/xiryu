"""Replay real serial payment conversations against an outer workflow DSFL."""
import json
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"
PAYMENT = ROOT / "examples/conformance/payment"
MODEL = HERE / "session.dsl"
SERIAL = HERE / "serial.dsl"


def record(limit, path):
    """Pass the fixture's JSON lines through unchanged and save both directions."""
    with subprocess.Popen([sys.executable, "-B", PAYMENT / "payment.py", limit],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        with open(path, "wb") as log:
            for request in sys.stdin.buffer:
                child.stdin.write(request)
                child.stdin.flush()
                reply = child.stdout.readline()
                if not reply:
                    raise ValueError("missing payment response")
                log.write(request + reply)
                sys.stdout.buffer.write(reply)
                sys.stdout.buffer.flush()
        child.stdin.close()
        if child.stdout.read() or child.wait():
            raise ValueError("unexpected output or exit from payment service")


def invoke(code, *args):
    proc = subprocess.run([CLI, *args, "--json"], cwd=ROOT, capture_output=True, timeout=45)
    if proc.returncode != code:
        raise ValueError((proc.returncode, proc.stdout[-500:], proc.stderr[-500:]))
    return json.loads(proc.stdout)


def observe(folder, limit):
    log = folder / f"wire-{limit}"
    cmd = shlex.join([sys.executable, "-B", str(Path(__file__).resolve()), "record", str(limit), str(log)])
    code = 0 if limit == 2 else 1
    report = invoke(code, "conformance", "--domain", "workflow",
                    "examples/api/payment_v2_design.dsl", "examples/api/payment_diff_obs.toml",
                    "--cmd", cmd, "--plan", PAYMENT / "plan.json", "--check-properties")
    if report["exit_code"] != code:
        raise ValueError("process and report disagree")
    rows = report["plan"]["results"]
    statuses = [r["status"] for r in rows]
    if code == 1:
        if (statuses != ["CONFORMANCE_VIOLATED", "NOT_RUN"]
                or report["violation"]["reason_code"] != "ENABLED_REJECTED"):
            raise ValueError(report)
    elif statuses != ["PASS", "PASS"]:
        raise ValueError(report)

    cases = json.loads((PAYMENT / "plan.json").read_bytes())["cases"]
    events, serial = [], []
    resets = pos = 0
    initial = previous = None
    lines = iter(map(json.loads, log.read_bytes().splitlines()))
    for request, reply in zip(lines, lines, strict=True):
        op = request["op"]
        if op == "handshake":
            if request["protocol"] != "xiryu-stdio/v1" or reply["protocol"] != request["protocol"]:
                raise ValueError("wrong protocol")
            events.append("handshake")
            serial.append("handshake")
        elif op == "reset":
            resets += 1
            pos = 0
            previous = reply["state"]
            if resets == 1:
                initial = previous
            if previous != initial:
                raise ValueError("different reset snapshot")
            serial.append("reset_first" if resets == 1 else "reset_next")
            events.append({1: "first_reset", 2: "second_reset"}[resets])
        elif op == "step" and resets:
            if request["action"] != cases[resets - 1]["steps"][pos]["action"]:
                raise ValueError("wrong action order")
            pos += 1
            if reply["outcome"] == "rejected":
                if reply["state"] != previous:
                    raise ValueError("rejection changed payment snapshot")
                serial.append("required_rejection" if cases[resets - 1]["purpose"] == "required_path"
                              else "allowed_rejection")
                events.append("reject_required" if resets == 1 else "reject_probe")
            elif reply["outcome"] == "applied":
                serial.append("apply")
                events.append("apply_first" if resets == 1 else "apply_second")
            else:
                raise ValueError(reply)
            previous = reply["state"]
            if pos == len(cases[resets - 1]["steps"]) and rows[resets - 1]["status"] == "PASS":
                serial.append("case_pass")
        else:
            raise ValueError(request)
    events.append({"CONFORMS": "report_success", "CONFORMANCE_VIOLATED": "report_failure"}[report["status"]])
    serial.append(events[-1])
    return events, serial


def sequence(events, expected, model=MODEL):
    result = invoke(0 if expected == "SATISFIED" else 1, "capability", "--domain", "workflow",
                    model, "--capability", " -> ".join(events))
    if result["status"] != expected:
        raise ValueError(result)
    return result["status"]


def main():
    for model in (SERIAL, MODEL):
        checked, = invoke(0, "check", "--domain", "workflow", model)["results"]
        if checked["status"] != "VERIFIED":
            raise ValueError(checked)
        print(model.name, checked["status"], checked["assurance"])
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (normal, serial_ok), (failure, serial_bad) = (observe(folder, limit) for limit in (2, 1))
        for events in (serial_ok, serial_bad):
            print(sequence(events, "SATISFIED", SERIAL), *events)
        for events in (serial_ok[:1] + serial_ok[2:],
                       [e for e in serial_ok if e != "reset_next"],
                       serial_bad[:-1] + ["report_success"]):
            print("serial_control", sequence(events, "UNSATISFIED", SERIAL))
        for events in (normal, failure):
            print(sequence(events, "SATISFIED"), *events)
        moved = normal.copy()
        i = moved.index("second_reset")
        moved[i], moved[i + 1] = moved[i + 1], moved[i]
        false_pass = failure[:-1] + ["report_success"]
        for name, events in (("late_reset", moved), ("false_pass", false_pass)):
            print(name, sequence(events, "UNSATISFIED"))
        weak = folder / "weak.dsl"
        guard = "by runner when not required_failed"
        source = MODEL.read_text()
        if source.count(guard) != 1:
            raise ValueError("unexpected guard")
        weak.write_text(source.replace(guard, "by runner"))
        bad, = invoke(1, "check", "--domain", "workflow", weak)["results"]
        path = [c["transition"] for c in bad["witness"]["changes"]]
        if bad["status"] != "VIOLATION" or path != false_pass:
            raise ValueError(bad)
        print("without_guard", bad["status"], *path)


if __name__ == "__main__":
    if sys.argv[1:2] == ["record"]:
        record(*sys.argv[2:])
    else:
        main()

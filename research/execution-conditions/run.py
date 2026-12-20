"""Exercise one controlled schedule per case and retain actual histories."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from threading import Barrier, Lock

here = Path(__file__).resolve().parent
root = here.parents[1]
sys.path.insert(0, str(root/"scripts"))
from dsfl_plan import CLI


def history(order, parallel=False, lost=False):
    state = {"counter": 0, "closed": False}
    events = [dict(seq=0, state=state.copy())]
    barrier, lock = Barrier(2, timeout=5), Lock()
    seq = iter(range(1, 5))

    def inc(key):
        with lock:
            start = next(seq)
            old = state["counter"]
        if parallel:
            barrier.wait()
        with lock:
            state["counter"] = (old if lost else state["counter"]) + 1
            events.append(dict(id=key, action="inc", start_seq=start, end_seq=next(seq),
                               response=dict(value=state["counter"])))

    if parallel:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(inc, order))
    else:
        for key in order:
            inc(key)
    return [events[0], *sorted(events[1:], key=lambda r: r["start_seq"]), dict(seq=5, state=state)]


def run():
    results = {}
    with tempfile.TemporaryDirectory() as td:
        path = Path(td)/"trial"
        scenarios = [("before_expiry", "ok"), ("at_expiry", "ok"), ("after_expiry", "ok"),
                            ("before", "ok"), ("after", "ok"), ("redelivery", "ok"),
                            ("at_expiry", "late"), ("after", "lost"), ("redelivery", "duplicate"), ("before_expiry", "late")]
        controls = [(n, f, "model.dsl", "obs.toml", n+"/"+f) for n, f in scenarios]
        for fault in ("ok", "late"):
            controls.extend([("at_expiry", fault, "model.dsl", "hidden.toml", "hidden/"+fault),
                             ("at_expiry", fault, "permissive.dsl", "obs.toml", "permissive/"+fault)])
        for name, fault, model, obs, label in controls:
            case = dict(id=name, purpose="strict_probe", steps=[dict(action=name)])
            path.write_text(json.dumps(dict(schema="xiryu-test-plan/v1", domain="protocol", cases=[case])))
            cmd = shlex.join([sys.executable, "-B", str(here/"driver.py"), fault])
            proc = subprocess.run([CLI, "conformance", "--domain", "protocol", here/model,
                                   here/obs, "--plan", path, "--cmd", cmd, "--check-properties",
                                   "--json"], capture_output=True, timeout=30)
            if proc.returncode not in (0, 1):
                raise ValueError(proc.stderr[-500:])
            doc = json.loads(proc.stdout)
            results[label] = dict(status=doc["status"], exit=proc.returncode,
                                           reason=(doc.get("violation") or {}).get("reason_code"))
        d = root/"examples/trace_refine"
        for name, order, parallel, lost in [("ab", "ab", False, False), ("ba", "ba", False, False),
                                            ("parallel", "ab", True, False), ("lost", "ab", True, True)]:
            events = history(order, parallel, lost)
            path.write_text("".join(json.dumps(e)+"\n" for e in events))
            proc = subprocess.run([CLI, "trace", "refine", "--concurrent", "--jsonl",
                                   d/"counter.xry", d/"obs_counter.toml", path],
                                  capture_output=True, text=True, timeout=30)
            status = next((s.split()[2] for s in proc.stdout.splitlines()
                           if s.startswith("[trace] Result: ")), "unknown")
            results[name] = dict(status=status, exit=proc.returncode, events=events)
    handshake = subprocess.run([sys.executable, "-B", here/"driver.py", "ok"],
                               input='{"op":"handshake"}\n', capture_output=True, text=True,
                               check=True, timeout=10)
    advertised = json.loads(handshake.stdout)
    status = "unsupported" if advertised.get("parallel") is False else "unmeasured"
    results["stdio_parallel"] = dict(status=status, handshake=advertised)
    return results


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))

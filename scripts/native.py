"""The built `xiryu` as the review tools use it. It alone reads models and plans."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLI = ROOT / "xiryu-forge-rs" / "target" / "release" / ("xiryu.exe" if os.name == "nt" else "xiryu")
CLI = Path(os.environ.get("XIRYU_TEST_CLI") or DEFAULT_CLI)
SCHEMA = "xiryu-test-plan/v1"
MAX_CASES = 10_000
MAX_DEPTH = 1_000


def read(path):
    try:
        return Path(path).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def loads(text, where):
    """JSON without duplicate keys, NaN or infinities."""
    def pairs(items):
        doc = dict(items)
        if len(doc) != len(items):
            raise ValueError("duplicate key")
        return doc

    def constant(name):
        raise ValueError(f"{name} is not JSON")

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{where}: invalid JSON ({exc})") from exc


def plan_tool(mode, *args):
    proc = subprocess.run([CLI, "test", "plan", mode, *args], capture_output=True)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace").strip().removeprefix("[xiryu] ERROR: "))
    return json.loads(proc.stdout)


class Model:
    """Names, roles, written variables and input digests. States are indexes into `states`."""

    def __init__(self, args, plan=None):
        self.query = ["--domain", args.domain, args.spec, args.obs]
        doc = plan_tool("inspect", *self.query, *(["--plan", plan] if plan else []))
        self.inputs, self.mode, self.steps = doc["inputs"], doc["mode"], doc["steps"]
        self.variables, self.hidden = set(doc["variables"]), set(doc["hidden"])
        self.roles = {a["name"]: a["role"] for a in doc["actions"]}
        self.writes = {a["name"]: set(a["writes"]) for a in doc["actions"]}
        self.plan = doc.get("plan")

    def explore(self):
        """Load every state and transition. False if there are more than 1024 state assignments."""
        graph = plan_tool("inspect", *self.query, "--graph")["graph"]
        if graph is None:
            return False
        self.states, self.initial = graph["states"], graph["initial"]
        self.next = [dict(zip(self.roles, row)) for row in graph["successors"]]
        return True


def generate(args):
    """The plan of `test plan generate`. Exits like it if there is none, after its diagnostics."""
    more = ["--boundaries", args.boundaries] if args.boundaries else []
    proc = subprocess.run([CLI, "test", "plan", "generate", "--domain", args.domain, "--req", args.req,
                           *more, args.spec, args.obs], stdout=subprocess.PIPE)
    if proc.returncode:
        raise SystemExit(proc.returncode)
    return json.loads(proc.stdout)


def failure(report):
    """What makes two failures the same, including the forbidden conditions observed."""
    v = report.get("violation")
    if report.get("status") != "CONFORMANCE_VIOLATED" or not v or v["episode"] is None:
        raise ValueError("expected a single-episode implementation violation")
    key = v["reason_code"], v["log"][-1].get("action"), v["observed"], v["prev_belief_sample"]
    if v["reason_code"] == "FORBID_REACHED":
        row = report["plan"]["results"][v["episode"]]["observations"][-1]
        return (*key, row["forbids"], row["state"])
    return key


def write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return path


def drive(args, cmd, path, obs):
    """The conformance report of a plan."""
    proc = subprocess.run([CLI, "conformance", "--domain", args.domain, args.spec, obs, "--plan", path, "--cmd", cmd,
                           "--check-properties", "--timeout", str(args.timeout), "--json"], capture_output=True)
    if proc.returncode == 2:
        raise ValueError(f"conformance failed for {path.name}; check driver, timeout and inputs")
    return json.loads(proc.stdout)


def evidence(report):
    """The verdict and the request it stopped at."""
    result = {"status": report["status"]}
    v = report.get("violation")
    if v:
        result.update(reason=v["reason_code"], step=v["step"])
        if v["episode"] is not None:
            case = report["plan"]["document"]["cases"][v["episode"]]
            result.update(case=case["id"], requirement=case.get("requirement"),
                          actions=[s["action"] for s in case["steps"][:v["step"]]])
    return result

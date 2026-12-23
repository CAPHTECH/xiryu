"""Run the real xiryu commands for one of the specifications here: `driver.py reports|interrupt|outputs`.

XIRYU_UNDER_TEST names the binary; the default is the release build of this checkout.
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "examples/conformance/payment"))
from stdio_driver import serve

CLI = os.environ.get("XIRYU_UNDER_TEST") or str(ROOT / "xiryu-forge-rs/target/release/xiryu")
EX = ROOT / "examples/conformance"
PAY = EX / "payment"
MODEL = [ROOT / "examples/api/payment_v2_design.dsl", ROOT / "examples/api/payment_diff_obs.toml"]
LIMIT = 20
scratch = tempfile.TemporaryDirectory()
TMP = Path(scratch.name)


def cmd(*words):
    return shlex.join([sys.executable, "-B", *map(str, words)])


def run(*args, cwd=None):
    return subprocess.run([CLI, *map(str, args)], cwd=cwd, capture_output=True, timeout=60, env={**os.environ, "XIRYU_HOME": str(ROOT)})


class Reports:
    """A passing report for `guide`, a failing one for `extract`, both with the same edit."""

    def __init__(self):
        self.texts = {}
        for name, limit in (("pass", []), ("fail", [1])):
            path = TMP / f"{name}.json"
            run("conformance", "--domain", "workflow", *MODEL, "--plan", PAY / "plan.json", "--cmd", cmd(PAY / "payment.py", *limit),
                "--json-out", path)
            self.texts[name] = path.read_text(encoding="utf-8")
        self.runs = 0

    def reset(self):
        self.report, self.answer = "genuine", "none"

    def snapshot(self):
        return dict(report=self.report, answer=self.answer)

    def edited(self, name):
        text = self.texts[name]
        doc = json.loads(text)
        row = doc["plan"]["results"][0]["observations"][1]
        match self.report:
            case "genuine":
                return text
            case "wrong_status":
                doc["status"] = "CONFORMANCE_VIOLATED" if name == "pass" else "CONFORMS"
            case "wrong_exit":
                doc["exit_code"] = 3
            case "other_schema":
                doc["schema"] = "xiryu-conformance/v2"
            case "other_plan":
                doc["plan"]["sha256"] = "0" * 64
            case "repeated_key":
                return text.rstrip()[:-1] + ', "status": "%s"}' % doc["status"]
            case "missing_state":
                del row["state"]
            case "missing_candidates":
                del row["candidates"]
            case "truncated":
                return text[:len(text) // 2]
            case "extra_field":
                doc["later_addition"] = 1
            case "other_version":
                doc["plan"]["version"] = "0.0.1"
        return json.dumps(doc)

    def step(self, action):
        edits = dict(edit_status="wrong_status", edit_exit="wrong_exit", edit_schema="other_schema", edit_plan="other_plan",
                     edit_repeat="repeated_key", edit_state="missing_state", edit_candidates="missing_candidates",
                     edit_cut="truncated", edit_extra="extra_field", edit_version="other_version")
        if self.answer != "none" or (action in edits and self.report != "genuine"):
            return "rejected", None
        if action in edits:
            self.report = edits[action]
            return "applied", None
        self.runs += 1
        path = TMP / "report.json"
        path.write_text(self.edited("pass" if action in ("guide", "analyze") else "fail"), encoding="utf-8")
        guide = ["test", "plan", "guide", "--domain", "workflow", PAY / "plan.json", *MODEL, "--max-steps", 99, "--report", path]
        p = run(*dict(guide=guide, analyze=[*guide, "--analysis-out", TMP / f"analysis{self.runs}"], extract=["test", "plan", "extract", path],
                      minimize=["test", "plan", "minimize", path, *MODEL, "--cmd", cmd(PAY / "payment.py", 1)])[action])
        self.answer = {0: "accepted", 2: "refused"}[p.returncode]
        return "applied", None


# Waits at each moment until the next file exists, and says that it got there.
GATED = """import json, os, sys, time
folder = sys.argv[1]
def at(moment):
    with open(os.path.join(folder, "pid"), "w") as f: f.write(str(os.getpid()))
    open(os.path.join(folder, "at_" + moment), "w").close()
    while not os.path.exists(os.path.join(folder, "after_" + moment)): time.sleep(.005)
at("start")
answers = dict(handshake={"protocol": "xiryu-stdio/v1"}, reset={"state": {"x": 0}}, step={"outcome": "applied", "state": {"x": 0}})
for line in sys.stdin:
    op = json.loads(line)["op"]
    at(op)
    print(json.dumps(answers[op]), flush=True)
at("closing")
"""
MOMENTS = ["start", "handshake", "reset", "step", "closing", "writing"]


class Interrupt:
    def __init__(self):
        self.process, self.count = None, 0
        (TMP / "target.py").write_text(GATED, encoding="utf-8")
        (TMP / "s.xry").write_text("mode bmc\nsteps 1\nint x 0..1\ninit x == 0\naction a: true => next.x == x\nforbid false\n", encoding="utf-8")
        (TMP / "o.toml").write_text('schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n', encoding="utf-8")

    def reset(self):
        if self.process:
            self.process.kill()
            self.process.wait()
            for moment in MOMENTS:
                (self.folder / f"after_{moment}").touch()
            os.close(self.reader)
        self.process, self.phase, self.exit = None, "idle", "none"
        self.count += 1
        self.folder = TMP / f"run{self.count}"
        (self.folder / "tmp").mkdir(parents=True)
        (self.folder / "report.json").write_text("old", encoding="utf-8")

    def snapshot(self):
        text = (self.folder / "report.json").read_text(encoding="utf-8")
        try:
            report = "old" if text == "old" else {"CONFORMS": "own"}[json.loads(text)["status"]]
        except (ValueError, KeyError):
            report = "broken"
        return dict(phase=self.phase, exit=self.exit, report=report, child=self.alive(), folder=any((self.folder / "tmp").iterdir()))

    def alive(self):
        try:
            stat = Path("/proc", (self.folder / "pid").read_text(), "stat")
            if stat.parents[1].joinpath("self").exists():
                return stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
            os.kill(int(stat.parent.name), 0)
            return True
        except (OSError, ValueError):
            return False

    def wait(self, reached):
        end = time.monotonic() + LIMIT
        while not reached():
            if time.monotonic() > end:
                raise TimeoutError(f"{self.phase}: not reached")
            time.sleep(.005)

    def step(self, action):
        following = dict(launch="start", shake="handshake", begin="reset", act="step", close="closing", write="writing")
        if action == "stop":
            if self.phase in ("idle", "stopped"):
                return "rejected", None
            self.process.send_signal(signal.SIGTERM)
            try:
                self.exit = "by_signal" if self.process.wait(LIMIT / 4) == -signal.SIGTERM else "other"
                self.phase = "stopped"
            except subprocess.TimeoutExpired:
                return "error", "still running after SIGTERM"
            end = time.monotonic() + 1
            while self.alive() and time.monotonic() < end:
                time.sleep(.005)
            return "applied", None
        moment = following[action]
        if self.phase != ("idle" if moment == "start" else MOMENTS[MOMENTS.index(moment) - 1]):
            return "rejected", None
        if moment == "start":
            # The output goes to a full pipe, so that the command cannot end by itself.
            self.reader, full = os.pipe()
            os.set_blocking(full, False)
            try:
                while True:
                    os.write(full, b" " * 1024)
            except BlockingIOError:
                os.set_blocking(full, True)
            self.process = subprocess.Popen(
                [CLI, "conformance", "s.xry", "o.toml", "--episodes", "1", "--depth", "1", "--parallel-rate", "0", "--timeout", "60",
                 "--cmd", cmd(TMP / "target.py", self.folder), "--json-out", self.folder / "report.json"],
                cwd=TMP, env={**os.environ, "TMPDIR": str(self.folder / "tmp")}, stdout=full, stderr=subprocess.DEVNULL)
            os.close(full)
        else:
            (self.folder / f"after_{self.phase}").touch()
        if moment == "writing":
            self.wait(lambda: self.snapshot()["report"] == "own")
        else:
            self.wait((self.folder / f"at_{moment}").exists)
        self.phase = moment
        return "applied", None


class Outputs:
    count = 0

    def reset(self):
        Outputs.count += 1
        self.folder = TMP / f"out{self.count}"
        self.folder.mkdir()
        shutil.copy(EX / "obs.toml", self.folder / "o.toml")
        (self.folder / "log.jsonl").write_text(LOG, encoding="utf-8")
        self.path, self.target, self.exit = self.folder / "result", "fresh", "none"
        self.fill("s.xry", (EX / "booking.xry").read_bytes())

    def fill(self, name, data):
        """The file that the command reads. An existing one keeps its links."""
        self.read, self.input = self.folder / name, data
        self.read.write_bytes(data)

    def snapshot(self):
        if not self.path.exists():
            content = "absent"
        else:
            data = self.path.read_bytes()
            content = "old" if data == b"old" else "input" if data == self.input else "own"
        return dict(target=self.target, file=content, exit=self.exit)

    def step(self, action):
        moves = dict(to_old="old_report", to_spec="spec", to_link="linked_spec", to_hard_link="hard_linked_spec",
                     to_included="included", to_deeper="included_deeper", to_broken="included_by_a_broken_spec")
        if self.exit != "none" or (action in moves and self.target != "fresh"):
            return "rejected", None
        if action in moves:
            self.target = moves[action]
            match action:
                case "to_old":
                    self.path.write_bytes(b"old")
                case "to_spec":
                    self.path = self.folder / "s.xry"
                case "to_link":
                    self.path.symlink_to("s.xry")
                case "to_hard_link":
                    os.link(self.folder / "s.xry", self.path)
                case _:
                    inner = "between.xry" if action == "to_deeper" else "part.xry"
                    (self.folder / "s.xry").write_text(("not a line\n" if action == "to_broken" else "") + f"include {inner}  # shared\n")
                    (self.folder / "between.xry").write_text("include part.xry\n")
                    self.fill("part.xry", self.input)
                    self.path = self.read
            return "applied", None
        refine = ROOT / "examples/trace_refine"
        kinds = dict(guard=("compose.yml", ROOT / "examples/guard/compose_unsafe/compose.yml"), sql_extract=("1.sql", SQL),
                     extract=("compose.yml", ROOT / "examples/guard/compose_unsafe/compose.yml"), forge=("", "# Requirements\n"),
                     refine_trace=("", refine / "approval.xry"))
        given = "s.xry"
        if action in kinds:
            name, data = kinds[action]
            name = name if name and self.target == "included" else self.read.name
            self.fill(name, data.encode() if isinstance(data, str) else data.read_bytes())
            if self.target == "included":
                self.path = self.read
                # The command finds the file in its folder.
                given = "." if name != "part.xry" else given
        good, model, out = cmd(EX / "booking_impl.py", "correct"), ["s.xry", "o.toml"], self.path.name
        code = run(*dict(
            conformance=["conformance", *model, "--cmd", good, "--json-out", out],
            contracts=["conformance", "--export-contracts", out, "s.xry"],
            distinguish=["distinguish", *model, "--mutant", "M1", "--json-out", out],
            replay_log=["distinguish", *model, "--mutant", "M1", "--cmd", good, "--trace-out", out],
            check=["check", "s.xry", "--json-out", out],
            meta=["meta", "s.xry", "--json-out", out],
            guard=["guard", "compose", given, "--json-out", out],
            refine_trace=["trace", "refine", "s.xry", refine / "obs.toml", refine / "good.json", "--json-out", out],
            extract=["domain", "extract", "compose", given, "-o", out],
            sql_extract=["domain", "sql-extract", "--dialect", "postgres", given, "-o", out],
            forge=["forge", given, "-o", out, "--llm-cmd", cmd("-c", f"print({FORGED!r})")],
            trace_check=["trace", "check", "--jsonl", "s.xry", "log.jsonl", "--json-out", out],
            failing_run=["conformance", *model, "--cmd", cmd("-c", "raise SystemExit(1)"), "--json-out", out])[action], cwd=self.folder).returncode
        self.exit = "refused" if code == 2 else "done"
        return "applied", None


SQL = "CREATE TABLE u (id INT PRIMARY KEY);\n"
FORGED = "mode bmc\nsteps 1\nvar x\ninit not x\naction a: true => next.x\nforbid false\n"
LOG = '{"state": {"seats": 3, "open": true}}\n'

if __name__ == "__main__":
    area = dict(reports=Reports, interrupt=Interrupt, outputs=Outputs)[sys.argv[1]]()
    serve(area.reset, area.step, area.snapshot)
    if sys.argv[1] == "interrupt":
        area.reset()

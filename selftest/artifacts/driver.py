"""Run the real xiryu commands for one of the specifications here: `driver.py reports|interrupt|outputs|programs`.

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


# Says who it is and stays. As `sitecustomize` it takes the place of the Python part of xiryu.
STAYS = """import os, signal, sys, time
if __name__ == "__main__" or any(a.endswith("delegate.py") for a in sys.orig_argv):
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    with open(os.environ["PID_FILE"] + ".new", "w") as f: f.write(str(os.getpid()))
    os.replace(os.environ["PID_FILE"] + ".new", os.environ["PID_FILE"])
    time.sleep(60)
"""
WINDOWS = os.name == "nt"


class Programs:
    def __init__(self):
        self.process, self.count = None, 0
        names = [f"n{i}" for i in range(7)]
        (TMP / "large.dsl").write_text("\n".join([
            "mode bmc", "steps 1", *(f"int {n} 0..9" for n in names), "init " + " and ".join(f"{n} == 0" for n in names),
            *(f"action a_{n}: {n} < 9 => next.{n} == {n} + 1" for n in names), "forbid false"]), encoding="utf-8")
        (TMP / "r.md").write_text("# Requirements\n", encoding="utf-8")
        (TMP / "site").mkdir()
        self.stays = TMP / "stays.py"
        for path in (self.stays, TMP / "site/sitecustomize.py"):
            path.write_text(STAYS, encoding="utf-8")
        self.solver = TMP / ("solver.cmd" if WINDOWS else "solver")
        self.solver.write_text(f'@"{sys.executable}" "{self.stays}"\n' if WINDOWS else f"#!/bin/sh\nexec {cmd(self.stays)}\n")
        self.solver.chmod(0o755)

    def reset(self):
        if self.process:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            if self.alive():
                os.kill(int(self.pid.read_text()), signal.SIGTERM if WINDOWS else signal.SIGKILL)
        self.process, self.command, self.end = None, "none", "none"
        self.count += 1
        self.folder = TMP / f"run{self.count}"
        (self.folder / "tmp").mkdir(parents=True)
        self.pid = self.folder / "pid"

    def snapshot(self):
        return dict(system="windows" if WINDOWS else "posix", command=self.command, end=self.end, program=self.alive(),
                    folder=any((self.folder / "tmp").iterdir()))

    def alive(self):
        if not self.pid.exists():
            return False
        pid = int(self.pid.read_text())
        if WINDOWS:
            import ctypes
            kernel = ctypes.WinDLL("kernel32")
            kernel.OpenProcess.restype = ctypes.c_void_p
            handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return False
            running = kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0x102  # WAIT_TIMEOUT
            kernel.CloseHandle(ctypes.c_void_p(handle))
            return running
        # A dead process whose new parent has not collected it yet does not run.
        shown = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(shown) and not shown.startswith("Z")

    def step(self, action):
        if action.startswith("run_"):
            if self.command != "none":
                return "rejected", None
            self.start(action[4:])
            return "applied", None
        if self.command == "none" or self.end != "none":
            return "rejected", None
        if action == "force":
            self.process.kill()
        else:
            self.process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else
                                     dict(interrupt=signal.SIGINT, stop=signal.SIGTERM, hang_up=signal.SIGHUP)[action])
        try:
            code = self.process.wait(LIMIT / 4)
        except subprocess.TimeoutExpired:
            return "error", f"still running after {action}"
        if code >= 0 and (code == 0 or not WINDOWS):
            return "error", f"exit {code} after {action}"
        self.end = "forced" if action == "force" else "by_request"
        until = time.monotonic() + 1
        while self.alive() and time.monotonic() < until:
            time.sleep(.02)
        return "applied", None

    def start(self, command):
        model, names = [EX / "booking.xry", EX / "obs.toml"], ",".join(f"a_n{i}" for i in range(7))
        args = dict(implementation=["conformance", *model, "--cmd", cmd(self.stays), "--timeout", "60"],
                    python=["trace", "refine", "--concurrent", *model, model[0]], solver=["check", model[0]],
                    llm=["forge", TMP / "r.md", "-o", self.folder / "o.xry", "--llm-cmd", cmd(self.stays)],
                    search=["ambiguity", "--domain", "protocol", "--input-actions", names, "--observe", "n0", "--depth", "60",
                            "--max-states", "9000000", TMP / "large.dsl"])[command]
        temporary = str(self.folder / "tmp")
        env = {**os.environ, "XIRYU_HOME": str(ROOT), "PID_FILE": str(self.pid), "TMPDIR": temporary, "TEMP": temporary, "TMP": temporary}
        if command == "solver":
            env["XIRYU_CADICAL"] = str(self.solver)
        if command == "python":
            env["PYTHONPATH"] = str(TMP / "site")
        # A group of its own, so that Ctrl-Break reaches nothing else. A shell may have ignored Ctrl-C for its background jobs.
        own = dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if WINDOWS else dict(
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.process = subprocess.Popen([CLI, *map(str, args)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, **own)
        until = time.monotonic() + (.5 if command == "search" else LIMIT)
        while not self.pid.exists() and time.monotonic() < until and self.process.poll() is None:
            time.sleep(.01)
        if command != "search" and not self.pid.exists():
            raise RuntimeError(f"{command}: the program did not start (exit {self.process.poll()})")
        self.command = command


SQL = "CREATE TABLE u (id INT PRIMARY KEY);\n"
FORGED = "mode bmc\nsteps 1\nvar x\ninit not x\naction a: true => next.x\nforbid false\n"
LOG = '{"state": {"seats": 3, "open": true}}\n'

if __name__ == "__main__":
    area = dict(reports=Reports, interrupt=Interrupt, outputs=Outputs, programs=Programs)[sys.argv[1]]()
    serve(area.reset, area.step, area.snapshot)
    if sys.argv[1] in ("interrupt", "programs"):
        area.reset()

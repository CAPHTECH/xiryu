"""`xiryu trace check --domain`: full states of a declarative spec, in the names of its domain."""
import json
import os
from itertools import product
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

from helpers import REPO, make_python_exe
from native_cli import native_xiryu

APPROVAL = REPO / "examples/trace_refine/approval.dsl"
TENANTS = REPO / "examples/api/multitenant_bola_unsafe.dsl"
ORDER = REPO / "examples/declarative/order_flow.toml", REPO / "examples/declarative/order_unsafe.dsl"
LOGS = REPO / "examples/trace_check"

DSL = """mode bmc
steps 3
int n 0..3
enum e = a | b
var ok
init n == 0 and e == a and ok
assume n < 3 or ok
action up: n < 3 => next.n == n + 1
action flip: e == a => next.e == b and not next.ok
#: Two and b together
#: id: two_b
#: ref: REQ-7
forbid n == 2 and e == b
"""
# The same machine, written by hand in other names.
XRY = """mode bmc
steps 3
int cnt 0..3
enum mode_ = x | y
var good
init cnt == 0 and mode_ == x and good
assume cnt < 3 or good
action inc: cnt < 3 => next.cnt == cnt + 1
action turn: mode_ == x => next.mode_ == y and not next.good
forbid cnt == 2 and mode_ == y
"""
TO_XRY = dict(n="cnt", e="mode_", ok="good", a="x", b="y", up="inc", flip="turn")


def run(*args, env=None, **kw):
    kw = {**dict(capture_output=True, text=True, encoding="utf-8", timeout=60), **kw}
    return subprocess.run([str(native_xiryu()), *map(str, args)], env={**os.environ, **(env or {})}, cwd=REPO, **kw)


def log(*steps):
    """JSON lines of (action, state) pairs."""
    return "".join(json.dumps({"state": s, **({"action": a} if a else {})}) + "\n" for a, s in steps)


def st(n, e="a", ok=True):
    return dict(n=n, e=e, ok=ok)


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def write(self, name, text):
        path = self.dir / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def check(self, trace, *flags, spec=None, domain="protocol", form="--jsonl", env=None):
        spec = spec or self.write("spec.dsl", DSL)
        domain = ["--domain", domain] if domain else []
        return run("trace", "check", *domain, *([form] if form else []), *flags, spec, self.write("trace", trace), env=env)

    def refused(self, part, *args, **kw):
        p = self.check(*args, **kw)
        self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
        self.assertIn(part, p.stderr)
        return p

    def failing_solver(self):
        return dict(XIRYU_CADICAL=str(make_python_exe(self.dir, "solver", "sys.exit(3)\n")))

    def refusing_kernel(self):
        return dict(XIRYU_KERNEL=str(make_python_exe(self.dir, "kernel", "if '--protocol' in sys.argv:\n"
                                                     "    print('xiryu-kernel protocol 2')\n    sys.exit(0)\n"
                                                     "sys.stdin.buffer.read()\nprint('REJECTED: test')\nsys.exit(1)\n")))


class Verdicts(Folder):
    def test_examples(self):
        cases = [("state_machine", APPROVAL, "approval_paid", 0, "CONFORMS", None),
                 ("state_machine", APPROVAL, "approval_not_audited", 5, "INVALID_TRACE", 3),
                 (*ORDER, "order_not_reserved", 1, "PROPERTY_VIOLATED", 1)]
        for domain, spec, name, code, status, step in cases:
            with self.subTest(name):
                p = run("trace", "check", "--domain", domain, "--jsonl", "--json", spec, LOGS / f"{name}.jsonl")
                r = json.loads(p.stdout)
                self.assertEqual((p.returncode, r["status"], r["exit_code"]), (code, status, code))
                self.assertEqual(r["invalid_step"] if code == 5 else r["first_bad_step"], step)
                self.assertEqual(r["spec_domain"], str(domain))
                self.assertGreater(r["tv_obligations_checked"], 0)

    def test_same_machine_in_xry(self):
        steps = {
            "conforms": [(None, st(0)), ("up", st(1)), ("up", st(2))],
            "one state": [(None, st(0))],
            "violated": [(None, st(0)), ("flip", st(0, "b", False)), ("up", st(1, "b", False)), ("up", st(2, "b", False))],
            "wrong start": [(None, st(1)), ("up", st(2))],
            "assumption": [(None, st(2)), ("flip", st(2, "b", False)), ("up", st(3, "b", False))],
            "guard": [(None, st(0)), ("flip", st(0, "b", False)), ("flip", st(0, "b", False))],
            "update": [(None, st(0)), ("up", st(2))],
            "variable that must stay": [(None, st(0)), ("up", st(1, "b"))],
            "no action name": [(None, st(0)), (None, st(1))],
            "no such step": [(None, st(0)), (None, st(3))],
            "missing": [(None, dict(n=0, e="a"))],
            "unknown": [(None, dict(st(0), zz=1))],
            "unknown action": [(None, st(0)), ("down", st(0))],
            "wrong type": [(None, st(True))],
            "out of range": [(None, st(7))],
            "unknown value": [(None, st(0, "c"))],
        }
        spec, xry = self.write("s.dsl", DSL), self.write("s.xry", XRY)
        rename = lambda v: TO_XRY.get(v, v) if isinstance(v, str) else v
        for (name, seq), flags in product(steps.items(), [(), ("--no-check-init",), ("--expect-violation",)]):
            with self.subTest(name, flags=flags):
                a = self.check(log(*seq), "--json", *flags, spec=spec)
                other = log(*((rename(x), {rename(k): rename(v) for k, v in s.items()}) for x, s in seq))
                b = self.check(other, "--json", *flags, spec=xry, domain=None)
                self.assertEqual(a.returncode, b.returncode, a.stderr + b.stderr)
                if a.returncode == 2:
                    continue
                a, b = json.loads(a.stdout), json.loads(b.stdout)
                for key in ("status", "reason_code", "invalid_step", "first_bad_step", "action_inference_used", "liveness"):
                    self.assertEqual(a[key], b[key], key)
                self.assertEqual([(rename(s["action"]), s["inferred"]) for s in a["steps"]],
                                 [(s["action"], s["inferred"]) for s in b["steps"]])
                bad = lambda r: [p["positional_id"] for p in r["violated_properties"]]
                self.assertEqual(bad(a), bad(b))
                self.assertEqual(*((r["earlier_violation"] or {}).get("first_bad_step") for r in (a, b)))

    def test_flags_keep_an_invalid_log_invalid(self):
        broken_assumption = log((None, st(3, "a", False)))
        for flags in [("--no-check-init",), ("--expect-violation",), ("--no-check-init", "--expect-violation")]:
            p = self.check(broken_assumption, *flags)
            self.assertEqual(p.returncode, 5, p.stdout)
            self.assertIn("ASSUME_VIOLATED", p.stdout)

    def test_report_shows_the_domain_names_and_the_source_line(self):
        trace = log((None, st(2, "b")))
        r = json.loads(self.check(trace, "--json", "--no-check-init").stdout)
        (p,) = r["violated_properties"]
        self.assertEqual((p["expr"], p["id"], p["doc_label"], p["ref"], p["line"], Path(p["file"]).name),
                         ("n == 2 and e == b", "two_b", "Two and b together", ["REQ-7"], 13, "spec.dsl"))
        self.assertIn("not modeled by the DSFL", r["unmodeled"])
        text = self.check(log((None, st(0)), ("up", st(2)))).stdout
        self.assertIn("does not match `up` effect", text)
        self.assertIn("[trace] Domain: protocol (1-step translation validation passed", text)

    def test_property_lines_of_macros_includes_and_defaults(self):
        self.write("rest.dsl", "\nnever_both x y\nforbid z\n")
        domain = self.write("d.toml", """[domain]
name = "d"
extends = "protocol"
[defaults]
forbids = ["false"]
[properties.never_both]
params = [{ name = "a", type = "flag" }, { name = "b", type = "flag" }]
kind = "forbid"
expr = "{a} and {b}"
""")
        spec = self.write("s.dsl", "mode bmc\nsteps 1\nvar x\nvar y\nvar z\ninit not x\ninclude rest.dsl\n"
                                   "action go: true => next.x\nforbid x and not y\n")
        got = {}
        for state in (dict(x=True, y=True, z=False), dict(x=False, y=False, z=True), dict(x=True, y=False, z=False)):
            p = self.check(log((None, state)), "--json", "--no-check-init", spec=spec, domain=domain)
            self.assertEqual(p.returncode, 1, p.stderr)
            for v in json.loads(p.stdout)["violated_properties"]:
                got[v["positional_id"]] = (Path(v["file"]).name, v["line"], v["expr"])
        self.assertEqual(got, dict(F2=("rest.dsl", 3, "z"), F3=("s.dsl", 9, "x and not y"), F4=("rest.dsl", 2, "never_both x y")))

    def test_violation_before_an_invalid_step(self):
        seq = [(None, st(0)), ("flip", st(0, "b", False)), ("up", st(1, "b", False)), ("up", st(2, "b", False)), ("flip", st(2, "b", False))]
        for flags in ((), ("--expect-violation",)):
            p = self.check(log(*seq), *flags)
            self.assertEqual(p.returncode, 5)
            self.assertIn("[trace] Before that, violated at step 3:\n  F1 [two_b]", p.stdout)
        r = json.loads(self.check(log(*seq), "--json").stdout)
        self.assertEqual((r["first_bad_step"], r["violated_properties"]), (None, []))
        self.assertEqual(r["earlier_violation"]["first_bad_step"], 3)
        self.assertIn("judged only on the steps before it", r["scope"])
        # A violation in or after the invalid step is no part of a run.
        r = json.loads(self.check(log((None, st(0)), ("up", st(2, "b"))), "--json").stdout)
        self.assertEqual((r["status"], r["earlier_violation"]), ("INVALID_TRACE", None))

    def test_json_document_and_report_file(self):
        doc = json.dumps(dict(steps=[dict(state=st(0)), dict(action="up", state=st(1))]))
        out = self.dir / "new/report.json"
        p = self.check(doc, "--json-out", out, form=None)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(out.read_text()), json.loads(self.check(doc, "--json", form=None).stdout))


class Names(Folder):
    def test_shortened_and_repeated_names(self):
        first = dict(state="uninitialized", doc_owner="none", last_reader="none", last_writer="none")
        after = dict(first, state="active", doc_owner="tenant_a")
        kw = dict(spec=TENANTS, domain="workflow")
        self.assertEqual(self.check(log((None, first), ("create_doc by tenant_a", after)), **kw).returncode, 0)
        self.refused("undeclared action 'create_doc'; the spec has 'create_doc by tenant_a', 'create_doc by tenant_b'",
                     log((None, first), ("create_doc", after)), **kw)
        self.refused("'state' and 'wf_state' name the same variable", log((None, dict(first, wf_state="st_active"))), **kw)
        # As in `trace refine --domain`, the emitted names are names too.
        emitted = dict(wf_state="st_uninitialized", rec_doc_owner="u_none", last_reader="none", last_writer="none")
        self.assertEqual(self.check(log((None, emitted), ("act_10_create_doc__tenant_a", after)), **kw).returncode, 0)

    def test_actor_without_the_slot(self):
        spec = self.write("pay.dsl", "mode bmc\nsteps 2\npool nodes 2 { up: bool = false }\n"
                          "action boot(n in nodes): not n.up => next(n.up)\naction boots: true => unchanged(nodes[0].up)\nforbid false\n")
        state = {"nodes[0].up": False, "nodes[1].up": False}
        p = self.refused("the spec has 'boot__0', 'boot__1'", log((None, state), ("boot by ann", state)), spec=spec, domain="cluster")
        self.assertNotIn("boots", p.stderr)

    def test_role_without_users(self):
        created = dict(state="created", inventory_ok=False)
        self.refused("undeclared action 'skip_reserve by customer'; the spec has 'skip_reserve'",
                     log((None, created), ("skip_reserve by customer", dict(created, state="paid"))), spec=ORDER[1], domain=ORDER[0])

    def test_pool_and_map_names(self):
        pool = self.write("p.dsl", "mode bmc\nsteps 2\npool nodes 2 { up: bool = false }\n"
                                   "action boot(n in nodes): not n.up => next(n.up)\nforbid nodes[0].up and nodes[1].up\n")
        state = lambda a, b: {"nodes[0].up": a, "nodes__1__up": b}
        trace = log((None, state(False, False)), ("boot__0", state(True, False)), ("boot__1", state(True, True)))
        self.assertEqual(self.check(trace, spec=pool, domain="cluster").returncode, 1)
        self.refused("the spec has 'boot__0', 'boot__1'",
                     log((None, state(False, False)), ("boot", state(True, False))), spec=pool, domain="cluster")


class Counterexamples(Folder):
    def replay(self, domain, spec, *flags):
        found = run("check", "--domain", domain, *flags, spec)
        self.assertEqual(found.returncode, 1, found.stdout + found.stderr)
        return found.stdout, self.check(found.stdout, "--json", spec=spec, domain=domain, form="--from-cex")

    def test_forms(self):
        live = self.write("live.dsl", "mode ltl\nsteps 4\nenum st = idle | busy\nvar hot\ninit st == idle and not hot\n"
                                      "action go: st == idle => next.st == busy\naction back: st == busy => next.st == idle\n"
                                      "weak_fair go\neventually hot\n")
        maps = self.write("maps.toml", '[domain]\nname = "m"\nextends = "cluster"\n[features]\nmaps = true\n')
        table = self.write("maps.dsl", "mode bmc\nsteps 2\ntype Who = enum(al, bo)\ntype Res = enum(doc, img)\n"
                                       "map owns : Who, Res -> bool = false\nmap cnt : Who -> int 0..2 = 0\n"
                                       "action take(w in cnt): not owns[w, doc] => next.owns[w, doc] and next.cnt[w] == cnt[w] + 1\n"
                                       "forbid owns[al, doc] and owns[bo, doc]\n")
        queue = REPO / "examples/infra/outbox_network_unsafe.dsl"
        for domain, spec in [("workflow", TENANTS), ORDER, ("cluster", queue), ("protocol", live), (maps, table)]:
            for flags in ((), ("--full-trace",)):
                with self.subTest(spec.name, flags=flags):
                    text, p = self.replay(domain, spec, *flags)
                    self.assertEqual(p.returncode, 1, p.stderr + text)
                    r = json.loads(p.stdout)
                    self.assertFalse(r["action_inference_used"])
                    self.assertEqual(r["lasso_loop_start"] is None, "[LOOP START]" not in text)

    def test_found_without_the_explicit_search(self):
        big = self.write("big.dsl", "mode bmc\nsteps 3\n" + "int a 0..5\n" + "".join(f"int v{i} 0..9\n" for i in range(6)) +
                         "init a == 0\naction up: a < 5 => next.a == a + 1\nforbid a == 3\n")
        for flags in ((), ("--full-trace",)):
            text, p = self.replay("protocol", big, *flags)
            self.assertIn("(TV-only; explicit search skipped)", text)
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertEqual(json.loads(p.stdout)["first_bad_step"], 3)
        # Only the output for a DSFL has this note.
        core = "[xiryu] Result: VIOLATION (TV-only; explicit search skipped)\nCounterexample Trace:\nStep 0: cnt==0\n"
        self.refused("expected `[xiryu] Result: VIOLATION`", core, spec=self.write("s.xry", XRY), domain=None, form="--from-cex")

    def test_variables_named_like_a_part_of_the_step(self):
        for name, (decl, first, then) in product(("step", "role", "user", "transition", "loop_start", "action", "variables"),
                                                (("int {} 0..3", "0", "1"), ("enum {} = p | q", "p", "q"))):
            spec = self.write("meta.dsl", f"mode bmc\nsteps 3\n{decl.format(name)}\nint n 0..3\ninit n == 0 and {name} == {first}\n"
                              f"action up: n < 3 => next.n == n + 1 and next.{name} == {then}\nforbid n == 2\n")
            with self.subTest(name, value=first):
                typed = (lambda v: v if v in "pq" else int(v))
                for full in ((), ("--full-trace",)):
                    text, p = self.replay("protocol", spec, *full)
                    self.assertEqual(p.returncode, 1, p.stderr)
                    lines = [x.strip() for x in text.splitlines() if x.startswith("  Step")]
                    end = " true={}" if full else ""
                    self.assertEqual(lines, [f"Step 0: n=0 {name}={first} true={{}}", f"Step 1: --up--> n=1 {name}={then}{end}",
                                             f"Step 2: --up--> n=2{f' {name}={then} true={{}}' if full else ''}"])
                    w = json.loads(run("check", "--json", *full, "--domain", "protocol", spec).stdout)["results"][0]["witness"]
                    self.assertIsNone(w["loop_start"])
                    held = [{name: typed(v)} for v in (first, then, then)]
                    if full:
                        self.assertEqual(w["steps"], [dict(step=i, **({"transition": "up"} if i else {}), n=i, variables=held[i], true=[]) for i in range(3)])
                    else:
                        self.assertEqual(w["initial"], dict(step=0, n=0, variables=held[0], true=[]))
                        self.assertEqual(w["changes"], [dict(step=1, transition="up", set=dict(n=1, variables=held[1])),
                                                        dict(step=2, transition="up", set=dict(n=2))])
        for name in ("step", "role", "user", "transition", "loop_start", "action"):
            spec = self.write("flag.dsl", f"mode bmc\nsteps 2\nvar {name}\ninit not {name}\naction up: true => next.{name}\nforbid {name}\n")
            self.assertEqual(self.replay("protocol", spec)[1].returncode, 1, name)

    def test_loop_with_a_variable_called_loop_start(self):
        spec = self.write("loop.dsl", "mode ltl_complete\nsteps 4\nint loop_start 0..2\ninit loop_start == 0\n"
                          "action up: loop_start < 1 => next.loop_start == loop_start + 1\naction idle: true => true\neventually loop_start == 2\n")
        text, p = self.replay("protocol", spec)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(text.count("[LOOP START]"), 1)

    def test_corrected_spec(self):
        text = run("check", "--domain", "workflow", TENANTS).stdout
        fixed = TENANTS.read_text(encoding="utf-8").replace("active -> active by api_client", "active -> active by api_client when actor == doc_owner")
        p = self.check(text, spec=self.write("fixed.dsl", fixed), domain="workflow", form="--from-cex")
        self.assertEqual(p.returncode, 5, p.stderr)
        self.assertIn("GUARD_FALSE", p.stdout)

    def test_several_fitting_actions_are_looked_up_again(self):
        spec = self.write("two.dsl", "mode bmc\nsteps 1\nvar x\ninit not x\naction p: true => next.x\naction q: not x => next.x\nforbid x\n")
        text, p = self.replay("protocol", spec)
        self.assertIn("--p | q-->", text)
        self.assertEqual((p.returncode, json.loads(p.stdout)["action_inference_used"]), (1, True))

    def test_refused_text(self):
        good = "[xiryu] Result: VIOLATION\nCounterexample (confirmed in domain terms):\n  Step 0: n=0 e=a true={ok}\n  Step 1: --up--> n=1 e=a true={ok}\n"
        self.assertEqual(self.check(good, form="--from-cex").returncode, 0)
        for old, new, part in [
            ("Counterexample (confirmed in domain terms):", "Counterexample Trace:", "expected `Counterexample (confirmed in domain terms):`"),
            ("VIOLATION", "INCONCLUSIVE", "expected `[xiryu] Result: VIOLATION`"),
            ("--up--> ", "", "expected `--transition-->`"),
            ("0: n", "0: --up--> n", "step 0 must not name a transition"),
            ("--up-->", "--down-->", "undeclared action 'down'"),
            ("n=1 ", "", "missing variable 'n'"),
            ("n=1", "zz=1", "undeclared variable"),
            ("n=1", "n=1 n=2", "listed twice"),
            ("n=1", "n=one", "invalid integer"),
            ("n=1", "n=9", "outside 0..3"),
            ("e=a true={ok}\n  Step 1", "e=c true={ok}\n  Step 1", "invalid enum value 'c'"),
            ("n=1 e=a true={ok}", "n=1 e=a", "missing variable 'ok'"),
            ("n=1 e=a true={ok}", "n=1 e=a true={ok, n}", "invalid true flag 'n'"),
            ("n=1 e=a true={ok}", "n=1 e=a true={ok, zz}", "undeclared flag"),
            ("n=1 e=a true={ok}", "n=1 e=a ok=True", "must be listed in `true={...}`"),
            ("n=1 e=a true={ok}", "n=1  e=a true={ok}", "undeclared variable"),
        ]:
            with self.subTest(new):
                self.assertIn(old, good)
                self.refused(part, good.replace(old, new), form="--from-cex")


class SingleStates(Folder):
    """A spec with `steps 0` is about single states."""
    ZERO = DSL.replace("steps 3", "steps 0").replace("init n == 0 and e == a and ok", "init e == b or ok")

    def test_one_state(self):
        zero = self.write("zero.dsl", self.ZERO)
        same = self.write("zero.xry", XRY.replace("steps 3", "steps 0").replace("init cnt == 0 and mode_ == x and good", "init mode_ == y or good"))
        for state, code, status in [(st(0), 0, "CONFORMS"), (st(2, "b"), 1, "PROPERTY_VIOLATED"),
                                    (st(0, "a", False), 5, "INVALID_TRACE"), (st(3, "b", False), 5, "INVALID_TRACE")]:
            with self.subTest(state):
                p = self.check(log((None, state)), "--json", spec=zero)
                r = json.loads(p.stdout)
                self.assertEqual((p.returncode, r["status"], len(r["steps"])), (code, status, 1), p.stderr)
                self.assertGreater(r["tv_obligations_checked"], 0)
                self.assertEqual(code == 1, "REQ-7" in p.stdout)
                xry = {TO_XRY[k]: TO_XRY.get(v, v) for k, v in state.items()}
                self.assertEqual(self.check(log((None, xry)), spec=same, domain=None).returncode, code)

    def test_a_step_has_no_verdict(self):
        zero = self.write("zero.dsl", self.ZERO)
        why = "the spec has `steps 0`, so only a trace of one state can be checked, and this one has 2"
        # The first state alone breaks a property. The answer must still not be about a part of the log.
        for first in (st(0), st(2, "b")):
            for action in ("up", None):
                self.refused(why, log((None, first), (action, st(first["n"] + 1, first["e"]))), spec=zero)
        cex = run("check", "--domain", "protocol", self.write("s.dsl", DSL + "forbid n == 1\n")).stdout
        self.refused(why, cex, spec=zero, form="--from-cex")
        self.refused("loop_start", json.dumps(dict(steps=[dict(state=st(0))], loop_start=0)), spec=zero, form=None)

    def test_counterexamples_of_check(self):
        for name in ("k8s_policy_unsafe", "tf_split_sg_policy"):
            spec = REPO / f"examples/infra/{name}.dsl"
            for full in ([], ["--full-trace"]):
                with self.subTest(name, full=full):
                    cex = run("check", "--domain", "config_policy", *full, spec)
                    self.assertEqual(cex.returncode, 1, cex.stderr)
                    p = self.check(cex.stdout, spec=spec, domain="config_policy", form="--from-cex")
                    self.assertEqual(p.returncode, 1, p.stderr)

    def test_transitions_do_not_matter(self):
        # With a step this spec is an error, see `TransWithoutAction`. `check` gives a verdict for a single state.
        spec = self.write("trans.dsl", "mode bmc\nsteps 0\nint n 0..3\ninit n == 0\ntrans next.n == n + 1\nforbid n == 0\n")
        self.assertEqual(run("check", "--domain", "protocol", spec).returncode, 1)
        self.assertEqual(self.check(log((None, dict(n=0))), spec=spec).returncode, 1)
        self.refused("only a trace of one state", log((None, dict(n=0)), (None, dict(n=1))), spec=spec)


class NoVerdict(Folder):
    GOOD = log((None, st(0)), ("up", st(1)))

    def test_unsupported_input(self):
        zero = self.write("zero.dsl", DSL.replace("steps 3", "steps 0"))
        self.refused("only a trace of one state can be checked, and this one has 2", self.GOOD, spec=zero)
        self.refused("supports declarative .toml DSFLs", self.GOOD, domain="sql_migration")
        self.refused("SPEC ERROR", self.GOOD, spec=self.write("bad.dsl", DSL + "nonsense\n"))
        self.refused("ANNOTATION ERROR", self.GOOD, spec=self.write("note.dsl", DSL + "#: id: x\n"))

    def test_translation_without_a_pass(self):
        zero = self.write("zero.dsl", DSL.replace("steps 3", "steps 0"))
        self.refused("CaDiCaL exited with code 3", self.GOOD, env=self.failing_solver())
        for spec in (None, zero):
            p = self.refused("did not complete", self.GOOD, spec=spec, env=self.refusing_kernel())
            self.assertIn("rejected the DRAT certificate", p.stderr)
            self.assertNotIn("MISMATCH", p.stderr)

    def test_other_commands_name_the_same_cause(self):
        flags = ["--domain", "state_machine"]
        for args in (["ambiguity", *flags, "--input-actions", "submit", "--observe", "state", "--inputs", "submit", APPROVAL],
                     ["refine", *flags, APPROVAL, APPROVAL, self.write("map.txt", "")]):
            with self.subTest(args[0]):
                p = run(*args, env=self.refusing_kernel())
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertIn("translation validation did not complete", p.stderr)
                self.assertNotIn("MISMATCH", p.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_interrupt_ends_the_solver(self):
        pid = self.dir / "pid"
        solver = make_python_exe(self.dir, "solver", f"import os, time\nopen({str(pid)!r}, 'a').write(f'{{os.getpid()}}\\n')\ntime.sleep(60)\n")
        env = dict(XIRYU_CADICAL=str(solver))
        args = [native_xiryu(), "trace", "check", "--domain", "protocol", "--jsonl", self.write("s.dsl", DSL), self.write("t", self.GOOD)]
        p = subprocess.Popen(args, env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        end = time.monotonic() + 20
        while time.monotonic() < end and not (pid.exists() and pid.read_text().endswith("\n")):
            time.sleep(0.02)
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=20)
        self.assertEqual((p.returncode, out), (-signal.SIGTERM, b""))
        for one in pid.read_text().split():
            with self.assertRaises(ProcessLookupError):
                os.kill(int(one), 0)

    def test_report_never_replaces_an_input(self):
        self.write("base.toml", '[domain]\nname = "base"\nextends = "protocol"\n')
        domain = self.write("d.toml", '[domain]\nname = "d"\nextends = "protocol"\n')
        part = self.write("part.dsl", "forbid n == 3\n")
        spec = self.write("s.dsl", DSL + "include part.dsl\n")
        trace = self.dir / "trace"
        for out in (domain, spec, part, trace):
            with self.subTest(out.name):
                self.write("trace", self.GOOD)
                before = out.read_bytes()
                p = self.check(self.GOOD, "--json-out", out, spec=spec, domain=domain)
                self.assertEqual((p.returncode, out.read_bytes()), (2, before), p.stdout)


class TransWithoutAction(Folder):
    TAIL = {"bmc": "forbid n == 3", "induction": "forbid n == 3", "ltl": "eventually n == 3", "ltl_complete": "eventually n == 3"}

    def spec(self, mode, steps, trans, extra="", ext="dsl"):
        return self.write(f"s.{ext}", f"mode {mode}\nsteps {steps}\nint n 0..3\nvar f\ninit n == 0 and not f\n{extra}trans {trans}\n{self.TAIL[mode]}\n")

    def test_the_suggested_line_gives_the_verdict_of_xry(self):
        up, stay = "next.n == n + 1", "(n < 3 and next.n == n + 1) or (n == 3 and next.n == 3)"
        seen = set()
        for mode, steps, trans in (("bmc", 2, up), ("bmc", 3, up), ("bmc", 3, "f -> next.n == n"), ("induction", 1, "next.n == n"), ("induction", 3, up),
                                   ("induction", 1, "next.n == n or next.n == n + 1"), ("ltl", 5, stay), ("ltl", 4, "next.n == n or next.n == n + 1"),
                                   ("ltl_complete", 8, stay), ("ltl_complete", 8, "next.n == n or next.n == n + 1")):
            with self.subTest(mode, steps=steps, trans=trans):
                p = run("check", "--domain", "protocol", self.spec(mode, steps, trans))
                self.assertEqual((p.returncode, p.stdout), (2, ""))
                self.assertIn("SPEC ERROR: s.dsl:6: `trans` limits the steps of actions, and this spec has none", p.stderr)
                line = p.stderr.split("add `")[1].split("`")[0]
                core = run("check", self.spec(mode, steps, trans, ext="xry"))
                fixed = run("check", "--domain", "protocol", self.spec(mode, steps, trans, line + "\n"))
                self.assertEqual(fixed.returncode, core.returncode, fixed.stderr)
                seen.add((mode, core.returncode))
        self.assertLessEqual({(m, c) for m in self.TAIL for c in (0, 1)}, seen)

    def test_every_command_that_takes_steps(self):
        zero, two = self.spec("bmc", 0, "next.n == n + 1"), self.write("two.dsl", "mode bmc\nsteps 2\nint n 0..3\ninit n == 0\ntrans next.n == n + 1\nforbid n == 3\n")
        d = ("--domain", "protocol")
        self.assertEqual(run("check", *d, zero).returncode, 0)
        for args in (["check", *d, two], ["meta", *d, two], ["structure", *d, two], ["refine", *d, two, two, self.write("map.txt", "n = n\n")],
                     ["diff", *d, zero, zero], ["capability", *d, "--capability", "x", zero], ["ambiguity", *d, "--input-actions", "x", "--observe", "n", zero],
                     ["trace", "check", *d, two, self.write("t", log((None, dict(n=0))))]):
            with self.subTest(args[0]):
                p = run(*args)
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertRegex(p.stderr, "this spec has none; add `action any: havoc (f, )?n`")
                self.assertNotIn("MISMATCH", p.stderr)

    def test_specs_that_still_work(self):
        for extra, trans in (("", "false"), ("action up: n < 3 => next.n == n + 1\n", "next.n == n + 1")):
            self.assertEqual(run("check", "--domain", "protocol", self.spec("bmc", 2, trans, extra)).returncode, 0)

    def domain(self, extends, features):
        return self.write("d.toml", f'[domain]\nname = "d"\nextends = "{extends}"\n[features]\n{features}\n')

    def test_the_idle_step_of_the_domain_is_no_action(self):
        domain, spec = self.domain("protocol", "stutter = true"), self.spec("bmc", 3, "next.n == n + 1")
        p = run("check", "--domain", domain, spec)
        self.assertEqual(p.returncode, 2, p.stdout)
        line = p.stderr.split("add `")[1].split("`")[0]
        self.assertEqual(run("check", "--domain", domain, self.spec("bmc", 3, "next.n == n + 1", line + "\n")).returncode, 1)

    def test_no_line_is_suggested_when_it_would_be_an_error(self):
        states = self.write("a.dsl", "mode bmc\nsteps 1\nstates a, b\ninitial a\nvar f\ninit not f\ntrans next.f\nforbid f\n")
        for extends, features, spec in (("state_machine", "raw_trans = true", states), ("protocol", "actions = false", self.spec("bmc", 2, "next.f"))):
            with self.subTest(extends):
                p = run("check", "--domain", self.domain(extends, features), spec)
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertIn("this spec has none; declare the actions or transitions it applies to", p.stderr)
                self.assertNotIn("havoc", p.stderr)


class Requirements(Folder):
    """The answers to every kind of input, judged by the requirements in selftest/trace_domain."""
    SPEC = ("mode bmc\nsteps {}\npool nodes 1 {{ up: bool = false }}\nvar start_ok\nvar legal\nvar bad\nint k 0..6\n"
            "init start_ok and k == 0\nassume legal\naction go(n in nodes): k < 5 => unchanged(n.up) and next.k == k + 1 "
            "and (next.bad or not next.bad) and (next.legal or not next.legal)\nforbid bad\n")

    def inputs(self):
        yes_no = (False, True)
        plain = dict(translation="passed", log="full_states", names="exact", no_step_checked=False)
        runs = []
        for starts, keeps, follows, safe, early, skip, expect, steps in product(yes_no, repeat=8):
            if early and (safe or not (starts or skip) or (keeps and follows)) or not steps and (early or not follows):
                continue
            runs.append(dict(starts_right=starts, keeps_assumptions=keeps, follows_steps=follows, keeps_properties=safe,
                             broken_before=early, skip_init=skip, expect_violation=expect, takes_steps=steps))
        for form, zero, r in product(("full_states", "domain_counterexample"), yes_no, runs):
            if not (zero and r["takes_steps"]):
                yield {**plain, "log": form, "no_step_checked": zero, **r}
        one_state = [r for r in runs if not r["takes_steps"]]
        # Without a verdict the run does not matter. Take a good one and a bad one.
        # No spec is known to be translated in two ways that differ. `tv.rs` tests what is said then.
        for t, form, names, zero, r in product(("passed", "incomplete", "proof_refused"),
                                               ("full_states", "core_counterexample", "domain_counterexample"),
                                               ("exact", "missing", "unknown", "short"), yes_no,
                                               (runs[0], runs[-1], one_state[0], one_state[-1])):
            if names == "short" and not r["takes_steps"]:  # One state names no action.
                continue
            if (t, names, zero and r["takes_steps"]) != ("passed", "exact", False) or form == "core_counterexample":
                yield dict(translation=t, log=form, names=names, no_step_checked=zero, **r)

    @staticmethod
    def text(c):
        states = [dict(start_ok=c["starts_right"], legal=True, bad=False, k=i) for i in range(4)]
        if not c["takes_steps"]:
            states = [dict(states[0], legal=c["keeps_assumptions"], bad=not c["keeps_properties"])]
        else:
            states[2]["legal"] = c["keeps_assumptions"]
        if not c["follows_steps"]:
            states[2]["k"] = states[3]["k"] = 6
        if c["takes_steps"] and not c["keeps_properties"]:
            states[1 if c["broken_before"] or (c["keeps_assumptions"] and c["follows_steps"]) else 3]["bad"] = True
        action = "go" if c["names"] == "short" else "go__0"
        extra = [("zz", 1)] if c["names"] == "unknown" else []
        if c["log"] == "core_counterexample":
            return "[xiryu] Result: VIOLATION\nCounterexample Trace:\n" + "".join(f"  Step {i}: int_k=={s['k']}\n" for i, s in enumerate(states))
        if c["log"] == "full_states":
            shown = [{"nodes[0].up": False, **s, **dict(extra)} for s in states]
            if c["names"] == "missing":
                shown = [{k: v for k, v in s.items() if k != "k"} for s in shown]
            return log(*((action if i else None, s) for i, s in enumerate(shown)))
        lines = ["[xiryu] Result: VIOLATION", "Counterexample (confirmed in domain terms):"]
        for i, s in enumerate(states):
            fields = [f"{k}={v}" for k, v in ([] if c["names"] == "missing" else [("k", s["k"])]) + extra]
            fields.append("true={" + ", ".join(f for f in ("start_ok", "legal", "bad") if s[f]) + "}")
            lines.append(f"  Step {i}: " + (f"--{action}--> " if i else "") + " ".join(fields))
        return "\n".join(lines) + "\n"

    def test_every_answer(self):
        specs = {zero: self.write(f"zero{zero}.dsl", self.SPEC.format(0 if zero else 3)) for zero in (False, True)}
        env = dict(passed={}, incomplete=self.failing_solver(),
                   proof_refused=self.refusing_kernel())
        seen = set()
        for c in self.inputs():
            flags = [f for f, on in (("--no-check-init", c["skip_init"]), ("--expect-violation", c["expect_violation"])) if on]
            p = self.check(self.text(c), "--json", *flags, spec=specs[c["no_step_checked"]], domain="cluster",
                           form="--jsonl" if c["log"] == "full_states" else "--from-cex", env=env[c["translation"]])
            answer, cause, earlier = "no_verdict", "input", False
            if p.stdout:
                r = json.loads(p.stdout)
                answer = dict(CONFORMS="conforms", PROPERTY_VIOLATED="violated", INVALID_TRACE="invalid")[r["status"]]
                cause, earlier = "nothing", r["earlier_violation"] is not None
            for sign, name in (("DOMAIN MISMATCH", "mismatch"), ("did not complete", "not_completed"),
                               ("CaDiCaL exited", "not_completed"), ("`steps 0`", "uncovered_step")):
                if sign in p.stderr:
                    cause = name
            seen.add((answer, cause, p.returncode))
            start = dict(c, phase="waiting", answer="none", cause="nothing", code=0, earlier_shown=False)
            asked = dict(start, phase="asked")
            end = dict(asked, phase="answered", answer=answer, cause=cause, code=p.returncode, earlier_shown=earlier)
            judged = self.check(log((None, start), ("ask", asked), (None, end)), spec=REPO / "selftest/trace_domain/requirements.dsl")
            self.assertEqual(judged.returncode, 0, f"{c}\n{p.stdout}{p.stderr}{judged.stdout}{judged.stderr}")
        self.assertEqual(seen, {("conforms", "nothing", 0), ("conforms", "nothing", 1), ("violated", "nothing", 0),
                                ("violated", "nothing", 1), ("invalid", "nothing", 5), ("no_verdict", "input", 2),
                                ("no_verdict", "not_completed", 2),
                                ("no_verdict", "uncovered_step", 2)})


if __name__ == "__main__":
    unittest.main()

"""Tests for observational distinguishing sequence generation and `#29` stdio replay (`xiryu distinguish`, Issue #163)
plus declarative DSFL `--domain` conformance."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import EXAMPLES, KERNEL_BIN, REPO, cadical_path, requires_cadical, requires_kernel, run_xiryu

EX_CONF = EXAMPLES / "conformance"
BOOKING_SPEC = EX_CONF / "booking.xry"
BOOKING_OBS = EX_CONF / "obs.toml"
BOOKING_IMPL = EX_CONF / "booking_impl.py"

EX_API = EXAMPLES / "api"
PAYMENT_SPEC = EX_API / "payment_v2_design.dsl"
PAYMENT_OBS = EX_API / "payment_diff_obs.toml"


def _cmd(*argv: str | Path) -> str:
    return " ".join(shlex.quote(str(a)) for a in argv)


_SCRIPTED_IMPL = textwrap.dedent("""\
    import json, sys, time
    PLAN = json.loads(sys.argv[1])
    seen = {}
    for line in sys.stdin:
        req = json.loads(line)
        op = req["op"]
        lst = PLAN.get(op)
        if lst is None:
            sys.exit(3)
        i = seen.get(op, 0)
        seen[op] = i + 1
        ans = lst[min(i, len(lst) - 1)]
        if ans == "__EXIT__":
            sys.exit(4)
        if ans == "__SLEEP__":
            time.sleep(30)
        if isinstance(ans, str) and ans.startswith("__RAW__"):
            sys.stdout.write(ans[len("__RAW__"):] + "\\n")
        else:
            sys.stdout.write(json.dumps(ans) + "\\n")
        sys.stdout.flush()
    if PLAN.get("__trail__"):
        sys.stdout.write('{"extra":1}\\n')
        sys.stdout.flush()
    sys.exit(int(PLAN.get("__exit__", 0)))
""")


@requires_cadical
@requires_kernel
class DistinguishTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.payment_impl = EX_CONF / "payment" / "payment.py"
        self.scripted = self.root / "scripted.py"
        self.scripted.write_text(_SCRIPTED_IMPL, encoding="utf-8")

    def write(self, name: str, text: str) -> Path:
        p = self.root / name
        p.write_text(text, encoding="utf-8")
        return p

    def run_dist_json(self, *args: str) -> tuple[int, dict, str]:
        proc = run_xiryu("distinguish", "--json", *args)
        if proc.returncode == 2:
            self.assertEqual(proc.stdout, "", proc.stdout)
            return 2, {}, proc.stderr
        self.assertEqual(proc.stderr, "", proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        return proc.returncode, json.loads(lines[0]), proc.stderr

    def scripted_cmd(self, plan: dict) -> str:
        return _cmd(sys.executable, self.scripted, json.dumps(plan))

    def test_meta_survivor_observations(self):
        folder = EXAMPLES / "meta_obs"
        report = self.root / "audit.json"
        args = ["meta", "--json-out", str(report), "--domain", str(folder / "flags.toml"),
                str(folder / "mark.dsl")]
        baseline = run_xiryu(*args)
        self.assertEqual(baseline.returncode, 1, baseline.stderr)
        original = json.loads(report.read_text(encoding="utf-8"))
        self.assertNotIn("survivor_observations", original)
        for obs, limits, status, stop in [
            ("visible", [], "DISTINGUISHED", "found"),
            ("hidden", [], "OBSERVATIONALLY_EQUIVALENT", "closure"),
            ("hidden", ["--obs-depth", "1"], "INCOMPLETE", "depth_limit"),
            ("hidden", ["--obs-max-states", "1"], "INCOMPLETE", "state_budget"),
            ("missing", [], "ERROR", None),
        ]:
            with self.subTest(obs=obs, limits=limits):
                proc = run_xiryu(*args, "--obs", str(folder / (obs + ".toml")), *limits)
                self.assertEqual(proc.returncode, baseline.returncode, proc.stderr)
                self.assertEqual(proc.stdout.splitlines()[-1], baseline.stdout.splitlines()[-1])
                doc = json.loads(report.read_text(encoding="utf-8"))
                audit = doc.pop("survivor_observations")
                self.assertEqual(doc, original)
                self.assertEqual(audit["total"], 1)
                self.assertEqual(sum(audit["counts"].values()), 1)
                self.assertEqual(audit["counts"][status], 1, audit)
                row, = audit["mutants"]
                self.assertEqual((row["id"], row["status"], row.get("stopped_by")), ("M1", status, stop))
                if stop == "found":
                    self.assertEqual(row["input_sequence"], ["finish"])
                elif stop:
                    self.assertEqual(row["reached_closure"], stop == "closure")

    def test_meta_observes_the_schema_selected_by_native_audit(self):
        folder = EXAMPLES / "meta_obs"
        schema = self.root / "flags.TOML"
        schema.write_bytes((folder / "flags.toml").read_bytes())
        report = self.root / "audit.json"
        proc = run_xiryu("meta", "--domain", str(schema), str(folder / "mark.dsl"),
                         "--obs", str(folder / "visible.toml"), "--json-out", str(report))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        doc = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(doc["domain"], "audit_flags")
        row, = doc["survivor_observations"]["mutants"]
        self.assertEqual(row["status"], "DISTINGUISHED", row)
        self.assertEqual(row["input_sequence"], ["finish"])

    def test_no_python_is_needed(self):
        env = dict(os.environ, XIRYU_PYTHON="/nonexistent/python", XIRYU_HOME="/nonexistent")
        report = self.root / "audit.json"
        folder = EXAMPLES / "meta_obs"
        for args, code in ((["distinguish", str(BOOKING_SPEC), str(BOOKING_OBS), "--mutant", "M1",
                             "--cmd", _cmd(sys.executable, BOOKING_IMPL, "correct")], 0),
                           (["distinguish", str(BOOKING_SPEC), "--list-mutants"], 0),
                           (["meta", "--domain", str(folder / "flags.toml"), str(folder / "mark.dsl"),
                             "--obs", str(folder / "visible.toml"), "--json-out", str(report)], 1)):
            proc = run_xiryu(*args, env=env)
            self.assertEqual((proc.returncode, proc.stderr), (code, ""), proc.stdout)
        row, = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]["mutants"]
        self.assertEqual((row["status"], row["input_sequence"]), ("DISTINGUISHED", ["finish"]))

    def test_trace_out_keeps_numbers_as_received(self):
        impl = self.write("impl.py", """import json, sys
s = '{"flag": %s, "price": 1.50, "id": 12345678901234567890123}'
for line in sys.stdin:
    op = json.loads(line)["op"]
    if op == "handshake":
        print('{"protocol": "xiryu-stdio/v1"}', flush=True)
        continue
    outcome = '"outcome": "applied", ' if op == "step" else ""
    print("{" + outcome + '"state": ' + s % str(op == "step").lower() + "}", flush=True)
""")
        spec = self.write("s.xry", "mode bmc\nsteps 1\nvar flag\ninit not flag\naction set: true => next.flag\ninvariant true\n")
        other = self.write("t.xry", "mode bmc\nsteps 1\nvar flag\ninit not flag\naction set: false => next.flag\ninvariant true\n")
        obs = self.write("o.toml", 'schema = "xiryu-obs/v1"\nignore = ["$.price", "$.id"]\n[map]\nflag = "$.flag"\n')
        log = self.root / "t.jsonl"
        proc = run_xiryu("distinguish", str(spec), str(obs), "--compare", str(other),
                         "--cmd", _cmd(sys.executable, impl), "--trace-out", str(log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for line in log.read_text(encoding="utf-8").splitlines():
            self.assertIn("1.50", line)
            self.assertIn("12345678901234567890123", line)
            self.assertNotIn('"1', line)
        proc = run_xiryu("trace", "refine", "--jsonl", str(spec), str(obs), str(log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_meta_many_survivors_under_native_memory_cap(self):
        # 8 MiB of mutant bodies. The cap allows the audit and one encoded body at a time.
        spec = self.write("many.xry", "mode bmc\nsteps 1\nvar flag\ninit not flag\n"
                          + "# " + "x" * 131072 + "\n"
                          + "".join(f"action try{i}: false => next.flag\n" for i in range(64))
                          + "invariant true\n")
        obs = self.write("flag.toml", 'schema = "xiryu-obs/v1"\n[map]\nflag = "$.flag"\n')
        report = self.root / "audit.json"
        env = dict(os.environ, XIRYU_MAX_MEMORY_MB="24")
        args = ["meta", str(spec), "--json-out", str(report)]
        base = run_xiryu(*args, env=env)
        self.assertEqual(base.returncode, 1, base.stderr)
        expected = json.loads(report.read_text(encoding="utf-8"))
        proc = run_xiryu(*args, "--obs", str(obs), env=env)
        self.assertEqual(proc.returncode, base.returncode, proc.stderr)
        self.assertEqual(proc.stdout, base.stdout)
        doc = json.loads(report.read_text(encoding="utf-8"))
        audit = doc.pop("survivor_observations")
        self.assertEqual(doc, expected)
        self.assertEqual(audit["counts"]["DISTINGUISHED"], 64)
        self.assertEqual([(m["id"], m["input_sequence"]) for m in audit["mutants"]],
                         [(f"M{i + 1}", [f"try{i}"]) for i in range(64)])

    def test_meta_report_cannot_replace_observation_contract(self):
        folder = EXAMPLES / "meta_obs"
        original = (folder / "visible.toml").read_bytes()
        obs = self.root / "obs.toml"
        obs.write_bytes(original)
        inputs = ["obs.toml"]
        if sys.platform != "win32":
            # Resolving ".." before following the link would look for obs.toml in aliases.
            (self.root / "subdir").mkdir()
            (self.root / "aliases").mkdir()
            (self.root / "aliases/link").symlink_to(self.root / "subdir", target_is_directory=True)
            inputs.append("aliases/link/../obs.toml")
        for name in inputs:
            with self.subTest(name=name):
                proc = run_xiryu("meta", "--domain", str(folder / "flags.toml"), str(folder / "mark.dsl"),
                                 "--obs", name, "--json-out", str(obs), cwd=self.root)
                self.assertEqual(obs.read_bytes(), original)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("--obs", proc.stderr)
                self.assertEqual(proc.stdout, "")

    def test_meta_stdin_marker_is_not_a_literal_obs_filename(self):
        folder = EXAMPLES / "meta_obs"
        (self.root / "-").write_bytes((folder / "visible.toml").read_bytes())
        report = self.root / "audit.json"
        args = ["meta", "--domain", str(folder / "flags.toml"), str(folder / "mark.dsl"),
                "--json-out", str(report)]
        for name, expected in [("-", "ERROR"), ("./-", "DISTINGUISHED")]:
            with self.subTest(name=name):
                proc = run_xiryu(*args, "--obs", name, cwd=self.root)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                row, = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]["mutants"]
                self.assertEqual(row["status"], expected, row)

    def test_meta_rejects_same_invalid_obs_as_distinguish(self):
        folder = EXAMPLES / "meta_obs"
        obs = self.root / "invalid.toml"
        # Bare CR is invalid TOML. Universal newline translation would silently accept it.
        obs.write_bytes((folder / "visible.toml").read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r"))
        args = ["--domain", str(folder / "flags.toml"), str(folder / "mark.dsl")]
        code, _, err = self.run_dist_json("--mutant", "M1", *args, str(obs))
        self.assertEqual(code, 2)
        self.assertIn("invalid TOML", err)
        report = self.root / "audit.json"
        proc = run_xiryu("meta", *args, "--obs", str(obs), "--json-out", str(report))
        self.assertEqual(proc.returncode, 1)
        row, = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]["mutants"]
        self.assertEqual(row["status"], "ERROR")
        self.assertIn("invalid TOML", row["detail"])

    def test_meta_hidden_valuation_limit(self):
        hidden = [f"h{i}" for i in range(13)]
        spec = self.write("hidden.xry", "mode bmc\nsteps 1\nvar flag\n"
                          + "".join(f"var {h}\n" for h in hidden)
                          + "init not flag and " + " and ".join(f"not {h}" for h in hidden)
                          + "\naction mark: false => next.flag\naction reset: false => not next.flag\ninvariant true\n")
        report = self.root / "audit.json"
        for n in (12, 13):
            with self.subTest(hidden=n):
                obs = self.write("obs.toml", f'schema = "xiryu-obs/v1"\nhidden = {json.dumps(hidden[:n])}\n'
                                 '[map]\nflag = "$.flag"\n' + ''.join(f'{h} = "$.{h}"\n' for h in hidden[n:]))
                proc = run_xiryu("meta", str(spec), "--obs", str(obs), "--json-out", str(report))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                audit = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]
                self.assertEqual(audit["total"], 2)
                self.assertEqual(sum(audit["counts"].values()), 2)
                self.assertEqual([r["id"] for r in audit["mutants"]], ["M1", "M2"])
                if n == 12:
                    self.assertEqual(audit["counts"]["DISTINGUISHED"], 2)
                else:
                    self.assertEqual(audit["counts"]["INCOMPLETE"], 2, audit)
                    for row in audit["mutants"]:
                        self.assertEqual(row["stopped_by"], "hidden_assignment_limit")
                    code, _, err = self.run_dist_json("--mutant", "M1", str(spec), str(obs))
                    self.assertEqual(code, 2)
                    self.assertIn("more than 4096 abstract valuations", err)

    def test_meta_initial_difference_before_depth_cutoff(self):
        # Removing the assumption admits two initial states. Flipping it leaves a unique one.
        spec = self.write("config.dsl", """mode bmc
steps 2
states pending, complete
initial pending
var cfg_enabled
assume cfg_enabled
transition finish: pending -> complete
invariant true
""")
        report = self.root / "audit.json"
        for hidden, depth, status in [(False, 0, "DISTINGUISHED"), (True, 0, "INCOMPLETE"),
                                      (True, 2, "OBSERVATIONALLY_EQUIVALENT")]:
            with self.subTest(hidden=hidden, depth=depth):
                mapping = ('hidden = ["cfg_enabled"]\n[map]\n' if hidden
                           else '[map]\ncfg_enabled = "$.cfg_enabled"\n')
                obs = self.write("cfg.toml", 'schema = "xiryu-obs/v1"\n' + mapping + 'state = "$.state"\n')
                proc = run_xiryu("meta", "--domain", "state_machine", str(spec), "--obs", str(obs),
                                 "--obs-depth", str(depth), "--json-out", str(report))
                self.assertEqual(proc.returncode, 1, proc.stderr)
                audit = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]
                removed, flipped = audit["mutants"]
                self.assertEqual((removed["id"], removed["status"]), ("M1", "UNSUPPORTED"))
                self.assertIn("nondeterministic initial", removed["detail"])
                self.assertEqual((flipped["id"], flipped["status"]), ("M2", status))
                if not hidden:
                    self.assertEqual(flipped["input_sequence"], [])
                    self.assertEqual(flipped["divergence_kind"], "initial_observation")
                else:
                    self.assertEqual(flipped["reached_closure"], depth == 2)
                    self.assertNotIn("input_sequence", flipped)

    def test_meta_deleted_rule_detaches_its_annotations_only(self):
        self.write("rules.xry", "#: Freeze the flag.\n# ordinary comment\n  #: id: frozen\nrule not x\n\n")
        spec = self.write("main.xry", """mode bmc
steps 2
var x
init not x
include rules.xry
#: x.conformance.role: env
action background: true => next.x
action go: true => next.x
invariant true
""")
        obs = self.write("obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        report = self.root / "report.json"
        proc = run_xiryu("meta", str(spec), "--obs", str(obs), "--json-out", str(report))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        row, = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]["mutants"]
        self.assertEqual(row["status"], "DISTINGUISHED", row)
        self.assertEqual(row["input_sequence"], ["go"])
        code, doc, err = self.run_dist_json("--mutant", row["id"], str(spec), str(obs))
        self.assertEqual(code, 0, err)
        self.assertEqual(doc["model"]["input_sequence"], ["go"])
        self.assertEqual(doc["undriven_env"], ["background"])

    def test_meta_annotated_duplicate_constraints_keep_ids_across_jobs(self):
        self.write("rules.dsl", "#: Keep x off.\nassume not x\n" * 2 + "#: Keep y off.\nassume not y\n\n")
        spec = self.write("main.dsl", """mode bmc
steps 2
states pending, complete
initial pending
flags x, y
include rules.dsl
transition finish: pending -> complete set y
invariant true
""")
        obs = self.write("obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nstate = "$.state"\nx = "$.x"\ny = "$.y"\n')
        report = self.root / "report.json"
        for jobs in ("1", "3"):
            proc = run_xiryu("meta", "--domain", "state_machine", str(spec), "--jobs", jobs,
                             "--obs", str(obs), "--json-out", str(report))
            self.assertEqual(proc.returncode, 1, proc.stderr)
            doc = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual([m["status"] for m in doc["weakening_mutants"]], ["SURVIVED", "VACUOUS"] * 3)
            rows = doc["survivor_observations"]["mutants"]
            self.assertEqual([(m["id"], m["status"]) for m in rows],
                             [("M1", "OBSERVATIONALLY_EQUIVALENT"), ("M3", "OBSERVATIONALLY_EQUIVALENT"),
                              ("M5", "DISTINGUISHED")])
            self.assertEqual(rows[-1]["input_sequence"], ["finish"])

    def test_meta_action_order_does_not_hide_a_witness_or_nondeterminism(self):
        obs = self.write("flag.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        report = self.root / "audit.json"
        for name in ("aaa", "zzz"):
            for effect in ("next.x", "havoc(x)"):
                with self.subTest(name=name, effect=effect):
                    spec = self.write("flag.xry", f"""mode bmc
steps 2
var x
init not x
action mark: false => next.x
action {name}: true => {effect}
invariant true
""")
                    proc = run_xiryu("meta", str(spec), "--obs", str(obs), "--obs-max-states", "1",
                                     "--json-out", str(report))
                    self.assertEqual(proc.returncode, 1, proc.stderr)
                    row, = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]["mutants"]
                    code, doc, err = self.run_dist_json("--mutant", "M1", "--max-states", "1", str(spec), str(obs))
                    if effect == "havoc(x)":
                        self.assertEqual(row["status"], "UNSUPPORTED", row)
                        self.assertEqual(code, 2)
                        self.assertIn("nondeterministic action", err)
                    else:
                        self.assertEqual(row["status"], "DISTINGUISHED", row)
                        self.assertEqual(row["input_sequence"], ["mark"])
                        self.assertEqual(row["explored_product_states"], 1)
                        self.assertEqual(code, 0, err)
                        self.assertEqual(doc["model"]["input_sequence"], ["mark"])

    def test_state_budget_does_not_expand_a_partial_next_layer(self):
        spec = self.write("branch.xry", """mode bmc
steps 2
var x
var y
init not x and not y
action arm: true => next.x
action branch: true => next.y
action mark: not x => next.x
invariant true
""")
        obs = self.write("branch.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\ny = "$.y"\n')
        code, doc, _ = self.run_dist_json("--mutant", "M1", "--max-states", "2", str(spec), str(obs))
        self.assertEqual((code, doc["model"]["reason_code"]), (3, "STATE_BUDGET"))
        self.assertEqual(doc["model"]["search"]["explored_product_states"], 2)
        self.assertFalse(doc["model"]["search"]["reached_closure"])
        code, doc, _ = self.run_dist_json("--mutant", "M1", "--max-states", "3", str(spec), str(obs))
        self.assertEqual(code, 0)
        self.assertEqual(doc["model"]["input_sequence"], ["arm", "mark"])

    def test_meta_no_survivors(self):
        spec = self.write("caught.xry", """mode bmc
steps 1
var bad
init not bad
action break_it: false => next.bad
invariant not bad
""")
        report = self.root / "audit.json"
        args = ["meta", str(spec), "--json-out", str(report)]
        proc = run_xiryu(*args, "--obs", str(self.root / "unused.toml"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        audit = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]
        self.assertEqual(audit["total"], 0)
        self.assertEqual(sum(audit["counts"].values()), 0)
        self.assertEqual(audit["mutants"], [])
        self.assertEqual(run_xiryu(*args, "--obs-depth", "1").returncode, 2)
        self.assertEqual(run_xiryu("meta", str(spec), "--obs", "obs.toml").returncode, 2)

    def test_meta_xry_skips_caught_and_isolates_unsupported(self):
        spec = self.write("audit.xry", """mode bmc
steps 2
var bad
var flag
init not bad
action break_it: false => next.bad
rule not flag
action mark: false => not next.flag
invariant not bad
""")
        obs = self.write("audit.toml", 'schema = "xiryu-obs/v1"\n[map]\nbad = "$.bad"\nflag = "$.flag"\n')
        report = self.root / "audit.json"
        proc = run_xiryu("meta", str(spec), "--obs", str(obs), "--json-out", str(report))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        audit = json.loads(report.read_text(encoding="utf-8"))["survivor_observations"]
        self.assertEqual(audit["total"], 2)
        self.assertEqual(sum(audit["counts"].values()), 2)
        self.assertEqual([(m["id"], m["status"]) for m in audit["mutants"]],
                         [("M2", "UNSUPPORTED"), ("M3", "DISTINGUISHED")])
        self.assertEqual(audit["mutants"][1]["input_sequence"], ["mark"])

    # ------------------------------------------------------------------ Criterion 1: meta reuse & scope
    def test_meta_list_and_property_strengthening_vs_transition_mutants(self):
        code, doc, _ = self.run_dist_json("--list-mutants", str(BOOKING_SPEC))
        self.assertEqual((code, doc["status"]), (0, "MUTANTS_LISTED"))
        self.assertEqual(doc["schema"], "xiryu-distinguish/v1")
        by_id = {m["id"]: m for m in doc["mutants"]}
        self.assertIn("M1", by_id)
        self.assertEqual(by_id["M1"]["category"], "weakening")
        self.assertEqual(by_id["M1"]["kind"], "weaken_action_guard")
        self.assertEqual(by_id["M1"]["mutation_scope"], "transitions")
        self.assertFalse(by_id["M1"]["leaves_transitions_unchanged"])
        self.assertEqual(by_id["M1"]["location"]["line"], 13)
        self.assertIn("P1", by_id)
        self.assertEqual(by_id["P1"]["category"], "property_strengthening")
        self.assertEqual(by_id["P1"]["mutation_scope"], "property_only")
        self.assertTrue(by_id["P1"]["leaves_transitions_unchanged"])

        # Selecting a property-strengthening mutation explicitly reports transitions unchanged (exit 3, UNPLAYED).
        code_p, doc_p, _ = self.run_dist_json("--mutant", "P1", str(BOOKING_SPEC), str(BOOKING_OBS))
        self.assertEqual((code_p, doc_p["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_p["model"]["reason_code"], "PROPERTY_ONLY_MUTATION")
        self.assertFalse(doc_p["model"]["transitions_changed"])
        self.assertTrue(doc_p["mutant"]["leaves_transitions_unchanged"])
        self.assertEqual(doc_p["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_p["replay"]["reason_code"], "PROPERTY_ONLY_MUTATION")

        # Declarative DSFL meta listing and P1 selection.
        code_d, doc_d, _ = self.run_dist_json("--domain", "workflow", "--list-mutants", str(PAYMENT_SPEC))
        self.assertEqual((code_d, doc_d["status"]), (0, "MUTANTS_LISTED"))
        d_by_id = {m["id"]: m for m in doc_d["mutants"]}
        self.assertEqual(d_by_id["M1"]["kind"], "weaken_guard_drop")
        self.assertEqual(d_by_id["M1"]["location"]["line"], 16)
        self.assertTrue(d_by_id["P1"]["leaves_transitions_unchanged"])
        code_dp, doc_dp, _ = self.run_dist_json(
            "--domain", "workflow", "--mutant", "P1", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code_dp, doc_dp["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_dp["model"]["reason_code"], "PROPERTY_ONLY_MUTATION")

        # Fairness-only mutation leaves finite transitions unchanged as well.
        ltl_spec = self.write(
            "ltl.xry",
            "mode ltl_complete\nsteps 3\nvar x\ninit not x\naction go: not x => next.x\nweak_fair go\neventually x\n",
        )
        ltl_obs = self.write("ltl_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        code_f, doc_f, _ = self.run_dist_json("--mutant", "M2", str(ltl_spec), str(ltl_obs))
        self.assertEqual((code_f, doc_f["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_f["model"]["reason_code"], "FAIRNESS_ONLY_MUTATION")
        self.assertTrue(doc_f["mutant"]["leaves_transitions_unchanged"])

    def test_rejects_nondeterministic_vacuous_and_mismatched_models(self):
        obs = self.write("o.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        base = self.write("base.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n")
        nd_init = self.write("nd_init.xry", "mode bmc\nsteps 2\nvar x\ninit true\naction go: not x => next.x\nforbid false\n")
        vac = self.write("vac.xry", "mode bmc\nsteps 2\nvar x\ninit false\naction go: not x => next.x\nforbid false\n")
        nd_act = self.write("nd_act.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction go: true => (next.x or not next.x)\nforbid false\n")
        diff_act = self.write("diff_act.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction alt: not x => next.x\nforbid false\n")
        no_act = self.write("no_act.xry", "mode bmc\nsteps 2\nvar x\ninit not x\ntrans next.x\nforbid false\n")

        for other, needle in (
            (nd_init, "nondeterministic initial"),
            (vac, "empty legal initial"),
            (nd_act, "nondeterministic action"),
            (diff_act, "same input action set"),
            (no_act, "named `action`"),
        ):
            with self.subTest(other=other.name):
                code, _, err = self.run_dist_json("--compare", str(other), str(base), str(obs))
                self.assertEqual(code, 2, err)
                self.assertIn(needle, err)

        code_u, _, err_u = self.run_dist_json("--mutant", "M999", str(base), str(obs))
        self.assertEqual(code_u, 2)
        self.assertIn("unknown mutant id", err_u)

    # ------------------------------------------------------------------ Criteria 3 & 4: hidden obs & suggestions
    def test_internal_state_only_difference_suggests_observation_and_becomes_distinguishable(self):
        left = self.write(
            "left_hid.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var pub
                var internal
                init not pub and not internal
                action touch: true => next.internal
                action finish: not pub => next.pub
                forbid false
            """),
        )
        right = self.write(
            "right_hid.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var pub
                var internal
                init not pub and not internal
                action touch: true => not next.internal
                action finish: not pub => next.pub
                forbid false
            """),
        )
        obs_hidden = self.write(
            "obs_hidden.toml",
            'schema = "xiryu-obs/v1"\nhidden = ["internal"]\n[map]\npub = "$.pub"\n',
        )
        obs_exposed = self.write(
            "obs_exposed.toml",
            'schema = "xiryu-obs/v1"\n[map]\npub = "$.pub"\ninternal = "$.internal"\n',
        )

        # Under hidden obs, models are undistinguishable; suggestion names `internal`.
        code, doc, _ = self.run_dist_json("--compare", str(right), str(left), str(obs_hidden))
        self.assertEqual((code, doc["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc["model"]["reason_code"], "HIDDEN_ONLY_DIFFERENCE")
        self.assertIn("does NOT establish full indistinguishability", doc["scope"])
        suggs = doc["model"]["suggested_observations"]
        self.assertEqual(len(suggs), 1)
        self.assertEqual(suggs[0]["variable"], "internal")
        self.assertEqual(suggs[0]["distinguishing_depth"], 1)
        self.assertEqual(suggs[0]["input_sequence"], ["touch"])
        self.assertEqual((suggs[0]["left_value"], suggs[0]["right_value"]), (True, False))

        # Even with --cmd, hidden-only difference MUST NOT claim replay succeeded.
        plan_idle = {"handshake": [{"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}]}
        code_cmd, doc_cmd, _ = self.run_dist_json(
            "--compare", str(right), "--cmd", self.scripted_cmd(plan_idle), str(left), str(obs_hidden)
        )
        self.assertEqual((code_cmd, doc_cmd["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_cmd["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_cmd["replay"]["reason_code"], "HIDDEN_ONLY_DIFFERENCE")

        # Adding `internal` to obs.toml [map] makes them distinguishable at step 1!
        code2, doc2, _ = self.run_dist_json("--compare", str(right), str(left), str(obs_exposed))
        self.assertEqual((code2, doc2["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc2["model"]["input_sequence"], ["touch"])
        self.assertEqual(doc2["model"]["diverging_step"], 1)
        self.assertEqual(doc2["model"]["divergence_kind"], "state_observation")
        self.assertEqual(doc2["model"]["expected_trace"][1]["left_observed"], {"pub": False, "internal": True})
        self.assertEqual(doc2["model"]["expected_trace"][1]["right_observed"], {"pub": False, "internal": False})

    def test_product_bfs_finds_delayed_difference_through_hidden_state(self):
        left = self.write(
            "left_delay.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var done
                var armed
                init not done and not armed
                action arm: true => next.armed
                action fire: armed and not done => next.done
                forbid false
            """),
        )
        right = self.write(
            "right_delay.xry",
            textwrap.dedent("""\
                mode bmc
                steps 4
                var done
                var armed
                init not done and not armed
                action arm: true => not next.armed
                action fire: armed and not done => next.done
                forbid false
            """),
        )
        obs = self.write("obs_delay.toml", 'schema = "xiryu-obs/v1"\nhidden = ["armed"]\n[map]\ndone = "$.done"\n')
        code, doc, _ = self.run_dist_json("--compare", str(right), str(left), str(obs))
        self.assertEqual((code, doc["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc["model"]["input_sequence"], ["arm", "fire"])
        self.assertEqual(doc["model"]["diverging_step"], 2)
        self.assertEqual(doc["model"]["expected_trace"][1]["left_observed"], {"done": False})
        self.assertEqual(doc["model"]["expected_trace"][1]["right_observed"], {"done": False})
        self.assertEqual(doc["model"]["expected_trace"][2]["left_outcome"], "applied")
        self.assertEqual(doc["model"]["expected_trace"][2]["right_outcome"], "rejected")

    def test_undriven_env_does_not_claim_replay_and_suggests_env_action(self):
        # On booking.xry M1 (`book` guard -> true), `close` (role: env) is required to distinguish.
        # Model-only without --env: close is undriven -> NO_DIFFERENCE (UNDRIVEN_ENV_ONLY) + suggestion.
        code, doc, _ = self.run_dist_json("--mutant", "M1", str(BOOKING_SPEC), str(BOOKING_OBS))
        self.assertEqual((code, doc["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc["model"]["reason_code"], "UNDRIVEN_ENV_ONLY")
        self.assertEqual(doc["undriven_env"], ["close"])
        self.assertEqual(doc["model"]["suggested_env_actions"][0]["actions"], ["close"])
        self.assertEqual(doc["model"]["suggested_env_actions"][0]["input_sequence"], ["close", "book"])

        # With --cmd whose handshake declares env: [] -> UNPLAYED (UNDRIVEN_ENV_ONLY), NEVER claims replay succeeded.
        plan_no_env = {"handshake": [{"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}]}
        code_c, doc_c, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_no_env), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_c, doc_c["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc_c["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_c["replay"]["reason_code"], "UNDRIVEN_ENV_ONLY")
        self.assertEqual(doc_c["replay"]["undriven_env"], ["close"])

        # With --env close in model-only mode -> DISTINGUISHED (UNPLAYED: NO_CMD).
        code_e, doc_e, _ = self.run_dist_json("--mutant", "M1", "--env", "close", str(BOOKING_SPEC), str(BOOKING_OBS))
        self.assertEqual((code_e, doc_e["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_e["model"]["input_sequence"], ["close", "book"])
        self.assertEqual(doc_e["replay"]["status"], "UNPLAYED")
        self.assertEqual(doc_e["replay"]["reason_code"], "NO_CMD")

    def test_horizon_and_state_budget_limits_never_claim_equivalence(self):
        new_pay = self.write(
            "payment_1retry.dsl",
            PAYMENT_SPEC.read_text(encoding="utf-8")
            .replace("auth_retries < 2", "auth_retries < 1")
            .replace("auth_retries > 2", "auth_retries > 1"),
        )
        code3, doc3, _ = self.run_dist_json(
            "--domain", "workflow", "--compare", str(new_pay), "--depth", "3", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code3, doc3["status"]), (3, "NO_DIFFERENCE"))
        self.assertEqual(doc3["model"]["reason_code"], "DEPTH_LIMIT")
        self.assertEqual(doc3["model"]["search"]["horizon"], 3)
        self.assertTrue(doc3["model"]["search"]["exhaustive_within_horizon"])
        self.assertFalse(doc3["model"]["search"]["reached_closure"])
        self.assertIn("does NOT establish full indistinguishability", doc3["scope"])

        code_cap, doc_cap, _ = self.run_dist_json(
            "--domain", "workflow", "--compare", str(new_pay), "--max-states", "2", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code_cap, doc_cap["status"]), (3, "INCOMPLETE"))
        self.assertEqual(doc_cap["model"]["reason_code"], "STATE_BUDGET")
        self.assertFalse(doc_cap["model"]["search"]["exhaustive_within_horizon"])

        code4, doc4, _ = self.run_dist_json(
            "--domain", "workflow", "--compare", str(new_pay), "--depth", "4", str(PAYMENT_SPEC), str(PAYMENT_OBS)
        )
        self.assertEqual((code4, doc4["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(
            doc4["model"]["input_sequence"],
            ["submit_payment", "dispatch_async_checks", "retry_gateway_timeout", "retry_gateway_timeout"],
        )

    # ------------------------------------------------------------------ Criterion 2: 1st succeeds, 2nd rejected
    def test_require_enabled_payment(self):
        args = ("conformance", "--domain", "workflow", str(PAYMENT_SPEC), str(PAYMENT_OBS),
                "--require-enabled", "--require-action-coverage", "--json",
                "--episodes", "20", "--depth", "12", "--seed", "1")
        targets = [(sys.executable, "-B", self.payment_impl)]
        if node := shutil.which("node"):
            targets.append((node, self.payment_impl.with_suffix(".mjs")))
        for target in targets:
            with self.subTest(target=target):
                ok = run_xiryu(*args, "--cmd", _cmd(*target))
                self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
                doc = json.loads(ok.stdout)
                self.assertEqual(doc["status"], "CONFORMS")
                self.assertTrue(doc["settings"]["require_enabled"])
                self.assertEqual(doc["settings"]["parallel_rate"], 0)
                self.assertEqual(doc["coverage"]["actions_never_applied"], [])
                self.assertGreater(doc["stats"]["rejected"], 0)

                bad = run_xiryu(*args, "--cmd", _cmd(*target, "1"))
                self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
                failure = json.loads(bad.stdout)["violation"]
                self.assertEqual(failure["reason_code"], "ENABLED_REJECTED")
                last = failure["log"][-1]
                self.assertEqual(last["action"], "retry_gateway_timeout")
                self.assertEqual(last["state"]["auth_retries"], 1)
                self.assertEqual(last["outcome"], "rejected")

        conflict = run_xiryu(*args, "--parallel-rate", "1", "--cmd", _cmd(*targets[0]))
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("serial execution", conflict.stdout + conflict.stderr)

    def test_first_succeeds_second_rejected_preserves_trace_refine_vs_conformance_semantics(self):
        """1st retry succeeds (`applied`), 2nd retry is `rejected` (state unchanged):
        - serial `trace refine` against 2-retry spec -> REFINEMENT_VIOLATED (REJECTION_GUARD_TRUE)
        - `#29` `conformance` against 2-retry spec -> CONFORMS (per-step rejection allowed; applied >= 1)
        - `#29` `conformance` when ALL retries rejected -> CONFORMANCE_VIOLATED (NEVER_APPLIED)
        - `distinguish --cmd` separates exact_observation (matches 1-retry; 2-retry gets REJECTION_GUARD_TRUE)
          from conformance_semantics (both CONFORMS on 1st-ok/2nd-rejected; both NEVER_APPLIED on reject-all).
        """
        new_pay = self.write(
            "payment_1retry.dsl",
            PAYMENT_SPEC.read_text(encoding="utf-8")
            .replace("auth_retries < 2", "auth_retries < 1")
            .replace("auth_retries > 2", "auth_retries > 1"),
        )
        trace_jsonl = self.root / "replayed.jsonl"

        # 1. Distinguish + replay against 1-retry implementation (1st retry applied, 2nd retry rejected)
        code, doc, _ = self.run_dist_json(
            "--domain", "workflow",
            "--compare", str(new_pay),
            "--cmd", _cmd(sys.executable, "-B", self.payment_impl, "1"),
            "--trace-out", str(trace_jsonl),
            str(PAYMENT_SPEC),
            str(PAYMENT_OBS),
        )
        self.assertEqual((code, doc["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc["replay"]["status"], "MATCHES_RIGHT")
        ev = doc["replay"]["evaluation"]
        # Exact observation contract (aligned with serial trace refine): left fails with REJECTION_GUARD_TRUE
        self.assertEqual(ev["exact_observation"]["matches_model"], "right")
        self.assertFalse(ev["exact_observation"]["left"]["matches"])
        self.assertEqual(ev["exact_observation"]["left"]["reason_code"], "REJECTION_GUARD_TRUE")
        self.assertTrue(ev["exact_observation"]["right"]["matches"])
        # #29 conformance contract: per-step rejection with unchanged state allowed + retry was applied once -> CONFORMS!
        self.assertEqual(ev["conformance_semantics"]["left"]["status"], "CONFORMS")
        self.assertEqual(ev["conformance_semantics"]["right"]["status"], "CONFORMS")

        # 2. Serial `trace refine` on the exact same recorded JSONL agrees: left = REJECTION_GUARD_TRUE, right = CONFORMS
        tr_left = run_xiryu(
            "trace", "refine", "--domain", "workflow", "--jsonl", "--json",
            str(PAYMENT_SPEC), str(PAYMENT_OBS), str(trace_jsonl),
        )
        self.assertEqual(tr_left.returncode, 1, tr_left.stdout + tr_left.stderr)
        tr_left_doc = json.loads(tr_left.stdout)
        self.assertEqual(tr_left_doc["status"], "REFINEMENT_VIOLATED")
        self.assertEqual(tr_left_doc["traces"][0]["reason_code"], "REJECTION_GUARD_TRUE")

        tr_right = run_xiryu(
            "trace", "refine", "--domain", "workflow", "--jsonl", "--json",
            str(new_pay), str(PAYMENT_OBS), str(trace_jsonl),
        )
        self.assertEqual(tr_right.returncode, 0, tr_right.stdout + tr_right.stderr)
        self.assertEqual(json.loads(tr_right.stdout)["status"], "CONFORMS")

        # 3. Direct `#29` `conformance --domain workflow` on the 1-retry impl against the 2-retry spec -> CONFORMS!
        cf_once = run_xiryu(
            "conformance", "--domain", "workflow", "--json",
            "--episodes", "6", "--depth", "8", "--seed", "1",
            str(PAYMENT_SPEC), str(PAYMENT_OBS),
            "--cmd", _cmd(sys.executable, "-B", self.payment_impl, "1"),
        )
        self.assertEqual(cf_once.returncode, 0, cf_once.stdout + cf_once.stderr)
        cf_once_doc = json.loads(cf_once.stdout)
        self.assertEqual(cf_once_doc["status"], "CONFORMS")
        self.assertEqual(cf_once_doc["spec_domain"], "workflow")
        self.assertEqual(cf_once_doc["translation_validation"]["status"], "PASS")
        self.assertTrue(cf_once_doc["translation_validation"]["transitions_included"])
        self.assertEqual(cf_once_doc["action_name_mapping"]["retry_gateway_timeout"], "act_retry_gateway_timeout")

        # 4. Direct `#29` `conformance --domain workflow` on reject_all impl -> CONFORMANCE_VIOLATED (NEVER_APPLIED)!
        cf_never = run_xiryu(
            "conformance", "--domain", "workflow", "--json",
            "--episodes", "6", "--depth", "8", "--seed", "1",
            str(PAYMENT_SPEC), str(PAYMENT_OBS),
            "--cmd", _cmd(sys.executable, "-B", self.payment_impl, "1", "reject_all"),
        )
        self.assertEqual(cf_never.returncode, 1, cf_never.stdout + cf_never.stderr)
        cf_never_doc = json.loads(cf_never.stdout)
        self.assertEqual(cf_never_doc["status"], "CONFORMANCE_VIOLATED")
        self.assertEqual(cf_never_doc["violation"]["reason_code"], "NEVER_APPLIED")

        # 5. Distinguish + replay on reject_all impl -> MISMATCH_BOTH (exit 1) and NEVER_APPLIED in conformance_semantics!
        code_n, doc_n, _ = self.run_dist_json(
            "--domain", "workflow",
            "--compare", str(new_pay),
            "--cmd", _cmd(sys.executable, "-B", self.payment_impl, "1", "reject_all"),
            str(PAYMENT_SPEC),
            str(PAYMENT_OBS),
        )
        self.assertEqual((code_n, doc_n["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_n["replay"]["status"], "MISMATCH_BOTH")
        self.assertEqual(doc_n["replay"]["evaluation"]["conformance_semantics"]["left"]["reason_code"], "NEVER_APPLIED")
        self.assertEqual(doc_n["replay"]["evaluation"]["conformance_semantics"]["right"]["reason_code"], "NEVER_APPLIED")

    def test_declarative_conformance_ambiguous_names_steps0_and_python_domain_rejected(self):
        # steps 0 declarative spec still runs 1-step DRAT TV covering transitions!
        s0 = self.write(
            "s0.dsl",
            "mode bmc\nsteps 0\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
        )
        s0_obs = self.write("s0_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        plan = {
            "handshake": [{"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}],
            "reset": [{"state": {"x": False}}],
            "step": [{"outcome": "applied", "state": {"x": True}}, {"outcome": "rejected", "state": {"x": True}}],
        }
        p = run_xiryu(
            "conformance", "--domain", "protocol", "--json", "--episodes", "1", "--depth", "2",
            str(s0), str(s0_obs), "--cmd", self.scripted_cmd(plan),
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["status"], "CONFORMS")
        self.assertTrue(doc["translation_validation"]["transitions_included"])

        # Ambiguous action name (`go` vs `act_go`) fails closed with exit 2.
        ambig = self.write(
            "ambig.dsl",
            "mode bmc\nsteps 2\nvar x\ninit not x\naction go: not x => next.x\naction act_go: false => next.x\nforbid false\n",
        )
        p_amb = run_xiryu(
            "conformance", "--domain", "protocol", "--episodes", "1", "--depth", "1",
            str(ambig), str(s0_obs), "--cmd", self.scripted_cmd(plan),
        )
        self.assertEqual(p_amb.returncode, 2)
        self.assertIn("ambiguous", p_amb.stderr)

        # Python DSFL rejected with exit 2.
        p_py = run_xiryu(
            "conformance", "--domain", "approval_flow", str(s0), str(s0_obs), "--cmd", self.scripted_cmd(plan)
        )
        self.assertEqual(p_py.returncode, 2)
        self.assertIn("ERROR", p_py.stderr)

    # ------------------------------------------------------------------ Criterion 5: replay verdicts, protocol errors, mismatch
    def test_replay_booking_correct_vs_guard_bug_and_deadlock(self):
        code_ok, doc_ok, _ = self.run_dist_json(
            "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "correct"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual((code_ok, doc_ok["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_ok["model"]["input_sequence"], ["close", "book"])
        self.assertEqual(doc_ok["replay"]["status"], "MATCHES_LEFT")
        self.assertEqual(doc_ok["replay"]["evaluation"]["conformance_semantics"]["left"]["status"], "CONFORMS")
        self.assertEqual(doc_ok["replay"]["evaluation"]["conformance_semantics"]["right"]["reason_code"], "NEVER_APPLIED")

        code_bug, doc_bug, _ = self.run_dist_json(
            "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "guard_bug"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual((code_bug, doc_bug["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_bug["replay"]["status"], "MATCHES_RIGHT")
        self.assertEqual(doc_bug["replay"]["evaluation"]["conformance_semantics"]["left"]["reason_code"], "GUARD_FALSE")
        self.assertEqual(doc_bug["replay"]["evaluation"]["conformance_semantics"]["right"]["status"], "CONFORMS")

        code_dl, doc_dl, _ = self.run_dist_json(
            "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "deadlock"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual((code_dl, doc_dl["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_dl["replay"]["status"], "MISMATCH_BOTH")

    def test_replay_protocol_errors_and_response_mismatches(self):
        hs_ok = {"protocol": "xiryu-stdio/v1", "env": ["close"], "parallel": False}
        s3_open = {"phase": "OPEN", "capacity": 3, "bookings": [], "log": []}
        s3_closed = {"phase": "CLOSED", "capacity": 3, "bookings": [], "log": []}

        # Protocol errors -> exit 2 (fail closed, empty stdout)
        proto_cases = [
            ("wrong_proto", {"handshake": [{"protocol": "xiryu-stdio/v99", "env": [], "parallel": False}]}),
            ("malformed_json", {"handshake": ["__RAW__not-json"]}),
            ("bad_outcome", {"handshake": [hs_ok], "reset": [{"state": s3_open}], "step": [{"outcome": "bogus", "state": s3_closed}]}),
            ("early_exit", {"handshake": [hs_ok], "reset": ["__EXIT__"]}),
            ("nonzero_exit", {"handshake": [hs_ok], "reset": [{"state": s3_open}], "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "rejected", "state": s3_closed},
            ], "__exit__": 1}),
            ("trailing_stdout", {"handshake": [hs_ok], "reset": [{"state": s3_open}], "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "rejected", "state": s3_closed},
            ], "__trail__": True}),
            ("timeout", {"handshake": ["__SLEEP__"]}),
        ]
        for label, plan in proto_cases:
            with self.subTest(proto_error=label):
                extra = ["--timeout", "0.3"] if label == "timeout" else []
                code, _, err = self.run_dist_json(
                    "--mutant", "M1", *extra,
                    "--cmd", self.scripted_cmd(plan),
                    str(BOOKING_SPEC), str(BOOKING_OBS),
                )
                self.assertEqual(code, 2, f"{label}: {err}")
                self.assertIn("[xiryu] ERROR:", err)

        # Response mismatch: wrong state on step 2 (neither 3 nor 2 seats -> 1 seat) -> exit 1 (REPLAY_MISMATCH)
        plan_wrong_state = {
            "handshake": [hs_ok],
            "reset": [{"state": s3_open}],
            "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "applied", "state": {"phase": "CLOSED", "capacity": 3, "bookings": ["a", "b"], "log": []}},
            ],
        }
        code_ws, doc_ws, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_wrong_state), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_ws, doc_ws["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_ws["replay"]["status"], "MISMATCH_BOTH")
        self.assertEqual(doc_ws["replay"]["reason_code"], "RESPONSE_MISMATCH")

        # Response mismatch: outcome == "error" -> exit 1 (IMPLEMENTATION_ERROR)
        plan_err = {
            "handshake": [hs_ok],
            "reset": [{"state": s3_open}],
            "step": [{"outcome": "error", "detail": "boom"}],
        }
        code_er, doc_er, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_err), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_er, doc_er["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_er["replay"]["reason_code"], "IMPLEMENTATION_ERROR")

        # Response mismatch: rejected with changed state -> exit 1 (REJECTED_STATE_CHANGED)
        plan_rej_chg = {
            "handshake": [hs_ok],
            "reset": [{"state": s3_open}],
            "step": [
                {"outcome": "applied", "state": s3_closed},
                {"outcome": "rejected", "state": {"phase": "CLOSED", "capacity": 3, "bookings": ["a"], "log": []}},
            ],
        }
        code_rc, doc_rc, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_rej_chg), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_rc, doc_rc["status"]), (1, "REPLAY_MISMATCH"))
        self.assertEqual(doc_rc["replay"]["reason_code"], "REJECTED_STATE_CHANGED")

        # Projection failure (unmapped field) -> exit 5 (INVALID_TRACE)
        plan_unmapped = {
            "handshake": [hs_ok],
            "reset": [{"state": {**s3_open, "extra_unmapped": 42}}],
        }
        code_it, doc_it, _ = self.run_dist_json(
            "--mutant", "M1", "--cmd", self.scripted_cmd(plan_unmapped), str(BOOKING_SPEC), str(BOOKING_OBS)
        )
        self.assertEqual((code_it, doc_it["status"]), (5, "INVALID_TRACE"))
        self.assertEqual(doc_it["replay"]["status"], "INVALID_TRACE")
        self.assertEqual(doc_it["replay"]["reason_code"], "UNMAPPED_FIELD")

    def pair(self, body: str, change: tuple[str, str], obs: str) -> list[str]:
        left = self.write("l.xry", "mode bmc\nsteps 2\n" + body + "invariant true\n")
        self.assertIn(change[0], body)
        right = self.write("r.xry", "mode bmc\nsteps 2\n" + body.replace(*change) + "invariant true\n")
        return ["--compare", str(right), str(left), str(self.write("o.toml", 'schema = "xiryu-obs/v1"\n' + obs))]

    def test_every_action_of_the_layer_is_checked_for_nondeterminism(self):
        for last, code in (("next.y", 0), ("havoc(y)", 2)):
            args = self.pair("var x\nvar y\ninit not x and not y\naction a: true => next.x\n"
                             f"action b: false => next.y\naction c: false => next.y\naction d: true => {last}\n",
                             ("a: true", "a: false"), '[map]\nx = "$.x"\ny = "$.y"\n')
            got, _, err = self.run_dist_json(*args)
            self.assertEqual(got, code, err)
            self.assertEqual("nondeterministic action `d`" in err, code == 2)

    def test_hints_name_the_shortest_observation_and_exposed_variables(self):
        # `h` differs after two steps and `k` after one.
        body = ("int n 0..2\nvar h\nvar k\ninit n == 0 and not h and not k\n"
                "action one: n == 0 => next.n == 1 and next.k\naction two: n == 1 => next.n == 2 and next.h\n")
        args = self.pair(body, ("next.k", "not next.k"), 'hidden = ["h", "k"]\n[map]\nn = "$.n"\n')
        right = self.root / "r.xry"
        right.write_text(right.read_text(encoding="utf-8").replace("next.h", "not next.h"), encoding="utf-8")
        code, doc, _ = self.run_dist_json(*args)
        self.assertEqual(code, 3)
        self.assertEqual([(h["variable"], h["input_sequence"]) for h in doc["model"]["suggested_observations"]],
                         [("k", ["one"]), ("h", ["one", "two"])])
        # A difference that needs an env action and a hidden variable.
        body = ("var x\nvar h\ninit not x and not h\naction go: true => next.x\n"
                "#: x.conformance.role: env\naction tick: true => next.h\n")
        code, doc, _ = self.run_dist_json(*self.pair(body, ("next.h", "not next.h"), 'hidden = ["h"]\n[map]\nx = "$.x"\n'))
        self.assertEqual(code, 3)
        hint, = doc["model"]["suggested_env_actions"]
        self.assertEqual((hint["actions"], hint["input_sequence"]), (["tick"], ["tick"]))
        self.assertEqual(hint["requires_observations"], ["h"])

    def test_replay_compares_mapped_variables_only(self):
        # `h` is already true when the models diverge.
        args = self.pair("int n 0..2\nvar h\ninit n == 0 and not h\naction one: n == 0 => next.n == 1 and next.h\n"
                         "action two: n == 1 => next.n == 2\n", ("next.n == 2", "next.n == 0"),
                         'hidden = ["h"]\n[map]\nn = "$.n"\n')
        plan = {"handshake": [{"protocol": "xiryu-stdio/v1"}], "reset": [{"state": {"n": 0}}],
                "step": [{"outcome": "applied", "state": {"n": n}} for n in (1, 2)]}
        code, doc, _ = self.run_dist_json(*args, "--cmd", self.scripted_cmd(plan))
        self.assertEqual((code, doc["replay"]["status"]), (0, "MATCHES_LEFT"))

    def test_replay_carries_ghosts_from_step_to_step(self):
        args = self.pair("int n 0..2\ninit n == 0\naction one: n == 0 => next.n == 1\naction two: n == 1 => next.n == 2\n",
                         ("next.n == 2", "next.n == 0"),
                         '[map]\nn = "ghost.g"\n[ghost.g]\ntype = "int"\nrange = [0, 2]\ninit = "0"\nnext = "ghost.g + $.d"\n')
        plan = {"handshake": [{"protocol": "xiryu-stdio/v1"}], "reset": [{"state": {"d": 1}}],
                "step": [{"outcome": "applied", "state": {"d": 1}}]}
        code, doc, err = self.run_dist_json(*args, "--cmd", self.scripted_cmd(plan))
        self.assertEqual((code, doc.get("replay", {}).get("status")), (0, "MATCHES_LEFT"), err or doc)

    def test_replay_names_the_mismatch_and_stops_when_neither_model_is_left(self):
        body = "int n 0..2\ninit n == 0\naction one: n == 0 => next.n == 1\naction two: n == 1 => next.n == 2\n"
        args = self.pair(body, ("n == 1 => next.n == 2", "false => next.n == 2"), '[map]\nn = "$.n"\n')

        def replay(*steps):
            plan = {"handshake": [{"protocol": "xiryu-stdio/v1"}], "reset": [{"state": {"n": 0}}],
                    "step": [{"outcome": o, "state": {"n": n}} for o, n in steps]}
            return self.run_dist_json(*args, "--cmd", self.scripted_cmd(plan))

        code, doc, _ = replay(("applied", 1), ("applied", 2))
        self.assertEqual((code, doc["replay"]["status"]), (0, "MATCHES_LEFT"))
        self.assertEqual(doc["replay"]["evaluation"]["exact_observation"]["right"]["reason_code"], "GUARD_FALSE")
        code, doc, _ = replay(("applied", 2), ("applied", 2))
        self.assertEqual((code, doc["replay"]["status"]), (1, "MISMATCH_BOTH"))
        self.assertEqual(doc["replay"]["measured"]["stopped_early_at"], 1)
        self.assertEqual(doc["replay"]["measured"]["completed_steps"], 1)

    def test_step0_initial_divergence_and_human_text_separation(self):
        left = self.write("init_f.xry", "mode bmc\nsteps 2\nvar x\ninit not x\naction flip: true => next.x\nforbid false\n")
        right = self.write("init_t.xry", "mode bmc\nsteps 2\nvar x\ninit x\naction flip: true => next.x\nforbid false\n")
        obs = self.write("init_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nx = "$.x"\n')
        hs = {"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}

        code_l, doc_l, _ = self.run_dist_json(
            "--compare", str(right),
            "--cmd", self.scripted_cmd({"handshake": [hs], "reset": [{"state": {"x": False}}]}),
            str(left), str(obs),
        )
        self.assertEqual((code_l, doc_l["status"]), (0, "DISTINGUISHED"))
        self.assertEqual(doc_l["model"]["diverging_step"], 0)
        self.assertEqual(doc_l["model"]["input_sequence"], [])
        self.assertEqual(doc_l["replay"]["status"], "MATCHES_LEFT")

        # Human text output separates Model, Replay, Exact observation, and Conformance semantics.
        proc = run_xiryu(
            "distinguish", "--mutant", "M1",
            "--cmd", _cmd(sys.executable, BOOKING_IMPL, "correct"),
            str(BOOKING_SPEC), str(BOOKING_OBS),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[distinguish] Model: DISTINGUISHED", proc.stdout)
        self.assertIn("[distinguish] Replay: MATCHES_LEFT", proc.stdout)
        self.assertIn("[distinguish] Exact observation:", proc.stdout)
        self.assertIn("[distinguish] Conformance semantics:", proc.stdout)
        self.assertIn("[xiryu] Scope:", proc.stdout)

    def test_dsl_role_qualified_conformance_roles_and_invalid_role_fail_closed(self):
        # Regression #63.5: role-qualified DSL transitions inherit `#: x.conformance.role:` and
        # invalid role values fail closed (exit 2).
        wf1 = self.write(
            "wf_env1.dsl",
            """mode bmc
horizon 2
states open, closed
initial open
flags done
roles ops
user alice: ops
user bob: ops
#: x.conformance.role: env
transition close: open -> closed by ops set done
forbid false
""",
        )
        wf2 = self.write(
            "wf_env2.dsl",
            """mode bmc
horizon 2
states open, closed
initial open
flags done
roles ops
user alice: ops
user bob: ops
#: x.conformance.role: env
transition close: open -> closed by ops when false set done
forbid false
""",
        )
        obs = self.write(
            "wf_env_obs.toml",
            """schema = "xiryu-obs/v1"
[map]
state = "$.state"
done = "$.done"
""",
        )
        code, doc, raw = self.run_dist_json(
            "--domain", "workflow", "--compare", str(wf2), str(wf1), str(obs),
        )
        self.assertEqual(code, 3, raw)
        self.assertEqual(doc["status"], "NO_DIFFERENCE")
        self.assertEqual(doc["roles"]["close by alice"], "env")
        self.assertEqual(doc["roles"]["close by bob"], "env")
        self.assertEqual(doc["model"]["reason_code"], "UNDRIVEN_ENV_ONLY")

        # Invalid role annotation on a role-qualified transition must fail closed (exit 2).
        wf_bogus = self.write(
            "wf_bogus.dsl",
            """mode bmc
horizon 2
states open, closed
initial open
flags done
roles ops
user alice: ops
user bob: ops
#: x.conformance.role: bogus_invalid_role
transition close: open -> closed by ops set done
forbid false
""",
        )
        proc = run_xiryu(
            "distinguish", "--domain", "workflow", "--compare", str(wf2), "--json", str(wf_bogus), str(obs),
        )
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        self.assertIn("bogus_invalid_role", proc.stderr)


if __name__ == "__main__":
    unittest.main()

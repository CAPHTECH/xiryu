"""Native `xiryu meta` (Issue #137 Phase 1b, from test_rust_meta_parity.py).

The byte-for-byte output of every meta case those parity tests ran is in the golden corpus
`messages`. What stays here is what a golden cannot hold: solver / kernel fault injection through a
CaDiCaL wrapper, structural checks on the `--json-out` report, and the standalone `xiryu-forge
meta-xry` / `decl-meta` commands agreeing with the native frontend."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from helpers import KERNEL_BIN, cadical_path, make_python_exe
from native_cli import REPO, forge_bin, run_exe, run_native


def _cadical() -> str:
    cad = cadical_path()
    if not cad or not Path(cad).is_file():
        raise AssertionError("cadical not found (set XIRYU_CADICAL)")
    return cad


def _norm(text: str) -> str:
    return re.sub(r"\d+\.\d+s", "<TIME>s", text)


_MAP_LOCKS_INC = (
    "map locked : alice | bob | carol -> bool = false\n"
    "set seen : alice | bob | carol = {alice}\n"
    "rule not locked[carol]\n"
)
_MAP_LOCKS = (
    "include inc_maps.xry\n"
    "mode bmc\n"
    "steps 3\n"
    "var busy\n"
    "init not busy\n"
    "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy and next.seen[k]\n"
    "# meta:allow-redundant\n"
    "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n"
    "forbid locked[alice] and locked[bob]\n"
    "invariant not locked[carol]\n"
)
_MAP_REQ = (
    "mode ltl\n"
    "steps 4\n"
    "set req : a | b = {}\n"
    "action raise(k in req): not req[k] => next.req[k]\n"
    "action serve(k in req): req[k] => not next.req[k]\n"
    "fair not req[a]\n"
    "always_eventually req[a] and req[b] -> not req[a]\n"
)
_XRY_INCLUDE = (
    "include inc_props.xry\n"
    "mode bmc\n"
    "steps 2\n"
    "int x 0..3\n"
    "init x == 0\n"
    "action approve: not approved => next.approved and unchanged(paid, x)\n"
    "action step: x < 2 => next.x == x + 1 and unchanged(approved, paid)\n"
    "# meta:allow-stronger\n"
    "forbid paid and not approved\n"
    "# meta:allow-redundant\n"
    "rule x <= 3\n"
    "forbid x >= 3\n"
)
_STATE_MACHINE = (
    "mode bmc\n"
    "steps 3\n"
    "states idle, active, done\n"
    "initial idle\n"
    "flags ok, finished\n"
    "transition start: idle -> active set ok\n"
    "transition skip: idle -> active\n"
    "transition finish: active -> done when ok set finished\n"
    "# meta:allow-redundant\n"
    "transition stay: done -> done\n"
    "invariant (state != done) or finished\n"
    "never (state == done) and not ok\n"
)
_FLAGS = ["--check-properties", "--traceability", "--check-reachability"]


class NativeMetaFaultInjectionTest(unittest.TestCase):
    """A CaDiCaL wrapper fails or lies on chosen queries; meta has no verdict (exit 2) and names the
    failure deterministically."""

    def _min_index(self, spec_name: str, spec_txt: str, first: tuple[str, str], later: tuple[str, str],
                   args: list[str]) -> None:
        """With `--jobs` > 1 two mutant queries fail; the error reported is always the first mutant's
        (min index), even when it finishes last."""
        real = _cadical()
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            spec = td / spec_name
            spec.write_text(spec_txt, encoding="utf-8")
            (a, b) = first
            wrapper = make_python_exe(
                td,
                "cad_delay_first",
                "import subprocess, time\n"
                "cnf = sys.argv[-2]\n"
                "lines = [l.strip() for l in open(cnf) if l.strip() and not l.startswith('p cnf')]\n"
                f"if lines.count({a!r}) == 1 and lines.count({b!r}) == 2:\n"
                "    time.sleep(0.25)\n"
                "    sys.stderr.write('ERR_FIRST_MUTANT\\n')\n"
                "    sys.exit(1)\n"
                f"if lines.count({later[0]!r}) == 1 and lines.count({later[1]!r}) == 2:\n"
                "    sys.stderr.write('ERR_LATER_MUTANT\\n')\n"
                "    sys.exit(1)\n"
                f"r = subprocess.run([{real!r}] + sys.argv[1:], capture_output=True, text=True)\n"
                "sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)\n",
            )
            for _ in range(3):
                p = run_native([*args, spec], env_extra={"XIRYU_CADICAL": str(wrapper)})
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("ERR_FIRST_MUTANT", p.stderr)
                self.assertNotIn("ERR_LATER_MUTANT", p.stderr)
                self.assertTrue(p.stderr.startswith("[xiryu] ERROR: "), p.stderr)

    def test_xry_parallel_worker_error_min_index_deterministic(self) -> None:
        # Mutant 0 deletes `rule not a` (one '-1 0', two '-2 0'); mutant 1 deletes `rule not b`.
        self._min_index("m1.xry", "mode bmc\nsteps 0\nvar a\nvar b\ninit not a\ninit not b\nrule not a\n"
                        "rule not b\nforbid a or b\n", ("-1 0", "-2 0"), ("-2 0", "-1 0"), ["meta"])

    def test_decl_parallel_worker_error_min_index_deterministic(self) -> None:
        # The first mutant deletes `assume not fa` ('-3 0' once, '-4 0' twice), the second `assume not fb`.
        self._min_index("m1_decl.dsl", "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nflags fa, fb\n"
                        "assume not fa\nassume not fb\ntransition stay: s0 -> s0\nforbid state == s1\n",
                        ("-3 0", "-4 0"), ("-4 0", "-3 0"), ["meta", "--domain", "state_machine", "--jobs", "2"])

    def test_reachability_reject_message_names_the_public_instance(self) -> None:
        # Every SAT answer to an action-reachability query (the CNF ends with an all-positive "some step fires
        # this action" clause) becomes UNSAT with an empty proof, so the kernel rejects it. The error names the
        # first instance by its public name; a spec without maps keeps its plain action name.
        real = _cadical()
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            wrapper = make_python_exe(
                td,
                "cad_reject_reach",
                "import subprocess\n"
                f"r = subprocess.run([{real!r}] + sys.argv[1:], capture_output=True, text=True)\n"
                "last = [l.split() for l in open(sys.argv[-2]) if l.strip()][-1][:-1]\n"
                "if r.returncode == 10 and all(int(x) > 0 for x in last):\n"
                "    open(sys.argv[-1], 'w').close()\n"
                "    print('s UNSATISFIABLE')\n"
                "    sys.exit(20)\n"
                "sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)\n",
            )
            cases = {
                "go(a)": "mode bmc\nsteps 1\nset m : a | b = {}\naction go(k in m): not m[k] => next.m[k]\nforbid false\n",
                "go": "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
            }
            for public, text in cases.items():
                with self.subTest(action=public):
                    spec = td / f"s{len(public)}.xry"
                    spec.write_text(text, encoding="utf-8")
                    p = run_native(["meta", "--check-reachability", spec], env_extra={"XIRYU_CADICAL": str(wrapper)})
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertEqual(
                        p.stderr,
                        f"[xiryu] ERROR: action reachability check for '{public}' failed (REJECTED): "
                        "REJECTED: Proof ended without deriving empty clause\n",
                    )


class NativeMetaReportTest(unittest.TestCase):
    """`--json-out` on map specs names everything by its public name (Issue #119)."""

    def _public_names(self, report: dict) -> list[str]:
        names = [w["label"] for w in report["weakening_mutants"] + report["liveness_support"]]
        names += [c["label"] for c in report["property_strengthening"]]
        for p in report["properties"]:
            names += [p["label"], *p["protecting_constraints"]]
        if report.get("reachability"):
            names += report["reachability"]["dead_actions"] + report["reachability"]["reachable_actions"]
        return names

    def _run(self, text: str, flags: list[str], inc: str | None = None, want_rc: int = 1) -> dict:
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            if inc is not None:
                (td / "inc_maps.xry").write_text(inc, encoding="utf-8")
            spec = td / "spec.xry"
            spec.write_text(text, encoding="utf-8")
            out = td / "o.json"
            p = run_native(["meta", *flags, "--json-out", out, spec])
            self.assertEqual(p.returncode, want_rc, p.stdout + p.stderr)
            return json.loads(out.read_text(encoding="utf-8"))

    def test_map_specs_report_public_names_and_source_lines(self) -> None:
        rep = self._run(_MAP_LOCKS, _FLAGS, inc=_MAP_LOCKS_INC)
        names = self._public_names(rep)
        self.assertTrue(names)
        self.assertEqual([n for n in names if "@" in n], [])
        # Mutations come from source lines, the included ones with their own file and line.
        self.assertEqual([w["label"].split(" ", 1)[0] for w in rep["weakening_mutants"]],
                         ["inc_maps.xry:3:", "spec.xry:6:", "spec.xry:8:"])
        rep = self._run(_MAP_REQ, ["--check-properties", "--check-liveness-support", *_FLAGS[1:]])
        self.assertEqual([n for n in self._public_names(rep) if "@" in n], [])


class SagaMetaReportTest(unittest.TestCase):
    """`meta --domain protocol --check-properties --traceability --json-out` on the idempotent saga (was compared
    between the Python and the Rust meta in test_rust_meta_parity). Its goldens are stored at level `rc`, because the
    traceability witnesses depend on the solver; their verdict holds the base verdict, the summary, every mutant's
    classification line (`[meta] VACUOUS (...): 'label'`, ...) and the `status` of every labelled row of the JSON
    report, so a swap of two mutants' classifications under a perturbed solver is refused (tests/golden/regen.py,
    `_META_CLASS` and `json_verdicts`). Pinned here as well: the report is written and parses, and everything in it
    that is not a solver witness (`violated_properties`, `protecting_constraints`; both moved under a
    `--phase=0 --lucky=0` CaDiCaL) is exact."""

    STABLE_SHA256 = "7dd839888102e72b4adc65c6b0e3e61ac068b311e31764b13632d7eb61fe7136"

    def test_report_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = Path(tmpdir) / "saga.json"
            p = run_native(["meta", "--domain", "protocol", "--check-properties", "--traceability", "--json-out", out,
                            "examples/api/idempotent_saga_safe.dsl"], timeout=300)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertTrue(out.is_file(), "the requested JSON report was not written")
            report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual({k: report[k] for k in ("domain", "base_status", "mode", "traceability_scope")},
                         {"domain": "protocol", "base_status": "VERIFIED", "mode": "ltl_complete",
                          "traceability_scope": "single_counterexample_witness"})
        self.assertEqual([len(report[k]) for k in ("properties", "weakening_mutants", "property_strengthening",
                                                   "liveness_support")], [6, 44, 11, 0])
        statuses = [m["status"] for m in report["weakening_mutants"]]
        self.assertEqual({s: statuses.count(s) for s in set(statuses)},
                         {"SURVIVED": 23, "CAUGHT": 13, "INCONCLUSIVE": 4, "VACUOUS": 4})
        for m in report["weakening_mutants"]:  # a caught mutant names what it violated; the others name nothing
            self.assertEqual(bool(m["violated_properties"]), m["status"] == "CAUGHT", m["label"])
        stable = dict(report)
        stable["properties"] = [{k: v for k, v in q.items() if k != "protecting_constraints"}
                                for q in report["properties"]]
        stable["weakening_mutants"] = [{k: v for k, v in m.items() if k != "violated_properties"}
                                       for m in report["weakening_mutants"]]
        digest = hashlib.sha256(json.dumps(stable, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(digest, self.STABLE_SHA256)


class StandaloneForgeMetaTest(unittest.TestCase):
    """`xiryu-forge meta-xry` / `decl-meta` (the forge's own CLI) give the native `xiryu meta` result:
    exit code, stdout and the --json-out report (the built-in template named by its resolved path)."""

    BUILTIN_SM = "<builtin:state_machine.toml>"

    def _same(self, sub: str, files: dict[str, str], args: list[str], want_rc: int) -> None:
        cad = _cadical()
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            for name, text in files.items():
                (td / name).write_text(text, encoding="utf-8")
            spec = td / next(iter(files.keys().__reversed__()))
            nat = run_native(["meta", *args, "--json-out", td / "nat.json", spec])
            cli = run_exe(forge_bin(), [sub, "--cadical", cad, "--kernel", KERNEL_BIN, *args,
                                        "--json-out", td / "cli.json", spec])
            self.assertEqual(nat.returncode, want_rc, nat.stdout + nat.stderr)
            self.assertEqual(cli.returncode, nat.returncode, cli.stderr)
            resolved = str(REPO / "xiryu-forge/declarative_templates/state_machine.toml")
            self.assertEqual(_norm(cli.stdout.replace(self.BUILTIN_SM, resolved)), _norm(nat.stdout))
            cli_data = json.loads((td / "cli.json").read_text(encoding="utf-8"))
            if cli_data.get("domain_source") == self.BUILTIN_SM:
                cli_data["domain_source"] = resolved
            self.assertEqual(cli_data, json.loads((td / "nat.json").read_text(encoding="utf-8")))

    def test_meta_xry(self) -> None:
        self._same("meta-xry", {"inc_props.xry": "var approved\nvar paid\ninit not approved and not paid\n",
                                "spec.xry": _XRY_INCLUDE}, _FLAGS, 1)
        self._same("meta-xry", {"nbsp.xry": "mode bmc\nsteps 1\nvar a\ninit not a\nrule not a\nforbid a\n"}, [], 0)
        self._same("meta-xry", {"inc_maps.xry": _MAP_LOCKS_INC, "spec.xry": _MAP_LOCKS}, _FLAGS, 1)

    def test_decl_meta(self) -> None:
        self._same("decl-meta", {"sm.dsl": _STATE_MACHINE},
                   ["--domain", "state_machine", "--jobs", "2", "--check-properties", "--traceability"], 0)

    def test_include_error_names_the_included_file(self) -> None:
        cad = _cadical()
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            (td / "inc_bad.xry").write_text("var a\nforbid ghost_var\n", encoding="utf-8")
            spec = td / "main_bad.xry"
            spec.write_text("include inc_bad.xry\nmode bmc\nsteps 1\n", encoding="utf-8")
            for p in (run_native(["meta", spec]),
                      run_exe(forge_bin(), ["meta-xry", "--cadical", cad, "--kernel", KERNEL_BIN, spec])):
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("inc_bad.xry:2:", p.stderr)


if __name__ == "__main__":
    unittest.main()

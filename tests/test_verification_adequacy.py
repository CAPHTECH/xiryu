"""Cross-check explicit adequacy options against controlled outcomes."""
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from native_cli import native_xiryu, REPO

sys.path.insert(0, str(REPO/"scripts"))
from paired_evidence import compare
from plan_bindings import Bindings
from source_review.probe import bucket
from source_review.survivors import compare as explain
from implementation_mutations import checked, ENTRY, sha

D = REPO/"research/execution-conditions"


def plan(*actions):
    return dict(schema="xiryu-test-plan/v1", domain="protocol", check_properties=True,
                cases=[dict(id=a, purpose="strict_probe", steps=[dict(action=a)]) for a in actions])


class Adequacy(unittest.TestCase):
    def test_paired(self):
        rows = [dict(id=i, unit=i < 6, basic=i < 4, extended=1 <= i <= 3 or i >= 8) for i in range(10)]
        methods = ["unit", "basic", "extended"]
        result = compare(rows, methods)
        gain = result["vs_unit"]["extended"]
        self.assertEqual((gain["gain_points"], gain["recovered"], gain["combined"]), (20, .5, .8))
        self.assertEqual(gain["additional"], [8, 9])
        self.assertEqual(gain["unit_only"], [0, 4, 5])
        self.assertEqual(compare([dict(id=1, extended=True)], methods)["rates"]["unit"], None)
        with self.assertRaises(ValueError):
            compare(rows+rows, methods)
        folder = REPO/"research/independent"
        first, second = [json.loads((folder/name).read_bytes()) for name in ("results.json", "later-results.json")]
        self.assertFalse(set(first["population"]) & set(second["population"]))
        for data in (first, second):
            self.assertEqual(data["summary"], compare(data["rows"], methods))
        self.assertEqual(len(second["summary"]["comparable"]), 4)
        self.assertEqual(len(second["summary"]["excluded"]), 5)

    def test_alias_reset_and_argument_types(self):
        recorder = Bindings("hash")
        recorder.reset("one")
        recorder.create(1, "A", "secret")
        recorder.create(2, "B", 1234)
        recorder.use(3, "A", 1234)
        recorder.use(4, "A", "secret")
        recorder.reset("two")
        recorder.use(1, "A", "secret")
        # conformance/bindings.rs checks this document.
        self.assertEqual(recorder.document, dict(schema="xiryu-bindings/v1", plan_sha256="hash", cases=[
            dict(id="one", events=[dict(step=1, create="A"), dict(step=2, create="B"),
                                   dict(step=3, use="A", actual="B"), dict(step=4, use="A", actual="A")]),
            dict(id="two", events=[dict(step=1, use="A", actual=None)])]))
        with self.assertRaises(ValueError):
            recorder.create(1, "A", 1.5)
        site = dict(measure="integer", threshold=2)
        self.assertEqual([bucket(v, site) for v in [1, 2, 3, True, [1, 2]]],
                         ["below", "equal", "above", "unknown", "unknown"])
        self.assertEqual(bucket([0, 0], dict(site, measure="length")), "equal")

    def test_unloaded_target(self):
        with tempfile.TemporaryDirectory() as td:
            source, marker = Path(td)/"src.py", Path(td)/"marker"
            source.write_text("pass")
            digest = sha(source.read_bytes())
            marker.write_text(digest)
            with self.assertRaisesRegex(ValueError, "not confirmed"):
                checked(["python", "-B", ENTRY, source, digest, marker], lambda: dict(outcome="killed"))

    def test_explanation_axes(self):
        def event(hits, value=1):
            return dict(events=[dict(hits=hits, calls=0, fields=dict(x=value))], kind="comparison")
        cases = [dict(id="reset", steps=[])]
        self.assertEqual(explain(event([]), event([]), cases)["reach"], "unobserved")
        diag = explain(event([1]), event([2]), cases)
        self.assertEqual((diag["hit_scope"], diag["infection"], diag["propagation"]),
                         ("snapshot_only", "changed", "no_difference_seen"))
        self.assertEqual(explain(event([1]), event([1], 2), cases)["propagation"], "changed")
        self.assertEqual(explain(event([None]), event([1]), cases)["infection"], "unknown")

    def test_conditions(self):
        doc = json.loads(subprocess.check_output([sys.executable, "-B", D/"run.py"], timeout=60))
        for key in ("before_expiry", "at_expiry", "after_expiry", "redelivery", "before", "after"):
            self.assertEqual(doc[key+"/ok"], dict(status="CONFORMS", exit=0, reason=None))
        for key in ("before_expiry/late", "hidden/late", "permissive/late", "hidden/ok", "permissive/ok"):
            self.assertEqual(doc[key]["status"], "CONFORMS")
        for key in ("at_expiry/late", "after/lost", "redelivery/duplicate"):
            self.assertEqual(doc[key], dict(status="CONFORMANCE_VIOLATED", exit=1, reason="EFFECT_MISMATCH"))
        for key in ("ab", "ba", "parallel"):
            self.assertEqual((doc[key]["status"], doc[key]["exit"]), ("CONFORMS", 0))
        self.assertEqual(doc["lost"]["status"], "NON_LINEARIZABLE")
        self.assertEqual(doc["lost"]["exit"], 1)
        self.assertEqual(doc["stdio_parallel"]["status"], "unsupported")

    def test_selection_reduction_and_retention(self):
        def invoke(code, *cmd):
            proc = subprocess.run([native_xiryu(), *cmd], text=True, capture_output=True, timeout=60)
            self.assertEqual(proc.returncode, code, proc.stderr or proc.stdout[:300])
            return json.loads(proc.stdout)
        with tempfile.TemporaryDirectory() as td:
            base, pool, report, out, reduced = [Path(td)/name for name in ("base", "pool", "run", "out", "short")]
            base.write_text(json.dumps(plan("before")))
            pool.write_text(json.dumps(plan("after", "at_expiry")))
            spec = ["--domain", "protocol", D/"model.dsl", D/"obs.toml"]
            cmd = shlex.join([sys.executable, "-B", str(D/"driver.py")])
            variants = ["--cmd", cmd+" ok", "--variant", "late", cmd+" late"]
            run = invoke(0, "conformance", *spec, "--plan", base, "--cmd", cmd+" ok", "--json")
            report.write_text(json.dumps(run))
            aliases = Path(td)/"aliases"
            bindings = Bindings(run["plan"]["sha256"])
            bindings.reset("before")
            bindings.use(1, "A", "unknown")
            aliases.write_text(json.dumps(bindings.document))
            result = invoke(3, "test", "plan", "guide", "--report", report, "--max-steps", "2",
                            "--analysis-out", Path(td)/"analysis", "--bindings", aliases, base, *spec)
            self.assertEqual(result["reason"], "binding_mismatch")
            tie = invoke(3, "test", "plan", "guide", "--strategy", "adequacy", "--report", report,
                         "--max-steps", "2", "--probes", pool, "--out", Path(td)/"tie", base, *spec)
            self.assertEqual(tie["reasons"][0]["tied"], ["after", "at_expiry"])
            self.assertEqual(tie["selected"], ["after"])
            full = Path(td)/"full"
            hold = invoke(3, "test", "plan", "guide", "--strategy", "adequacy", "--report", report,
                          "--max-steps", "1", "--probes", pool, "--out", full, base, *spec)
            self.assertEqual((hold["selected"], hold["written"], hold["extra_steps"]), ([], False, 0))
            self.assertEqual([r["skipped"] for r in hold["reasons"]], ["budget", "budget"])
            self.assertFalse(full.exists())
            selection = invoke(3, "test", "plan", "guide", "--strategy", "adequacy", "--report", report,
                               "--max-steps", "2", "--probes", pool, "--out", out, *variants, base, *spec)
            self.assertEqual(selection["selected"], ["at_expiry"])
            self.assertEqual(selection["replayed"], ["late"])
            summary = invoke(0, "test", "plan", "reduce", "--exploratory", "at_expiry", "--exploratory",
                             "before", *variants, "--out", reduced, out, *spec)
            self.assertEqual(summary["trials"][0]["kept"], "changed_detection")
            self.assertEqual(json.loads(reduced.read_bytes())["cases"], plan("at_expiry")["cases"])
            self.assertEqual(invoke(3, "test", "plan", "compare", out, reduced, *spec)["status"], "hold")

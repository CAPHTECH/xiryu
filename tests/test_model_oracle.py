"""Check the lockstep template, scoring and stored records of the model-oracle comparison offline."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from helpers import REPO

HERE = REPO / "research/model-oracle"
load = lambda name: json.loads((HERE / name).read_bytes())


def python(*args):
    proc = subprocess.run([sys.executable, "-B", *map(str, args)], capture_output=True, text=True, cwd=HERE)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return proc.stdout


class ModelOracle(unittest.TestCase):
    def test_credit_follows_the_first_failure_from_the_base(self):
        code = ("import json,sys; from evaluate import credits; "
                "print(json.dumps([credits(x) for x in json.loads(sys.argv[1])]))")
        lines = [[2, 2, None, 1], [2, 3, 3, None], [None, 2, None], [3, 1, None], [2, "?", None], [0, None]]
        self.assertEqual(json.loads(python("-c", code, json.dumps(lines))), [[2], [1, 3], [], [], [], []])

    def test_stored_summary_and_frozen_proposals(self):
        results = load("results.json")["summary"]
        self.assertEqual(json.loads(python("summarize.py", "grid.json", "judgement.json")), results)
        self.assertEqual(results["detected"], {"T": [11, 8, 11], "M": [6, 9, 10]})
        self.assertEqual(results["detection"], "no difference established")
        self.assertEqual(results["false_alarms"], {"T": [0, 0, 0], "M": [0, 0, 0]})
        self.assertEqual(sha256((HERE / "selected.json").read_bytes()).hexdigest(),
                         "cacbd21dac46242073facf93a176bad7033c66ed4eb8e548a6c1d14eea09f124")
        for listing in ("proposals.sha256", "freeze.sha256"):
            for line in (HERE / listing).read_text().splitlines():
                digest, name = line.split()
                self.assertEqual(sha256((HERE / name).read_bytes()).hexdigest(), digest, name)

    def test_disputed_judgements_do_not_change_the_reading(self):
        code = ("import json,sys; from summarize import summarize; g,j,x=[json.loads(a) for a in sys.argv[1:]]; "
                "j['cases'].update(dict.fromkeys(x,'TESTER_WRONG')); s=summarize(g,j); "
                "print(json.dumps([s['false_alarms'],s['false_alarm_reading']]))")
        boolean, url = ["T1/c09", "T2/c04", "T3/c02", "M3/c04"], ["M2/c06", "M3/c09"]
        for cases, t, m in ((["T2/c04"], [0, 1, 0], [0, 0, 0]), (boolean, [1, 1, 1], [0, 0, 1]),
                            (boolean + url, [1, 1, 1], [0, 1, 2])):
            out = json.loads(python("-c", code, json.dumps(load("grid.json")), json.dumps(load("judgement.json")),
                                    json.dumps(cases)))
            self.assertEqual(out, [{"T": t, "M": m}, "no difference established"])

    def test_lockstep_reports_result_error_and_state_through_conformance(self):
        with TemporaryDirectory() as temp:
            library, project = Path(temp, "lib"), Path(temp, "project")
            library.mkdir()
            project.mkdir()
            (library / "sample.py").write_text(
                "def first(xs): return xs[0]\n"
                "def push(xs, x):\n    xs.append(x)\n    return list(xs)\n"
                "def size(xs): return len(xs) + (len(xs) > 2)\n")
            (project / "model.py").write_text(
                "def first(xs): return xs[0] if xs else None\n"
                "def push(xs, x): return xs + [x]\n"
                "def size(xs): return len(xs)\n")
            (project / "cases.py").write_text(
                "from lockstep import C, S, V\n"
                "CASES = [C('ok', {'xs': [1]}, [S('first', V('xs')), S('size', V('xs'))]),\n"
                "         C('raises', {}, [S('size', []), S('first', [])]),\n"
                "         C('state', {'xs': [1]}, [S('push', V('xs'), 2)]),\n"
                "         C('result', {}, [S('size', [1, 2, 3])]),\n"
                "         C('invalid', {}, [S('absent')])]\n")
            out = Path(temp, "out.json")
            python("run_cases.py", "sample", library, project, out)
            rows = json.loads(out.read_text())
        self.assertEqual({k: (v["at"], v.get("kinds")) for k, v in rows.items()},
                         {"ok": (None, None), "raises": (2, ["error"]), "state": (1, ["state"]),
                          "result": (1, ["result"]), "invalid": (0, None)})
        self.assertEqual({k: (v["conformance"]["status"], v["conformance"]["exit"]) for k, v in rows.items()
                          if k != "invalid"},
                         {"ok": ("CONFORMS", 0), **{k: ("CONFORMANCE_VIOLATED", 1) for k in ("raises", "state", "result")}})


if __name__ == "__main__":
    unittest.main()

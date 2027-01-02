"""#529. Suggested tests are separate from measurements and are never auto-run."""
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

from helpers import REPO, requires_cadical, requires_kernel, run_xiryu

QUEUE = REPO / "examples/api/coverage"
OUTBOX = REPO / "research/observation/outbox"


@requires_cadical
@requires_kernel
class CandidateCli(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def compare(self, source, *flags, model=QUEUE/"model.dsl", obs=QUEUE/"obs.toml"):
        args = ["--api-coverage", "--domain", "protocol", "--source", str(source),
                *flags, str(model), str(obs)]
        before = run_xiryu("test", "source", *args)
        after = run_xiryu("test", "source", "--suggest-tests", *args)
        self.assertEqual((before.returncode, after.returncode), (3, 3), after.stderr)
        doc = json.loads(after.stdout)
        extra = doc.pop("test_candidates")
        self.assertEqual(doc, json.loads(before.stdout))
        return extra

    def test_static_guide(self):
        source = QUEUE / "queue.py"
        result = self.compare(source, "--driver", str(source), "--operation", "Queue.enqueue=submit")
        rows = {i["symbol"]: i for i in result["items"]}
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows["Queue.enqueue"]["case_id"], result["plan"]["cases"][0]["id"])
        self.assertIsNone(rows["Queue.count"]["case_id"])
        self.assertTrue(rows["Queue.count"]["python"])
        self.assertTrue(rows["Queue.__ior__"]["python"])

    def test_probe_omits_observed(self):
        source = QUEUE / "queue.py"
        result = self.compare(source, "--driver", str(source), "--operation", "Queue.enqueue=submit",
                              "--structure", "--probe-python", sys.executable)
        self.assertEqual({x["symbol"] for x in result["items"]}, {"Queue.count", "Queue.__ior__"})
        self.assertIsNone(result["plan"])

    def test_replay_without_importing_source(self):
        source = self.root / "untrusted.py"
        source.write_text("raise RuntimeError('must not import')\ndef submit(): pass\n")
        model, obs = OUTBOX / "model.dsl", OUTBOX / "reviewed.toml"
        result = self.compare(source, model=model, obs=obs)
        self.assertEqual(list(self.root.iterdir()), [source])
        plan = self.root / "plan.json"
        plan.write_text(json.dumps(result["plan"]))
        cmd = shlex.join([sys.executable, "-B", str(OUTBOX / "service.py")])
        for mode, code, verdict in [("", 0, "CONFORMS"), (" missing_message", 1, "CONFORMANCE_VIOLATED")]:
            proc = run_xiryu("conformance", "--domain", "protocol", str(model), str(obs),
                             "--plan", str(plan), "--cmd", cmd + mode)
            self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
            self.assertIn("[conformance] Result: " + verdict, proc.stdout)

    def test_unavailable_path_preserves_review(self):
        source = self.root / "source.py"
        source.write_text("def submit(): pass\n")
        model = self.root / "blocked.dsl"
        model.write_text((QUEUE/"model.dsl").read_text().replace("submit: not saved", "submit: saved"))
        result = self.compare(source, model=model)
        self.assertIsNone(result["plan"])
        self.assertTrue(result["plan_note"])
        self.assertIsNone(result["items"][0]["case_id"])

    def test_requires_api_coverage(self):
        proc = run_xiryu("test", "source", "--suggest-tests", "--domain", "protocol",
                         "--source", str(QUEUE/"queue.py"), str(QUEUE/"model.dsl"), str(QUEUE/"obs.toml"))
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(proc.stdout)
        self.assertIn("requires --api-coverage", proc.stderr)

    def test_rejected_probe_reuses_planned_steps(self):
        source = self.root / "driver.py"
        source.write_text("""def submit(): pass
def reset(): pass
def snapshot(): return {"saved": False}
def step(action):
    submit()
    return "rejected", None
""")
        args = ["--api-coverage", "--domain", "protocol", "--source", str(source),
                "--driver", str(source), "--probe-python", sys.executable, "--structure",
                str(QUEUE/"model.dsl"), str(QUEUE/"obs.toml")]
        proc = run_xiryu("test", "source", "--suggest-tests", *args)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        doc = json.loads(proc.stdout)
        item, = doc["test_candidates"]["items"]
        self.assertEqual(item["status"], "REJECTED_ONLY")
        case, = doc["test_candidates"]["plan"]["cases"]
        self.assertEqual(item["case_id"], case["id"])
        self.assertEqual(case["steps"], doc["probe"]["plan"]["cases"][0]["steps"])

    def test_probe_limit_changes_only_optional_path_search(self):
        model = self.root / "many.dsl"
        model.write_text((QUEUE/"model.dsl").read_text().replace("invariant true", "".join(
            f"action extra{i}: saved => next.saved\n" for i in range(16)) + "invariant true"))
        source = QUEUE / "queue.py"
        flags = ["--operation", "Queue.enqueue=submit", "--driver", str(source)]
        result = self.compare(source, *flags, model=model)
        self.assertIsNone(result["plan"])
        self.assertIn("at most 16", result["plan_note"])
        proc = run_xiryu("test", "source", "--suggest-tests", "--api-coverage", "--domain", "protocol",
                         "--source", str(source), "--probe-python", sys.executable, "--structure",
                         *flags, str(model), str(QUEUE/"obs.toml"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("at most 16", proc.stderr)
        self.assertFalse(proc.stdout)

    def test_all_observed_keeps_success(self):
        driver = self.root / "driver.py"
        driver.write_text("""def submit(): pass
def reset(): pass
def snapshot(): return {"saved": False}
def step(action):
    submit()
    return "applied", None
""")
        model = self.root / "loop.dsl"
        model.write_text((QUEUE/"model.dsl").read_text().replace(
            "not saved => next.saved", "true => not next.saved"))
        args = ["--api-coverage", "--domain", "protocol", "--source", str(driver),
                "--driver", str(driver), "--probe-python", sys.executable, "--structure",
                str(model), str(QUEUE/"obs.toml")]
        before = run_xiryu("test", "source", *args)
        after = run_xiryu("test", "source", "--suggest-tests", *args)
        self.assertEqual((before.returncode, after.returncode), (0, 0), after.stderr)
        doc = json.loads(after.stdout)
        self.assertEqual(doc.pop("test_candidates"), {"items": [], "plan": None, "plan_note": None})
        self.assertEqual(doc, json.loads(before.stdout))


class SequenceCli(unittest.TestCase):
    def test_opt_in_and_no_import(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "sequence.py"
            source.write_text("raise RuntimeError()\nclass Items:\n    def add(self, value): pass\n")
            args = ("--domain", "protocol", "--source", str(source),
                    str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
            bad = run_xiryu("test", "source", "--suggest-sequences", *args)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("--api-coverage", bad.stderr)
            old = run_xiryu("test", "source", "--api-coverage", "--suggest-tests", *args)
            for flags in ([], ["--suggest-tests"]):
                new = run_xiryu("test", "source", "--api-coverage", "--suggest-sequences", *flags, *args)
                self.assertEqual((new.returncode, old.returncode), (3, 3), new.stderr)
                report = json.loads(new.stdout)
                case, = report["test_candidates"].pop("sequences")
                self.assertEqual(case["symbol"], "Items.add")
                self.assertEqual(report, json.loads(old.stdout))

    def test_inherited_guide_and_previous_abbreviations(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "bag.py"
            source.write_text("class Bag(set): pass\n")
            args = ("--api-coverage", "--domain", "protocol", "--source", str(source),
                    str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
            proc = run_xiryu("test", "source", "--suggest-sequences", *args)
            self.assertEqual(proc.returncode, 3, proc.stderr)
            expected = json.loads(proc.stdout)
            cases = expected["test_candidates"].pop("sequences")
            self.assertEqual([case["symbol"] for case in cases], ["Bag.add", "Bag.discard"])
            for flag in ("--su", "--suggest", "--suggest-"):
                old = run_xiryu("test", "source", flag, *args)
                self.assertEqual(old.returncode, 3, old.stderr)
                self.assertEqual(json.loads(old.stdout), expected)


class SelectionCli(unittest.TestCase):
    def test_selection_is_opt_in(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "items.py"
            source.write_text("raise RuntimeError()\nclass Items(list): pass\nclass Partial:\n    def add(self, x): pass\n")
            args = ("--domain", "protocol", "--source", str(source),
                    str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
            bad = run_xiryu("test", "source", "--select-checks", *args)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("--select-checks requires --api-coverage", bad.stderr)
            for flags in ([], ["--suggest-sequences"]):
                before = run_xiryu("test", "source", "--api-coverage", "--suggest-tests", *flags, *args)
                after = run_xiryu("test", "source", "--api-coverage", "--select-checks", *flags, *args)
                self.assertEqual((before.returncode, after.returncode), (3, 3), after.stderr)
                doc = json.loads(after.stdout)
                selection = doc["test_candidates"].pop("selection")
                self.assertEqual(doc, json.loads(before.stdout))
                self.assertEqual([(c["symbol"], c["kind"]) for c in selection["selected"]],
                                 [("Items.__getitem__", "sequence"), ("Items.__setitem__", "sequence"),
                                  ("Items.__setitem__", "rejected_slice")])
                self.assertEqual([c["symbol"] for c in selection["deferred"]], ["Partial.add"])


class InheritedCli(unittest.TestCase):
    def test_opt_in(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "demo.py"
            source.write_text("raise RuntimeError()\nclass _Base(list): pass\nclass Seq(_Base):\n    def marker(self): pass\n")
            args = ("--domain", "protocol", "--source", str(source),
                    str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
            for flag in ("--include-inherited", "--compare-list"):
                bad = run_xiryu("test", "source", flag, *args)
                self.assertEqual(bad.returncode, 2)
                self.assertIn("--api-coverage", bad.stderr)

            def report(*flags):
                proc = run_xiryu("test", "source", "--api-coverage", *flags, *args)
                self.assertEqual(proc.returncode, 3, proc.stderr)
                return json.loads(proc.stdout)

            self.assertEqual([r["symbol"] for r in report()["operations"]], ["Seq.marker"])
            selected = report("--include-inherited", "--select-checks")
            compared = report("--compare-list", "--select-checks")
            cases = compared["test_candidates"].pop("list_comparisons")
            resets = compared["test_candidates"].pop("list_reinitializations")
            self.assertEqual([c["owner"] for c in resets], ["Seq"])
            scope = {}
            exec(resets[0]["python"], scope)
            scope["check_reinitialize"](list)
            self.assertFalse(any(r["symbol"].endswith(".__init__") for r in compared["operations"]))
            results = compared["test_candidates"].pop("list_result_types")
            self.assertEqual({c["symbol"] for c in results}, {"Seq.__add__", "Seq.__getitem__"})
            for case in results:
                scope = {}
                exec(case["python"], scope)
                scope["check_result_type"](list, list, exact=True)
            edits = compared["test_candidates"].pop("list_item_edits")
            self.assertEqual({c["symbol"] for c in edits}, {"Seq.__setitem__", "Seq.__delitem__"})
            for case in edits:
                scope = {}
                exec(case["python"], scope)
                scope["check"](list)
                scope["check_slices"](list)
            copies = compared["test_candidates"].pop("list_shallow_copies")
            self.assertEqual([c["owner"] for c in copies], ["Seq"])
            scope = {}
            exec(copies[0]["python"], scope)
            scope["check_shallow_copy"](list)
            self.assertFalse(any(r["symbol"].endswith(".__copy__") for r in compared["operations"]))
            self.assertEqual(compared, selected)
            self.assertEqual({c["symbol"] for c in cases},
                             {"Seq.extend", "Seq.insert", "Seq.pop", "Seq.reverse"})
            for case in cases:
                self.assertEqual(set(case), {"symbol", "assumption", "python"})
                scope = {}
                exec(case["python"], scope)
                self.assertEqual("check_self_extend" in scope, case["symbol"] == "Seq.extend")
            self.assertTrue(all(r["origin"] == "inherited_candidate"
                                for r in compared["operations"] if r["symbol"] != "Seq.marker"))

    def test_batch_result_type_example(self):
        class Batch(list):
            def __add__(self, other):
                return Batch(super().__add__(other))

            def __getitem__(self, key):
                value = super().__getitem__(key)
                return Batch(value) if isinstance(key, slice) else value

        import inspect
        import textwrap
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "batch.py"
            source.write_text(textwrap.dedent(inspect.getsource(Batch)))
            proc = run_xiryu("test", "source", "--domain", "protocol", "--api-coverage",
                             "--compare-list", "--source", str(source),
                             str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
            self.assertEqual(proc.returncode, 3, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["result"], "COVERAGE_INSUFFICIENT")
            cases = report["test_candidates"]["list_result_types"]
            self.assertCountEqual([c["symbol"] for c in cases], ["Batch.__add__", "Batch.__getitem__"])
            for case in cases:
                scope = {}
                exec(case["python"], scope)
                scope["check_result_type"](Batch, Batch, exact=case["symbol"] == "Batch.__getitem__")

    def test_shallow_copy_guide_example(self):
        # The guide's Log shares its list after copy.copy until __copy__ is added.
        shared = """class Log:
    def __init__(self, items=()):
        self.items = list(items)

    def __len__(self):
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    def append(self, item):
        self.items.append(item)
"""
        fixed = shared + """
    def __copy__(self):
        return type(self)(self.items)
"""
        guide = (REPO / "skills/xiryu/references/test-plans.md").read_text(encoding="utf-8")
        self.assertTrue(shared in guide, "Log example differs from the guide")
        self.assertTrue(fixed[len(shared):] in guide, "Log.__copy__ differs from the guide")
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "log.py"
            for text in (shared, fixed):
                source.write_text(text)
                proc = run_xiryu("test", "source", "--domain", "protocol", "--api-coverage",
                                 "--compare-list", "--source", str(source),
                                 str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
                self.assertEqual(proc.returncode, 3, proc.stderr)
                report = json.loads(proc.stdout)
                self.assertEqual(report["result"], "COVERAGE_INSUFFICIENT")
                case, = report["test_candidates"]["list_shallow_copies"]
                self.assertEqual(case["owner"], "Log")
                scope = {}
                exec(text + "\n" + case["python"], scope)
                if text is shared:
                    with self.assertRaisesRegex(AssertionError, "original after appending to the copy"):
                        scope["check_shallow_copy"](scope["Log"])
                else:
                    scope["check_shallow_copy"](scope["Log"])

    def test_typing_and_userlist_bases_get_suggestions(self):
        # #558: all three classes promise list semantics through a standard base.
        text = """from collections import UserList
import typing
from typing import MutableSequence
raise RuntimeError()
class Typed(typing.List[int]): pass
class User(UserList): pass
class Wrapped(MutableSequence[int]):
    def __init__(self, items=()): self.items = list(items)
    def __len__(self): return len(self.items)
    def __getitem__(self, i): return self.items[i]
    def __setitem__(self, i, v): self.items[i] = v
    def __delitem__(self, i): del self.items[i]
    def insert(self, i, v): self.items.insert(i, v)
"""
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "lists.py"
            source.write_text(text)
            args = ("--domain", "protocol", "--api-coverage", "--source", str(source),
                    str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
            plain = run_xiryu("test", "source", *args)
            proc = run_xiryu("test", "source", "--compare-list", *args)
        self.assertEqual((plain.returncode, proc.returncode), (3, 3), proc.stderr)
        self.assertEqual({r["symbol"].split(".")[0] for r in json.loads(plain.stdout)["operations"]}, {"Wrapped"})
        cases = json.loads(proc.stdout)["test_candidates"]
        owners = ["Typed", "User", "Wrapped"]
        self.assertCountEqual([c["owner"] for c in cases["list_shallow_copies"]], owners)
        self.assertCountEqual([c["symbol"] for c in cases["list_comparisons"]],
                              [f"{o}.{m}" for o in owners for m in ("extend", "insert", "pop", "reverse")])
        scope = {}
        exec(text.replace("raise RuntimeError()", "") + cases["list_shallow_copies"][0]["python"], scope)
        for owner, independent in (("Typed", True), ("User", True), ("Wrapped", False)):
            with self.subTest(owner=owner):
                if independent:
                    scope["check_shallow_copy"](scope[owner])
                else:
                    with self.assertRaisesRegex(AssertionError, "original after appending to the copy"):
                        scope["check_shallow_copy"](scope[owner])

    def test_item_edit_guide_example(self):
        # The guide's Track wraps a negative index instead of rejecting it.
        broken = """class Track(list):
    def __delitem__(self, key):
        if isinstance(key, int) and key < 0:
            key += len(self)
        super().__delitem__(key)
"""
        guard = """            if key < 0:
                raise IndexError("index out of range")
"""
        guide = (REPO / "skills/xiryu/references/test-plans.md").read_text(encoding="utf-8")
        self.assertTrue(broken in guide, "Track example differs from the guide")
        fixed = broken.replace("            key += len(self)\n", "            key += len(self)\n" + guard)
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "track.py"
            for text in (broken, fixed):
                source.write_text(text)
                proc = run_xiryu("test", "source", "--domain", "protocol", "--api-coverage",
                                 "--compare-list", "--source", str(source),
                                 str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
                self.assertEqual(proc.returncode, 3, proc.stderr)
                report = json.loads(proc.stdout)
                self.assertEqual(report["result"], "COVERAGE_INSUFFICIENT")
                cases = {c["symbol"]: c["python"] for c in report["test_candidates"]["list_item_edits"]}
                self.assertEqual(set(cases), {"Track.__setitem__", "Track.__delitem__"})
                scope = {}
                exec(text + "\n" + cases["Track.__delitem__"], scope)
                scope["check_slices"](scope["Track"])
                if text is broken:
                    with self.assertRaisesRegex(AssertionError, "step 1:.*IndexError"):
                        scope["check"](scope["Track"])
                else:
                    scope["check"](scope["Track"])

    def test_unordered_set_pop_is_not_list_pop(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "containers.py"
            source.write_text("class Bag(set): pass\nclass Sub(Bag): pass\nclass Ordered(list): pass\n")
            proc = run_xiryu("test", "source", "--domain", "protocol", "--api-coverage",
                             "--compare-list", "--source", str(source),
                             str(QUEUE / "model.dsl"), str(QUEUE / "obs.toml"))
            self.assertEqual(proc.returncode, 3, proc.stderr)
            cases = json.loads(proc.stdout)["test_candidates"]["list_comparisons"]
            self.assertEqual([c["symbol"] for c in cases if c["symbol"].endswith(".pop")], ["Ordered.pop"])

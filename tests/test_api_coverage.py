"""Frozen API evidence boundary (#527). A call is not a verdict on behavior."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from source_review import api_coverage as api


class ApiCoverage(unittest.TestCase):
    def test_surface(self):
        # Q1. Include both conditional definitions and operator protocols.
        source = """class ValuesView:
    if py2:
        def count(self): ...
    else:
        @property
        def count(self): ...
class Dict:
    def __ior__(self, other): ...
    def __init__(self): ...
    def _hidden(self): ...
    def step(self): ...
def submit():
    def local(): ...
def step(action): ...
def snapshot(): ...
def reset(): ...
class _Private:
    def method(self): ...
"""
        self.assertEqual(api.inventory(source), {
            "ValuesView.count": [3, 5], "Dict.__ior__": [8],
            "Dict.step": [11], "submit": [12]})

    def test_binding(self):
        # Q2. An explicit association never narrows the public inventory.
        symbols = {"A.put": [1], "B.put": [3], "C.peek": [4]}
        roles = {"send": "input", "put": "input"}
        self.assertEqual(api.bind(symbols, roles, ["A.put=send"]), {
            "A.put": ("send", "explicit"), "B.put": ("put", "name"),
            "C.peek": (None, "none")})
        for bad in (["A.put"], ["A.put=no"], ["A.put=send", "A.put=put"], ["X=put"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                api.bind(symbols, roles, bad)
        with self.assertRaises(ValueError):
            api.inventory("def _private(): pass")

    def test_evidence(self):
        # Q3. Only a call on the associated applied step counts as observed.
        names = ["send", "stop", "other", "never", "helper"]
        symbols = {name: [i] for i, name in enumerate(names, 1)}
        bindings = api.bind(symbols, {name: "input" for name in names[:-1]}, [])
        static = api.summarize(symbols, bindings, None)
        self.assertEqual(static["counts"]["NOT_MEASURED"], 4)
        traces = [[{}, dict(action="send", outcome="applied",
                            calls={"send": [], "other": [], "helper": []}),
                   dict(action="stop", outcome="rejected", calls={"stop": []})]]
        report = api.summarize(symbols, bindings, traces)
        rows = {op["symbol"]: op for op in report["operations"]}
        self.assertEqual([rows[n]["status"] for n in names],
                         ["OBSERVED", "REJECTED_ONLY", "UNEXERCISED", "UNEXERCISED", "UNMODELED"])
        self.assertEqual(report["counts"]["UNEXERCISED"], 2)
        self.assertEqual(sum(report["counts"].values()), 5)
        self.assertEqual(rows["other"]["observed_via"], ["send"])
        self.assertEqual(rows["helper"]["observed_via"], ["send"])
        self.assertEqual(rows["send"]["binding"], "name")
        self.assertEqual(rows["send"]["action"], "send")
        self.assertEqual(rows["send"]["lines"], [1])
        self.assertEqual(rows["helper"]["action"], None)

    def test_inherited_operator_was_already_available_in_m25_parent(self):
        # Q4. Parent inherits dict.__ior__ in Python 3.9+. C methods have no
        # Python entry frame. A matching action cannot change that.
        symbols = api.inventory("class SortedDict(dict):\n    def pop(self): ...\n")
        self.assertEqual(symbols["SortedDict.__ior__"], [])
        self.assertEqual(symbols["SortedDict.pop"], [2])
        bindings = api.bind(symbols, {"merge": "input"}, ["SortedDict.__ior__=merge"])
        report = api.summarize(symbols, bindings,
                               [[{}, dict(action="merge", outcome="applied", calls={})]])
        rows = {row["symbol"]: row for row in report["operations"]}
        self.assertEqual(rows["SortedDict.__ior__"]["status"], "NOT_MEASURED")
        self.assertEqual(rows["SortedDict.__ior__"]["origin"], "builtin_candidate")
        self.assertEqual(rows["SortedDict.pop"]["origin"], "source")
        self.assertEqual(rows["SortedDict.get"]["status"], "UNMODELED")

    def test_conditional_bindings_and_noncallable_constants(self):
        # Q5. A sibling or accessor must not disappear behind another call.
        source = """try:
    def send(): ...
except ImportError:
    pass
retry = send
class Client:
    def __enter__(self): ...
    def __exit__(self, *args): ...
    @property
    def ready(self): ...
    @ready.setter
    def ready(self, value): ...
    def put(self): ...
    enqueue = put
    timeout = 3
class Map(dict[str, int]): pass
def reset(): ...
"""
        symbols = api.inventory(source, driver=False)
        for name in ("send", "retry", "Client.__exit__", "Client.__enter__",
                     "Client.ready", "Client.ready[setter]", "Client.put",
                     "Client.enqueue", "Map.__ior__", "reset"):
            self.assertIn(name, symbols)
        self.assertNotIn("Client.timeout", symbols)
        bindings = api.bind(symbols, {"send": "input"}, ["retry=send"])
        report = api.summarize(symbols, bindings, [[{}, dict(action="send",
                               outcome="applied", calls={"send": []})]])
        rows = {r["symbol"]: r for r in report["operations"]}
        self.assertEqual(rows["retry"]["origin"], "alias_candidate")
        self.assertEqual(rows["retry"]["status"], "NOT_MEASURED")
        self.assertEqual(rows["send"]["status"], "OBSERVED")

    def test_visible_callable_assignments(self):
        # Q6. Assignment-only callables do not have a distinct traceable def.
        symbols = api.inventory("""class Items:
    def _get(self): ...
    def _set(self, val): ...
    value = property(_get, _set)
    clear = lambda self: None
    purge = clear
    delete = purge
    size = int(3)
""")
        self.assertEqual(set(symbols),
                         {"Items.value", "Items.value[setter]", "Items.clear",
                          "Items.purge", "Items.delete"})
        self.assertTrue(all(lines is None for lines in symbols.values()))


class InheritedApi(unittest.TestCase):
    def test_local_and_standard_bases(self):
        source = """from collections.abc import MutableSequence as Seq
class _Base:
    def index(self, item): ...
    def _hidden(self): ...
class Middle(_Base):
    def lookup(self): ...
class Child(Middle, Seq):
    def lookup(self): ...
class Leaf(Child):
    reverse = None
class Unrelated(External): pass
"""
        plain = api.inventory(source)
        self.assertNotIn("Child.index", plain)
        self.assertNotIn("Child.reverse", plain)
        expanded = api.inventory(source, include_inherited=True)
        report = api.summarize(expanded, api.bind(expanded, {"go": "input"},
                               ["Child.index=go", "Leaf.lookup=go"]), [])
        rows = {row["symbol"]: row for row in report["operations"]}
        for name in ("Child.index", "Child.reverse", "Middle.index", "Leaf.lookup", "Leaf.index"):
            self.assertEqual(rows[name]["origin"], "inherited_candidate")
            self.assertEqual(rows[name]["lines"], [])
        self.assertEqual(rows["Leaf.lookup"]["status"], "NOT_MEASURED")
        self.assertEqual(rows["Child.lookup"]["origin"], "source")
        self.assertEqual(rows["Child.lookup"]["lines"], plain["Child.lookup"])
        self.assertNotIn("Leaf.reverse", rows)
        self.assertNotIn("Child._hidden", rows)
        self.assertNotIn("Unrelated.reverse", rows)
        self.assertFalse(any(s.startswith("_Base.") for s in rows))

    def test_standard_list_bases(self):
        # #558: M39 missed a copy fix because typing.MutableSequence was ignored.
        def methods(source):
            symbols = api.inventory(source, include_inherited=True)
            self.assertTrue(all(lines == [] for name, lines in symbols.items() if name != "C.own"))
            return {name.partition(".")[2] for name in symbols} - {"own"}

        body = "(%s):\n    def own(self): pass\n"
        builtin = methods("class C" + body % "list")
        sequence = methods("from collections.abc import MutableSequence\nclass C" + body % "MutableSequence")
        userlist = methods("from collections import UserList\nclass C" + body % "UserList")
        self.assertLessEqual({"append", "pop", "copy", "sort", "__len__", "__getitem__", "__iter__"}, userlist)
        self.assertIn("__radd__", userlist)
        self.assertLessEqual({"append", "pop", "index", "count", "__iter__", "__contains__"}, sequence)
        self.assertNotIn("sort", sequence)
        for header, base, expected in (
            ("from typing import List", "List", builtin),
            ("from typing import List as L, TypeVar", "L[int]", builtin),
            ("import typing", "typing.List[int]", builtin),
            ("import typing as t", "t.MutableSequence[int]", sequence),
            ("from typing import MutableSequence", "MutableSequence[int]", sequence),
            ("import collections.abc", "collections.abc.MutableSequence", sequence),
            ("import collections", "collections.abc.MutableSequence", sequence),
            ("import collections.abc as cabc", "cabc.MutableSequence", sequence),
            ("import collections as c", "c.abc.MutableSequence", sequence),
            ("from collections import abc", "abc.MutableSequence[int]", sequence),
            ("from collections import abc as cabc", "cabc.MutableSequence", sequence),
            ("import collections", "collections.UserList", userlist),
            ("import collections as c", "c.UserList", userlist),
            ("import collections.abc", "collections.UserList", userlist),
            ("from collections import UserList as U", "U", userlist),
        ):
            with self.subTest(header=header, base=base):
                source = header + "\nclass C" + body % base
                self.assertEqual(methods(source), expected)
                self.assertEqual(list(api.inventory(source)), ["C.own"])
        immutable = methods("from typing import Sequence\nclass C" + body % "Sequence[int]")
        self.assertIn("index", immutable)
        self.assertNotIn("append", immutable)

    def test_required_methods_may_live_in_another_file(self):
        # #564: omegaconf ListConfig gets __len__ from a base in another module.
        from source_review.api_candidates import list_comparisons, list_item_edits, list_shallow_copies
        source = ("from collections.abc import MutableSequence\nfrom .base import Base\n"
                  "class C(Base, MutableSequence[int]):\n    def insert(self, index, item): pass\n")
        symbols = api.inventory(source, include_inherited=True)
        for name in ("__len__", "__getitem__", "__setitem__", "__delitem__"):
            self.assertEqual(symbols["C." + name], [])
        self.assertEqual(symbols["C.insert"], [4])
        operations = api.summarize(symbols, api.bind(symbols, {}, None), None)["operations"]
        rows = {row["symbol"]: row["origin"] for row in operations}
        self.assertEqual(rows["C.__len__"], "inherited_candidate")
        self.assertIn("C.insert", [case["symbol"] for case in list_comparisons(operations)])
        self.assertEqual(["C"], [case["owner"] for case in list_shallow_copies(operations)])
        self.assertEqual(2, len(list_item_edits(operations)))
        self.assertEqual(["C.insert"], list(api.inventory(source)))
        immutable = api.inventory("from typing import Sequence\nclass C(Sequence[int]): pass\n",
                                  include_inherited=True)
        self.assertIn("C.__len__", immutable)
        self.assertNotIn("C.insert", immutable)

    def test_later_import_replaces_local_class(self):
        source = "class List: pass\nfrom typing import List\nclass C(List[int]): pass\n"
        self.assertIn("C.append", api.inventory(source, include_inherited=True))

    def test_unknown_providers_are_not_guessed(self):
        # #558: a project module may export another meaning under the same name.
        for header, base in (
            ("from .typing import List", "List"),
            ("from project._compat import UserList", "UserList"),
            ("from typing import Dict", "Dict[int, int]"),
            ("from collections import List", "List"),
            ("from typing import UserList", "UserList"),
            ("import project.typing", "project.typing.List"),
            ("import typing as t", "typing.List"),
            ("import typing", "other.typing.List"),
            ("from typing import List", "project.List"),
            ("import project", "project.list"),
            ("import collections.abc as cabc", "cabc.UserList"),
            ("import collections.abc as cabc", "collections.abc.MutableSequence"),
            ("from project import abc", "abc.MutableSequence"),
            ("class Other:\n    from typing import List", "List"),
            ("from typing import List\nclass List: pass", "List"),
            ("", "typing.List"),
        ):
            with self.subTest(header=header, base=base):
                source = f"{header}\nclass C({base}):\n    def own(self): pass\n"
                self.assertEqual(list(api.inventory(source, include_inherited=True)), ["C.own"])

    def test_local_inheritance_only(self):
        src = "class _Parent:\n    def f(self): pass\nclass C(_Parent): pass\n"
        with self.assertRaises(ValueError):
            api.inventory(src)
        symbols = api.inventory(src, include_inherited=True)
        self.assertEqual(list(symbols), ["C.f"])

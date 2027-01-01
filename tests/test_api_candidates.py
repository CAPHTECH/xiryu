"""M27 (#529). Candidate generation must preserve the measured evidence."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from source_review.api_candidates import suggest


def row(symbol, status="UNMODELED", action=None):
    return dict(symbol=symbol, status=status, action=action, observed_via=[])


class ApiCandidates(unittest.TestCase):
    def test_shortest_shared_plan(self):
        # Q1. Missing bindings and unreachable actions cannot invent replay paths.
        ops = [row("Queue.send", "OBSERVED", "send"),
               row("Queue.put", "UNEXERCISED", "submit"),
               row("Queue.retry", "REJECTED_ONLY", "submit"),
               row("Queue.save", "NOT_MEASURED", "save"),
               row("Queue.other")]
        original = deepcopy(ops)
        result = suggest(ops, [("send",), ("start", "send", "submit"),
                               ("start", "submit")], "protocol", {"spec": "sha"})
        self.assertEqual(ops, original)
        self.assertEqual([x["symbol"] for x in result["items"]], [r["symbol"] for r in ops[1:]])
        self.assertEqual([x["status"] for x in result["items"]], [r["status"] for r in ops[1:]])
        self.assertEqual(len({x["review"] for x in result["items"]}), 4)
        plan = result["plan"]
        self.assertEqual(plan["schema"], "xiryu-test-plan/v1")
        self.assertEqual(plan["domain"], "protocol")
        self.assertEqual(plan["inputs"], {"spec": "sha"})
        self.assertTrue(plan["check_properties"])
        case, = plan["cases"]
        self.assertEqual(case["steps"], [{"action": "start"}, {"action": "submit"}])
        self.assertEqual(case["purpose"], "strict_probe")
        self.assertEqual([x["case_id"] for x in result["items"]], [case["id"], case["id"], None, None])
        self.assertTrue(all(x["python"] is None for x in result["items"]))

    def test_no_gap(self):
        result = suggest([row("done", "OBSERVED", "done")], [("done",)], "protocol", {})
        self.assertEqual(result["items"], [])
        self.assertIsNone(result["plan"])

    def test_collection_hypotheses(self):
        # Q2. The sample oracle comes from an explicit collection convention.
        # The test harness runs only the fixed generated snippets on local examples.
        ops = [row("ValuesView.count"), row("Dict.__ior__"), row("Seq.extend"),
               row("Seq.__setitem__"), row("count"), row("Queue.delete")]
        result = suggest(ops, [], "protocol", {})
        self.assertIsNone(result["plan"])
        count, union, extend, assign, function, unknown = result["items"]
        self.assertIsNone(function["python"])
        self.assertIsNone(unknown["python"])
        for item, subject in ((count, [7, 7]), (union, {2: 7, 1: 7}), (extend, [1]), (assign, [1])):
            with self.subTest(item=item["symbol"]):
                self.assertTrue(item["assumption"])
                ns = {}
                exec(item["python"], ns)
                ns["check"](subject)

    def test_inconsistent_key_iteration_and_wrong_count(self):
        # Q3. Membership in a mapping alone missed the M25 iteration problem.
        class Broken(dict):
            def __iter__(self):
                return iter((1, 2))

        class Wrong(list):
            def count(self, value):
                return 0

        for symbol, value in (("Map.__ior__", Broken({1: 7, 2: 7})), ("View.count", Wrong([7, 7]))):
            ns = {}
            exec(suggest([row(symbol)], [], "protocol", {})["items"][0]["python"], ns)
            with self.assertRaises(AssertionError):
                ns["check"](value)

    def test_empty_extend_probe_has_positive_control(self):
        # Calling only extend([]) cannot distinguish list.extend from a no-op.
        class Noop(list):
            def extend(self, values):
                pass

        ns = {}
        exec(suggest([row("Seq.extend")], [], "protocol", {})["items"][0]["python"], ns)
        with self.assertRaises(AssertionError):
            ns["check"](Noop([1]))


class SequenceCandidates(unittest.TestCase):
    def test_scope_and_purity(self):
        from source_review.api_candidates import sequences
        rows = [row("S.add", "OBSERVED"), row("add"), row("S.unknown"),
                row("S.discard"), row("S.add", "REJECTED_ONLY")]
        original = deepcopy(rows)
        cases = sequences(rows)
        self.assertEqual(rows, original)
        self.assertEqual([c["symbol"] for c in cases], ["S.discard", "S.add"])
        for case in cases:
            self.assertTrue(case["assumption"])
            self.assertNotIn(case["symbol"], case["python"])

    def test_sequences(self):
        from source_review.api_candidates import sequences

        class BadIndex(list):
            def __getitem__(self, key):
                if len(self) == 1500 and key == 1200:
                    return -1
                return super().__getitem__(key)

        class Stale(list):
            def __contains__(self, value):
                return False

        class Alias(set):
            def __copy__(self):
                return self

        class Ignore(set):
            def discard(self, value):
                pass

        for method, good, bad in (("__getitem__", list, BadIndex),
                                  ("__setitem__", list, Stale),
                                  ("add", set, Alias), ("discard", set, Ignore)):
            with self.subTest(method=method):
                case, = sequences([row("C." + method)])
                ns = {}
                exec(case["python"], ns)
                ns["check"](good)
                with self.assertRaises(AssertionError):
                    ns["check"](bad)

    def test_index_boundaries(self):
        from source_review.api_candidates import sequences
        case, = sequences([row("Seq.__getitem__")])
        ns = {}
        exec(case["python"], ns)
        for size, index in ((0, 0), (0, -1), (1, 0), (2, -1), (999, 998),
                            (1000, -1001), (1001, 1001)):
            class Fault(list):
                def __getitem__(self, key):
                    if len(self) == size and key == index:
                        return -1
                    return super().__getitem__(key)

            with self.subTest(size=size, index=index), self.assertRaises(AssertionError):
                ns["check"](Fault)


class CheckSelection(unittest.TestCase):
    def test_same_owner_support(self):
        from source_review.api_candidates import select_checks
        ops = [row("Container.__setitem__"), row("Container.__getitem__", "OBSERVED"),
               row("Else.__len__"), row("Other.add"), row("Other.__iter__"),
               row("Good.discard"), row("Good.__len__"), row("Good.__iter__", "OBSERVED"),
               row("discard"), row("Map.__getitem__"), row("Map.keys")]
        original = deepcopy(ops)
        result = select_checks(ops)
        self.assertEqual(ops, original)
        self.assertEqual([(c["symbol"], c["kind"]) for c in result["selected"]],
                         [("Container.__setitem__", "sequence"), ("Good.discard", "sequence")])
        deferred = {c["symbol"]: c for c in result["deferred"]}
        self.assertEqual(deferred["Container.__setitem__"]["kind"], "rejected_slice")
        self.assertIn("__len__", deferred["Container.__setitem__"]["reason"])
        self.assertIn("__len__", deferred["Other.add"]["reason"])
        self.assertIn("keys", deferred["Map.__getitem__"]["reason"])
        self.assertTrue(all("python" not in c for c in result["deferred"]))

    def test_rejection_oracle(self):
        from source_review.api_candidates import select_checks
        ops = [row("Bag." + m) for m in ("__setitem__", "__len__", "__getitem__")]
        result = select_checks(ops)
        case, = [c for c in result["selected"] if c["kind"] == "rejected_slice"]
        self.assertIn("ValueError", case["assumption"])
        ns = {}
        exec(case["python"], ns)

        class Ordered(list):
            failed = False

            def __setitem__(self, index, value):
                if index != slice(None, 1) or value != [3]:
                    raise RuntimeError("unexpected edit")
                self.failed = True
                raise ValueError("out of order")

        class LostMember(Ordered):
            def __contains__(self, key):
                return False if self.failed else super().__contains__(key)

        class InvalidStart(Ordered):
            def __contains__(self, key):
                return self.failed and super().__contains__(key)

        class Phantom(Ordered):
            def __contains__(self, key):
                return self.failed or super().__contains__(key)

        class WrongSize(Ordered):
            def __len__(self):
                return super().__len__() + self.failed

        class Reordered(Ordered):
            def __iter__(self):
                return reversed(self) if self.failed else super().__iter__()

        class WrongError(Ordered):
            def __setitem__(self, index, value):
                raise TypeError("wrong exception")

        ns["check"](Ordered)
        for factory in (InvalidStart, LostMember, Phantom, WrongSize, Reordered, list):
            with self.subTest(factory=factory), self.assertRaises(AssertionError):
                ns["check"](factory)
        with self.assertRaises(TypeError):
            ns["check"](WrongError)


class ListComparisons(unittest.TestCase):
    def test_differential_cases(self):
        from source_review.api_candidates import list_comparisons
        methods = ("reverse", "extend", "pop", "insert")
        ops = [row("Demo." + m) for m in (*methods, "__len__", "__iter__", "index")]
        ops += [row("Other.pop"), row("Demo.clear"), row("reverse"),
                row("Dict.keys"), row("Dict.pop"), row("Dict.__len__"), row("Dict.__iter__"),
                row("Seen.pop", "OBSERVED"), row("Seen.__len__"), row("Seen.__iter__")]
        original = deepcopy(ops)
        cases = list_comparisons(ops)
        self.assertEqual(ops, original)
        self.assertEqual([c["symbol"] for c in cases], ["Demo." + m for m in methods])

        class Reverse(list):
            def reverse(self):
                pass

        class Extend(list):
            def index(self, item):
                return 0

        class Pop(list):
            def pop(self):
                super().pop()

        class Insert(list):
            dirty = False

            def insert(self, index, value):
                try:
                    super().insert(index, value)
                except OverflowError:
                    self.dirty = True
                    raise

            def __contains__(self, item):
                return self.dirty or super().__contains__(item)

        for case, bad in zip(cases, (Reverse, Extend, Pop, Insert)):
            with self.subTest(case=case["symbol"]):
                self.assertTrue(case["assumption"])
                self.assertNotIn("Demo", case["python"])
                scope = {}
                exec(case["python"], scope)
                scope["check"](list)
                with self.assertRaises(AssertionError):
                    scope["check"](bad)

    def test_self_extend_is_separate_and_compares_aliasing(self):
        # #543: preserve the ordinary calls. Only the explicit check may
        # pass the receiver itself. Use the two-item M33 input.
        from source_review.api_candidates import list_comparisons
        case, = list_comparisons([row("C.extend"), row("C.__len__"), row("C.__iter__")])
        scope = {}
        exec(case["python"], scope)
        calls = []

        class Sequence(list):
            def extend(self, other):
                calls.append((list(self), other is self, list(other)))
                return super().extend(other)

        scope["check"](Sequence)
        self.assertEqual(calls, [([1], False, [2]), ([1, 2], False, [3])])
        calls.clear()
        check = scope["check_self_extend"]
        check(Sequence)
        self.assertEqual(calls, [([1, 2], True, [1, 2])])
        check(list)
        self.assertIn("duplicate", case["assumption"].lower())

        # Python list retains duplicates in order and returns None.
        class Broken(list):
            def extend(self, other):
                if other is not self:
                    return super().extend(other)
                if fault == "reject":
                    raise ValueError()
                super().extend([2, 1] if fault == "order" else other)
                if fault == "revisit":
                    self.append(self[0])
                if fault == "return":
                    return False

            def index(self, item):
                if fault == "last index" and self.count(item) > 1:
                    return len(self) - 1 - self[::-1].index(item)
                return super().index(item)

        for fault in ("reject", "order", "revisit", "return", "last index"):
            with self.subTest(fault=fault):
                scope["check"](Broken)
                with self.assertRaises(AssertionError):
                    check(Broken)

    def test_self_extend_growth_and_memory_limit(self):
        # #543: reproduce the M33 loop with a bound. Resource exhaustion
        # cannot establish a behavioral mismatch.
        from source_review.api_candidates import list_comparisons
        case, = list_comparisons([row("C.extend"), row("C.__len__"), row("C.__iter__")])
        scope = {}
        exec(case["python"], scope)
        check = scope["check_self_extend"]
        visited = []

        class Growing(list):
            def extend(self, other):
                for item in other:
                    visited.append(item)
                    if len(visited) > 2:
                        raise RuntimeError("revisited appended item")
                    self.append(item)

        with self.assertRaisesRegex(AssertionError, "RuntimeError"):
            check(Growing)
        self.assertEqual(visited, [1, 2, 1])

        class Exhausted(list):
            def extend(self, other):
                self.append(1)
                raise MemoryError()

        with self.assertRaises(MemoryError):
            check(Exhausted)

    def test_pop_result_and_exception_types(self):
        from source_review.api_candidates import list_comparisons
        case, = list_comparisons([row("C.pop"), row("C.__len__"), row("C.__getitem__")])
        scope = {}
        exec(case["python"], scope)

        class Boolean(list):
            def pop(self):
                value = super().pop()
                return True if value == 1 else value

        class Empty(list):
            def pop(self):
                if not self:
                    raise ValueError()
                return super().pop()

        for factory, step in ((Boolean, 2), (Empty, 3)):
            with self.subTest(factory=factory), self.assertRaisesRegex(AssertionError, f"step {step}"):
                scope["check"](factory)

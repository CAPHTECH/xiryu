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

    def test_reinitialize_once_per_comparison_owner(self):
        # #545: derive owners from eligible comparisons, never from __init__
        # inventory or an observed-only class. Preserve first occurrence.
        from source_review.api_candidates import list_comparisons, list_reinitializations
        ops = [row(owner + "." + m) for owner in ("Z", "A", "Seen", "Dict")
               for m in ("__len__", "__iter__")]
        ops += [row("Z.pop"), row("A.reverse"), row("Z.extend"), row("Dict.keys"),
                row("Dict.pop"), row("Seen.pop", "OBSERVED"), row("Partial.insert")]
        comparisons = list_comparisons(ops)
        before = deepcopy(comparisons)
        cases = list_reinitializations(comparisons)
        self.assertEqual(comparisons, before)
        self.assertEqual([c["owner"] for c in cases], ["Z", "A"])
        self.assertEqual(list_reinitializations([]), [])
        for case in cases:
            self.assertEqual(set(case), {"owner", "assumption", "python"})
            self.assertIn("__init__", case["assumption"])
            self.assertIn("side effects", case["assumption"])
            scope = {}
            exec(case["python"], scope)
            scope["check_reinitialize"](list)

    def test_reinitialize_checks_same_instance_and_empty_state(self):
        # M33 BoxList regression: list.__init__() clears an existing list
        # and returns None. Constructing another list cannot test this.
        from source_review.api_candidates import list_reinitializations
        case, = list_reinitializations([{"symbol": "C.pop"}])
        scope = {}
        exec(case["python"], scope)
        check = scope["check_reinitialize"]
        calls = []

        class Sequence(list):
            def __init__(self, *args):
                calls.append((id(self), args, list(self)))
                super().__init__(*args)

        check(Sequence)
        self.assertEqual(calls, [(calls[0][0], ([1, 2],), []), (calls[0][0], (), [1, 2])])

        class Broken(list):
            def __init__(self, *args):
                if args:
                    return super().__init__(*args)
                if fault == "stale":
                    return
                self.clear()
                if fault == "reject":
                    raise TypeError()
                if fault == "memory":
                    raise MemoryError()
                if fault == "return":
                    return False

            def __iter__(self):
                if fault == "iteration" and not self:
                    return iter([1, 2])
                return super().__iter__()

            def __contains__(self, item):
                return (fault == "membership" and item == 1) or super().__contains__(item)

            def __len__(self):
                size = super().__len__()
                return 2 if not size and fault == "length" else size

        fault = None
        check(Broken)
        for fault in ("stale", "reject", "return", "membership", "length", "iteration"):
            with self.subTest(fault=fault), self.assertRaisesRegex(AssertionError, "step 1:"):
                check(Broken)
        fault = "memory"
        with self.assertRaises(MemoryError):
            check(Broken)
        with self.assertRaisesRegex(AssertionError, "step 0:"):
            check(lambda values: [])

    def test_result_type_candidates_follow_operation_gaps(self):
        # #547: independent of mutator gaps. Support may be observed.
        from source_review.api_candidates import list_result_types
        ops = [row("C.__add__"), row("C.__getitem__"), row("C.__len__", "OBSERVED"),
               row("A.__getitem__", "OBSERVED"), row("A.__len__"), row("A.__add__"),
               row("Dict.__getitem__"), row("Dict.keys"), row("Dict.__len__"),
               row("Partial.__len__"), row("Partial.__add__"), row("Other.__getitem__"),
               row("__add__"), row("Bag.__len__"), row("Bag.discard"), row("Bag.__iter__"),
               row("Bag.__add__")]
        before = deepcopy(ops)
        cases = list_result_types(ops)
        self.assertEqual(ops, before)
        self.assertEqual([c["symbol"] for c in cases], ["C.__add__", "C.__getitem__", "A.__add__"])
        self.assertEqual(list_result_types([]), [])
        for case in cases:
            self.assertEqual(set(case), {"symbol", "assumption", "python"})
            self.assertIn("documented", case["assumption"])

    def test_result_type_bounds_iteration_even_if_getitem_wraps(self):
        # #547: one extra element disproves the claimed length. The guard
        # makes an unbounded consumer fail promptly during this test.
        from source_review.api_candidates import list_result_types

        class Wrapping:
            def __init__(self, items):
                self.items = items

            def __len__(self):
                return len(self.items)

            def __getitem__(self, index):
                if index > len(self.items):
                    raise RuntimeError("read beyond first extra element")
                return self.items[index % len(self.items)]

        cases = list_result_types([row("C.__add__"), row("C.__getitem__"), row("C.__len__")])
        for case in cases:
            scope = {}
            exec(case["python"], scope)
            with self.assertRaisesRegex(AssertionError, "initial sequence"):
                scope["check_result_type"](Wrapping, Wrapping, exact=True)
            operation = "x + [3]" if case["symbol"] == "C.__add__" else "x[1:]"
            self.assertIn(operation, case["assumption"])

    def test_result_type_is_an_explicit_contract(self):
        # M33 BoxList addition accepts subclasses, slicing requires exact type.
        # A plain list subclass can legitimately return list for both.
        from source_review.api_candidates import list_result_types
        cases = list_result_types([row("C.__add__"), row("C.__getitem__"), row("C.__len__")])

        class Plain(list):
            pass

        class Child(Plain):
            pass

        for case in cases:
            scope = {}
            exec(case["python"], scope)
            check = scope["check_result_type"]
            with self.subTest(operation=case["symbol"]):
                check(Plain, list, exact=True)
                with self.assertRaises(TypeError):
                    check(Plain, list)
                with self.assertRaises(TypeError):
                    check(Plain, list, exact="False")
                with self.assertRaises(TypeError):
                    check(Plain, (list,), exact=False)
                with self.assertRaisesRegex(AssertionError, "result type"):
                    check(Plain, Plain, exact=False)

                calls = []

                class Sequence(list):
                    def result(self, arg, values):
                        calls.append((list(self), arg))
                        if fault == "mutate":
                            self.clear()
                        if fault == "right":
                            arg.clear()
                        if fault == "contents":
                            values[0] = 9
                        return Child(values)

                    def __add__(self, other):
                        return self.result(other, super().__add__(other))

                    def __getitem__(self, key):
                        return self.result(key, super().__getitem__(key))

                fault = None
                check(Sequence, Plain, exact=False)
                arg = [3] if case["symbol"] == "C.__add__" else slice(1, None)
                self.assertEqual(calls, [([1, 2], arg)])
                check(Sequence, Child, exact=True)
                with self.assertRaisesRegex(AssertionError, "result type"):
                    check(Sequence, Plain, exact=True)
                for fault, label in (("mutate", "sequence after operation"), ("contents", "result:")):
                    with self.subTest(fault=fault), self.assertRaisesRegex(AssertionError, label):
                        check(Sequence, Child, exact=True)
                if case["symbol"] == "C.__add__":
                    fault = "right"
                    with self.assertRaisesRegex(AssertionError, "right operand"):
                        check(Sequence, Child, exact=True)
                with self.assertRaisesRegex(AssertionError, "initial sequence"):
                    check(lambda values: [], list, exact=True)

    def test_shallow_copy_follows_append_support(self):
        # #552: copy.copy is not an inventoried operation, so an observed
        # append cannot cover it. Offer one check per sequence-like owner.
        from source_review.api_candidates import list_shallow_copies
        ops = [row(owner + "." + m) for owner in ("Z", "A") for m in ("append", "__len__", "__iter__")]
        ops += [row("Seen." + m, "OBSERVED") for m in ("append", "__len__", "__getitem__")]
        ops += [row("Map." + m) for m in ("append", "__len__", "__iter__", "keys")]
        ops += [row("Bag." + m) for m in ("append", "__len__", "__iter__", "discard")]
        ops += [row("Fixed." + m) for m in ("__len__", "__iter__", "copy")]
        ops += [row("Sized.append"), row("Sized.__len__"), row("Loop.append"), row("Loop.__iter__")]
        ops += [row("append"), row("__len__"), row("__iter__")]
        before = deepcopy(ops)
        cases = list_shallow_copies(ops)
        self.assertEqual(ops, before)
        self.assertEqual([c["owner"] for c in cases], ["Z", "A", "Seen"])
        self.assertEqual(list_shallow_copies([]), [])
        for case in cases:
            self.assertEqual(set(case), {"owner", "assumption", "python"})
            for term in ("copy.copy", "independent", "append", "trusted", "limits"):
                self.assertIn(term, case["assumption"])

    def shallow_copy_check(self):
        from source_review.api_candidates import list_shallow_copies
        case, = list_shallow_copies([row("C.append"), row("C.__len__"), row("C.__iter__")])
        scope = {}
        exec(case["python"], scope)
        return scope["check_shallow_copy"]

    def test_shallow_copy_separates_outer_containers(self):
        # M37 UserList regression: the default copy.copy shares self.data.
        check = self.shallow_copy_check()

        class Shared:
            def __init__(self, items):
                self.data = list(items)
                self.tags = [[]]

            def __len__(self):
                return len(self.data)

            def __iter__(self):
                return iter(self.data)

            def append(self, item):
                self.data.append(item)

            def copy(self):
                return type(self)(self.data)

        leaked = "original after appending to the copy"
        with self.assertRaisesRegex(AssertionError, leaked):
            check(Shared)

        class Separate(Shared):
            # x.copy() is another operation. Nested values may stay shared.
            def __copy__(self):
                clone = type(self)(self.data)
                clone.tags = self.tags
                return clone

            def copy(self):
                return self

        check(Separate)
        check(list)

        class Plain(Shared):
            # The result type is a separate contract.
            def __copy__(self):
                return list(self.data)

        check(Plain)

        class Same(Shared):
            def __copy__(self):
                return self

        with self.assertRaisesRegex(AssertionError, leaked):
            check(Same)

    def test_shallow_copy_checks_every_state(self):
        check = self.shallow_copy_check()

        class Broken(list):
            clone = False

            def __copy__(self):
                result = Broken([] if fault == "empty" else self)
                result.clone = True
                if fault == "drain":
                    self.clear()
                if fault == "memory":
                    raise MemoryError()
                return result

            def append(self, item):
                if fault != "lost":
                    super().append(9 if fault == "value" else item)

            def __len__(self):
                return super().__len__() + (fault == "length" and self.clone)

        fault = None
        check(Broken)
        for fault, label in (("empty", "copy:"), ("length", "copy:"),
                             ("drain", "original after copying:"),
                             ("lost", "copy after appending:"), ("value", "copy after appending:")):
            with self.subTest(fault=fault), self.assertRaisesRegex(AssertionError, "^" + label):
                check(Broken)
        fault = "memory"
        with self.assertRaises(MemoryError):
            check(Broken)
        with self.assertRaisesRegex(AssertionError, "^initial sequence:"):
            check(lambda values: [])

    def test_shallow_copy_bounds_iteration(self):
        check = self.shallow_copy_check()

        class Endless(list):
            def __copy__(self):
                return Endless(self)

            def __iter__(self):
                yield from super().__iter__()
                yield 9
                raise RuntimeError("read beyond first extra element")

        with self.assertRaisesRegex(AssertionError, "^initial sequence:"):
            check(Endless)

    def item_edit_checks(self, method):
        from source_review.api_candidates import list_item_edits
        case, = list_item_edits([row("C." + method), row("C.__len__"), row("C.__getitem__", "OBSERVED")])
        scope = {}
        exec(case["python"], scope)
        self.assertIn("same type as those of list, or a subclass", case["assumption"])
        return scope["check"], scope["check_slices"]

    def test_item_edit_candidates_follow_gaps(self):
        # #560: M39 missed three fixes to item assignment and deletion.
        from source_review.api_candidates import list_item_edits
        ops = [row("C.__setitem__"), row("C.__delitem__"), row("C.__len__", "OBSERVED"), row("C.__iter__"),
               row("Seen.__setitem__", "OBSERVED"), row("Seen.__delitem__"), row("Seen.__len__"),
               row("Seen.__getitem__"), row("Map.__setitem__"), row("Map.keys"), row("Map.__len__"),
               row("Map.__iter__"), row("Partial.__delitem__"), row("Partial.__len__"), row("__delitem__")]
        before = deepcopy(ops)
        cases = list_item_edits(ops)
        self.assertEqual(ops, before)
        self.assertEqual([c["symbol"] for c in cases], ["C.__setitem__", "C.__delitem__", "Seen.__delitem__"])
        self.assertEqual(list_item_edits([]), [])
        for case in cases:
            self.assertEqual(set(case), {"symbol", "assumption", "python"})
            for term in ("integer indices", "check_slices", "only if", "trusted", "limits"):
                self.assertIn(term, case["assumption"])

    def test_item_edits_accept_list_semantics(self):
        from collections import UserList

        class Returning(list):
            # Statements discard the value returned by these methods.
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                return self

            def __delitem__(self, key):
                super().__delitem__(key)
                return self

        for method in ("__setitem__", "__delitem__"):
            for check in self.item_edit_checks(method):
                for factory in (list, UserList, Returning):
                    with self.subTest(method=method, check=check.__name__, factory=factory):
                        check(factory)

    def test_index_checks_do_not_require_slices(self):
        class IndexOnly(list):
            def __setitem__(self, key, value):
                if isinstance(key, slice):
                    raise NotImplementedError()
                super().__setitem__(key, value)

            def __delitem__(self, key):
                if isinstance(key, slice):
                    raise NotImplementedError()
                super().__delitem__(key)

        for method in ("__setitem__", "__delitem__"):
            check, check_slices = self.item_edit_checks(method)
            check(IndexOnly)
            with self.assertRaises(AssertionError):
                check_slices(IndexOnly)

    def test_item_edits_detect_wrong_results(self):
        # The first fault of each list is the defect fixed upstream in M39.
        class Broken(list):
            def __setitem__(self, key, value):
                if isinstance(key, slice):
                    if fault == "ignore scalar" and not hasattr(value, "__iter__"):
                        return
                    if fault == "reject iterator" and not hasattr(value, "__len__"):
                        raise TypeError()
                    if fault == "ignore size" and key.step is not None:
                        value = (list(value) * 2)[:len(range(*key.indices(len(self))))]
                    if fault == "no insert" and key.start == key.stop == 1:
                        return
                elif not -len(self) <= key < len(self):
                    if fault == "wrap":
                        key %= len(self)
                    if fault == "ignore range":
                        return
                    if fault == "append" and key >= 0:
                        return self.append(value)
                elif key < 0 and fault == "shift":
                    key += 1 - len(self)
                super().__setitem__(key, value)

            def __delitem__(self, key):
                if isinstance(key, slice):
                    if fault == "ignore step":
                        key = slice(key.start, key.stop)
                    if fault == "first only" and key == slice(None):
                        key = slice(0, 1)
                elif not -len(self) <= key < len(self):
                    if fault == "wrap" and key < 0:
                        key += len(self)
                    if fault == "ignore range":
                        return
                    if fault == "wrong error":
                        raise KeyError(key)
                super().__delitem__(key)

        for method, indices, slices in (
                ("__setitem__", ("wrap", "ignore range", "append", "shift"),
                 ("ignore scalar", "reject iterator", "ignore size", "no insert")),
                ("__delitem__", ("wrap", "ignore range", "wrong error"), ("ignore step", "first only"))):
            for check, faults in zip(self.item_edit_checks(method), (indices, slices)):
                fault = None
                check(Broken)
                for fault in faults:
                    with self.subTest(method=method, check=check.__name__, fault=fault):
                        with self.assertRaisesRegex(AssertionError, "step "):
                            check(Broken)

    def test_item_edit_steps(self):
        # Pin every call, since one fault can hide that another step is gone.
        calls = []

        class Recorder(list):
            def __setitem__(self, key, value):
                calls.append((key, value if isinstance(value, (int, list)) else type(value)))
                super().__setitem__(key, value)

            def __delitem__(self, key):
                calls.append(key)
                super().__delitem__(key)

        every_other = slice(None, None, 2)
        for method, indices, slices in (
                ("__setitem__", [(-3, 3), (2, 3), (0, 3), (-1, 4)],
                 [(slice(0, 1), 3), (slice(0, 1), type(iter([]))), (slice(1, 1), [4]),
                  (every_other, [1]), (every_other, [1, 3]), (slice(1, None), [])]),
                ("__delitem__", [-6, 5, -1, 0],
                 [slice(0, 1), every_other, slice(5, None), slice(None)])):
            for check, expected in zip(self.item_edit_checks(method), (indices, slices)):
                with self.subTest(method=method, check=check.__name__):
                    calls.clear()
                    check(Recorder)
                    self.assertEqual(calls, expected)

    def test_deleted_items_lose_membership(self):
        # Each item in turn stays in a separate membership set after deletion.
        class Stale(list):
            def __init__(self, items):
                super().__init__(items)
                self.members = set(items)

            def __delitem__(self, key):
                super().__delitem__(key)
                self.members = {m for m in self.members if m in list(self) or m == stale}

            def __contains__(self, item):
                return item in self.members

        check, check_slices = self.item_edit_checks("__delitem__")
        stale = None
        check(Stale)
        check_slices(Stale)
        for stale in (1, 5):
            with self.subTest(stale=stale), self.assertRaisesRegex(AssertionError, f"membership differs for {stale}"):
                check(Stale)
        for stale in (1, 2, 3, 4, 5):
            with self.subTest(stale=stale), self.assertRaisesRegex(AssertionError, f"membership differs for {stale}"):
                check_slices(Stale)

    def test_item_edits_propagate_memory_errors(self):
        class Exhausted(list):
            def __setitem__(self, key, value):
                raise MemoryError()

            def __delitem__(self, key):
                raise MemoryError()

        for method in ("__setitem__", "__delitem__"):
            for check in self.item_edit_checks(method):
                with self.assertRaises(MemoryError):
                    check(Exhausted)

    def test_exception_subclasses_match(self):
        # #564: omegaconf raises ConfigIndexError(IndexError), which callers can catch as IndexError.
        from source_review.api_candidates import list_comparisons
        cases = list_comparisons([row("C.pop"), row("C.insert"), row("C.__len__"), row("C.__getitem__")])
        checks = {}
        for case in cases:
            scope = {}
            exec(case["python"], scope)
            checks[case["symbol"]] = scope["check"]
        checks["C.__setitem__"], checks["slices"] = self.item_edit_checks("__setitem__")
        checks["C.__delitem__"], _ = self.item_edit_checks("__delitem__")

        def raising(replace):
            def wrap(name):
                def method(self, *args):
                    try:
                        return getattr(list, name)(self, *args)
                    except Exception as error:
                        raise replace(type(error)) from error
                return method
            return type("Raising", (list,), {name: wrap(name) for name in
                                             ("pop", "insert", "__setitem__", "__delitem__")})

        derived = raising(lambda kind: type("Own" + kind.__name__, (RuntimeError, kind), {}))
        for name, check in checks.items():
            with self.subTest(check=name):
                check(derived)
                for other in (lambda kind: kind.__base__, lambda kind: RuntimeError):
                    with self.assertRaises(AssertionError):
                        check(raising(other))

        class Silent(list):
            def pop(self):
                return super().pop() if self else None

        with self.assertRaisesRegex(AssertionError, "step 3"):
            checks["C.pop"](Silent)

        class Changed(list):
            def pop(self):
                if not self:
                    self.append(1)
                    raise type("Own", (IndexError,), {})()
                return super().pop()

        with self.assertRaisesRegex(AssertionError, "step 3: size"):
            checks["C.pop"](Changed)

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

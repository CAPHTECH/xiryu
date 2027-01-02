"""Pure candidate generation. No execution, imports of target code or writes."""

_REVIEW = {
    "UNMODELED": "Bind the operation to a model action or document why it is outside the model.",
    "UNEXERCISED": "Exercise the bound action and check that the driver calls this operation.",
    "REJECTED_ONLY": "Check the action's preconditions and try a call from an accepting state.",
    "NOT_MEASURED": "Check probe coverage and collect a measurement for this operation.",
}

# Keep target names and model data out of the suggested source.
_EXAMPLES = {
    "count": (
        "Use a sequence or values view containing [7, 7] whose count returns multiplicity.",
        """def check(subject):
    if subject.count(7) != 2 or subject.count(9) != 0:
        raise AssertionError("count must include duplicates and return zero for absent values")
""",
    ),
    "__ior__": (
        "Use a mutable mapping initially {2: 7, 1: 7} supporting in-place union with a dict.",
        """def check(subject):
    original = subject
    subject |= {0: 9}
    if subject is not original:
        raise AssertionError("in-place union replaced the mapping")
    if len(subject) != 3 or sorted(subject) != [0, 1, 2]:
        raise AssertionError("mapping size or iterated keys disagree with the union")
    if subject[0] != 9 or subject[1] != 7 or subject[2] != 7:
        raise AssertionError("unexpected values after union")
""",
    ),
    "extend": (
        "Use a mutable sequence initially [1] whose extend appends all supplied integers in order.",
        """def check(subject):
    subject.extend([])
    if len(subject) != 1 or list(subject) != [1]:
        raise AssertionError("extending with an empty list changed the sequence")
    subject.extend([2, 3])
    if len(subject) != 3 or list(subject) != [1, 2, 3]:
        raise AssertionError("extend must append both values in order")
""",
    ),
    "__setitem__": (
        "Use a mutable sequence initially [1] with list-style slice assignment.",
        """def check(subject):
    subject[1:0] = [2]
    if list(subject) != [1, 2]:
        raise AssertionError("assignment to an empty slice must insert at its start")
""",
    ),
}


def suggest(operations, paths, domain, inputs):
    """Return items and a shared plan or None. Paths are sequences of action names."""
    shortest = {}
    for path in paths:
        if not path:
            continue
        action = path[-1]
        if action not in shortest or len(path) < len(shortest[action]):
            shortest[action] = path

    items = []
    cases = {}
    for row in operations:
        status = row["status"]
        if status == "OBSERVED":
            continue
        symbol, action = row["symbol"], row["action"]
        if action in shortest and action not in cases:
            cases[action] = dict(id=f"api-{len(cases) + 1}", purpose="strict_probe",
                                 steps=[dict(action=name) for name in shortest[action]])
        owner, _, method = symbol.rpartition(".")
        assumption, source = _EXAMPLES.get(method if owner else None, (None, None))
        items.append(dict(symbol=symbol, status=status, action=action,
                          case_id=cases[action]["id"] if action in cases else None,
                          review=_REVIEW[status], assumption=assumption, python=source))

    plan = None
    if cases:
        plan = dict(schema="xiryu-test-plan/v1", domain=domain, inputs=inputs,
                    check_properties=True, cases=list(cases.values()))
    return dict(items=items, plan=plan)


_SEQUENCES = {
    "__getitem__": (
        "make(iterable) builds a fresh integer sequence with list-style indexing.",
        """def check(make):
    for size in (0, 1, 2, 999, 1000, 1001, 1500):
        subject = make(range(size))
        if size and (subject[0] != 0 or subject[size - 1] != size - 1 or subject[-1] != size - 1):
            raise AssertionError("wrong endpoint at size %d" % size)
        if size == 1500 and subject[1200] != 1200:
            raise AssertionError("wrong value at index 1200")
        for index in (size, -size - 1):
            try:
                subject[index]
            except IndexError:
                continue
            raise AssertionError("accepted out-of-range index %d" % index)
""",
    ),
    "__setitem__": (
        "make(iterable) builds a fresh mutable integer sequence supporting indexed replacement.",
        """def check(make):
    subject = make([1])
    subject[0] = 2
    if 1 in subject or 2 not in subject or list(subject) != [2]:
        raise AssertionError("membership or iteration disagrees with replacement")
""",
    ),
    "add": (
        "make(iterable) builds a fresh integer collection whose shallow copy supports independent additions.",
        """def check(make):
    import copy
    original = make([1])
    clone = copy.copy(original)
    clone.add(2)
    for subject, expected in ((original, [1]), (clone, [1, 2])):
        if len(subject) != len(expected) or sorted(subject) != expected:
            raise AssertionError("unexpected contents after adding to a copy")
        if 1 not in subject or (2 in subject) != (2 in expected):
            raise AssertionError("unexpected membership after adding to a copy")
""",
    ),
    "discard": (
        "make(iterable) builds a fresh mutable integer set whose discard ignores absent values.",
        """def check(make):
    subject = make([1, 2])
    for value, expected in ((3, [1, 2]), (1, [2]), (1, [2])):
        subject.discard(value)
        if len(subject) != len(expected) or sorted(subject) != expected:
            raise AssertionError("unexpected contents after discard")
        for item in (1, 2, 3):
            if (item in subject) != (item in expected):
                raise AssertionError("unexpected membership after discard")
""",
    ),
}


def sequences(operations):
    """Suggest fixed operation sequences for supported methods with coverage gaps."""
    cases = []
    for row in operations:
        owner, _, method = row["symbol"].rpartition(".")
        if row["status"] != "OBSERVED" and owner and method in _SEQUENCES:
            assumption, source = _SEQUENCES[method]
            cases.append(dict(symbol=row["symbol"], assumption=assumption, python=source))
    return cases


_REJECTED_SLICE = {
    "assumption": "Use only if make(iterable) builds a fresh ordered mutable integer collection "
                  "that rejects an unsorted slice replacement with ValueError and preserves its state.",
    "python": """def check(make):
    subject = make([1, 2])

    def check_state():
        if len(subject) != 2 or list(subject) != [1, 2]:
            raise AssertionError("unexpected size or order")
        if 1 not in subject or 2 not in subject or 3 in subject:
            raise AssertionError("unexpected membership")

    check_state()
    try:
        subject[:1] = [3]
    except ValueError:
        check_state()
    else:
        raise AssertionError("accepted unsorted slice replacement")
""",
}


def _methods_by_owner(operations):
    methods = {}
    for row in operations:
        owner, _, method = row["symbol"].rpartition(".")
        methods.setdefault(owner, set()).add(method)
    return methods


def select_checks(operations):
    """Filter review candidates by same-owner method names, including observed support."""
    methods = _methods_by_owner(operations)

    selected, deferred = [], []
    for case in sequences(operations):
        symbol = case["symbol"]
        owner, _, method = symbol.rpartition(".")
        available = methods[owner]
        candidates = [dict(case, kind="sequence")]
        if method == "__setitem__":
            candidates.append(dict(_REJECTED_SLICE, symbol=symbol, kind="rejected_slice"))
        for candidate in candidates:
            kind = candidate["kind"]
            reasons = []
            if method in ("__getitem__", "__setitem__") and "keys" in available:
                reasons.append("keys suggests a mapping")
            if method != "__getitem__" and not available.intersection(("__iter__", "__getitem__")):
                reasons.append("requires __iter__ or __getitem__")
            if (method in ("add", "discard") or kind == "rejected_slice") and "__len__" not in available:
                reasons.append("requires __len__")
            if reasons:
                deferred.append(dict(symbol=symbol, kind=kind, reason=", ".join(reasons)))
            else:
                selected.append(candidate)
    return dict(selected=selected, deferred=deferred)


_LIST_STEPS = {
    "reverse": "[1, 2], (lambda s: s.reverse(), lambda s: s.reverse())",
    "extend": "[1], (lambda s: s.extend([2]), lambda s: s.extend([3]))",
    "pop": "[1, 2], (lambda s: s.pop(),) * 3",
    "insert": "[1, 2], (lambda s: s.insert(sys.maxsize + 1, 3), lambda s: s.insert(1, 3))",
}

_LIST_CHECK = """def %s(make):
    %s
    expected, steps = %s
    subject = make(expected.copy())

    def outcome(operation, sequence):
        try:
            return (None, operation(sequence))%s
        except Exception as exc:
            return (type(exc), None)

    def check_state(step):
        if len(subject) != len(expected) or list(subject) != expected:
            raise AssertionError(f"step {step}: size or iteration differs from list")
        for item in %s:
            if (item in subject) != (item in expected):
                raise AssertionError(f"step {step}: membership differs for {item}")
        if callable(getattr(subject, "index", None)):
            for item in expected:
                if subject.index(item) != expected.index(item):
                    raise AssertionError(f"step {step}: index differs for {item}")

    check_state(0)
    for step, operation in enumerate(steps, 1):
        wanted = outcome(operation, expected)
        actual = outcome(operation, subject)
        if wanted[0] and actual[0] and issubclass(actual[0], wanted[0]):
            actual = wanted
        try:
            check_state(step)
        except AssertionError as error:
            if actual != wanted:
                raise AssertionError(f"{error}; expected {wanted}, got {actual}") from error
            raise
        if actual != wanted or type(actual[1]) is not type(wanted[1]):
            raise AssertionError(f"step {step}: expected {wanted}, got {actual}")
"""


def _list_check(name, steps, *, imports="import sys", limited=True, members="(1, 2, 3, 4)"):
    """Format one comparison. Resource exhaustion leaves limited checks inconclusive."""
    propagate = "\n        except MemoryError:\n            raise" if limited else ""
    return _LIST_CHECK % (name, imports, steps, propagate, members)


def _sequence_like(available):
    # A set also has pop, but does not promise to remove the last item.
    if "discard" in available and "__getitem__" not in available:
        return False
    return ("__len__" in available and "keys" not in available
            and bool(available.intersection(("__iter__", "__getitem__"))))


def _list_gaps(operations, targets):
    methods = _methods_by_owner(operations)
    for row in operations:
        owner, _, method = row["symbol"].rpartition(".")
        if owner and row["status"] != "OBSERVED" and method in targets and _sequence_like(methods[owner]):
            yield row["symbol"], method


def list_comparisons(operations):
    """Offer list oracles for uncovered mutators on sequence-like owners."""
    cases = []
    for symbol, method in _list_gaps(operations, _LIST_STEPS):
        assumption = ("make(iterable) builds a fresh mutable sequence with "
                      "list semantics for distinct integers.")
        snippet = _list_check("check", _LIST_STEPS[method], limited=False)
        if method == "extend":
            assumption += (" Opt in to check_self_extend(make) only if self-extension "
                           "should preserve duplicates in order. Use external time and "
                           "memory limits because the sequence may grow without bound.")
            snippet += "\n" + _list_check("check_self_extend", "[1, 2], (lambda s: s.extend(s),)")
        cases.append(dict(symbol=symbol, assumption=assumption, python=snippet))
    return cases


def list_reinitializations(comparisons):
    """Offer one opt-in reset check per owner with a list comparison."""
    owners = dict.fromkeys(case["symbol"].rpartition(".")[0] for case in comparisons)
    assumption = ("make(iterable) builds a fresh mutable sequence from the iterable. "
                  "Use only if the documented no-argument __init__ resets the "
                  "existing sequence to empty like list. Use only with a trusted "
                  "class where repeated initialization has no external side effects.")
    snippet = _list_check("check_reinitialize", "[1, 2], (lambda s: s.__init__(),)")
    return [dict(owner=owner, assumption=assumption, python=snippet) for owner in owners]


_RESULT_OPERATIONS = {
    "__add__": ("x + [3] with a plain list on the right", """    right = [3]
    expected = initial + [3]
    result = subject + right
    check_values(right, [3], "right operand")"""),
    "__getitem__": ("the slice x[1:]", """    expected = initial[1:]
    result = subject[1:]"""),
}

_CHECK_VALUES = """    def check_values(sequence, values, label):
        if len(sequence) != len(values) or list(islice(sequence, len(values) + 1)) != values:
            raise AssertionError(f"{label}: size or iteration differs from list")
"""

_RESULT_CHECK = """def check_result_type(make, expected_type, *, exact):
    from itertools import islice

    if not isinstance(expected_type, type) or not isinstance(exact, bool):
        raise TypeError("expected_type must be a class and exact must be a bool")

""" + _CHECK_VALUES + """
    initial = [1, 2]
    subject = make(initial.copy())
    check_values(subject, initial, "initial sequence")
%s
    check_values(subject, initial, "sequence after operation")
    matches = type(result) is expected_type if exact else isinstance(result, expected_type)
    if not matches:
        raise AssertionError(f"result type: expected {expected_type} (exact={exact}), got {type(result)}")
    check_values(result, expected, "result")
"""


def list_result_types(operations):
    """Offer independent type and value checks for addition and slicing."""
    assumption = ("Use only with a trusted make(iterable) that builds a fresh sequence "
                  "with list semantics for distinct integers. The sequence must support %s. "
                  "Supply expected_type and "
                  "exact from the documented result contract for this operation. "
                  "Use exact=True for type identity or exact=False for isinstance. "
                  "Use external time and memory limits.")
    cases = []
    for symbol, method in _list_gaps(operations, _RESULT_OPERATIONS):
        operation, snippet = _RESULT_OPERATIONS[method]
        cases.append(dict(symbol=symbol, assumption=assumption % operation, python=_RESULT_CHECK % snippet))
    return cases


_COPY_CHECK = """def check_shallow_copy(make):
    import copy
    from itertools import islice

""" + _CHECK_VALUES + """
    original = make([1, 2])
    check_values(original, [1, 2], "initial sequence")
    clone = copy.copy(original)
    check_values(original, [1, 2], "original after copying")
    check_values(clone, [1, 2], "copy")
    clone.append(3)
    check_values(clone, [1, 2, 3], "copy after appending")
    check_values(original, [1, 2], "original after appending to the copy")
"""


def list_shallow_copies(operations):
    """Offer one copy check per sequence-like owner with append, observed or not.

    copy.copy is not an inventoried operation, so no observation covers it.
    """
    assumption = ("Use only with a trusted make(iterable) that builds a fresh mutable sequence "
                  "with list semantics for distinct integers, and only if the API promises that "
                  "copy.copy(x) returns an independent outer container. Nested values may stay "
                  "shared. x.copy() is a separate operation. Calls append on the copy. "
                  "Use external time and memory limits.")
    methods = _methods_by_owner(operations)
    return [dict(owner=owner, assumption=assumption, python=_COPY_CHECK)
            for owner, available in methods.items()
            if owner and "append" in available and _sequence_like(available)]


# (operator, initial list, compared members, index steps, slice steps). Operators discard the
# method's own return value, like the corresponding statements.
_ITEM_EDITS = {
    "__setitem__": ("setitem", "[1, 2]", "(1, 2, 3, 4)",
                    ("-3, 3", "2, 3", "0, 3", "-1, 4"),
                    ("slice(0, 1), 3", "slice(0, 1), iter([3])", "slice(1, 1), [4]",
                     "slice(None, None, 2), [1]", "slice(None, None, 2), [1, 3]", "slice(1, None), []")),
    "__delitem__": ("delitem", "[1, 2, 3, 4, 5]", "(1, 2, 3, 4, 5)",
                    ("-6", "5", "-1", "0"),
                    ("slice(0, 1)", "slice(None, None, 2)", "slice(5, None)", "slice(None)")),
}


def list_item_edits(operations):
    """Offer index checks and separate slice checks for assignment and deletion."""
    assumption = ("Use only with a trusted make(iterable) that builds a fresh mutable sequence "
                  "with list semantics for distinct integers. check(make) uses integer indices, "
                  "including rejected ones. Call check_slices(make) only if the API also promises "
                  "list semantics for slices. Exceptions must have the same type as those of list, or a subclass. "
                  "Use external time and memory limits.")
    cases = []
    for symbol, method in _list_gaps(operations, _ITEM_EDITS):
        operator, initial, members, *groups = _ITEM_EDITS[method]
        snippet = "\n".join(
            _list_check(name, f"{initial}, ({', '.join(f'lambda s: {operator}(s, {step})' for step in steps)})",
                        imports=f"from operator import {operator}", members=members)
            for name, steps in zip(("check", "check_slices"), groups))
        cases.append(dict(symbol=symbol, assumption=assumption, python=snippet))
    return cases

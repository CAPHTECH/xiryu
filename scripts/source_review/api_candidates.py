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

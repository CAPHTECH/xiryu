"""Post-opening UserList controls and an unscored, weaker slice type check."""
import ast
import sys

from measure import HERE, checks, run, userlist

CASES = {
    "b1c3167c": ("slice lost class", """
def check(make):
    source = make([0, 1, 2, 3, 4])
    result = source[:]
    assert list(result) == [0, 1, 2, 3, 4]
    assert isinstance(result, make), "slice lost class"
"""),
    "f4e1babf": ("copy changed source", """
def check(make):
    import copy
    source = make([123])
    control = source.copy()
    control.append(456)
    assert list(control) == [123, 456] and list(source) == [123]
    clone = copy.copy(source)
    assert clone is not source and list(clone) == [123]
    clone.append(456)
    assert list(clone) == [123, 456]
    assert list(source) == [123], "copy changed source"
"""),
}


def main(repo, python):
    pairs = [line.split() for line in (HERE / "userlist.pairs").read_text().splitlines()]
    # Verify the formatting-only exclusion without source positions.
    (child, parent), = [pair for pair in pairs if pair[0].startswith("31d17798")]
    if ast.dump(ast.parse(userlist(repo, child))) != ast.dump(ast.parse(userlist(repo, parent))):
        raise SystemExit("unexpected UserList AST change in 31d17798")

    for key, (reason, code) in CASES.items():
        (fix, parent), = [pair for pair in pairs if pair[0].startswith(key)]
        for revision in (parent, fix):
            outcome = run(python, userlist(repo, revision), code)
            print(revision[:8], outcome)
            expected = repr(AssertionError(reason)) if revision == parent else "pass"
            if outcome != expected:
                raise SystemExit(f"expected {expected}")

    # Upstream test_slice_type accepts subclasses. Re-run that interpretation
    # on all pairs without changing the frozen observations.
    for fix, parent in pairs:
        source = userlist(repo, parent)
        snippet = dict(checks(source))["slice"]
        code = snippet + "\ndef check(make): check_result_type(make, make, exact=False)\n"
        for revision in (parent, fix):
            outcome = run(python, userlist(repo, revision), code)
            print(fix[:8], revision[:8], "isinstance", outcome)
            expected = "pass"
            if fix.startswith("c66f9f8d") or (fix.startswith("b1c3167c") and revision == parent):
                expected = repr(AssertionError(
                    "result type: expected <class '__main__.UserList'> (exact=False), got <class 'list'>"))
            if outcome != expected:
                raise SystemExit(f"expected {expected}")


if __name__ == "__main__":
    main(*sys.argv[1:])

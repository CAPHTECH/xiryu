"""Replay the known UserList copy fix with the M38 suggestion. Not scored in M37."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from measure import HERE, comparison_report, run, userlist


def main(repo, python):
    pairs = [line.split() for line in (HERE / "userlist.pairs").read_text().splitlines()]
    (fix, parent), = [pair for pair in pairs if pair[0].startswith("f4e1babf")]
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "userlist.py"
        path.write_text(userlist(repo, parent))
        case, = comparison_report(path)["test_candidates"]["list_shallow_copies"]
    if case["owner"] != "UserList":
        raise SystemExit(f"unexpected owner {case['owner']}")
    code = case["python"] + "\ndef check(make): check_shallow_copy(make)\n"
    mismatch = "original after appending to the copy: size or iteration differs from list"
    for revision, expected in ((parent, repr(AssertionError(mismatch))), (fix, "pass")):
        outcome = run(python, userlist(repo, revision), code)
        print(revision[:8], outcome)
        if outcome != expected:
            raise SystemExit(f"expected {expected}")


if __name__ == "__main__":
    main(*sys.argv[1:])

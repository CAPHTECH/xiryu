"""Replay two M33 BoxList fixes using their upstream result contracts."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from evaluate import HERE, archive, comparison_report, run


def main(repo, python):
    pairs = [line.split() for line in (HERE / "box.pairs").read_text().splitlines()]
    source = "box/box_list.py"
    # test_add_keeps_boxlist_and_converts uses isinstance.
    # test_slice_returns_a_box_list requires the exact BoxList class.
    for key, method, exact in (("e6d83100", "__add__", False), ("ec0be743", "__getitem__", True)):
        (fix, parent), = [pair for pair in pairs if pair[0].startswith(key)]
        for revision in (parent, fix):
            with TemporaryDirectory() as tmp:
                folder = Path(tmp) / "src"
                archive(repo, revision, "box", folder)
                if revision == parent:
                    report = comparison_report(folder / source)
                    cases = report["test_candidates"]["list_result_types"]
                    case, = [c for c in cases if c["symbol"] == f"BoxList.{method}"]
                    code = case["python"] + f"\ndef check(make): check_result_type(make, make, exact={exact})\n"
                result = run(python, folder, "box.box_list", "BoxList", source, code)
                print(revision[:8], method, result)
                mismatch = (f"result type: expected <class 'box.box_list.BoxList'> "
                            f"(exact={exact}), got <class 'list'>")
                expected = repr(AssertionError(mismatch)) if revision == parent else "pass"
                if result != expected:
                    raise SystemExit(f"expected {expected}")


if __name__ == "__main__":
    main(*sys.argv[1:])

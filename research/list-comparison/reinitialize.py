"""Replay the M33 BoxList no-argument reinitialization miss with M35."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from evaluate import HERE, archive, comparison_report, run


def main(repo, python):
    (pair,) = [line for line in (HERE / "box.pairs").read_text().splitlines()
               if line.startswith("70794d11")]
    fix, parent = pair.split()
    source = "box/box_list.py"
    for revision in (parent, fix):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "src"
            archive(repo, revision, "box", folder)
            if revision == parent:
                report = comparison_report(folder / source)
                cases = report["test_candidates"]["list_reinitializations"]
                (case,) = [c for c in cases if c["owner"] == "BoxList"]
                code = case["python"] + "\ncheck = check_reinitialize\n"
            result = run(python, folder, "box.box_list", "BoxList", source, code)
            print(revision[:8], result)
            expected = ("AssertionError('step 1: size or iteration differs from list')"
                        if revision == parent else "pass")
            if result != expected:
                raise SystemExit(f"expected {expected}")


if __name__ == "__main__":
    main(*sys.argv[1:])

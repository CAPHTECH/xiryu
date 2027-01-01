"""Replay the known M33 BoxList self-extension miss with M34 on Linux."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from evaluate import HERE, archive, candidates, run


# This bound is specific to the old BoxList implementation. Keep it out of
# the generated example. A timeout or resource failure alone is inconclusive.
BOUNDED = """
ordinary = check
def check(make):
    import resource
    import signal
    import sys
    resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))
    signal.alarm(5)
    ordinary(make)
    print("ordinary passed")
    append = make.append.__code__
    calls = 0

    def limit(frame, event, arg):
        nonlocal calls
        if event == "call" and frame.f_code is append:
            calls += 1
            if calls == 3:
                print("third append")
                raise RuntimeError("extra append")

    def factory(items):
        subject = make(items)
        sys.setprofile(limit)
        return subject

    try:
        check_self_extend(factory)
    finally:
        sys.setprofile(None)
"""


def main(repo, python):
    (pair,) = [line for line in (HERE / "box.pairs").read_text().splitlines()
               if line.startswith("25caeb5d")]
    fix, parent = pair.split()
    source = "box/box_list.py"
    for revision in (parent, fix):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "src"
            archive(repo, revision, "box", folder)
            if revision == parent:
                code = candidates(folder / source)["BoxList.extend"]
            result = run(python, folder, "box.box_list", "BoxList", source, code + "\n" + BOUNDED)
            print(revision[:8], result)
            if revision == parent:
                if not (result.startswith("ordinary passed\nthird append\nAssertionError(")
                        and "RuntimeError" in result):
                    raise SystemExit("expected a mismatch at the third append")
            elif result != "ordinary passed\npass":
                raise SystemExit("expected both checks to pass")


if __name__ == "__main__":
    main(*sys.argv[1:])

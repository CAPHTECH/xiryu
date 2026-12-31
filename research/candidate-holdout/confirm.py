"""Post-unblinding controls. These checks never enter the candidate score."""
from pathlib import Path
import sys
import tempfile

from run import HERE, evaluate, extract

CONTROLS = {
    "1764ddda": ("assert type(subject)(range(1500))[1200] == 1200",
                 "ValueError('math domain error')"),
    "367c64a0": ("subject[0] = 2\nassert 2 in subject", "AssertionError()"),
    "970f93fb": ("import copy\nother = copy.copy(subject)\nother.add(2)\n"
                 "assert list(subject) == [1]", "AssertionError()"),
}


def main(repo, python):
    pairs = {fix[:8]: (parent, fix) for fix, parent in
             (line.split() for line in (HERE / "pairs").read_text().splitlines())}
    for key, (body, error) in CONTROLS.items():
        code = "def check(subject):\n    " + body.replace("\n", "\n    ")
        expected = (dict(status="exception", error=error), dict(status="pass"))
        for revision, want in zip(pairs[key], expected):
            with tempfile.TemporaryDirectory() as tmp:
                extract(repo, revision, tmp)
                actual = evaluate(python, tmp, code, [1])
                print(revision[:8], actual)
                if actual != want:
                    raise SystemExit(f"expected {want}")


if __name__ == "__main__":
    main(sys.argv[1], str(Path(sys.argv[2]).absolute()))

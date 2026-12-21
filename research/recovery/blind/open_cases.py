"""Post-freeze reproduction. Run only in an isolated environment with reviewed code."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from evaluate import HERE, trial


def replay(repo):
    key = (HERE/"key.json").read_bytes()
    if hashlib.sha256(key).hexdigest() != (HERE/"key.sha256").read_text().strip():
        raise ValueError("candidate list changed")
    frozen = json.loads((HERE/"frozen.json").read_text())
    for i, (_, fix, parent) in enumerate(json.loads(key)["pairs"]):
        with tempfile.TemporaryDirectory() as tmp:
            sources, tests = {}, {}
            for rev, test in [(parent, "U"), (fix, "R")]:
                path = Path(tmp)/test
                path.mkdir()
                tar = subprocess.check_output(["git", "-C", repo, "archive", rev,
                                               "src/humanize", "tests/test_number.py"])
                subprocess.run(["tar", "-xf", "-", "-C", path], input=tar, check=True)
                tests[test] = path/"tests/test_number.py"
                sources[rev] = path
            yield {rev: [trial(source, tests, i, frozen[i]) for _ in range(2)]
                   for rev, source in sources.items()}


if __name__ == "__main__":
    print(json.dumps(list(replay(sys.argv[1])), ensure_ascii=False, indent=2))

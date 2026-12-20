"""Independent membership oracle for a uniformly random row of length five."""

import json
import subprocess
import sys
from tempfile import TemporaryDirectory

from common import base, fix, git, ops

worker = """
import cachetools
import itertools
from pathlib import Path
import json
assert Path(cachetools.__file__).resolve()==Path('src/cachetools/__init__.py').resolve()
hits = []
for letters in itertools.product("ABCDEFG",repeat=5):
    now = 0
    cache = cachetools.TLRUCache(2, lambda k,v,t: t+v, timer=lambda: now)
    expected = set()
    for c in letters:
        if c in "ABCD":
            k = 'a' if c in 'AC' else 'b'
            cache[k] = int(c in "AB")
            if c in "AB":
                expected.add(k)
            else:
                expected.discard(k)
        elif c == 'E':
            now += 1
            expected.clear()
        elif c == 'F':
            cache.clear()
            expected.clear()
        else:
            cache.expire()
        if {k for k in 'ab' if k in cache} != expected:
            hits.append(''.join(letters))
            break
print(json.dumps(hits))
"""
for rev in (base, fix):
    with TemporaryDirectory() as folder:
        subprocess.run(
            ["tar", "xf", "-"], cwd=folder, input=git("archive", rev, "src"), check=True
        )
        hits = set(
            json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        "import sys; sys.path.insert(0,'src')\n" + worker,
                    ],
                    cwd=folder,
                )
            )
        )
        with open("results.json") as f:
            report = json.load(f)
        for name, rows in report["plans"].items():
            if name != "pairs":
                assert bool(hits.intersection(rows)) == (
                    report["versions"][rev][name] != "pass"
                )
        print(rev, len(hits), len(ops) ** 5, 1 - (1 - len(hits) / len(ops) ** 5) ** 2)

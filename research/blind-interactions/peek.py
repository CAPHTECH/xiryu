"""Diagnose the upstream second-peek timeout via a bounded read, outside scoring."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from run import HERE, extract, read, run


if __name__ == "__main__":
    if len(sys.argv) == 1:
        from diskcache import Cache
        with TemporaryDirectory() as tmp, Cache(tmp) as cache:
            value = b"x" * 100_000
            key = cache.push(value)
            print(cache.peek(side="back") == (key, value), key in cache, cache.get(key) == value)
    else:
        repo = Path(sys.argv[1]).resolve() / "diskcache.git"
        pair = read(HERE / "cache/selected.json")[0]
        for side in ("parent", "fix"):
            for _ in range(2):
                with TemporaryDirectory() as root:
                    extract(repo, pair[side], "diskcache", root)
                    result = run(root, [Path(__file__).resolve()])
                    if result["exit"]:
                        raise RuntimeError(result)
                    print(side, result["log"].strip())

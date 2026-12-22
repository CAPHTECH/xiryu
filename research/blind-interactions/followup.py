"""Post-unblinding controls for rollback. Never score these as blind hits."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from run import extract, run

HEAD = "17d309381f06554895dada348eda3465370568fd"


def examine():
    from diskcache import Cache

    rows = []
    for length in (1, 65536):
        for abort in (False, True):
            with TemporaryDirectory() as tmp:
                value = "a" * length
                with Cache(tmp) as cache:
                    cache["original"] = value
                    if cache.get("original") != value:
                        raise ValueError("seed")
                    try:
                        with cache.transact():
                            cache["marker"] = True
                            del cache["original"]
                            if cache.get("original") is not None or not cache.get("marker"):
                                raise ValueError("write")
                            if abort:
                                raise InterruptedError
                    except InterruptedError:
                        if not abort:
                            raise
                with Cache(tmp) as reopened:
                    rows.append([length, abort, reopened.get("marker"),
                                 "original" in reopened, reopened.get("original") == value])
    return rows


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps(examine()))
    else:
        repo = Path(sys.argv[1]).resolve() / "diskcache.git"
        for _ in range(2):
            with TemporaryDirectory() as root:
                extract(repo, HEAD, "diskcache", root)
                result = run(root, [Path(__file__).resolve()])
                if result["exit"]:
                    raise RuntimeError(result)
                print(result["log"].strip())

"""Record source hints and public results at the storage boundary in one pinned checkout."""
import inspect
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "blind-interactions"))
from run import extract, run
from followup import HEAD


def source_hints(cache):
    from diskcache import Cache, Disk

    found = {}
    for fn, patterns in (
        (Disk.store, ("len(value) < min_file_size",)),
        (Cache._transact, ("sql('ROLLBACK')", "sql('COMMIT')", "_disk_remove(name)")),
        (Cache.__contains__, ("return bool(rows)",)),
        (Cache.get, ("self._disk.fetch(",)),
    ):
        lines, first = inspect.getsourcelines(fn)
        found[fn.__qualname__] = [[first + i, line.strip()] for i, line in enumerate(lines)
                                  if any(token in line for token in patterns)]
    return {"threshold": cache.disk.min_file_size, "core.py": found}


def observe(folder, length, abort):
    from diskcache import Cache

    events = []
    value = b"x" * length
    with Cache(folder) as cache:
        cache["key"] = value
        if cache["key"] != value:
            raise ValueError("seed")
        filename, = cache._sql("SELECT filename FROM Cache").fetchone()
        file = Path(folder, filename) if filename else None
        if file and not file.exists():
            raise ValueError("missing seed file")
        remove = cache.disk.remove

        def record_delete(name):
            remove(name)
            if file and not file.exists():
                events.append("removed")

        def record_sql(stmt):
            if stmt in ("ROLLBACK", "COMMIT"):
                events.append(stmt)

        cache._con.set_trace_callback(record_sql)
        with patch.object(cache.disk, "remove", record_delete):
            try:
                with cache.transact():
                    cache["marker"] = 1
                    if not cache.delete("key") or "key" in cache or cache["marker"] != 1:
                        raise ValueError("mutation")
                    if abort:
                        raise InterruptedError
            except InterruptedError:
                if not abort:
                    raise
        cache._con.set_trace_callback(None)
    with Cache(folder) as cache:
        missing = object()
        member = "key" in cache
        result = cache.get("key", missing)
        try:
            direct = cache["key"]
        except KeyError:
            direct = missing
        if direct != result:
            raise ValueError("read methods disagree")
        return dict(length=length, abort=abort, external=file is not None, events=events,
                    member=member, marker=cache.get("marker"), readable=result is not missing,
                    original=result == value)


def collect():
    from diskcache import Cache

    with TemporaryDirectory() as root, Cache(root) as cache:
        hints = source_hints(cache)
    limit = hints["threshold"]
    rows = []
    for length in (limit - 1, limit, limit + 1):
        for abort in (False, True):
            with TemporaryDirectory() as root:
                rows.append(observe(root, length, abort))
    return dict(revision=HEAD, hints=hints, rows=rows)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps([collect()]))
    else:
        repo = Path(sys.argv[1]).resolve() / "diskcache.git"
        samples = []
        for _ in range(2):
            with TemporaryDirectory() as root:
                extract(repo, HEAD, "diskcache", root)
                record = run(root, [Path(__file__).resolve()], [HEAD])
                if record["exit"]:
                    raise RuntimeError(record)
                samples.append(record["rows"][0])
        if samples[0] != samples[1]:
            raise ValueError("unstable observations")
        print(json.dumps(samples[0], indent=2))

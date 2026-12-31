"""Run only the local Guard executable. Input archives are data."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time

from contract import validate

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"


def inputs(archive, dest, rev, paths):
    with tarfile.open(archive, "r|gz") as src:
        for item in src:
            if not item.isfile():
                continue
            path = Path(item.name.partition("/")[2])
            if path.suffix.lower() not in {".yml", ".yaml", ".json", ".sql", ".toml"}:
                continue
            if paths and not any(str(path).startswith(prefix) for prefix in paths):
                continue
            assert not path.is_absolute() and ".." not in path.parts
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(src.extractfile(item).read())
        commit = src.pax_headers["comment"]
        assert commit.startswith(rev)
        return commit


def collect(archives, out):
    out.mkdir()
    digest = hashlib.sha256(CLI.read_bytes()).hexdigest()
    (out / "binary.sha256").write_text(digest + "\n")
    for line in (HERE / "targets").read_text().splitlines():
        repo, rev, packs, *paths = line.split()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            commit = inputs(archives / (rev + ".tgz"), root, rev, paths)
            for pack in packs.split(","):
                name = rev + "-" + pack
                report = out / (name + ".json")
                start = time.monotonic()
                proc = subprocess.run([CLI, "guard", pack, ".", "--json-out", report],
                                      cwd=root, capture_output=True, timeout=300)
                elapsed = round(time.monotonic() - start, 3)
                data = json.loads(report.read_text())
                print(repo, pack, elapsed, data["result"], flush=True)
                validate(data, proc.returncode)
                (out / (name + ".meta")).write_text(f"{commit} {elapsed} {proc.returncode}\n")
                if pack == "compose" and data["summary"]:
                    from sample import review
                    (out / (name + ".sample")).write_text(json.dumps(review(root, data)))


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Enable assertions")
    collect(Path(sys.argv[1]), Path(sys.argv[2]).resolve())

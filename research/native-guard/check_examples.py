"""Fast offline checks for the three leading input limitations."""
import json
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"


def check(pack, source, message, *args):
    data = (HERE / "examples" / source).read_bytes()
    proc = subprocess.run([CLI, "guard", pack, "--from-stdin", "--json", *args],
                          input=data, stdout=subprocess.PIPE, check=False)
    doc = json.loads(proc.stdout)
    assert proc.returncode == doc["exit_code"] == (2 if message else 0)
    if message:
        assert doc["result"] == "ERROR" and message in doc["results"][0]["message"]
    else:
        assert doc["result"] == "PASS" and doc["summary"]["results"] == {"VERIFIED": 5}
    print(source, doc["result"], proc.returncode)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Enable assertions")
    if len(sys.argv) == 2:
        CLI = Path(sys.argv[1])
    check("postgres", "baseline.sql.txt", "reference to undeclared table")
    check("postgres", "baseline.sql.txt", "", "--releases", HERE / "examples/releases.toml")
    check("postgres", "syntax.sql.txt", "unsupported CREATE TYPE")
    check("terraform", "unknown.json.txt", "unknown non-benign attribute")

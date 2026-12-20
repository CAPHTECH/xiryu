import json
import os
import subprocess
from pathlib import Path

x = Path(os.environ["XIRYU"]).resolve()
repo = os.environ["CACHE_REPO"]
ops = dict(
    zip("ABCDEFG", ["put_a", "put_b", "zero_a", "zero_b", "advance", "clear", "expire"])
)
base = "978d34d40cdbf3b4cbfce104f3166032cc4ea028"
fix = "c0fdf6abab38040947d6fe2e38c507401d5e2350"
dev = "b8a9bd911937cfaa590fd9d5c768bcff72ccd4ae"


def git(*args):
    return subprocess.check_output(["git", "-C", repo, *args])


def run(rows, folder=Path(".")):
    plan = json.loads(Path("source.json").read_text())["probe"]["plan"]
    plan["cases"] = [
        {
            "id": f"row/{i}",
            "purpose": "strict_probe",
            "steps": [{"action": ops[c]} for c in row],
        }
        for i, row in enumerate(rows)
    ]
    Path("plan.json").write_text(json.dumps(plan))
    p = subprocess.run(
        [
            x,
            "conformance",
            "--domain",
            "protocol",
            "model.dsl",
            "obs.toml",
            "--plan",
            "plan.json",
            "--check-properties",
            "--cmd",
            f"python3 -B {folder.resolve()}/driver.py",
            "--timeout",
            "5",
            "--json",
        ],
        stdout=subprocess.PIPE,
        check=False,
    )
    result = json.loads(p.stdout)
    assert result["exit_code"] == p.returncode
    return result

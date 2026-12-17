"""Check the skill impact of a PR from its merge-base diff and description."""
import json
import os
import subprocess
from pathlib import Path

SURFACES = (
    "xiryu-forge-rs/src/", "xiryu-forge-rs/crates/", "xiryu-forge-rs/examples/",
    "xiryu-forge/", "xiryu-kernel/src/", "domains/", "examples/", "action/", "packaging/",
)
ENTRYPOINTS = {"install.sh", "install.ps1", "action.yml", ".github/workflows/release.yml"}
SKILL = "skills/xiryu/SKILL.md"


def check(paths: list[str], body: str) -> str:
    if not any(p in ENTRYPOINTS or p.startswith(SURFACES) for p in paths):
        return "No implementation or example changes"
    if SKILL in paths:
        return "Skill updated. Review the affected references and example results."
    for line in body.splitlines():
        if line.startswith("Skill unchanged:") and line.removeprefix("Skill unchanged:").strip():
            return "Review the reason for leaving the skill unchanged in the PR description."
    raise ValueError(f"Update {SKILL} and affected references. For internal changes only, "
                     "explain why on a PR description line beginning with 'Skill unchanged:'.")


if __name__ == "__main__":
    pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["pull_request"]
    diff = subprocess.check_output([
        "git", "diff", "--name-only", "--no-renames", "-z",
        f"{pr['base']['sha']}...{pr['head']['sha']}", "--",
    ])
    paths = os.fsdecode(diff).split("\0")
    if not Path(SKILL).is_file():
        raise SystemExit(f"Missing {SKILL}")
    try:
        print(check(paths, pr["body"] or ""))
    except ValueError as exc:
        raise SystemExit(str(exc))

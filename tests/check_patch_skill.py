"""Run the checkout-only skill example in the Rust job with Cargo and CaDiCaL."""
import re
import tempfile
from pathlib import Path

from test_skill_contract import SKILL, example_blocks, example_problems, run_example


def main() -> None:
    path = "references/patch-analysis.md"
    if f"]({path})" not in SKILL.read_text(encoding="utf-8"):
        raise SystemExit(f"Missing skill link to {path}")
    guide = (SKILL.parent / path).read_text(encoding="utf-8")
    (marks, body), = example_blocks(guide)
    with tempfile.TemporaryDirectory() as tmp:
        result = run_example(body, Path(tmp))
    problems = example_problems(marks, result)
    prefixes = re.findall(r"^\| `([^`]+)` \|", guide, re.MULTILINE)
    if not prefixes:
        problems.append("Missing example output prefixes")
    lines = [line.strip() for line in result.stdout.splitlines()]
    for prefix in prefixes:
        if not any(line.startswith(prefix) for line in lines):
            problems.append(f"Missing example result {prefix!r}")
    if problems:
        raise SystemExit("\n".join(problems))
    print(f"Checked {len(prefixes)} patch analysis results")


if __name__ == "__main__":
    main()

"""Run the checkout-only skill example in the Rust job with Cargo and CaDiCaL."""
import re
import tempfile
from pathlib import Path

# Keep the expected scenarios independent of the Markdown parser. Dropping a
# row or its code formatting must not silently reduce coverage.
EXPECTED = {
    "AG Concurrent: safe=false",
    "Circular wait: Violated",
    "Intermittent, weak: Violated",
    "Intermittent, strong: Satisfied",
    "Partner unavailable, local hypothesis: NoFairExecution",
    "Restore possible: Violated",
    "Restore fair: Satisfied",
    "No outage: UnreachableTrigger",
    "OnActivation split-lag: Match",
}


def documented_results(guide: str) -> list[str]:
    prefixes = re.findall(r"^\| `([^`]+)` \|", guide, re.MULTILINE)
    if sorted(prefixes) != sorted(EXPECTED):
        raise ValueError(f"Expected each patch result exactly once. Missing {sorted(EXPECTED - set(prefixes))}, "
                         f"unexpected {sorted(set(prefixes) - EXPECTED)}, rows {len(prefixes)}")
    return prefixes


def main() -> None:
    from test_skill_contract import SKILL, example_blocks, example_problems, run_example

    path = "references/patch-analysis.md"
    if f"]({path})" not in SKILL.read_text(encoding="utf-8"):
        raise SystemExit(f"Missing skill link to {path}")
    guide = (SKILL.parent / path).read_text(encoding="utf-8")
    prefixes = documented_results(guide)
    (marks, body), = example_blocks(guide)
    with tempfile.TemporaryDirectory() as tmp:
        result = run_example(body, Path(tmp))
    problems = example_problems(marks, result)
    lines = [line.strip() for line in result.stdout.splitlines()]
    for prefix in prefixes:
        if not any(line.startswith(prefix) for line in lines):
            problems.append(f"Missing example result {prefix!r}")
    if problems:
        raise SystemExit("\n".join(problems))
    print(f"Checked {len(prefixes)} patch analysis results")


if __name__ == "__main__":
    main()

"""TCB line-count budget (Issue #1 design principle 1, Issue #55).

Every file under `xiryu-kernel/src/` needs a budget. Count physical lines including comments,
blank lines, unit tests and a final unterminated line. Report known Kani-only items separately.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TCB_SRC = REPO / "xiryu-kernel" / "src"

# Paths relative to xiryu-kernel/src, POSIX separators. Non-Kani counts at origin/main 4669772 (Issue #55).
TCB_LINE_BUDGET = {
    "main.rs": 493,
    "bin/xiryu-tt.rs": 971,
}


def count_lines(path: Path) -> tuple[int, int]:
    """Return (budgeted lines, Kani lines) for the kernels' current top-level item layout."""
    lines = path.read_bytes().splitlines()
    kani = 0
    for i, line in enumerate(lines[:-1]):
        if line != b"#[cfg(kani)]":
            continue
        item = lines[i + 1]
        if item in (b"type Map<V> = kani_map::VecMap<V>;", b"type NameSet = kani_map::VecSet;"):
            kani += 2
        elif item in (b"mod verification {", b"mod kani_map {", b"mod kani_proofs {"):
            # The module ends at a standalone closing brace in column one.
            try:
                end = lines.index(b"}", i + 2)
            except ValueError:
                continue
            kani += end - i + 1
    return len(lines) - kani, kani


def tcb_line_counts(src: Path) -> dict[str, tuple[int, int]]:
    return {
        p.relative_to(src).as_posix(): count_lines(p)
        for p in sorted(src.rglob("*"))
        if p.is_file()
    }


def budget_problems(src: Path, budget: dict[str, int]) -> list[str]:
    """Return one message per violation; empty when the TCB is within budget."""
    counts = tcb_line_counts(src)
    problems = []
    for rel, (n, _) in counts.items():
        if rel not in budget:
            problems.append(f"xiryu-kernel/src/{rel}: {n} lines, no budget (every TCB file needs one)")
        elif n > budget[rel]:
            problems.append(
                f"xiryu-kernel/src/{rel}: {n} lines, budget {budget[rel]} (over by {n - budget[rel]})"
            )
    for rel in budget:
        if rel not in counts:
            problems.append(f"xiryu-kernel/src/{rel}: budgeted but missing (stale budget entry)")
    return problems


def budget_report(src: Path, budget: dict[str, int]) -> str:
    counts = tcb_line_counts(src)
    lines = []
    for rel in sorted(set(counts) | set(budget)):
        n, kani = counts.get(rel, ("-", "-"))
        lines.append(f"  xiryu-kernel/src/{rel}: {n} / {budget.get(rel, '-')} (Kani: {kani})")
    total = sum(n for n, _ in counts.values())
    kani_total = sum(k for _, k in counts.values())
    total_budget = sum(budget.values())
    return "\n".join(
        [f"TCB lines (current / budget), total {total} / {total_budget} (Kani: {kani_total}):"]
        + lines
        + ["Raising a budget is an owner decision (Issue #55): edit TCB_LINE_BUDGET in tests/test_tcb_budget.py."]
    )


class TcbLineBudgetTest(unittest.TestCase):
    def test_tcb_within_budget(self):
        self.assertTrue(TCB_SRC.is_dir(), f"missing {TCB_SRC}")
        problems = budget_problems(TCB_SRC, TCB_LINE_BUDGET)
        self.assertEqual(
            problems, [],
            "TCB line budget exceeded:\n" + "\n".join(problems) + "\n" + budget_report(TCB_SRC, TCB_LINE_BUDGET),
        )


class TcbLineBudgetCheckerTest(unittest.TestCase):
    """The checker itself, on a temporary copy of xiryu-kernel/src."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "src"
        shutil.copytree(TCB_SRC, self.src)
        self.budget = {rel: n for rel, (n, _) in tcb_line_counts(self.src).items()}

    def test_exact_budget_passes(self):
        self.assertEqual(budget_problems(self.src, self.budget), [])

    def test_kani_growth_only_changes_the_reported_kani_count(self):
        path = self.src / "bin/xiryu-tt.rs"
        before, kani = count_lines(path)
        path.write_bytes(path.read_bytes().replace(b"mod kani_proofs {", b"mod kani_proofs {\n    // proof"))
        self.assertEqual(count_lines(path), (before, kani + 1))
        self.assertEqual(budget_problems(self.src, self.budget), [])
        self.assertIn(f"bin/xiryu-tt.rs: {before} / {before} (Kani: {kani + 1})", budget_report(self.src, self.budget))

    def test_only_known_kani_items_are_excluded(self):
        path = self.src / "main.rs"
        path.write_bytes(
            b"/// documentation\n#[cfg(kani)]\nmod verification {\n    fn f() {\n    }\n}\n"
            b"\n#[cfg(test)]\nmod tests {\n}\n#[cfg(kani)]\nmod other {\n}\n"
            b"#[cfg(kani)]\ntype Map<V> = kani_map::VecMap<V>;\n"
            b"#[cfg(kani)]\ntype NameSet = kani_map::VecSet;"
        )
        self.assertEqual(count_lines(path), (8, 9))

    def test_one_extra_line_in_kernel_fails(self):
        with (self.src / "main.rs").open("a") as f:
            f.write("// one more line\n")
        n = self.budget["main.rs"]
        self.assertEqual(
            budget_problems(self.src, self.budget),
            [f"xiryu-kernel/src/main.rs: {n + 1} lines, budget {n} (over by 1)"],
        )

    def test_missing_final_newline_counts_as_a_line(self):
        with (self.src / "bin" / "xiryu-tt.rs").open("a") as f:
            f.write("// no newline")
        self.assertEqual(len(budget_problems(self.src, self.budget)), 1)

    def test_new_unbudgeted_file_fails(self):
        (self.src / "extra.rs").write_text("fn f() {}\n")
        self.assertEqual(
            budget_problems(self.src, self.budget),
            ["xiryu-kernel/src/extra.rs: 1 lines, no budget (every TCB file needs one)"],
        )

    def test_stale_budget_entry_fails(self):
        (self.src / "main.rs").unlink()
        self.assertEqual(
            budget_problems(self.src, self.budget),
            ["xiryu-kernel/src/main.rs: budgeted but missing (stale budget entry)"],
        )


if __name__ == "__main__":
    print(budget_report(TCB_SRC, TCB_LINE_BUDGET))
    unittest.main()

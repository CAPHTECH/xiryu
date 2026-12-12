"""TCB line-count budget (Issue #1 design principle 1, Issue #55).

The trusted computing base is every file under `xiryu-kernel/src/`: `main.rs` (`xiryu-kernel`, the DRAT / RUP
checker) and `bin/xiryu-tt.rs` (`xiryu-tt`, the dependent-type checker). Lines are physical lines, as `wc -l`
counts them (comments, blank lines, `#[cfg(test)]` and `#[cfg(kani)]` code included).

The check fails when a file has more lines than its budget, when a file under `xiryu-kernel/src/` has no budget
(a new module cannot grow the TCB unnoticed), or when a budgeted file no longer exists (stale budget).

The numbers in TCB_LINE_BUDGET are an owner decision (Issue #55). Until the owner sets them they are the line
counts at the time the check was added (a ratchet: the TCB cannot grow without an explicit edit here).
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TCB_SRC = REPO / "xiryu-kernel" / "src"

# Paths relative to xiryu-kernel/src, POSIX separators. Provisional: counts at origin/main 4669772 (Issue #55).
TCB_LINE_BUDGET = {
    "main.rs": 626,
    "bin/xiryu-tt.rs": 1389,
}


def count_lines(path: Path) -> int:
    """Physical lines, like `wc -l` plus a final line without a newline."""
    data = path.read_bytes()
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def tcb_line_counts(src: Path) -> dict[str, int]:
    return {
        p.relative_to(src).as_posix(): count_lines(p)
        for p in sorted(src.rglob("*"))
        if p.is_file()
    }


def budget_problems(src: Path, budget: dict[str, int]) -> list[str]:
    """Return one message per violation; empty when the TCB is within budget."""
    counts = tcb_line_counts(src)
    problems = []
    for rel, n in counts.items():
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
    lines = [
        f"  xiryu-kernel/src/{rel}: {counts.get(rel, '-')} / {budget.get(rel, '-')}"
        for rel in sorted(set(counts) | set(budget))
    ]
    total = sum(counts.values())
    total_budget = sum(budget.values())
    return "\n".join(
        [f"TCB lines (current / budget), total {total} / {total_budget}:"]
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
        self.budget = tcb_line_counts(self.src)

    def test_exact_budget_passes(self):
        self.assertEqual(budget_problems(self.src, self.budget), [])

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
    unittest.main()

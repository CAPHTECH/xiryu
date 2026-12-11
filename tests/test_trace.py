"""Shape and content of VIOLATION counterexample traces printed by `check`."""
import re
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel, result_line, run_cli

STEP_RE = re.compile(r"^(  \[LOOP START\] |               )Step (\d+): (.*)$")

# Fully determined trace: a is false at step 0 and forced true afterwards.
DETERMINISTIC_BMC = """mode bmc
steps 2
var a
var b
init not a
init not b
trans a -> next.a
trans not a -> next.a
trans next.b -> b
forbid a
"""


def parse_trace(stdout: str):
    lines = stdout.splitlines()
    start = lines.index("Counterexample Trace:")
    steps, loop_marks, loop_back = [], [], None
    for line in lines[start + 1:]:
        m = STEP_RE.match(line)
        if m:
            idx = int(m.group(2))
            if m.group(1).strip() == "[LOOP START]":
                loop_marks.append(idx)
            body = m.group(3)
            steps.append((idx, set() if body == "(none)" else set(body.split(", "))))
            continue
        # The lasso closes by state equality: the last state *is* the loop-start state.
        m = re.match(r"^  ---> Step (\d+) equals Step (\d+): Steps (\d+)\.\.(\d+) repeat forever "
                     r"\(Liveness violated\)$", line)
        if m:
            last, loop_back, first_rep, last_rep = map(int, m.groups())
            assert (first_rep, last_rep) == (loop_back, last - 1) and last == steps[-1][0], line
            continue
        break
    return steps, loop_marks, loop_back


@requires_cadical
@requires_kernel
class TraceShapeTest(unittest.TestCase):
    def run_spec(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.xry"
            p.write_text(text)
            # Full-state rendering (the default is diff-compressed since #26; see test_agent_output).
            return run_cli("check", "--full-trace", str(p))

    def test_bmc_violation_exact_trace(self):
        proc = self.run_spec(DETERMINISTIC_BMC)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VIOLATION")
        steps, loop_marks, loop_back = parse_trace(proc.stdout)
        # BMC checks each depth d = 0..steps as a separate query ("bad at exactly step d")
        # and stops at the first SAT one, so the trace ends at the shallowest violating
        # step (here depth 1, although `steps 2`). This is what makes violations on runs
        # that cannot be extended to `steps` transitions visible. The trace is still
        # fully determined by the spec, so it is asserted exactly.
        self.assertEqual(steps, [(0, set()), (1, {"a"})])
        self.assertEqual(loop_marks, [])
        self.assertIsNone(loop_back)
        self.assertNotIn("repeat forever", proc.stdout)

    def test_ltl_violation_lasso_shape(self):
        proc = run_cli("check", "--full-trace", "examples/poc_ltl/liveness_approval.xry")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(result_line(proc.stdout), "VIOLATION")
        steps, loop_marks, loop_back = parse_trace(proc.stdout)
        # steps 4 -> states 0..4, in order
        self.assertEqual([i for i, _ in steps], [0, 1, 2, 3, 4])
        statuses = ["status==" + s for s in ("draft", "review", "approved", "rejected")]
        for i, active in steps:
            # enum rendering uses `==` and exactly one value is active per step
            self.assertEqual(len(active), 1, f"step {i}: {active}")
            self.assertIn(next(iter(active)), statuses)
        self.assertEqual(steps[0][1], {"status==draft"})
        self.assertEqual(len(loop_marks), 1)
        self.assertEqual(loop_back, loop_marks[0])
        l = loop_marks[0]
        # lasso: last state equals loop-start state, and the loop never reaches a goal
        self.assertEqual(steps[-1][1], steps[l][1])
        loop_states = set().union(*(a for _, a in steps[l:]))
        self.assertIn("status==review", loop_states)
        self.assertFalse(loop_states & {"status==approved", "status==rejected"})

    def test_ltl_witness_is_at_the_requested_bound(self):
        # Documented behaviour (README "Results and exit codes"): one lasso query at
        # depth `steps`, so the witness has steps+1 states even when a shorter lasso
        # (here a one-state self-loop) exists. It is not a shortest counterexample.
        proc = self.run_spec("mode ltl\nsteps 4\nvar a\nrule not a\neventually a\n")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        steps, loop_marks, loop_back = parse_trace(proc.stdout)
        self.assertEqual([i for i, _ in steps], [0, 1, 2, 3, 4])
        self.assertEqual(len(loop_marks), 1)
        self.assertEqual(loop_back, loop_marks[0])
        self.assertIn(f"Step 4 equals Step {loop_back}", proc.stdout)


if __name__ == "__main__":
    unittest.main()

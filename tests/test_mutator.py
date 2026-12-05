"""`meta` (mutation meta-verification) on specs with known redundant / necessary rules."""
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel, run_cli

# `a` can never become true, so `rule not (a and b)` is deliberately redundant.
# Both `trans` lines are needed for `forbid b`.
REDUNDANT_SPEC = """mode bmc
steps 2
var a
var b
init not a
init not b
rule not (a and b)
trans next.a -> a
trans next.b -> a
forbid b
"""


@requires_cadical
@requires_kernel
class MutatorTest(unittest.TestCase):
    def meta(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spec.xry"
            p.write_text(text)
            proc = run_cli("meta", str(p))
            # the mutator must not touch the input file
            self.assertEqual(p.read_text(), text)
        return proc

    def test_redundant_rule_is_warned(self):
        proc = self.meta(REDUNDANT_SPEC)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(
            lines,
            [
                "[meta] Base spec: VERIFIED",
                "[meta] WARN (redundant or weak check -> VERIFIED): 'spec.xry:7: rule not (a and b)'",
                "[meta] PASS (caught): 'spec.xry:8: trans next.a -> a'",
                "[meta] PASS (caught): 'spec.xry:9: trans next.b -> a'",
            ],
        )

    def test_all_necessary_rules_pass(self):
        proc = self.meta(REDUNDANT_SPEC.replace("rule not (a and b)\n", ""))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("PASS (caught)"), 2)
        self.assertNotIn("WARN", proc.stdout)

    def test_base_violation_fails_before_mutating(self):
        proc = run_cli("meta", "examples/poc_ltl/liveness_approval.xry")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("[meta] Base spec: VIOLATION", proc.stdout)
        self.assertIn("[meta] FAIL: Base spec must be VERIFIED before meta-check.", proc.stdout)
        self.assertNotIn("PASS", proc.stdout)


if __name__ == "__main__":
    unittest.main()

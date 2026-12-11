"""CNF encoding of declarations: one CNF variable per typed (declaration, value) atom and step.

Distinct surface atoms must never share a CNF variable (the old `name__value` string
mangling mapped `a==_x` and `a_==x` to the same bit), duplicate / empty declarations are
SPEC ERRORs, signed `int` ranges work end to end, and trace decoding inverts the encoding.
"""
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import requires_cadical, requires_kernel, result_line, run_cli

def write(tmp: str, text: str) -> str:
    p = Path(tmp) / "spec.xry"
    p.write_text(text)
    return str(p)


def trace_steps(stdout: str) -> list[set[str]]:
    out = []
    for line in stdout.splitlines():
        s = line.strip()
        if s.startswith("[LOOP START] "):
            s = s[len("[LOOP START] "):]
        if s.startswith("Step "):
            body = s.split(": ", 1)[1]
            out.append(set() if body == "(none)" else set(body.split(", ")))
    return out


# Blocker B1: `a==_x` and `a_==x` used to share the CNF variable `a___x`, so the
# violating initial state (a=_x, a_=z) was erased and the spec reported VERIFIED.
COLLIDING_ENUMS = "enum a = _x | y\nenum a_ = x | z\ninit a_==z\nforbid a==_x\n"
# A plain `var` spelled like an expanded enum atom used to alias it.
VAR_VS_ENUM = "enum e = red | green\nvar e__red\ninit e==green\ninit e__red\nforbid e==green and e__red\n"
# int atoms spelled like a var: `n__1` vs `n==1`.
VAR_VS_INT = "int n 0..1\nvar n__1\ninit n==0\ninit n__1\nforbid n==0 and n__1\n"
SIGNED_MIXED = "int n -1..1\ninit n==-1\nforbid n==-1\n"
SIGNED_ALL_NEGATIVE = (
    "mode bmc\nsteps 2\nint n -3..-2\ninit n==-3\n"
    "trans n==-3 -> next.n==-2\ntrans n==-2 -> next.n==-2\nforbid n==-2\n"
)
SIGNED_VERIFIED = "mode induction\nsteps 1\nint n -2..0\ninit n==-2\ntrans n==-2 -> next.n==-2\nforbid n!=-2\n"


@requires_cadical
@requires_kernel
class EncodingCliTest(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            # Full-state rendering (the default is diff-compressed since #26; see test_agent_output).
            return run_cli("check", "--full-trace", write(tmp, text))

    def assert_violation(self, text, trace):
        proc = self.check(text)
        self.assertEqual(result_line(proc.stdout), "VIOLATION", proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(trace_steps(proc.stdout), trace)

    def test_colliding_enum_spellings_are_distinct(self):
        self.assert_violation(COLLIDING_ENUMS, [{"a==_x", "a_==z"}])

    def test_var_spelled_like_enum_atom_is_distinct(self):
        self.assert_violation(VAR_VS_ENUM, [{"e==green", "e__red"}])

    def test_var_spelled_like_int_atom_is_distinct(self):
        self.assert_violation(VAR_VS_INT, [{"n==0", "n__1"}])

    def test_signed_int_range(self):
        self.assert_violation(SIGNED_MIXED, [{"n==-1"}])

    def test_all_negative_int_range(self):
        self.assert_violation(SIGNED_ALL_NEGATIVE, [{"n==-3"}, {"n==-2"}])

    def test_signed_int_range_verified(self):
        proc = self.check(SIGNED_VERIFIED)
        self.assertEqual(result_line(proc.stdout), "VERIFIED", proc.stdout + proc.stderr)
        self.assertIn("INFINITE-STEP VERIFIED (k-Induction)", proc.stdout)

    def test_colliding_names_in_ltl_trace(self):
        text = ("mode ltl\nsteps 2\nenum a = _x | y\nenum a_ = x | z\ninit a==_x\ninit a_==z\n"
                "trans a==_x -> next.a==_x\ntrans a_==z -> next.a_==z\neventually a_==x\n")
        proc = self.check(text)
        self.assertEqual(result_line(proc.stdout), "VIOLATION", proc.stdout + proc.stderr)
        for state in trace_steps(proc.stdout):
            self.assertEqual(state, {"a==_x", "a_==z"})


# spec -> fragment of the one-line SPEC ERROR message
DECL_ERRORS = {
    "enum e = a | a | b\nforbid e==a\n": "duplicate value 'a' in enum 'e'",
    "var a\nvar a\nforbid a\n": "'a' is already declared",
    "var a\nenum a = x | y\nforbid a\n": "'a' is already declared",
    "enum a = x | y\nint a 0..1\nforbid a==x\n": "'a' is already declared",
    "int n 0..1\nint n 0..2\nforbid n==0\n": "'n' is already declared",
    "enum e =\nforbid e==a\n": "Invalid enum value ''",
    "enum e = a |\nforbid e==a\n": "Invalid enum value ''",
    "enum e = | \nforbid e==a\n": "Invalid enum value ''",
    "int n 2..1\nforbid n==1\n": "lo <= hi",
    "var not\nforbid a\n": "reserved word",
    "enum next = a | b\nforbid next==a\n": "reserved word",
    "int n -1..1\nforbid n==2\n": "'2' is not a declared value of int 'n'",
    "int n -1..1\nforbid 2==n\n": "'2' is not a declared value of int 'n'",
    "int n -1..1\nforbid n<2\n": "'2' is not a declared value of int 'n'",
    "int n -1..1\nforbid -2<n\n": "'-2' is not a declared value of int 'n'",
    "int n -1..1\nforbid n==x\n": "'x' is not a declared value of int 'n'",
    "enum e = a | b\nforbid e\n": "'e' is an enum/int",
    "var c\nenum d = x | y\nrule c==d\nforbid c\n": "Cannot compare boolean `var` 'c' with enum 'd'",
    "enum c = x | y\nenum d = x | z\nrule c==d\nforbid c==x\n": "enum value sets do not match",
}


class DeclarationErrorTest(unittest.TestCase):
    def test_declaration_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            for text, fragment in DECL_ERRORS.items():
                with self.subTest(spec=text):
                    proc = run_cli("check", write(tmp, text))
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    lines = proc.stderr.strip().splitlines()
                    self.assertEqual(len(lines), 1, proc.stderr)
                    self.assertTrue(lines[0].startswith("[xiryu] SPEC ERROR: "), lines[0])
                    self.assertIn(fragment, lines[0])
                    self.assertEqual(proc.stdout, "")


class AllocationTest(unittest.TestCase):
    """Typed atom -> CNF variable allocation is injective and decoding inverts it."""

    SPECS = [
        "mode bmc\nsteps 2\n" + COLLIDING_ENUMS,
        "mode induction\nsteps 1\n" + VAR_VS_ENUM,
        "mode bmc\nsteps 1\n" + VAR_VS_INT + "int m -2..1\nenum k = 1 | 01 | _1\n",
        "mode ltl\nsteps 3\nenum a = _x | y\nenum a_ = x | z\nvar a___x\nint n -1..1\neventually a_==x\n"
        "always_eventually a==_x -> n==-1\n",
    ]

    def all_phases(self, text):
        import bmc_compiler as bc

        spec = bc.parse_spec(text)
        yield "sanity", bc.sanity_cnf(spec)
        yield from bc.iter_phases(spec)

    def test_injective(self):
        for text in self.SPECS:
            for name, cnf in self.all_phases(text):
                with self.subTest(spec=text, phase=name):
                    atoms = cnf.atoms
                    self.assertEqual(len(set(atoms)), len(atoms))
                    ids = [cnf.atom_id(t, a) for t in range(cnf.steps + 1) for a in atoms]
                    self.assertEqual(len(set(ids)), len(ids), "two (step, atom) keys share a CNF variable")
                    self.assertTrue(all(1 <= i <= cnf.num_vars for i in ids))
                    aux = set(cnf.loop_vars.values())
                    self.assertFalse(aux & set(ids), "auxiliary loop variable aliases a state atom")
                    expected = sum(1 if d.kind == "bool" else len(d.values) for d in cnf.decls)
                    self.assertEqual(len(atoms), expected)

    def test_decode_inverts_encode(self):
        rng = random.Random(7)
        for text in self.SPECS:
            for name, cnf in self.all_phases(text):
                with self.subTest(spec=text, phase=name):
                    for _ in range(20):
                        states = [
                            {d.name: rng.choice((False, True)) if d.kind == "bool" else rng.choice(d.values)
                             for d in cnf.decls}
                            for _ in range(cnf.steps + 1)
                        ]
                        assignment = {v: False for v in range(1, cnf.num_vars + 1)}
                        for t, st in enumerate(states):
                            for d in cnf.decls:
                                if d.kind == "bool":
                                    assignment[cnf.atom_id(t, (d.name, None))] = st[d.name]
                                else:
                                    assignment[cnf.atom_id(t, (d.name, st[d.name]))] = True
                        self.assertEqual([cnf.decode_state(assignment, t) for t in range(cnf.steps + 1)], states)

    def test_int_values_are_ints(self):
        import bmc_compiler as bc

        spec = bc.parse_spec("int n -2..1\nforbid n==-2\n")
        (decl,) = spec.decls
        self.assertEqual(decl.values, (-2, -1, 0, 1))
        self.assertEqual([a for a in bc.sanity_cnf(spec).atoms], [("n", v) for v in (-2, -1, 0, 1)])


class DomainWidthLimitTest(unittest.TestCase):
    """R5 (round 2, N2): an int range / enum wider than bmc_compiler.MAX_DOMAIN_VALUES is a
    SPEC ERROR (exit 2), detected arithmetically before the domain is materialized."""

    def setUp(self):
        import bmc_compiler as bc
        self.bc = bc
        self.max = bc.MAX_DOMAIN_VALUES

    def test_limit_is_documented_value(self):
        self.assertEqual(self.max, 1024)

    def test_boundary(self):
        bc, m = self.bc, self.max
        ok = [f"int n 0..{m - 1}\nforbid n==0\n", f"int n -5..{m - 6}\nforbid n==0\n",
              "enum e = " + " | ".join(f"v{i}" for i in range(m)) + "\nforbid e==v0\n"]
        for text in ok:
            self.assertEqual(len(bc.parse_spec(text).decls[0].values), m)
        bad = [f"int n 0..{m}\nforbid n==0\n", f"int n -1..{m - 1}\nforbid n==0\n",
               "enum e = " + " | ".join(f"v{i}" for i in range(m + 1)) + "\nforbid e==v0\n"]
        for text in bad:
            with self.assertRaisesRegex(bc.XrySpecError, f"{m + 1} values.*at most {m}"):
                bc.parse_spec(text)

    def test_huge_ranges_are_spec_errors_on_the_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rng in ("0..9223372036854775807", "-9223372036854775808..9223372036854775807",
                        "0.." + "9" * 4000):
                with self.subTest(rng=rng[:30]):
                    proc = run_cli("check", write(tmp, f"int n {rng}\nforbid n==0\n"))
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    lines = proc.stderr.strip().splitlines()
                    self.assertEqual(len(lines), 1, proc.stderr)
                    self.assertTrue(lines[0].startswith("[xiryu] SPEC ERROR: "), lines[0])
                    self.assertIn("at most", lines[0])

    def test_huge_range_is_rejected_without_allocating(self):
        # Under a 512 MiB address-space limit: materializing 10^9 values (or even the
        # pairwise one-hot clauses of a far smaller domain) would raise MemoryError.
        code = (
            "import resource, sys\n"
            f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent / 'xiryu-forge')!r})\n"
            "import bmc_compiler as bc\n"
            "resource.setrlimit(resource.RLIMIT_AS, (512 << 20, 512 << 20))\n"
            "for text in ('int n 0..1000000000\\nforbid n==0\\n',\n"
            "             'int n 0..99999999999999999999\\nforbid n==0\\n'):\n"
            "    try:\n"
            "        bc.parse_spec(text)\n"
            "    except bc.XrySpecError as e:\n"
            "        print('SPEC ERROR', e)\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("SPEC ERROR"), 2, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()

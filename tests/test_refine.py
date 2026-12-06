"""Calibrate refinement against injected faults and a finite-state Python oracle."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
import io
from itertools import product
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import xiryu  # also sets the module path for the forge
import bmc_compiler as bc
import refine


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/refine"
DESIGN, REQ, MAP = ((EXAMPLE / name).read_text() for name in ("design.xry", "requirements.xry", "map.txt"))


def _cli(design=DESIGN, req=REQ, mapping=MAP):
    with tempfile.TemporaryDirectory() as temp:
        files = tuple(Path(temp) / n for n in ("d.xry", "r.xry", "map.txt"))
        for path, text in zip(files, (design, req, mapping)):
            path.write_text(text)
        return subprocess.run(
            [sys.executable, str(ROOT / "xiryu.py"), "refine", *files],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )


def _decisions(d, r, m):
    design, req = bc.parse_spec(d), bc.parse_spec(r)
    mapping = refine.parse_mapping(m, design, req)
    return {res.name: res.design is None for res in refine.obligations(design, req, mapping)}


class RefineCLI(unittest.TestCase):
    def test_approval_example(self):
        res = _cli()
        self.assertEqual(res.returncode, 0, res)
        self.assertEqual(res.stdout, "REFINES\n")

    def test_injected_approval_faults(self):
        faults = (
            ("shift finance review to draft", DESIGN, MAP.replace(
                "(phase==manager_review or phase==finance_review) -> submitted",
                "(phase==manager_review) -> submitted | (phase==finance_review) -> draft",
            ), "Step(manager_pass)"),
            ("weaken pay guard", DESIGN.replace(
                "action pay: phase==approved", "action pay: phase==approved or phase==finance_review",
            ), MAP, "Step(pay)"),
            ("add unmodelled step", DESIGN + "\naction reopen: phase==paid => next.phase==approved\n",
             MAP, "Step(reopen)"),
            ("weaken init", DESIGN.replace("init phase==draft and", "init (phase==draft or phase==paid) and"),
             MAP, "Init"),
            ("drop rule", DESIGN.replace("rule phase==approved -> (manager_ok and finance_ok)\n", ""),
             MAP, "Rule"),
            ("enum gap", DESIGN, MAP.replace(" | (phase==paid) -> paid", ""), "MapTotal"),
        )
        for name, design, mapping, ob in faults:
            with self.subTest(name=name):
                self.assertNotEqual((design, mapping), (DESIGN, MAP))
                res = _cli(design=design, mapping=mapping)
                self.assertEqual(res.returncode, 1, res)
                self.assertEqual(res.stdout.splitlines()[0], f"REFINEMENT VIOLATION: {ob}")
                self.assertIn("  s = {", res.stdout)
                self.assertIn("  map(s) = {", res.stdout)
                self.assertEqual("  s' = {" in res.stdout, ob.startswith("Step("))
                self.assertEqual("  map(s') = {" in res.stdout, ob.startswith("Step("))
                if ob == "MapTotal":
                    self.assertIn('"matches": []', res.stdout)

    def test_invalid_input(self):
        for mapping in (
            MAP.split("authorized :=")[0], MAP + "authorized := true\n", MAP + "extra := true\n",
            MAP.replace("manager_ok and finance_ok", "next.manager_ok"),
            MAP.replace("manager_ok and finance_ok", "returns + 1"),
            MAP.replace("-> paid", "-> missing"), MAP.replace("(phase==paid) -> paid", "phase==paid -> paid"),
        ):
            with self.subTest(mapping=mapping):
                res = _cli(mapping=mapping)
                self.assertEqual(res.returncode, 2, res)
                self.assertEqual(res.stdout, "")
                self.assertIn("SPEC ERROR", res.stderr)

    def test_tool_failure_and_replay_disagreement_dont_give_verdict(self):
        argv = ["xiryu.py", "refine", *(str(EXAMPLE / n) for n in ("design.xry", "requirements.xry", "map.txt"))]
        total_state = dict(phase="draft", manager_ok=False, finance_ok=False, returns=0)
        for answer, message in (
            (("REJECTED", None, None, "bad DRAT"), "no certified verdict (REJECTED)"),
            (("SAT", [total_state], None, ""), "internal error: SAT model did not replay"),
        ):
            with self.subTest(answer=answer), patch.object(sys, "argv", argv), patch.object(
                refine.runner, "_solve_and_certify", return_value=answer,
            ), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as raised:
                    xiryu.main()
                self.assertEqual(raised.exception.code, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(message, err.getvalue())

    def test_actionless_steps_and_stutter(self):
        design = "var p\ninit not p\ntrans next.p\nforbid false\n"
        req = "var q\ninit not q\ntrans not q and next.q\nforbid q\n"
        res = _cli(design, req, "q := p\n")
        self.assertEqual(res.returncode, 0, res)  # second design step stutters, even though req.trans is false then
        res = _cli(design, req.replace("trans not q and next.q", "trans false"), "q := p\n")
        self.assertEqual(res.returncode, 1, res)
        self.assertIn("REFINEMENT VIOLATION: Step(trans)", res.stdout)

    def test_duplicate_enum_results_and_int_range(self):
        d = "var p\nint n 0..2\nrule n < 2\nforbid false\n"
        r = "enum e = yes | no\nint x 0..2\nforbid false\n"
        m = "e := case (p -> p) -> yes | (p) -> yes\nx := n + 1\n"
        res = _cli(d, r, m)
        self.assertEqual(res.returncode, 0, res)
        res = _cli(d.replace("rule n < 2\n", ""), r, m)
        self.assertEqual(res.returncode, 1, res)
        self.assertIn("REFINEMENT VIOLATION: MapTotal", res.stdout)
        self.assertIn('"x": 3', res.stdout)
        res = _cli(d, r, m.replace("(p) -> yes", "(p) -> no"))
        self.assertEqual(res.returncode, 1, res)
        self.assertIn("REFINEMENT VIOLATION: MapTotal", res.stdout)
        self.assertIn('"matches": ["yes", "no"]', res.stdout)


# Independent structured generator and interpreter. The compiler and refine never see
# these objects: they get text from the renderer, while the oracle uses Python values.
@dataclass(frozen=True)
class Model:
    init: tuple                  # conjunction of (slot, value) tests
    rule: tuple                  # two tests, first implies second
    trans: tuple | bool          # a current-state test implies a next-state test, or constant
    actions: tuple               # (guard test, updates), updates are constants or relative offsets


@dataclass(frozen=True)
class Layout:
    prefix: str
    flips: tuple
    enum_order: tuple
    reflect: bool

    @property
    def e(self):
        return len(self.flips)

    def var(self, slot):
        return f"{self.prefix}b{slot}" if slot < self.e else self.prefix + ("phase" if slot == self.e else "n")

    def enum(self, physical):
        return f"{self.prefix}v{physical}"

    def literal(self, test, nxt=False):
        i, v = test
        name = ("next." if nxt else "") + self.var(i)
        if i < self.e:
            return name if bool(v) != self.flips[i] else "not " + name
        if i == self.e:
            return f"{name}=={self.enum(self.enum_order.index(v))}"
        return f"{name}=={2 - v if self.reflect else v}"

    def render(self, model):
        lines = [*(f"var {self.var(i)}" for i in range(self.e)),
                 f"enum {self.var(self.e)} = " + " | ".join(self.enum(i) for i in range(len(self.enum_order))),
                 f"int {self.var(self.e + 1)} 0..2", "forbid false"]
        lines.extend(f"init {self.literal(t)}" for t in model.init)
        if model.rule:
            lines.append(f"rule {self.literal(model.rule[0])} -> {self.literal(model.rule[1])}")
        if isinstance(model.trans, bool):
            lines.append(f"trans {str(model.trans).lower()}")
        else:
            lines.append(f"trans {self.literal(model.trans[0])} -> {self.literal(model.trans[1], True)}")
        for j, (test, updates) in enumerate(model.actions):
            effect = []
            for i, v, relative in updates:
                name = self.var(i)
                delta = -v if self.reflect else v
                effect.append(f"next.{name}=={name}{delta:+d}" if relative else self.literal((i, v), True))
            lines.append(f"action {self.prefix}act{j}: {self.literal(test)} => {' and '.join(effect)}")
        return "\n".join(lines)

    def decode(self, state):
        return (*[v ^ flip for v, flip in zip(state, self.flips)], self.enum_order[state[-2]],
                2 - state[-1] if self.reflect else state[-1])


def _map_text(layout, req, fault):
    lines = []
    for i, flip in enumerate(layout.flips):
        name = layout.var(i)
        expr = f"({name} <-> false)" if flip else f"{name} and true"
        lines.append(f"{req.var(i)} := {expr}")
    i = layout.e
    branches = [f"({layout.var(i)}=={layout.enum(p)}) -> {req.enum(v)}" for p, v in enumerate(layout.enum_order)]
    if fault == "gap":
        branches = branches[1:]
    if fault == "overlap":
        branches.append(f"({layout.var(i)}=={layout.enum(0)}) -> {req.enum((layout.enum_order[0] + 1) % len(branches))}")
    lines.append(f"{req.var(i)} := case " + " | ".join(branches))
    n = layout.var(i + 1)
    expr = f"(2 - {n})" if layout.reflect else f"({n} + 0)"
    lines.append(f"{req.var(i + 1)} := {expr}" + (" + 1" if fault == "range" else ""))
    return "\n".join(lines)


def _cases(seed, count):
    rng = random.Random(seed)
    for j in range(count):
        bits, vals = rng.choice((3, 4)), rng.choice((2, 3))
        sizes = (2,) * bits + (vals, 3)
        dl = Layout("d", tuple(bool(rng.getrandbits(1)) for _ in range(bits)),
                    tuple(rng.sample(range(vals), vals)), bool(rng.getrandbits(1)))
        rl = Layout("r", (False,) * bits, tuple(range(vals)), False)

        def lit(i=None):
            i = rng.randrange(len(sizes)) if i is None else i
            return i, rng.randrange(sizes[i])

        def action():
            updates = []
            for i in rng.sample(range(len(sizes)), rng.choice((1, 1, 2))):
                relative = i == bits + 1 and bool(rng.getrandbits(1))
                updates.append((i, rng.choice((-1, 1)) if relative else rng.randrange(sizes[i]), relative))
            return (lit(), tuple(updates))

        d = Model((lit(rng.randrange(bits)), lit(bits + 1)), (lit(), lit()),
                  rng.choice((True, (lit(), lit()))), tuple(action() for _ in range(rng.randint(2, 4))))
        mode = j % 8
        r = d
        if mode == 2:
            i, v = d.init[0]
            r = replace(d, init=((i, 1 - v), d.init[1]))
        elif mode == 3:
            r = replace(d, rule=(lit(), lit()))
        elif mode == 4:
            r = replace(d, trans=(lit(), lit()))
        elif mode == 5:
            r = replace(d, actions=(action(),) + d.actions[1:])
        elif mode == 6:
            r = replace(d, init=(lit(),), rule=(lit(), lit()), trans=(lit(), lit()),
                        actions=tuple(action() for _ in range(rng.randint(2, 4))))
        elif mode == 7:
            r = replace(d, actions=tuple(reversed(d.actions)))
        fault = None if j < 320 else ("gap", "overlap", "range")[j % 3]
        yield sizes, dl, rl, d, r, fault


def _oracle(sizes, dl, d, r, fault, *, forget_req_frame=False):
    states = tuple(product(*(range(n) for n in sizes)))
    domain = set(states)

    def test(st, lit):
        i, v = lit
        return st[i] == v

    def legal(st, model):
        return not model.rule or not test(st, model.rule[0]) or test(st, model.rule[1])

    def transition(s, t, model):
        if isinstance(model.trans, bool):
            return model.trans
        return not test(s, model.trans[0]) or test(t, model.trans[1])

    def edges(sts, model, action, forget_frame=False):
        guard, updates = action
        for s in sts:
            if not test(s, guard):
                continue
            target = {i: s[i] + v if relative else v for i, v, relative in updates}
            for t in sts:
                if (transition(s, t, model)
                        and all(t[i] == v for i, v in target.items())
                        and (forget_frame or all(t[i] == v for i, v in enumerate(s) if i not in target))):
                    yield s, t

    concrete = [(s, dl.decode(s)) for s in states]
    d_legal = [sem for _, sem in concrete if legal(sem, d)]
    images = {}
    for raw, s in concrete:
        if not legal(s, d):
            continue
        if raw[-2] == 0 and fault in ("gap", "overlap"):
            return {"MapTotal": False}
        image = (*s[:-1], s[-1] + 1) if fault == "range" else s
        if image not in domain:
            return {"MapTotal": False}
        images[s] = image
    result = {
        "MapTotal": True,
        "Init": all(not all(test(s, a) for a in d.init) or all(test(images[s], a) for a in r.init)
                    for s in d_legal),
        "Rule": all(legal(images[s], r) for s in d_legal),
    }
    # Include steps at illegal requirement endpoints here: Rule is checked separately,
    # so Step must not implicitly filter the mapped endpoints when Rule fails.
    r_edges = {edge for action in r.actions for edge in edges(states, r, action, forget_req_frame)}
    for j, action in enumerate(d.actions):
        result[f"Step(dact{j})"] = all(images[s] == images[t] or (images[s], images[t]) in r_edges
                                      for s, t in edges(d_legal, d, action))
    return result


class DifferentialRefine(unittest.TestCase):
    def test_finite_state_oracle(self):
        seed, count = 0x51F17E, 344
        totals, outcomes, broken_cases = Counter(), Counter(), []
        for i, (sizes, dl, rl, design, req, fault) in enumerate(_cases(seed, count)):
            d, r, m = dl.render(design), rl.render(req), _map_text(dl, rl, fault)
            expected = _oracle(sizes, dl, design, req, fault)
            actual = _decisions(d, r, m)
            self.assertEqual(actual, expected, f"seed={seed} case={i}\n{d}\n---\n{r}\n---\n{m}")
            totals["REFINES" if all(actual.values()) else "VIOLATION"] += 1
            for name, accepted in actual.items():
                outcomes[name.split("(")[0], accepted] += 1
            if _oracle(sizes, dl, design, req, fault, forget_req_frame=True) != actual:
                broken_cases.append(i)
        self.assertGreaterEqual(totals["REFINES"], 80)
        self.assertGreaterEqual(totals["VIOLATION"], 80)
        for kind in ("MapTotal", "Init", "Rule", "Step"):
            self.assertGreater(outcomes[kind, False], 0, kind)
        self.assertTrue(broken_cases, "ignoring requirement frame must change at least one verdict")
        print(f"refine differential: seed={seed}, pairs={count}, {dict(totals)}, mismatches=0; "
              f"obligations={dict(sorted(outcomes.items()))}; "
              f"broken oracle: {len(broken_cases)} mismatching pairs, first case={broken_cases[0]}", flush=True)


if __name__ == "__main__":
    unittest.main()

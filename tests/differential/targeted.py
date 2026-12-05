"""Targeted ltl_complete specs (templates with `steps STEPS`) for the "too strong" LTL
faults: every one has a real fair counterexample (the reference reports an exact liveness
violation), so at no bound 1..MAX_STEPS may the pipeline report VERIFIED. e1-e6 come from
the LTL encoder review; e4_fig8 is the only one that separates dropping the fairness-phase
tracker `ph` from the simple-path distinctness (calibrate L1); e7_ae_goal_in_stem has the
goal true only in the stem of the counterexample lasso (calibrate L3, at steps 3).

They are part of the calibration corpus (calibrate.py) and of the regression tests.
"""
from __future__ import annotations

MAX_STEPS = 13

TEMPLATES = {
    "e1_two_onehots": """\
mode ltl_complete
steps STEPS
enum p = A | B
enum q = X | Y | Z
var g
init p==A and q==X and not g
action ab: p==A and not g => next.p==B and not next.g
action bx: p==B and q==X => next.p==A and next.q==Y and not next.g
action by: p==B and q==Y => next.p==A and next.q==Z and not next.g
action bz: p==B and q==Z => next.p==A and next.q==X and not next.g
action esc: p==A and q==X and not g => next.g
action stay: g => true
fair (p==B and q==Z) or g
eventually g
""",
    "e2_bools_counter": """\
mode ltl_complete
steps STEPS
var b0
var b1
var b2
var g
init not b0 and not b1 and not b2 and not g
action inc: not g => (next.b0 <-> not b0) and (next.b1 <-> (b1 <-> not b0)) and (next.b2 <-> (b2 <-> not (b0 and b1)))
action esc: not g and not b0 and not b1 and not b2 => next.g
action stay: g => true
fair (b0 and b1 and b2) or g
always_eventually b0 -> g
""",
    "e3_int_arith": """\
mode ltl_complete
steps STEPS
int c 0..4
int d 0..1
var g
init c==0 and d==0 and not g
action inc: c<4 and not g => next.c==c+1
action wrap: c==4 and not g => next.c==0 and next.d==1-d
action esc: c==0 and d==0 and not g => next.g
action stay: g => true
fair (c==4 and d==1) or g
eventually g
""",
    "e4_fig8": """\
mode ltl_complete
steps STEPS
enum p = H | A | B | Z
var g
init p==H and not g
action ha: p==H => next.p==A
action ah: p==A => next.p==H
action hb: p==H => next.p==B
action bh: p==B => next.p==H
action hz: p==H => next.p==Z and next.g
action zz: p==Z => true
fair p==A or p==Z
fair p==B or p==Z
eventually g
""",
    "e5_fig8_ae": """\
mode ltl_complete
steps STEPS
enum p = H | A | B | C | Z
var g
init p==H and not g
action ha: p==H => next.p==A and not next.g
action ab: p==A => next.p==B and not next.g
action bh: p==B => next.p==H and not next.g
action hc: p==H => next.p==C and not next.g
action ch: p==C => next.p==H and not next.g
action hz: p==H => next.p==Z and next.g
action zz: p==Z => true
fair p==B or p==Z
strong_fair p==H -> next.p==C
always_eventually p==A -> g
""",
    "e6_strong_bool": """\
mode ltl_complete
steps STEPS
var x
var y
var g
init not x and not y and not g
action s1: not g and not x and not y => next.x
action s2: not g and x and not y => next.y
action s3: not g and x and y => not next.x
action s4: not g and not x and y => not next.y
action esc: not g and not x and not y => next.g
action stay: g => true
strong_fair (not x and y) -> (not next.y)
weak_fair s3
always_eventually x -> g
""",
    "e7_ae_goal_in_stem": """\
mode ltl_complete
steps STEPS
enum p = S | A | L
var g
init p==S and g
action sa: p==S => next.p==A and not next.g
action al: p==A => next.p==L and not next.g
action ll: p==L => true
action la: p==L => next.p==A
always_eventually p==L -> g
""",
}


def instances() -> dict[str, str]:
    """{"<name>@<steps>": spec text} for steps 1..MAX_STEPS."""
    return {f"{name}@{k}": text.replace("STEPS", str(k))
            for name, text in TEMPLATES.items() for k in range(1, MAX_STEPS + 1)}

"""Per-instance 1-step translation validation (TV) for DSFLs across all 4 `.xry` modes.

For one user spec, the lowered `.xry` (Side A, parsed and Tseitin-encoded by `bmc_compiler`,
the same code that unrolls it for solving) is compared with symbolic 1-step semantics of the
same domain text (Side B: plain data produced by a Python DSFL's `reference.py` `semantics()`
or by `declarative_domain.build_semantics()`, encoded to CNF by `_BEncoder` below, which shares
no code with `bmc_compiler`'s emitter). Each obligation is one CNF "A xor B" under the domain
constraints (plus a synthetic one-hot action enum `__tv_action` when fairness references actions);
UNSAT is certified by `xiryu-kernel` through `runner._solve_and_certify`, while SAT yields a
concrete witness that is re-evaluated on both sides.

Obligations (premise: every enum/int variable has exactly one value in s and s'):
  Init:                        Init_A(s)                            <-> Init_B(s)
  Assume:                      Rule_A(s)                            <-> Assume_B(s)
  Trans(t) [skipped iff bmc & horizon==0]:
                               Trans_A(s,s') and Act_A,sigma(t)(s,s') <-> T_B,t(s,s')
  Bad (`bmc` / `induction`):   OR forbid_A(s)                       <-> Bad_B(s)
  Eventually(i) (`ltl*`):      ev_A,i(s)                            <-> ev_B,i(s)
  AlwaysEventually(i) (`ltl*`): trigger / goal equivalence at s
  Justice(i) (`ltl*`):         fair_A,i(s, s', act)                 <-> justice_B,i(s, s', act)
  Compassion(i) (`ltl*`):      strong_fair_A,i enabled / taken equivalence at (s, s', act)
plus structural correspondence (`check_correspondence`): matching mode and steps == horizon,
identical finite-domain state variables, and a bijection sigma between Side B transitions and
`.xry` actions (plus matching liveness/fairness counts in LTL modes). See docs/domain-dsl.en.md
§3.1 for why 1-step equivalence preserves verdicts across `bmc`, `induction`, `ltl`, and
`ltl_complete`.

Side B data format (all plain JSON data):
  {"mode": "bmc" | "induction" | "ltl" | "ltl_complete", "horizon": N,
   "vars": [{"name": X, "kind": "bool" | "enum" | "int", "values": [...] (enum/int),
             "label": str (optional), "value_labels": [str, ...] (optional, enum)}, ...],
   "init": E, "assume": E, "bad": E (required for bmc/induction),
   "transitions": [{"name": A, "label": str (optional), "rel": E}, ...],
   "eventuallies": [E, ...], "always_eventuallies": [[E, E], ...],     (ltl/ltl_complete)
   "justices": [E, ...], "compassions": [[E, E], ...]}                  (ltl/ltl_complete)
  ref ::= ["cur", var] | ["next", var]
  E ::= true | false | ["cur", var, value] | ["next", var, value] | ["action", name]
      | ["==" | "!=", ref1, ref2] | ["havoc", v1, ...]
      | ["not", E] | ["and", E, ...] | ["or", E, ...]
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import bmc_compiler as bc
import runner
from runner import XiryuError

TV_PASS = "PASS"
TV_FAIL = "FAIL"
TV_NOT_APPLICABLE = "NOT_APPLICABLE"
TV_ERROR = "ERROR"

MAX_EXPR_NODES = 2_000_000
MAX_EXPR_DEPTH = 100
MAX_VARS = 10_000
MAX_TRANSITIONS = 10_000
MAX_NAME_LEN = 200


class SemanticsError(ValueError):
    """The Side B semantics data is malformed."""


# ------------------------------------------------------------------ Side B data model
@dataclass(frozen=True)
class BVar:
    name: str
    kind: str  # "bool" | "enum" | "int"
    values: tuple  # bool: (True, False); enum: str members; int: ints
    label: str
    value_labels: dict


@dataclass(frozen=True)
class BTransition:
    name: str
    label: str
    rel: tuple


@dataclass(frozen=True)
class BSemantics:
    horizon: int
    vars: tuple
    var_by_name: dict
    init: tuple
    assume: tuple
    transitions: tuple
    bad: tuple
    mode: str = "bmc"
    eventuallies: tuple = ()
    always_eventuallies: tuple = ()
    justices: tuple = ()
    compassions: tuple = ()


_TRUE = ("const", True)
_FALSE = ("const", False)


def _is_name(x: Any) -> bool:
    return (
        isinstance(x, str)
        and 0 < len(x) <= MAX_NAME_LEN
        and (x[0].isascii() and (x[0].isalpha() or x[0] == "_"))
        and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in x)
    )


def printable(x: str) -> str:
    """`x` with every non-printable character (control characters, newlines, bidi/format
    characters, line/paragraph separators, ...) replaced by a visible escape, so that text from
    untrusted domain code cannot forge or hide lines in the CLI output."""
    if x.isprintable():
        return x
    return "".join(ch if ch.isprintable() else f"\\u{{{ord(ch):x}}}" for ch in x)


def _plain_label(x: Any, default: str) -> str:
    if x is None:
        return default
    if not isinstance(x, str) or len(x) > MAX_NAME_LEN:
        raise SemanticsError(f"label {x!r} must be a string of at most {MAX_NAME_LEN} characters")
    return printable(x)


def _is_enum_value(x: Any) -> bool:
    return (
        isinstance(x, str)
        and 0 < len(x) <= MAX_NAME_LEN
        and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in x)
    )


class _ExprReader:
    """Validate one Side B expression tree into tuples; enforce size and depth limits.

    Supported Side B expression grammar:
      ref ::= ["cur" | "next", var]
      E   ::= true | false | ["cur" | "next", var, value] | ["action", name]
            | ["==" | "!=", ref1, ref2] | ["havoc", v1, ...]
            | ["not", E] | ["and", E, ...] | ["or", E, ...]
    """

    def __init__(self, var_by_name: dict):
        self.var_by_name = var_by_name
        self.nodes = 0

    def read(
        self,
        e: Any,
        allow_next: bool,
        where: str,
        depth: int = 0,
        allow_action: bool = False,
        action_names: set[str] | frozenset[str] | None = None,
    ) -> tuple:
        self.nodes += 1
        if self.nodes > MAX_EXPR_NODES:
            raise SemanticsError(f"semantics too large (> {MAX_EXPR_NODES} expression nodes)")
        if depth > MAX_EXPR_DEPTH:
            raise SemanticsError(f"{where}: expression nested deeper than {MAX_EXPR_DEPTH}")
        if isinstance(e, bool):
            return _TRUE if e else _FALSE
        if not isinstance(e, list) or not e or not isinstance(e[0], str):
            raise SemanticsError(f"{where}: malformed expression {str(e)[:80]!r}")
        op = e[0]
        if op == "action":
            if not allow_action:
                raise SemanticsError(f"{where}: `action` is not allowed here")
            if len(e) != 2 or not isinstance(e[1], str):
                raise SemanticsError(f"{where}: ['action', name] needs exactly 1 string argument")
            if action_names is not None and e[1] not in action_names:
                raise SemanticsError(f"{where}: unknown action {e[1][:80]!r}")
            return ("action", e[1])
        if op in ("cur", "next"):
            if op == "next" and not allow_next:
                raise SemanticsError(f"{where}: `next` is not allowed here")
            if len(e) != 3:
                raise SemanticsError(f"{where}: [{op!r}, var, value] needs exactly 2 arguments")
            var = self.var_by_name.get(e[1]) if isinstance(e[1], str) else None
            if var is None:
                raise SemanticsError(f"{where}: unknown variable {str(e[1])[:80]!r}")
            val = e[2]
            if var.kind == "bool":
                ok = isinstance(val, bool)
            elif var.kind == "int":
                ok = isinstance(val, int) and not isinstance(val, bool) and val in var.values
            else:
                ok = isinstance(val, str) and val in var.values
            if not ok:
                raise SemanticsError(f"{where}: {str(val)[:80]!r} is not a value of {var.kind} {var.name!r}")
            return (op, var.name, val)
        if op == "not":
            if len(e) != 2:
                raise SemanticsError(f"{where}: ['not', e] needs exactly 1 argument")
            return ("not", self.read(e[1], allow_next, where, depth + 1, allow_action, action_names))
        if op in ("and", "or"):
            return (
                op,
                tuple(self.read(x, allow_next, where, depth + 1, allow_action, action_names) for x in e[1:]),
            )
        if op == "havoc":
            if not allow_next or allow_action:
                raise SemanticsError(f"{where}: `havoc` is only allowed in transition relations")
            if len(e) < 2:
                raise SemanticsError(f"{where}: ['havoc', var, ...] needs at least 1 variable")
            for vname in e[1:]:
                if not isinstance(vname, str) or vname not in self.var_by_name:
                    raise SemanticsError(f"{where}: unknown variable {str(vname)[:80]!r} in `havoc`")
            return _TRUE
        if op in ("==", "!="):
            if len(e) != 3:
                raise SemanticsError(f"{where}: [{op!r}, lhs, rhs] needs exactly 2 variable refs")
            refs = []
            for side in (e[1], e[2]):
                if (
                    not isinstance(side, list)
                    or len(side) != 2
                    or side[0] not in ("cur", "next")
                    or not isinstance(side[1], str)
                ):
                    raise SemanticsError(f"{where}: {op!r} expects ['cur'|'next', var] operands")
                if side[0] == "next" and not allow_next:
                    raise SemanticsError(f"{where}: `next` is not allowed here")
                vobj = self.var_by_name.get(side[1])
                if vobj is None:
                    raise SemanticsError(f"{where}: unknown variable {side[1][:80]!r}")
                refs.append((side[0], vobj))
            (l_layer, l_var), (r_layer, r_var) = refs
            if l_var.kind != r_var.kind or l_var.values != r_var.values:
                raise SemanticsError(
                    f"{where}: incompatible variables {l_var.name!r} and {r_var.name!r} in {op!r}"
                )
            self.nodes += 3 * len(l_var.values)
            if self.nodes > MAX_EXPR_NODES:
                raise SemanticsError(f"semantics too large (> {MAX_EXPR_NODES} expression nodes)")
            eq_node = (
                "or",
                tuple(
                    ("and", ((l_layer, l_var.name, val), (r_layer, r_var.name, val)))
                    for val in l_var.values
                ),
            )
            return eq_node if op == "==" else ("not", eq_node)
        raise SemanticsError(f"{where}: unknown operator {op[:40]!r}")


def parse_semantics(obj: Any, *, allowed_modes: tuple[str, ...] = bc.MODES) -> BSemantics:
    """Validate plain Side B data (as decoded from JSON) into a BSemantics. Raises SemanticsError."""
    if not isinstance(obj, dict):
        raise SemanticsError("semantics must be a JSON object")
    allowed = {
        "mode",
        "horizon",
        "vars",
        "init",
        "assume",
        "transitions",
        "bad",
        "eventuallies",
        "always_eventuallies",
        "justices",
        "compassions",
    }
    extra = sorted(set(obj) - allowed)
    if extra:
        raise SemanticsError(f"unknown semantics key(s): {', '.join(map(str, extra))[:200]}")
    mode = obj.get("mode")
    if mode not in allowed_modes:
        raise SemanticsError(f"semantics `mode` must be one of {', '.join(allowed_modes)}")
    horizon = obj.get("horizon")
    if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon < 0:
        raise SemanticsError("semantics `horizon` must be a non-negative integer")
    if mode in ("ltl", "ltl_complete") and horizon < 1:
        raise SemanticsError(f"semantics `horizon` must be >= 1 for mode {mode!r}")
    raw_vars = obj.get("vars")
    if not isinstance(raw_vars, list) or not raw_vars or len(raw_vars) > MAX_VARS:
        raise SemanticsError(f"semantics `vars` must be a non-empty list of at most {MAX_VARS} variables")
    var_list: list[BVar] = []
    var_by_name: dict[str, BVar] = {}
    for rv in raw_vars:
        if not isinstance(rv, dict) or not set(rv) <= {"name", "kind", "values", "label", "value_labels"}:
            raise SemanticsError(f"malformed variable {str(rv)[:80]!r}")
        name, kind = rv.get("name"), rv.get("kind")
        if not _is_name(name):
            raise SemanticsError(f"invalid variable name {str(name)[:80]!r}")
        if name in var_by_name:
            raise SemanticsError(f"duplicate variable {name!r}")
        label = _plain_label(rv.get("label"), name)
        value_labels: dict = {}
        if kind == "bool":
            if "values" in rv or "value_labels" in rv:
                raise SemanticsError(f"bool variable {name!r} takes no values")
            values: tuple = (True, False)
        elif kind == "enum":
            vals = rv.get("values")
            if (
                not isinstance(vals, list)
                or not vals
                or not all(_is_enum_value(v) for v in vals)
                or len(set(vals)) != len(vals)
            ):
                raise SemanticsError(f"enum variable {name!r} needs a non-empty list of distinct value names")
            values = tuple(vals)
            vl = rv.get("value_labels")
            if vl is not None:
                if not isinstance(vl, list) or len(vl) != len(vals):
                    raise SemanticsError(f"`value_labels` of {name!r} must list one label per value")
                value_labels = {v: _plain_label(l, v) for v, l in zip(vals, vl)}
        elif kind == "int":
            vals = rv.get("values")
            if (
                not isinstance(vals, list)
                or not vals
                or not all(isinstance(v, int) and not isinstance(v, bool) for v in vals)
                or len(set(vals)) != len(vals)
            ):
                raise SemanticsError(f"int variable {name!r} needs a non-empty list of distinct integers")
            if "value_labels" in rv:
                raise SemanticsError(f"int variable {name!r} takes no value_labels")
            values = tuple(vals)
        else:
            raise SemanticsError(f"variable {name!r} has unknown kind {str(kind)[:40]!r}")
        v = BVar(name, kind, values, label, value_labels)
        var_list.append(v)
        var_by_name[name] = v

    reader = _ExprReader(var_by_name)
    required_keys = ("init", "assume", "bad", "transitions") if mode in ("bmc", "induction") else ("init", "assume", "transitions")
    for key in required_keys:
        if key not in obj:
            raise SemanticsError(f"semantics needs `{key}`")
    init = reader.read(obj["init"], False, "init")
    assume = reader.read(obj["assume"], False, "assume")
    bad_raw = obj.get("bad", False)
    bad = reader.read(bad_raw, False, "bad")
    if mode in ("ltl", "ltl_complete") and bad != _FALSE:
        raise SemanticsError(f"semantics `bad` must be false (or omitted) for mode {mode!r}")

    raw_trs = obj["transitions"]
    if not isinstance(raw_trs, list) or len(raw_trs) > MAX_TRANSITIONS:
        raise SemanticsError(f"semantics `transitions` must be a list of at most {MAX_TRANSITIONS}")
    trs: list[BTransition] = []
    seen: set[str] = set()
    for rt in raw_trs:
        if not isinstance(rt, dict) or not set(rt) <= {"name", "label", "rel"} or "rel" not in rt:
            raise SemanticsError(f"malformed transition {str(rt)[:80]!r}")
        tname = rt.get("name")
        if not _is_name(tname) or tname in seen:
            raise SemanticsError(f"invalid or duplicate transition name {str(tname)[:80]!r}")
        seen.add(tname)
        trs.append(
            BTransition(tname, _plain_label(rt.get("label"), tname), reader.read(rt["rel"], True, f"transition {tname}"))
        )

    def _read_list_key(k: str) -> list:
        v = obj.get(k, [])
        if not isinstance(v, list):
            raise SemanticsError(f"semantics `{k}` must be a list")
        return v

    ev_raw = _read_list_key("eventuallies")
    ae_raw = _read_list_key("always_eventuallies")
    just_raw = _read_list_key("justices")
    comp_raw = _read_list_key("compassions")

    if mode in ("bmc", "induction"):
        for k, lst in (("eventuallies", ev_raw), ("always_eventuallies", ae_raw), ("justices", just_raw), ("compassions", comp_raw)):
            if lst:
                raise SemanticsError(f"semantics `{k}` is not allowed for mode {mode!r}")
        return BSemantics(horizon, tuple(var_list), var_by_name, init, assume, tuple(trs), bad, mode=mode)

    eventuallies = tuple(reader.read(e, False, f"eventuallies[{i}]") for i, e in enumerate(ev_raw))
    always_ev_list: list[tuple[tuple, tuple]] = []
    for i, item in enumerate(ae_raw):
        if not isinstance(item, list) or len(item) != 2:
            raise SemanticsError(f"always_eventuallies[{i}] must be [trigger, goal]")
        always_ev_list.append(
            (reader.read(item[0], False, f"always_eventuallies[{i}].trigger"),
             reader.read(item[1], False, f"always_eventuallies[{i}].goal"))
        )
    if not eventuallies and not always_ev_list:
        raise SemanticsError(f"semantics mode {mode!r} needs at least one `eventuallies` or `always_eventuallies`")
    justices = tuple(
        reader.read(e, True, f"justices[{i}]", allow_action=True, action_names=seen)
        for i, e in enumerate(just_raw)
    )
    comp_list: list[tuple[tuple, tuple]] = []
    for i, item in enumerate(comp_raw):
        if not isinstance(item, list) or len(item) != 2:
            raise SemanticsError(f"compassions[{i}] must be [enabled, taken]")
        comp_list.append(
            (reader.read(item[0], True, f"compassions[{i}].enabled", allow_action=True, action_names=seen),
             reader.read(item[1], True, f"compassions[{i}].taken", allow_action=True, action_names=seen))
        )
    return BSemantics(
        horizon,
        tuple(var_list),
        var_by_name,
        init,
        assume,
        tuple(trs),
        bad,
        mode=mode,
        eventuallies=eventuallies,
        always_eventuallies=tuple(always_ev_list),
        justices=justices,
        compassions=tuple(comp_list),
    )


# ------------------------------------------------------------- Side B CNF encoder
class _BEncoder:
    """Independent Tseitin encoder for Side B expressions (shares no code with bmc_compiler).

    `leaf(op, var, value)` returns the DIMACS literal of the shared state atom. `lit(e)` returns
    a literal equivalent to `e` (full equivalence, both directions)."""

    def __init__(self, next_id: int, leaf, clauses: list[list[int]], action_leaf=None):
        self.next_id = next_id
        self.leaf = leaf
        self.clauses = clauses
        self.action_leaf = action_leaf
        self._true: int | None = None

    def _fresh(self) -> int:
        v = self.next_id
        self.next_id += 1
        return v

    def _const(self, value: bool) -> int:
        if self._true is None:
            self._true = self._fresh()
            self.clauses.append([self._true])
        return self._true if value else -self._true

    def lit(self, e: tuple) -> int:
        op = e[0]
        if op == "const":
            return self._const(e[1])
        if op in ("cur", "next"):
            return self.leaf(op, e[1], e[2])
        if op == "action":
            if self.action_leaf is None:
                raise SemanticsError(f"unexpected `action` reference {e[1]!r}")
            return self.action_leaf(e[1])
        if op == "not":
            return -self.lit(e[1])
        items = [self.lit(x) for x in e[1]]
        if op == "and":
            if not items:
                return self._const(True)
            if len(items) == 1:
                return items[0]
            z = self._fresh()
            for a in items:
                self.clauses.append([-z, a])
            self.clauses.append([z] + [-a for a in items])
            return z
        if op == "or":
            if not items:
                return self._const(False)
            if len(items) == 1:
                return items[0]
            z = self._fresh()
            for a in items:
                self.clauses.append([z, -a])
            self.clauses.append([-z] + items)
            return z
        raise SemanticsError(f"unknown operator {op!r}")


# ------------------------------------------------------------- Concrete evaluators
def eval_b(e: tuple, s: dict, s2: dict | None, action: str | None = None) -> bool:
    op = e[0]
    if op == "const":
        return e[1]
    if op == "cur":
        return s[e[1]] == e[2]
    if op == "next":
        if s2 is None:
            raise ValueError("`next` evaluated without a next state")
        return s2[e[1]] == e[2]
    if op == "action":
        return action == e[1]
    if op == "not":
        return not eval_b(e[1], s, s2, action=action)
    if op == "and":
        return all(eval_b(x, s, s2, action=action) for x in e[1])
    if op == "or":
        return any(eval_b(x, s, s2, action=action) for x in e[1])
    raise ValueError(f"unknown operator {op!r}")


def _eval_a(node, s: dict, s2: dict | None, action: str | None = None) -> bool:
    """Concrete value of a bmc_compiler Bool AST (used only to re-check SAT witnesses)."""
    if isinstance(node, bc.BoolConst):
        return node.value
    if isinstance(node, bc.LitNode):
        st = s2 if node.is_next else s
        if st is None:
            raise ValueError("next-state literal evaluated without a next state")
        name, val = node.atom
        v = bool(st[name]) if val is None else (st[name] == val)
        return v if node.positive else not v
    if isinstance(node, bc.ActionTaken):
        return (action == node.name) if node.positive else (action != node.name)
    if isinstance(node, bc.NotNode):
        return not _eval_a(node.sub, s, s2, action=action)
    if isinstance(node, bc.AndNode):
        return all(_eval_a(x, s, s2, action=action) for x in node.items)
    if isinstance(node, bc.OrNode):
        return any(_eval_a(x, s, s2, action=action) for x in node.items)
    if isinstance(node, bc.ImpNode):
        return (not _eval_a(node.lhs, s, s2, action=action)) or _eval_a(node.rhs, s, s2, action=action)
    if isinstance(node, bc.IffNode):
        return (_eval_a(node.lhs, s, s2, action=action) == _eval_a(node.rhs, s, s2, action=action)) != node.negated
    raise ValueError(f"unexpected AST node {type(node).__name__}")


def _has_action_taken(node) -> bool:
    return any(isinstance(n, bc.ActionTaken) for n in bc._walk_ast(node))


# ----------------------------------------------------------------- Results
@dataclass
class Obligation:
    name: str
    status: str  # "UNSAT" (kernel-certified) | "SAT" | "REJECTED"
    num_vars: int
    num_clauses: int
    seconds: float


@dataclass
class TVResult:
    status: str  # TV_PASS | TV_FAIL | TV_NOT_APPLICABLE | TV_ERROR
    reason: str = ""
    obligations: list = field(default_factory=list)
    seconds: float = 0.0
    semantics: BSemantics | None = None

    def summary(self) -> str:
        n = len(self.obligations)
        return f"{n} obligation{'s' if n != 1 else ''} kernel-checked in {self.seconds:.2f}s"


# ------------------------------------------------------------ Correspondence
def check_correspondence(sem: BSemantics, spec: bc.Spec) -> TVResult | None:
    """Structural correspondence between Side B and the parsed `.xry`. None if it holds."""
    if spec.mode != sem.mode:
        return TVResult(TV_FAIL, f"the .xry uses `mode {spec.mode}` but the domain semantics uses `mode {sem.mode}`")
    if spec.steps != sem.horizon:
        return TVResult(
            TV_FAIL, f"the .xry has `steps {spec.steps}` but the domain horizon is {sem.horizon}"
        )
    decls = {d.name: d for d in spec.decls}
    missing = sorted(set(sem.var_by_name) - set(decls))
    extra = sorted(set(decls) - set(sem.var_by_name))
    if missing:
        return TVResult(
            TV_FAIL,
            "the .xry does not declare the domain state variable(s) " + ", ".join(missing[:5])
            + (" ..." if len(missing) > 5 else ""),
        )
    if extra:
        return TVResult(
            TV_NOT_APPLICABLE,
            "TV not applicable: auxiliary state (the .xry declares state variable(s) with no domain "
            "counterpart: " + ", ".join(extra[:5]) + (" ..." if len(extra) > 5 else "") + ")",
        )
    for v in sem.vars:
        d = decls[v.name]
        if v.kind != d.kind:
            return TVResult(TV_FAIL, f"state variable {v.name!r} is {d.kind} in the .xry but {v.kind} in the domain semantics")
        if v.kind != "bool" and set(v.values) != set(d.values):
            return TVResult(
                TV_FAIL,
                f"state variable {v.name!r} has domain {sorted(map(str, d.values))[:12]} in the .xry but "
                f"{sorted(map(str, v.values))[:12]} in the domain semantics",
            )
    ae_asts = [x for pair in spec.always_eventuallies for x in pair]
    for group in (spec.inits, spec.rules, spec.transitions, spec.forbids, spec.eventuallies, ae_asts):
        if any(_has_action_taken(x) for x in group):
            return TVResult(TV_NOT_APPLICABLE, "TV not applicable: the .xry refers to actions outside `action` / fairness lines")
    if any(_has_action_taken(a.guard) or _has_action_taken(a.effect) for a in spec.actions):
        return TVResult(TV_NOT_APPLICABLE, "TV not applicable: an `action` refers to other actions")
    act_names = {a.name for a in spec.actions}
    tr_names = {t.name for t in sem.transitions}
    if spec.actions or sem.transitions:
        if act_names != tr_names:
            only_a = sorted(act_names - tr_names)
            only_b = sorted(tr_names - act_names)
            return TVResult(
                TV_FAIL,
                "no bijection between domain transitions and .xry actions"
                + (f"; .xry-only actions: {', '.join(only_a[:5])}" if only_a else "")
                + (f"; domain transitions without an action: {', '.join(only_b[:5])}" if only_b else ""),
            )
    if sem.mode in ("ltl", "ltl_complete"):
        for label, a_len, b_len in (
            ("eventually", len(spec.eventuallies), len(sem.eventuallies)),
            ("always_eventually", len(spec.always_eventuallies), len(sem.always_eventuallies)),
            ("fair (justice)", len(spec.justices), len(sem.justices)),
            ("strong_fair (compassion)", len(spec.compassions), len(sem.compassions)),
        ):
            if a_len != b_len:
                return TVResult(
                    TV_FAIL,
                    f".xry has {a_len} `{label}` directive(s) but domain semantics has {b_len}",
                )
    return None


# ------------------------------------------------------------------- Witness text
def _fmt_value(v: BVar, val) -> str:
    if v.kind == "bool":
        return "true" if val else "false"
    if v.kind == "enum":
        return v.value_labels.get(val, val)
    return str(val)


def format_state(sem: BSemantics, s: dict, base: dict | None = None) -> str:
    parts = []
    for v in sem.vars:
        if base is not None and base.get(v.name) == s.get(v.name):
            continue
        parts.append(f"{v.label}={_fmt_value(v, s[v.name])}")
    if base is not None:
        return "s except {" + ", ".join(parts) + "}" if parts else "s (unchanged)"
    return "{" + ", ".join(parts) + "}"


def domain_state(sem: BSemantics, s: dict) -> dict:
    """Plain-data domain view of a decoded state: non-bool variables by label, true bools listed."""
    out: dict[str, Any] = {}
    trues = []
    for v in sem.vars:
        if v.kind == "bool":
            if s[v.name]:
                trues.append(v.label)
        else:
            out[v.label] = _fmt_value(v, s[v.name]) if v.kind == "enum" else s[v.name]
    out["true"] = trues
    return out


# ------------------------------------------------------------------- Obligations
def _solve_obligation_ex(
    name: str, spec: bc.Spec, layers: int, a_ast, b_expr: tuple, *, include_actions: bool = False
) -> tuple[Obligation, list[dict] | None, str | None]:
    syn_name: str | None = None
    ext_decls = spec.decls
    ext_atoms = spec.atoms
    if include_actions and spec.actions:
        existing = {d.name for d in spec.decls}
        syn_name = "__tv_action"
        idx = 0
        while syn_name in existing:
            syn_name = f"__tv_action_{idx}"
            idx += 1
        act_decl = bc.Decl(syn_name, "enum", tuple(a.name for a in spec.actions))
        ext_decls = spec.decls + (act_decl,)
        ext_atoms = spec.atoms + tuple((syn_name, a.name) for a in spec.actions)

    width = len(ext_atoms)
    slot = {a: i for i, a in enumerate(ext_atoms)}
    clauses: list[list[int]] = []
    # Premises: exactly one value per enum/int variable in every layer (domain constraints).
    for t in range(layers):
        for d in ext_decls:
            if d.kind == "bool":
                continue
            ids = [t * width + slot[(d.name, v)] + 1 for v in d.values]
            clauses.append(list(ids))
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    clauses.append([-ids[i], -ids[j]])

    def lit_id(t: int, lit) -> int:
        vid = (t + 1 if lit.is_next else t) * width + slot[lit.atom] + 1
        return vid if lit.positive else -vid

    def act_id(t: int, node) -> int:
        if syn_name is None:
            raise XiryuError("translation validation: unexpected action reference")
        vid = t * width + slot[(syn_name, node.name)] + 1
        return vid if node.positive else -vid

    emitter = bc._CNFEmitter(layers * width + 1, lit_id, act_id, clauses)
    z_a = emitter._tseitin_bool(a_ast, 0)

    decl_kind = {d.name: d.kind for d in spec.decls}

    def leaf(op: str, var: str, val) -> int:
        t = 1 if op == "next" else 0
        if t >= layers:
            raise XiryuError("translation validation: next-state reference in a 1-state obligation")
        if decl_kind[var] == "bool":
            vid = t * width + slot[(var, None)] + 1
            return vid if val else -vid
        return t * width + slot[(var, val)] + 1

    def action_leaf(aname: str) -> int:
        if syn_name is None:
            raise XiryuError("translation validation: unexpected action reference")
        return slot[(syn_name, aname)] + 1

    enc = _BEncoder(emitter.next_id, leaf, clauses, action_leaf=action_leaf if syn_name is not None else None)
    z_b = enc.lit(b_expr)
    clauses.append([z_a, z_b])
    clauses.append([-z_a, -z_b])
    compiled = bc.CompiledCNF(
        steps=layers - 1,
        decls=ext_decls,
        atoms=ext_atoms,
        num_vars=enc.next_id - 1,
        clauses=clauses,
    )
    t0 = time.monotonic()
    status, trace, _loop, _detail = runner._solve_and_certify(compiled)
    chosen_action: str | None = None
    if trace is not None and syn_name is not None:
        chosen_action = trace[0].pop(syn_name)
        for st in trace[1:]:
            st.pop(syn_name, None)
    ob = Obligation(name, status, compiled.num_vars, len(clauses), time.monotonic() - t0)
    return ob, trace, chosen_action


def _solve_obligation(
    name: str, spec: bc.Spec, layers: int, a_ast, b_expr: tuple
) -> tuple[Obligation, list[dict] | None]:
    ob, trace, _action = _solve_obligation_ex(name, spec, layers, a_ast, b_expr)
    return ob, trace


def validate_translation(sem: BSemantics, spec: bc.Spec) -> TVResult:
    """Run the structural check and every 1-step obligation; stop at the first failure."""
    t_start = time.monotonic()
    bad_corr = check_correspondence(sem, spec)
    if bad_corr is not None:
        bad_corr.seconds = time.monotonic() - t_start
        bad_corr.semantics = sem
        return bad_corr

    trans_top = list(spec.transitions)
    acts = {a.name: a for a in spec.actions}
    # (name, a_desc, layers, a_ast, b_expr, include_actions)
    jobs: list[tuple[str, str, int, Any, tuple, bool]] = [
        ("Init", "init", 1, bc._make_and(tuple(spec.inits)), sem.init, False),
        ("Assume", "rule", 1, bc._make_and(tuple(spec.rules)), sem.assume, False),
    ]
    if sem.mode == "bmc" and sem.horizon == 0:
        # No step is ever taken (BMC phase 0 only): the step relation cannot affect the verdict,
        # so no Trans obligation is needed (the correspondence above is still required).
        pass
    elif spec.actions:
        for t in sem.transitions:
            a = acts[t.name]
            jobs.append(
                (f"Trans({t.label})", f"action {a.name}", 2, bc._make_and(tuple(trans_top + [a.guard, a.effect])), t.rel, False)
            )
    else:
        # No actions: the .xry step relation is the conjunction of its `trans` lines, and the
        # domain has no transition (correspondence), i.e. its step relation is false.
        jobs.append(("Trans(no transitions)", "trans", 2, bc._make_and(tuple(trans_top)), _FALSE, False))

    if sem.mode in ("bmc", "induction"):
        jobs.append(("Bad", "forbid", 1, bc._make_or(tuple(spec.forbids)), sem.bad, False))
    else:
        has_acts = bool(spec.actions)
        for i, (a_ev, b_ev) in enumerate(zip(spec.eventuallies, sem.eventuallies)):
            jobs.append((f"Eventually({i})", f"eventually #{i}", 1, a_ev, b_ev, False))
        for i, ((a_tr, a_gl), (b_tr, b_gl)) in enumerate(zip(spec.always_eventuallies, sem.always_eventuallies)):
            jobs.append((f"AlwaysEventually({i}).trigger", f"always_eventually #{i} trigger", 1, a_tr, b_tr, False))
            jobs.append((f"AlwaysEventually({i}).goal", f"always_eventually #{i} goal", 1, a_gl, b_gl, False))
        for i, (a_j, b_j) in enumerate(zip(spec.justices, sem.justices)):
            jobs.append((f"Justice({i})", f"fair #{i}", 2, a_j, b_j, has_acts))
        for i, ((a_en, a_tk), (b_en, b_tk)) in enumerate(zip(spec.compassions, sem.compassions)):
            jobs.append((f"Compassion({i}).enabled", f"strong_fair #{i} enabled", 2, a_en, b_en, has_acts))
            jobs.append((f"Compassion({i}).taken", f"strong_fair #{i} taken", 2, a_tk, b_tk, has_acts))

    if _solve_obligation_ex is _REAL_SOLVE_OBLIGATION_EX and runner._forge_hooks_unpatched():
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            cadical_path = runner.find_cadical()
            kernel_path = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
            rust_tv = rust_bridge.validate_translation_rust(
                sem, spec, jobs, cadical_path, kernel_path, t_start, forge_bin_path=forge_bin
            )
            if rust_tv is not None:
                return rust_tv

    obligations: list[Obligation] = []
    for name, a_desc, layers, a_ast, b_expr, include_actions in jobs:
        ob, trace, chosen_action = _solve_obligation_ex(
            name, spec, layers, a_ast, b_expr, include_actions=include_actions
        )
        obligations.append(ob)
        if ob.status == "UNSAT":
            continue
        elapsed = time.monotonic() - t_start
        if ob.status == "REJECTED":
            return TVResult(TV_ERROR, f"xiryu-kernel rejected the DRAT certificate of obligation {name}",
                            obligations, elapsed, sem)
        # SAT: re-evaluate the witness concretely on both sides (guards against encoder bugs).
        s = trace[0]
        s2 = trace[1] if layers == 2 else None
        val_a = _eval_a(a_ast, s, s2, action=chosen_action)
        val_b = eval_b(b_expr, s, s2, action=chosen_action)
        if val_a == val_b:
            return TVResult(
                TV_ERROR,
                f"internal inconsistency: obligation {name} has a SAT model on which both sides "
                f"evaluate to {val_a} (encoder disagreement); refusing to decide",
                obligations, elapsed, sem,
            )
        where = f"s = {format_state(sem, s)}"
        if s2 is not None:
            where += f", s' = {format_state(sem, s2, base=s)}"
        if chosen_action is not None:
            where += f", action = {chosen_action}"
        side_a = f"the translator's .xry ({a_desc}) {'holds' if val_a else 'does not hold'}"
        side_b = f"the independent semantics {'holds' if val_b else 'does not hold'}"
        return TVResult(
            TV_FAIL,
            f"obligation {name} is satisfiable (sides differ; the model was re-evaluated on both "
            f"sides): for {where}: {side_a}, {side_b}",
            obligations, elapsed, sem,
        )
    return TVResult(TV_PASS, "", obligations, time.monotonic() - t_start, sem)


# ---------------------------------------------------------------- Trace replay
def replay_trace(sem: BSemantics, trace: list[dict]) -> list[dict]:
    """Check a decoded `.xry` counterexample against Side B step by step and return it in domain
    terms: Init_B(s0), Assume_B(s_i) for all i, some T_B,t(s_i, s_i+1) per step, Bad_B(s_k).
    Raises ValueError if any of these fails."""
    if not trace:
        raise ValueError("empty trace")
    for st in trace:
        if set(st) != set(sem.var_by_name):
            raise ValueError("trace states do not match the domain state variables")
    if not eval_b(sem.init, trace[0], None):
        raise ValueError("step 0 is not an initial state of the independent semantics")
    out: list[dict] = []
    for i, st in enumerate(trace):
        if not eval_b(sem.assume, st, None):
            raise ValueError(f"step {i} violates the assumptions of the independent semantics")
        step: dict[str, Any] = {"step": i}
        if i > 0:
            fired = [t.label for t in sem.transitions if eval_b(t.rel, trace[i - 1], st)]
            if not fired:
                raise ValueError(f"step {i} is not a transition of the independent semantics")
            step["transition"] = " | ".join(fired)
        step.update(domain_state(sem, st))
        out.append(step)
    if not eval_b(sem.bad, trace[-1], None):
        raise ValueError("the last step is not a bad state of the independent semantics")
    return out


def _replay_assign_fair_actions(
    sem: BSemantics, trace: list[dict], loop_start: int, matches: list[list[BTransition]]
) -> list[BTransition] | None:
    """Find an assignment of one matching transition per trace step satisfying all loop fairness
    constraints; return the chosen transitions (0-indexed for steps 1..len(trace)-1) or None."""
    n_steps = len(trace) - 1
    chosen = [m[0] for m in matches]
    if not sem.justices and not sem.compassions:
        return chosen
    loop_range = range(loop_start, n_steps)
    n_j = len(sem.justices)
    n_c = len(sem.compassions)
    full_j = (1 << n_j) - 1

    # Precompute bitmasks for every candidate transition at each loop step.
    step_cands: list[list[tuple[BTransition, int, int, int]]] = []
    for k in loop_range:
        s0, s1 = trace[k], trace[k + 1]
        opts: list[tuple[BTransition, int, int, int]] = []
        seen_masks: set[tuple[int, int, int]] = set()
        for tr in matches[k]:
            jm = 0
            for ji, jexpr in enumerate(sem.justices):
                if eval_b(jexpr, s0, s1, action=tr.name):
                    jm |= 1 << ji
            em = 0
            tm = 0
            for ci, (en, tk) in enumerate(sem.compassions):
                if eval_b(en, s0, s1, action=tr.name):
                    em |= 1 << ci
                if eval_b(tk, s0, s1, action=tr.name):
                    tm |= 1 << ci
            key = (jm, em, tm)
            if key not in seen_masks:
                seen_masks.add(key)
                opts.append((tr, jm, em, tm))
        step_cands.append(opts)

    budget = [50_000]
    picked: list[BTransition] = [m[0] for m in matches[loop_start:]]

    def dfs(pos: int, j_mask: int, e_mask: int, t_mask: int) -> bool:
        budget[0] -= 1
        if budget[0] <= 0:
            return False
        if pos == len(step_cands):
            return j_mask == full_j and ((e_mask & ~t_mask) == 0)
        for tr, jm, em, tm in step_cands[pos]:
            picked[pos] = tr
            if dfs(pos + 1, j_mask | jm, e_mask | em, t_mask | tm):
                return True
        return False

    if dfs(0, 0, 0, 0):
        for offset, k in enumerate(loop_range):
            chosen[k] = picked[offset]
        return chosen
    return None


def replay_lasso(sem: BSemantics, trace: list[dict], loop_start: int | None) -> list[dict]:
    """Check a decoded LTL lasso trace against Side B (Init, Assume, Transitions, Fairness,
    and property violation) and return it in domain terms with `loop_start` marked."""
    if not trace:
        raise ValueError("empty trace")
    if loop_start is None or not (0 <= loop_start < len(trace) - 1):
        raise ValueError(f"invalid loop_start {loop_start!r} for trace of length {len(trace)}")
    for st in trace:
        if set(st) != set(sem.var_by_name):
            raise ValueError("trace states do not match the domain state variables")
    if trace[-1] != trace[loop_start]:
        raise ValueError(f"lasso end step {len(trace) - 1} does not equal loop_start step {loop_start}")
    if not eval_b(sem.init, trace[0], None):
        raise ValueError("step 0 is not an initial state of the independent semantics")
    for i, st in enumerate(trace):
        if not eval_b(sem.assume, st, None):
            raise ValueError(f"step {i} violates the assumptions of the independent semantics")
    matches: list[list[BTransition]] = []
    for i in range(1, len(trace)):
        fired = [t for t in sem.transitions if eval_b(t.rel, trace[i - 1], trace[i])]
        if not fired:
            raise ValueError(f"step {i} is not a transition of the independent semantics")
        matches.append(fired)
    fair_choice = _replay_assign_fair_actions(sem, trace, loop_start, matches)
    if fair_choice is None:
        raise ValueError("lasso loop does not satisfy the fairness constraints of the independent semantics")

    violated = False
    for goal in sem.eventuallies:
        if all(not eval_b(goal, st, None) for st in trace):
            violated = True
            break
    if not violated:
        n_steps = len(trace) - 1
        for trig, goal in sem.always_eventuallies:
            for t in range(n_steps):
                if eval_b(trig, trace[t], None):
                    tail_start = t if t < loop_start else loop_start
                    if all(not eval_b(goal, trace[k], None) for k in range(tail_start, len(trace))):
                        violated = True
                        break
            if violated:
                break
    if not violated:
        raise ValueError("lasso trace does not violate any liveness property of the independent semantics")

    out: list[dict] = []
    for i, st in enumerate(trace):
        step: dict[str, Any] = {"step": i}
        if i == loop_start:
            step["loop_start"] = True
        if i > 0:
            if len(matches[i - 1]) == 1:
                step["transition"] = matches[i - 1][0].label
            elif i - 1 >= loop_start and (sem.justices or sem.compassions):
                step["transition"] = fair_choice[i - 1].label
            else:
                step["transition"] = " | ".join(t.label for t in matches[i - 1])
        step.update(domain_state(sem, st))
        out.append(step)
    return out


def format_domain_trace(sem: BSemantics, trace: list[dict], loop_start: int | None = None) -> list[dict]:
    """Render an arbitrary Side A decoded trace (e.g. CTI or simple product path) in domain terms."""
    out: list[dict] = []
    for i, st in enumerate(trace):
        step: dict[str, Any] = {"step": i}
        if loop_start is not None and i == loop_start:
            step["loop_start"] = True
        if i > 0:
            fired = [t.label for t in sem.transitions if eval_b(t.rel, trace[i - 1], st)]
            if fired:
                step["transition"] = " | ".join(fired)
        step.update(domain_state(sem, st))
        out.append(step)
    return out


# ------------------------------------------------- Explicit-state interpreter of Side B
# A generic explicit-state reading of the Side B data, used by the acceptance gate to check
# `semantics()` against the reference's own `evaluate()` on every corpus program (verdict and
# shallowest violating depth). It shares no code with any domain's reference.py and does not use
# the CNF encoders above. Semantics (the bounded reading that TV equates with the `.xry`, see
# docs/domain-dsl.en.md section 3.1): a violation at depth d is a sequence s_0..s_d of domain
# states with Init(s_0), Assume(s_i) for every i <= d, for each step one transition t with
# T_t(s_i, s_i+1), and Bad(s_d); VACUOUS if no state satisfies Init and Assume; VERIFIED if no
# violation exists at any depth 0..horizon.
class ExploreBudget(Exception):
    """The explicit-state interpreter exceeded its state budget."""


def _subst(e: tuple, layer: str, s: dict) -> tuple:
    """Replace the `layer` atoms of `e` by their values in `s`, folding constants."""
    op = e[0]
    if op == "const":
        return e
    if op == layer:
        return _TRUE if s[e[1]] == e[2] else _FALSE
    if op in ("cur", "next"):
        return e
    if op == "not":
        x = _subst(e[1], layer, s)
        if x[0] == "const":
            return _FALSE if x[1] else _TRUE
        return ("not", x)
    is_and = op == "and"
    items: list[tuple] = []
    for sub in e[1]:
        y = _subst(sub, layer, s)
        if y[0] == "const":
            if y[1] != is_and:  # False in an and / True in an or decides
                return y
            continue
        if y[0] == op:
            items.extend(y[1])
        else:
            items.append(y)
    if not items:
        return _TRUE if is_and else _FALSE
    if len(items) == 1:
        return items[0]
    return (op, tuple(items))


def _eval3(e: tuple, layer: str, asg: dict):
    """Three-valued value of `e` (atoms of `layer` only) under the partial assignment `asg`."""
    op = e[0]
    if op == "const":
        return e[1]
    if op == layer:
        v = asg.get(e[1], _UNSET)
        return None if v is _UNSET else v == e[2]
    if op in ("cur", "next"):
        raise ValueError(f"unexpected {op} atom")
    if op == "not":
        x = _eval3(e[1], layer, asg)
        return None if x is None else not x
    unknown = False
    for sub in e[1]:
        y = _eval3(sub, layer, asg)
        if y is None:
            unknown = True
        elif y == (op == "or"):
            return y
    return None if unknown else (op == "and")


_UNSET = object()


def _atom_vars(e: tuple, layer: str, out: set) -> set:
    op = e[0]
    if op == layer:
        out.add(e[1])
    elif op == "not":
        _atom_vars(e[1], layer, out)
    elif op in ("and", "or"):
        for sub in e[1]:
            _atom_vars(sub, layer, out)
    return out


def _models(
    sem: BSemantics, e: tuple, layer: str, cap: int, deadline: float | None = None
) -> list[dict]:
    """All assignments of the domain variables (layer `layer`) satisfying `e` (no other atoms)."""
    _check_deadline(deadline)
    if e[0] == "const" and not e[1]:
        return []
    dom = {v.name: list(v.values) for v in sem.vars}
    conj = e[1] if e[0] == "and" else (() if e[0] == "const" else (e,))
    rest: list[tuple] = []
    for c in conj:
        if c[0] == layer:
            dom[c[1]] = [c[2]] if c[2] in dom[c[1]] else []
        elif c[0] == "not" and c[1][0] == layer:
            dom[c[1][1]] = [x for x in dom[c[1][1]] if x != c[1][2]]
        else:
            rest.append(c)
    if any(not d for d in dom.values()):
        return []
    # Group the remaining conjuncts into components over shared variables.
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    cvars = []
    for c in rest:
        vs = sorted(_atom_vars(c, layer, set()))
        cvars.append(vs)
        for a in vs[1:]:
            ra, rb = find(vs[0]), find(a)
            if ra != rb:
                parent[rb] = ra
    groups: dict[str, list[int]] = {}
    for i, vs in enumerate(cvars):
        if not vs:
            if not _eval3(rest[i], layer, {}):
                return []
            continue
        groups.setdefault(find(vs[0]), []).append(i)
    constrained: set[str] = set()
    parts: list[list[dict]] = []
    search_ticks = [0]
    for idxs in groups.values():
        gvars = sorted({v for i in idxs for v in cvars[i]})
        constrained.update(gvars)
        gcon = [rest[i] for i in idxs]
        sols: list[dict] = []
        asg: dict = {}

        def search(k: int) -> None:
            search_ticks[0] += 1
            if (search_ticks[0] & 255) == 0:
                _check_deadline(deadline)
            if k == len(gvars):
                sols.append(dict(asg))
                if len(sols) > cap:
                    raise ExploreBudget(f"more than {cap} assignments")
                return
            name = gvars[k]
            for val in dom[name]:
                asg[name] = val
                if all(_eval3(c, layer, asg) is not False for c in gcon):
                    search(k + 1)
                del asg[name]

        search(0)
        if not sols:
            return []
        parts.append(sols)
    for v in sem.vars:
        if v.name not in constrained:
            parts.append([{v.name: x} for x in dom[v.name]])
    total = 1
    for p_ in parts:
        total *= len(p_)
        if total > cap:
            raise ExploreBudget(f"more than {cap} assignments")
    out: list[dict] = [{}]
    for p_ in parts:
        out = [{**a, **b} for a in out for b in p_]
    return out


@dataclass
class ExploreResult:
    status: str  # "VERIFIED" | "VIOLATION" | "VACUOUS"
    depth: int | None
    states: int


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise ExploreBudget("explicit search timed out")


def _explore_safety_bfs(
    sem: BSemantics, max_states: int, max_depth: int | None, deadline: float | None
) -> ExploreResult:
    names = [v.name for v in sem.vars]
    key = lambda st: tuple(st[n] for n in names)  # noqa: E731
    _check_deadline(deadline)
    init_expr = _fold(("and", (sem.init, sem.assume)))
    init_states = _models(sem, init_expr, "cur", max_states, deadline=deadline)
    if not init_states:
        return ExploreResult("VACUOUS", None, 0)
    seen = set()
    frontier = []
    for st in init_states:
        k = key(st)
        if k in seen:
            continue
        seen.add(k)
        if eval_b(sem.bad, st, None):
            return ExploreResult("VIOLATION", 0, len(seen))
        frontier.append(st)
    depth = 0
    while frontier and (max_depth is None or depth < max_depth):
        depth += 1
        _check_deadline(deadline)
        nxt = []
        for st in frontier:
            _check_deadline(deadline)
            for t in sem.transitions:
                res = _subst(t.rel, "cur", st)
                for st2 in _models(sem, res, "next", max_states, deadline=deadline):
                    k = key(st2)
                    if k in seen or not eval_b(sem.assume, st2, None):
                        continue
                    seen.add(k)
                    if len(seen) > max_states:
                        raise ExploreBudget(f"more than {max_states} states")
                    if eval_b(sem.bad, st2, None):
                        return ExploreResult("VIOLATION", depth, len(seen))
                    nxt.append(st2)
        frontier = nxt
    return ExploreResult("VERIFIED", None, len(seen))


def explore(sem: BSemantics, max_states: int = 200_000, deadline: float | None = None) -> ExploreResult:
    """Breadth-first explicit-state reading of the Side B data (see the comment above)."""
    if _explore_safety_bfs is _REAL_EXPLORE_SAFETY_BFS and runner._forge_hooks_unpatched():
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            res = rust_bridge.explore_rust(
                sem, "explore", max_states, deadline, forge_bin_path=forge_bin
            )
            if res is not None:
                return res
    return _explore_safety_bfs(sem, max_states=max_states, max_depth=sem.horizon, deadline=deadline)


def explore_induction(
    sem: BSemantics, max_states: int = 200_000, deadline: float | None = None
) -> ExploreResult:
    """Exact unbounded reachability over Side B states (no horizon cutoff)."""
    if _explore_safety_bfs is _REAL_EXPLORE_SAFETY_BFS and runner._forge_hooks_unpatched():
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            res = rust_bridge.explore_rust(
                sem, "explore_induction", max_states, deadline, forge_bin_path=forge_bin
            )
            if res is not None:
                return res
    return _explore_safety_bfs(sem, max_states=max_states, max_depth=None, deadline=deadline)


def explore_ltl(
    sem: BSemantics, max_states: int = 200_000, deadline: float | None = None
) -> ExploreResult:
    """Exact explicit-state fair-SCC LTL verification over the Side B data."""
    if runner._forge_hooks_unpatched():
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            res = rust_bridge.explore_rust(
                sem, "explore_ltl", max_states, deadline, forge_bin_path=forge_bin
            )
            if res is not None:
                return res
    names = [v.name for v in sem.vars]
    key = lambda st: tuple(st[n] for n in names)  # noqa: E731
    _check_deadline(deadline)
    init_expr = _fold(("and", (sem.init, sem.assume)))
    init_states = _models(sem, init_expr, "cur", max_states, deadline=deadline)
    if not init_states:
        return ExploreResult("VACUOUS", None, 0)

    states: list[dict] = []
    idx_by_key: dict[tuple, int] = {}
    init_nodes: set[int] = set()
    queue: list[int] = []
    for st in init_states:
        k = key(st)
        idx = idx_by_key.get(k)
        if idx is None:
            idx = len(states)
            idx_by_key[k] = idx
            states.append(st)
            queue.append(idx)
            if len(states) > max_states:
                raise ExploreBudget(f"more than {max_states} states")
        init_nodes.add(idx)

    adj: dict[int, list[tuple[str, int]]] = {}
    qpos = 0
    while qpos < len(queue):
        u = queue[qpos]
        qpos += 1
        _check_deadline(deadline)
        st = states[u]
        out_edges: list[tuple[str, int]] = []
        seen_edges: set[tuple[str, int]] = set()
        for t in sem.transitions:
            res = _subst(t.rel, "cur", st)
            for st2 in _models(sem, res, "next", max_states, deadline=deadline):
                k2 = key(st2)
                v = idx_by_key.get(k2)
                if v is None:
                    if not eval_b(sem.assume, st2, None):
                        continue
                    v = len(states)
                    idx_by_key[k2] = v
                    states.append(st2)
                    queue.append(v)
                    if len(states) > max_states:
                        raise ExploreBudget(f"more than {max_states} states")
                ek = (t.name, v)
                if ek not in seen_edges:
                    seen_edges.add(ek)
                    out_edges.append(ek)
        adj[u] = out_edges

    def _tarjan(nodes: list[int], cur_adj: dict[int, list[tuple[str, int]]]) -> list[list[int]]:
        index = 0
        indices: dict[int, int] = {}
        lowlink: dict[int, int] = {}
        stack: list[int] = []
        on_stack: set[int] = set()
        sccs: list[list[int]] = []
        ticks = 0
        for start in nodes:
            if start in indices:
                continue
            call_stack: list[tuple[int, int, bool]] = [(start, 0, True)]
            while call_stack:
                ticks += 1
                if (ticks & 255) == 0:
                    _check_deadline(deadline)
                v, ei, entering = call_stack.pop()
                if entering:
                    indices[v] = lowlink[v] = index
                    index += 1
                    stack.append(v)
                    on_stack.add(v)
                else:
                    _, w = cur_adj[v][ei - 1]
                    if lowlink[w] < lowlink[v]:
                        lowlink[v] = lowlink[w]
                edges_v = cur_adj[v]
                while ei < len(edges_v):
                    _, w = edges_v[ei]
                    ei += 1
                    if w not in indices:
                        call_stack.append((v, ei, False))
                        call_stack.append((w, 0, True))
                        break
                    elif w in on_stack and indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
                else:
                    if lowlink[v] == indices[v]:
                        comp: list[int] = []
                        while True:
                            w = stack.pop()
                            on_stack.remove(w)
                            comp.append(w)
                            if w == v:
                                break
                        sccs.append(comp)
        return sccs

    def _has_fair_scc(subset: set[int], starts: set[int]) -> bool:
        seeds = [u for u in starts if u in subset]
        if not seeds:
            return False
        reach: set[int] = set(seeds)
        rqueue = list(seeds)
        rpos = 0
        while rpos < len(rqueue):
            u = rqueue[rpos]
            rpos += 1
            for _act, v in adj.get(u, ()):
                if v in subset and v not in reach:
                    reach.add(v)
                    rqueue.append(v)
        rlist = sorted(reach)
        s_adj = {u: [(act, v) for act, v in adj.get(u, ()) if v in reach] for u in rlist}

        def check_scc(comp: list[int], cur_adj: dict[int, list[tuple[str, int]]]) -> bool:
            _check_deadline(deadline)
            cset = set(comp)
            sub_adj = {u: [(act, v) for act, v in cur_adj[u] if v in cset] for u in comp}
            if len(comp) == 1 and not sub_adj[comp[0]]:
                return False
            for jexpr in sem.justices:
                if not any(eval_b(jexpr, states[u], states[v], action=act) for u in comp for act, v in sub_adj[u]):
                    return False
            for en_expr, tk_expr in sem.compassions:
                if any(eval_b(tk_expr, states[u], states[v], action=act) for u in comp for act, v in sub_adj[u]):
                    continue
                if any(eval_b(en_expr, states[u], states[v], action=act) for u in comp for act, v in sub_adj[u]):
                    pruned = {
                        u: [
                            (act, v)
                            for act, v in sub_adj[u]
                            if not eval_b(en_expr, states[u], states[v], action=act)
                        ]
                        for u in comp
                    }
                    return any(check_scc(sub, pruned) for sub in _tarjan(comp, pruned))
            return True

        return any(check_scc(scc, s_adj) for scc in _tarjan(rlist, s_adj))

    all_nodes = set(range(len(states)))
    if not _has_fair_scc(all_nodes, init_nodes):
        return ExploreResult("VACUOUS", None, len(states))

    for goal in sem.eventuallies:
        sub = {u for u in all_nodes if not eval_b(goal, states[u], None)}
        if _has_fair_scc(sub, init_nodes & sub):
            return ExploreResult("VIOLATION", None, len(states))

    for trig, goal in sem.always_eventuallies:
        sub = {u for u in all_nodes if not eval_b(goal, states[u], None)}
        starts = {u for u in sub if eval_b(trig, states[u], None)}
        if _has_fair_scc(sub, starts):
            return ExploreResult("VIOLATION", None, len(states))

    return ExploreResult("VERIFIED", None, len(states))


def _fold(e: tuple) -> tuple:
    """Constant-fold `e` (no substitution)."""
    return _subst(e, "_none_", {})


# ------------------------------------------------ Size metrics and position mutants
# Used by the acceptance gate's size coverage: the corpus must contain programs at the domain's
# declared sizes, and for every position up to those sizes a generic mutation of the Side B data
# at that position must change the interpreted verdict (or shallowest depth) on some corpus
# programs, so that position-dependent slips (e.g. "the 13th flag is not initialised") in
# semantics() or in the translator cannot hide in positions the corpus never exercises.
COVERAGE_KEYS = ("bool_vars", "int_vars", "int_max", "enum_vars", "enum_values", "horizon", "transitions")
POSITION_MUTANT_KINDS = (
    # (kind, coverage key giving the number of positions, description)
    ("init-free-bool", "bool_vars", "Init leaves the k-th bool variable unconstrained"),
    ("havoc-bool", "bool_vars", "every transition leaves the next value of the k-th bool variable unconstrained"),
    ("init-free-int", "int_vars", "Init leaves the k-th int variable unconstrained"),
    ("havoc-int", "int_vars", "every transition leaves the next value of the k-th int variable unconstrained"),
    ("init-free-enum", "enum_vars", "Init leaves the k-th enum variable unconstrained"),
    ("havoc-enum", "enum_vars", "every transition leaves the next value of the k-th enum variable unconstrained"),
    ("drop-enum-value", "enum_values", "the k-th value of every enum variable does not exist"),
    ("drop-transition", "transitions", "the k-th transition never fires"),
    ("drop-int-value", "int_max", "the value k+1 of every int variable does not exist"),
    ("truncate-horizon", "horizon", "the horizon is cut to k steps"),
)
# Kinds that only act through the transition relation: checked only if the declared horizon
# coverage is >= 1 (with a horizon target of 0 no spec inside the size envelope takes a step).
TRANSITION_MUTANT_KINDS = frozenset({"havoc-bool", "havoc-int", "havoc-enum", "drop-transition"})


def size_metrics(sem: BSemantics) -> dict:
    ints = [v for v in sem.vars if v.kind == "int"]
    enums = [v for v in sem.vars if v.kind == "enum"]
    return {
        "bool_vars": sum(1 for v in sem.vars if v.kind == "bool"),
        "int_vars": len(ints),
        "int_max": max((max(v.values) for v in ints), default=0),
        "enum_vars": len(enums),
        "enum_values": max((len(v.values) for v in enums), default=0),
        "horizon": sem.horizon,
        "transitions": len(sem.transitions),
    }


def _map_expr(e: tuple, fn) -> tuple:
    """Bottom-up rewrite of atoms with `fn(atom) -> expr`."""
    op = e[0]
    if op in ("cur", "next"):
        return fn(e)
    if op in ("const", "action"):
        return e
    if op == "not":
        return ("not", _map_expr(e[1], fn))
    return (op, tuple(_map_expr(x, fn) for x in e[1]))


def _exists(e: tuple, layer: str, var: BVar) -> tuple:
    """Existential quantification of `var`'s `layer` value in `e`."""
    return ("or", tuple(
        _map_expr(e, lambda a, x=x: (_TRUE if a[2] == x else _FALSE) if a[0] == layer and a[1] == var.name else a)
        for x in var.values
    ))


def mutate_semantics(sem: BSemantics, kind: str, pos: int) -> BSemantics | None:
    """The position mutant `kind` at position `pos`, or None if `sem` has no such position."""
    from dataclasses import replace as _replace

    if kind in ("init-free-bool", "havoc-bool", "init-free-int", "havoc-int", "init-free-enum", "havoc-enum"):
        want = kind.rsplit("-", 1)[1]
        vs = [v for v in sem.vars if v.kind == want]
        if pos >= len(vs):
            return None
        var = vs[pos]
        if kind.startswith("init-free"):
            return _replace(sem, init=_exists(sem.init, "cur", var))
        return _replace(sem, transitions=tuple(_replace(t, rel=_exists(t.rel, "next", var)) for t in sem.transitions))
    if kind == "drop-enum-value":
        enums = [v for v in sem.vars if v.kind == "enum" and pos < len(v.values)]
        if not enums:
            return None
        gone = {v.name: v.values[pos] for v in enums}

        def fn(a):
            return _FALSE if gone.get(a[1], _UNSET) == a[2] else a

        new_vars = tuple(
            _replace(v, values=tuple(x for x in v.values if x != gone[v.name])) if v.name in gone else v
            for v in sem.vars
        )
        return BSemantics(
            sem.horizon,
            new_vars,
            {v.name: v for v in new_vars},
            _map_expr(sem.init, fn),
            _map_expr(sem.assume, fn),
            tuple(_replace(t, rel=_map_expr(t.rel, fn)) for t in sem.transitions),
            _map_expr(sem.bad, fn),
            mode=sem.mode,
            eventuallies=tuple(_map_expr(x, fn) for x in sem.eventuallies),
            always_eventuallies=tuple((_map_expr(tr, fn), _map_expr(gl, fn)) for tr, gl in sem.always_eventuallies),
            justices=tuple(_map_expr(j, fn) for j in sem.justices),
            compassions=tuple((_map_expr(en, fn), _map_expr(tk, fn)) for en, tk in sem.compassions),
        )
    if kind == "drop-int-value":
        ints = [v for v in sem.vars if v.kind == "int" and (pos + 1) in v.values]
        if not ints:
            return None
        gone_i = {v.name: pos + 1 for v in ints}

        def fn_i(a):
            return _FALSE if gone_i.get(a[1], _UNSET) == a[2] else a

        new_vars_i = tuple(
            _replace(v, values=tuple(x for x in v.values if x != gone_i[v.name])) if v.name in gone_i else v
            for v in sem.vars
        )
        return BSemantics(
            sem.horizon,
            new_vars_i,
            {v.name: v for v in new_vars_i},
            _map_expr(sem.init, fn_i),
            _map_expr(sem.assume, fn_i),
            tuple(_replace(t, rel=_map_expr(t.rel, fn_i)) for t in sem.transitions),
            _map_expr(sem.bad, fn_i),
            mode=sem.mode,
            eventuallies=tuple(_map_expr(x, fn_i) for x in sem.eventuallies),
            always_eventuallies=tuple((_map_expr(tr, fn_i), _map_expr(gl, fn_i)) for tr, gl in sem.always_eventuallies),
            justices=tuple(_map_expr(j, fn_i) for j in sem.justices),
            compassions=tuple((_map_expr(en, fn_i), _map_expr(tk, fn_i)) for en, tk in sem.compassions),
        )
    if kind == "truncate-horizon":
        if pos >= sem.horizon:
            return None
        return _replace(sem, horizon=pos)
    if kind == "drop-transition":
        if pos >= len(sem.transitions):
            return None
        trs = list(sem.transitions)
        trs[pos] = _replace(trs[pos], rel=_FALSE)
        return _replace(sem, transitions=tuple(trs))
    raise ValueError(f"unknown position mutant {kind!r}")


_REAL_SOLVE_OBLIGATION_EX = _solve_obligation_ex
_REAL_EXPLORE_SAFETY_BFS = _explore_safety_bfs

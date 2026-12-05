"""Per-instance 1-step translation validation (TV) for domain DSLs.

For one user spec, the translator's `.xry` (Side A, parsed and Tseitin-encoded by `bmc_compiler`,
the same code that unrolls it for BMC) is compared with an independent symbolic 1-step semantics
of the same domain text (Side B: plain data produced by the domain's `reference.py` `semantics()`
from its own parser, encoded to CNF by `_BEncoder` below, which shares no code with
`bmc_compiler`'s emitter). Each obligation is one CNF "A xor B" under the domain constraints;
UNSAT is certified by `xiryu-kernel` through `runner._solve_and_certify` (the existing
solver/kernel plumbing), SAT yields a concrete (s, s') witness that is re-evaluated on both sides.

Obligations (premise: every enum/int variable has exactly one value in s and s'):
  Init:      Init_A(s)                         <-> Init_B(s)
  Assume:    Rule_A(s)                         <-> Assume_B(s)
  Trans(t):  Trans_A(s,s') and Act_A,sigma(t)(s,s')  <-> T_B,t(s,s')     for every transition t
  Bad:       OR forbid_A(s)                    <-> Bad_B(s)
plus the structural correspondence (`check_correspondence`): mode bmc, steps == horizon, the same
state variables with identical finite domains, and a bijection sigma between Side B transitions and
`.xry` actions (by name). Why these imply the same BMC verdict and the same shallowest violation
depth is argued in docs/domain-dsl.en.md section 3.

Side B data format (all plain JSON data):
  {"mode": "bmc", "horizon": N,
   "vars": [{"name": X, "kind": "bool" | "enum" | "int", "values": [...] (enum/int),
             "label": str (optional), "value_labels": [str, ...] (optional, enum)}, ...],
   "init": E, "assume": E, "bad": E,                       (current state only)
   "transitions": [{"name": A, "label": str (optional), "rel": E}, ...]}   (current and next)
  E ::= true | false | ["cur", var, value] | ["next", var, value]
      | ["not", E] | ["and", E, ...] | ["or", E, ...]
Names are `.xry` names (the domain's spec.md fixes the correspondence); `label`s are only used
to print witnesses in domain terms.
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


_TRUE = ("const", True)
_FALSE = ("const", False)


def _is_name(x: Any) -> bool:
    return (
        isinstance(x, str)
        and 0 < len(x) <= MAX_NAME_LEN
        and (x[0].isascii() and (x[0].isalpha() or x[0] == "_"))
        and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in x)
    )


def _plain_label(x: Any, default: str) -> str:
    if x is None:
        return default
    if not isinstance(x, str) or len(x) > MAX_NAME_LEN:
        raise SemanticsError(f"label {x!r} must be a string of at most {MAX_NAME_LEN} characters")
    return x


def _is_enum_value(x: Any) -> bool:
    return (
        isinstance(x, str)
        and 0 < len(x) <= MAX_NAME_LEN
        and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in x)
    )


class _ExprReader:
    """Validate one Side B expression tree into tuples; enforce size and depth limits."""

    def __init__(self, var_by_name: dict):
        self.var_by_name = var_by_name
        self.nodes = 0

    def read(self, e: Any, allow_next: bool, where: str, depth: int = 0) -> tuple:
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
            return ("not", self.read(e[1], allow_next, where, depth + 1))
        if op in ("and", "or"):
            return (op, tuple(self.read(x, allow_next, where, depth + 1) for x in e[1:]))
        raise SemanticsError(f"{where}: unknown operator {op[:40]!r}")


def parse_semantics(obj: Any) -> BSemantics:
    """Validate plain Side B data (as decoded from JSON) into a BSemantics. Raises SemanticsError."""
    if not isinstance(obj, dict):
        raise SemanticsError("semantics must be a JSON object")
    allowed = {"mode", "horizon", "vars", "init", "assume", "transitions", "bad"}
    extra = sorted(set(obj) - allowed)
    if extra:
        raise SemanticsError(f"unknown semantics key(s): {', '.join(map(str, extra))[:200]}")
    if obj.get("mode") != "bmc":
        raise SemanticsError("semantics `mode` must be \"bmc\" (the only supported semantics)")
    horizon = obj.get("horizon")
    if not isinstance(horizon, int) or isinstance(horizon, bool) or horizon < 0:
        raise SemanticsError("semantics `horizon` must be a non-negative integer")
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
    for key in ("init", "assume", "bad", "transitions"):
        if key not in obj:
            raise SemanticsError(f"semantics needs `{key}`")
    init = reader.read(obj["init"], False, "init")
    assume = reader.read(obj["assume"], False, "assume")
    bad = reader.read(obj["bad"], False, "bad")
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
    return BSemantics(horizon, tuple(var_list), var_by_name, init, assume, tuple(trs), bad)


# ------------------------------------------------------------- Side B CNF encoder
class _BEncoder:
    """Independent Tseitin encoder for Side B expressions (shares no code with bmc_compiler).

    `leaf(op, var, value)` returns the DIMACS literal of the shared state atom. `lit(e)` returns
    a literal equivalent to `e` (full equivalence, both directions)."""

    def __init__(self, next_id: int, leaf, clauses: list[list[int]]):
        self.next_id = next_id
        self.leaf = leaf
        self.clauses = clauses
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
def eval_b(e: tuple, s: dict, s2: dict | None) -> bool:
    op = e[0]
    if op == "const":
        return e[1]
    if op == "cur":
        return s[e[1]] == e[2]
    if op == "next":
        if s2 is None:
            raise ValueError("`next` evaluated without a next state")
        return s2[e[1]] == e[2]
    if op == "not":
        return not eval_b(e[1], s, s2)
    if op == "and":
        return all(eval_b(x, s, s2) for x in e[1])
    if op == "or":
        return any(eval_b(x, s, s2) for x in e[1])
    raise ValueError(f"unknown operator {op!r}")


def _eval_a(node, s: dict, s2: dict | None) -> bool:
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
    if isinstance(node, bc.NotNode):
        return not _eval_a(node.sub, s, s2)
    if isinstance(node, bc.AndNode):
        return all(_eval_a(x, s, s2) for x in node.items)
    if isinstance(node, bc.OrNode):
        return any(_eval_a(x, s, s2) for x in node.items)
    if isinstance(node, bc.ImpNode):
        return (not _eval_a(node.lhs, s, s2)) or _eval_a(node.rhs, s, s2)
    if isinstance(node, bc.IffNode):
        return (_eval_a(node.lhs, s, s2) == _eval_a(node.rhs, s, s2)) != node.negated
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
    if spec.mode != "bmc":
        return TVResult(TV_FAIL, f"the .xry uses `mode {spec.mode}` but the domain semantics is bounded (bmc)")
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
    for group in (spec.inits, spec.rules, spec.transitions, spec.forbids):
        if any(_has_action_taken(x) for x in group):
            return TVResult(TV_NOT_APPLICABLE, "TV not applicable: the .xry refers to actions outside `action` lines")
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
def _solve_obligation(
    name: str, spec: bc.Spec, layers: int, a_ast, b_expr: tuple
) -> tuple[Obligation, list[dict] | None]:
    width = len(spec.atoms)
    slot = {a: i for i, a in enumerate(spec.atoms)}
    clauses: list[list[int]] = []
    # Premises: exactly one value per enum/int variable in every layer (domain constraints).
    for t in range(layers):
        for d in spec.decls:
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

    def act_id(_t: int, _node) -> int:
        raise XiryuError("translation validation: unexpected action reference")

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

    enc = _BEncoder(emitter.next_id, leaf, clauses)
    z_b = enc.lit(b_expr)
    clauses.append([z_a, z_b])
    clauses.append([-z_a, -z_b])
    compiled = bc.CompiledCNF(
        steps=layers - 1,
        decls=spec.decls,
        atoms=spec.atoms,
        num_vars=enc.next_id - 1,
        clauses=clauses,
    )
    t0 = time.monotonic()
    status, trace, _loop, _detail = runner._solve_and_certify(compiled)
    ob = Obligation(name, status, compiled.num_vars, len(clauses), time.monotonic() - t0)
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
    jobs: list[tuple[str, str, int, Any, tuple, str]] = [
        ("Init", "init", 1, bc._make_and(tuple(spec.inits)), sem.init, ""),
        ("Assume", "rule", 1, bc._make_and(tuple(spec.rules)), sem.assume, ""),
    ]
    if spec.actions:
        for t in sem.transitions:
            a = acts[t.name]
            jobs.append(
                (f"Trans({t.label})", f"action {a.name}", 2, bc._make_and(tuple(trans_top + [a.guard, a.effect])), t.rel, t.label)
            )
    else:
        # No actions: the .xry step relation is the conjunction of its `trans` lines, and the
        # domain has no transition (correspondence), i.e. its step relation is false.
        jobs.append(("Trans(no transitions)", "trans", 2, bc._make_and(tuple(trans_top)), _FALSE, ""))
    jobs.append(("Bad", "forbid", 1, bc._make_or(tuple(spec.forbids)), sem.bad, ""))

    obligations: list[Obligation] = []
    for name, a_desc, layers, a_ast, b_expr, _label in jobs:
        ob, trace = _solve_obligation(name, spec, layers, a_ast, b_expr)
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
        val_a = _eval_a(a_ast, s, s2)
        val_b = eval_b(b_expr, s, s2)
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

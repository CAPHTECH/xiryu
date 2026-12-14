"""Concurrent trace refinement (`xiryu.py trace refine --concurrent`): linearizability, #29 Phase 3.

A concurrent history records operations with a logical interval `[start_seq, end_seq]` (one
monotone counter of a single observation point: a test harness, a proxy or a database sequence),
the abstract action they performed, their outcome (`applied` / `rejected` / `error`), optional
arguments / response JSON, and quiescent snapshots of the implementation state.  The history is
linearizable with respect to the `.xry` spec when some total order of the operations

* respects real time (`end_seq(j) < start_seq(i)` implies j before i),
* puts every operation that ended before a snapshot's `seq` before it and every later one after it,
* and, replayed from a state consistent with the first snapshot (and `init`), fires each `applied`
  operation's action (guard, effect with automatic frame, `trans`, `assume`/`rule`, and the
  `[op.ACTION]` `pre` / `post` projections of its arguments and response), keeps the state for each
  `rejected` operation (guard false, `rejected` projection), and passes through every snapshot's
  projected state.

Quiescent snapshots split the history into independent segments.  Each segment is searched
explicitly over (set of linearized operations, abstract state) with memoisation, as in the
Wing-Gong / Lowe linearizability checkers; the search is bounded by the concurrency width and a work
budget (exceeded: exit 2, no verdict).  A found linearization is replayed by an independent checker
before `CONFORMS (linearized)` is reported.  For `NON_LINEARIZABLE`, `--emit-certificate` encodes the
failing prefix as CNF, and the files are written only after `xiryu-kernel` accepted CaDiCaL's DRAT
refutation (the one-event-shorter prefix must be satisfiable and its model must replay).

The verdict is dynamic conformance of the observed histories (`CONFORMS`), never a proof.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import json
from pathlib import Path
from typing import Any

import bmc_compiler as bc
import domain_tv
import runner
import structure_audit
import trace_refine as tr

MAX_CONCURRENCY = 24  # operations whose intervals contain one point (the search is exponential in it)
MAX_LIN_WORK = 2_000_000  # per history: search expansions + successor candidate evaluations
MAX_SUCCESSOR_ENUM = 65_536  # assignments of the variables one action writes
MAX_CERT_CLAUSES = 5_000_000  # size cap of a non-linearizability certificate CNF

STATUS_NON_LINEARIZABLE = "NON_LINEARIZABLE"
REASON_NO_LINEARIZATION = "NO_LINEARIZATION"
CERT_REASONS = frozenset({tr.REASON_INIT_VIOLATED, tr.REASON_ASSUME_VIOLATED, REASON_NO_LINEARIZATION})

_SNAP_KEYS = frozenset({"seq", "state"})
_OP_KEYS = frozenset({"id", "action", "outcome", "start_seq", "end_seq", "args", "response"})
_OP_TABLE_KEYS = frozenset({"pre", "post", "rejected", "ignore"})


# ------------------------------------------------------------------ History input
@dataclass
class _Op:
    id: str
    label: str  # action name as written in the history
    action: str  # spec action
    start: int
    end: int
    outcome: str
    doc: dict[str, Any]  # {"args": ..., "response": ...}: what `[op.ACTION]` projects
    record: int
    pre: dict[str, Any] = field(default_factory=dict)
    post: dict[str, Any] = field(default_factory=dict)
    rej: dict[str, Any] = field(default_factory=dict)

    def brief(self) -> dict[str, Any]:
        return {"id": self.id, "action": self.label, "outcome": self.outcome,
                "start_seq": self.start, "end_seq": self.end}


@dataclass
class _Snap:
    seq: int
    raw: Any
    record: int


@dataclass
class _History:
    name: str
    ops: list[_Op]  # sorted by start_seq
    snaps: list[_Snap]  # sorted by seq
    # In seq order: ("snap", snapshot index) or ("seg", [op indices]) (operations between two snapshots).
    events: list[tuple[str, Any]]
    width: int


def _seq(v: Any, what: str, ctx: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise runner.XiryuError(f"{ctx}: `{what}` must be a non-negative integer (a logical sequence number)")
    return v


def _record(obj: Any, idx: int, ctx: str) -> tuple[str, dict[str, Any]]:
    if not isinstance(obj, dict):
        raise runner.XiryuError(f"{ctx}: record {idx} must be an object")
    if "state" in obj:
        extra = sorted(set(obj) - _SNAP_KEYS)
        if extra:
            raise runner.XiryuError(f"{ctx}: record {idx} (snapshot) has unknown key(s) {', '.join(extra)}")
        if "seq" not in obj:
            raise runner.XiryuError(f"{ctx}: record {idx} (snapshot) needs `seq`")
        _seq(obj["seq"], "seq", f"{ctx}: record {idx}")
        return "snap", obj
    if "action" in obj:
        extra = sorted(set(obj) - _OP_KEYS)
        if extra:
            raise runner.XiryuError(f"{ctx}: record {idx} (operation) has unknown key(s) {', '.join(extra)}")
        if not isinstance(obj["action"], str):
            raise runner.XiryuError(f"{ctx}: record {idx}: `action` must be a string")
        for k in ("start_seq", "end_seq"):
            if k not in obj:
                raise runner.XiryuError(
                    f"{ctx}: record {idx}: operation needs `{k}` (incomplete operations are not supported)"
                )
            _seq(obj[k], k, f"{ctx}: record {idx}")
        if obj["end_seq"] <= obj["start_seq"]:
            raise runner.XiryuError(f"{ctx}: record {idx}: `end_seq` must be greater than `start_seq`")
        if obj.get("outcome", "applied") not in tr.OUTCOMES:
            raise runner.XiryuError(f"{ctx}: record {idx}: `outcome` must be one of {', '.join(tr.OUTCOMES)}")
        if "id" in obj and not isinstance(obj["id"], str):
            raise runner.XiryuError(f"{ctx}: record {idx}: `id` must be a string")
        return "op", obj
    raise runner.XiryuError(
        f"{ctx}: record {idx} is neither a snapshot (`seq` + `state`) nor an operation (`action` + interval)"
    )


def parse_history(text: str, name: str, *, jsonl: bool) -> list[tuple[str, dict[str, Any]]]:
    recs: list[tuple[str, dict[str, Any]]] = []
    if jsonl:
        for ln_no, raw in enumerate(text.split("\n"), start=1):
            raw = raw.removesuffix("\r")
            if not raw.strip():
                continue
            ctx = f"{name} line {ln_no}"
            recs.append(_record(tr._loads_raw(raw, ctx), len(recs), name))
    else:
        doc = tr._loads_raw(text, name)
        if not isinstance(doc, dict):
            raise runner.XiryuError(f"{name}: top-level value must be an object")
        extra = sorted(set(doc) - {"history"})
        if extra:
            raise runner.XiryuError(f"{name}: unknown top-level key(s) {', '.join(extra)} (expected `history`)")
        if not isinstance(doc.get("history"), list):
            raise runner.XiryuError(f"{name}: `history` must be a list")
        for idx, item in enumerate(doc["history"]):
            recs.append(_record(item, idx, name))
    if not recs:
        raise runner.XiryuError(f"{name}: history must contain at least one record")
    return recs


def build_history(recs: list[tuple[str, dict[str, Any]]], name: str, spec: bc.Spec) -> _History:
    """Structural checks (all exit 2): unique sequence numbers, unique ids, declared actions, an initial
    snapshot before every operation, quiescent snapshots, the concurrency bound."""
    actions = {a.name for a in spec.actions}
    used: dict[int, int] = {}
    ids: dict[str, int] = {}
    ops: list[_Op] = []
    snaps: list[_Snap] = []

    def claim(seq: int, idx: int) -> None:
        if seq in used:
            raise runner.XiryuError(
                f"{name}: sequence number {seq} is used by record {used[seq]} and record {idx} "
                "(every invocation, response and snapshot needs its own number from one monotone counter)"
            )
        used[seq] = idx

    for idx, (kind, obj) in enumerate(recs):
        if kind == "snap":
            claim(obj["seq"], idx)
            snaps.append(_Snap(obj["seq"], obj["state"], idx))
            continue
        claim(obj["start_seq"], idx)
        claim(obj["end_seq"], idx)
        oid = obj.get("id", f"#{idx}")
        if oid in ids:
            raise runner.XiryuError(f"{name}: operation id {oid!r} is used by record {ids[oid]} and record {idx}")
        ids[oid] = idx
        if obj["action"] not in actions:
            raise runner.XiryuError(f"{name}: record {idx}: undeclared action {obj['action']!r}")
        doc = {k: obj[k] for k in ("args", "response") if k in obj}
        ops.append(_Op(oid, obj["action"], obj["action"], obj["start_seq"], obj["end_seq"],
                       obj.get("outcome", "applied"), doc, idx))
    if not snaps:
        raise runner.XiryuError(f"{name}: a concurrent history needs an initial snapshot (`seq` + `state`)")
    ops.sort(key=lambda o: o.start)
    snaps.sort(key=lambda s: s.seq)
    if ops and ops[0].start < snaps[0].seq:
        raise runner.XiryuError(
            f"{name}: operation {ops[0].id!r} starts (seq {ops[0].start}) before the first snapshot "
            f"(seq {snaps[0].seq}); the first snapshot must precede every operation"
        )
    for sn in snaps:
        for o in ops:
            if o.start < sn.seq < o.end:
                raise runner.XiryuError(
                    f"{name}: snapshot at seq {sn.seq} (record {sn.record}) is not quiescent: operation "
                    f"{o.id!r} [{o.start}, {o.end}] is pending"
                )
    # Concurrency width: the most intervals containing one point.
    points = sorted([(o.start, 1) for o in ops] + [(o.end, -1) for o in ops])
    width = cur = 0
    for _, d in points:
        cur += d
        width = max(width, cur)
    if width > MAX_CONCURRENCY:
        raise runner.XiryuError(
            f"{name}: {width} operations are pending at once; --concurrent supports at most {MAX_CONCURRENCY} "
            "(the search is exponential in this width; no verdict)"
        )
    events: list[tuple[str, Any]] = []
    oi = 0
    for si, sn in enumerate(snaps):
        seg = []
        while oi < len(ops) and ops[oi].start < sn.seq:
            seg.append(oi)
            oi += 1
        if seg:
            events.append(("seg", seg))
        events.append(("snap", si))
    if oi < len(ops):
        events.append(("seg", list(range(oi, len(ops)))))
    return _History(name, ops, snaps, events, width)


# ------------------------------------------------------------------ `[op.ACTION]` projections
@dataclass(frozen=True)
class _OpTable:
    pre: tuple[tuple[str, tuple, Any], ...]  # (variable, AST, target)
    post: tuple[tuple[str, tuple, Any], ...]
    rejected: tuple[tuple[str, tuple, Any], ...]
    applied_patterns: tuple  # read paths + ignore
    rejected_patterns: tuple
    ignore_patterns: tuple = ()


def load_op_tables(raw: Any, spec: bc.Spec, source: str) -> tuple[dict[str, _OpTable], list[dict[str, str]]]:
    if not isinstance(raw, dict):
        raise tr.ObsError(f"{source}: `op` must be a table of `[op.ACTION]` tables")
    decls = {d.name: d for d in spec.decls}
    actions = {a.name for a in spec.actions}
    out: dict[str, _OpTable] = {}
    audit: list[dict[str, str]] = []
    for act, tbl in raw.items():
        where = f"{source} [op.{act}]"
        if act not in actions:
            raise tr.ObsError(f"{where}: undeclared action {act!r}")
        if not isinstance(tbl, dict):
            raise tr.ObsError(f"{where}: must be a table")
        extra = sorted(set(tbl) - _OP_TABLE_KEYS)
        if extra:
            raise tr.ObsError(f"{where}: unknown key(s) {', '.join(extra)} (allowed: pre, post, rejected, ignore)")
        parts: dict[str, tuple] = {}
        for part in ("pre", "post", "rejected"):
            sub = tbl.get(part, {})
            if not isinstance(sub, dict):
                raise tr.ObsError(f"{where}: `{part}` must be a table {{ variable = \"expression\", ... }}")
            items = []
            for var, expr in sub.items():
                w = f"{where} {part}.{var}"
                if var not in decls:
                    raise tr.ObsError(f"{w}: undeclared abstract variable {var!r}")
                if not isinstance(expr, str):
                    raise tr.ObsError(f"{w}: must be an expression string")
                target = tr._decl_target(decls[var])
                ast = tr._Parser(expr, w, ghosts=frozenset(), allow_ghost=False, allow_prev=False).parse_full()
                ast = tr._check_syms(ast, target, w)
                if not tr._collect_patterns(ast):
                    audit.append({"code": "CONSTANT_PROJECTION", "severity": "warning",
                                  "detail": f"[op.{act}] {part}.{var} reads no JSON value of the operation"})
                items.append((var, ast, target))
            parts[part] = tuple(items)
        ign = tbl.get("ignore", [])
        if not isinstance(ign, list) or any(not isinstance(p, str) for p in ign):
            raise tr.ObsError(f"{where}: `ignore` must be a list of JSON path strings")
        ignored = []
        for p in ign:
            ast = tr._Parser(p, f"{where} ignore {p!r}", ghosts=frozenset(), allow_ghost=False, allow_prev=False,
                             allow_wild=True).parse_full()
            if ast[0] != "path" or ast[1] != "$":
                raise tr.ObsError(f"{where}: ignore entry {p!r} must be a `$...` path")
            ignored.append(ast[2])
            if all(seg is tr.WILD for seg in ast[2]):
                audit.append({"code": "BROAD_IGNORE", "severity": "warning",
                              "detail": f"[op.{act}] ignore {p!r} matches every value at its depth"})

        def pats(items):
            return tuple(pt for _v, a, _t in items for pt in tr._collect_patterns(a)) + tuple(ignored)

        out[act] = _OpTable(parts["pre"], parts["post"], parts["rejected"],
                            pats(parts["pre"] + parts["post"]), pats(parts["rejected"]), tuple(ignored))
    return out, audit


def _op_leaf_counts(op: _Op, tables: dict[str, _OpTable], leaves: dict[str, int]) -> None:
    """Count the operation's JSON leaves as read / ignored / unmapped (feeds EXCESSIVE_IGNORE, as snapshots do)."""
    if not op.doc:
        return
    tbl = tables.get(op.action)
    if tbl is None:
        tr._leaf_counts(op.doc, (), (), leaves)
        return
    items = tbl.pre + tbl.post if op.outcome == "applied" else tbl.rejected
    read = tuple(pt for _v, a, _t in items for pt in tr._collect_patterns(a))
    tr._leaf_counts(op.doc, read, tbl.ignore_patterns, leaves)


def _project_op(op: _Op, tables: dict[str, _OpTable], reject_unmapped: bool, where: str) -> None:
    tbl = tables.get(op.action)
    if op.outcome == "applied":
        groups = (("pre", op.pre, tbl.pre if tbl else ()), ("post", op.post, tbl.post if tbl else ()))
        patterns = tbl.applied_patterns if tbl else ()
    else:
        groups = (("rejected", op.rej, tbl.rejected if tbl else ()),)
        patterns = tbl.rejected_patterns if tbl else ()
    if reject_unmapped and op.doc:  # `{}`: the operation carries neither `args` nor `response`
        unmapped = tr._unmapped_paths(op.doc, patterns)
        if unmapped:
            shown = ", ".join(unmapped[:tr.MAX_REPORTED_UNMAPPED])
            raise tr._StepFailure(
                tr.REASON_UNMAPPED_FIELD,
                f"operation {op.id!r}: JSON value(s) of its args/response read by no `[op.{op.label}]` "
                f"mapping and not in its `ignore`: {shown}",
                unmapped[0],
            )
    work = [tr.MAX_AGGREGATE_STEPS]
    for part, dest, items in groups:
        for var, ast, target in items:
            env = tr._Env(op.doc, None, {}, work)
            dest[var] = tr._guarded(lambda: tr._to_target(tr._eval(ast, env), target, var),
                                    f"operation {op.id!r} [op.{op.label}] {part}.{var}", where)


# ------------------------------------------------------------------ Abstract model
class _Model:
    def __init__(self, spec: bc.Spec, budget: int):
        self.spec = spec
        self.names = tuple(d.name for d in spec.decls)
        self.decls = {d.name: d for d in spec.decls}
        self.user_rules = tuple(spec.rules[structure_audit._domain_expr_count(spec):])
        self.actions = {a.name: a for a in spec.actions}
        self.writes = {a.name: tuple(n for n in self.names if n not in a.frame_vars) for a in spec.actions}
        self.budget_total = budget
        self.budget = [budget]
        self._succ: dict[tuple[str, tuple], list[dict[str, Any]]] = {}

    def tick(self, n: int = 1) -> None:
        self.budget[0] -= n
        if self.budget[0] < 0:
            raise runner.XiryuError(
                f"trace refine --concurrent: linearizability search exceeded {self.budget_total} steps (no verdict)"
            )

    def key(self, s: dict[str, Any]) -> tuple:
        return tuple(s[n] for n in self.names)

    def rules_hold(self, s: dict[str, Any]) -> bool:
        return all(domain_tv._eval_a(r, s, None) for r in self.user_rules)

    def guard(self, act: str, s: dict[str, Any]) -> bool:
        return domain_tv._eval_a(self.actions[act].guard, s, None)

    def fires(self, act: str, s: dict[str, Any], c: dict[str, Any]) -> bool:
        return (self.guard(act, s) and domain_tv._eval_a(self.actions[act].effect, s, c)
                and all(domain_tv._eval_a(t, s, c, action=act) for t in self.spec.transitions))

    def successors(self, act: str, s: dict[str, Any]) -> list[dict[str, Any]]:
        """Every s' with guard(s), effect (with automatic frame), `trans` and assume/rule."""
        ck = (act, self.key(s))
        hit = self._succ.get(ck)
        if hit is not None:
            return hit
        out: list[dict[str, Any]] = []
        if self.guard(act, s):
            written = self.writes[act]
            doms = [[False, True] if self.decls[n].kind == "bool" else list(self.decls[n].values) for n in written]
            total = 1
            for d in doms:
                total *= len(d)
            if total > MAX_SUCCESSOR_ENUM:
                raise runner.XiryuError(
                    f"trace refine --concurrent: action `{act}` writes {len(written)} variables ({total} assignments "
                    f"> {MAX_SUCCESSOR_ENUM}); not supported (no verdict)"
                )
            self.tick(total)
            eff = self.actions[act].effect
            for combo in itertools.product(*doms):
                c = dict(s)
                c.update(zip(written, combo))
                if (domain_tv._eval_a(eff, s, c)
                        and all(domain_tv._eval_a(t, s, c, action=act) for t in self.spec.transitions)
                        and self.rules_hold(c)):
                    out.append(c)
        self._succ[ck] = out
        return out

    def step(self, op: _Op, s: dict[str, Any]) -> list[dict[str, Any]]:
        if op.outcome == "rejected":
            if self.guard(op.action, s) or not _matches(s, op.rej):
                return []
            return [s]
        if not _matches(s, op.pre):
            return []
        return [c for c in self.successors(op.action, s) if _matches(c, op.post)]


def _matches(s: dict[str, Any], cons: dict[str, Any]) -> bool:
    return all(s[k] == v for k, v in cons.items())


def _search_segment(model: _Model, hist: _History, seg: list[int], start: dict[tuple, dict[str, Any]]):
    """Breadth-first over (linearized subset, abstract state), memoised.  Returns (end states,
    parents, deepest reached layer)."""
    k = len(seg)
    ops = [hist.ops[i] for i in seg]
    pred = [0] * k
    for a in range(k):
        for b in range(k):
            if ops[b].end < ops[a].start:
                pred[a] |= 1 << b
    layer: dict[int, dict[tuple, dict[str, Any]]] = {0: dict(start)}
    parents: dict[tuple[int, tuple], tuple[int, tuple, int]] = {}
    for _depth in range(k):
        nxt: dict[int, dict[tuple, dict[str, Any]]] = {}
        for mask, states in layer.items():
            cands = [i for i in range(k) if not (mask >> i) & 1 and pred[i] & ~mask == 0]
            for skey, s in states.items():
                for i in cands:
                    model.tick()
                    for c in model.step(ops[i], s):
                        nm = mask | (1 << i)
                        ckey = model.key(c)
                        bucket = nxt.setdefault(nm, {})
                        if ckey not in bucket:
                            bucket[ckey] = c
                            parents[(nm, ckey)] = (mask, skey, i)
        if not nxt:
            return {}, parents, layer
        layer = nxt
    return layer.get((1 << k) - 1, {}), parents, layer


def _backtrack(parents, mask: int, key: tuple) -> tuple[list[int], list[tuple]]:
    """(segment-local op order, state keys from the segment start to `key`)."""
    order: list[int] = []
    keys = [key]
    while mask:
        pmask, pkey, i = parents[(mask, key)]
        order.append(i)
        keys.append(pkey)
        mask, key = pmask, pkey
    order.reverse()
    keys.reverse()
    return order, keys


# ------------------------------------------------------------------ Independent replay
def replay_linearization(
    model: _Model,
    hist: _History,
    n_events: int,
    snap_images: dict[int, dict[str, Any]],
    order: list[int],
    states: list[dict[str, Any]],
    *,
    check_init: bool,
) -> str | None:
    """Re-check a linearization (global op indices) of the first `n_events` events with the concrete
    evaluator, independently of the search; returns a problem or None."""
    snaps = [ev[1] for ev in hist.events[:n_events] if ev[0] == "snap"]
    included = sorted(i for ev in hist.events[:n_events] if ev[0] == "seg" for i in ev[1])
    if sorted(order) != included or len(set(order)) != len(order):
        return "the order is not a permutation of the operations"
    if len(states) != len(order) + 1:
        return "wrong number of states"
    pos = {op_i: p for p, op_i in enumerate(order)}
    for a in order:
        for b in order:
            if hist.ops[b].end < hist.ops[a].start and pos[b] > pos[a]:
                return f"operation {hist.ops[a].id!r} is placed before {hist.ops[b].id!r}, which ended before it started"
    for s in states:
        if not model.rules_hold(s):
            return "a state violates `assume`/`rule`"
    if check_init and not all(domain_tv._eval_a(e, states[0], None) for e in model.spec.inits):
        return "the first state violates `init`"
    for si in snaps:
        sn = hist.snaps[si]
        before = {i for i in included if hist.ops[i].end < sn.seq}
        p = len(before)
        if set(order[:p]) != before:
            return f"the snapshot at seq {sn.seq} does not split the order"
        if any(states[p][k] != v for k, v in snap_images[si].items()):
            return f"state {p} disagrees with the snapshot at seq {sn.seq}"
    for p, i in enumerate(order, start=1):
        op, s, c = hist.ops[i], states[p - 1], states[p]
        if op.outcome == "rejected":
            if c != s or model.guard(op.action, s) or not _matches(s, op.rej):
                return f"rejected operation {op.id!r} is not admissible"
        elif op.outcome == "applied":
            if not (_matches(s, op.pre) and _matches(c, op.post) and model.fires(op.action, s, c)):
                return f"operation {op.id!r} is not admissible"
        else:
            return f"operation {op.id!r} has outcome {op.outcome!r}"
    return None


# ------------------------------------------------------------------ One history
def _check_history(
    model: _Model,
    spec: bc.Spec,
    obs: tr.ObsConfig,
    tables: dict[str, _OpTable],
    hist: _History,
    *,
    check_init: bool,
    leaves: dict[str, int],
) -> dict[str, Any]:
    names = model.names
    snap_images: dict[int, dict[str, Any]] = {}
    seg_data: list[tuple[int, list[int], dict, dict]] = []  # (event index, ops, start states, parents)
    base = {
        "trace": hist.name,
        "operations": len(hist.ops),
        "snapshots": len(hist.snaps),
        "segments": sum(1 for e in hist.events if e[0] == "seg"),
        "max_concurrency": hist.width,
    }

    def fail(status: str, reason: str, ev_idx: int, detail: str, **diag: Any) -> dict[str, Any]:
        kind, payload = hist.events[ev_idx]
        if kind == "snap":
            where = {"kind": "snapshot", "seq": hist.snaps[payload].seq, "record": hist.snaps[payload].record}
        else:
            ops = [hist.ops[i] for i in payload]
            where = {"kind": "segment", "first_seq": ops[0].start, "last_seq": max(o.end for o in ops),
                     "operations": [o.brief() for o in ops]}
        return {
            **base,
            "_snap_images": snap_images,
            "status": status,
            "reason_code": reason,
            "linearized": False,
            "linearization": None,
            "failed_event": where,
            "failing_prefix_events": ev_idx + 1,
            "diagnostic": {"detail": detail, **diag},
        }

    belief: dict[tuple, dict[str, Any]] | None = None
    for ev_idx, (kind, payload) in enumerate(hist.events):
        if kind == "snap":
            sn = hist.snaps[payload]
            where = f"{hist.name} snapshot seq {sn.seq}"
            try:
                image, _ghost, _rank = tr._project(obs, sn.raw, None, None, where)
            except tr._StepFailure as e:
                return fail("INVALID_TRACE", e.reason, ev_idx, e.detail, item=e.item)
            tr._leaf_counts(sn.raw, obs.read_patterns, obs.ignore_patterns, leaves)
            snap_images[payload] = image
            cands = [c for c in tr._candidates(spec, obs, image) if model.rules_hold(c)]
            if not cands:
                return fail("REFINEMENT_VIOLATED", tr.REASON_ASSUME_VIOLATED, ev_idx,
                            f"no abstract state consistent with the snapshot at seq {sn.seq} satisfies `assume`/`rule`",
                            observed=image)
            ckeys = {model.key(c): c for c in cands}
            if belief is None:
                if check_init:
                    ckeys = {k: c for k, c in ckeys.items() if all(domain_tv._eval_a(e, c, None) for e in spec.inits)}
                    if not ckeys:
                        return fail("REFINEMENT_VIOLATED", tr.REASON_INIT_VIOLATED, ev_idx,
                                    "no abstract state consistent with the first snapshot satisfies `init`",
                                    observed=image)
                belief = ckeys
            else:
                nb = {k: c for k, c in belief.items() if k in ckeys}
                if not nb:
                    prev_kind = hist.events[ev_idx - 1][0]
                    detail = (f"no linearization of the operations before seq {sn.seq} ends in the state of this snapshot"
                              if prev_kind == "seg" else
                              f"the snapshot at seq {sn.seq} differs from the previous one, but no operation lies between them")
                    return fail(STATUS_NON_LINEARIZABLE, REASON_NO_LINEARIZATION, ev_idx, detail, observed=image,
                                reachable_size=len(belief),
                                reachable_sample=tr._sample(list(belief.values())))
                belief = nb
            continue
        seg = payload
        ops = [hist.ops[i] for i in seg]
        err = next((o for o in ops if o.outcome == "error"), None)
        if err is not None:
            return fail("REFINEMENT_VIOLATED", tr.REASON_OUTCOME_ERROR, ev_idx,
                        f"operation {err.id!r} (`{err.label}`) has outcome \"error\" (unexpected implementation failure)")
        for o in ops:
            try:
                _project_op(o, tables, obs.reject_unmapped, f"{hist.name} operation {o.id!r}")
                _op_leaf_counts(o, tables, leaves)
            except tr._StepFailure as e:
                return fail("INVALID_TRACE", e.reason, ev_idx, e.detail, item=e.item)
        assert belief is not None
        start = dict(belief)
        end, parents, last_layer = _search_segment(model, hist, seg, start)
        if not end:
            # Deepest partial linearization: a hint for the agent, never a verdict.
            mask, states = min(last_layer.items(), key=lambda kv: kv[0])  # every mask of a layer has the same size
            skey = sorted(states)[0]
            part, _ = _backtrack(parents, mask, skey)
            stuck = [ops[i].id for i in range(len(ops)) if not (mask >> i) & 1]
            return fail(
                STATUS_NON_LINEARIZABLE, REASON_NO_LINEARIZATION, ev_idx,
                f"no order of the {len(ops)} operation(s) in this segment that respects real time is admissible "
                "for the spec (actions, outcomes and projected arguments/responses)",
                start_belief_size=len(start), start_belief_sample=tr._sample(list(start.values())),
                longest_partial_linearization=[ops[i].id for i in part], not_placeable=stuck,
            )
        seg_data.append((ev_idx, seg, start, parents))
        belief = end

    # A witness linearization, chosen backwards so that the segments' end and start states agree.
    assert belief is not None
    key = sorted(belief)[0]
    order: list[int] = []
    keys: list[tuple] = []
    for ev_idx, seg, start, parents in reversed(seg_data):
        local, seg_keys = _backtrack(parents, (1 << len(seg)) - 1, key)
        order = [seg[i] for i in local] + order
        keys = seg_keys[1:] + keys
        key = seg_keys[0]
    keys = [key] + keys
    states = [dict(zip(names, k)) for k in keys]
    problem = replay_linearization(model, hist, len(hist.events), snap_images, order, states, check_init=check_init)
    if problem is not None:
        raise runner.XiryuError(
            f"trace refine --concurrent: {hist.name}: the found linearization does not replay ({problem}); "
            "internal disagreement, no verdict"
        )
    return {
        **base,
        "_snap_images": snap_images,
        "status": "CONFORMS",
        "reason_code": None,
        "linearized": True,
        "linearization": [hist.ops[i].brief() for i in order],
        "linearization_states": states,
        "replay": "the linearization was re-checked by an independent replay (real-time order, snapshots, actions)",
        "failed_event": None,
        "failing_prefix_events": None,
        "diagnostic": None,
    }


# ------------------------------------------------------------------ Non-linearizability certificate
def history_cnf(
    model: _Model,
    hist: _History,
    n_events: int,
    snap_images: dict[int, dict[str, Any]],
    *,
    check_init: bool,
) -> tuple[bc.CompiledCNF, dict[tuple[int, int], int], list[int]]:
    """CNF satisfiable iff the first `n_events` events have a linearization.

    State variables s_0..s_N (N = operations in the prefix) use the atom layout of the spec; for each
    operation i and admissible position p, x[i][p] says "i is the p-th linearized operation".  Each
    segment's operations take exactly the positions between its two snapshots (a permutation, with
    positions outside [#ops that must precede + 1, k - #ops that must follow] omitted), real-time order
    is kept, x[i][p] implies the action step s_{p-1} -> s_p (guard, effect, `trans`, `pre`/`post`; for a
    rejected operation: guard false and unchanged state, `rejected`), every s_p satisfies the rules,
    s_0 satisfies `init` (unless --no-check-init), and every snapshot fixes its mapped variables."""
    spec = model.spec
    decls = model.decls
    atoms = spec.atoms
    width = len(atoms)
    slot = {a: i for i, a in enumerate(atoms)}
    segs = [ev[1] for ev in hist.events[:n_events] if ev[0] == "seg"]
    n_ops = sum(len(s) for s in segs)
    clauses: list[list[int]] = []

    def var_id(t: int, atom) -> int:
        return t * width + slot[atom] + 1

    def lit_id(t: int, lit) -> int:
        vid = var_id(t + 1 if lit.is_next else t, lit.atom)
        return vid if lit.positive else -vid

    def act_id(t: int, node) -> int:
        raise runner.XiryuError("trace refine --concurrent: action reference in a step formula (no verdict)")

    emitter = bc._CNFEmitter((n_ops + 1) * width + 1, lit_id, act_id, clauses)

    def assert_ast(ast, t: int, guards: list[int] | None = None) -> None:
        emitter.emit_implies(list(guards or []), bc._to_nnf(ast, False), t)

    def value_lit(t: int, var: str, val: Any) -> int:
        if decls[var].kind == "bool":
            vid = var_id(t, (var, None))
            return vid if val else -vid
        return var_id(t, (var, val))

    def check_size() -> None:
        if len(clauses) > MAX_CERT_CLAUSES:
            raise runner.XiryuError(
                f"trace refine --concurrent: certificate CNF exceeds {MAX_CERT_CLAUSES} clauses; no certificate"
            )

    for t in range(n_ops + 1):
        for d in spec.decls:
            if d.kind == "bool":
                continue
            ids = [var_id(t, (d.name, v)) for v in d.values]
            clauses.append(list(ids))
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    clauses.append([-ids[i], -ids[j]])
        for r in spec.rules:
            assert_ast(r, t)
        check_size()
    if check_init:
        for e in spec.inits:
            assert_ast(e, 0)
    same = bc._make_unchanged(list(model.names), decls)
    xvar: dict[tuple[int, int], int] = {}
    offset = 0
    for kind, payload in hist.events[:n_events]:
        if kind == "snap":
            for var, val in snap_images[payload].items():
                clauses.append([value_lit(offset, var, val)])
            continue
        seg = payload
        k = len(seg)
        ops = [hist.ops[i] for i in seg]
        npred = [sum(1 for b in ops if b.end < a.start) for a in ops]
        nsucc = [sum(1 for b in ops if a.end < b.start) for a in ops]
        rng = [range(offset + 1 + npred[a], offset + k - nsucc[a] + 1) for a in range(k)]
        for a in range(k):
            for p in rng[a]:
                xvar[(seg[a], p)] = emitter.fresh()
        for a in range(k):  # each operation exactly one position
            ids = [xvar[(seg[a], p)] for p in rng[a]]
            clauses.append(ids)
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    clauses.append([-ids[i], -ids[j]])
        for p in range(offset + 1, offset + k + 1):  # each position exactly one operation
            ids = [xvar[(seg[a], p)] for a in range(k) if p in rng[a]]
            clauses.append(ids)
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    clauses.append([-ids[i], -ids[j]])
        for a in range(k):  # real time: b ended before a started => pos(b) < pos(a)
            for b in range(k):
                if ops[b].end < ops[a].start:
                    for p in rng[a]:
                        for q in rng[b]:
                            if q >= p:
                                clauses.append([-xvar[(seg[a], p)], -xvar[(seg[b], q)]])
        check_size()
        for a in range(k):
            op = ops[a]
            act = model.actions[op.action]
            for p in rng[a]:
                x = xvar[(seg[a], p)]
                if op.outcome == "rejected":
                    assert_ast(bc._make_and((bc._neg_ast(act.guard), same)), p - 1, [-x])
                    for var, val in op.rej.items():
                        clauses.append([-x, value_lit(p - 1, var, val)])
                else:
                    assert_ast(bc._make_and((act.guard, act.effect, *spec.transitions)), p - 1, [-x])
                    for var, val in op.pre.items():
                        clauses.append([-x, value_lit(p - 1, var, val)])
                    for var, val in op.post.items():
                        clauses.append([-x, value_lit(p, var, val)])
            check_size()
        offset += k
    order_ops = [i for s in segs for i in s]
    compiled = bc.CompiledCNF(steps=n_ops, decls=spec.decls, atoms=atoms, num_vars=emitter.next_id - 1, clauses=clauses)
    return compiled, xvar, order_ops


def _solve_model(compiled: bc.CompiledCNF) -> dict[int, bool]:
    """A validated model of a CNF that must be satisfiable (the cross-check); anything else exits 2."""
    data = runner._dimacs(compiled)
    with runner._private_dir() as tmp:
        cnf_path = tmp / "problem.cnf"
        cnf_path.write_bytes(data)
        code, out, err = runner._run_tool([runner.find_cadical(), str(cnf_path)], "CaDiCaL", runner.SolverError)
    if code == 20:
        raise runner.XiryuError(
            "trace refine --concurrent: the linearizable prefix encodes as UNSAT "
            "(encoder/checker disagreement; no certificate)"
        )
    if code != 10:
        msg = runner._last_line(err, out)
        raise runner.SolverError(f"CaDiCaL exited with code {code}" + (f": {msg}" if msg else ""))
    return runner._validated_model(out, compiled)


def certify_non_linearizable(
    model: _Model,
    hist: _History,
    result: dict[str, Any],
    *,
    check_init: bool,
    out_dir: Path,
    stem: str,
) -> dict[str, Any]:
    reason = result["reason_code"]
    if result["status"] not in ("REFINEMENT_VIOLATED", STATUS_NON_LINEARIZABLE) or reason not in CERT_REASONS:
        return {"status": "NOT_APPLICABLE", "detail": f"no linearizability certificate for {reason or result['status']}"}
    snap_images = result["_snap_images"]
    n_events = result["failing_prefix_events"]
    cross_check = "none (the failing event is the first snapshot)"
    if n_events >= 2:
        shorter, xvar, ops_in = history_cnf(model, hist, n_events - 1, snap_images, check_init=check_init)
        assignment = _solve_model(shorter)
        states = [shorter.decode_state(assignment, t) for t in range(shorter.steps + 1)]
        order: list[int | None] = [None] * shorter.steps
        for (i, p), v in xvar.items():
            if assignment[v]:
                if order[p - 1] is not None:
                    raise runner.XiryuError("trace refine --concurrent: certificate cross-check model places two operations at one position")
                order[p - 1] = i
        if any(o is None for o in order):
            raise runner.XiryuError("trace refine --concurrent: certificate cross-check model leaves a position empty")
        problem = replay_linearization(model, hist, n_events - 1, snap_images, order, states, check_init=check_init)
        if problem is not None:
            raise runner.XiryuError(f"trace refine --concurrent: certificate cross-check replay failed ({problem}); no certificate")
        cross_check = (f"the prefix of {n_events - 1} event(s) is satisfiable and its model replays as a linearization")
    compiled, _xvar, _ops = history_cnf(model, hist, n_events, snap_images, check_init=check_init)
    data, proof = tr._certify_unsat(compiled)
    cnf_path = out_dir / f"{stem}.cnf"
    drat_path = out_dir / f"{stem}.drat"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        cnf_path.write_bytes(data)
        drat_path.write_bytes(proof)
    except OSError as e:
        raise runner.XiryuError(f"cannot write certificate to {out_dir}: {e.strerror or e}") from e
    return {
        "status": "KERNEL_ACCEPTED",
        "claim": (f"no linearization of the first {n_events} event(s) of the history exists "
                  "(UNSAT of the history encoding; DRAT proof accepted by xiryu-kernel)"),
        "cnf": str(cnf_path),
        "drat": str(drat_path),
        "prefix_events": n_events,
        "num_vars": compiled.num_vars,
        "num_clauses": len(compiled.clauses),
        "cross_check": cross_check,
        "trusted": "xiryu-kernel (DRAT check); the CNF encoding and projection are untrusted Python",
    }


# ------------------------------------------------------------------ Driver / report
def check_concurrent_traces(
    spec_text: str,
    obs_text: str,
    traces: list[tuple[str, str]],
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    obs_name: str = "obs",
    jsonl: bool = False,
    check_init: bool = True,
    require_action_coverage: bool = False,
    certificate_dir: Path | None = None,
    strict_obs: bool = False,
    work_budget: int = MAX_LIN_WORK,
) -> dict[str, Any]:
    if not traces:
        raise runner.XiryuError("trace refine needs at least one trace")
    import annotation_reader

    spec = tr._load_spec(spec_text, base_dir, source_name, "trace refine --concurrent")  # Issue #119: serial only
    annotation_reader.read_xry_annotations(spec_text, base_dir=base_dir, source_name=source_name)
    tr._assert_no_action_refs(spec)
    if not spec.actions:
        raise runner.XiryuError("trace refine --concurrent: the spec declares no actions (operations name actions)")
    obs = tr.load_obs(obs_text, spec, obs_name, extra_keys=frozenset({"op"}))
    for what, present in (("partition_by", obs.partition_by is not None), ("ghost variables", bool(obs.ghosts)),
                          ("rank", obs.rank is not None)):
        if present:
            raise tr.ObsError(f"{obs_name}: {what} is not supported with --concurrent (no verdict)")
    tables, op_audit = load_op_tables(obs.extra.get("op", {}), spec, obs_name)
    findings = list(obs.audit) + op_audit
    if strict_obs:
        bad = [f for f in findings if f["severity"] == "warning"]
        if bad:
            raise tr.ObsError(f"{obs_name}: rejected by --strict-obs: " + "; ".join(f"{f['code']}: {f['detail']}" for f in bad))
    hists = [build_history(parse_history(text, name, jsonl=jsonl), name, spec) for name, text in traces]
    leaves = {"read": 0, "ignored": 0, "unmapped": 0}
    results = []
    for h in hists:
        model = _Model(spec, work_budget)
        res = _check_history(model, spec, obs, tables, h, check_init=check_init, leaves=leaves)
        res["_model"] = model
        res["search_steps"] = model.budget_total - model.budget[0]
        results.append(res)
    n_static = len(findings)
    if leaves["ignored"] > leaves["read"]:
        findings.append({"code": "EXCESSIVE_IGNORE", "severity": "warning",
                         "detail": f"{leaves['ignored']} JSON leaf values were covered only by `ignore`, "
                                   f"more than the {leaves['read']} read by a mapping"})
    if strict_obs:
        bad = [f for f in findings[n_static:] if f["severity"] == "warning"]
        if bad:
            raise runner.XiryuError(f"{obs_name}: rejected by --strict-obs: " + "; ".join(f"{f['code']}: {f['detail']}" for f in bad))

    if certificate_dir is not None:
        for i, (res, h) in enumerate(zip(results, hists)):
            if res["status"] != "CONFORMS" and res["status"] != "INVALID_TRACE":
                res["certificate"] = certify_non_linearizable(res["_model"], h, res, check_init=check_init,
                                                              out_dir=certificate_dir, stem=f"trace{i}")

    action_names = [a.name for a in spec.actions]
    covered: set[str] = set()
    rejected_acts: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    applied_ops = rejected_ops = 0
    max_depth = 0
    for res, h in zip(results, hists):
        if res["status"] != "CONFORMS":
            continue
        depth = 0
        for o in h.ops:
            if o.outcome == "applied":
                covered.add(o.action)
                applied_ops += 1
                depth += 1
            elif o.outcome == "rejected":
                rejected_acts.add(o.action)
                rejected_ops += 1
        max_depth = max(max_depth, depth)
        for a, b in itertools.combinations(h.ops, 2):
            if not (a.end < b.start or b.end < a.start):
                pairs.add(tuple(sorted((a.action, b.action))))
    uncovered = [a for a in action_names if a not in covered]
    coverage = {
        "actions_total": len(action_names),
        "actions_covered": [a for a in action_names if a in covered],
        "actions_uncovered": uncovered,
        "applied_operations": applied_ops,
        "rejected_operations": rejected_ops,
        "actions_rejected": [a for a in action_names if a in rejected_acts],
        "overlapping_action_pairs": [f"{a} || {b}" for a, b in sorted(pairs)],
        "counted_over": ("histories that are linearizable (CONFORMS); an action counts as covered when one of its "
                         "operations was applied; overlapping pairs are operations whose intervals overlap"),
    }
    warnings = [f"{f['code']}: {f['detail']}" for f in findings if f["severity"] == "warning"]
    premises: dict[str, Any] = {
        "spec_mode": spec.mode,
        "spec_steps": spec.steps,
        "spec_properties": ("not checked by trace refine: the spec's forbid/invariant carry over to the implementation "
                            "only if `xiryu check` on this spec returns VERIFIED (refinement transitivity)"),
        "max_abstract_depth_upper_bound": max_depth,
        "properties_checked_on_traces": False,
    }
    if not check_init:
        premises["depth_note"] = "--no-check-init: histories may start in a non-initial state, so the depth says nothing about the bmc bound"
        warnings.append("UNCHECKED_START: --no-check-init; the histories are not established as runs from `init`, "
                        "so the spec's verified properties (and its bmc bound) do not transfer to them")
    elif spec.mode == "bmc" and max_depth > spec.steps:
        warnings.append(
            f"BMC_BOUND_EXCEEDED: a history applies up to {max_depth} operations, more than the spec's `steps "
            f"{spec.steps}`; a bmc VERIFIED result does not cover the states after step {spec.steps}"
        )
    for res in results:
        for key in ("_snap_images", "_model"):
            res.pop(key, None)
    statuses = [r["status"] for r in results]
    if "INVALID_TRACE" in statuses:
        status, code = "INVALID_TRACE", 5
    elif "REFINEMENT_VIOLATED" in statuses:
        status, code = "REFINEMENT_VIOLATED", 1
    elif STATUS_NON_LINEARIZABLE in statuses:
        status, code = STATUS_NON_LINEARIZABLE, 1
    elif require_action_coverage and uncovered:
        status, code = "COVERAGE_INSUFFICIENT", 3
    else:
        status, code = "CONFORMS", 0
    n_ops = sum(r["operations"] for r in results)
    return {
        "schema": tr.SCHEMA_VERSION,
        "mode": "concurrent",
        "status": status,
        "exit_code": code,
        "linearizability": "linearized" if status in ("CONFORMS", "COVERAGE_INSUFFICIENT") else None,
        "assurance": "dynamic linearizability of the observed concurrent histories only; not a proof",
        "check_init": bool(check_init),
        "hidden": list(obs.hidden),
        "require_action_coverage": bool(require_action_coverage),
        "limits": {"max_concurrency": MAX_CONCURRENCY, "work_budget": work_budget,
                   "max_successor_assignments": MAX_SUCCESSOR_ENUM},
        "assurance_warnings": warnings,
        "premises": premises,
        "obs_audit": {"findings": findings, "leaf_values": leaves, "strict": bool(strict_obs)},
        "coverage": coverage,
        "traces": results,
        "scope": (f"{len(results)} observed concurrent histor{'y' if len(results) == 1 else 'ies'} ({n_ops} operations) "
                  "through the obs.toml projection, not a proof about other runs or interleavings"),
        "unmodeled": ("interleavings not observed in these histories, implementation steps not recorded as operations, "
                      "state not read by obs.toml, the spec's own properties (see premises)"),
    }


def format_text_report(report: dict[str, Any]) -> str:
    traces = report["traces"]
    lines = [
        f"[trace] Result: {report['status']}" + (" (linearized)" if report["status"] == "CONFORMS" else ""),
        "[trace] Detail: concurrent trace refinement (linearizability; "
        f"{len(traces)} histor{'y' if len(traces) == 1 else 'ies'}; dynamic conformance, not a proof), "
        f"check_init={'true' if report['check_init'] else 'false'}, hidden={','.join(report['hidden']) or '-'}",
    ]
    cov = report["coverage"]
    line = f"[trace] Action coverage: {len(cov['actions_covered'])}/{cov['actions_total']}"
    if cov["actions_uncovered"]:
        line += f" (uncovered: {', '.join(cov['actions_uncovered'])})"
    line += f", applied={cov['applied_operations']}, rejected={cov['rejected_operations']}"
    lines.append(line)
    lines.append("[trace] Overlapping action pairs: " + (", ".join(cov["overlapping_action_pairs"]) or "none"))
    prem = report["premises"]
    lines.append(f"[trace] Premise: {prem['spec_properties']} (mode {prem['spec_mode']}, steps {prem['spec_steps']}; "
                 f"linearizable histories apply <= {prem['max_abstract_depth_upper_bound']} operations)")
    for w in report["assurance_warnings"]:
        lines.append(f"[trace] Assurance warning: {domain_tv.printable(w)}")
    for r in traces:
        nm = domain_tv.printable(r["trace"])
        shape = f"{r['operations']} operations, {r['snapshots']} snapshots, max concurrency {r['max_concurrency']}"
        if r["status"] == "CONFORMS":
            order = " < ".join(domain_tv.printable(o["id"]) for o in r["linearization"])
            lines.append(f"[trace] {nm}: CONFORMS (linearized; {shape}): {order or '-'}")
            continue
        fe = r["failed_event"]
        at = (f"snapshot seq {fe['seq']}" if fe["kind"] == "snapshot"
              else f"segment seq {fe['first_seq']}..{fe['last_seq']}")
        lines.append(f"[trace] {nm}: {r['status']} ({r['reason_code']}) at {at}: {domain_tv.printable(r['diagnostic']['detail'])}")
        diag = r["diagnostic"]
        if diag.get("longest_partial_linearization") is not None:
            lines.append("[trace]   longest admissible prefix: "
                         + (" < ".join(domain_tv.printable(x) for x in diag["longest_partial_linearization"]) or "-")
                         + "; not placeable after it: " + ", ".join(domain_tv.printable(x) for x in diag["not_placeable"]))
        if diag.get("observed") is not None:
            lines.append(f"[trace]   observed abstract: {json.dumps(diag['observed'], sort_keys=True, default=str)}")
        cert = r.get("certificate")
        if cert is not None:
            if cert["status"] == "KERNEL_ACCEPTED":
                lines.append(f"[trace]   certificate: KERNEL_ACCEPTED {domain_tv.printable(cert['cnf'])} "
                             f"{domain_tv.printable(cert['drat'])} (prefix of {cert['prefix_events']} events)")
            else:
                lines.append(f"[trace]   certificate: {cert['status']} ({cert['detail']})")
    return "\n".join(lines) + "\n"

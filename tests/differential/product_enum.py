"""Explicit-state enumeration of the PRODUCT's expanded Spec (design 7.2 item 1).

The Rust parser (xiryu-forge-rs/src/xry_parser.rs) expands maps into plain variables. This module does
not read that expansion code: it takes the already built Spec object of `parse_spec(text)` and
evaluates its AST nodes generically, by class name and dataclass fields only:

  BoolConst(value)                       LitNode(positive, is_next, atom=(name, value | None))
  ActionTaken(positive, name)            NotNode(sub)   AndNode(items)   OrNode(items)
  ImpNode(lhs, rhs)                      IffNode(lhs, rhs, negated)

Spec fields used: decls (Decl(name, kind in bool/enum/int, values)), inits, rules, transitions,
actions (.name, .guard, .effect with the automatic frame already conjoined), forbids,
eventuallies, always_eventuallies (pairs), justices, compassions (pairs), mode, steps, and
public_names (dict internal name -> public name; a name absent from it is already public).

The result is a reference.Exploration over the same state space convention as
reference.explore(), so the two can be compared field by field. Any node class not listed
above raises TypeError (a new node kind must be added here deliberately, not guessed).
"""
from __future__ import annotations

import dataclasses
import itertools
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import reference as ref  # noqa: E402

_PROBE = "mode bmc\nsteps 1\nmap probe_m : a | b -> bool\nforbid probe_m[a]\n"


def unavailable_reason(compiler) -> str | None:
    """None if `compiler` (a bmc_compiler module) parses a map spec into a Spec that carries
    `public_names`; otherwise the reason (used as the unittest skip message)."""
    try:
        sp = compiler.parse_spec(_PROBE)
    except Exception as e:  # noqa: BLE001
        return f"product does not accept map specs yet ({type(e).__name__}: {str(e)[:120]})"
    if not hasattr(sp, "public_names"):
        return "product Spec has no `public_names` (issue #119 product side not merged yet)"
    return None


def _ev(node, c, n, act):
    cls = type(node).__name__
    if cls == "BoolConst":
        return bool(getattr(node, dataclasses.fields(node)[0].name))
    if cls == "LitNode":
        name, val = node.atom
        st = n if node.is_next else c
        v = bool(st[name]) if val is None else st[name] == val
        return v if node.positive else not v
    if cls == "ActionTaken":
        v = act == node.name
        return v if node.positive else not v
    if cls == "NotNode":
        return not _ev(node.sub, c, n, act)
    if cls == "AndNode":
        return all(_ev(x, c, n, act) for x in node.items)
    if cls == "OrNode":
        return any(_ev(x, c, n, act) for x in node.items)
    if cls == "ImpNode":
        return (not _ev(node.lhs, c, n, act)) or _ev(node.rhs, c, n, act)
    if cls == "IffNode":
        r = _ev(node.lhs, c, n, act) == _ev(node.rhs, c, n, act)
        return (not r) if node.negated else r
    raise TypeError(f"product_enum: unknown product AST node {cls}")


def _pred(node) -> ref.Pred:
    return ref.Pred(lambda c, n, a=None, _node=node: _ev(_node, c, n, a))


def product_model(psp):
    """reference.Model over the state graph of the product Spec `psp` (states are dicts keyed by
    the product's internal names)."""
    decls = list(psp.decls)
    doms = []
    for d in decls:
        if d.kind == "bool":
            doms.append((False, True))
        elif d.kind in ("enum", "int"):
            doms.append(tuple(d.values))
        else:
            raise TypeError(f"product_enum: unknown Decl kind {d.kind!r}")
    names = [d.name for d in decls]
    states = [dict(zip(names, vals)) for vals in itertools.product(*doms)]
    valid = [i for i, s in enumerate(states) if all(_ev(r, s, s, None) for r in psp.rules)]
    init = [i for i in valid if all(_ev(e, states[i], states[i], None) for e in psp.inits)]
    edges: list[list] = [[] for _ in states]
    for i in valid:
        si = states[i]
        for j in valid:
            sj = states[j]
            if psp.actions:
                for a in psp.actions:
                    if (_ev(a.guard, si, si, None) and _ev(a.effect, si, sj, a.name)
                            and all(_ev(t, si, sj, a.name) for t in psp.transitions)):
                        edges[i].append((a.name, j))
            elif all(_ev(t, si, sj, None) for t in psp.transitions):
                edges[i].append((None, j))
    shim = ref.Spec(mode=psp.mode, steps=psp.steps)
    shim.forbids = [_pred(f) for f in psp.forbids]
    shim.eventually = [_pred(e) for e in psp.eventuallies]
    shim.always_eventually = [(_pred(a), _pred(b)) for a, b in psp.always_eventuallies]
    shim.justices = [_pred(j) for j in psp.justices]
    shim.compassions = [(_pred(e), _pred(t)) for e, t in psp.compassions]
    return ref.Model.from_graph(shim, states, valid, init, edges)


def explore_product(text: str, compiler, space: str = "full", base_dir: Path | None = None) -> ref.Exploration:
    """reference.Exploration of the product's expansion of `text` (public names via
    Spec.public_names)."""
    psp = compiler.parse_spec(text, base_dir=base_dir) if base_dir is not None else compiler.parse_spec(text)
    pn = dict(getattr(psp, "public_names", None) or {})  # a spec without maps has no renaming
    model = product_model(psp)
    kinds = {d.name: d.kind for d in psp.decls}

    def pub_state(i):
        s = model.states[i]
        out = {}
        for name, v in s.items():
            if kinds[name] == "bool":
                v = bool(v)
            out[pn.get(name, name)] = v
        return ref.freeze(out)

    def pub_label(lbl):
        return None if lbl is None else pn.get(lbl, lbl)

    return ref.explore_model(model, pub_state, pub_label, space)


def compare(expected: ref.Exploration, actual: ref.Exploration) -> list[str]:
    """Differences between the reference's expectation and the product's expansion (empty list:
    equal). Justice / compassion edge sets are compared as multisets (line order of mixed
    fair / weak_fair / strong_fair lines is not part of the contract)."""
    import collections

    diffs = []

    def show(xs, k=3):
        return sorted(xs, key=repr)[:k]

    for fld in ("states", "inits", "transitions"):
        e, a = getattr(expected, fld), getattr(actual, fld)
        if e != a:
            diffs.append(f"{fld}: missing in product {show(e - a)} ({len(e - a)}), "
                         f"extra in product {show(a - e)} ({len(a - e)})")
    if expected.verdicts != actual.verdicts:
        diffs.append(f"verdicts: reference {expected.verdicts} product {actual.verdicts}")
    if expected.properties != actual.properties:
        diffs.append(f"properties: reference {expected.properties} product {actual.properties}")
    if expected.property_states != actual.property_states:
        diffs.append("property_states differ")
    if collections.Counter(expected.justice_edges) != collections.Counter(actual.justice_edges):
        diffs.append("justice edge sets differ")
    if collections.Counter(expected.compassion_edges) != collections.Counter(actual.compassion_edges):
        diffs.append("compassion edge sets differ")
    return diffs

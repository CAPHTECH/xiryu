"""Fault-injection suite for calibrating the `approval_flow` acceptance gate."""
from __future__ import annotations

import re


def _fault_d1_multi_clear_first_only(xry_text: str) -> str:
    """Output transform (D1): on each `action` effect, drop 2nd+ `and not next.flg_<X>`."""
    out_lines: list[str] = []
    for line in xry_text.splitlines():
        if line.startswith("action ") and " => " in line:
            head, eff = line.split(" => ", 1)
            parts = eff.split(" and ")
            kept: list[str] = []
            seen_clear = False
            for p in parts:
                if p.startswith("not next.flg_"):
                    if not seen_clear:
                        kept.append(p)
                        seen_clear = True
                else:
                    kept.append(p)
            out_lines.append(f"{head} => " + " and ".join(kept))
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + "\n"


def _fault_d2_rb_flag_skip_initial(xry_text: str) -> str:
    """Output transform (D2): guard `forbid flg_X and not flg_Y` with `and not wf_state==st_<INIT>`."""
    lines = xry_text.splitlines()
    init_st = None
    for line in lines:
        if line.startswith("init wf_state==st_"):
            init_st = line[len("init wf_state=="):].strip()
            break
    if init_st is None:
        return xry_text
    rb_pat = re.compile(r"^forbid flg_[A-Za-z0-9_]+ and not flg_[A-Za-z0-9_]+$")
    out_lines = [
        (f"{line} and not wf_state=={init_st}" if rb_pat.fullmatch(line) else line)
        for line in lines
    ]
    return "\n".join(out_lines) + "\n"


FAULTS: dict[str, tuple[str, list[tuple[str, str]] | object]] = {
    "F1-drop-when-guard": (
        "omits `when` guard clauses from generated actions",
        [
            (
                "            if tr.guard:\n                guard_parts.extend(_xry_atom(a) for a in tr.guard)",
                "            if False:\n                pass",
            )
        ],
    ),
    "F2-drop-deny-role": (
        "ignores `deny <role> <transition>` RBAC restrictions",
        [
            (
                '            if (tr.role, tr.name) in denied_pairs:\n                lines.append(f"action act_{tr.name}: false => true")\n                continue',
                "            if False:\n                pass",
            )
        ],
    ),
    "F3-drop-set-flag": (
        "omits `set` flag effects from actions",
        [
            (
                '            for f in tr.sets:\n                eff_parts.append(f"next.flg_{f}")',
                "            for f in tr.sets:\n                pass",
            )
        ],
    ),
    "F4-drop-clear-flag": (
        "omits `clear` flag effects from actions",
        [
            (
                '            for f in tr.clears:\n                eff_parts.append(f"not next.flg_{f}")',
                "            for f in tr.clears:\n                pass",
            )
        ],
    ),
    "F5-inc-no-add": (
        "leaves `inc <counter>` counter unchanged instead of adding 1",
        [
            (
                '            for c in tr.incs:\n                eff_parts.append(f"next.cnt_{c} == cnt_{c} + 1")',
                '            for c in tr.incs:\n                eff_parts.append(f"next.cnt_{c} == cnt_{c}")',
            )
        ],
    ),
    "F6-flip-require-before": (
        "inverts `require_before` polarity (forbids having the required flag instead of lacking it)",
        [
            (
                '    for kind, target, req_flag in spec.require_befores:\n'
                '        lhs = f"wf_state==st_{target}" if kind == "state" else f"flg_{target}"\n'
                '        lines.append(f"forbid {lhs} and not flg_{req_flag}")',
                '    for kind, target, req_flag in spec.require_befores:\n'
                '        lhs = f"wf_state==st_{target}" if kind == "state" else f"flg_{target}"\n'
                '        lines.append(f"forbid {lhs} and flg_{req_flag}")',
            )
        ],
    ),
    "F7-cmp-lt-to-le": (
        "weakens `<` counter comparison in guards to `<=`",
        [
            (
                '    op_str = atom.op\n    return f"cnt_{atom.name} {op_str} {atom.rhs}"',
                '    op_str = "<=" if atom.op == "<" else atom.op\n    return f"cnt_{atom.name} {op_str} {atom.rhs}"',
            )
        ],
    ),
    "F8-horizon-short": (
        "lowers `horizon` to `horizon - 1` steps",
        [
            (
                '        f"steps {spec.horizon}",',
                '        f"steps {max(0, spec.horizon - 1)}",',
            )
        ],
    ),
    "F9-horizon-cap6": (
        "caps `horizon` at `min(horizon, 6)`",
        [
            (
                '        f"steps {spec.horizon}",',
                '        f"steps {min(spec.horizon, 6)}",',
            )
        ],
    ),
    "F10-deny-ignores-role": (
        "disables transition whenever any role is denied on that transition name",
        [
            (
                "            if (tr.role, tr.name) in denied_pairs:",
                "            if any(tn == tr.name for _, tn in denied_pairs):",
            )
        ],
    ),
    "F11-assume-init-only": (
        "enforces `assume` only at step 0 (`init`) instead of every step (`rule`)",
        [
            (
                '        lines.append(f"rule {_xry_guard(ag)}")',
                '        lines.append(f"init {_xry_guard(ag)}")',
            )
        ],
    ),
    "F12-multi-inc-first-only": (
        "drops all counters after the first in multi-item `inc c1, c2`",
        [
            (
                "            for c in tr.incs:\n                cmax",
                "            for c in tr.incs[:1]:\n                cmax",
            ),
            (
                "            for c in tr.incs:\n                eff_parts",
                "            for c in tr.incs[:1]:\n                eff_parts",
            ),
        ],
    ),
    "F13-require-before-dedup-per-target": (
        "keeps only one `require_before` constraint per target",
        [
            (
                "    for kind, target, req_flag in spec.require_befores:",
                "    for kind, target, req_flag in {(k, t): (k, t, r) for k, t, r in spec.require_befores}.values():",
            )
        ],
    ),
    "F14-forbid-guard-first-atom-only": (
        "drops all guard atoms after the first in `forbid_state` / `forbid_flag`",
        [
            (
                '            lines.append(f"forbid wf_state==st_{st} and ({_xry_guard(g)})")',
                '            lines.append(f"forbid wf_state==st_{st} and ({_xry_guard(g[:1])})")',
            ),
            (
                '            lines.append(f"forbid flg_{fl} and ({_xry_guard(g)})")',
                '            lines.append(f"forbid flg_{fl} and ({_xry_guard(g[:1])})")',
            ),
        ],
    ),
    "F15-drop-single-reset": (
        "ignores the first counter in `reset` clauses (`tr.resets[1:]`)",
        [
            (
                '            for c in tr.resets:\n                eff_parts.append(f"next.cnt_{c} == 0")',
                '            for c in tr.resets[1:]:\n                eff_parts.append(f"next.cnt_{c} == 0")',
            )
        ],
    ),
    "F16-reset-weak-le1": (
        "weakens `reset` post-value from `== 0` to `<= 1`",
        [
            (
                '                eff_parts.append(f"next.cnt_{c} == 0")',
                '                eff_parts.append(f"next.cnt_{c} <= 1")',
            )
        ],
    ),
    "F17-d1-multi-clear-first-only": (
        "output transform (D1): drops 2nd+ cleared flags in `action` `.xry` effects",
        _fault_d1_multi_clear_first_only,
    ),
    "F18-d2-rb-flag-skip-initial": (
        "output transform (D2): skips `require_before flag:` check while in initial state",
        _fault_d2_rb_flag_skip_initial,
    ),
    "F19-user-first-role-only": (
        "drops secondary roles declared for a `user` (`uroles[:1]`)",
        [
            (
                "            user_roles[uname] = tuple(uroles)",
                "            user_roles[uname] = tuple(uroles[:1])",
            )
        ],
    ),
    "F20-drop-record-effect": (
        "omits `record` actor-tracking updates in user-mode actions",
        [
            (
                '            for us in tr.records:\n                ue.append(f"next.rec_{us}==u_{u}")',
                "            for us in tr.records:\n                pass",
            )
        ],
    ),
    "F21-drop-clear-record": (
        "omits `clear_record` slot resets in user-mode actions",
        [
            (
                '            for us in tr.clear_records:\n                ue.append(f"next.rec_{us}==u_none")',
                "            for us in tr.clear_records:\n                pass",
            )
        ],
    ),
    "F22-drop-actor-sod-guard": (
        "treats `actor ==/!= <slot>` separation-of-duties guards as always true",
        [
            (
                '    if atom.kind == "actor_cmp":\n        assert actor is not None\n        return f"rec_{atom.name} {atom.op} u_{actor}"',
                '    if atom.kind == "actor_cmp":\n        return "true"',
            )
        ],
    ),
    "F23-drop-has-role-negation": (
        "drops `!` negation on `!<slot> has_role <role>` guards",
        [
            (
                '        if atom.negated:\n            return "(" + " and ".join(f"rec_{atom.name}!=u_{u}" for u in atom.choices) + ")"',
                '        if atom.negated:\n            return "(" + " or ".join(f"rec_{atom.name}==u_{u}" for u in atom.choices) + ")"',
            )
        ],
    ),
    "F24-drop-separate-prop": (
        "omits `separate <s1> <s2>` separation-of-duties properties",
        [
            (
                '    for s1, s2 in spec.separates:\n        disj = " or ".join(f"(rec_{s1}==u_{u} and rec_{s2}==u_{u})" for u in spec.users)\n        lines.append(f"forbid {disj}")',
                "    for s1, s2 in spec.separates:\n        pass",
            )
        ],
    ),
    "F25-deny-user-ignored": (
        "ignores `deny <user> <transition>` user-specific blocks in user mode",
        [
            (
                "            if (u, tr.name) in denied_pairs or any((r, tr.name) in denied_pairs for r in uroles):",
                "            if any((r, tr.name) in denied_pairs for r in uroles):",
            )
        ],
    ),
}

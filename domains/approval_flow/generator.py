"""Deterministic random `.aflow` generator for differential gate testing."""
from __future__ import annotations

import hashlib
import random


def _rng_for(seed: int, index: int) -> random.Random:
    digest = hashlib.sha256(f"approval_flow:{seed}:{index}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _rand_guard_atom(rng: random.Random, flags: list[str], counters: list[tuple[str, int]]) -> str:
    if counters and rng.random() < 0.45:
        cname, cmax = rng.choice(counters)
        op = rng.choice(["<", "<=", "==", "!=", ">", ">="])
        rhs = rng.randint(0, cmax)
        return f"{cname} {op} {rhs}"
    fl = rng.choice(flags)
    return f"!{fl}" if rng.random() < 0.4 else fl


def generate(seed: int, index: int) -> tuple[str, dict]:
    """Deterministically generate `(aflow_text, meta)` for `(seed, index)`."""
    rng = _rng_for(seed, index)

    # Periodic invalid/vacuous probes so error handling and vacuity checks stay tested.
    mod = index % 20
    if mod == 17:
        # Invalid spec: undeclared flag in `when` or `set`+`clear` collision
        if index % 40 == 17:
            text = "\n".join(
                [
                    "horizon 2",
                    "states s0, s1",
                    "initial s0",
                    "roles clerk",
                    "flags ok",
                    "transition t0: s0 -> s1 by clerk when missing_flag",
                    "forbid_state s1",
                ]
            ) + "\n"
        else:
            text = "\n".join(
                [
                    "horizon 2",
                    "states s0, s1",
                    "initial s0",
                    "roles clerk",
                    "flags ok",
                    "transition t0: s0 -> s1 by clerk set ok clear ok",
                    "forbid_state s1",
                ]
            ) + "\n"
        return text, {"kind": "invalid"}

    if mod == 19:
        # Vacuous spec: contradicts initial flags or initial counter=0
        cmax = rng.randint(2, 4)
        cond = f"cnt >= {rng.randint(1, cmax)}" if rng.random() < 0.5 else "approved"
        text = "\n".join(
            [
                f"horizon {rng.randint(2, 4)}",
                "states draft, paid",
                "initial draft",
                "roles clerk",
                "flags approved",
                f"counter cnt {cmax}",
                f"assume {cond}",
                "transition pay: draft -> paid by clerk",
                "forbid_state paid",
            ]
        ) + "\n"
        return text, {"kind": "vacuous"}

    # Targeted boundary pattern every 10th index so exact-horizon / clear / cmp / inc / deny stay hit.
    if mod in (2, 7):
        horizon = rng.randint(3, 5)
        n_states = horizon + 1
        states = [f"s{i}" for i in range(n_states)]
        cmax = max(3, horizon)
        lines = [
            f"horizon {horizon}",
            "states " + ", ".join(states),
            "initial s0",
            "roles clerk, manager, auditor",
            "flags signed, cleared_ok, risky",
            f"counter hops {cmax}",
        ]
        # Build step-by-step chain reaching final state at exactly `horizon` steps.
        clear_step = rng.choice([True, False])
        use_lt_guard = rng.choice([True, False])
        for step_i in range(horizon):
            role = ["clerk", "manager", "auditor"][step_i % 3]
            clauses = []
            if step_i == 0:
                clauses.append("set signed, cleared_ok")
                clauses.append("inc hops")
            elif step_i == 1 and clear_step:
                clauses.append("clear cleared_ok")
                clauses.append("inc hops")
            else:
                if use_lt_guard:
                    clauses.append(f"when hops < {step_i}")
                else:
                    clauses.append("when signed")
                clauses.append("inc hops")
            lines.append(f"transition step_{step_i}: s{step_i} -> s{step_i + 1} by {role} " + " ".join(clauses))
        # Optional shortcut guarded by deny or when !cleared_ok
        lines.append("transition shortcut: s0 -> " + states[-1] + " by clerk set risky")
        if rng.random() < 0.7:
            lines.append("deny clerk shortcut")
        prop_choice = rng.randint(0, 3)
        if prop_choice == 0:
            lines.append(f"forbid_state {states[-1]}")
        elif prop_choice == 1:
            lines.append(f"require_before state:{states[-1]} cleared_ok")
        elif prop_choice == 2:
            lines.append("forbid_flag cleared_ok when hops >= 2")
        else:
            lines.append("forbid_flag risky")
        return "\n".join(lines) + "\n", {"kind": "targeted_boundary"}

    if mod == 5:
        # Clear + inc boundary: clearing `ok` prevents step_2 unless F4 drops `clear`;
        # `when tries < 1` after `inc tries` separates `<` vs `<=` (F7) and `inc` vs no-op (F5).
        use_lt_check = (index // 20) % 2 == 0
        lines = [
            "horizon 3",
            "states s0, s1, s2, s3",
            "initial s0",
            "roles clerk, manager",
            "flags ok, done_flag",
            "counter tries 3",
            "transition t0: s0 -> s1 by clerk set ok inc tries",
            "transition t1: s1 -> s2 by manager clear ok",
        ]
        if use_lt_check:
            lines.append("transition t2: s2 -> s3 by manager when tries < 1 set done_flag")
            lines.append("forbid_state s3")
        else:
            lines.append("transition t2: s2 -> s3 by clerk when tries == 1 and ok set done_flag")
            lines.append("forbid_flag done_flag")
        return "\n".join(lines) + "\n", {"kind": "targeted_clear_inc_lt"}

    # General randomized workflow
    horizon = rng.randint(2, 6)
    num_states = rng.randint(3, 5)
    state_pool = ["draft", "submitted", "review", "approved", "paid", "rejected", "archived"]
    states = state_pool[:num_states]
    initial = states[0]

    role_pool = ["clerk", "manager", "auditor"]
    roles = role_pool[: rng.randint(2, 3)]

    flag_pool = ["submitted", "reviewed", "mgr_ok", "audit_ok", "escalated", "revoked"]
    flags = flag_pool[: rng.randint(2, 4)]

    counters: list[tuple[str, int]] = []
    if rng.random() < 0.85:
        counters.append(("retries", rng.randint(2, 4)))
    if rng.random() < 0.4:
        counters.append(("level", rng.randint(2, 3)))

    lines = [
        f"horizon {horizon}",
        "states " + ", ".join(states),
        f"initial {initial}",
        "roles " + ", ".join(roles),
        "flags " + ", ".join(flags),
    ]
    for cname, cmax in counters:
        lines.append(f"counter {cname} {cmax}")

    if rng.random() < 0.25 and counters:
        cname, cmax = counters[0]
        lines.append(f"assume {cname} <= {cmax}")

    n_trans = rng.randint(3, 7)
    tr_infos: list[tuple[str, str]] = []
    for ti in range(n_trans):
        tname = f"tr_{ti}"
        if ti == 0:
            src, dst = states[0], states[1]
        elif ti < num_states - 1 and rng.random() < 0.7:
            src, dst = states[ti], states[ti + 1]
        else:
            src = rng.choice(states[:-1])
            dst = rng.choice(states[1:])
        role = rng.choice(roles)
        tr_infos.append((tname, role))

        clauses: list[str] = []
        if rng.random() < 0.65:
            n_atoms = rng.randint(1, 2)
            atoms = [_rand_guard_atom(rng, flags, counters) for _ in range(n_atoms)]
            clauses.append("when " + " and ".join(atoms))

        chosen_sets = rng.sample(flags, k=rng.randint(1, min(2, len(flags)))) if rng.random() < 0.75 else []
        rem_flags = [f for f in flags if f not in chosen_sets]
        chosen_clears = (
            rng.sample(rem_flags, k=1) if rem_flags and rng.random() < 0.45 else []
        )
        if chosen_sets:
            clauses.append("set " + ", ".join(chosen_sets))
        if chosen_clears:
            clauses.append("clear " + ", ".join(chosen_clears))

        if counters:
            c_names = [c for c, _ in counters]
            inc_c = rng.sample(c_names, k=1) if rng.random() < 0.6 else []
            rem_c = [c for c in c_names if c not in inc_c]
            reset_c = rng.sample(rem_c, k=1) if rem_c and rng.random() < 0.35 else []
            if inc_c:
                clauses.append("inc " + ", ".join(inc_c))
            if reset_c:
                clauses.append("reset " + ", ".join(reset_c))

        tail = (" " + " ".join(clauses)) if clauses else ""
        lines.append(f"transition {tname}: {src} -> {dst} by {role}{tail}")

    for tname, role in tr_infos:
        if rng.random() < 0.25:
            lines.append(f"deny {role} {tname}")

    # Emit 1-2 properties
    n_props = rng.randint(1, 2)
    for _ in range(n_props):
        kind = rng.choice(["forbid_state", "forbid_flag", "require_state", "require_flag"])
        if kind == "forbid_state":
            st = rng.choice(states[1:])
            if rng.random() < 0.5:
                lines.append(f"forbid_state {st} when {_rand_guard_atom(rng, flags, counters)}")
            else:
                lines.append(f"forbid_state {st}")
        elif kind == "forbid_flag":
            fl = rng.choice(flags)
            if rng.random() < 0.5:
                lines.append(f"forbid_flag {fl} when {_rand_guard_atom(rng, flags, counters)}")
            else:
                lines.append(f"forbid_flag {fl}")
        elif kind == "require_state":
            st = rng.choice(states[1:])
            req = rng.choice(flags)
            lines.append(f"require_before state:{st} {req}")
        else:
            f1, f2 = rng.sample(flags, 2)
            lines.append(f"require_before flag:{f1} {f2}")

    return "\n".join(lines) + "\n", {"kind": "random"}

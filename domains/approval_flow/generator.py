"""Deterministic full-coverage `.aflow` generator for acceptance gate differential testing."""
from __future__ import annotations

import hashlib
import random


def _rng_for(seed: int, index: int) -> random.Random:
    digest = hashlib.sha256(f"approval_flow:{seed}:{index}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _rand_guard_atom(
    rng: random.Random, flags: list[str], counters: list[tuple[str, int]], compact: bool = False
) -> str | None:
    if counters and (not flags or rng.random() < 0.48):
        cname, cmax = rng.choice(counters)
        op = rng.choice(["<", "<=", "==", "!=", ">", ">="])
        rhs = rng.randint(0, cmax)
        sp = "" if compact and rng.random() < 0.4 else " "
        return f"{cname}{sp}{op}{sp}{rhs}"
    if not flags:
        return None
    fl = rng.choice(flags)
    if rng.random() < 0.42:
        return ("! " if compact and rng.random() < 0.25 else "!") + fl
    return fl


def _targeted_probe(rng: random.Random, index: int) -> tuple[str, dict] | None:
    """Deterministic targeted shapes exercising every spec.md feature & semantic mutant."""
    mod = index % 25

    if mod == 0:
        if (index // 25) % 2 == 0:
            # U4 VERIFIED probe: exercises deny <user>, deny-overrides, actor != slot, has_role, !has_role,
            # slot_cmp, clear_record, init-record-free (M72), frame-record-drop (M71), F21, F22, F23, F25
            return "\n".join([
                "horizon 3",
                "states s0, s1, s_bad",
                "initial s0",
                "roles clerk, requester, manager",
                "user alice: requester, clerk",
                "user bob: clerk, manager",
                "records holder, holder2, tag",
                "transition prep: s0 -> s1 by requester record holder, tag",
                "transition wipe: s1 -> s0 by manager clear_record tag",
                "transition self_bad: s1 -> s_bad by requester when actor != holder",
                "transition go_bad: s1 -> s_bad by clerk when holder != none and tag != none",
                "deny alice go_bad",
                "deny manager go_bad",
                "forbid_state s_bad",
                "forbid_state s0 when tag != none",
                "forbid_state s1 when holder2 != none",
                "forbid_state s1 when holder has_role manager",
                "forbid_state s1 when !holder has_role requester",
            ]) + "\n", {"kind": "u4_verified_rbac_records"}
        # U4 VIOLATION probe: exercises multi-role user (M60/F19), multi-role by (M61), record (M62/F20),
        # 2nd-slot record (M64), separate (M68/F24), slot_cmp == none
        return "\n".join([
            "horizon 2",
            "states s0, s1, s2",
            "initial s0",
            "roles clerk, admin, manager",
            "user alice: clerk",
            "user bob: clerk, manager",
            "records initiator, audit, approver",
            "transition submit: s0 -> s1 by clerk when initiator == none and approver == none record initiator",
            "transition approve: s1 -> s2 by admin, manager when initiator != none record audit, approver",
            "deny alice submit",
            "separate initiator approver",
        ]) + "\n", {"kind": "u4_violation_multi_role_sod"}

    if mod == 1:
        # Multi-set & multi-clear (clr.aflow -> M29, M30, M31, M32, M56, M57, F17)
        return "\n".join([
            "horizon 3",
            "states s0, s1",
            "initial s0",
            "roles r",
            "flags a, b, c",
            "transition seta: s0 -> s0 by r set a, b, c",
            "transition clr: s0 -> s0 by r clear a, b",
            "transition go: s0 -> s1 by r when !b and c",
            "forbid_state s1 when !a",
        ]) + "\n", {"kind": "d1_multi_set_clear"}

    if mod == 2:
        # Invalid spec probes (bad syntax/semantics must raise ValueError in both ref and translator)
        kind = (index // 25) % 4
        if kind == 0:
            body = "horizon 2\nstates s0, s1\ninitial s0\nroles clerk\nflags ok\ntransition t0: s0 -> s1 by clerk when missing\nforbid_state s1\n"
        elif kind == 1:
            body = "horizon 2\nstates s0, s1\ninitial s0\nroles clerk\nflags ok\ntransition t0: s0 -> s1 by clerk set ok clear ok\nforbid_state s1\n"
        elif kind == 2:
            body = "horizon 13\nstates s0, s1\ninitial s0\nroles clerk\nforbid_state s1\n"
        else:
            body = "horizon 2\nstates s0, s1\ninitial s0\nroles clerk\ncounter c 2\ntransition t0: s0 -> s1 by clerk inc c reset c\nforbid_state s1\n"
        return body, {"kind": "invalid"}

    if mod == 3:
        # Multi-inc & multi-reset (M33, M34, M35, M36, F15)
        return "\n".join([
            "horizon 3",
            "states s0, s1",
            "initial s0",
            "roles r",
            "flags ready",
            "counter a 1",
            "counter b 1",
            "transition t_inc: s0 -> s0 by r inc a, b",
            "transition t_rst: s0 -> s0 by r when a == 1 and b == 1 set ready reset a, b",
            "transition t_go: s0 -> s1 by r when ready and a == 0 and b == 0",
            "forbid_state s1",
        ]) + "\n", {"kind": "multi_inc_multi_reset"}

    if mod == 4:
        # Multi-deny + multi-assume + multi-atom transition guard (M37..M40, M42, M43)
        return "\n".join([
            "horizon 2",
            "states s0, s1, s_bad",
            "initial s0",
            "roles r0, r1",
            "flags never_set, bad1, bad2",
            "assume !bad1",
            "assume !bad2",
            "transition d1: s0 -> s_bad by r0",
            "transition d2: s0 -> s_bad by r1",
            "deny r0 d1",
            "deny r1 d2",
            "transition bad_a2: s0 -> s_bad by r0 set bad2",
            "transition bad_g: s0 -> s_bad by r0 when !never_set and never_set",
            "forbid_state s_bad",
        ]) + "\n", {"kind": "multi_deny_assume_tr_guard"}

    if mod == 5:
        # Reset-dependent and reset-exactness probes (catches M05, F15, F16, M02, M04)
        if (index // 25) % 2 == 0:
            return "\n".join([
                "# reset required after setting f",
                "horizon 5",
                "states s0, s1",
                "initial s0",
                "roles r",
                "flags f",
                "counter c 2",
                "transition up: s0 -> s0 by r inc c",
                "transition mark: s0 -> s0 by r when c == 2 set f",
                "transition rst: s0 -> s0 by r reset c",
                "transition go: s0 -> s1 by r when f and c == 0",
                "forbid_state s1",
            ]) + "\n", {"kind": "reset_required"}
        return "\n".join([
            "# reset must force c == 0, not <= 1",
            "horizon 3",
            "states s0, s1, s2, s3",
            "initial s0",
            "roles r",
            "counter c 2",
            "transition t0: s0 -> s1 by r inc c",
            "transition t1: s1 -> s2 by r reset c",
            "transition t2: s2 -> s3 by r when c == 1",
            "forbid_state s3",
        ]) + "\n", {"kind": "reset_exact_zero"}

    if mod == 18:
        # Tight VERIFIED boundaries: == (M17), != (M18), < (M19), > (M21), inc max bound (M06)
        return "\n".join([
            "horizon 2",
            "states s0, s1, s_bad",
            "initial s0",
            "roles r",
            "counter c 1",
            "transition up: s0 -> s1 by r inc c",
            "transition bad_eq: s0 -> s_bad by r when c == 1",
            "transition bad_ne: s1 -> s_bad by r when c != 1",
            "transition bad_lt: s1 -> s_bad by r when c < 1",
            "transition bad_gt: s1 -> s_bad by r when c > 1",
            "transition bad_inc: s1 -> s_bad by r inc c",
            "forbid_state s_bad",
        ]) + "\n", {"kind": "cmp_upper_boundaries"}

    if mod == 21:
        # Tight VIOLATION boundaries: <= (M20), >= (M22), multi-item inc (F12, M04)
        return "\n".join([
            "horizon 2",
            "states s0, s1, s2",
            "initial s0",
            "roles r",
            "counter c0 1",
            "counter c1 3",
            "transition step0: s0 -> s1 by r inc c0, c1",
            "transition step1: s1 -> s2 by r when c1 <= 1 and c1 >= 1",
            "forbid_state s2",
        ]) + "\n", {"kind": "cmp_lower_boundaries_multi_inc"}

    if mod == 23:
        # Frame preservation (M27, M28) + clear (M03) + guarded forbid_flag (M15) — every index hit
        return "\n".join([
            "horizon 2",
            "states s0, s1, s2",
            "initial s0",
            "roles r",
            "flags f_set, stay_false, blocked_flag",
            "counter stay_zero 2",
            "transition t0: s0 -> s1 by r set f_set, blocked_flag",
            "transition t1: s1 -> s2 by r clear blocked_flag",
            "forbid_flag stay_false",
            "forbid_flag blocked_flag when stay_zero == 1",
            "forbid_state s2 when blocked_flag",
        ]) + "\n", {"kind": "frame_clear_and_flag_guard"}

    if mod == 6:
        # Multi-property (1st safe, 2nd violated at final depth -> M44, M45, M52)
        return "\n".join([
            "horizon 2",
            "states s0, s1, s2",
            "initial s0",
            "roles r",
            "flags never_true",
            "transition t0: s0 -> s1 by r",
            "transition t1: s1 -> s2 by r",
            "forbid_state s2 when never_true",
            "forbid_state s2",
        ]) + "\n", {"kind": "multi_props_and_final_fs"}

    if mod == 7:
        # Deep horizon 7..12 chain reaching states[-1] at exact depth (catches A=F9, F8, plus large state counts)
        h = 7 + ((index // 25) % 6)  # 7..12 inclusive
        states = [f"q{k}" for k in range(h + 1)]
        lines = [
            f"horizon {h}",
            "states " + ", ".join(states),
            "initial q0",
            "roles r0, r1",
            "flags f0, f1, f2, f3, f4",
            "counter hops 10",
        ]
        for step_i in range(h):
            role = "r0" if step_i % 2 == 0 else "r1"
            lines.append(
                f"transition st_{step_i}: q{step_i} -> q{step_i + 1} by {role} set f0 inc hops"
            )
        # Transition out of the last state too
        lines.append(f"transition back: {states[-1]} -> q0 by r0 reset hops clear f0")
        lines.append(f"forbid_state {states[-1]}")
        return "\n".join(lines) + "\n", {"kind": f"deep_horizon_{h}"}

    if mod == 8:
        # Depth-0 / in-initial forbid_state (M46, M48, M52)
        return "\n".join([
            "horizon 0",
            "states s0, s1",
            "initial s0",
            "roles r",
            "forbid_state s0",
        ]) + "\n", {"kind": "depth0_fs"}

    if mod == 9:
        # Unguarded forbid_flag in initial state at final depth (M12, M49, M53, M56, M57, U2, U4)
        return "\n".join([
            "horizon 1",
            "states s0, s1",
            "initial s0",
            "roles r",
            "flags set_me",
            "transition t0: s0 -> s0 by r set set_me",
            "forbid_flag set_me",
        ]) + "\n", {"kind": "forbid_flag_in_initial"}

    if mod == 10:
        # Depth-0 / in-initial require_before state (M47, M50, M54)
        return "\n".join([
            "horizon 0",
            "states s0, s1",
            "initial s0",
            "roles r",
            "flags req",
            "require_before state:s0 req",
        ]) + "\n", {"kind": "depth0_rb_state"}

    if mod == 11:
        # Deny on DIFFERENT role (hits M08, F10=B >= 4 in 0..99)
        return "\n".join([
            "horizon 2",
            "states draft, paid",
            "initial draft",
            "roles clerk, manager",
            "transition pay: draft -> paid by clerk",
            "deny manager pay",
            "forbid_state paid",
        ]) + "\n", {"kind": "deny_other_role"}

    if mod == 12:
        # D2: require_before flag in initial state at final depth (M51, M55, F18)
        return "\n".join([
            "horizon 1",
            "states s0, s1",
            "initial s0",
            "roles r",
            "flags x, y",
            "transition mk: s0 -> s0 by r set x",
            "require_before flag:x y",
        ]) + "\n", {"kind": "d2_rb_flag_in_initial"}

    if mod == 13:
        # Strict RBAC deny blocks sole path (hits M07, F2 >= 4 in 0..99)
        return "\n".join([
            "horizon 2",
            "states draft, paid",
            "initial draft",
            "roles clerk, manager",
            "transition pay: draft -> paid by clerk",
            "deny clerk pay",
            "forbid_state paid",
        ]) + "\n", {"kind": "deny_same_role"}

    if mod == 14:
        # Multiple require_before on SAME target reached at final depth (hits M13, M54, F13=G)
        return "\n".join([
            "horizon 1",
            "states draft, paid",
            "initial draft",
            "roles clerk",
            "flags f_first, f_second",
            "transition pay: draft -> paid by clerk set f_first",
            "require_before state:paid f_second",
            "require_before state:paid f_first",
        ]) + "\n", {"kind": "multi_require_before"}

    if mod == 24:
        # Multi-atom forbid guards on both forbid_state & forbid_flag (hits M14, M16, F14 >= 4 in 0..99)
        return "\n".join([
            "horizon 2",
            "states s0, s1",
            "initial s0",
            "roles r0",
            "flags a, b, c, d, e",
            "transition go: s0 -> s1 by r0 set a, c, d",
            "forbid_state s1 when a and b",
            "forbid_flag c when d and e",
        ]) + "\n", {"kind": "multi_atom_forbid"}

    if mod in (16, 17, 19, 20, 22):
        return _size_limit_probe(mod, index)

    if mod == 15:
        # Mid-path pruning assume + multiple assumes + depth-0 / 0-transitions / omitted horizon
        sub = (index // 25) % 4
        if sub == 0:
            # Non-trivial assume pruning mid-path step + multiple assumes (catches D=F11, E)
            return "\n".join([
                "horizon 3",
                "states s0, s1, s2",
                "initial s0",
                "roles clerk",
                "flags blocked, ready",
                "counter c 6",
                "assume !blocked",
                "assume c < 2",
                "transition go1: s0 -> s1 by clerk set blocked inc c",
                "transition go2: s0 -> s2 by clerk set ready inc c",
                "forbid_state s1",
            ]) + "\n", {"kind": "assume_midpath"}
        elif sub == 1:
            # 0-transitions at horizon 2 forbidding non-initial s1 (requires `trans false` in IR, catches U5)
            return "\n".join([
                "horizon 2",
                "states s0, s1",
                "initial s0",
                "roles clerk",
                "forbid_state s1",
            ]) + "\n", {"kind": "zero_trans_horizon2"}
        elif sub == 2:
            # Vacuous assume contradicting initial counter==0 AND horizon-0 depth-0 variant
            if (index // 100) % 2 == 0:
                return "\n".join([
                    "horizon 0",
                    "states s0, s1",
                    "initial s0",
                    "roles clerk",
                    "forbid_state s0",
                ]) + "\n", {"kind": "horizon0_depth0"}
            return "\n".join([
                "horizon 2",
                "states s0, s1",
                "initial s0",
                "roles clerk",
                "counter c 1",
                "assume c == 1",
                "transition go: s0 -> s1 by clerk inc c",
                "forbid_state s1",
            ]) + "\n", {"kind": "vacuous_init"}
        else:
            # Omitted horizon (default 5) reaching depth 5
            return "\n".join([
                "states s0, s1, s2, s3, s4, s5",
                "initial s0",
                "roles clerk",
                "transition t0: s0 -> s1 by clerk",
                "transition t1: s1 -> s2 by clerk",
                "transition t2: s2 -> s3 by clerk",
                "transition t3: s3 -> s4 by clerk",
                "transition t4: s4 -> s5 by clerk",
                "forbid_state s5",
            ]) + "\n", {"kind": "omitted_horizon_default5"}

    return None


def _size_limit_probe(mod: int, index: int) -> tuple[str, dict]:
    """Programs at the declaration limits of spec.md (16 states, 8 roles, 16 flags, counters with
    max 10, horizon 12, 15 transitions) whose reachable state space stays tiny, so that every flag /
    counter / state / transition POSITION up to the limits is verdict-relevant somewhere in the
    corpus (the gate's size coverage)."""
    states = [f"q{k}" for k in range(16)]
    roles = [f"r{k}" for k in range(8)]
    flags = [f"f{k}" for k in range(16)]
    head = ["horizon 12", "states " + ", ".join(states)]
    tail_roles = ["roles " + ", ".join(roles), "flags " + ", ".join(flags)]
    # Flags are declared only where every flag is guarded by a property: an unguarded, never-used
    # flag would make the reference's frame mutants explore 2^16 flag valuations.
    if mod == 16:
        # VERIFIED: every flag stays false and every counter stays 0; each one is guarded by a property.
        # Horizon 2 is enough for the frames (the horizon limit is covered by the other probes).
        lines = ["horizon 2", head[1], "initial q0"] + tail_roles + [f"counter c{k} 10" for k in range(3)]
        lines += [f"transition idle{k}: q0 -> q0 by {roles[k]}" for k in range(8)]
        lines += [f"forbid_flag {f}" for f in flags]
        lines += [f"forbid_state q0 when c{k} == 10" for k in range(3)]
        return "\n".join(lines) + "\n", {"kind": "limits_frames"}
    if mod in (17, 19):
        # VIOLATION at depth 8 along one window of a 15-transition chain over 16 states; the two
        # windows (q0..q8 and q7..q15) together make every state and transition position
        # verdict-relevant. Each window has its own index class, so it occurs in every gate corpus.
        lo = 0 if mod == 17 else 7
        lines = ["horizon 8", head[1], f"initial q{lo}", tail_roles[0]]
        lines += [f"transition t{k}: q{k} -> q{k + 1} by {roles[k % 8]}" for k in range(15)]
        lines.append(f"forbid_state q{lo + 8}")
        return "\n".join(lines) + "\n", {"kind": f"limits_chain_q{lo}"}
    if mod == 20:
        # VIOLATION at depth 6: a set/clear relay over six flags (high or low indices).
        lo = 10 if (index // 25) % 2 == 0 else 0
        lines = ["horizon 6", head[1], "initial q0"] + tail_roles
        lines.append(f"transition w{lo}: q0 -> q0 by r0 set f{lo}")
        for k in range(lo + 1, lo + 6):
            lines.append(f"transition w{k}: q0 -> q0 by {roles[k % 8]} when f{k - 1} set f{k} clear f{k - 1}")
        lines += [f"forbid_flag f{k}" for k in range(16) if not lo <= k < lo + 5]
        return "\n".join(lines) + "\n", {"kind": f"limits_flag_relay_{lo}"}
    # mod 22: VIOLATION at depth 12: counters climb to their maximum 10 (the `inc` bound), then on.
    lines = head + ["initial q0", tail_roles[0]] + [f"counter c{k} 10" for k in range(3)]
    lines.append("transition tick: q0 -> q0 by r0 inc c0, c1")
    lines.append("transition tock: q0 -> q0 by r1 when c0 == 10 and c1 >= 10 inc c2")
    lines.append("forbid_state q0 when c2 == 2")
    return "\n".join(lines) + "\n", {"kind": "limits_counters"}


def generate(seed: int, index: int) -> tuple[str, dict]:
    """Deterministically generate diverse `.aflow` specs covering all of `spec.md`."""
    rng = _rng_for(seed, index)
    probe = _targeted_probe(rng, index)
    if probe is not None:
        return probe

    num_states = rng.randint(2, 9)
    states = [f"q{k}" for k in range(num_states)]
    if rng.random() < 0.12:
        cand = rng.choice(["not", "true", "next", "and"])
        if cand not in states:
            states[rng.randrange(num_states)] = cand
    initial = rng.choice(states)

    roles = [f"r{k}" for k in range(rng.randint(1, 4))]

    nf = rng.choice([0, 1, 2, 3, 5, 6])
    flags = [f"f{k}" for k in range(nf)]
    if flags and rng.random() < 0.12:
        cand = rng.choice(["not", "true", "false", "next", "or", "unchanged"])
        if cand not in flags:
            flags[0] = cand

    counters: list[tuple[str, int]] = []
    for k in range(rng.randint(0, 3)):
        counters.append((f"c{k}", rng.choice([1, 1, 2, 4, 6, 8, 10])))

    hz = rng.choice([None, 0, 1, 2, 3, 4, 5, 7, 9, 12])
    lines: list[str] = []
    if rng.random() < 0.35:
        lines.append("# generated workflow")
        lines.append("")
    if hz is not None:
        lines.append(f"horizon {hz}")
    lines.append("states " + ", ".join(states))
    lines.append(f"initial {initial}")
    lines.append("roles " + ", ".join(roles))
    if flags:
        lines.append("flags " + ", ".join(flags))
    for cname, cmax in counters:
        lines.append(f"counter {cname} {cmax}")

    # 0..3 assumes (mostly preserving initial state, occasionally arbitrary)
    for _ in range(rng.choice([0, 0, 1, 2, 3])):
        if rng.random() < 0.15:
            g_atoms = [a for a in (_rand_guard_atom(rng, flags, counters, True) for _ in range(rng.randint(1, 3))) if a]
        else:
            g_atoms = []
            for _ in range(rng.randint(1, 2)):
                if counters and (not flags or rng.random() < 0.5):
                    cn, cm = rng.choice(counters)
                    g_atoms.append(rng.choice([f"{cn} <= {rng.randint(0, cm)}", f"{cn} < {rng.randint(1, cm)}", f"{cn} != {rng.randint(1, cm)}", f"{cn} == 0"]))
                elif flags:
                    g_atoms.append(f"!{rng.choice(flags)}")
        if g_atoms:
            lines.append("assume " + " and ".join(g_atoms))

    nt = 0 if rng.random() < 0.08 else rng.randint(1, 8)
    tr_roles: list[tuple[str, str]] = []
    for ti in range(nt):
        if ti == 0 and num_states >= 2:
            src = initial
            dst = states[-1] if rng.random() < 0.3 else rng.choice(states)
        elif ti == nt - 1 and rng.random() < 0.4:
            # Explicit outgoing edge from last declared state
            src = states[-1]
            dst = rng.choice(states)
        else:
            src = rng.choice(states)
            dst = rng.choice(states)
        role = rng.choice(roles)
        tname = f"tr_{ti}"
        tr_roles.append((tname, role))

        parts: dict[str, str] = {}
        if rng.random() < 0.65:
            n_atoms = rng.randint(1, 4)
            atoms = [a for a in (_rand_guard_atom(rng, flags, counters, True) for _ in range(n_atoms)) if a]
            if atoms:
                parts["when"] = " and ".join(atoms)
        if flags and rng.random() < 0.65:
            sets = rng.sample(flags, rng.randint(1, min(3, len(flags))))
            parts["set"] = ", ".join(sets)
            rem = [f for f in flags if f not in sets]
            if rem and rng.random() < 0.45:
                parts["clear"] = ", ".join(rng.sample(rem, rng.randint(1, min(2, len(rem)))))
        elif flags and rng.random() < 0.35:
            parts["clear"] = ", ".join(rng.sample(flags, rng.randint(1, min(2, len(flags)))))

        if counters and rng.random() < 0.6:
            inc_cs = rng.sample([c for c, _ in counters], rng.randint(1, len(counters)))
            parts["inc"] = ", ".join(inc_cs)
            rem_c = [c for c, _ in counters if c not in inc_cs]
            if rem_c and rng.random() < 0.4:
                parts["reset"] = ", ".join(rng.sample(rem_c, rng.randint(1, len(rem_c))))
        elif counters and rng.random() < 0.35:
            parts["reset"] = ", ".join(rng.sample([c for c, _ in counters], rng.randint(1, len(counters))))

        cl_keys = list(parts)
        rng.shuffle(cl_keys)
        tail = " ".join(f"{k} {parts[k]}" for k in cl_keys)
        lines.append(f"transition {tname}: {src} -> {dst} by {role}" + (f" {tail}" if tail else ""))

    for tname, tr_role in tr_roles:
        r = rng.random()
        if r < 0.15:
            lines.append(f"deny {tr_role} {tname}")
        elif r < 0.35 and len(roles) >= 2:
            other = rng.choice([x for x in roles if x != tr_role])
            lines.append(f"deny {other} {tname}")

    props = 0
    for _ in range(rng.randint(1, 3)):
        kind = rng.choice(["fs", "ff", "rs", "rf"])
        if kind == "fs":
            st = initial if rng.random() < 0.2 else rng.choice(states)
            if (flags or counters) and rng.random() < 0.55:
                atoms = [a for a in (_rand_guard_atom(rng, flags, counters, True) for _ in range(rng.randint(1, 3))) if a]
                if atoms:
                    lines.append(f"forbid_state {st} when " + " and ".join(atoms))
                    props += 1
                    continue
            lines.append(f"forbid_state {st}")
            props += 1
        elif kind == "ff" and flags:
            fl = rng.choice(flags)
            if (flags or counters) and rng.random() < 0.55:
                atoms = [a for a in (_rand_guard_atom(rng, flags, counters, True) for _ in range(rng.randint(1, 3))) if a]
                if atoms:
                    lines.append(f"forbid_flag {fl} when " + " and ".join(atoms))
                    props += 1
                    continue
            lines.append(f"forbid_flag {fl}")
            props += 1
        elif kind == "rs" and flags:
            st = initial if rng.random() < 0.15 else rng.choice(states)
            lines.append(f"require_before state:{st} {rng.choice(flags)}")
            props += 1
        elif kind == "rf" and flags:
            lines.append(f"require_before flag:{rng.choice(flags)} {rng.choice(flags)}")
            props += 1

    if props == 0:
        lines.append(f"forbid_state {rng.choice(states)}")

    return "\n".join(lines) + "\n", {"kind": "random"}

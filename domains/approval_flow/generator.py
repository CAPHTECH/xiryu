"""Deterministic full-coverage `.aflow` generator for acceptance gate differential testing."""
from __future__ import annotations

import hashlib
import random


def _rng_for(seed: int, index: int) -> random.Random:
    digest = hashlib.sha256(f"approval_flow:{seed}:{index}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _tok(rng: random.Random, prefix: str) -> str:
    return f"{prefix}_{rng.randrange(1000, 9999)}"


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


def _u4_rand_verified(rng: random.Random, suffix: str) -> tuple[str, dict]:
    """Randomized VERIFIED user-mode probe with 6 users, 4 records, all guard atoms, clear_record, and deny."""
    p = f"v{rng.randrange(100, 999)}_{suffix}"
    s0, s1, s2, s_bad = f"{p}_init", f"{p}_mid", f"{p}_done", f"{p}_bad"
    r0, r1, r2, r_blk, r_solo = f"{p}_req", f"{p}_rev", f"{p}_aud", f"{p}_blk", f"{p}_solo"
    users = [
        f"{p}_u0",
        f"{p}_u1",
        f"{p}_u2",
        f"{p}_u3",
        f"{p}_u4",
        f"{p}_u5",
    ]
    u0, u1, u2, u3, u4, u5 = users
    recs = [f"{p}_rec0", f"{p}_rec1", f"{p}_rec2", f"{p}_rec3"]
    rec0, rec1, rec2, rec3 = recs

    # Keep u0 as sole non-denied actor on prep0 so st1 has deterministic rec0 == u0,
    # allowing exact negative-operator & actor!=rec0 / has_role checks without blowing up states.
    role_lines = [
        f"user {u0}: {r0}, {r_solo}",
        f"user {u1}: {r0}, {r_blk}, {r2}",
        f"user {u2}: {r1}, {r_solo}",
        f"user {u3}: {r2}, {r1}",
        f"user {u4}: {r1}, {r2}",
        f"user {u5}: {r2}",
    ]
    rng.shuffle(role_lines)

    rec_assign_order = [rec0, rec2, rec3]
    rec_clr_order = [rec2, rec3]
    bad_trs = [
        f"transition {p}_du: {s0} -> {s_bad} by {r0}",
        f"transition {p}_dovr: {s0} -> {s_bad} by {r2} when {rec0} == {u1}",
        f"transition {p}_dovr2: {s0} -> {s_bad} by {r2} when {rec0} == none",
        f"transition {p}_act_eq: {s0} -> {s_bad} by {r0} when actor == {rec0}",
        f"transition {p}_act_ne: {s1} -> {s_bad} by {r_solo} when actor != {rec0}",
        f"transition {p}_slot_u_none: {s0} -> {s_bad} by {r0} when {rec0} == {u0}",
        f"transition {p}_slot_ne_u: {s1} -> {s_bad} by {r0} when {rec0} != {u0}",
        f"transition {p}_slot_none: {s1} -> {s_bad} by {r0} when {rec0} == none",
        f"transition {p}_slot_ne_slot: {s0} -> {s_bad} by {r0} when {rec1} != {rec2}",
        f"transition {p}_hr_none: {s0} -> {s_bad} by {r0} when {rec0} has_role {r0}",
        f"transition {p}_neghr_u: {s1} -> {s_bad} by {r0} when !{rec0} has_role {r_solo}",
        f"transition {p}_rec3_miss: {s1} -> {s_bad} by {r0} when {rec3} == none",
        f"transition {p}_clr2: {s2} -> {s_bad} by {r0} when {rec2} != none",
        f"transition {p}_clr3: {s2} -> {s_bad} by {r0} when {rec3} != none",
        f"transition {p}_rec1_miss: {s2} -> {s_bad} by {r0} when {rec1} == none",
    ]
    rng.shuffle(bad_trs)

    denies = [
        f"deny {u1} {p}_prep0",
        f"deny {u0} {p}_du",
        f"deny {u1} {p}_du",
        f"deny {u2} {p}_act_ne",
        f"deny {r_blk} {p}_dovr2",
        f"deny {u3} {p}_dovr2",
        f"deny {u4} {p}_dovr2",
        f"deny {u5} {p}_dovr2",
    ]
    rng.shuffle(denies)

    lines = [
        f"horizon {rng.choice([3, 4])}",
        f"states {s0}, {s1}, {s2}, {s_bad}",
        f"initial {s0}",
        f"roles {r0}, {r1}, {r2}, {r_blk}, {r_solo}",
        *role_lines,
        "records " + ", ".join(recs),
        f"transition {p}_prep0: {s0} -> {s1} by {r0} record {', '.join(rec_assign_order)}",
        f"transition {p}_prep1: {s1} -> {s2} by {r1} record {rec1} clear_record {', '.join(rec_clr_order)}",
        *bad_trs,
        *denies,
        f"forbid_state {s_bad}",
        f"separate {rec0} {rec1}",
        *[f"forbid_state {s0} when {rk} != none" for rk in recs],
        f"forbid_state {s2} when {rec3} != none",
    ]
    return "\n".join(lines) + "\n", {"kind": "u4_rand_verified"}


def _u4_rand_violation_chain(rng: random.Random, suffix: str) -> tuple[str, dict]:
    """Randomized 3-step VIOLATION chain hitting 5th/6th users, 4th slot, none comparisons, and clear_record."""
    p = f"c{rng.randrange(100, 999)}_{suffix}"
    s0, s1, s2, s3 = f"{p}_s0", f"{p}_s1", f"{p}_s2", f"{p}_s3"
    r_d1, r_d2, r_step1, r_step2, r_aud = f"{p}_rd1", f"{p}_rd2", f"{p}_r1", f"{p}_r2", f"{p}_aud"
    u0, u1, u2, u3, u4, u5 = (f"{p}_u{k}" for k in range(6))
    rec0, rec1, rec2, rec3 = (f"{p}_rec{k}" for k in range(4))

    lines = [
        f"horizon {rng.choice([3, 4, 5])}",
        f"states {s0}, {s1}, {s2}, {s3}",
        f"initial {s0}",
        f"roles {r_d1}, {r_d2}, {r_step1}, {r_step2}, {r_aud}",
        # Keep declaration order u0..u5 so index 4 (u4) and index 5 (u5) stay exact.
        f"user {u0}: {r_d1}",
        f"user {u1}: {r_d1}, {r_aud}",
        f"user {u2}: {r_step1}",
        f"user {u3}: {r_d2}",
        f"user {u4}: {r_d1}, {r_step1}",
        f"user {u5}: {r_d2}, {r_step2}",
        f"records {rec0}, {rec1}, {rec2}, {rec3}",
    ]
    tr1_guards = [
        f"{rec0} == none",
        f"!{rec0} has_role {r_d2}",
        f"{rec1} == {rec2}",
        f"{rec0} != {u4}",
    ]
    rng.shuffle(tr1_guards)
    tr2_guards = [
        f"actor != {rec0}",
        f"{rec3} == {u4}",
        f"{rec3} has_role {r_step1}",
        f"{rec3} != {u5}",
    ]
    rng.shuffle(tr2_guards)
    tr3_guards = [
        f"actor == {rec0}",
        f"{rec2} == {rec3}",
        f"{rec3} == none",
    ]
    rng.shuffle(tr3_guards)

    lines += [
        f"transition {p}_t1: {s0} -> {s1} by {r_d2}, {r_step1} when " + " and ".join(tr1_guards) + f" record {rec0}, {rec1}, {rec2}, {rec3}",
        f"transition {p}_t2: {s1} -> {s2} by {r_step2} when " + " and ".join(tr2_guards) + f" clear_record {rec1}, {rec2}, {rec3}",
        f"transition {p}_t3: {s2} -> {s3} by {r_step1} when " + " and ".join(tr3_guards),
        f"deny {u2} {p}_t1",
        f"deny {u2} {p}_t3",
        f"deny {u3} {p}_t1",
        f"deny {u5} {p}_t1",
        f"forbid_state {s3} when {rec0} == {u4} and {rec3} == none",
    ]
    return "\n".join(lines) + "\n", {"kind": "u4_rand_violation_chain"}


def _u4_rand_separate_violation(rng: random.Random, suffix: str) -> tuple[str, dict]:
    """Randomized VIOLATION exercising separate with non-first user and multi-match has_role."""
    p = f"p{rng.randrange(100, 999)}_{suffix}"
    s0, s1, s2 = f"{p}_s0", f"{p}_s1", f"{p}_s2"
    r0, r1, r2 = f"{p}_r0", f"{p}_r1", f"{p}_r2"
    u0, u1, u2, u3, u4 = (f"{p}_u{k}" for k in range(5))
    rec0, rec1, rec2, rec3 = (f"{p}_rec{k}" for k in range(4))

    lines = [
        f"horizon {rng.choice([2, 3, 4])}",
        f"states {s0}, {s1}, {s2}",
        f"initial {s0}",
        f"roles {r0}, {r1}, {r2}",
        f"user {u0}: {r0}, {r1}",
        f"user {u1}: {r0}, {r2}",
        f"user {u2}: {r1}, {r2}",
        f"user {u3}: {r0}",
        f"user {u4}: {r1}",
        f"records {rec0}, {rec1}, {rec2}, {rec3}",
        f"transition {p}_st1: {s0} -> {s1} by {r0} when {rec0} == none record {rec0}, {rec2}",
        f"transition {p}_st2: {s1} -> {s2} by {r1}, {r2} when {rec0} has_role {r2} record {rec1}, {rec3}",
        f"deny {u0} {p}_st1",
        f"deny {u3} {p}_st1",
        f"separate {rec0} {rec3}",
    ]
    return "\n".join(lines) + "\n", {"kind": "u4_rand_separate_violation"}


def _u4_limits_6u_4r_64act(rng: random.Random, suffix: str) -> tuple[str, dict]:
    """Randomized user-mode size-limit probe: 6 users, 4 records (enum_vars=5), 64 expanded actions."""
    p = f"m{rng.randrange(100, 999)}_{suffix}"
    q0, q1 = f"{p}_q0", f"{p}_q1"
    r_all, r_one = f"{p}_all", f"{p}_one"
    users = [f"{p}_u{k}" for k in range(6)]
    recs = [f"{p}_r{k}" for k in range(4)]
    lines = [
        f"horizon {rng.choice([2, 3])}",
        f"states {q0}, {q1}",
        f"initial {q0}",
        f"roles {r_all}, {r_one}",
        f"user {users[0]}: {r_all}, {r_one}",
        *[f"user {u}: {r_all}" for u in users[1:]],
        "records " + ", ".join(recs),
        "flags " + f"{p}_blk",
        f"assume !{p}_blk",
    ]
    # 10 transitions by r_all (10 * 6 = 60 expanded actions) + 4 by r_one (4 * 1 = 4) => 64 expanded actions.
    trs = [f"transition {p}_idle{k}: {q0} -> {q0} by {r_all} when {p}_blk" for k in range(10)]
    trs += [f"transition {p}_step{k}: {q0} -> {q1} by {r_one} when {p}_blk" for k in range(4)]
    rng.shuffle(trs)
    lines += trs
    lines += [f"forbid_state {q0} when {r} != none" for r in recs]
    return "\n".join(lines) + "\n", {"kind": "u4_limits_6u_4r_64act"}


def _targeted_probe(rng: random.Random, seed: int, index: int) -> tuple[str, dict] | None:
    """Deterministic targeted shapes exercising every spec.md feature & semantic mutant."""
    mod = index % 25
    if mod in (16, 17, 19, 20, 22):
        return _size_limit_probe(mod, index)

    # The gate deduplicates whole programs. Keep the original random draws and
    # distinguish each gate case by seed and index without changing later draws.
    if 0 <= seed < 2**31 and 0 <= index < 2**31:
        suffix = f"{seed}_{index}"
    else:
        suffix = f"x{_rng_for(seed, index).getrandbits(64):016x}"

    if mod == 0:
        return _u4_rand_verified(rng, suffix)
    if mod == 11:
        return _u4_rand_violation_chain(rng, suffix)
    if mod == 13:
        return _u4_rand_separate_violation(rng, suffix)
    if mod == 24:
        return _u4_limits_6u_4r_64act(rng, suffix)

    p = f"g{rng.randrange(1000, 9999)}_{suffix}"

    if mod == 1:
        # Multi-set & multi-clear (clr.aflow -> M29, M30, M31, M32, M56, M57, F17)
        s0, s1 = f"{p}_s0", f"{p}_s1"
        fa, fb, fc = f"{p}_a", f"{p}_b", f"{p}_c"
        return "\n".join([
            f"horizon {rng.choice([3, 4])}",
            f"states {s0}, {s1}",
            f"initial {s0}",
            f"roles {p}_r",
            f"flags {fa}, {fb}, {fc}",
            f"transition {p}_seta: {s0} -> {s0} by {p}_r set {fa}, {fb}, {fc}",
            f"transition {p}_clr: {s0} -> {s0} by {p}_r clear {fa}, {fb}",
            f"transition {p}_go: {s0} -> {s1} by {p}_r when !{fb} and {fc}",
            f"forbid_state {s1} when !{fa}",
        ]) + "\n", {"kind": "d1_multi_set_clear"}

    if mod == 2:
        # Invalid spec probes (randomized parameters so deduplication keeps distinct texts)
        kind = rng.randrange(5)
        n = rng.randint(10, 99)
        if kind == 0:
            body = f"horizon 2\nstates {p}_s0, {p}_s1\ninitial {p}_s0\nroles clerk{n}\nflags ok{n}\ntransition t0: {p}_s0 -> {p}_s1 by clerk{n} when missing{n}\nforbid_state {p}_s1\n"
        elif kind == 1:
            body = f"horizon 2\nstates {p}_s0, {p}_s1\ninitial {p}_s0\nroles clerk{n}\nflags ok{n}\ntransition t0: {p}_s0 -> {p}_s1 by clerk{n} set ok{n} clear ok{n}\nforbid_state {p}_s1\n"
        elif kind == 2:
            body = f"horizon {rng.randint(13, 30)}\nstates {p}_s0, {p}_s1\ninitial {p}_s0\nroles clerk{n}\nforbid_state {p}_s1\n"
        elif kind == 3:
            body = f"horizon 2\nstates {p}_s0, {p}_s1\ninitial {p}_s0\nroles clerk{n}\ncounter c{n} 2\ntransition t0: {p}_s0 -> {p}_s1 by clerk{n} inc c{n} reset c{n}\nforbid_state {p}_s1\n"
        else:
            body = f"horizon 2\nstates {p}_s0, {p}_s1\ninitial {p}_s0\nroles clerk{n}\nrecords rec{n}\nforbid_state {p}_s1\n"
        return body, {"kind": "invalid"}

    if mod == 3:
        # Multi-inc, multi-reset, and reset == 0 exactness (M05, M33..M36, F15, F16)
        s0, s1, s_ok = f"{p}_s0", f"{p}_s1", f"{p}_ok"
        ca, cb, cr = f"{p}_a", f"{p}_b", f"{p}_r"
        f_ready = f"{p}_ready"
        return "\n".join([
            f"horizon {rng.choice([3, 4])}",
            f"states {s0}, {s1}, {s_ok}",
            f"initial {s0}",
            f"roles {p}_role",
            f"flags {f_ready}",
            f"counter {ca} {rng.choice([1, 2])}",
            f"counter {cb} 1",
            f"counter {cr} 2",
            f"transition {p}_inc: {s0} -> {s0} by {p}_role inc {ca}, {cb}, {cr}",
            f"transition {p}_rst: {s0} -> {s1} by {p}_role when {ca} >= 1 and {cb} == 1 set {f_ready} reset {ca}, {cb}",
            f"transition {p}_go: {s1} -> {s_ok} by {p}_role when {f_ready} and {ca} == 0 and {cb} == 0",
            f"forbid_state {s_ok}",
        ]) + "\n", {"kind": "multi_inc_multi_reset"}

    if mod == 4:
        # Multi-deny + multi-assume + multi-atom transition guard (M37..M40, M42, M43)
        s0, s_bad = f"{p}_s0", f"{p}_bad"
        r0, r1 = f"{p}_r0", f"{p}_r1"
        f_nev, f_b1, f_b2 = f"{p}_nev", f"{p}_b1", f"{p}_b2"
        lines = [
            f"horizon {rng.choice([2, 3])}",
            f"states {s0}, {p}_s1, {s_bad}",
            f"initial {s0}",
            f"roles {r0}, {r1}",
            f"flags {f_nev}, {f_b1}, {f_b2}",
            f"assume !{f_b1}",
            f"assume !{f_b2}",
            f"transition {p}_d1: {s0} -> {s_bad} by {r0}",
            f"transition {p}_d2: {s0} -> {s_bad} by {r1}",
            f"deny {r0} {p}_d1",
            f"deny {r1} {p}_d2",
            f"transition {p}_bad_a2: {s0} -> {s_bad} by {r0} set {f_b2}",
            f"transition {p}_bad_g: {s0} -> {s_bad} by {r0} when !{f_nev} and {f_nev}",
            f"forbid_state {s_bad}",
        ]
        return "\n".join(lines) + "\n", {"kind": "multi_deny_assume_tr_guard"}

    if mod == 5:
        # Reset exactness (must force c == 0, not <= 1 -> M05, F15, F16)
        s0, s1, s2, s3 = f"{p}_s0", f"{p}_s1", f"{p}_s2", f"{p}_s3"
        c = f"{p}_c"
        return "\n".join([
            f"horizon {rng.choice([3, 4])}",
            f"states {s0}, {s1}, {s2}, {s3}",
            f"initial {s0}",
            f"roles {p}_r",
            f"counter {c} {rng.choice([2, 3])}",
            f"transition {p}_t0: {s0} -> {s1} by {p}_r inc {c}",
            f"transition {p}_t1: {s1} -> {s2} by {p}_r reset {c}",
            f"transition {p}_t2: {s2} -> {s3} by {p}_r when {c} == 1",
            f"forbid_state {s3}",
        ]) + "\n", {"kind": "reset_exact_zero"}

    if mod == 6:
        # Multi-property (1st safe, 2nd violated at final depth) + deny other role (M08, M44, M45, M52, F10)
        s0, s1, s2 = f"{p}_s0", f"{p}_s1", f"{p}_s2"
        r0, r1 = f"{p}_clerk", f"{p}_mgr"
        f_nev = f"{p}_never"
        return "\n".join([
            "horizon 2",
            f"states {s0}, {s1}, {s2}",
            f"initial {s0}",
            f"roles {r0}, {r1}",
            f"flags {f_nev}",
            f"transition {p}_t0: {s0} -> {s1} by {r0}",
            f"transition {p}_t1: {s1} -> {s2} by {r0}",
            f"deny {r1} {p}_t1",
            f"forbid_state {s2} when {f_nev}",
            f"forbid_state {s2}",
        ]) + "\n", {"kind": "multi_props_and_deny_other_role"}

    if mod == 7:
        # Deep horizon 7..12 chain reaching states[-1] at exact depth (catches F8, F9)
        h = rng.randint(7, 12)
        states = [f"{p}_q{k}" for k in range(h + 1)]
        lines = [
            f"horizon {h}",
            "states " + ", ".join(states),
            f"initial {states[0]}",
            f"roles {p}_r0, {p}_r1",
            f"flags {p}_f0, {p}_f1",
            f"counter {p}_hops 10",
        ]
        for step_i in range(h):
            role = f"{p}_r0" if step_i % 2 == 0 else f"{p}_r1"
            lines.append(f"transition {p}_st{step_i}: {states[step_i]} -> {states[step_i + 1]} by {role} set {p}_f0 inc {p}_hops")
        lines.append(f"transition {p}_back: {states[-1]} -> {states[0]} by {p}_r0 reset {p}_hops clear {p}_f0")
        lines.append(f"forbid_state {states[-1]}")
        return "\n".join(lines) + "\n", {"kind": f"deep_horizon_{h}"}

    if mod == 8:
        # Depth-0 / in-initial forbid_state (M46, M48)
        s0, s1 = f"{p}_s0", f"{p}_s1"
        return "\n".join([
            f"horizon {rng.choice([0, 1])}",
            f"states {s0}, {s1}",
            f"initial {s0}",
            f"roles {p}_r",
            f"forbid_state {s0}",
        ]) + "\n", {"kind": "depth0_fs"}

    if mod == 9:
        # Unguarded forbid_flag in initial state at final depth (M12, M49, M53)
        s0, s1 = f"{p}_s0", f"{p}_s1"
        fl = f"{p}_setme"
        return "\n".join([
            "horizon 1",
            f"states {s0}, {s1}",
            f"initial {s0}",
            f"roles {p}_r",
            f"flags {fl}",
            f"transition {p}_t0: {s0} -> {s0} by {p}_r set {fl}",
            f"forbid_flag {fl}",
        ]) + "\n", {"kind": "forbid_flag_in_initial"}

    if mod == 10:
        # Depth-0 / in-initial require_before state (M47, M50, M54)
        s0, s1 = f"{p}_s0", f"{p}_s1"
        fl = f"{p}_req"
        return "\n".join([
            "horizon 0",
            f"states {s0}, {s1}",
            f"initial {s0}",
            f"roles {p}_r",
            f"flags {fl}",
            f"require_before state:{s0} {fl}",
        ]) + "\n", {"kind": "depth0_rb_state"}

    if mod == 12:
        # D2: require_before flag in initial state at final depth (M51, M55, F18)
        s0, s1 = f"{p}_s0", f"{p}_s1"
        fx, fy = f"{p}_x", f"{p}_y"
        return "\n".join([
            "horizon 1",
            f"states {s0}, {s1}",
            f"initial {s0}",
            f"roles {p}_r",
            f"flags {fx}, {fy}",
            f"transition {p}_mk: {s0} -> {s0} by {p}_r set {fx}",
            f"require_before flag:{fx} {fy}",
        ]) + "\n", {"kind": "d2_rb_flag_in_initial"}

    if mod == 14:
        # Multiple require_before on SAME target reached at final depth (M13, M54, F13)
        s0, s1 = f"{p}_draft", f"{p}_paid"
        f1, f2 = f"{p}_f1", f"{p}_f2"
        return "\n".join([
            "horizon 1",
            f"states {s0}, {s1}",
            f"initial {s0}",
            f"roles {p}_clerk",
            f"flags {f1}, {f2}",
            f"transition {p}_pay: {s0} -> {s1} by {p}_clerk set {f1}",
            f"require_before state:{s1} {f2}",
            f"require_before state:{s1} {f1}",
        ]) + "\n", {"kind": "multi_require_before"}

    if mod == 15:
        # Always include non-trivial assume pruning mid-path step + multiple assumes (M09, M10, F11)
        s0, s1, s2 = f"{p}_s0", f"{p}_s1", f"{p}_s2"
        f_blk, f_ok = f"{p}_blk", f"{p}_ok"
        c = f"{p}_c"
        lines = [
            f"horizon {rng.choice([2, 3, 4])}",
            f"states {s0}, {s1}, {s2}",
            f"initial {s0}",
            f"roles {p}_r",
            f"flags {f_blk}, {f_ok}",
            f"counter {c} {rng.choice([4, 6])}",
            f"assume !{f_blk}",
            f"assume {c} < 2",
            f"transition {p}_go1: {s0} -> {s1} by {p}_r set {f_blk} inc {c}",
            f"transition {p}_go2: {s0} -> {s2} by {p}_r set {f_ok} inc {c}",
            f"forbid_state {s1}",
        ]
        return "\n".join(lines) + "\n", {"kind": "assume_midpath"}

    if mod == 18:
        # Tight VERIFIED boundaries: == (M17), != (M18), < (M19), > (M21), inc max bound (M06)
        s0, s1, s_bad = f"{p}_s0", f"{p}_s1", f"{p}_bad"
        c = f"{p}_c"
        return "\n".join([
            "horizon 2",
            f"states {s0}, {s1}, {s_bad}",
            f"initial {s0}",
            f"roles {p}_r",
            f"counter {c} 1",
            f"transition {p}_up: {s0} -> {s1} by {p}_r inc {c}",
            f"transition {p}_beq: {s0} -> {s_bad} by {p}_r when {c} == 1",
            f"transition {p}_bne: {s1} -> {s_bad} by {p}_r when {c} != 1",
            f"transition {p}_blt: {s1} -> {s_bad} by {p}_r when {c} < 1",
            f"transition {p}_bgt: {s1} -> {s_bad} by {p}_r when {c} > 1",
            f"transition {p}_binc: {s1} -> {s_bad} by {p}_r inc {c}",
            f"forbid_state {s_bad}",
        ]) + "\n", {"kind": "cmp_upper_boundaries"}

    if mod == 21:
        # Tight VIOLATION boundaries: <= (M20), >= (M22), multi-item inc (F12, M04)
        s0, s1, s2 = f"{p}_s0", f"{p}_s1", f"{p}_s2"
        c0, c1 = f"{p}_c0", f"{p}_c1"
        return "\n".join([
            f"horizon {rng.choice([2, 3])}",
            f"states {s0}, {s1}, {s2}",
            f"initial {s0}",
            f"roles {p}_r",
            f"counter {c0} 1",
            f"counter {c1} {rng.choice([2, 3])}",
            f"transition {p}_s0: {s0} -> {s1} by {p}_r inc {c0}, {c1}",
            f"transition {p}_s1: {s1} -> {s2} by {p}_r when {c1} <= 1 and {c1} >= 1",
            f"forbid_state {s2}",
        ]) + "\n", {"kind": "cmp_lower_boundaries_multi_inc"}

    if mod == 23:
        # Frame (M27, M28) + clear (M03) + guarded forbid_flag (M15) + multi-atom forbid guards (M14, M16, M41, F14)
        s0, s1, s2 = f"{p}_s0", f"{p}_s1", f"{p}_s2"
        fa, fb, fc, fd, fe = f"{p}_a", f"{p}_b", f"{p}_c", f"{p}_d", f"{p}_e"
        cs = f"{p}_stay0"
        return "\n".join([
            f"horizon {rng.choice([2, 3])}",
            f"states {s0}, {s1}, {s2}",
            f"initial {s0}",
            f"roles {p}_r",
            f"flags {fa}, {fb}, {fc}, {fd}, {fe}",
            f"counter {cs} {rng.choice([2, 3])}",
            f"transition {p}_t0: {s0} -> {s1} by {p}_r set {fa}, {fc}, {fd}",
            f"transition {p}_t1: {s1} -> {s2} by {p}_r clear {fc}",
            f"forbid_flag {fb}",
            f"forbid_flag {fc} when {fd} and {fe}",
            f"forbid_flag {fd} when {cs} == 1",
            f"forbid_state {s2} when {fc}",
            f"forbid_state {s1} when {fa} and {fb}",
        ]) + "\n", {"kind": "frame_clear_and_forbid_guards"}

    return None


def _size_limit_probe(mod: int, index: int) -> tuple[str, dict]:
    """Programs at the declaration limits of spec.md (16 states, 8 roles, 16 flags, counters with
    max 10, 6 users, 4 records (enum_vars=5), horizon 12, 15+ transitions) whose reachable state
    space stays tiny, so every bool/int/enum variable, value, transition, and horizon position is
    verdict-relevant."""
    states = [f"q{k}" for k in range(16)]
    roles = [f"r{k}" for k in range(8)]
    flags = [f"f{k}" for k in range(16)]
    head = ["horizon 12", "states " + ", ".join(states)]
    tail_roles = ["roles " + ", ".join(roles), "flags " + ", ".join(flags)]
    if mod == 16:
        # VERIFIED: keeps generate(2026, 16)[0] as 16-flag VERIFIED program for TVGateSemanticsTest.
        lines = ["horizon 2", head[1], "initial q0"] + tail_roles + [f"counter c{k} 10" for k in range(3)]
        lines += [f"transition idle{k}: q0 -> q0 by {roles[k]}" for k in range(8)]
        lines += [f"forbid_flag {f}" for f in flags]
        lines += [f"forbid_state q0 when c{k} == 10" for k in range(3)]
        return "\n".join(lines) + "\n", {"kind": "limits_frames"}
    if mod in (17, 19):
        lo = 0 if mod == 17 else 7
        lines = ["horizon 8", head[1], f"initial q{lo}", tail_roles[0]]
        lines += [f"transition t{k}: q{k} -> q{k + 1} by {roles[k % 8]}" for k in range(15)]
        lines.append(f"forbid_state q{lo + 8}")
        return "\n".join(lines) + "\n", {"kind": f"limits_chain_q{lo}"}
    if mod == 20:
        lo = 10 if (index // 25) % 2 == 0 else 0
        lines = ["horizon 6", head[1], "initial q0"] + tail_roles
        lines.append(f"transition w{lo}: q0 -> q0 by r0 set f{lo}")
        for k in range(lo + 1, lo + 6):
            lines.append(f"transition w{k}: q0 -> q0 by {roles[k % 8]} when f{k - 1} set f{k} clear f{k - 1}")
        lines += [f"forbid_flag f{k}" for k in range(16) if not lo <= k < lo + 5]
        return "\n".join(lines) + "\n", {"kind": f"limits_flag_relay_{lo}"}
    lines = head + ["initial q0", tail_roles[0]] + [f"counter c{k} 10" for k in range(3)]
    lines.append("transition tick: q0 -> q0 by r0 inc c0, c1")
    lines.append("transition tock: q0 -> q0 by r1 when c0 == 10 and c1 >= 10 inc c2")
    lines.append("forbid_state q0 when c2 == 2")
    return "\n".join(lines) + "\n", {"kind": "limits_counters"}


def generate(seed: int, index: int) -> tuple[str, dict]:
    """Deterministically generate diverse `.aflow` specs covering all of `spec.md`."""
    rng = _rng_for(seed, index)
    probe = _targeted_probe(rng, seed, index)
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

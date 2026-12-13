"""Deterministic full-coverage `.sqlm` generator for `sql_migration` acceptance gate testing."""
from __future__ import annotations

import hashlib
from random import Random


def _rng_for(seed: int, index: int) -> Random:
    digest = hashlib.sha256(f"sql_migration:{seed}:{index}".encode("utf-8")).digest()
    return Random(int.from_bytes(digest[:8], "big"))


def _l31_probe(suffix: str, variant: int, batch: int) -> str:
    """Canonical 31-bool-var schema (`5 errs + 2 rels + 1 tbl_sd + 3*7 cols + 2 fk = 31` bools)."""
    p = "b" + suffix
    t0, t1 = f"{p}_u", f"{p}_o"
    c0, c1, c2 = f"{p}_c0", f"{p}_c1", f"{p}_c2"
    r0, r1 = f"{p}_r0", f"{p}_r1"

    if variant == 0:
        return "\n".join([
            "dialect postgres",
            "horizon 2",
            f"table {t0} {{",
            f"  col {c0} not_null default unique",
            f"  col {c1} nullable soft_delete",
            "}",
            f"table {t1} {{",
            f"  col {c2} pk",
            f"  fk {c2} -> {t0}.{c0} on_delete restrict",
            "}",
            f"release {r0} {{",
            f"  reads: [{t0}.{c0}, {t1}.{c2}]",
            f"  writes: [{t0}.{c1}, {t1}.{c2}]",
            "}",
            f"release {r1} {{",
            f"  reads: [{t0}.{c0}]",
            f"  hard_deletes: [{t0}]",
            "}",
            f"initial_release {r0}",
        ]) + "\n"

    if variant == 1:
        return "\n".join([
            "dialect mysql",
            "horizon 3",
            f"table {t0} {{",
            f"  col {c0} not_null default",
            "}",
            f"table {t1} {{",
            f"  col {c1} nullable",
            f"  col {c2} pk soft_delete",
            "}",
            f"release {r0} {{",
            f"  reads: [{t0}.{c0}]",
            f"  writes: [{t1}.{c1}]",
            "}",
            f"release {r1} {{",
            f"  reads: [{t0}.{c0}, {t1}.{c1}, {t1}.{c2}]",
            f"  writes: [{t0}.{c0}, {t1}.{c2}]",
            f"  hard_deletes: [{t1}]",
            "}",
            f"initial_release {r1}",
            "migration {",
            f"  start_deploy {r0} -> {r1}",
            f"  add_fk {t0}.{c0} -> {t1}.{c2} on_delete restrict",
            "}",
        ]) + "\n"

    if variant == 2:
        return "\n".join([
            "dialect mysql",
            "horizon 4",
            f"table {t0} {{",
            f"  col {c0} nullable",
            f"  col {c1} not_null default unique soft_delete",
            "}",
            f"table {t1} {{",
            f"  col {c2} nullable",
            f"  fk {c2} -> {t0}.{c1} on_delete cascade",
            "}",
            f"release {r0} {{",
            f"  reads: [{t0}.{c0}, {t0}.{c1}, {t1}.{c2}]",
            f"  writes: [{t0}.{c0}]",
            "}",
            f"release {r1} {{",
            f"  reads: [{t0}.{c0}]",
            f"  soft_deletes: [{t0}]",
            "}",
            f"initial_release {r0}",
            "migration {",
            f"  start_deploy {r1} -> {r0}",
            f"  drop_default {t0}.{c1}",
            "}",
        ]) + "\n"

    if variant == 3:
        cols_seq = [f"{t0}.{c0}", f"{t1}.{c1}", f"{t1}.{c2}"]
        if batch % 2 == 1:
            cols_seq = list(reversed(cols_seq))
        return "\n".join([
            "dialect mysql",
            "horizon 4",
            f"table {t0} {{",
            f"  col {c0} nullable default unique",
            "}",
            f"table {t1} {{",
            f"  col {c1} pk soft_delete",
            f"  col {c2} not_null default",
            f"  fk {c2} -> {t0}.{c0} on_delete restrict",
            "}",
            f"release {r0} {{",
            f"  reads: [{t0}.{c0}, {t1}.{c1}, {t1}.{c2}]",
            f"  writes: [{t1}.{c1}]",
            "}",
            f"release {r1} {{",
            "  reads: []",
            f"  hard_deletes: [{t0}]",
            "}",
            f"initial_release {r0}",
            "migration {",
            *(f"  set_not_null {target} lock_none" for target in cols_seq),
            "}",
        ]) + "\n"

    if variant in (4, 11, 12):
        # Fast horizon-4 probes covering havoc-bool on col_chkval (col 0, col 1, col 2)
        target_col = {4: f"{t0}.{c0}", 11: f"{t0}.{c1}", 12: f"{t1}.{c2}"}[variant]
        return "\n".join([
            "dialect postgres",
            "horizon 4",
            f"table {t0} {{",
            f"  col {c0} nullable default unique",
            f"  col {c1} nullable default unique soft_delete",
            "}",
            f"table {t1} {{",
            f"  col {c2} nullable default unique",
            f"  fk {c2} -> {t0}.{c0} on_delete restrict",
            "}",
            f"release {r0} {{ reads: [] writes: [] }}",
            f"release {r1} {{ reads: [] writes: [] }}",
            f"initial_release {r0}",
            "migration {",
            f"  add_check_not_null {target_col} not_valid",
            f"  validate_check {target_col}",
            f"  set_not_null {target_col}",
            "}",
        ]) + "\n"

    if variant == 10:
        # Fast horizon-5 Postgres probe covering col_uq on cols 0, 1, 2, col_nn/col_chknn (#23, #27) on col 2, AND M21!
        t2 = f"{p}_x"
        x0, x1, x2 = f"{p}_x0", f"{p}_x1", f"{p}_x2"
        fk_steps = [
            f"  add_fk {t2}.{x0} -> {t0}.{c0} on_delete restrict not_valid",
            f"  add_fk {t2}.{x1} -> {t1}.{c1} on_delete restrict not_valid",
            f"  add_fk {t2}.{x2} -> {t1}.{c2} on_delete restrict not_valid",
        ]
        if batch % 2 == 1:
            fk_steps = list(reversed(fk_steps))
        return "\n".join([
            "dialect postgres",
            "horizon 5",
            f"table {t0} {{",
            f"  col {c0} nullable",
            "}",
            f"table {t1} {{",
            f"  col {c1} pk soft_delete",
            f"  col {c2} nullable unique",
            "}",
            f"table {t2} {{",
            f"  col {x0} nullable default",
            f"  col {x1} nullable default",
            f"  col {x2} nullable default",
            "}",
            f"release {r0} {{ reads: [{t0}.{c0}] writes: [{t0}.{c0}, {t1}.{c1}] }}",
            f"release {r1} {{ reads: [] writes: [] }}",
            f"initial_release {r0}",
            "migration {",
            f"  create_index {t0}.{c0} unique concurrently",
            *fk_steps,
            "}",
            "check fk_integrity, read_write_safety",
        ]) + "\n"

    if variant == 5:
        return "\n".join([
            "dialect postgres",
            "horizon 4",
            f"table {t0} {{",
            f"  col {c0} pk",
            f"  col {c1} nullable soft_delete",
            "}",
            f"table {t1} {{",
            f"  col {c2} nullable",
            "}",
            f"release {r0} {{ reads: [] writes: [] }}",
            f"release {r1} {{ reads: [] writes: [] }}",
            f"initial_release {r0}",
            "migration {",
            f"  add_fk {t1}.{c2} -> {t0}.{c0} on_delete restrict not_valid",
            f"  validate_fk {t1}.{c2}",
            f"  create_index {t0}.{c0}",
            "}",
            f"assume !fk_valid({t1}.{c2})",
        ]) + "\n"

    assume_map = {
        6: f"assume check_valid({t0}.{c0})",
        7: f"assume check_valid({t0}.{c1})",
        8: f"assume check_valid({t1}.{c2})",
        9: f"assume !fk_valid({t1}.{c2})",
    }
    return "\n".join([
        "dialect postgres",
        "horizon 1",
        f"table {t0} {{",
        f"  col {c0} pk",
        f"  col {c1} nullable soft_delete",
        "}",
        f"table {t1} {{",
        f"  col {c2} not_null",
        f"  fk {c2} -> {t0}.{c0} on_delete restrict",
        "}",
        f"release {r0} {{ reads: [] writes: [] }}",
        f"release {r1} {{ reads: [] writes: [] }}",
        f"initial_release {r0}",
        assume_map[variant],
    ]) + "\n"


def _targeted_probe(seed: int, index: int) -> tuple[str, dict] | None:
    if index >= 68:
        return None

    mod = index % 34
    batch = index // 34
    # The gate deduplicates whole programs. Keep every 31-bit fresh seed distinct
    # and bound identifier lengths for arbitrary user-supplied integers.
    tag = str(seed) if 0 <= seed < 2**31 else f"x{_rng_for(seed, index).getrandbits(64):016x}"
    # L31 also accepts negative --case indices, which may exceed the TV name limit.
    suffix = f"{tag}_{index}" if index >= 0 else f"n{_rng_for(seed, index).getrandbits(64):016x}"

    if mod <= 9:
        return _l31_probe(suffix, mod, batch), {"kind": f"l31_v{mod}"}

    if mod == 29:
        return _l31_probe(suffix, 10, batch), {"kind": "l31_v10_uq_chknn2"}

    if mod == 30:
        return _l31_probe(suffix, 11, batch), {"kind": "l31_v11_chkval_c1"}

    if mod == 31:
        return _l31_probe(suffix, 12, batch), {"kind": "l31_v12_chkval_c2"}

    p = f"m{tag}_{index}"
    # Slot 10: 12-step linear chain (int_max=12>=10, horizon=12>=10, transitions=12>=12, drop-transition#10/#11, M19, M32, F09, F16)
    if mod == 10:
        t = f"{p}_t"
        c = f"{p}_id"
        return "\n".join([
            "dialect postgres",
            "horizon 12",
            f"table {t} {{ col {c} pk }}",
            "migration {",
            *(f"  drop_fk {t}.{c}" for _ in range(11)),
            f"  create_index {t}.{c}",
            "}",
            "check zero_downtime_lock",
        ]) + "\n", {"kind": "chain_12_steps"}

    # Slot 11: 4-release allow_rollback VIOLATION hitting all 5 enum values + M26 + F02 at depth 8
    if mod == 11:
        t = f"{p}_t"
        c1 = f"{p}_old"
        r0, r1, r2, r3 = f"{p}_r0", f"{p}_r1", f"{p}_r2", f"{p}_r3"
        return "\n".join([
            "dialect postgres",
            "horizon 8",
            f"table {t} {{ col {c1} nullable }}",
            f"release {r0} {{ reads: [] writes: [] }}",
            f"release {r1} {{ reads: [] writes: [] }}",
            f"release {r2} {{ reads: [] writes: [] }}",
            f"release {r3} {{ reads: [{t}.{c1}] writes: [] }}",
            f"initial_release {r0}",
            "migration allow_rollback {",
            f"  start_deploy {r0} -> {r1}",
            f"  start_deploy {r1} -> {r2}",
            f"  start_deploy {r2} -> {r3}",
            f"  start_deploy {r3} -> {r0}",
            f"  complete_deploy {r3} -> {r0}",
            f"  drop_column {t}.{c1}",
            "}",
            "check read_write_safety",
        ]) + "\n", {"kind": "enum5_rollback_violation"}

    # Slot 12: 4-release allow_rollback VERIFIED hitting init-free-enum, havoc-enum, M11, M18
    if mod == 12:
        t0 = f"{p}_t0"
        r0, r1, r2, r3 = f"{p}_r0", f"{p}_r1", f"{p}_r2", f"{p}_r3"
        return "\n".join([
            "dialect postgres",
            "horizon 5",
            f"table {t0} {{",
            "  col id pk",
            "  col c_def not_null",
            "  col c_dnn not_null",
            "}",
            f"release {r0} {{ reads: [] writes: [{t0}.id, {t0}.c_def, {t0}.c_dnn] }}",
            f"release {r1} {{ reads: [] writes: [{t0}.id] }}",
            f"release {r2} {{ reads: [] writes: [] }}",
            f"release {r3} {{ reads: [{t0}.missing_col] writes: [] }}",
            f"initial_release {r0}",
            "migration allow_rollback {",
            f"  set_default {t0}.c_def",
            f"  drop_not_null {t0}.c_dnn",
            f"  start_deploy {r0} -> {r1}",
            "}",
            "check read_write_safety",
        ]) + "\n", {"kind": "enum5_verified_pack"}

    if mod == 13:
        t = f"{p}_t"
        return "\n".join([
            "dialect postgres",
            "horizon 2",
            f"table {t} {{ col id pk; col a nullable }}",
            f"release {p}_r {{ reads: [{t}.a] writes: [] }}",
            f"migration {{ drop_column {t}.a }}",
        ]) + "\n", {"kind": "m01_missing_read"}

    if mod == 14:
        t = f"{p}_t"
        return "\n".join([
            "dialect postgres",
            "horizon 2",
            f"table {t} {{ col id pk default; col a nullable }}",
            f"release {p}_r {{ reads: [] writes: [{t}.a] }}",
            f"migration {{ drop_column {t}.a }}",
        ]) + "\n", {"kind": "m02_missing_write"}

    if mod == 15:
        t = f"{p}_t"
        return "\n".join([
            "dialect postgres",
            "horizon 2",
            f"table {t} {{ col id pk; col req not_null default }}",
            f"release {p}_r {{ reads: [] writes: [{t}.id] }}",
            f"migration {{ drop_default {t}.req }}",
        ]) + "\n", {"kind": "m03_m12_drop_default_unwritten_nn"}

    if mod == 16:
        t = f"{p}_t"
        r0 = f"{p}_v1"
        return "\n".join([
            "dialect postgres",
            "horizon 5",
            f"table {t} {{ col id pk }}",
            f"release {r0} {{ reads: [{t}.id] writes: [{t}.id] }}",
            f"initial_release {r0}",
            "migration {",
            f"  add_column {t}.nc nullable",
            f"  backfill {t}.nc",
            f"  add_check_not_null {t}.nc not_valid",
            f"  validate_check {t}.nc",
            "}",
            "check backfill_safety",
        ]) + "\n", {"kind": "m04_m14_null_reintro"}

    if mod == 17:
        t = f"{p}_t"
        return "\n".join([
            "dialect mysql",
            "horizon 2",
            f"table {t} {{ col id pk }}",
            "migration {",
            f"  add_column {t}.nc nullable",
            f"  set_not_null {t}.nc lock_none",
            "}",
        ]) + "\n", {"kind": "m06_m15_add_col_null_set_nn"}

    if mod == 18:
        t = f"{p}_t"
        return "\n".join([
            "dialect postgres",
            "horizon 1",
            f"table {t} {{ col id pk }}",
            f"migration {{ add_column {t}.bad_nn not_null }}",
        ]) + "\n", {"kind": "m07_add_col_nn_no_def"}

    if mod == 19:
        t = f"{p}_t"
        return "\n".join([
            "dialect mysql",
            "horizon 2",
            f"table {t} {{ col id pk; col old_c nullable }}",
            "migration {",
            f"  rename_column {t}.old_c -> new_c",
            f"  set_not_null {t}.new_c lock_none",
            "}",
        ]) + "\n", {"kind": "m09_rename_preserves_null"}

    if mod == 20:
        t = f"{p}_t"
        return "\n".join([
            "dialect postgres",
            "horizon 1",
            f"table {t} {{ col id pk; col c nullable default }}",
            f"migration {{ add_check_not_null {t}.c }}",
        ]) + "\n", {"kind": "m13_pg_add_check_lock"}

    if mod == 21:
        t = f"{p}_t"
        return "\n".join([
            "dialect mysql",
            "horizon 1",
            f"table {t} {{ col id pk; col c not_null }}",
            f"migration {{ create_index {t}.c unique }}",
        ]) + "\n", {"kind": "m20_mysql_index_lock"}

    if mod == 22:
        t0, t1 = f"{p}_p", f"{p}_c"
        return "\n".join([
            "dialect postgres",
            "horizon 1",
            f"table {t0} {{ col id pk }}",
            f"table {t1} {{ col id pk; col pid not_null }}",
            f"migration {{ add_fk {t1}.pid -> {t0}.id on_delete restrict }}",
        ]) + "\n", {"kind": "m23_pg_add_fk_lock"}

    if mod == 23:
        t0, t1 = f"{p}_p", f"{p}_c"
        return "\n".join([
            "dialect mysql",
            "horizon 1",
            f"table {t0} {{ col id pk }}",
            f"table {t1} {{ col id pk; col pid not_null }}",
            f"migration {{ add_fk {t1}.pid -> {t0}.id on_delete restrict }}",
        ]) + "\n", {"kind": "m24_mysql_add_fk_lock"}

    if mod == 24:
        t0, t1 = f"{p}_p", f"{p}_c"
        return "\n".join([
            "dialect postgres",
            "horizon 1",
            f"table {t0} {{ col id pk }}",
            f"table {t1} {{ col id pk; col pid not_null; fk pid -> {t0}.id on_delete restrict }}",
            f"release {p}_r {{ reads: [] writes: [] hard_deletes: [{t0}] }}",
        ]) + "\n", {"kind": "m27_hard_del_restrict"}

    if mod == 25:
        t0, t1 = f"{p}_p", f"{p}_c"
        return "\n".join([
            "dialect postgres",
            "horizon 1",
            f"table {t0} {{ col id pk; col uq not_null unique }}",
            f"table {t1} {{ col id pk; col ref not_null; fk ref -> {t0}.uq on_delete cascade }}",
            f"migration {{ drop_column {t0}.uq }}",
        ]) + "\n", {"kind": "m08_drop_referenced_col"}

    if mod == 26:
        t = f"{p}_t"
        return "\n".join([
            "dialect postgres",
            "horizon 1",
            f"table {t} {{ col id pk; col c nullable default }}",
            f"migration {{ set_not_null {t}.c }}",
        ]) + "\n", {"kind": "m16_pg_set_nn_lock"}

    if mod == 27:
        t = f"{p}_t"
        return "\n".join([
            "dialect mysql",
            "horizon 1",
            f"table {t} {{ col id pk; col c nullable default }}",
            f"migration {{ set_not_null {t}.c }}",
        ]) + "\n", {"kind": "m17_mysql_set_nn_lock"}

    if mod == 28:
        t0, t1 = f"{p}_u", f"{p}_o"
        r0, r1 = f"{p}_v1", f"{p}_v2"
        return "\n".join([
            "dialect postgres",
            "horizon 4",
            f"table {t0} {{ col id pk; col del nullable soft_delete }}",
            f"table {t1} {{ col id pk; col uid not_null; fk uid -> {t0}.id on_delete restrict }}",
            f"release {r0} {{ reads: [{t1}.id] writes: [] }}",
            f"release {r1} {{ reads: [{t1}.id, {t0}.del] writes: [] soft_deletes: [{t0}] }}",
            f"initial_release {r0}",
            f"migration {{ rolling_deploy {r0} -> {r1} }}",
        ]) + "\n", {"kind": "m25_m30_mixed_pod_sd"}

    if mod == 32:
        t0, t1 = f"{p}_u", f"{p}_o"
        r0, r1 = f"{p}_v1", f"{p}_v2"
        return "\n".join([
            "dialect postgres",
            "horizon 4",
            f"table {t0} {{ col id pk }}",
            f"table {t1} {{ col id pk; col old_fk not_null; fk old_fk -> {t0}.id on_delete restrict }}",
            f"release {r0} {{ reads: [{t1}.id] writes: [] }}",
            f"release {r1} {{ reads: [{t1}.id] writes: [] hard_deletes: [{t0}] }}",
            f"initial_release {r0}",
            "migration {",
            f"  rename_column {t1}.old_fk -> new_fk",
            f"  rolling_deploy {r0} -> {r1}",
            "}",
        ]) + "\n", {"kind": "m33_rename_child_fk"}

    # mod == 33
    t = f"{p}_t"
    return "\n".join([
        "dialect postgres",
        "horizon 1",
        f"table {t} {{ col id pk }}",
        f"migration {{ add_column {t}.code nullable unique }}",
    ]) + "\n", {"kind": "m34_add_col_unique_lock"}


def _random_spec(rng: Random) -> tuple[str, dict]:
    """Randomized valid & invalid `.sqlm` spec generator covering full grammar and 12-col limits."""
    p = f"r{rng.randrange(1000, 9999)}"
    roll = rng.random()

    if roll < 0.16:
        err_kind = rng.randrange(8)
        if err_kind == 0:
            return f"dialect sqlite\ntable {p}_t {{ col id pk }}\n", {"kind": "invalid_dialect"}
        if err_kind == 1:
            return f"horizon 35\ntable {p}_t {{ col id pk }}\n", {"kind": "invalid_horizon"}
        if err_kind == 2:
            return f"table {p}_t {{ col id pk nullable }}\n", {"kind": "invalid_pk_nullable"}
        if err_kind == 3:
            return f"table {p}_t {{ col id pk }}\ninitial_release ghost\n", {"kind": "invalid_init_rel"}
        if err_kind == 4:
            return f"table {p}_t {{ col id pk; fk id -> {p}_t.id }}\n", {"kind": "invalid_self_fk"}
        if err_kind == 5:
            return f"dialect mysql\ntable {p}_t {{ col id pk }}\nmigration {{ create_index {p}_t.id concurrently }}\n", {"kind": "invalid_mysql_concurrently"}
        if err_kind == 6:
            return f"horizon 0\ntable {p}_t {{ col id pk }}\nmigration {{ set_default {p}_t.id }}\n", {"kind": "invalid_short_horizon"}
        return f"table {p}_t {{ col id pk }}\ncheck unknown_policy\n", {"kind": "invalid_policy"}

    if roll < 0.19:
        dialect = rng.choice(["postgres", "mysql"])
        lines = [f"dialect {dialect}", "horizon 2"]
        for ti in range(4):
            lines.append(f"table {p}_t{ti} {{")
            lines.append("  col id pk")
            lines.append("  col a nullable default")
            lines.append("  col b not_null default")
            lines.append("}")
        lines.append(f"release {p}_v1 {{ reads: [{p}_t0.id, {p}_t3.b] writes: [{p}_t0.id, {p}_t1.id] }}")
        lines.append("migration {")
        if dialect == "postgres":
            lines.append(f"  create_index {p}_t2.a concurrently")
        else:
            lines.append(f"  create_index {p}_t2.a lock_none")
        lines.append("}")
        return "\n".join(lines) + "\n", {"kind": "max_4tables_12cols"}

    dialect = rng.choice(["postgres", "mysql"])
    nt = rng.choice([1, 2])
    tables = [f"{p}_t{k}" for k in range(nt)]
    header_lines = [f"dialect {dialect}"]
    lines: list[str] = []

    t_cols: dict[str, list[str]] = {}
    has_sd_t0 = rng.random() < 0.35
    for ti, tn in enumerate(tables):
        nc = rng.randint(2, 3)
        cols = [f"c{k}" for k in range(nc)]
        t_cols[tn] = cols
        lines.append(f"table {tn} {{")
        lines.append("  col c0 pk")
        for ci in range(1, nc):
            mod = rng.choice(["nullable", "nullable default", "not_null default", "not_null", "nullable unique"])
            sd_tag = " soft_delete" if (ti == 0 and ci == nc - 1 and has_sd_t0) else ""
            lines.append(f"  col c{ci} {mod}{sd_tag}")
        if ti == 1 and rng.random() < 0.55:
            od = rng.choice(["restrict", "cascade", "set_null"])
            lines.append(f"  fk c1 -> {tables[0]}.c0 on_delete {od}")
        lines.append("}")

    nr = rng.choice([0, 1, 2])
    rels = [f"{p}_v{k}" for k in range(nr)]
    all_pairs = [(tn, cn) for tn, cs in t_cols.items() for cn in cs]
    has_sdel_rel = False
    for rn in rels:
        rds = rng.sample(all_pairs, rng.randint(0, min(2, len(all_pairs))))
        wrs = rng.sample(all_pairs, rng.randint(0, min(2, len(all_pairs))))
        lines.append(f"release {rn} {{")
        lines.append("  reads: [" + ", ".join(f"{t}.{c}" for t, c in rds) + "]")
        lines.append("  writes: [" + ", ".join(f"{t}.{c}" for t, c in wrs) + "]")
        if has_sd_t0 and rng.random() < 0.3:
            lines.append(f"  soft_deletes: [{tables[0]}]")
            has_sdel_rel = True
        if nt >= 2 and rng.random() < 0.3:
            lines.append(f"  hard_deletes: [{tables[0]}]")
        lines.append("}")
    if rels and rng.random() < 0.8:
        lines.append(f"initial_release {rels[0]}")

    allow_rb = " allow_rollback" if (len(rels) >= 2 and rng.random() < 0.25) else ""
    lines.append(f"migration{allow_rb} {{")
    n_steps = 1 if rng.random() < 0.8 else 2
    exp_steps = 0
    cur_rel_idx = 0
    added_new = False
    renamed_col = False
    for _ in range(n_steps):
        act = rng.choice(["add", "backfill", "set_nn", "idx", "def", "deploy", "drop", "rename", "drop_fk"])
        tn = rng.choice(tables)
        cn = rng.choice(t_cols[tn][1:])
        if act == "add" and not added_new and sum(len(v) for v in t_cols.values()) < 11:
            added_new = True
            am = rng.choice(["nullable", "nullable default", "not_null default", "not_null"])
            lines.append(f"  add_column {tables[0]}.new_c {am}")
            exp_steps += 1
        elif act == "rename" and not renamed_col and sum(len(v) for v in t_cols.values()) < 11:
            renamed_col = True
            lines.append(f"  rename_column {tn}.{cn} -> {cn}_r")
            exp_steps += 1
        elif act == "drop_fk" and nt >= 2:
            lines.append(f"  drop_fk {tables[1]}.c1")
            exp_steps += 1
        elif act == "backfill":
            lines.append(f"  backfill {tn}.{cn}")
            exp_steps += 1
        elif act == "set_nn":
            ln_opt = " lock_none" if (dialect == "mysql" and rng.random() < 0.6) else ""
            if dialect == "postgres" and rng.random() < 0.25:
                lines.append(f"  add_check_not_null {tn}.{cn} not_valid")
                lines.append(f"  validate_check {tn}.{cn}")
                exp_steps += 2
            lines.append(f"  set_not_null {tn}.{cn}{ln_opt}")
            exp_steps += 1
        elif act == "idx":
            uq = " unique" if rng.random() < 0.5 else ""
            lk = (
                " concurrently"
                if (dialect == "postgres" and rng.random() < 0.6)
                else (" lock_none" if (dialect == "mysql" and rng.random() < 0.6) else "")
            )
            lines.append(f"  create_index {tn}.{cn}{uq}{lk}")
            exp_steps += 1
        elif act == "def":
            lines.append(f"  {rng.choice(['set_default', 'drop_default'])} {tn}.{cn}")
            exp_steps += 1
        elif act == "deploy" and cur_rel_idx + 1 < len(rels):
            r_src, r_dst = rels[cur_rel_idx], rels[cur_rel_idx + 1]
            cur_rel_idx += 1
            if rng.random() < 0.7:
                lines.append(f"  rolling_deploy {r_src} -> {r_dst}")
            else:
                lines.append(f"  start_deploy {r_src} -> {r_dst}")
                lines.append(f"  complete_deploy {r_src} -> {r_dst}")
            exp_steps += 2
        elif act == "drop":
            lines.append(f"  drop_column {tn}.{cn}")
            exp_steps += 1
    lines.append("}")

    extra_post = 2 if (rels and (bool(allow_rb) or has_sdel_rel)) else (1 if rels else 0)
    min_h = exp_steps + extra_post
    extra_h = 1 if rng.random() < 0.05 else 0
    header_lines.append(f"horizon {min_h + extra_h}")

    if rng.random() < 0.25:
        pols = rng.sample(
            [
                "read_write_safety",
                "backfill_safety",
                "zero_downtime_lock",
                "fk_integrity",
                "soft_delete_integrity",
            ],
            rng.randint(1, 4),
        )
        lines.append("check " + ", ".join(pols))

    return "\n".join(header_lines + lines) + "\n", {"kind": "random"}


def generate(seed: int, index: int) -> tuple[str, dict]:
    """Deterministically generate `.sqlm` programs exercising all syntax, mutants, and limits."""
    probe = _targeted_probe(seed, index)
    if probe is not None:
        return probe
    return _random_spec(_rng_for(seed, index))

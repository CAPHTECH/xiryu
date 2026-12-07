"""Fault-injection suite for calibrating the `sql_migration` acceptance gate."""
from __future__ import annotations


def _fault_horizon_minus_one(xry_text: str) -> str:
    """Output transform: reduce `.xry` `steps N` to `steps max(0, N - 1)`."""
    out: list[str] = []
    for line in xry_text.splitlines():
        if line.startswith("steps "):
            n = int(line[6:].strip())
            out.append(f"steps {max(0, n - 1)}")
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def _fault_drop_last_forbid(xry_text: str) -> str:
    """Output transform: drop the last `forbid` line when >= 2 `forbid` lines exist."""
    lines = xry_text.splitlines()
    forbid_idxs = [i for i, l in enumerate(lines) if l.startswith("forbid ")]
    if len(forbid_idxs) >= 2:
        drop_i = forbid_idxs[-1]
        lines = [l for i, l in enumerate(lines) if i != drop_i]
    return "\n".join(lines) + "\n"


FAULTS: dict[str, tuple[str, list[tuple[str, str]] | object]] = {
    "F01-atomic-start-deploy": (
        "start_deploy atomically deactivates r1, skipping the mixed-release rolling deploy window",
        [
            (
                '        elif op == "start_deploy":\n'
                '            guard = f"mig_pc=={idx} and rel_active_{step.r1}"\n'
                '            eff.append(f"next.rel_active_{step.r2}")',
                '        elif op == "start_deploy":\n'
                '            guard = f"mig_pc=={idx} and rel_active_{step.r1}"\n'
                '            eff.append(f"not next.rel_active_{step.r1} and next.rel_active_{step.r2}")',
            ),
            (
                '        elif op == "complete_deploy":\n'
                '            guard = f"mig_pc=={idx} and rel_active_{step.r1} and rel_active_{step.r2}"',
                '        elif op == "complete_deploy":\n'
                '            guard = f"mig_pc=={idx} and rel_active_{step.r2}"',
            ),
        ],
    ),
    "F02-drop-rollback-action": (
        "omits `act_rollback` action even when `migration allow_rollback` is declared",
        [
            (
                '    if has_rb_var:\n'
                '        rb_eff = [_iff(f"rel_active_{r.name}", f"prev_rel==rel_{r.name}") for r in spec.releases]\n'
                '        rb_eff.append("next.prev_rel==rel_none")\n'
                '        action_lines.append("action act_rollback: mig_pc > 0 and prev_rel!=rel_none => " + " and ".join(rb_eff))',
                "    if False:\n        pass",
            )
        ],
    ),
    "F03-write-skip-unwritten-nn": (
        "omits unwritten NOT NULL / CHECK NOT NULL column failure check in `app_write`",
        [
            (
                '                    unwritten_nn = f"(col_ex_{s} and (col_nn_{s} or col_chknn_{s}) and not col_def_{s})"\n'
                '                    write_rw_bad.append(unwritten_nn)',
                "                    pass",
            )
        ],
    ),
    "F04-write-skip-null-reintro": (
        "omits re-introducing `col_null = true` from old writers in `app_write`",
        [
            (
                '                    null_reintro = f"(col_ex_{s} and not col_def_{s} and not col_nn_{s} and not col_chknn_{s})"\n'
                '                    write_eff.append(_iff(f"col_null_{s}", f"col_null_{s} or {null_reintro}"))',
                "                    pass",
            )
        ],
    ),
    "F05-add-col-skip-init-null": (
        "leaves `col_null` false when adding a nullable column without default",
        [
            (
                "            init_null_on_add = not step.has_def",
                "            init_null_on_add = False",
            )
        ],
    ),
    "F06-backfill-skip-clear-null": (
        "`backfill` fails to clear `col_null`",
        [
            (
                '        elif op == "backfill":\n'
                '            s = _col_suf(step.table, step.col)\n'
                '            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))\n'
                '            eff.append(_iff(f"col_null_{s}", f"not col_ex_{s} and col_null_{s}"))',
                '        elif op == "backfill":\n'
                '            s = _col_suf(step.table, step.col)\n'
                '            eff.append(_iff("err_rw", f"err_rw or not col_ex_{s}"))',
            )
        ],
    ),
    "F07-pg-set-nn-skip-lock": (
        "omits Postgres blocking-lock error on `set_not_null` without validated check constraint",
        [
            (
                '            if spec.dialect == "postgres":\n'
                '                pg_lock_cond = f"(col_ex_{s} and not (col_chknn_{s} and col_chkval_{s}))"\n'
                '                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or {pg_lock_cond}"))',
                '            if spec.dialect == "postgres":\n'
                '                pass',
            )
        ],
    ),
    "F08-mysql-set-nn-skip-lock": (
        "omits MySQL blocking-lock error on `set_not_null` without `lock_none`",
        [
            (
                '                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or {pg_lock_cond}"))\n'
                '            elif spec.dialect == "mysql" and not step.lock_none:\n'
                '                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or col_ex_{s}"))',
                '                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or {pg_lock_cond}"))\n'
                '            elif spec.dialect == "mysql" and False:\n'
                '                pass',
            )
        ],
    ),
    "F09-pg-index-skip-concurrently": (
        "omits Postgres blocking-lock error on `create_index` without `concurrently`",
        [
            (
                '            if spec.dialect == "postgres" and not step.concurrently:\n'
                '                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or col_ex_{s}"))',
                '            if spec.dialect == "postgres" and False:\n'
                '                pass',
            )
        ],
    ),
    "F10-add-fk-skip-parent-uq": (
        "omits parent column uniqueness check (`col_uq`) on `add_fk`",
        [
            (
                '            fk_ok = f"(col_ex_{sc} and col_ex_{sp} and col_uq_{sp})"',
                '            fk_ok = f"(col_ex_{sc} and col_ex_{sp})"',
            )
        ],
    ),
    "F11-drop-col-skip-fk-check": (
        "omits referenced parent FK integrity check on `drop_column`",
        [
            (
                '            parent_fks = [k for k, e in enumerate(spec.fk_universe) if (e.pt, e.pc) == (step.table, step.col)]\n'
                '            if parent_fks:\n'
                '                eff.append(_iff("err_fk_integrity", "err_fk_integrity or " + _disj([f"fk_act_{k}" for k in parent_fks])))',
                "            pass",
            )
        ],
    ),
    "F12-hard-del-skip-set-null-nn": (
        "omits `on_delete set_null` + NOT NULL child column check in `app_hard_delete`",
        [
            (
                '                    hd_bad.append(f"(fk_act_{k} and (col_nn_{sfk} or col_chknn_{sfk}))")',
                "                    pass",
            )
        ],
    ),
    "F13-soft-del-skip-cascade": (
        "omits physical `on_delete cascade` incompatibility check in `app_soft_delete`",
        [
            (
                '                casc_fks = [k for k, e in enumerate(spec.fk_universe) if e.pt == tn and e.on_delete == "cascade"]\n'
                '                if casc_fks:\n'
                '                    casc_disj = _disj([f"fk_act_{k}" for k in casc_fks])\n'
                '                    sd_eff.append(_iff("err_soft_delete", f"err_soft_delete or (col_ex_{s_sd} and {casc_disj})"))',
                "                pass",
            )
        ],
    ),
    "F14-read-skip-soft-del-join": (
        "omits soft-deleted parent filter check in `app_read`",
        [
            (
                '        if sd_orphan_terms:\n'
                '            read_eff.append(_iff("err_soft_delete", "err_soft_delete or " + _disj(sd_orphan_terms)))',
                "        if False:\n            pass",
            )
        ],
    ),
    "F15-assume-init-only": (
        "enforces `assume` only at step 0 (`init`) instead of at every step (`rule`)",
        [
            (
                '    for conj in spec.assumes:\n'
                '        expr = " and ".join(_xry_assume_atom(a, spec.fk_universe) for a in conj)\n'
                '        lines.append(f"rule {expr}")',
                '    for conj in spec.assumes:\n'
                '        expr = " and ".join(_xry_assume_atom(a, spec.fk_universe) for a in conj)\n'
                '        lines.append(f"init {expr}")',
            )
        ],
    ),
    "F16-out-horizon-minus-one": (
        "output transform: truncates `.xry` `steps N` to `steps max(0, N - 1)`",
        _fault_horizon_minus_one,
    ),
    "F17-out-drop-last-forbid": (
        "output transform: drops the last `forbid` policy directive",
        _fault_drop_last_forbid,
    ),
    "F18-rename-col-clear-child-fk": (
        "`rename_column` clears active child foreign keys instead of transferring them to the new column",
        [
            (
                '            fk_src_for_new: dict[int, int] = {}\n'
                '            for k_old, e in enumerate(spec.fk_universe):\n'
                '                if (e.ct, e.fkc) == (step.table, step.col):\n'
                '                    k_new = spec.fk_universe.index(FKEdge(step.table, step.new_col, e.pt, e.pc, e.on_delete))\n'
                '                    fk_src_for_new[k_new] = k_old\n'
                '            for k, e in enumerate(spec.fk_universe):\n'
                '                if k in fk_src_for_new:\n'
                '                    k_old = fk_src_for_new[k]\n'
                '                    eff.append(_iff(f"fk_act_{k}", f"({ok} and fk_act_{k_old}) or (not {ok} and fk_act_{k})"))\n'
                '                    eff.append(_iff(f"fk_val_{k}", f"({ok} and fk_val_{k_old}) or (not {ok} and fk_val_{k})"))\n'
                '                elif (e.ct, e.fkc) in ((step.table, step.col), (step.table, step.new_col)):\n'
                '                    eff.append(_iff(f"fk_act_{k}", f"not {ok} and fk_act_{k}"))\n'
                '                    eff.append(_iff(f"fk_val_{k}", f"not {ok} and fk_val_{k}"))',
                '            for k, e in enumerate(spec.fk_universe):\n'
                '                if (e.ct, e.fkc) == (step.table, step.col):\n'
                '                    eff.append(_iff(f"fk_act_{k}", f"not {ok} and fk_act_{k}"))\n'
                '                    eff.append(_iff(f"fk_val_{k}", f"not {ok} and fk_val_{k}"))',
            )
        ],
    ),
    "F19-add-col-unique-skip-lock": (
        "omits blocking-lock error on `add_column ... unique`",
        [
            (
                '            if step.is_uq:\n'
                '                eff.append(_iff("err_blocking_lock", f"err_blocking_lock or not {ex}"))',
                '            if False:\n'
                '                pass',
            )
        ],
    ),
}

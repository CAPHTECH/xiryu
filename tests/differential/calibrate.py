#!/usr/bin/env python3
"""Calibration: inject known faults into temporary copies of the Rust parser, CNF encoder and verifier and
check that the differential runner detects each one. The real compiler is never
modified.

  python3 tests/differential/calibrate.py --count 2000 --seed 3
Exit code 0 iff every fault is detected (>= 1 MISMATCH) and the unmodified
compiler produces no MISMATCH on the same specs.

The corpus is the `count` generated specs (gen.spec_at(seed, i), single- and multi-file)
plus the fixed targeted LTL specs of targeted.py at steps 1..13; the output splits each
fault's mismatches into `gen=` and `targeted=`.
"""
from __future__ import annotations

import argparse
import collections
import multiprocessing as mp
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gen  # noqa: E402
import harness  # noqa: E402
import targeted  # noqa: E402

_TARGETED = targeted.instances()

FAULTS = {
    "F1-drop-init": 'init clauses not emitted',
    "F2-trans-off-by-one": 'transition relation only unrolled for t < steps-1 (last step unconstrained)',
    "F3-imp-polarity": '`A -> B` encoded with un-negated antecedent',
    "F4-drop-loopback": 'LTL loop-back equality s_l == s_N not enforced',
    "F5-rule-off-by-one": 'rules not enforced at the last step',
    "F6-step-no-safe-prefix": 'inductive step does not assume the prefix states are safe',
    "F7-enum-at-least-one": 'enum/int one-hot loses its at-least-one clause',
    "F8-base-depth-short": 'k-induction base case stops one step short (depths 0..steps-1)',
    "F9-mangled-atom-names": 'CNF slots keyed by the string `name__value` again (a==_x and a_==x share a variable)',
    "F10-duplicate-enum-value": 'duplicate enum members accepted',
    "F11-redeclaration": 'a name may be declared twice (also across var/enum/int)',
    "F12-drop-frame-condition": 'automatic frame conditions omitted for unmodified vars in action',
    "F13-drop-fairness": 'justice and compassion constraints omitted in LTL lasso',
    "F14-drop-product-bits": 'completeness check omits product monitor/fairness bits from vertex distinctness',
    "F15-drop-fair-run": 'fair-run check degenerates to the sanity check (no VACUOUS for runs without a fair lasso)',
    "F16-splitlines": 'spec lines split with str.splitlines (\\v, \\f, U+2028, ... become line breaks)',
    "F17-reserved-enum-value": 'reserved words accepted as enum values',
    "T1-iff-negated-ignored": 'negated compound `<->` encoded as the positive biconditional',
    "T2-tseitin-one-sided": 'Tseitin variable of a compound `<->` side only implies the subformula (z -> ast)',
    "T3-or-compound-sign": 'selector of a compound `or` branch emitted with the wrong sign',
    "T6-and-or-swapped": '`or` binds tighter than `and`',
    "T7-imp-left-assoc": '`->` parsed left-associative',
    "T13-iff-neg-simple-wrong": 'wrong NNF for a negated `<->` of two literals',
    "F18-arith-wrong-op": 'integer addition `+` evaluated as subtraction `-`',
    "A1-fast-eq-out-of-range-ignored": "`v == f(u)` shortcut: a value of u whose result leaves v's range is not excluded",
    "A2-general-unsat-combo-skipped": 'general multi-variable lowering: combinations with no satisfying value are not excluded',
    "A3-arith-next-not-modified": "`next.v` inside an integer comparison does not exclude v from the action's automatic frame",
    "A6-fast-ne-as-eq": '`v != f(u)` shortcut encodes `v == f(u)`',
    "I1-included-rules-dropped": '`rule` lines of included files are ignored',
    "I2-diamond-not-deduplicated": 'a file included again after it was expanded is expanded twice (no diamond deduplication)',
    "I3-include-relative-to-root": 'nested `include` resolved relative to the top-level spec instead of the including file',
    "L1-distinct-drop-ph": 'ltl_complete simple-path distinctness ignores the fairness-phase tracker `ph`',
    "L2-justice-at-loop-start": 'a justice constraint may only be satisfied at the loop start (not anywhere in the loop)',
    "L3-ae-goal-false-from-0": 'always_eventually: the goal must be false from step 0 (not from the loop start) on the loop',
    "L4-ae-drop-bv-cyc": 'always_eventually: the in-loop trigger counterexample (bv_cyc) is not a bad case',
}


# Insert fault selectors only into a temporary source tree. Build once, then select
# one mutation per worker by executable name. The shipped worker has no switches.
PARSER_FAULTS = {
    "F7": [("clauses.push(BoolAst::Or(pos_lits));", "if !FAULT { clauses.push(BoolAst::Or(pos_lits)); }")],
    "F10": [("if !seen_v.insert(v.clone())", "if !FAULT && !seen_v.insert(v.clone())")],
    "F11": [("if decl_by.contains_key(name) {", "if !FAULT && decl_by.contains_key(name) {")],
    "F12": [("if !frame_vars.is_empty() {", "if !FAULT && !frame_vars.is_empty() {")],
    "F17": [("                if is_reserved(v) {", "                if !FAULT && is_reserved(v) {")],
    "T6": [('while self.peek() == Some("or")', 'while self.peek() == Some(if FAULT {"and"} else {"or"})'),
           ('while self.peek() == Some("and")', 'while self.peek() == Some(if FAULT {"or"} else {"and"})'),
           ("Ok(RawBool::Or(items))\n    }\n\n    fn parse_conj",
            "Ok(if FAULT {RawBool::And(items)} else {RawBool::Or(items)})\n    }\n\n    fn parse_conj"),
           ("Ok(RawBool::And(items))\n    }\n\n    fn parse_unary",
            "Ok(if FAULT {RawBool::Or(items)} else {RawBool::And(items)})\n    }\n\n    fn parse_unary")],
    "T7": [("let lhs = self.parse_disj()?;", """let lhs = self.parse_disj()?;
        if FAULT {
            let mut node = lhs;
            while self.peek() == Some("->") {
                self.take(None)?;
                node = RawBool::Imp(Box::new(node), Box::new(self.parse_disj()?));
            }
            return Ok(node);
        }""")],
    "F18": [("let res = if *op == '+'", "let res = if (*op == '+') != FAULT")],
    "A1": [("} else {\n                        clauses.push(RawBool::Ast(BoolAst::Lit {\n                            positive: false,",
            "} else if !FAULT {\n                        clauses.push(RawBool::Ast(BoolAst::Lit {\n                            positive: false,")],
    "A2": [("if falsified {", "if falsified && FAULT {continue;} if falsified {")],
    "A3": [("if is_next {\n            self.next_vars.insert(name.clone());\n        }\n        Ok(SymIntAst::Var",
            "if !FAULT && is_next {\n            self.next_vars.insert(name.clone());\n        }\n        Ok(SymIntAst::Var")],
    "A6": [("positive: false,\n                            is_next: t_next,",
            "positive: FAULT,\n                            is_next: t_next,")],
}

INCLUDE_FAULTS = {
    "F16": [(r"text.split('\n').enumerate()",
             r"""text.split(|ch| ch == '\n' || (FAULT && matches!(ch, '\x0b'|'\x0c'|'\x1c'..='\x1e'|'\u{85}'|'\u{2028}'|'\u{2029}'))).enumerate()""")],
    "I1": [("if !is_inc {", 'if FAULT && depth > 0 && trimmed.starts_with("rule ") {continue;} if !is_inc {')],
    "I2": [("if seen_done.contains(&target) {", "if !FAULT && seen_done.contains(&target) {")],
    "I3": [("if depth == 0 { base_dir }", "if FAULT || depth == 0 { base_dir }")],
}


CNF_FAULTS = {
    "F1": [("if include_init {", "if include_init && !FAULT {")],
    "F2": [("for t in 0..steps {\n        for expr in &spec.transitions",
            "for t in 0..steps.saturating_sub(FAULT as usize) {\n        for expr in &spec.transitions")],
    "F3": [("make_or(vec![to_nnf(lhs, true), to_nnf(rhs, false)])",
            "make_or(vec![to_nnf(lhs, !FAULT), to_nnf(rhs, false)])")],
    "F4": [("let vl = (l * width + i + 1) as i32;", "if FAULT { continue; } let vl = (l * width + i + 1) as i32;")],
    "F5": [("for t in 0..=steps {\n        for expr in &spec.rules",
            "for t in 0..=steps {\n        if FAULT && t == steps { continue; } for expr in &spec.rules")],
    "F6": [("if inductive_step {", "if inductive_step && !FAULT {")],
    # Reproduce collisions in the emitter only. The decoder keeps the original slots.
    "F9": [("struct BaseEnv {", "struct BaseEnv { aliases: Vec<usize>,"),
           ("Ok(BaseEnv {", r"""let mut aliases: Vec<_> = (0..width).collect();
    if FAULT {
        let mut seen = std::collections::HashMap::new();
        for d in &spec.decls {
            for (i, &slot) in d.atom_slots.iter().enumerate() {
                let key = match d.values.get(i) {
                    Some(Val::Enum(v)) => format!("{}__{v}", d.name),
                    Some(Val::Int(v)) => format!("{}__{v}", d.name),
                    _ => d.name.clone(),
                };
                aliases[slot] = *seen.entry(key).or_insert(slot);
            }
        }
    }
    Ok(BaseEnv { aliases,"""),
           ("step * self.width + atom_idx + 1", "step * self.width + self.aliases[atom_idx] + 1")],
    "F13": [("emitter.clauses.push(j_sats.clone());", "if !FAULT { emitter.clauses.push(j_sats.clone()); }"),
            ("emitter.clauses.push(disj);", "if !FAULT { emitter.clauses.push(disj); }")],
    "F14": [("bools.extend_from_slice(&extra_bools[t]);", "if !FAULT { bools.extend_from_slice(&extra_bools[t]); }"),
            ("onehots.extend(extra_onehots[t].iter().cloned());",
             "if !FAULT { onehots.extend(extra_onehots[t].iter().cloned()); }")],
    "T1": [("if !*negated {", "if FAULT || !*negated {")],
    "T2": [("let neg_nnf = to_nnf(ast, true);\n        self.emit_implies(&[-z], &pos_nnf, t)?;\n        self.emit_implies(&[z], &neg_nnf, t)?;",
            "let neg_nnf = to_nnf(ast, true);\n        self.emit_implies(&[-z], &pos_nnf, t)?;\n        if !FAULT { self.emit_implies(&[z], &neg_nnf, t)?; }")],
    "T3": [("self.emit_implies(&[-z], comp, t)?;", "self.emit_implies(&[if FAULT {z} else {-z}], comp, t)?;")],
    "T13": [("make_and(vec![\n                        make_or(vec![a_pos, b_pos]),",
             """if FAULT { return make_or(vec![make_and(vec![a_pos,b_pos]),make_and(vec![a_neg,b_neg])]); }
                    make_and(vec![
                        make_or(vec![a_pos, b_pos]),""")],
    "L1": [("extra_onehots[t].push(ph[t].clone());", "if !FAULT { extra_onehots[t].push(ph[t].clone()); }")],
    "L2": [("vec![-jv, in_loop[t]]", "vec![-jv, if FAULT {lvs[t]} else {in_loop[t]}]")],
    "L3": [("vec![-ngf_loop, -lv, ngf[l]]", "vec![-ngf_loop, -lv, ngf[if FAULT {0} else {l}]]")],
    "L4": [("bad_vars.push(bv_cyc);", "if !FAULT { bad_vars.push(bv_cyc); }")],
}

VERIFY_FAULTS = {
    "F8": [("let base_count = spec.steps + 1;",
            "let base_count = spec.steps + if FAULT && spec.mode == Mode::Induction {0} else {1};")],
    "F15": [("let fair = build_ltl_lasso_cnf(spec, false).map_err(SolveError::Tool)?;",
             "let fair = if FAULT { sanity_cnf(spec) } else { build_ltl_lasso_cnf(spec, false) }.map_err(SolveError::Tool)?;")],
}


def build_mutants(outdir: Path) -> None:
    root = HERE.parent.parent
    forge = outdir / "xiryu-forge-rs"
    fault_specs = (
        ("src/xry_parser.rs", PARSER_FAULTS),
        ("crates/xiryu-decl-ir/src/expr.rs", INCLUDE_FAULTS),
        ("src/cnf.rs", CNF_FAULTS),
        ("src/verify.rs", VERIFY_FAULTS),
    )
    # Validate and prepare patched sources before copying/building so a pattern mismatch never leaves partial dirs.
    patched: list[tuple[str, str]] = []
    for rel, faults in fault_specs:
        src = (root / "xiryu-forge-rs" / rel).read_text(encoding="utf-8")
        for code, edits in faults.items():
            for old, new in edits:
                if src.count(old) != 1:
                    raise SystemExit(f"{code}: expected exactly one match in {rel} for {old!r}")
                src = src.replace(old, new.replace("FAULT", f'inject("{code}")'))
        src += """
fn inject(code: &str) -> bool {
    static NAME: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    NAME.get_or_init(|| std::env::current_exe().unwrap().file_stem().unwrap().to_str().unwrap().to_owned()) == code
}
"""
        patched.append((rel, src))
    shutil.copytree(root / forge.name, forge, ignore=shutil.ignore_patterns("target", ".git"))
    for name in ("declarative_templates", "guard_packs", "prompts"):
        shutil.copytree(root / "xiryu-forge" / name, outdir / "xiryu-forge" / name)
    for rel, src in patched:
        (forge / rel).write_text(src, encoding="utf-8")
    target = forge / "target"
    subprocess.run(["cargo", "build", "--offline", "--locked", "--bin", "xiryu-forge",
                    "--target-dir", str(target.resolve())], cwd=forge, check=True)
    exe = ".exe" if os.name == "nt" else ""
    for name in FAULTS:
        code = name.split("-")[0]
        os.link(target / "debug" / ("xiryu-forge" + exe), outdir / (code + exe))


def make_faulty(name: str, outdir: Path) -> Path:
    if name not in FAULTS:
        raise ValueError(f"unknown fault {name}")
    worker = outdir / (name.split("-")[0] + (".exe" if os.name == "nt" else ""))
    if not worker.exists():
        build_mutants(outdir)
    return worker.resolve()


_CURRENT: list = [object(), None]  # (compiler path, runner) installed in this process


def _init_worker():
    sys.dont_write_bytecode = True


def _classify_one(item) -> tuple[int | str, str]:
    """index (int: generated spec, str: targeted.py instance) -> category."""
    compiler, seed, index = item
    if _CURRENT[0] != compiler:  # harness.setup_env selects the Rust worker process-wide
        _CURRENT[:] = [compiler, harness.setup_env(compiler)]
    if isinstance(index, str):
        return index, harness.classify(_TARGETED[index], _CURRENT[1], ())[0]
    text, meta = gen.spec_at(seed, index)
    return index, harness.classify(text, _CURRENT[1], meta["tags"], meta.get("files"))[0]


def _bad(cat: str) -> bool:
    return cat.startswith(("MISMATCH", "GEN"))


def run_set(compiler: str | None, seed: int, count: int, pool=None) -> dict[int | str, str]:
    """index -> category for generated specs 0 .. count-1 and the targeted instances."""
    items = [(compiler, seed, i) for i in range(count)] + [(compiler, seed, k) for k in _TARGETED]
    it = map(_classify_one, items) if pool is None else pool.imap_unordered(_classify_one, items, chunksize=8)
    return dict(it)


def calibrate(seed: int, count: int, faults=None, outdir: Path | None = None,
              workers: int | None = None) -> dict:
    sys.dont_write_bytecode = True
    results = {}
    tmp = tempfile.TemporaryDirectory(dir=os.environ.get("XIRYU_DIFF_TMP"))
    outdir = outdir or Path(tmp.name)
    workers = workers if workers is not None else min(16, mp.cpu_count())
    pool = mp.Pool(workers, initializer=_init_worker) if workers > 1 else None
    try:
        base = run_set(None, seed, count, pool)
        results["baseline"] = collections.Counter(base.values())
        # A spec on which the unmodified compiler already mismatches says nothing about a
        # fault: it is excluded from the fault's counts (reported as EXCLUDED-baseline).
        for name in faults or FAULTS:
            got = run_set(str(make_faulty(name, outdir)), seed, count, pool)
            results[name] = collections.Counter(
                "EXCLUDED-baseline" if _bad(base[i]) else cat for i, cat in got.items())
            results.setdefault("_targeted", {})[name] = sum(
                1 for i, cat in got.items() if isinstance(i, str) and cat.startswith("MISMATCH") and not _bad(base[i]))
    finally:
        if pool is not None:
            pool.close()
            pool.join()
        harness.setup_env(None)
        _CURRENT[:] = [object(), None]
        tmp.cleanup()
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--count", type=int, default=2000)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--fault", action="append", default=None, help="run only these faults")
    args = ap.parse_args(argv)
    t0 = time.time()
    res = calibrate(args.seed, args.count, faults=args.fault, workers=args.workers)
    ok = True
    print(f"seed={args.seed} count={args.count} runtime={time.time() - t0:.1f}s")
    for name, c in res.items():
        if name.startswith("_"):
            continue
        mism = sum(v for k, v in c.items() if k.startswith("MISMATCH"))
        desc = FAULTS.get(name, "unmodified compiler")
        detected = mism > 0
        if name == "baseline":
            gen_bad = sum(v for k, v in c.items() if k.startswith("GEN"))
            ok &= not detected and not gen_bad
            mism += gen_bad
        else:
            ok &= detected
        kinds = ", ".join(f"{k}={v}" for k, v in sorted(c.items()) if k.startswith(("MISMATCH", "GEN")))
        tgt = res.get("_targeted", {}).get(name)
        split = f" (gen={mism - tgt} targeted={tgt})" if tgt is not None else ""
        print(f"  {name:26s} mismatches={mism:5d}{split} {'DETECTED' if detected else 'not detected'}  [{desc}] {kinds}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

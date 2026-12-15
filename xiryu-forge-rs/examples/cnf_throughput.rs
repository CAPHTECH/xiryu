//! CNF-generation throughput probe (Issue #1 Phase 1; its Python A/B driver `benchmarks/bench_issue1_acceptance.py` was removed in Issue #137 Phase 1b).
//!
//! Usage: `cnf_throughput <spec.xry> <iterations> [dump.cnf]`
//!
//! Each iteration does what `verify::verify_spec` does before it starts a solver: parse the
//! `.xry` text, build the sanity CNF, the fair-run CNF (LTL modes), every phase CNF, and
//! serialize each one to DIMACS bytes. No solver or kernel is started, so the time is CNF
//! generation only. Prints one JSON line: iterations, seconds, and total phases/clauses/vars/bytes
//! per iteration. With `dump.cnf`, the DIMACS of the first iteration is written there (all phases
//! concatenated) so the benchmark can check that Python and Rust emit byte-identical CNF.
//!
//! This is a measurement harness only: it is not part of the `xiryu` / `xiryu-forge` binaries.

use std::time::Instant;

use xiryu_forge_rs::cnf::{
    build_ltl_completeness_cnf, build_ltl_lasso_cnf, build_safety, sanity_cnf, CompProp, CompiledCnf, Mode,
};
use xiryu_forge_rs::xry_parser::parse_xry_spec;

fn all_cnfs(text: &str) -> Result<Vec<CompiledCnf>, String> {
    let spec = parse_xry_spec(text)?;
    let mut out = vec![sanity_cnf(&spec)?];
    if matches!(spec.mode, Mode::Ltl | Mode::LtlComplete) {
        out.push(build_ltl_lasso_cnf(&spec, false)?);
        out.push(build_ltl_lasso_cnf(&spec, true)?);
        if spec.mode == Mode::LtlComplete {
            for ev in &spec.eventuallies {
                out.push(build_ltl_completeness_cnf(&spec, CompProp::Eventually(ev))?);
            }
            for (tr, gl) in &spec.always_eventuallies {
                out.push(build_ltl_completeness_cnf(&spec, CompProp::AlwaysEventually(tr, gl))?);
            }
        }
    } else {
        for d in 0..=spec.steps {
            out.push(build_safety(&spec, d, true, false)?);
        }
        if spec.mode == Mode::Induction {
            out.push(build_safety(&spec, spec.steps + 1, false, true)?);
        }
    }
    Ok(out)
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.len() != 3 && args.len() != 4 {
        eprintln!("usage: cnf_throughput <spec.xry> <iterations> [dump.cnf]");
        std::process::exit(2);
    }
    let text = match std::fs::read_to_string(&args[1]) {
        Ok(t) => t,
        Err(e) => {
            eprintln!("cannot read {}: {e}", args[1]);
            std::process::exit(2);
        }
    };
    let iters: usize = match args[2].parse() {
        Ok(n) if n > 0 => n,
        _ => {
            eprintln!("iterations must be a positive integer");
            std::process::exit(2);
        }
    };
    let (mut clauses, mut vars, mut bytes, mut phases) = (0usize, 0usize, 0usize, 0usize);
    let mut dump: Vec<u8> = Vec::new();
    let t0 = Instant::now();
    for i in 0..iters {
        let cnfs = match all_cnfs(&text) {
            Ok(c) => c,
            Err(e) => {
                eprintln!("{e}");
                std::process::exit(2);
            }
        };
        for c in &cnfs {
            let dimacs = c.to_dimacs_bytes();
            if i == 0 {
                clauses += c.clauses.len();
                vars += c.num_vars;
                bytes += dimacs.len();
                phases += 1;
                if args.len() == 4 {
                    dump.extend_from_slice(&dimacs);
                }
            }
            std::hint::black_box(&dimacs);
        }
    }
    let secs = t0.elapsed().as_secs_f64();
    if args.len() == 4 {
        if let Err(e) = std::fs::write(&args[3], &dump) {
            eprintln!("cannot write {}: {e}", args[3]);
            std::process::exit(2);
        }
    }
    println!(
        "{{\"iterations\": {iters}, \"seconds\": {secs:.6}, \"phases\": {phases}, \"clauses\": {clauses}, \
         \"vars\": {vars}, \"dimacs_bytes\": {bytes}}}"
    );
}

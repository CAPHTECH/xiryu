use std::env;
use std::fs;
use std::io::{self, Read};
use std::process;

type Lit = i32;
type Clause = Vec<Lit>;

/// Canonical decimal digits: `0`, or a nonzero digit followed by digits (no sign, no
/// leading zero).
fn is_canonical_digits(s: &str) -> bool {
    match s.as_bytes() {
        [b'0'] => true,
        [b'1'..=b'9', rest @ ..] => rest.iter().all(u8::is_ascii_digit),
        _ => false,
    }
}

/// Parse one DIMACS literal, canonical spelling only: exactly `0` (the terminator), or
/// `-?[1-9][0-9]*`. `-0`, `+0`, `00`, `+1`, `01`, `-01` are rejected, so the terminator is a
/// token, not any text that happens to denote zero. `i32::MIN` is rejected: its variable
/// (2^31) has no positive literal in `i32`, and negating it overflows.
fn parse_lit(tok: &str) -> Option<Lit> {
    let digits = tok.strip_prefix('-').unwrap_or(tok);
    if !is_canonical_digits(digits) || tok == "-0" {
        return None;
    }
    tok.parse::<Lit>().ok().filter(|&l| l != Lit::MIN)
}

/// A header count: canonical non-negative decimal.
fn parse_count(tok: &str) -> Option<usize> {
    if !is_canonical_digits(tok) {
        return None;
    }
    tok.parse().ok()
}

#[derive(Debug)]
enum ProofStep {
    Add(Clause),
    Delete(Clause),
}

fn parse_cnf(content: &str) -> Result<(usize, Vec<Clause>), String> {
    let mut num_vars = 0;
    let mut clauses = Vec::new();
    let mut current = Vec::new();
    let mut header_clauses: Option<usize> = None;

    for line in content.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('c') {
            continue;
        }
        if line.split_whitespace().next() == Some("p") {
            // A header is any line whose first token is `p`; it must then be exactly
            // `p cnf <nvars> <nclauses>` (any whitespace between the four tokens).
            let parts: Vec<&str> = line.split_whitespace().collect();
            if parts.len() != 4 || parts[1] != "cnf" {
                return Err("Invalid DIMACS header".into());
            }
            if header_clauses.is_some() {
                return Err("Duplicate DIMACS header".into());
            }
            num_vars = parse_count(parts[2]).ok_or("Invalid var count")?;
            header_clauses = Some(parse_count(parts[3]).ok_or("Invalid clause count")?);
            continue;
        }
        for tok in line.split_whitespace() {
            let lit: Lit = parse_lit(tok).ok_or_else(|| format!("Invalid literal: {}", tok))?;
            if lit == 0 {
                clauses.push(std::mem::take(&mut current));
            } else {
                let var = lit.unsigned_abs() as usize;
                if var > num_vars {
                    num_vars = var;
                }
                current.push(lit);
            }
        }
    }
    if !current.is_empty() {
        // A clause must be terminated by 0. Accepting an unterminated (e.g. truncated) last
        // clause would certify a *stronger* formula than the one written.
        return Err("Last clause is not terminated by 0".into());
    }
    if let Some(n) = header_clauses {
        // A file contradicting its own header (e.g. a stray "0" line = an extra empty clause)
        // is malformed; it must not be certified as some other formula.
        if clauses.len() != n {
            return Err(format!("Clause count mismatch: header says {}, found {}", n, clauses.len()));
        }
    }
    Ok((num_vars, clauses))
}

/// Text DRAT, one strict grammar: every non-empty, non-comment line is `[d] lit* 0`, i.e. an
/// optional `d`, then literals, then exactly one terminating `0` as the last token. Every token
/// after the optional `d` goes through `parse_lit`. A line without its `0` (e.g. a truncated
/// certificate) or with anything after the `0` is a parse error, never a proof step.
fn parse_drat(content: &str) -> Result<Vec<ProofStep>, String> {
    let mut steps = Vec::new();
    for (lineno, line) in content.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('c') {
            continue;
        }
        let mut tokens = line.split_whitespace().peekable();
        let is_delete = tokens.peek() == Some(&"d");
        if is_delete {
            tokens.next();
        }
        let mut clause = Vec::new();
        let mut terminated = false;
        for (i, tok) in tokens.enumerate() {
            let what = if i == 0 && !is_delete { "token" } else { "literal" };
            let lit: Lit = parse_lit(tok).ok_or_else(|| format!("Invalid proof {}: {}", what, tok))?;
            if terminated {
                return Err(format!("Line {}: token after terminating 0: {}", lineno + 1, tok));
            }
            if lit == 0 {
                terminated = true;
            } else {
                clause.push(lit);
            }
        }
        if !terminated {
            return Err(format!("Line {}: proof line is not terminated by 0", lineno + 1));
        }

        if is_delete {
            steps.push(ProofStep::Delete(clause));
        } else {
            steps.push(ProofStep::Add(clause));
        }
    }
    Ok(steps)
}

/// Reverse Unit Propagation (RUP) check.
fn is_rup(num_vars: usize, clauses: &[Clause], target: &[Lit]) -> bool {
    let mut assign = vec![0i8; num_vars + 1];

    // Outcome of assigning a literal. Out-of-range is kept distinct from a conflict so that
    // a malformed literal can never be mistaken for a derived conflict (i.e. "accept").
    enum Assigned { Ok, Conflict, OutOfRange }
    let assign_lit = |assign: &mut [i8], lit: Lit| -> Assigned {
        let var = lit.unsigned_abs() as usize;
        if var == 0 || var >= assign.len() {
            return Assigned::OutOfRange;
        }
        let val = if lit > 0 { 1 } else { -1 };
        if assign[var] == -val {
            return Assigned::Conflict;
        }
        assign[var] = val;
        Assigned::Ok
    };

    // Validate the whole target before any shortcut: a complementary pair (tautology) or any
    // later conflict must not let an out-of-range literal further on go unseen.
    if target.iter().any(|&lit| {
        let var = lit.unsigned_abs() as usize;
        var == 0 || var >= assign.len()
    }) {
        return false;
    }
    for &lit in target {
        match assign_lit(&mut assign, -lit) {
            Assigned::Ok => {}
            Assigned::Conflict => return true,
            Assigned::OutOfRange => return false,
        }
    }

    loop {
        let mut propagated = false;
        for clause in clauses {
            let mut unassigned_lit = None;
            let mut unassigned_count = 0;
            let mut satisfied = false;

            for &lit in clause {
                let var = lit.unsigned_abs() as usize;
                if var == 0 || var >= assign.len() {
                    return false;
                }
                let val = if lit > 0 { 1 } else { -1 };
                if assign[var] == val {
                    satisfied = true;
                    break;
                } else if assign[var] == 0 {
                    unassigned_count += 1;
                    unassigned_lit = Some(lit);
                }
            }

            if satisfied {
                continue;
            }
            if unassigned_count == 0 {
                return true;
            }
            if unassigned_count == 1 {
                let unit = unassigned_lit.unwrap();
                match assign_lit(&mut assign, unit) {
                    Assigned::Ok => {}
                    Assigned::Conflict => return true,
                    Assigned::OutOfRange => return false,
                }
                propagated = true;
            }
        }
        if !propagated {
            return false;
        }
    }
}

fn verify(mut num_vars: usize, mut clauses: Vec<Clause>, steps: Vec<ProofStep>) -> Result<(), String> {
    if clauses.iter().any(|c| c.is_empty()) {
        return Ok(());
    }

    for step in &steps {
        let c = match step {
            ProofStep::Add(c) | ProofStep::Delete(c) => c,
        };
        for &lit in c {
            let v = lit.unsigned_abs() as usize;
            if v > num_vars {
                num_vars = v;
            }
        }
    }

    for (idx, step) in steps.into_iter().enumerate() {
        match step {
            ProofStep::Add(clause) => {
                if !is_rup(num_vars, &clauses, &clause) {
                    return Err(format!("Step {} failed RUP check: {:?}", idx + 1, clause));
                }
                if clause.is_empty() {
                    return Ok(());
                }
                clauses.push(clause);
            }
            ProofStep::Delete(clause) => {
                if let Some(pos) = clauses.iter().position(|c| c == &clause) {
                    clauses.swap_remove(pos);
                }
            }
        }
    }
    Err("Proof ended without deriving empty clause".into())
}

/// The caller-facing protocol: 2 = `<formula.cnf | -> <proof.drat>` with `-` reading the CNF
/// from stdin (protocol 1, path-only, opened a file named `-` instead). A caller that hands
/// over the CNF on stdin must first see exactly this line from `xiryu-kernel --protocol`; an
/// older binary prints its usage and exits 2 for a single argument.
const PROTOCOL: &str = "xiryu-kernel protocol 2";

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() == 2 && args[1] == "--protocol" {
        println!("{}", PROTOCOL);
        process::exit(0);
    }
    if args.len() != 3 {
        eprintln!("Usage: xiryu-kernel <formula.cnf | -> <proof.drat>   (`-`: read the CNF from stdin)");
        eprintln!("       xiryu-kernel --protocol");
        process::exit(2);
    }

    // `-` reads the CNF from stdin, so a caller can pass the exact bytes it holds instead of
    // a path that is opened again later. The proof is always a path (it is untrusted input).
    let cnf_read = if args[1] == "-" {
        let mut s = String::new();
        io::stdin().read_to_string(&mut s).map(|_| s)
    } else {
        fs::read_to_string(&args[1])
    };
    let cnf_str = cnf_read.unwrap_or_else(|e| {
        eprintln!("Error reading CNF: {}", e);
        process::exit(2);
    });
    let drat_str = fs::read_to_string(&args[2]).unwrap_or_else(|e| {
        eprintln!("Error reading DRAT: {}", e);
        process::exit(2);
    });

    let (num_vars, clauses) = parse_cnf(&cnf_str).unwrap_or_else(|e| {
        eprintln!("CNF Parse Error: {}", e);
        process::exit(2);
    });
    let steps = parse_drat(&drat_str).unwrap_or_else(|e| {
        eprintln!("DRAT Parse Error: {}", e);
        process::exit(2);
    });

    match verify(num_vars, clauses, steps) {
        Ok(()) => {
            println!("VERIFIED (UNSAT)");
            process::exit(0);
        }
        Err(reason) => {
            eprintln!("REJECTED: {}", reason);
            process::exit(1);
        }
    }
}

#[cfg(kani)]
mod verification {
    use super::*;

    #[kani::proof]
    #[kani::unwind(5)]
    fn prove_is_rup_safety_and_bounded_soundness() {
        let num_vars: usize = 3;

        let mut gen_lit = || -> Lit {
            let l: Lit = kani::any();
            kani::assume(l >= -3 && l <= 3 && l != 0);
            l
        };

        let clauses = vec![
            vec![gen_lit(), gen_lit()],
            vec![gen_lit(), gen_lit()],
        ];
        let target = vec![gen_lit(), gen_lit()];

        let rup = is_rup(num_vars, &clauses, &target);

        if rup {
            let v1: bool = kani::any();
            let v2: bool = kani::any();
            let v3: bool = kani::any();
            let eval_lit = |lit: Lit| -> bool {
                let val = match lit.unsigned_abs() {
                    1 => v1,
                    2 => v2,
                    _ => v3,
                };
                if lit > 0 { val } else { !val }
            };

            let cnf_sat = clauses.iter().all(|c| c.iter().any(|&l| eval_lit(l)));
            if cnf_sat {
                let target_sat = target.iter().any(|&l| eval_lit(l));
                assert!(target_sat, "Soundness violation: is_rup returned true for non-entailed clause");
            }
        }
    }

    // ---------------------------------------------------------------- helpers

    /// A non-zero literal over variables 1..=max_var.
    fn any_lit(max_var: i32) -> Lit {
        let l: Lit = kani::any();
        kani::assume(l != 0 && l >= -max_var && l <= max_var);
        l
    }

    /// A clause of nondeterministic length 0..=max_len (duplicates and tautologies allowed).
    fn any_clause(max_len: usize, max_var: i32) -> Clause {
        let len: usize = kani::any();
        kani::assume(len <= max_len);
        let mut c = Vec::with_capacity(max_len);
        for i in 0..max_len {
            if i < len {
                c.push(any_lit(max_var));
            }
        }
        c
    }

    fn eval_clause(a: &[bool], c: &[Lit]) -> bool {
        c.iter().any(|&l| {
            let v = a[l.unsigned_abs() as usize - 1];
            if l > 0 { v } else { !v }
        })
    }

    // ---------------------------------------------------------------- RUP

    /// Soundness of RUP: 3 vars, 3 clauses of <=2 literals, target of <=2 literals
    /// (lengths nondeterministic, duplicates/tautologies/empty clauses allowed).
    /// If is_rup accepts, every total assignment satisfying the formula satisfies the target.
    /// (Larger bounds - 4 vars or 3-literal clauses - exhausted ~78 GB RAM in CBMC.)
    #[kani::proof]
    #[kani::unwind(5)]
    fn prove_is_rup_sound_3v_3c_2l() {
        let clauses = vec![any_clause(2, 3), any_clause(2, 3), any_clause(2, 3)];
        let target = any_clause(2, 3);
        let rup = is_rup(3, &clauses, &target);
        let a: [bool; 3] = kani::any();
        let f_sat = clauses.iter().all(|c| eval_clause(&a, c));
        if rup && f_sat {
            assert!(eval_clause(&a, &target), "is_rup accepted a non-entailed clause");
        }
        // Non-vacuity: a non-trivial acceptance over a satisfied formula is reachable.
        kani::cover!(rup && f_sat && !target.is_empty());
    }

    /// Absence of panics / out-of-bounds in is_rup for *arbitrary* i32 literals (incl. 0 and
    /// i32::MIN) with num_vars = 3, 2 clauses of <=2 literals and a target of <=3 literals:
    /// out-of-range target literals must never be accepted, in any position.
    /// (num_vars is concrete: a symbolic allocation size made CBMC run out of memory.)
    #[kani::proof]
    #[kani::unwind(6)]
    fn prove_is_rup_no_panic_arbitrary_literals() {
        let num_vars: usize = 3;
        let mut mk = |n: usize| -> Clause {
            let len: usize = kani::any();
            kani::assume(len <= n);
            let mut c = Vec::new();
            for i in 0..n {
                if i < len {
                    c.push(kani::any::<Lit>());
                }
            }
            c
        };
        let clauses = vec![mk(2), mk(2)];
        // Length 3 so that a complementary pair can precede an out-of-range literal.
        let target = mk(3);
        let rup = is_rup(num_vars, &clauses, &target);
        let bad_target = target.iter().any(|&l| l == 0 || l.unsigned_abs() as usize > num_vars);
        if bad_target {
            assert!(!rup, "out-of-range target literal accepted");
        }
    }

    // ---------------------------------------------------------------- verify (add + delete)

    // verify() (add + delete loop) is not covered by Kani: a harness with 2 vars, 2 clauses
    // of <=2 literals and 2 Add/Delete steps did not finish in 20 min (3 vars: also >20 min).
    // The loop is covered by the brute-force oracle fuzz in `mod tests` and tests/kernel_cli.rs.

    // Parsers are not covered by Kani: harnesses over symbolic text (even 3-4 bytes) did not
    // finish within 15-20 min in CBMC. Parser behaviour is covered by tests/kernel_cli.rs and
    // the in-process oracle fuzz in `mod tests`.
}

#[cfg(test)]
mod tests {
    //! In-process brute-force oracle tests (std only, fixed seeds, tiny inline PRNG).
    use super::*;

    struct Rng(u64);
    impl Rng {
        fn next(&mut self) -> u64 {
            // SplitMix64
            self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
            let mut z = self.0;
            z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
            z ^ (z >> 31)
        }
        fn below(&mut self, n: u64) -> u64 {
            self.next() % n
        }
        fn lit(&mut self, n: usize) -> Lit {
            let v = (self.below(n as u64) + 1) as Lit;
            if self.below(2) == 0 { v } else { -v }
        }
        fn clause(&mut self, n: usize, max_len: u64) -> Clause {
            let len = self.below(max_len + 1) as usize; // may be empty
            (0..len).map(|_| self.lit(n)).collect() // may contain duplicates / tautologies
        }
    }

    fn sat_by(m: u32, c: &[Lit]) -> bool {
        c.iter().any(|&l| {
            let b = (m >> (l.unsigned_abs() - 1)) & 1 == 1;
            if l > 0 { b } else { !b }
        })
    }

    fn models(n: usize, f: &[Clause]) -> impl Iterator<Item = u32> + '_ {
        (0u32..(1u32 << n)).filter(move |&m| f.iter().all(|c| sat_by(m, c)))
    }

    fn nonempty_formula(rng: &mut Rng, n: usize, m: usize) -> Vec<Clause> {
        (0..m)
            .map(|_| {
                let mut c = rng.clause(n, 3);
                if c.is_empty() {
                    c.push(rng.lit(n));
                }
                c
            })
            .collect()
    }

    /// Soundness of the RUP primitive: is_rup(F, C) implies F |= C, checked by brute force.
    #[test]
    fn rup_oracle_fuzz_is_rup_implies_entailment() {
        let mut rng = Rng(0xA11CE);
        let mut rup_true_nontrivial = 0;
        for _ in 0..30_000 {
            let n = 1 + rng.below(8) as usize;
            let m = rng.below(3 * n as u64 + 2) as usize;
            let f = nonempty_formula(&mut rng, n, m);
            let target = rng.clause(n, 3);
            if is_rup(n, &f, &target) {
                for mdl in models(n, &f) {
                    assert!(sat_by(mdl, &target),
                        "UNSOUND is_rup: F={:?} C={:?} countermodel={:b}", f, target, mdl);
                }
                if models(n, &f).next().is_some() {
                    rup_true_nontrivial += 1;
                }
            }
        }
        // Calibration guard: many accepted RUP clauses over *satisfiable* formulas were checked.
        assert!(rup_true_nontrivial > 1000, "only {} non-trivial RUP hits", rup_true_nontrivial);
    }

    fn push_clause(s: &mut String, prefix: &str, c: &[Lit]) {
        s.push_str(prefix);
        for l in c {
            s.push_str(&format!("{} ", l));
        }
        s.push_str("0\n");
    }

    fn random_proof_text(rng: &mut Rng, n: usize, f: &[Clause]) -> String {
        let mut s = String::new();
        for _ in 0..(1 + rng.below(10)) {
            let pick = &f[rng.below(f.len() as u64) as usize];
            match rng.below(7) {
                0 | 1 => {
                    // resolvent with another clause (frequently RUP-valid)
                    let other = &f[rng.below(f.len() as u64) as usize];
                    let mut r: Clause = Vec::new();
                    if let Some(&p) = pick.iter().find(|&&l| other.contains(&-l)) {
                        r.extend(pick.iter().filter(|&&l| l != p));
                        r.extend(other.iter().filter(|&&l| l != -p));
                    }
                    push_clause(&mut s, "", &r);
                }
                2 => push_clause(&mut s, "d ", pick),
                3 => {
                    // mutated copy of a formula clause: drop / flip a literal
                    let mut c = pick.clone();
                    let i = rng.below(c.len() as u64) as usize;
                    if rng.below(2) == 0 { c.remove(i); } else { c[i] = -c[i]; }
                    push_clause(&mut s, "", &c);
                }
                4 => {
                    let c = rng.clause(n + 1, 3);
                    push_clause(&mut s, "", &c);
                }
                _ => s.push_str("0\n"),
            }
        }
        s.push_str("0\n");
        s
    }

    /// End-to-end (parse + verify) oracle: a satisfiable formula is never VERIFIED.
    #[test]
    fn verify_oracle_fuzz_never_accepts_satisfiable_formula() {
        let mut rng = Rng(0xB0B);
        let (mut sat_cases, mut deep) = (0, 0);
        for _ in 0..60_000 {
            let n = 1 + rng.below(10) as usize;
            let m = 1 + rng.below(4 * n as u64 + 2) as usize;
            let f = nonempty_formula(&mut rng, n, m);
            if models(n, &f).next().is_none() {
                continue;
            }
            sat_cases += 1;
            let mut cnf = format!("p cnf {} {}\n", n, f.len());
            for c in &f {
                push_clause(&mut cnf, "", c);
            }
            let proof = random_proof_text(&mut rng, n, &f);
            let (nv, clauses) = parse_cnf(&cnf).expect("generated CNF parses");
            let steps = parse_drat(&proof).expect("generated DRAT parses");
            let res = verify(nv, clauses, steps);
            assert!(res.is_err(), "UNSOUND: verified SAT formula\n{}---\n{}", cnf, proof);
            if !res.unwrap_err().starts_with("Step 1 ") {
                deep += 1;
            }
        }
        assert!(sat_cases > 15_000 && deep > 4_000, "weak fuzz: sat={} deep={}", sat_cases, deep);
    }

    /// Contract: any out-of-range target literal (0, |lit| > num_vars, i32::MIN) => false,
    /// whatever its position, even after a complementary pair that alone would be a tautology.
    #[test]
    fn is_rup_rejects_out_of_range_target_literal_in_any_position() {
        let f: Vec<Clause> = vec![vec![1, 2]];
        for bad in [0, 3, -3, Lit::MAX, Lit::MIN] {
            for target in [
                vec![1, -1, bad],
                vec![2, 1, -1, bad],
                vec![1, bad, -1],
                vec![bad, 1, -1],
                vec![1, 2, bad], // in-range prefix is entailed by F (non-tautological)
            ] {
                assert!(!is_rup(2, &f, &target), "accepted out-of-range target {:?}", target);
            }
        }
        // Controls: the in-range prefixes are accepted (tautologies), so only `bad` decides.
        assert!(is_rup(2, &f, &[1, -1]));
        assert!(is_rup(2, &f, &[2, 1, -1]));
        assert!(is_rup(2, &f, &[1, 2]));
    }

    /// Completeness smoke: complementary units are verified by the one-line proof "0".
    #[test]
    fn complementary_units_are_verified() {
        for v in 1..=5 {
            let cnf = format!("p cnf 5 2\n{} 0\n-{} 0\n", v, v);
            let (nv, cl) = parse_cnf(&cnf).unwrap();
            assert!(verify(nv, cl, parse_drat("0\n").unwrap()).is_ok());
        }
    }
}

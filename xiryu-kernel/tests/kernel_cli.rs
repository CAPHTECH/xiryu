//! End-to-end tests for the `xiryu-kernel` DRAT/RUP checker binary.
//! Contract under test: exit 0 + stdout "VERIFIED (UNSAT)" on success, exit 1 + "REJECTED: ..."
//! on stderr for a bad proof, exit 2 for usage/IO/parse errors.

mod common;
use common::*;
use std::path::Path;
use std::time::Duration;

const T: Duration = Duration::from_secs(20);

/// x1..x2 all four binary clauses: UNSAT, but nothing propagates without a lemma.
const XOR4: &str = "p cnf 2 4\n1 2 0\n-1 2 0\n1 -2 0\n-1 -2 0\n";

fn kernel(cnf: &str, drat: &str) -> Outcome {
    let d = scratch_dir("k");
    let c = write(&d, "f.cnf", cnf);
    let p = write(&d, "p.drat", drat);
    run_with_timeout(KERNEL, &[&c, &p], T)
}

fn assert_verified(o: &Outcome) {
    assert_eq!(o.code, Some(0), "expected VERIFIED, got {:?}", o);
    assert_eq!(o.stdout.trim(), "VERIFIED (UNSAT)");
}

fn assert_rejected(o: &Outcome, reason: &str) {
    assert_eq!(o.code, Some(1), "expected REJECTED (exit 1), got {:?}", o);
    assert!(o.stdout.is_empty(), "nothing on stdout when rejecting: {:?}", o);
    assert!(o.stderr.contains("REJECTED"), "{:?}", o);
    assert!(o.stderr.contains(reason), "expected reason {:?} in {:?}", reason, o.stderr);
}

fn assert_input_error(o: &Outcome, reason: &str) {
    assert_eq!(o.code, Some(2), "expected input error (exit 2), got {:?}", o);
    assert!(o.stdout.is_empty(), "{:?}", o);
    assert!(o.stderr.contains(reason), "expected reason {:?} in {:?}", reason, o.stderr);
}

// ---------------------------------------------------------------- accepted

#[test]
fn accepts_lemma_then_empty_clause() {
    assert_verified(&kernel(XOR4, "2 0\n0\n"));
}

#[test]
fn accepts_direct_unit_conflict() {
    assert_verified(&kernel("p cnf 1 2\n1 0\n-1 0\n", "0\n"));
}

#[test]
fn accepts_cnf_with_empty_clause_and_empty_proof() {
    assert_verified(&kernel("p cnf 1 2\n1 0\n0\n", ""));
}

#[test]
fn accepts_proof_with_sound_deletion_and_comments() {
    assert_verified(&kernel(XOR4, "c lemma\n2 0\nd 1 2 0\n\n0\n"));
}

// ---------------------------------------------------------------- rejected proofs

#[test]
fn rejects_empty_clause_only_without_propagation() {
    // XOR4 is UNSAT but the empty clause is not RUP w.r.t. it directly.
    assert_rejected(&kernel(XOR4, "0\n"), "Step 1 failed RUP check");
}

#[test]
fn rejects_non_rup_clause() {
    assert_rejected(&kernel("p cnf 2 1\n1 2 0\n", "1 0\n0\n"), "Step 1 failed RUP check");
}

#[test]
fn rejects_proof_for_satisfiable_formula() {
    // Step 1 (lemma 2) is valid RUP; the empty clause is not: the formula is SAT (x2 = true).
    assert_rejected(&kernel("p cnf 2 2\n1 2 0\n-1 2 0\n", "2 0\n0\n"), "Step 2 failed RUP check");
}

#[test]
fn rejects_use_of_deleted_clause() {
    // Deleting (1 2) first makes the lemma (2) non-RUP.
    assert_rejected(&kernel(XOR4, "d 1 2 0\n2 0\n0\n"), "Step 2 failed RUP check");
}

#[test]
fn rejects_proof_without_empty_clause() {
    assert_rejected(&kernel(XOR4, "2 0\n"), "Proof ended without deriving empty clause");
}

#[test]
fn rejects_empty_cnf_and_empty_proof() {
    assert_rejected(&kernel("", ""), "Proof ended without deriving empty clause");
}

#[test]
fn rejects_empty_cnf_with_empty_clause_proof() {
    assert_rejected(&kernel("", "0\n"), "Step 1 failed RUP check");
}

#[test]
fn rejects_unsat_cnf_with_empty_or_comment_only_proof() {
    assert_rejected(&kernel(XOR4, ""), "Proof ended without deriving empty clause");
    assert_rejected(&kernel(XOR4, "c nothing here\n"), "Proof ended without deriving empty clause");
}

#[test]
fn rejects_out_of_range_proof_literals_on_sat_formula() {
    // Literals above the header's variable count are accepted leniently (num_vars is bumped),
    // but they must never help to "prove" a satisfiable formula.
    assert_rejected(&kernel("p cnf 1 1\n1 0\n", "5 0\n-5 0\n0\n"), "Step 1 failed RUP check");
    assert_rejected(&kernel("p cnf 2 2\n1 2 0\n-1 3 0\n", "0\n"), "Step 1 failed RUP check");
}

#[test]
fn rejects_tautology_and_duplicate_literal_tricks_on_sat_formula() {
    // A tautology is RUP-valid (and harmless); a duplicate-literal clause is not a tautology.
    assert_rejected(&kernel("p cnf 2 1\n1 2 0\n", "1 -1 0\n0\n"), "Step 2 failed RUP check");
    assert_rejected(&kernel("p cnf 2 1\n1 2 0\n", "-1 -1 0\n"), "Step 1 failed RUP check");
}

// ---------------------------------------------------------------- malformed input (exit 2)

#[test]
fn malformed_cnf_headers_are_input_errors() {
    assert_input_error(&kernel("p cnf x 2\n1 0\n", "0\n"), "Invalid var count");
    assert_input_error(&kernel("p cnf 3\n1 0\n", "0\n"), "Invalid DIMACS header");
    // first token `p` makes it a header (R3-2), so a non-`cnf` format is an invalid header
    assert_input_error(&kernel("p dnf 1 1\n1 0\n", "0\n"), "Invalid DIMACS header");
    // a first token that merely starts with `p` is still a (bad) literal
    assert_input_error(&kernel("pcnf 1 1\n1 0\n", "0\n"), "Invalid literal: pcnf");
}

#[test]
fn malformed_literals_are_input_errors() {
    assert_input_error(&kernel("p cnf 1 1\n1 x 0\n", "0\n"), "Invalid literal");
    assert_input_error(&kernel(XOR4, "2 y 0\n0\n"), "Invalid proof literal");
    assert_input_error(&kernel(XOR4, "e 2 0\n0\n"), "Invalid proof token");
    // Not representable as a positive i32 variable.
    assert_input_error(&kernel("p cnf 1 1\n2147483648 0\n", "0\n"), "Invalid literal");
}

#[test]
fn i32_min_literal_is_an_input_error_not_a_panic() {
    // -2147483648 has no positive counterpart in i32; negating it overflowed (panic in debug).
    let o = kernel("p cnf 1 1\n1 0\n", "-2147483648 0\n0\n");
    assert_input_error(&o, "Invalid proof token: -2147483648");
    let o = kernel("p cnf 1 1\n1 0\n", "1 -2147483648 0\n0\n");
    assert_input_error(&o, "Invalid proof literal: -2147483648");
    let o = kernel("p cnf 1 1\n-2147483648 0\n", "0\n");
    assert_input_error(&o, "Invalid literal: -2147483648");
}

#[test]
fn cnf_last_clause_without_terminating_zero_is_an_input_error() {
    // Intended formula: ... (-1 -2 3) which is SAT (x1=x2=x3=1). Truncated mid-clause to (-1 -2)
    // the formula becomes UNSAT and a valid proof exists for the *truncated* text.
    let truncated = "p cnf 3 4\n1 2 0\n-1 2 0\n1 -2 0\n-1 -2";
    let o = kernel(truncated, "2 0\n0\n");
    assert_input_error(&o, "CNF Parse Error");
    // Control: the same clauses properly terminated are UNSAT and verified.
    assert_verified(&kernel("p cnf 3 4\n1 2 0\n-1 2 0\n1 -2 0\n-1 -2 0\n", "2 0\n0\n"));
}

#[test]
fn cnf_clause_count_must_match_header() {
    // R1 (lean-proof team): a stray "0" line adds an empty clause the header does not announce;
    // the file contradicts its own header and was VERIFIED with an empty proof.
    assert_input_error(&kernel("p cnf 2 1\n1 2 0\n0\n", ""), "Clause count mismatch");
    // appended clauses make the formula stronger than declared -> reject
    assert_input_error(&kernel("p cnf 1 1\n1 0\n-1 0\n", "0\n"), "Clause count mismatch");
    // missing clauses
    assert_input_error(&kernel("p cnf 2 5\n1 2 0\n-1 2 0\n1 -2 0\n-1 -2 0\n", "2 0\n0\n"), "Clause count mismatch");
    assert_input_error(&kernel("p cnf 2 x\n1 2 0\n", "0\n"), "Invalid clause count");
    assert_input_error(&kernel("p cnf 1 1\np cnf 1 1\n1 0\n", "0\n"), "Duplicate DIMACS header");
    // controls: matching counts verify; a header-less CNF keeps working (pre-existing leniency)
    assert_verified(&kernel("p cnf 2 2\n1 2 0\n0\n", ""));
    assert_verified(&kernel("1 0\n-1 0\n", "0\n"));
}

// DRAT grammar of the trusted interface: every non-comment line is `[d] lit* 0` with exactly one
// terminating 0 at the end of the line; every token goes through parse_lit. Anything else is a
// malformed certificate and an input error (exit 2), never a step.

#[test]
fn drat_line_without_terminating_zero_is_an_input_error() {
    // XOR4 + lemma "2" without its 0 used to be committed as a step and VERIFIED.
    assert_input_error(&kernel(XOR4, "2\n0\n"), "DRAT Parse Error");
    assert_input_error(&kernel(XOR4, "2 0\nd 1 2\n0\n"), "not terminated by 0");
    assert_input_error(&kernel(XOR4, "2 0\nd\n0\n"), "not terminated by 0");
    // Unterminated last line (truncated certificate).
    assert_input_error(&kernel("p cnf 1 2\n1 0\n-1 0\n", "1 2"), "not terminated by 0");
}

#[test]
fn drat_tokens_after_terminating_zero_are_input_errors() {
    // Trailing literal / junk / i32::MIN after the 0 used to be skipped without parsing.
    assert_input_error(&kernel(XOR4, "2 0 3\n0\n"), "after terminating 0");
    assert_input_error(&kernel(XOR4, "2 0 junk\n0\n"), "Invalid proof literal: junk");
    assert_input_error(&kernel(XOR4, "2 0 -2147483648\n0\n"), "Invalid proof literal: -2147483648");
    assert_input_error(&kernel(XOR4, "2 0\nd 1 2 0 0\n0\n"), "after terminating 0");
    // A leading 0 is the terminator, not a skipped token: "0 2 0" used to become the lemma (2).
    assert_input_error(&kernel(XOR4, "0 2 0\n0\n"), "after terminating 0");
    assert_input_error(&kernel(XOR4, "2 0\n0 0\n"), "after terminating 0");
}

#[test]
fn strict_drat_grammar_still_accepts_well_formed_lines() {
    // Calibration controls for the two tests above: the same steps, correctly terminated.
    assert_verified(&kernel(XOR4, "2 0\n0\n"));
    assert_verified(&kernel(XOR4, "2 0\n0"));                       // no final newline
    assert_verified(&kernel(XOR4, "  2   0  \n d 1 2 0\n\t0\t\n"));   // extra whitespace
    assert_verified(&kernel(XOR4, "c x\n2 0\nd 1 2 0\n0\n"));
    assert_rejected(&kernel("p cnf 2 1\n1 2 0\n", "1 0\n0\n"), "Step 1 failed RUP check");
}

// R1 (round 2, N1): canonical token spelling. The terminator is exactly the token `0`; a nonzero
// literal is `-?[1-9][0-9]*`. `-0`, `+0`, `00`, `+1`, `01`, `-01` used to be accepted by Rust's
// integer parser (a proof consisting solely of `-0` was VERIFIED).

const UNITS: &str = "p cnf 1 2\n1 0\n-1 0\n";

#[test]
fn drat_noncanonical_zero_is_not_a_terminator() {
    for tok in ["-0", "+0", "00", "000", "-00"] {
        let o = kernel(UNITS, &format!("{}\n", tok));
        assert_input_error(&o, &format!("Invalid proof token: {}", tok));
        let o = kernel(XOR4, &format!("2 {}\n0\n", tok));
        assert_input_error(&o, &format!("Invalid proof literal: {}", tok));
        let o = kernel(XOR4, &format!("2 0\nd 1 2 {}\n0\n", tok));
        assert_input_error(&o, &format!("Invalid proof literal: {}", tok));
    }
    // control: the canonical terminator
    assert_verified(&kernel(UNITS, "0\n"));
}

#[test]
fn drat_noncanonical_nonzero_literals_are_input_errors() {
    for tok in ["+2", "02", "-02", "+-2", "--2", "2.0", "0x2", "002"] {
        let o = kernel(XOR4, &format!("{} 0\n0\n", tok));
        assert_input_error(&o, &format!("Invalid proof token: {}", tok));
        let o = kernel(XOR4, &format!("1 {} 0\n0\n", tok));
        assert_input_error(&o, &format!("Invalid proof literal: {}", tok));
    }
    for tok in ["+1", "01", "-01"] {
        let o = kernel(XOR4, &format!("2 0\nd {} 2 0\n0\n", tok));
        assert_input_error(&o, &format!("Invalid proof literal: {}", tok));
    }
    // controls: canonical spellings of the same steps
    assert_verified(&kernel(XOR4, "2 0\nd 1 2 0\n0\n"));
    assert_verified(&kernel(XOR4, "-2 0\n0\n"));
    assert_verified(&kernel("p cnf 10 2\n10 0\n-10 0\n", "0\n"));
}

#[test]
fn cnf_noncanonical_tokens_are_input_errors() {
    for tok in ["-0", "+0", "00"] {
        let o = kernel(&format!("p cnf 1 2\n1 0\n-1 {}\n", tok), "0\n");
        assert_input_error(&o, &format!("Invalid literal: {}", tok));
    }
    for tok in ["+1", "01", "-01"] {
        let o = kernel(&format!("p cnf 1 2\n{} 0\n-1 0\n", tok), "0\n");
        assert_input_error(&o, &format!("Invalid literal: {}", tok));
    }
    // control
    assert_verified(&kernel("p cnf 1 2\n1 0\n-1 0\n", "0\n"));
}

#[test]
fn cnf_header_must_be_exactly_p_cnf_nvars_nclauses() {
    let body = "1 0\n-1 0\n";
    for hdr in [
        "p cnfx 1 2",
        "p cnf 1 2 3",
        "p cnf 1 2 junk",
        "p cnf +1 2",
        "p cnf 01 2",
        "p cnf 1 +2",
        "p cnf 1 02",
        "p cnf -1 2",
    ] {
        let o = kernel(&format!("{}\n{}", hdr, body), "0\n");
        assert_eq!(o.code, Some(2), "header {:?} accepted: {:?}", hdr, o);
        assert!(o.stderr.contains("CNF Parse Error"), "{:?}", o);
    }
    // controls: canonical header, also with other whitespace between the tokens; zero counts
    assert_verified(&kernel(&format!("p cnf 1 2\n{}", body), "0\n"));
    assert_verified(&kernel(&format!("p cnf\t1   2  \n{}", body), "0\n"));
    assert_verified(&kernel("p cnf 0 1\n0\n", ""));
    // R3-2: the header is recognized by its first token `p`, so any whitespace between `p` and
    // `cnf` (a tab, repeated spaces) is still a header, not an invalid literal `p`
    for hdr in ["p\tcnf 1 2", "p  cnf 1 2", "p \t cnf\t1\t2", "  p\t\tcnf   1 2\t"] {
        assert_verified(&kernel(&format!("{}\n{}", hdr, body), "0\n"));
    }
    // ...and the counts are still checked for those spellings
    for hdr in ["p\tcnf 1 3", "p  cnf 01 2", "p\tcnfx 1 2", "p\tcnf 1 2 3", "p\tdnf 1 2", "p", "p\t1 2"] {
        let o = kernel(&format!("{}\n{}", hdr, body), "0\n");
        assert_eq!(o.code, Some(2), "header {:?} accepted: {:?}", hdr, o);
        assert!(o.stderr.contains("CNF Parse Error"), "{:?}", o);
    }
}

// R2 (round 2, #4): `xiryu-kernel - <proof.drat>` reads the CNF from stdin, so a caller can hand
// over exactly the bytes it holds in memory instead of a path that is reopened later.

#[test]
fn cnf_from_stdin_is_checked() {
    let d = scratch_dir("kstdin");
    let p = write(&d, "p.drat", "2 0\n0\n");
    let dash = Path::new("-");
    assert_verified(&run_with_stdin(KERNEL, &[dash, &p], XOR4.as_bytes(), T));
    // what is checked is the bytes on stdin: a SAT formula with the same proof is rejected
    let o = run_with_stdin(KERNEL, &[dash, &p], b"p cnf 2 3\n1 2 0\n-1 2 0\n1 -2 0\n", T);
    assert_rejected(&o, "REJECTED");
    // malformed / non-UTF-8 stdin is an input error
    let o = run_with_stdin(KERNEL, &[dash, &p], b"p cnf 2 1\n1 2\n", T);
    assert_input_error(&o, "CNF Parse Error");
    let o = run_with_stdin(KERNEL, &[dash, &p], &[0x70, 0xff, 0x0a], T);
    assert_input_error(&o, "Error reading CNF");
    // the path form keeps working
    let c = write(&d, "f.cnf", XOR4);
    assert_verified(&run_with_timeout(KERNEL, &[&c, &p], T));
    // `-` names stdin only for the CNF; as the proof argument it is just a (missing) path
    let o = run_with_stdin(KERNEL, &[&c, dash], b"2 0\n0\n", T);
    assert_input_error(&o, "Error reading DRAT");
}

#[test]
fn binary_drat_is_an_input_error() {
    let d = scratch_dir("kbin");
    let c = write(&d, "f.cnf", XOR4);
    let p = d.join("p.drat");
    std::fs::write(&p, [0x61u8, 0x82, 0x01, 0x00]).unwrap();
    let o = run_with_timeout(KERNEL, &[&c, &p], T);
    assert_input_error(&o, "Error reading DRAT");
}

// R3-1: `--protocol` names the caller-facing protocol (2: `-` reads the CNF from stdin). The
// path-only kernel before it printed its usage for one argument, so a runner can tell them apart.
#[test]
fn protocol_handshake_is_one_exact_line() {
    let o = run_with_timeout(KERNEL, &[std::path::Path::new("--protocol")], T);
    assert_eq!(o.code, Some(0), "{:?}", o);
    assert_eq!(o.stdout, "xiryu-kernel protocol 2\n");
    assert!(o.stderr.is_empty(), "{:?}", o);
    // only as the single argument
    let d = scratch_dir("kproto");
    let p = write(&d, "p.drat", "0\n");
    let o = run_with_timeout(KERNEL, &[std::path::Path::new("--protocol"), &p], T);
    assert_input_error(&o, "Error reading CNF");
    let o = run_with_timeout(KERNEL, &[std::path::Path::new("--protocolx")], T);
    assert_input_error(&o, "Usage");
}

#[test]
fn usage_and_missing_files_are_input_errors() {
    let o = run_with_timeout(KERNEL, &[], T);
    assert_input_error(&o, "Usage");
    let d = scratch_dir("kmiss");
    let c = write(&d, "f.cnf", XOR4);
    let o = run_with_timeout(KERNEL, &[&c, &d.join("nope.drat")], T);
    assert_input_error(&o, "Error reading DRAT");
    let o = run_with_timeout(KERNEL, &[&d.join("nope.cnf"), &c], T);
    assert_input_error(&o, "Error reading CNF");
}

// ---------------------------------------------------------------- brute-force oracle fuzz (binary level)

/// Random DRAT text over `n` vars that tends to contain RUP-valid steps (resolvents),
/// deletions, junk, duplicates and the empty clause.
fn random_drat(rng: &mut Rng, n: usize, cnf: &[Clause]) -> String {
    let mut s = String::new();
    let steps = 1 + rng.below(8);
    for _ in 0..steps {
        match rng.below(6) {
            0 | 1 => {
                // resolvent of two formula clauses on a clashing literal (often RUP)
                let a = &cnf[rng.below(cnf.len() as u64) as usize];
                let b = &cnf[rng.below(cnf.len() as u64) as usize];
                let mut r: Vec<i32> = Vec::new();
                if let Some(&p) = a.iter().find(|&&l| b.contains(&-l)) {
                    r.extend(a.iter().filter(|&&l| l != p));
                    r.extend(b.iter().filter(|&&l| l != -p));
                } else {
                    r.extend(a.iter().take(1));
                }
                for l in r {
                    s.push_str(&format!("{} ", l));
                }
                s.push_str("0\n");
            }
            2 => {
                let c = &cnf[rng.below(cnf.len() as u64) as usize];
                s.push_str("d ");
                for l in c {
                    s.push_str(&format!("{} ", l));
                }
                s.push_str("0\n");
            }
            3 => {
                let len = 1 + rng.below(3);
                for _ in 0..len {
                    s.push_str(&format!("{} ", rng.lit(n as u64 + 1)));
                }
                s.push_str("0\n");
            }
            _ => s.push_str("0\n"),
        }
    }
    s.push_str("0\n");
    s
}

#[test]
fn oracle_fuzz_never_verifies_satisfiable_formula_binary() {
    let mut rng = Rng::new(0x5EED_0001);
    let mut sat_cases = 0;
    let mut nonempty_steps_accepted = 0;
    for _ in 0..900 {
        let n = 1 + rng.below(10) as usize;
        let m = 1 + rng.below(4 * n as u64 + 2) as usize;
        let cnf = random_cnf(&mut rng, n, m, 3);
        if brute_force_model(n, &cnf).is_none() {
            continue;
        }
        sat_cases += 1;
        let drat = random_drat(&mut rng, n, &cnf);
        let o = kernel(&cnf_text(n, &cnf), &drat);
        assert_ne!(
            o.code,
            Some(0),
            "UNSOUND: VERIFIED a satisfiable formula\nCNF:\n{}\nDRAT:\n{}",
            cnf_text(n, &cnf),
            drat
        );
        assert_eq!(o.code, Some(1), "unexpected exit: {:?}", o);
        if !o.stderr.contains("Step 1 failed") {
            nonempty_steps_accepted += 1;
        }
    }
    // Calibration guards: the fuzz must actually exercise SAT formulas and get past step 1.
    assert!(sat_cases > 300, "only {} SAT cases", sat_cases);
    assert!(nonempty_steps_accepted > 50, "only {} proofs got past step 1", nonempty_steps_accepted);
}

// ---------------------------------------------------------------- CaDiCaL round trip

fn run_cadical(cadical: &Path, cnf: &Path, drat: &Path) -> i32 {
    // Same flags as xiryu-forge/runner.py (text DRAT).
    let st = std::process::Command::new(cadical)
        .arg("--no-binary")
        .arg("-q")
        .arg(cnf)
        .arg(drat)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .unwrap();
    st.code().unwrap()
}

#[test]
fn cadical_round_trip_and_sat_mutations() {
    let Some(cad) = cadical() else {
        eprintln!("SKIP: cadical not found (set XIRYU_CADICAL)");
        return;
    };
    let mut rng = Rng::new(0xCAD1_CA1);
    let (mut unsat, mut sat, mut mutants) = (0, 0, 0);
    for i in 0..60 {
        let n = 4 + rng.below(9) as usize; // 4..=12 vars
        // exact 3-SAT around the phase transition (ratio 3.0 .. 7.0)
        let m = (n as f64 * (3.0 + rng.below(40) as f64 / 10.0)) as usize;
        let cnf: Vec<Clause> = (0..m).map(|_| (0..3).map(|_| rng.lit(n as u64)).collect()).collect();
        let d = scratch_dir("cad");
        let cp = write(&d, "f.cnf", &cnf_text(n, &cnf));
        let dp = d.join("p.drat");
        let rc = run_cadical(&cad, &cp, &dp);
        let model = brute_force_model(n, &cnf);
        match rc {
            20 => {
                assert!(model.is_none(), "cadical UNSAT but brute force found a model (case {})", i);
                unsat += 1;
                let o = run_with_timeout(KERNEL, &[&cp, &dp], T);
                assert_verified(&o);
                // Mutation: drop clauses until the formula is SAT; the same proof must now fail.
                let mut weaker = cnf.clone();
                while brute_force_model(n, &weaker).is_none() {
                    let k = rng.below(weaker.len() as u64) as usize;
                    weaker.swap_remove(k);
                }
                let wp = write(&d, "weak.cnf", &cnf_text(n, &weaker));
                let o = run_with_timeout(KERNEL, &[&wp, &dp], T);
                assert_ne!(o.code, Some(0), "UNSOUND: proof accepted for SAT mutant (case {})", i);
                assert_eq!(o.code, Some(1), "{:?}", o);
                mutants += 1;
                // Mutation: flip one literal sign in the formula; if that makes it SAT, reject.
                let mut flipped = cnf.clone();
                let ci = rng.below(flipped.len() as u64) as usize;
                let li = rng.below(flipped[ci].len() as u64) as usize;
                flipped[ci][li] = -flipped[ci][li];
                if brute_force_model(n, &flipped).is_some() {
                    let fp = write(&d, "flip.cnf", &cnf_text(n, &flipped));
                    let o = run_with_timeout(KERNEL, &[&fp, &dp], T);
                    assert_ne!(o.code, Some(0), "UNSOUND: proof accepted for flipped SAT mutant (case {})", i);
                    mutants += 1;
                }
            }
            10 => {
                assert!(model.is_some(), "cadical SAT but brute force says UNSAT (case {})", i);
                sat += 1;
            }
            other => panic!("cadical exit {}", other),
        }
    }
    eprintln!("cadical round trip: unsat={} sat={} sat-mutants={}", unsat, sat, mutants);
    assert!(unsat >= 15 && sat >= 5, "unbalanced sample: unsat={} sat={}", unsat, sat);
}

// R3 (round 2, #15): the test suite selects CaDiCaL by the same rule as
// xiryu-forge/runner.py::find_cadical. An explicit XIRYU_CADICAL is authoritative (an invalid
// one is never replaced by a PATH entry), a relative path is made absolute, and every
// candidate must be an executable regular file.

#[cfg(unix)]
#[test]
fn cadical_selection_matches_runner_find_cadical() {
    use std::os::unix::fs::PermissionsExt;
    let d = scratch_dir("csel");
    let bin = d.join("bin");
    std::fs::create_dir_all(&bin).unwrap();
    let good = write(&bin, "cadical", "#!/bin/sh\nexit 0\n");
    std::fs::set_permissions(&good, std::fs::Permissions::from_mode(0o755)).unwrap();
    let noexec = write(&d, "cadical-noexec", "#!/bin/sh\nexit 0\n");
    std::fs::set_permissions(&noexec, std::fs::Permissions::from_mode(0o644)).unwrap();
    let path_env = bin.to_str().unwrap();

    // explicit, valid, absolute -> that file
    assert_eq!(select_cadical(Some(good.to_str().unwrap()), Some(path_env), &d), Ok(Some(good.clone())));
    // explicit but missing / not executable / a directory -> error, even though PATH has one
    for bad in [d.join("missing"), noexec.clone(), bin.clone()] {
        let bad = bad.to_str().unwrap().to_string();
        assert!(select_cadical(Some(&bad), Some(path_env), &d).is_err(), "{} fell back", bad);
    }
    // explicit relative path -> absolutized against the working directory
    assert_eq!(select_cadical(Some("bin/cadical"), None, &d), Ok(Some(d.join("bin/cadical"))));
    assert!(select_cadical(Some("bin/missing"), Some(path_env), &d).is_err());
    // empty XIRYU_CADICAL counts as unset (Python: `if env_path:`)
    assert_eq!(select_cadical(Some(""), Some(path_env), &d), Ok(Some(good.clone())));
    // PATH: a non-executable `cadical` is skipped, the next executable one is taken
    let nb = d.join("nb");
    std::fs::create_dir_all(&nb).unwrap();
    let ne = write(&nb, "cadical", "x");
    std::fs::set_permissions(&ne, std::fs::Permissions::from_mode(0o644)).unwrap();
    let both = format!("{}:{}", nb.display(), bin.display());
    assert_eq!(select_cadical(None, Some(&both), &d), Ok(Some(good.clone())));
    // nothing anywhere -> Ok(None) (skip; panics only under XIRYU_REQUIRE_CADICAL=1)
    assert_eq!(select_cadical(None, Some(nb.to_str().unwrap()), &d), Ok(None));
    assert_eq!(select_cadical_in(None, None, &d, nb.to_str().unwrap()), Ok(None));
}

// R3-3: the rule is "can this user execute it" (os.access(X_OK)), not "is some x bit set", and
// an unset PATH falls back to the default search path like shutil.which (an empty PATH is no
// search at all).

#[cfg(unix)]
#[test]
fn cadical_selection_uses_this_users_execute_permission() {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    let d = scratch_dir("cperm");
    let (own, bin) = (d.join("own"), d.join("bin"));
    std::fs::create_dir_all(&own).unwrap();
    std::fs::create_dir_all(&bin).unwrap();
    let good = write(&bin, "cadical", "#!/bin/sh\nexit 0\n");
    std::fs::set_permissions(&good, std::fs::Permissions::from_mode(0o755)).unwrap();
    // owned by us, execute bit only for "others": the owner may not execute it
    let other_x = write(&own, "cadical", "#!/bin/sh\nexit 0\n");
    std::fs::set_permissions(&other_x, std::fs::Permissions::from_mode(0o001)).unwrap();
    if std::fs::metadata(&other_x).unwrap().uid() == 0 {
        eprintln!("SKIP: running as root, which may execute a mode-0001 file");
        return;
    }
    let both = format!("{}:{}", own.display(), bin.display());
    assert_eq!(select_cadical(None, Some(&both), &d), Ok(Some(good.clone())));
    assert!(select_cadical(Some(other_x.to_str().unwrap()), Some(&both), &d).is_err());
    // control: the same file with the owner's execute bit is taken first
    std::fs::set_permissions(&other_x, std::fs::Permissions::from_mode(0o100)).unwrap();
    assert_eq!(select_cadical(None, Some(&both), &d), Ok(Some(other_x.clone())));
    assert_eq!(select_cadical(Some(other_x.to_str().unwrap()), None, &d), Ok(Some(other_x.clone())));
}

#[cfg(unix)]
#[test]
fn cadical_selection_with_unset_or_empty_path() {
    use std::os::unix::fs::PermissionsExt;
    let d = scratch_dir("cpath");
    let bin = d.join("bin");
    std::fs::create_dir_all(&bin).unwrap();
    let good = write(&bin, "cadical", "#!/bin/sh\nexit 0\n");
    std::fs::set_permissions(&good, std::fs::Permissions::from_mode(0o755)).unwrap();
    let def = bin.to_str().unwrap();
    // PATH unset -> the default search path
    assert_eq!(select_cadical_in(None, None, &d, def), Ok(Some(good.clone())));
    // PATH="" -> no search (shutil.which returns None), even with a `cadical` in the cwd
    let here = write(&d, "cadical", "#!/bin/sh\nexit 0\n");
    std::fs::set_permissions(&here, std::fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(select_cadical_in(None, Some(""), &d, def), Ok(None));
    // ...whereas PATH=":" searches the current directory
    assert_eq!(select_cadical_in(None, Some(":"), &d, def), Ok(Some(here.clone())));
    // the default is shutil.which's: os.confstr("CS_PATH") (= os.defpath) on Linux and macOS
    assert_eq!(DEFAULT_PATH, "/bin:/usr/bin");
}

#[test]
fn trailing_syntax_error_overrides_verification() {
    for (cnf, prefix) in [("0\n", ""), ("1 0\n-1 0\n", "0"), (XOR4, "0")] {
        let o = kernel(cnf, &format!("{prefix}\r\nc comment\n2 0 1\n"));
        assert_input_error(&o, "Line 3: token after terminating 0: 1");
    }
    assert_rejected(&kernel(XOR4, "c comment\n\nd 30 0\n-7 0\n"), "Step 2 failed RUP check: [-7]");
}

#[test]
fn late_header_preserves_proof_wide_variable_bound() {
    let cnf = "2 0\n-2 0\np cnf 1 2\n";
    assert_rejected(&kernel(cnf, "0\n"), "Step 1 failed RUP check");
    assert_verified(&kernel(cnf, "0\nd 2 0\n"));
}

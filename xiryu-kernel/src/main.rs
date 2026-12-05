use std::env;
use std::fs;
use std::process;

type Lit = i32;
type Clause = Vec<Lit>;

#[derive(Debug)]
enum ProofStep {
    Add(Clause),
    Delete(Clause),
}

fn parse_cnf(content: &str) -> Result<(usize, Vec<Clause>), String> {
    let mut num_vars = 0;
    let mut clauses = Vec::new();
    let mut current = Vec::new();

    for line in content.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('c') {
            continue;
        }
        if line.starts_with("p cnf") {
            let parts: Vec<&str> = line.split_whitespace().collect();
            if parts.len() < 4 {
                return Err("Invalid DIMACS header".into());
            }
            num_vars = parts[2].parse().map_err(|_| "Invalid var count")?;
            continue;
        }
        for tok in line.split_whitespace() {
            let lit: Lit = tok.parse().map_err(|_| format!("Invalid literal: {}", tok))?;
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
        clauses.push(current);
    }
    Ok((num_vars, clauses))
}

fn parse_drat(content: &str) -> Result<Vec<ProofStep>, String> {
    let mut steps = Vec::new();
    for line in content.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('c') {
            continue;
        }
        let mut tokens = line.split_whitespace();
        let first = match tokens.next() {
            Some(t) => t,
            None => continue,
        };
        let is_delete = first == "d";
        let mut clause = Vec::new();

        if !is_delete {
            let lit: Lit = first.parse().map_err(|_| format!("Invalid proof token: {}", first))?;
            if lit != 0 {
                clause.push(lit);
            }
        }
        for tok in tokens {
            let lit: Lit = tok.parse().map_err(|_| format!("Invalid proof literal: {}", tok))?;
            if lit == 0 {
                break;
            }
            clause.push(lit);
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

    let assign_lit = |assign: &mut [i8], lit: Lit| -> Result<(), ()> {
        let var = lit.unsigned_abs() as usize;
        if var == 0 || var >= assign.len() {
            return Err(());
        }
        let val = if lit > 0 { 1 } else { -1 };
        if assign[var] == -val {
            return Err(());
        }
        assign[var] = val;
        Ok(())
    };

    for &lit in target {
        let var = lit.unsigned_abs() as usize;
        if var == 0 || var >= assign.len() {
            return false;
        }
        if assign_lit(&mut assign, -lit).is_err() {
            return true;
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
                if assign_lit(&mut assign, unit).is_err() {
                    return true;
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

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() != 3 {
        eprintln!("Usage: xiryu-kernel <formula.cnf> <proof.drat>");
        process::exit(2);
    }

    let cnf_str = fs::read_to_string(&args[1]).unwrap_or_else(|e| {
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
}

use std::{collections::HashMap, env, fs, io::{self, BufRead, Read}, process};
type Lit = i32;
type Clause = Vec<Lit>;

fn digits(s: &str) -> bool {
    s == "0" || (!s.is_empty() && !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit()))
}
fn literal(s: &str) -> Option<Lit> {
    if s == "-0" || !digits(s.strip_prefix('-').unwrap_or(s)) { return None; }
    s.parse().ok().filter(|&l| l != Lit::MIN)
}
fn parse_cnf(text: &str) -> Result<(usize, Vec<Clause>), String> {
    let (mut n, mut count) = (0, None);
    let (mut clauses, mut c) = (vec![], vec![]);
    for line in text.lines().map(str::trim) {
        if line.starts_with('c') { continue; }
        let mut tokens = line.split_whitespace().peekable();
        if tokens.peek() == Some(&"p") {
            let fields = tokens.collect::<Vec<_>>();
            let ["p", "cnf", vars, size] = fields[..] else { return Err("Invalid DIMACS header".into()) };
            if count.is_some() { return Err("Duplicate DIMACS header".into()); }
            let number = |s: &str| s.parse::<usize>().ok().filter(|_| digits(s));
            n = number(vars).ok_or("Invalid var count")?;
            count = Some(number(size).ok_or("Invalid clause count")?);
            continue;
        }
        for tok in tokens {
            let l = literal(tok).ok_or_else(|| format!("Invalid literal: {tok}"))?;
            if l == 0 {
                clauses.push(std::mem::take(&mut c));
            } else {
                n = n.max(l.unsigned_abs() as usize);
                c.push(l);
            }
        }
    }
    if !c.is_empty() { return Err("Last clause is not terminated by 0".into()); }
    if let Some(m) = count.filter(|&m| m != clauses.len()) {
        return Err(format!("Clause count mismatch: header says {m}, found {}", clauses.len()));
    }
    Ok((n, clauses))
}

// Text DRAT: [d] lit* 0, exactly one terminator at end of line.
fn parse_step(line: &str, row: usize) -> Result<(bool, Clause), String> {
    let mut tokens = line.split_whitespace().peekable();
    let delete = tokens.next_if_eq(&"d").is_some();
    let mut c = vec![];
    let mut end = false;
    for (i, tok) in tokens.enumerate() {
        let what = if i == 0 && !delete { "token" } else { "literal" };
        let l = literal(tok).ok_or_else(|| format!("Invalid proof {what}: {tok}"))?;
        if end { return Err(format!("Line {row}: token after terminating 0: {tok}")); }
        end = l == 0;
        if !end { c.push(l); }
    }
    if !end { return Err(format!("Line {row}: proof line is not terminated by 0")); }
    Ok((delete, c))
}

// A proposed derivation can only select active clauses. Recheck each implication
// from the negated target independently of watch positions and previous RUPs.
fn is_rup(values: &mut [i8], clauses: &[&[Lit]], target: &[Lit]) -> bool {
    values.fill(0);
    if target.iter().any(|l| *l == 0 || l.unsigned_abs() as usize >= values.len()) {
        return false;
    }
    for &l in target {
        let v = &mut values[l.unsigned_abs() as usize];
        if *v == l.signum() as i8 { return true; }
        *v = -l.signum() as i8;
    }
    loop {
        let mut progress = false;
        'scan: for &c in clauses {
            let mut unit = None;
            for &l in c {
                let i = l.unsigned_abs() as usize;
                if i == 0 || i >= values.len() { return false; }
                match values[i] * l.signum() as i8 {
                    1 => continue 'scan,
                    0 => unit = Some(if unit.is_none() { l } else { 0 }),
                    _ => {}
                }
            }
            match unit {
                None => return true,
                Some(0) => {}
                Some(l) => {
                    values[l.unsigned_abs() as usize] = l.signum() as i8;
                    progress = true;
                }
            }
        }
        if !progress { return false; }
    }
}
#[derive(Default)]
struct Database {
    clauses: Vec<Clause>,
    // Each watch stores a clause offset and its slot in the literal's list.
    // Bucket zero holds unit clauses. Keep literal order for exact deletion.
    links: Vec<[(usize, usize); 2]>,
    lists: Vec<Vec<(usize, usize)>>,
    values: Vec<i8>,
    trail: Vec<Lit>,
    reasons: Vec<usize>,
}

fn key(l: Lit) -> usize { 2 * l.unsigned_abs() as usize + usize::from(l < 0) }

impl Database {
    fn link(&mut self, id: usize, side: usize, pos: usize) {
        let c = &self.clauses[id];
        let list = &mut self.lists[if c.len() == 1 { 0 } else { key(c[pos]) }];
        self.links[id][side] = (pos, list.len());
        list.push((id, side));
    }
    fn unlink(&mut self, k: usize, slot: usize) {
        let list = &mut self.lists[k];
        list.swap_remove(slot);
        if let Some(&(id, side)) = list.get(slot) {
            self.links[id][side].1 = slot;
        }
    }
    fn add(&mut self, c: Clause) {
        let id = self.clauses.len();
        let size = if c.len() == 1 { 1 } else { c.iter().map(|&l| key(l) + 1).max().unwrap() };
        if self.lists.len() < size { self.lists.resize_with(size, Vec::new); }
        self.links.push([(0, 0); 2]);
        self.clauses.push(c);
        for side in 0..self.clauses[id].len().min(2) { self.link(id, side, side); }
    }
    fn delete(&mut self, c: &[Lit]) {
        let Some(id) = self.clauses.iter().position(|x| x == c) else { return };
        for side in 0..c.len().min(2) {
            let (pos, slot) = self.links[id][side];
            self.unlink(if c.len() == 1 { 0 } else { key(c[pos]) }, slot);
        }
        self.clauses.swap_remove(id);
        self.links.swap_remove(id);
        if let Some(moved) = self.clauses.get(id) {
            for &(pos, slot) in &self.links[id][..moved.len().min(2)] {
                self.lists[if moved.len() == 1 { 0 } else { key(moved[pos]) }][slot].0 = id;
            }
        }
    }
    fn enqueue(&mut self, l: Lit) -> bool {
        let v = &mut self.values[l.unsigned_abs() as usize];
        if *v == 0 {
            *v = l.signum() as i8;
            self.trail.push(l);
        }
        *v == l.signum() as i8
    }
    fn propose(&mut self, target: &[Lit]) {
        self.values.fill(0);
        self.reasons.clear();
        self.trail.clear();
        for &l in target {
            if !self.enqueue(-l) { return; }
        }
        if self.lists.is_empty() { return; }
        for i in 0..self.lists[0].len() {
            let id = self.lists[0][i].0;
            self.reasons.push(id);
            if !self.enqueue(self.clauses[id][0]) { return; }
        }
        let mut head = 0;
        while head < self.trail.len() {
            let k = key(-self.trail[head]);
            head += 1;
            let mut i = 0;
            while let Some(&(id, side)) = self.lists.get(k).and_then(|list| list.get(i)) {
                let c = &self.clauses[id];
                let start = self.links[id][side].0;
                let other = self.links[id][1 - side].0;
                let value = |l: Lit| self.values[l.unsigned_abs() as usize] * l.signum() as i8;
                // Resume after the old position, wrapping once for a new assignment.
                if value(c[other]) != 1 {
                    if let Some(p) = (start + 1..c.len()).chain(0..start)
                        .find(|&p| p != other && value(c[p]) != -1) {
                        self.unlink(k, i);
                        self.link(id, side, p);
                        continue;
                    }
                    self.reasons.push(id);
                    if !self.enqueue(c[other]) { return; }
                }
                i += 1;
            }
        }
    }
    fn check(&mut self, n: usize, target: &[Lit]) -> bool {
        self.values.resize(n + 1, 0);
        self.propose(target);
        let selected: Vec<_> = self.reasons.iter().map(|&i| self.clauses[i].as_slice()).collect();
        is_rup(&mut self.values, &selected, target)
    }
}
// Dense numbering preserves signs and order. Deleting an unknown literal is a no-op.
fn number(vars: &mut HashMap<Lit, Lit>, c: &mut Clause, delete: bool) -> bool {
    for l in c {
        let id = if delete {
            let Some(&id) = vars.get(&l.abs()) else { return false };
            id
        } else {
            let next = vars.len() + 1;
            *vars.entry(l.abs()).or_insert(next as Lit)
        };
        *l = l.signum() * id;
    }
    true
}

type Verdict = Result<(), String>;
fn verify(cnf: &str, mut proof: impl BufRead) -> Result<Verdict, String> {
    let parsed = parse_cnf(cnf);
    let mut error = parsed.as_ref().err().map(|e| format!("CNF Parse Error: {e}"));
    let (mut n, mut clauses) = parsed.unwrap_or_default();
    let mut result = clauses.iter().any(Vec::is_empty).then_some(Ok(()));
    // A late header can shrink n below an existing variable. Only then are
    // the proof-wide bound and the original order of range checks observable.
    let late = clauses.iter().flatten().any(|l| l.unsigned_abs() as usize > n);
    let mut deferred = vec![];
    let mut vars = HashMap::new();
    let mut db = Database::default();
    if !late && result.is_none() {
        for mut c in std::mem::take(&mut clauses) {
            number(&mut vars, &mut c, false);
            db.add(c);
        }
    }
    let mut line = String::new();
    let mut step = 0;
    for row in 1.. {
        line.clear();
        if proof.read_line(&mut line).map_err(|e| format!("Error reading DRAT: {e}"))? == 0 { break; }
        let line = line.trim();
        if error.is_some() || line.is_empty() || line.starts_with('c') { continue; }
        let (delete, mut c) = match parse_step(line, row) {
            Ok(action) => action,
            Err(e) => {
                error = Some(format!("DRAT Parse Error: {e}"));
                continue;
            }
        };
        // Syntax and read errors take precedence even after an empty clause.
        if result.is_some() { continue; }
        step += 1;
        if late {
            for l in &c { n = n.max(l.unsigned_abs() as usize); }
            deferred.push((delete, c));
        } else if delete {
            if number(&mut vars, &mut c, true) { db.delete(&c); }
        } else {
            let mut target = c.clone();
            number(&mut vars, &mut target, false);
            if !db.check(vars.len(), &target) {
                result = Some(Err(format!("Step {step} failed RUP check: {c:?}")));
            } else if c.is_empty() {
                result = Some(Ok(()));
            } else {
                db.add(target);
            }
        }
    }
    if let Some(e) = error { return Err(e); }
    for (i, (delete, c)) in deferred.into_iter().enumerate() {
        if delete {
            if let Some(j) = clauses.iter().position(|x| x == &c) { clauses.swap_remove(j); }
        } else {
            let all: Vec<_> = clauses.iter().map(Vec::as_slice).collect();
            db.values.resize(n + 1, 0);
            if !is_rup(&mut db.values, &all, &c) {
                return Ok(Err(format!("Step {} failed RUP check: {c:?}", i + 1)));
            }
            if c.is_empty() { return Ok(Ok(())); }
            clauses.push(c);
        }
    }
    Ok(result.unwrap_or_else(|| Err("Proof ended without deriving empty clause".into())))
}

fn input_error(e: impl std::fmt::Display) -> ! {
    eprintln!("{e}");
    process::exit(2)
}
fn main() {
    let args: Vec<_> = env::args().collect();
    if args.len() == 2 && args[1] == "--protocol" {
        println!("xiryu-kernel protocol 2");
        return;
    }
    if args.len() != 3 {
        eprintln!("Usage: xiryu-kernel <formula.cnf | -> <proof.drat>   (`-`: read the CNF from stdin)");
        input_error("       xiryu-kernel --protocol");
    }
    let cnf = if args[1] == "-" {
        let mut s = String::new();
        io::stdin().read_to_string(&mut s).map(|_| s)
    } else {
        fs::read_to_string(&args[1])
    }.unwrap_or_else(|e| input_error(format!("Error reading CNF: {e}")));
    let proof = fs::File::open(&args[2]).unwrap_or_else(|e| input_error(format!("Error reading DRAT: {e}")));
    match verify(&cnf, io::BufReader::new(proof)).unwrap_or_else(|e| input_error(e)) {
        Ok(()) => println!("VERIFIED (UNSAT)"),
        Err(reason) => {
            eprintln!("REJECTED: {reason}");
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
        let clauses = [[any_lit(3), any_lit(3)], [any_lit(3), any_lit(3)]];
        let target = [any_lit(3), any_lit(3)];
        let rup = is_rup(&mut [0; 4], &[&clauses[0], &clauses[1]], &target);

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

    // Symbolic length including zero. Unused array elements are never read.
    fn prefix(c: &[Lit]) -> &[Lit] {
        let len: usize = kani::any();
        kani::assume(len <= c.len());
        &c[..len]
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
        let pair = || [any_lit(3), any_lit(3)];
        let (x, y, z, t) = (pair(), pair(), pair(), pair());
        let clauses = [prefix(&x), prefix(&y), prefix(&z)];
        let target = prefix(&t);
        let rup = is_rup(&mut [0; 4], &clauses, target);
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
        let x: [Lit; 2] = kani::any();
        let y: [Lit; 2] = kani::any();
        let t: [Lit; 3] = kani::any();
        let target = prefix(&t);
        let rup = is_rup(&mut [0; 4], &[prefix(&x), prefix(&y)], target);
        let bad_target = target.iter().any(|&l| l == 0 || l.unsigned_abs() as usize > num_vars);
        if bad_target {
            assert!(!rup, "out-of-range target literal accepted");
        }
    }

    #[kani::proof]
    #[kani::unwind(5)]
    fn prove_is_rup_reset() {
        let mut values = [0; 4];
        let c = &[1, 2, 3][..];
        is_rup(&mut values, &[c], &[1, any_lit(3)]);
        assert!(!is_rup(&mut values, &[c], &[1, 2]));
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
    use super::*;
    struct Rng(u64);
    impl Rng {
        fn below(&mut self, n: u64) -> u64 {
            self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
            let mut z = self.0;
            z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
            (z ^ (z >> 31)) % n
        }
        fn lit(&mut self, n: usize) -> Lit {
            let v = (self.below(n as u64) + 1) as Lit;
            if self.below(2) == 0 { v } else { -v }
        }
        fn clause(&mut self, n: usize, max: u64) -> Clause {
            (0..self.below(max + 1)).map(|_| self.lit(n)).collect()
        }
        fn formula(&mut self, n: usize, m: usize) -> Vec<Clause> {
            (0..m).map(|_| {
                let mut c = self.clause(n, 3);
                if c.is_empty() { c.push(self.lit(n)); }
                c
            }).collect()
        }
    }
    fn sat_by(m: u32, c: &[Lit]) -> bool {
        c.iter().any(|&l| ((m >> (l.unsigned_abs() - 1)) & 1 == 1) == (l > 0))
    }
    fn models(n: usize, f: &[Clause]) -> impl Iterator<Item = u32> + '_ {
        (0..1 << n).filter(move |&m| f.iter().all(|c| sat_by(m, c)))
    }
    fn sweep(n: usize, f: &[Clause], c: &[Lit]) -> bool {
        let all: Vec<_> = f.iter().map(Vec::as_slice).collect();
        is_rup(&mut vec![0; n + 1], &all, c)
    }
    #[test]
    fn watched_steps_match_sweep_after_updates() {
        let mut rng = Rng(152);
        for _ in 0..2000 {
            let mut db = Database::default();
            let mut f = rng.formula(5, 8);
            for c in &f { db.add(c.clone()); }
            for _ in 0..40 {
                if !f.is_empty() && rng.below(4) == 0 {
                    let c = &f[rng.below(f.len() as u64) as usize];
                    db.delete(c);
                    f.swap_remove(f.iter().position(|x| x == c).unwrap());
                } else {
                    let c = rng.clause(5, 5);
                    let expected = sweep(5, &f, &c);
                    assert_eq!(db.check(5, &c), expected, "F={f:?} C={c:?}");
                    if expected && !c.is_empty() {
                        db.add(c.clone());
                        f.push(c);
                    }
                }
                assert_eq!(db.clauses, f);
            }
        }
    }
    #[test]
    fn move_then_delete_duplicate_and_reuse_after_conflict() {
        let mut db = Database::default();
        db.add(vec![1, 2, 3]);
        assert!(!db.check(4, &[1]));
        for c in [vec![-3], vec![1, 2, 3], vec![4, 4]] { db.add(c); }
        assert!(db.check(4, &[1, 2]));
        assert!(db.links[0].iter().any(|&(p, _)| p == 2));
        db.delete(&[3, 2, 1]);
        db.delete(&[1, 2, 3]);
        assert!(db.check(4, &[1, 2]));
        db.delete(&[1, 2, 3]);
        assert!(!db.check(4, &[1, 2]));
        db.add(vec![1, 2, 3]);
        assert!(db.check(4, &[1, 2]));
        db.delete(&[-3]);
        assert!(!db.check(4, &[1, 2]));
    }
    #[test]
    fn rup_oracle_fuzz_is_rup_implies_entailment() {
        let mut rng = Rng(0xA11CE);
        let mut hits = 0;
        for _ in 0..30_000 {
            let n = 1 + rng.below(8) as usize;
            let m = rng.below(3 * n as u64 + 2) as usize;
            let f = rng.formula(n, m);
            let c = rng.clause(n, 3);
            if sweep(n, &f, &c) {
                for mdl in models(n, &f) {
                    assert!(sat_by(mdl, &c), "F={f:?} C={c:?} model={mdl:b}");
                }
                if models(n, &f).next().is_some() { hits += 1; }
            }
        }
        assert!(hits > 1000, "only {hits} non-trivial RUP hits");
    }
    fn push(s: &mut String, c: &[Lit]) {
        for l in c { s.push_str(&format!("{l} ")); }
        s.push_str("0\n");
    }
    fn proof(rng: &mut Rng, n: usize, f: &[Clause]) -> String {
        let mut s = String::new();
        for _ in 0..1 + rng.below(10) {
            let pick = &f[rng.below(f.len() as u64) as usize];
            let c = match rng.below(7) {
                0 | 1 => {
                    let other = &f[rng.below(f.len() as u64) as usize];
                    let mut r = vec![];
                    if let Some(&p) = pick.iter().find(|&&l| other.contains(&-l)) {
                        r.extend(pick.iter().filter(|&&l| l != p));
                        r.extend(other.iter().filter(|&&l| l != -p));
                    }
                    r
                }
                2 => { s.push_str("d "); pick.clone() }
                3 => {
                    let mut c = pick.clone();
                    let i = rng.below(c.len() as u64) as usize;
                    if rng.below(2) == 0 { c.remove(i); } else { c[i] = -c[i]; }
                    c
                }
                4 => rng.clause(n + 1, 3),
                _ => vec![],
            };
            push(&mut s, &c);
        }
        s + "0\n"
    }
    #[test]
    fn verify_oracle_fuzz_never_accepts_satisfiable_formula() {
        let mut rng = Rng(0xB0B);
        let (mut sat, mut deep) = (0, 0);
        for _ in 0..60_000 {
            let n = 1 + rng.below(10) as usize;
            let m = 1 + rng.below(4 * n as u64 + 2) as usize;
            let f = rng.formula(n, m);
            if models(n, &f).next().is_none() { continue; }
            sat += 1;
            let mut cnf = format!("p cnf {n} {m}\n");
            for c in &f { push(&mut cnf, c); }
            let p = proof(&mut rng, n, &f);
            let reason = verify(&cnf, p.as_bytes()).unwrap().expect_err("verified SAT");
            if !reason.starts_with("Step 1 ") { deep += 1; }
        }
        assert!(sat > 15_000 && deep > 4_000, "sat={sat} deep={deep}");
    }
    #[test]
    fn is_rup_rejects_out_of_range_target_literal_in_any_position() {
        let f = &[vec![1, 2]];
        for bad in [0, 3, -3, Lit::MAX, Lit::MIN] {
            for c in [vec![1, -1, bad], vec![2, 1, -1, bad], vec![1, bad, -1], vec![bad, 1, -1], vec![1, 2, bad]] {
                assert!(!sweep(2, f, &c), "accepted {c:?}");
            }
        }
        for c in [vec![1, -1], vec![2, 1, -1], vec![1, 2]] { assert!(sweep(2, f, &c)); }
    }
    #[test]
    fn complementary_units_are_verified() {
        for v in 1..=5 {
            let cnf = format!("p cnf 5 2\n{v} 0\n-{v} 0\n");
            assert_eq!(verify(&cnf, &b"0\n"[..]), Ok(Ok(())));
        }
    }
    #[test]
    fn absent_deletions_do_not_allocate_ids() {
        let mut vars = HashMap::from([(1, 1)]);
        assert!(!number(&mut vars, &mut vec![1, -7], true));
        assert_eq!(vars, HashMap::from([(1, 1)]));
    }
    #[test]
    fn read_error_overrides_syntax_error_and_verdict() {
        for proof in [&b"0\n\xff"[..], &b"junk\n\xff"[..]] {
            let e = verify("1 0\n-1 0\n", proof).unwrap_err();
            assert!(e.starts_with("Error reading DRAT:"), "{e}");
        }
    }
}

//! A small patch domain. Each device upgrades once, atomically.
use xiryu_forge_rs::{
    cli::tools::{find_cadical, find_kernel},
    cnf::{eval_ast, Spec, Val},
    solver::SolverConfig,
    verify::verify_spec,
    xry_parser::parse_xry_spec,
};
pub type Edge = (usize, usize);
pub type State = usize;
#[derive(Clone, Debug)]
pub struct System {
    // Protocol sets as bit masks, before and after the update. Device zero is the service.
    pub protocols: Vec<[u8; 2]>,
    pub needs: Vec<Edge>,  // consumer -> mandatory supplier
    pub before: Vec<Edge>, // earlier -> later
}
pub fn bank() -> System {
    // API expands support first. Bank retires v1. The last pair is unrelated.
    System {
        protocols: vec![[1, 3], [1, 2], [1, 1], [1, 1]],
        needs: vec![(0, 1), (2, 3)],
        before: vec![],
    }
}
pub fn has(s: State, i: usize) -> bool {
    s & (1 << i) != 0
}
impl System {
    pub fn size(&self) -> usize {
        self.protocols.len()
    }
    pub fn all(&self) -> State {
        assert!((1..=8).contains(&self.size()));
        (1 << self.size()) - 1
    }
    pub fn enabled(&self, s: State, i: usize) -> bool {
        !has(s, i) && self.before.iter().all(|&(a, b)| b != i || has(s, a))
    }
    // Reference evaluation propagates unavailability backwards to a fixed point.
    pub fn available(&self, s: State) -> bool {
        let protocols = |i: usize| self.protocols[i][has(s, i) as usize];
        let mut down = 0;
        loop {
            let prev = down;
            for &(a, b) in &self.needs {
                if has(down, b) || protocols(a) & protocols(b) == 0 {
                    down |= 1 << a;
                }
            }
            if prev == down {
                return !has(down, 0);
            }
        }
    }
    pub fn reachable(&self) -> Vec<usize> {
        let mut seen = vec![0];
        let mut i = 0;
        while i < seen.len() {
            for &(a, b) in &self.needs {
                if a == seen[i] && !seen.contains(&b) {
                    seen.push(b);
                }
            }
            i += 1;
        }
        seen
    }
    // Translation enumerates incompatible version pairs on required links.
    pub fn xry(&self, steps: usize) -> String {
        let mut text = format!("mode bmc\nsteps {steps}\n");
        for i in 0..self.size() {
            text += &format!("var u{i}\ninit not u{i}\n");
        }
        for i in 0..self.size() {
            text += &format!("action update{i}: not u{i}");
            for &(a, b) in &self.before {
                if b == i {
                    text += &format!(" and u{a}");
                }
            }
            text += &format!(" => next.u{i}\n");
        }
        let required = self.reachable();
        let mut bad = vec!["false".to_string()];
        for &(a, b) in &self.needs {
            if !required.contains(&a) {
                continue;
            }
            for (i, p) in self.protocols[a].iter().enumerate() {
                for (j, q) in self.protocols[b].iter().enumerate() {
                    if !(0..8).any(|bit| p & (1 << bit) != 0 && q & (1 << bit) != 0) {
                        let literal = |k, v| {
                            if v == 1 {
                                format!("u{k}")
                            } else {
                                format!("not u{k}")
                            }
                        };
                        bad.push(format!("({} and {})", literal(a, i), literal(b, j)));
                    }
                }
            }
        }
        text + &format!("forbid {}\n", bad.join(" or "))
    }
    pub fn spec(&self, steps: usize) -> Spec {
        parse_xry_spec(&self.xry(steps)).unwrap()
    }
}
pub fn atoms(n: usize, s: State) -> Vec<bool> {
    (0..n).map(|i| has(s, i)).collect()
}
pub fn safe(spec: &Spec, s: State) -> bool {
    let vals = atoms(spec.num_atoms, s);
    !spec
        .forbids
        .iter()
        .any(|f| eval_ast(f, &vals, None, None).unwrap())
}
pub fn verify(spec: &Spec) -> Result<Option<Vec<usize>>, String> {
    let cfg = SolverConfig {
        cadical: find_cadical().map_err(|e| e.line())?,
        kernel: find_kernel("XIRYU_KERNEL", "xiryu-kernel").map_err(|e| e.line())?,
        threads: 1,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let out = verify_spec(&cfg, spec).map_err(|e| e.message().to_owned())?;
    match (out.status, out.trace) {
        ("VERIFIED", None) => Ok(None),
        ("VIOLATION", Some(rows)) => Ok(Some(
            rows.iter()
                .map(|row| {
                    row.iter().enumerate().fold(0, |s, (i, v)| {
                        if *v == Val::Bool(true) {
                            s | (1 << i)
                        } else {
                            s
                        }
                    })
                })
                .collect(),
        )),
        _ => Err(format!("{} {}", out.status, out.detail)),
    }
}

// Exhaustively compare parsed action guards, frames and forbidden states with
// the reference on small inputs. The translator emits only boolean slots.
pub fn agrees(m: &System, spec: &Spec) -> bool {
    if spec.num_atoms != m.size()
        || spec.actions.len() != m.size()
        || !spec.rules.is_empty()
        || !spec.transitions.is_empty()
    {
        return false;
    }
    let rows: Vec<_> = (0..=m.all()).map(|s| atoms(m.size(), s)).collect();
    for (s, x) in rows.iter().enumerate() {
        if spec
            .inits
            .iter()
            .all(|f| eval_ast(f, x, None, None).unwrap())
            != (s == 0)
            || safe(spec, s) != m.available(s)
        {
            return false;
        }
        for (i, a) in spec.actions.iter().enumerate() {
            let guard = eval_ast(&a.guard, x, None, None).unwrap();
            for (t, y) in rows.iter().enumerate() {
                let possible = guard && eval_ast(&a.effect, x, Some(y), None).unwrap();
                if possible != (m.enabled(s, i) && t == s | (1 << i)) {
                    return false;
                }
            }
        }
    }
    true
}

//! Safety only. Projecting a hidden upgrade erases one step, so depth never increases.
use super::model::*;
use std::time::Instant;
use xiryu_forge_rs::cnf::build_safety;

fn project(s: State, keep: &[usize]) -> State {
    keep.iter()
        .enumerate()
        .fold(0, |r, (j, &i)| r | ((has(s, i) as usize) << j))
}
fn lift(t: State, keep: &[usize]) -> State {
    keep.iter()
        .enumerate()
        .fold(0, |r, (j, &i)| r | ((has(t, j) as usize) << i))
}

fn checked(full: &System, keep: &[usize]) -> Result<System, String> {
    if keep.first() != Some(&0) || project(0, keep) != 0 {
        return Err("initial projection".into());
    }
    let links = |edges: &[Edge]| {
        edges
            .iter()
            .filter_map(|(a, b)| {
                Some((
                    keep.iter().position(|i| i == a)?,
                    keep.iter().position(|i| i == b)?,
                ))
            })
            .collect()
    };
    let reduced = System {
        protocols: keep.iter().map(|&i| full.protocols[i]).collect(),
        before: links(&full.before),
        needs: links(&full.needs),
    };
    for s in 0..=full.all() {
        let t = project(s, keep);
        if full.available(s) != reduced.available(t) {
            return Err(format!("availability differs at {s}"));
        }
        for i in 0..full.size() {
            if !full.enabled(s, i) {
                continue;
            }
            let next = project(s | (1 << i), keep);
            if next != t
                && !(0..reduced.size()).any(|j| reduced.enabled(t, j) && next == t | (1 << j))
            {
                return Err(format!("transition lost at {s} update{i}"));
            }
        }
    }
    Ok(reduced)
}

pub fn replay(m: &System, path: &[State], steps: usize) -> bool {
    path.first() == Some(&0)
        && path.len() <= steps + 1
        && path
            .windows(2)
            .all(|w| (0..m.size()).any(|i| m.enabled(w[0], i) && w[1] == w[0] | (1 << i)))
        && !m.available(*path.last().unwrap())
}

fn solve(
    m: &System,
    steps: usize,
    label: &str,
    start: Instant,
) -> Result<Option<Vec<State>>, String> {
    let spec = m.spec(steps);
    if !agrees(m, &spec) {
        return Err("translation check failed".into());
    }
    let cnf = build_safety(&spec, steps, true, false)?;
    let trace = verify(&spec)?;
    if trace.as_ref().is_some_and(|path| !replay(m, path, steps)) {
        return Err("native counterexample failed local replay".into());
    }
    println!("{label}: {} valuations, depth {steps} CNF {} variables, {} clauses, elapsed {:?}, trace {trace:?}",
        m.all()+1,cnf.num_vars,cnf.clauses.len(),start.elapsed());
    Ok(trace)
}

fn reduced_run(
    full: &System,
    keep: &[usize],
    start: Instant,
) -> Result<Option<Vec<State>>, String> {
    let m = checked(full, keep)?;
    let steps = full.size();
    let trace = solve(&m, steps, "reduced", start)?;
    let lifted = trace.map(|path| path.into_iter().map(|s| lift(s, keep)).collect::<Vec<_>>());
    if let Some(path) = &lifted {
        if !replay(full, path, steps) {
            return Err("counterexample does not replay".into());
        }
    }
    Ok(lifted)
}

fn with_fallback(
    full: &System,
    attempt: Result<Option<Vec<State>>, String>,
) -> Result<Option<Vec<State>>, String> {
    attempt.or_else(|why| {
        println!("Fallback to full model: {why}");
        solve(full, full.size(), "fallback", Instant::now())
    })
}

pub fn compare(full: &System) -> Result<(), String> {
    let baseline = solve(full, full.size(), "full", Instant::now())?;
    let start = Instant::now();
    let attempt = reduced_run(full, &full.reachable(), start);
    let result = with_fallback(full, attempt)?;
    if baseline.is_some() != result.is_some() {
        return Err("verdict mismatch".into());
    }
    println!(
        "Full-model witness after replay: {result:?}, total including fallback: {:?}",
        start.elapsed()
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn bad(m: &System, steps: usize) -> bool {
        (0..=m.all()).any(|s| s.count_ones() as usize <= steps && !m.available(s))
    }
    #[test]
    fn compare_all_bounds_for_unconstrained_topologies() {
        for edges in [
            vec![(0, 1), (1, 2)],
            vec![(0, 1), (0, 2)],
            vec![(0, 1), (1, 0)],
            vec![(0, 1), (2, 3)],
        ] {
            let mut full = bank();
            full.needs = edges;
            let reduced = checked(&full, &full.reachable()).unwrap();
            assert!(agrees(&full, &full.spec(full.size())));
            assert!(agrees(&reduced, &reduced.spec(full.size())));
            for k in 0..=full.size() {
                assert_eq!(bad(&full, k), bad(&reduced, k));
            }
        }
    }
    #[test]
    fn lost_supplier_and_spurious_witness_are_detected() {
        let mut m = bank();
        assert!(checked(&m, &[0]).is_err());
        assert!(replay(&m, &[0, 2], 1));
        assert!(!replay(&m, &[0, 3], 1));
        m.before.push((2, 1));
        assert!(!replay(&m, &[0, 2], 1));
        assert!(replay(&m, &[0, 4, 6], 2));
    }
}

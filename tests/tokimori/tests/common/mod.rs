use tokimori::{Lasso, Model};
use xiryu_decl_ir::{parser::parse_declarative_spec, schema::load_declarative_schema_from_source};
use xiryu_decl_semantics::build_semantics;
use xiryu_forge_rs::{
    cnf::{Mode, Val},
    explore::{run_explore, ExploreOutput},
    json::parse_json,
    tv::{eval_b, BSemantics},
};

const SCHEMA: &str = "../../xiryu-forge/declarative_templates/state_machine.toml";
pub const INEVITABLE: &str = "inevitable state == s2";
pub const RESPONSE: &str = "leads_to state == s1 -> state == s2";

pub fn total_graphs() -> impl Iterator<Item = [u8; 3]> {
    (1..=7).flat_map(|a| (1..=7).flat_map(move |b| (1..=7).map(move |c| [a, b, c])))
}

// Each row is a bit set of destinations. A step takes one declared transition.
pub fn compile(rows: [u8; 3], directive: &str, property: &str) -> Machine {
    let mut spec = String::from("mode ltl_complete\nsteps 6\nstates s0, s1, s2\ninitial s0\n");
    for (from, row) in rows.iter().enumerate() {
        for to in 0..3 {
            if row & (1 << to) != 0 {
                spec.push_str(&format!("transition t{from}{to}: s{from} -> s{to}\n"));
            }
        }
    }
    spec.push_str(directive);
    spec.push('\n');
    spec.push_str(property);
    let schema = load_declarative_schema_from_source(SCHEMA, None, None).unwrap();
    let parsed = parse_declarative_spec(&schema, &spec, &Default::default())
        .unwrap_or_else(|e| panic!("{spec}\n{e:?}"));
    let json = build_semantics(&parsed).unwrap().to_tv_json();
    let sem = BSemantics::from_json(&parse_json(&json).unwrap()).unwrap();
    assert_eq!(sem.mode, Mode::LtlComplete);
    assert_eq!(
        sem.justices.len() + sem.compassions.len(),
        usize::from(!directive.is_empty()),
        "{spec}"
    );
    assert_eq!(sem.vars.len(), 1);
    assert_eq!(
        sem.vars[0].values,
        ["st_s0", "st_s1", "st_s2"].map(|s| Val::Enum(s.into()))
    );
    let model = Machine(sem);
    assert_eq!(model.initial(), [0]);
    // Check the compiler and adapter against the source graph, even off the reachable path.
    for (s, row) in rows.iter().enumerate() {
        let mut actual: Vec<_> = model
            .successors(&s)
            .into_iter()
            .map(|(i, t)| {
                assert_eq!(model.0.transitions[i].label, format!("t{s}{t}"));
                t
            })
            .collect();
        actual.sort_unstable();
        let expected: Vec<_> = (0..3).filter(|t| row & (1 << t) != 0).collect();
        assert_eq!(actual, expected, "from s{s} in {spec}");
    }
    model
}

pub struct Machine(pub BSemantics);

impl Model for Machine {
    type State = usize;
    type Action = usize;
    type Atom = usize;

    fn initial(&self) -> Vec<usize> {
        let sem = &self.0;
        (0..3)
            .filter(|&s| {
                eval_b(&sem.init, &[s], None, None, &sem.transitions).unwrap()
                    && eval_b(&sem.assume, &[s], None, None, &sem.transitions).unwrap()
            })
            .collect()
    }

    fn successors(&self, s: &usize) -> Vec<(usize, usize)> {
        let sem = &self.0;
        let mut edges = Vec::new();
        for (i, action) in sem.transitions.iter().enumerate() {
            for t in 0..3 {
                let enabled = eval_b(
                    &action.rel,
                    &[*s],
                    Some(&[t]),
                    Some(&action.name),
                    &sem.transitions,
                )
                .unwrap();
                if enabled && eval_b(&sem.assume, &[t], None, None, &sem.transitions).unwrap() {
                    edges.push((i, t));
                }
            }
        }
        edges
    }

    fn holds(&self, s: &usize, atom: &usize) -> bool {
        s == atom
    }
}

pub fn explore(model: &Machine) -> ExploreOutput {
    run_explore(&model.0, "explore_ltl", 100, None).unwrap()
}

// Replay checks path legality and loop closure. Check the missed goal separately,
// including the whole cycle when the trigger is inside the repeating segment.
pub fn replay(model: &Machine, witness: &Lasso<usize, usize>, trigger: Option<usize>) {
    witness.replay(model).unwrap();
    let word = &witness.path.states[..witness.path.steps.len()];
    assert!(!word[witness.loop_start..].contains(&2));
    if let Some(p) = trigger {
        assert!(word
            .iter()
            .enumerate()
            .any(|(i, &s)| s == p && !word[i..].contains(&2)));
    } else {
        assert!(!word.contains(&2));
    }
}

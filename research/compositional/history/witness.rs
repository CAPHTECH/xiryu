// Q4–Q5: a fixed product on both revisions. The unrelated component consumes
// the first three global candidates (two initial states + background.tick).
use crate::compose::{
    contracts::Cache, Action, Domain, Kind, Limits, Product, Rule, Status, Trace, Value::Int,
};

fn fixture(first: Kind) -> Product {
    let background = Domain {
        name: "background".into(),
        states: 2,
        initial: vec![0, 1],
        actions: vec![Action {
            name: "tick".into(),
            edges: vec![(0, 1)],
            ..Default::default()
        }],
        ..Default::default()
    };
    let pipeline = Domain {
        name: "pipeline".into(),
        states: 3,
        initial: vec![0],
        public: [("phase".into(), vec![Int(0), Int(1), Int(2)])].into(),
        actions: vec![Action {
            name: "advance".into(),
            edges: vec![(0, 1), (1, 2)],
            ..Default::default()
        }],
    };
    Product {
        domains: vec![background, pipeline],
        rules: vec![
            Rule {
                name: "first".into(),
                kind: first,
                forbidden: vec![("pipeline.phase".into(), Int(1))],
            },
            Rule {
                name: "second".into(),
                kind: Kind::Guarantee("pipeline".into()),
                forbidden: vec![("pipeline.phase".into(), Int(2))],
            },
        ],
        ..Default::default()
    }
}

#[test]
fn rule_witnesses() {
    let low = Limits {
        depth: 4,
        tuples: 3,
    };
    for (case, kind) in [
        ("guarantees", Kind::Guarantee("pipeline".into())),
        ("transient", Kind::Safety),
    ] {
        let product = fixture(kind);
        let full = product.check(Limits { tuples: 64, ..low }).unwrap();
        let short = product.check(low).unwrap();
        let assessment = Cache::default().check(&product, low).unwrap();
        let fallback = assessment.fallback.as_ref().unwrap();
        assert_eq!(full.status, Status::Complete);
        assert_eq!(short.status, Status::TupleLimit);
        assert_eq!(fallback.status, Status::TupleLimit);
        assert_eq!(short.prefixes, fallback.prefixes);
        assert!(!full.safe() && !short.safe() && !assessment.safe());
        assert_eq!(short.prefixes[2][1].actions, ["background.tick"]);

        // Count only a matching final rule, replayed on the original product.
        for (rule, steps) in [("first", 1), ("second", 2)] {
            let violates = |path: &Trace| {
                path.last()
                    .unwrap()
                    .violations
                    .iter()
                    .any(|(_, r)| r == rule)
            };
            let reference = full.prefixes.iter().find(|path| violates(path)).unwrap();
            product.replay(reference).unwrap();
            assert_eq!(reference.len() - 1, steps);
            assert!(!short.prefixes.iter().any(violates));
            let found = match assessment.counterexample(rule) {
                Some(trace) => {
                    product.replay(trace).unwrap();
                    assert!(violates(trace));
                    assert!(full.prefixes.contains(trace));
                    assert_eq!(trace.len(), reference.len());
                    steps.to_string()
                }
                None => "-".to_string(),
            };
            println!("case={case} rule={rule} full={steps} low=- cache={found}");
        }
    }
}

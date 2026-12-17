use super::*;
use crate::xry_parser::parse_xry_spec;
use std::collections::HashSet;

fn phases(spec: &Spec) -> Vec<CompiledCnf> {
    let mut out = vec![sanity_cnf(spec).unwrap()];
    match spec.mode {
        Mode::Bmc | Mode::Induction => {
            for depth in 0..=spec.steps {
                out.push(build_safety(spec, depth, true, false).unwrap());
            }
            if spec.mode == Mode::Induction {
                out.push(build_safety(spec, spec.steps + 1, false, true).unwrap());
            }
        }
        Mode::Ltl | Mode::LtlComplete => {
            for property in [false, true] {
                out.push(build_ltl_lasso_cnf(spec, property).unwrap());
            }
            if spec.mode == Mode::LtlComplete {
                for goal in &spec.eventuallies {
                    out.push(build_ltl_completeness_cnf(spec, CompProp::Eventually(goal)).unwrap());
                }
                for (tr, goal) in &spec.always_eventuallies {
                    out.push(
                        build_ltl_completeness_cnf(spec, CompProp::AlwaysEventually(tr, goal))
                            .unwrap(),
                    );
                }
            }
        }
    }
    out
}

#[test]
fn annotations_leave_every_phase_unchanged() {
    for text in [
        "mode bmc\nsteps 2\nenum st = a | b\nvar x\ninit st == a and not x\nrule true\naction go: st == a => next.st == b and next.x\nforbid st == b and not x\n",
        "mode induction\nsteps 1\nint c 0..3\ninit c == 0\nrule c <= 3\naction step: c < 2 => next.c == c + 1\ninvariant c <= 2\n",
        "mode ltl_complete\nsteps 2\nvar done\ninit not done\naction finish: not done => next.done\naction loop: done => next.done\nweak_fair finish\neventually done\nalways_eventually not done -> done\n",
    ] {
        let annotated = text.trim_end().replace("\n", "\n#: doc: test\n");
        let compile = |s| phases(&parse_xry_spec(s).unwrap());
        let clean = compile(text);
        let annotated = compile(&annotated);
        assert_eq!(clean.len(), annotated.len());
        for (a, b) in clean.iter().zip(annotated) {
            assert_eq!(a.num_vars, b.num_vars);
            assert_eq!(a.clauses, b.clauses);
            assert_eq!(a.loop_vars, b.loop_vars);
        }
    }
}

#[test]
fn typed_slots_are_injective_and_decode_round_trips() {
    for text in [
        "mode bmc\nsteps 2\nenum a = _x | y\nenum a_ = x | z\ninit a_==z\nforbid a==_x\n",
        "mode induction\nsteps 1\nenum e = red | green\nvar e__red\ninit e==green\ninit e__red\nforbid e==green and e__red\n",
        "mode bmc\nsteps 1\nint n 0..1\nvar n__1\ninit n==0\ninit n__1\nforbid n==0 and n__1\nint m -2..1\nenum k = 1 | 01 | _1\n",
        "mode ltl\nsteps 3\nenum a = _x | y\nenum a_ = x | z\nvar a___x\nint n -1..1\neventually a_==x\nalways_eventually a==_x -> n==-1\n",
    ] {
        let spec = parse_xry_spec(text).unwrap();
        for cnf in phases(&spec) {
            let env = make_base_env(&spec, cnf.steps).unwrap();
            let id = |t, slot| env.lit_id(t, true, false, slot).unwrap();
            let mut used = HashSet::new();
            for t in 0..=cnf.steps {
                for d in &spec.decls {
                    assert_eq!(d.atom_slots.len(), if d.kind == DeclKind::Bool {1} else {d.values.len()});
                    for &slot in &d.atom_slots {
                        let var = id(t,slot);
                        assert!(var > 0 && var as usize <= cnf.num_vars && used.insert(var));
                    }
                }
            }
            assert_eq!(used.len(),(cnf.steps+1)*cnf.num_atoms);
            assert!(cnf.loop_vars.iter().all(|(_,v)| !used.contains(v)));
            for sample in 0..20 {
                let mut assignment = vec![false; cnf.num_vars+1];
                for t in 0..=cnf.steps {
                    let mut expected = Vec::new();
                    for (i,d) in spec.decls.iter().enumerate() {
                        let n = sample + t + i;
                        if d.kind == DeclKind::Bool {
                            assignment[id(t,d.atom_slots[0]) as usize] = n % 2 == 0;
                            expected.push(Val::Bool(n % 2 == 0));
                        } else {
                            let j = n % d.values.len();
                            assignment[id(t,d.atom_slots[j]) as usize] = true;
                            expected.push(d.values[j].clone());
                        }
                    }
                    assert_eq!(cnf.decode_state(&spec.decls,&assignment,t).unwrap(),expected);
                }
            }
        }
    }
}

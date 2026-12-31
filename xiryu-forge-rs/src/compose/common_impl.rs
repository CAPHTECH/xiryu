use super::common_spec::{Common, Coverage, Probe, SuiteLimits};
use super::observation_impl::{Graph, States};
use super::observation_spec::{Frame, OnlyIn};
use super::{BTreeMap, BTreeSet, Report, Step};
use std::rc::Rc;

struct Node<'a> {
    side: usize,
    source: &'a [usize],
    opposite: Rc<States<'a>>,
    frame: Frame,
    parent: Option<(usize, &'a [String])>,
}

enum Goal {
    First { max_nodes: usize },
    Suite(SuiteLimits),
}

fn witness<'a>(
    nodes: &[Node<'a>],
    mut index: usize,
    group: &'a [String],
    terminal: Frame,
) -> (OnlyIn, Vec<Frame>, Vec<&'a [String]>) {
    let side = if nodes[index].side == 0 {
        OnlyIn::Old
    } else {
        OnlyIn::Model
    };
    let mut groups = vec![group];
    let mut frames = vec![terminal];
    while let Some((parent, group)) = nodes[index].parent {
        groups.push(group);
        let frame = &nodes[index].frame;
        if !frame.actions.is_empty() {
            frames.push(frame.clone());
        }
        index = parent;
    }
    frames.push(nodes[index].frame.clone());
    frames.reverse();
    groups.reverse();
    (side, frames, groups)
}

pub(crate) fn shortest_common(
    old: &Report,
    model: &Report,
    owners: &BTreeSet<String>,
    old_groups: &[Vec<String>],
    model_groups: &[Vec<String>],
    refusals: bool,
    max_nodes: usize,
) -> Common {
    let Coverage::Complete(probes) = search(
        old,
        model,
        owners,
        old_groups,
        model_groups,
        refusals,
        Goal::First { max_nodes },
    ) else {
        return Common::Limit;
    };
    let Some(probe) = probes.into_iter().next() else {
        return Common::NoDifference;
    };
    match probe.differences.into_iter().next() {
        Some((side, frames)) => Common::Found(side, frames, probe.actions),
        None => Common::NoDifference,
    }
}

pub(crate) fn common_suite(
    old: &Report,
    model: &Report,
    owners: &BTreeSet<String>,
    old_groups: &[Vec<String>],
    model_groups: &[Vec<String>],
    refusals: bool,
    limits: SuiteLimits,
) -> Coverage {
    search(
        old,
        model,
        owners,
        old_groups,
        model_groups,
        refusals,
        Goal::Suite(limits),
    )
}

fn search<'a>(
    old: &'a Report,
    model: &'a Report,
    owners: &BTreeSet<String>,
    old_groups: &'a [Vec<String>],
    model_groups: &[Vec<String>],
    refusals: bool,
    goal: Goal,
) -> Coverage {
    let selected = |name: &str| {
        name.split_once('.')
            .is_some_and(|(owner, _)| owners.contains(owner))
    };
    let project = |step: &Step| Frame {
        actions: step
            .actions
            .iter()
            .filter(|a| selected(a))
            .cloned()
            .collect(),
        state: step
            .observations
            .iter()
            .filter(|(k, _)| selected(k))
            .map(|(k, v)| (k.clone(), *v))
            .collect(),
        refused: false,
    };

    // Complete reports with unique resets start with their sole initial prefix.
    let initial = [&old.prefixes[0][0], &model.prefixes[0][0]];
    let resets = initial.map(project);
    if resets[0] != resets[1] {
        if matches!(goal, Goal::Suite(SuiteLimits { max_cases: 0, .. })) {
            return Coverage::PlanLimit;
        }
        let [old, model] = resets;
        return Coverage::Complete(vec![Probe {
            actions: vec![],
            differences: vec![(OnlyIn::Old, vec![old]), (OnlyIn::Model, vec![model])],
        }]);
    }
    let max_nodes = match goal {
        Goal::First { max_nodes } => max_nodes,
        Goal::Suite(limits) => limits.max_nodes,
    };
    if max_nodes == 0 {
        return Coverage::Limit;
    }

    // operation_groups returns ordered plan keys. Restrict only the driven
    // side. Its deterministic applied edges are the last steps of prefixes.
    let shared: Vec<_> = old_groups
        .iter()
        .filter(|group| model_groups.binary_search(group).is_ok())
        .map(Vec::as_slice)
        .collect();
    let edges = [old, model].map(|report| {
        report
            .prefixes
            .iter()
            .filter_map(|path| {
                let (step, prefix) = path.split_last()?;
                Some((
                    (prefix.last()?.state.as_slice(), step.actions.as_slice()),
                    step,
                ))
            })
            .collect::<BTreeMap<_, _>>()
    });
    let graphs = [
        Graph::project(old, owners, if refusals { old_groups } else { &[] }),
        Graph::project(model, owners, if refusals { model_groups } else { &[] }),
    ];
    let mut seen = [BTreeSet::new(), BTreeSet::new()];
    let mut nodes = Vec::new();
    for (side, frame) in resets.into_iter().enumerate() {
        let source = initial[side].state.as_slice();
        let other = initial[1 - side].state.as_slice();
        let opposite = Rc::new(graphs[1 - side].close(States::from([other])));
        seen[side].insert((source, Rc::clone(&opposite)));
        nodes.push(Node {
            side,
            source,
            opposite,
            frame,
            parent: None,
        });
    }

    let mut transitions = BTreeSet::new();
    let mut inputs = BTreeMap::<_, usize>::new();
    let mut probes = Vec::<Probe>::new();

    // BFS makes the first occurrence shortest. Discard repeated transitions
    // before walking parent links, then charge only distinct concrete inputs.
    let mut record =
        |nodes: &[Node<'a>], index: usize, group: &'a [String], frame: Frame, depth: usize| {
            if let Goal::Suite(limits) = goal {
                let node = &nodes[index];
                let key = (
                    node.side,
                    node.frame.state.clone(),
                    group,
                    frame.refused,
                    frame.state.clone(),
                );
                if !transitions.insert(key) {
                    return Ok(());
                }
                if depth > limits.max_depth {
                    return Err(Coverage::PlanLimit);
                }
            }
            let (side, frames, groups) = witness(nodes, index, group, frame);
            if let Some(&i) = inputs.get(&groups) {
                probes[i].differences.push((side, frames));
            } else {
                if matches!(goal, Goal::Suite(limits) if probes.len() == limits.max_cases) {
                    return Err(Coverage::PlanLimit);
                }
                let actions = groups.iter().map(|g| g.to_vec()).collect();
                inputs.insert(groups, probes.len());
                probes.push(Probe {
                    actions,
                    differences: vec![(side, frames)],
                });
            }
            Ok(())
        };

    // Both roots share a BFS. Each outgoing group costs one request,
    // including silent ones. Only the first-witness search can finish
    // at a terminal in this layer when the next layer won't fit.
    let mut start = 0;
    let mut depth = 1;
    while start < nodes.len() {
        let end = nodes.len();
        let mut limited = false;
        for index in start..end {
            let node = &nodes[index];
            let side = node.side;
            let source = node.source;
            let graph = &graphs[1 - side];
            let mut moves = graph.moves(Some((&node.opposite, &node.frame)));
            for &group in &shared {
                let (to, frame) = if let Some(step) = edges[side].get(&(source, group)) {
                    (step.state.as_slice(), project(step))
                } else if refusals {
                    let actions: Vec<_> = group.iter().filter(|a| selected(a)).cloned().collect();
                    if actions.is_empty() {
                        continue;
                    }
                    (
                        source,
                        Frame {
                            actions,
                            state: nodes[index].frame.state.clone(),
                            refused: true,
                        },
                    )
                } else {
                    continue;
                };
                let opposite = if frame.actions.is_empty() {
                    Rc::clone(&nodes[index].opposite)
                } else {
                    // Groups partition actions, so each nonempty projection
                    // is requested at most once at this node.
                    let Some(states) = moves.remove(&frame) else {
                        if let Err(limit) = record(&nodes, index, group, frame, depth) {
                            return limit;
                        }
                        if matches!(goal, Goal::First { .. }) {
                            return Coverage::Complete(probes);
                        }
                        continue;
                    };
                    Rc::new(graph.close(states))
                };
                let pair = (to, Rc::clone(&opposite));
                if limited || seen[side].contains(&pair) {
                    continue;
                }
                if seen[side].len() == max_nodes {
                    if matches!(goal, Goal::Suite(_)) {
                        return Coverage::Limit;
                    }
                    limited = true;
                    continue;
                }
                seen[side].insert(pair);
                nodes.push(Node {
                    side,
                    source: to,
                    opposite,
                    frame,
                    parent: Some((index, group)),
                });
            }
        }
        if limited {
            return Coverage::Limit;
        }
        start = end;
        depth += 1;
    }
    Coverage::Complete(probes)
}

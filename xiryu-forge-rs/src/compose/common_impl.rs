use super::common_spec::Common;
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

fn witness(nodes: &[Node], mut index: usize, group: &[String], terminal: Frame) -> Common {
    let side = if nodes[index].side == 0 {
        OnlyIn::Old
    } else {
        OnlyIn::Model
    };
    let mut groups = vec![group.to_vec()];
    let mut frames = vec![terminal];
    while let Some((parent, group)) = nodes[index].parent {
        groups.push(group.to_vec());
        let frame = &nodes[index].frame;
        if !frame.actions.is_empty() {
            frames.push(frame.clone());
        }
        index = parent;
    }
    frames.push(nodes[index].frame.clone());
    frames.reverse();
    groups.reverse();
    Common::Found(side, frames, groups)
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
        return Common::Found(OnlyIn::Old, vec![resets[0].clone()], vec![]);
    }
    if max_nodes == 0 {
        return Common::Limit;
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

    // Both roots share a BFS. Even if the next layer won't fit, finish
    // looking for unmatched terminals from every node in the current one.
    let mut start = 0;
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
                        return witness(&nodes, index, group, frame);
                    };
                    Rc::new(graph.close(states))
                };
                let pair = (to, Rc::clone(&opposite));
                if limited || seen[side].contains(&pair) {
                    continue;
                }
                if seen[side].len() == max_nodes {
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
            return Common::Limit;
        }
        start = end;
    }
    Common::NoDifference
}

pub(crate) fn common_suite(
    _old: &Report,
    _model: &Report,
    _owners: &BTreeSet<String>,
    _old_groups: &[Vec<String>],
    _model_groups: &[Vec<String>],
    _refusals: bool,
    _limits: super::common_spec::SuiteLimits,
) -> super::common_spec::Coverage {
    todo!("ASSUMPTION_NEEDED: [Q2] cover first distinguishing transitions")
}

use super::lift_spec::Lift;
use super::observation_spec::Frame;
use super::{BTreeMap, BTreeSet, Report, Step};
use std::collections::VecDeque;

pub(crate) fn lift_witness(
    report: &Report,
    owners: &BTreeSet<String>,
    frames: &[Frame],
    common: &BTreeSet<Vec<String>>,
    max_nodes: usize,
) -> Lift {
    let selected = |name: &str| {
        name.split_once('.')
            .is_some_and(|(owner, _)| owners.contains(owner))
    };
    let matches_state = |step: &Step, frame: &Frame| {
        step.observations
            .iter()
            .filter(|(name, _)| selected(name))
            .eq(frame.state.iter())
    };
    let (Some(reset), Some(initial)) = (
        report.prefixes.first().and_then(|p| p.first()),
        frames.first(),
    ) else {
        return Lift::NoPath;
    };
    if initial.refused || !initial.actions.is_empty() || !matches_state(reset, initial) {
        return Lift::NoPath;
    }
    if max_nodes == 0 {
        return Lift::Limit;
    }
    if frames.len() == 1 {
        return Lift::Path(vec![]);
    }

    // Each graph prefix contributes its last edge. Its earlier steps may
    // include groups that the other product does not declare.
    let mut edges = BTreeMap::new();
    for prefix in &report.prefixes {
        if let [.., from, to] = prefix.as_slice() {
            edges.insert((&from.state, &to.actions), to);
        }
    }

    let mut parents = BTreeMap::from([((&reset.state, 1), None)]);
    let mut queue = VecDeque::from([(reset, 1)]);
    while let Some((step, consumed)) = queue.pop_front() {
        let frame = &frames[consumed];
        for group in common {
            let edge = edges.get(&(&step.state, group)).copied();
            let next = edge.unwrap_or(step);
            let mut actions = group.iter().filter(|name| selected(name)).peekable();
            let visible = actions.peek().is_some();
            if visible {
                if frame.refused != edge.is_none()
                    || !actions.eq(&frame.actions)
                    || !matches_state(next, frame)
                {
                    continue;
                }
            } else if edge.is_none() {
                continue;
            }

            let progress = consumed + usize::from(visible);
            let mut node = (&next.state, progress);
            if parents.contains_key(&node) {
                continue;
            }
            if parents.len() == max_nodes {
                return Lift::Limit;
            }
            parents.insert(node, Some(((&step.state, consumed), group)));
            if progress == frames.len() {
                let mut path = vec![];
                while let Some((prev, attempt)) = parents[&node] {
                    path.push(attempt.clone());
                    node = prev;
                }
                path.reverse();
                return Lift::Path(path);
            }
            queue.push_back((next, progress));
        }
    }
    Lift::NoPath
}

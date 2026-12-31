use super::observation_spec::*;
use super::*;
use std::borrow::Cow;
use std::collections::VecDeque;
use std::rc::Rc;

// Borrow the full private tuple from the report, even for identical public views.
type State<'a> = &'a [usize];
pub(super) type States<'a> = BTreeSet<State<'a>>;
type Pair<'a> = Rc<(States<'a>, States<'a>)>;

#[derive(Default)]
pub(super) struct Graph<'a> {
    starts: Vec<(Frame, State<'a>)>,
    visible: BTreeMap<State<'a>, Vec<(Frame, State<'a>)>>,
    silent: BTreeMap<State<'a>, Vec<State<'a>>>,
    enabled: BTreeMap<Vec<String>, States<'a>>,
}

impl<'a> Graph<'a> {
    pub(super) fn project(
        report: &'a Report,
        owners: &BTreeSet<String>,
        groups: &[Vec<String>],
    ) -> Self {
        let selected = |name: &str| {
            name.split_once('.')
                .is_some_and(|(owner, _)| owners.contains(owner))
        };
        let project_actions = |group: &[String]| {
            group
                .iter()
                .filter(|s| selected(s))
                .cloned()
                .collect::<Vec<_>>()
        };
        let mut graph = Self::default();
        // Groups partition qualified actions, so each nonempty projection
        // identifies one whole group, including its hidden partners.
        for group in groups {
            let actions = project_actions(group);
            if !actions.is_empty() {
                graph.enabled.entry(actions).or_default();
            }
        }
        for path in &report.prefixes {
            // graph_report records each start and each edge as a prefix endpoint.
            let Some((step, prefix)) = path.split_last() else {
                continue;
            };
            let actions = project_actions(&step.actions);
            let edges = match prefix.last() {
                None => &mut graph.starts,
                Some(from) if actions.is_empty() => {
                    graph
                        .silent
                        .entry(&from.state)
                        .or_default()
                        .push(&step.state);
                    continue;
                }
                Some(from) => {
                    if let Some(enabled) = graph.enabled.get_mut(&actions) {
                        enabled.insert(&from.state);
                    }
                    graph.visible.entry(&from.state).or_default()
                }
            };
            let state = step
                .observations
                .iter()
                .filter(|(k, _)| selected(k))
                .map(|(k, v)| (k.clone(), *v))
                .collect();
            edges.push((
                Frame {
                    actions,
                    state,
                    refused: false,
                },
                &step.state,
            ));
        }
        graph
    }

    pub(super) fn close(&self, mut states: States<'a>) -> States<'a> {
        let mut todo: Vec<_> = states.iter().copied().collect();
        while let Some(state) = todo.pop() {
            if let Some(edges) = self.silent.get(state) {
                for &to in edges {
                    if states.insert(to) {
                        todo.push(to);
                    }
                }
            }
        }
        states
    }

    pub(super) fn moves(
        &self,
        from: Option<(&States<'a>, &Frame)>,
    ) -> BTreeMap<Cow<'_, Frame>, States<'a>> {
        let mut moves = BTreeMap::new();
        let edges = from
            .map(|(states, _)| states)
            .into_iter()
            .flatten()
            .filter_map(|s| self.visible.get(s));
        let starts = from.is_none().then_some(&self.starts);
        for (frame, to) in edges.chain(starts).flatten() {
            moves
                .entry(Cow::Borrowed(frame))
                .or_insert_with(States::new)
                .insert(*to);
        }
        if let Some((states, previous)) = from {
            // Silent steps preserve the previous frame's public state.
            // Refusal retains only disabled sources, before the next closure.
            for (actions, enabled) in &self.enabled {
                let refused: States = states.difference(enabled).copied().collect();
                if !refused.is_empty() {
                    moves.insert(
                        Cow::Owned(Frame {
                            actions: actions.clone(),
                            state: previous.state.clone(),
                            refused: true,
                        }),
                        refused,
                    );
                }
            }
        }
        moves
    }
}

pub(crate) fn compare_observed(
    old: &Report,
    model: &Report,
    owners: &BTreeSet<String>,
    max_pairs: usize,
) -> Observation {
    // With no groups to test for refusal, only applied edges are observed.
    compare_attempts(old, model, owners, max_pairs, &[], &[])
}

pub(crate) fn compare_attempts(
    old: &Report,
    model: &Report,
    owners: &BTreeSet<String>,
    max_pairs: usize,
    old_groups: &[Vec<String>],
    model_groups: &[Vec<String>],
) -> Observation {
    if [old, model]
        .iter()
        .any(|r| !matches!(r.status, Status::Complete | Status::Blocked(_)))
    {
        return Observation::ProductLimit;
    }
    let old = Graph::project(old, owners, old_groups);
    let model = Graph::project(model, owners, model_groups);

    // None emits initial frames only. Each real pair shares storage with seen
    // and records a single predecessor for shortest witness reconstruction.
    let mut seen = BTreeSet::new();
    let mut parents: Vec<(Option<usize>, Cow<'_, Frame>)> = Vec::new();
    let mut queue: VecDeque<Option<(usize, Pair)>> = VecDeque::from([None]);
    while let Some(node) = queue.pop_front() {
        let (parent, left, right) = match node {
            None => (None, old.moves(None), model.moves(None)),
            Some((i, pair)) => {
                let previous = parents[i].1.as_ref();
                (
                    Some(i),
                    old.moves(Some((&pair.0, previous))),
                    model.moves(Some((&pair.1, previous))),
                )
            }
        };

        // A missing frame already distinguishes the histories. No pair with
        // an empty component needs to be admitted, even at the budget limit.
        for (a, b, side) in [(&left, &right, OnlyIn::Old), (&right, &left, OnlyIn::Model)] {
            if let Some(last) = a.keys().find(|frame| !b.contains_key(*frame)) {
                let mut witness = vec![last.as_ref().clone()];
                let mut cursor = parent;
                while let Some(i) = cursor {
                    let (prev, frame) = &parents[i];
                    witness.push(frame.as_ref().clone());
                    cursor = *prev;
                }
                witness.reverse();
                return Observation::Different(side, witness);
            }
        }

        // Both maps now have the same sorted keys.
        for ((frame, l), r) in left.into_iter().zip(right.into_values()) {
            let pair = Rc::new((old.close(l), model.close(r)));
            if seen.contains(&pair) {
                continue;
            }
            if seen.len() == max_pairs {
                return Observation::PairLimit;
            }
            seen.insert(Rc::clone(&pair));
            queue.push_back(Some((parents.len(), pair)));
            parents.push((parent, frame));
        }
    }
    Observation::Equivalent
}

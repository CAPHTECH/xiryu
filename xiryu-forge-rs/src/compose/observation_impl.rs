use super::observation_spec::*;
use super::*;
use std::collections::VecDeque;
use std::rc::Rc;

// Borrow the full private tuple from the report, even for identical public views.
type State<'a> = &'a [usize];
type States<'a> = BTreeSet<State<'a>>;
type Pair<'a> = Rc<(States<'a>, States<'a>)>;

#[derive(Default)]
struct Graph<'a> {
    starts: Vec<(Frame, State<'a>)>,
    visible: BTreeMap<State<'a>, Vec<(Frame, State<'a>)>>,
    silent: BTreeMap<State<'a>, Vec<State<'a>>>,
}

impl<'a> Graph<'a> {
    fn project(report: &'a Report, owners: &BTreeSet<String>) -> Self {
        let selected = |name: &str| {
            name.split_once('.')
                .is_some_and(|(owner, _)| owners.contains(owner))
        };
        let mut graph = Self::default();
        for path in &report.prefixes {
            // graph_report records each start and each edge as a prefix endpoint.
            let Some((step, prefix)) = path.split_last() else {
                continue;
            };
            let actions: Vec<_> = step
                .actions
                .iter()
                .filter(|s| selected(s))
                .cloned()
                .collect();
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
                Some(from) => graph.visible.entry(&from.state).or_default(),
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

    fn close(&self, mut states: States<'a>) -> States<'a> {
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

    fn moves(&self, from: Option<&States<'a>>) -> BTreeMap<&Frame, States<'a>> {
        let mut moves = BTreeMap::new();
        let edges = from
            .into_iter()
            .flatten()
            .filter_map(|s| self.visible.get(s));
        let starts = from.is_none().then_some(&self.starts);
        for (frame, to) in edges.chain(starts).flatten() {
            moves.entry(frame).or_insert_with(States::new).insert(*to);
        }
        moves
    }
}

pub(crate) fn compare_attempts(
    _old: &Report,
    _model: &Report,
    _owners: &BTreeSet<String>,
    _max_pairs: usize,
    _old_groups: &[Vec<String>],
    _model_groups: &[Vec<String>],
) -> Observation {
    todo!("ASSUMPTION_NEEDED: #510 Q5-Q6")
}

pub(crate) fn compare_observed(
    old: &Report,
    model: &Report,
    owners: &BTreeSet<String>,
    max_pairs: usize,
) -> Observation {
    if [old, model]
        .iter()
        .any(|r| !matches!(r.status, Status::Complete | Status::Blocked(_)))
    {
        return Observation::ProductLimit;
    }
    let old = Graph::project(old, owners);
    let model = Graph::project(model, owners);

    // None emits initial frames only. Each real pair shares storage with seen
    // and records a single predecessor for shortest witness reconstruction.
    let mut seen = BTreeSet::new();
    let mut parents: Vec<(Option<usize>, &Frame)> = Vec::new();
    let mut queue: VecDeque<Option<(usize, Pair)>> = VecDeque::from([None]);
    while let Some(node) = queue.pop_front() {
        let left = old.moves(node.as_ref().map(|(_, pair)| &pair.0));
        let right = model.moves(node.as_ref().map(|(_, pair)| &pair.1));
        let parent = node.map(|(i, _)| i);

        // A missing frame already distinguishes the histories. No pair with
        // an empty component needs to be admitted, even at the budget limit.
        for (a, b, side) in [(&left, &right, OnlyIn::Old), (&right, &left, OnlyIn::Model)] {
            if let Some(&last) = a.keys().find(|frame| !b.contains_key(*frame)) {
                let mut witness = vec![last.clone()];
                let mut cursor = parent;
                while let Some(i) = cursor {
                    let (prev, frame) = parents[i];
                    witness.push(frame.clone());
                    cursor = prev;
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

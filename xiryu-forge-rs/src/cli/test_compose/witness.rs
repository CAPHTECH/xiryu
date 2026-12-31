//! Shared request sequences, checked and bound against each protocol.
use super::{composition, prepare, Product, Sequence};
use crate::cli::options::Line;
use crate::compose::common_spec::{Common, Coverage, Probe, SuiteLimits};
use crate::compose::lift_spec::Lift;
use crate::compose::observation_spec::{Frame, Observation, OnlyIn};
use crate::compose::suggestion_spec::Suggestion;
use crate::compose::{common_suite, lift_witness, shortest_common, Limits, Status};
use crate::conformance::{int, obj, strings, text, ConfErr, MAX_DEPTH, MAX_EPISODES};
use crate::json::Json;
use std::collections::BTreeSet;
use std::path::Path;

const SCHEMA: &str = "xiryu-compose-plan/v1";
pub(super) const SUITE: &str = "xiryu-compose-suite/v1";

fn stop(schema: &str, code: u8, result: &str, reason: &str) -> Result<(u8, String), ConfErr> {
    let doc = obj(vec![
        ("schema", text(schema)),
        ("result", text(result)),
        ("reason", text(reason)),
    ]);
    Ok((code, doc.to_json_string() + "\n"))
}

fn select(
    (observed, extra): (Observation, Option<Suggestion>),
    owners: &mut BTreeSet<String>,
    shared: bool,
) -> Result<(OnlyIn, Vec<Frame>), &'static str> {
    Ok(match (observed, extra) {
        (Observation::Different(side, frames), _) => (side, frames),
        (_, Some(Suggestion::Found(added, side, frames))) => {
            owners.extend(added);
            (side, frames)
        }
        (_, Some(Suggestion::CandidateLimit)) => return Err("CandidateLimit"),
        (Observation::PairLimit, _) | (_, Some(Suggestion::PairLimit)) => {
            return Err(if shared { "CommonLimit" } else { "PairLimit" })
        }
        (Observation::ProductLimit, _) | (_, Some(Suggestion::ProductLimit)) => {
            return Err("ProductLimit")
        }
        (Observation::Equivalent, _) => {
            return Err(if shared {
                "NoCommonDifference"
            } else {
                "NoDifference"
            })
        }
    })
}

pub(in crate::cli) fn generate(
    old: &str,
    model: &str,
    line: &Line,
) -> Result<(u8, String), ConfErr> {
    let mut owners: BTreeSet<_> = line
        .all("--observe")
        .into_iter()
        .map(str::to_owned)
        .collect();
    if owners.is_empty() {
        return ConfErr::fail("--against requires --observe OWNER");
    }
    let folder = Path::new(line.need("--out")?);
    let limit = |name: &str, default| {
        line.get(name).map_or(Ok(default), |s| {
            s.parse()
                .map_err(|_| ConfErr::msg(format!("{name}: expected nonnegative integer")))
        })
    };
    let limits = Limits {
        depth: limit("--depth", composition::DEFAULT_LIMITS.depth)?,
        tuples: limit("--max-tuples", composition::DEFAULT_LIMITS.tuples)?,
    };
    let refusals = line.get("--refusals").is_some();
    let suggest = line.get("--suggest-observations").is_some();
    let cover = line.get("--cover-differences").is_some();
    let schema = if cover { SUITE } else { SCHEMA };
    let hold = |why| stop(schema, 3, "INCOMPLETE", why);
    let (old, model) =
        composition::plan_models(old, model, &owners, limits).map_err(ConfErr::msg)?;
    if !old.complete() || !model.complete() {
        return hold("ProductLimit");
    }
    for (name, side) in [("old", &old), ("model", &model)] {
        if matches!(side.report.status, Status::Blocked(_)) {
            return stop(schema, 1, "BLOCKED", name);
        }
        if !side.report.safe() {
            return stop(schema, 1, "VIOLATION", name);
        }
    }
    // Keep the graph, comparison and protocol on the same in-memory inputs.
    let left = old.graph().map_err(|e| ConfErr::msg(format!("old: {e}")))?;
    let right = model
        .graph()
        .map_err(|e| ConfErr::msg(format!("model: {e}")))?;
    let on_side = |name: &'static str| {
        move |err| match err {
            ConfErr::Msg(msg) => ConfErr::msg(format!("{name}: {msg}")),
            ConfErr::Limit(kind, msg) => ConfErr::Limit(kind, format!("{name}: {msg}")),
            ConfErr::Unsupported(msg) => ConfErr::Unsupported(format!("{name}: {msg}")),
            other => other,
        }
    };
    let before = Product::read(&left).map_err(on_side("old"))?;
    let after = Product::read(&right).map_err(on_side("model"))?;
    let write = |sequences: &[Sequence<'_>]| -> Result<(), ConfErr> {
        let first = prepare(&before, &left, Some(sequences)).map_err(on_side("old"))?;
        let second = prepare(&after, &right, Some(sequences)).map_err(on_side("model"))?;
        std::fs::create_dir(folder)
            .map_err(|e| ConfErr::msg(format!("cannot create {}: {e}", folder.display())))?;
        first.write(&folder.join("old"))?;
        second.write(&folder.join("model"))
    };
    let shortest = line.get("--shortest-common").is_some();
    let mut requests = None;
    let (observed, extra) = if shortest || cover {
        let groups = |p: &Product| p.actions.iter().map(|(_, g)| g.clone()).collect::<Vec<_>>();
        let (a, b) = (groups(&before), groups(&after));
        // The suggestion search stops at the first success or cutoff. Keep
        // the concrete requests for that view alongside its visible frames.
        let mut choose = |view: &BTreeSet<String>| {
            composition::with_suggestions(&old, &model, view, limits, suggest, |selected| {
                match shortest_common(
                    &old.report,
                    &model.report,
                    selected,
                    &a,
                    &b,
                    refusals,
                    limits.tuples,
                ) {
                    Common::Found(side, frames, path) => {
                        requests = Some(path);
                        Observation::Different(side, frames)
                    }
                    Common::NoDifference => Observation::Equivalent,
                    Common::Limit => Observation::PairLimit,
                }
            })
        };
        if cover {
            // Suggestions choose one view by the M20 rule. Only that view
            // needs an exhaustive traversal, even when many were tried.
            if suggest {
                if let Err(reason) = select(choose(&owners), &mut owners, true) {
                    return hold(reason);
                }
            }
            let caps = SuiteLimits {
                max_nodes: limits.tuples,
                max_cases: MAX_EPISODES,
                max_depth: MAX_DEPTH,
            };
            let probes =
                match common_suite(&old.report, &model.report, &owners, &a, &b, refusals, caps) {
                    Coverage::Complete(probes) if probes.is_empty() => {
                        return hold("NoCommonDifference")
                    }
                    Coverage::Complete(probes) => probes,
                    Coverage::Limit => return hold("CommonLimit"),
                    Coverage::PlanLimit => return ConfErr::fail("product exceeds plan limits"),
                };
            let sequences: Vec<_> = probes
                .iter()
                .enumerate()
                .map(|(i, probe)| Sequence {
                    id: case_id(i),
                    groups: &probe.actions,
                })
                .collect();
            write(&sequences)?;
            let record = suite_json(probes, owners, &old, &model, refusals).to_json_string() + "\n";
            let path = folder.join("suite.json");
            std::fs::write(&path, &record)
                .map_err(|e| ConfErr::msg(format!("cannot write {}: {e}", path.display())))?;
            return Ok((0, record));
        }
        choose(&owners)
    } else {
        composition::observe_pair(&old, &model, &owners, limits, refusals, suggest)
            .map_err(ConfErr::msg)?
    };
    let (side, frames) = match select((observed, extra), &mut owners, shortest) {
        Ok(found) => found,
        Err(reason) => return hold(reason),
    };
    let path = if let Some(path) = requests {
        path
    } else {
        let source = match side {
            OnlyIn::Old => &old.report,
            OnlyIn::Model => &model.report,
        };
        let common = before
            .actions
            .iter()
            .filter(|(_, group)| after.actions.iter().any(|(_, other)| group == other))
            .map(|(_, group)| group.clone())
            .collect();
        match lift_witness(source, &owners, &frames, &common, limits.tuples) {
            Lift::NoPath => return hold("NoCommonPath"),
            Lift::Limit => return hold("LiftLimit"),
            Lift::Path(path) => path,
        }
    };
    write(&[Sequence {
        id: "product/witness".into(),
        groups: &path,
    }])?;
    let (only_in, witness) =
        composition::witness_json(side, &frames, &old.columns, &model.columns, refusals);
    let result = obj(vec![
        ("schema", text(SCHEMA)),
        ("result", text("GENERATED")),
        ("owners", strings(owners)),
        ("only_in", only_in),
        ("witness", witness),
        (
            "actions",
            Json::Array(path.into_iter().map(strings).collect()),
        ),
    ]);
    Ok((0, result.to_json_string() + "\n"))
}

pub(super) fn case_id(i: usize) -> String {
    format!("product/difference/{}", i + 1)
}

fn suite_json(
    probes: Vec<Probe>,
    owners: BTreeSet<String>,
    old: &composition::Side,
    model: &composition::Side,
    refusals: bool,
) -> Json {
    let total = probes.iter().map(|p| p.differences.len()).sum();
    let cases = probes
        .into_iter()
        .enumerate()
        .map(|(i, probe)| {
            let differences = probe
                .differences
                .into_iter()
                .map(|(side, frames)| {
                    let (only_in, witness) = composition::witness_json(
                        side,
                        &frames,
                        &old.columns,
                        &model.columns,
                        refusals,
                    );
                    obj(vec![("only_in", only_in), ("witness", witness)])
                })
                .collect();
            obj(vec![
                ("id", text(case_id(i))),
                (
                    "actions",
                    Json::Array(probe.actions.into_iter().map(strings).collect()),
                ),
                ("differences", Json::Array(differences)),
            ])
        })
        .collect();
    obj(vec![
        ("schema", text(SUITE)),
        ("result", text("GENERATED")),
        ("owners", strings(owners)),
        ("difference_count", int(total)),
        ("cases", Json::Array(cases)),
    ])
}

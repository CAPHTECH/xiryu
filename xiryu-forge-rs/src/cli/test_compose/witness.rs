//! One shared request sequence, checked and bound against each protocol.
use super::{composition, prepare, Product};
use crate::cli::options::Line;
use crate::compose::common_spec::Common;
use crate::compose::lift_spec::Lift;
use crate::compose::observation_spec::{Observation, OnlyIn};
use crate::compose::suggestion_spec::Suggestion;
use crate::compose::{lift_witness, shortest_common, Limits, Status};
use crate::conformance::{obj, strings, text, ConfErr};
use crate::json::Json;
use std::collections::BTreeSet;
use std::path::Path;

const SCHEMA: &str = "xiryu-compose-plan/v1";

fn stop(code: u8, result: &str, reason: &str) -> Result<(u8, String), ConfErr> {
    let doc = obj(vec![
        ("schema", text(SCHEMA)),
        ("result", text(result)),
        ("reason", text(reason)),
    ]);
    Ok((code, doc.to_json_string() + "\n"))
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
    let hold = |why| stop(3, "INCOMPLETE", why);
    let (old, model) =
        composition::plan_models(old, model, &owners, limits).map_err(ConfErr::msg)?;
    if !old.complete() || !model.complete() {
        return hold("ProductLimit");
    }
    for (name, side) in [("old", &old), ("model", &model)] {
        if matches!(side.report.status, Status::Blocked(_)) {
            return stop(1, "BLOCKED", name);
        }
        if !side.report.safe() {
            return stop(1, "VIOLATION", name);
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
    let shortest = line.get("--shortest-common").is_some();
    let mut requests = None;
    let (observed, extra) = if shortest {
        let groups = |p: &Product| p.actions.iter().map(|(_, g)| g.clone()).collect::<Vec<_>>();
        let (a, b) = (groups(&before), groups(&after));
        // The suggestion search stops at the first success or cutoff. Keep
        // the concrete requests for that view alongside its visible frames.
        composition::with_suggestions(&old, &model, &owners, limits, suggest, |selected| {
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
    } else {
        composition::observe_pair(&old, &model, &owners, limits, refusals, suggest)
            .map_err(ConfErr::msg)?
    };
    let (side, frames) = match (observed, extra) {
        (Observation::Different(side, frames), _) => (side, frames),
        (_, Some(Suggestion::Found(added, side, frames))) => {
            owners.extend(added);
            (side, frames)
        }
        (_, Some(Suggestion::CandidateLimit)) => return hold("CandidateLimit"),
        (Observation::PairLimit, _) | (_, Some(Suggestion::PairLimit)) => {
            return hold(if shortest { "CommonLimit" } else { "PairLimit" })
        }
        (Observation::ProductLimit, _) | (_, Some(Suggestion::ProductLimit)) => {
            return hold("ProductLimit")
        }
        (Observation::Equivalent, _) => {
            return hold(if shortest {
                "NoCommonDifference"
            } else {
                "NoDifference"
            })
        }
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
    let first = prepare(&before, &left, Some(&path)).map_err(on_side("old"))?;
    let second = prepare(&after, &right, Some(&path)).map_err(on_side("model"))?;
    std::fs::create_dir(folder)
        .map_err(|e| ConfErr::msg(format!("cannot create {}: {e}", folder.display())))?;
    first.write(&folder.join("old"))?;
    second.write(&folder.join("model"))?;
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

//! Join saved evidence only. The generator supplies the case order, mappings and
//! witnesses. Neither the report's command nor the original products are needed.
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use super::summary_impl::{combine, consistent};
use super::witness::{case_id, SUITE};
use crate::cli::{read_utf8_file, test_plan::read_json};
use crate::conformance::evidence::{at, canonical, index, list, string};
use crate::conformance::{int, obj, strict_json, text, ConfErr, MAX_DEPTH, MAX_EPISODES, SCHEMA};
use crate::json::{parse_json, Json};
use crate::sha256::sha256_hex;

fn code(status: &str) -> Result<u8, ConfErr> {
    match status {
        "CONFORMS" => Ok(0),
        "CONFORMANCE_VIOLATED" => Ok(1),
        "INCOMPLETE" | "COVERAGE_INSUFFICIENT" => Ok(3),
        "INVALID_TRACE" => Ok(5),
        _ => ConfErr::fail("unknown replay status"),
    }
}

fn selected(name: &str, owners: &BTreeSet<&str>) -> bool {
    name.split_once('.').is_some_and(|(k, _)| owners.contains(k))
}

// A visible history omits silent requests. Its reset and visible steps still
// refer to the corresponding rows in the full protocol replay.
fn check_witness(
    diff: &Json,
    owners: &BTreeSet<&str>,
    mapping: &Json,
    groups: &[Json],
    rows: &[Json],
) -> Result<(), ConfErr> {
    let frames = list(diff, &["witness"])?;
    let Some(first) = frames.first() else {
        return ConfErr::fail("empty witness");
    };
    let refusals = first.get("outcome").is_some();
    let Json::Object(fields) = at(mapping, &["fields"])? else {
        return ConfErr::fail("invalid field mapping");
    };
    let mut visible = 0;
    for step in 0..=groups.len() {
        let mut actions = vec![];
        if step != 0 {
            for a in list(&groups[step - 1], &[])? {
                if selected(string(a, &[])?, owners) {
                    actions.push(a.clone());
                }
            }
            if actions.is_empty() {
                continue;
            }
        }
        let frame = frames
            .get(visible)
            .ok_or_else(|| ConfErr::msg("missing visible step"))?;
        visible += 1;
        if list(frame, &["actions"])? != actions {
            return ConfErr::fail("witness actions do not match the selected owners");
        }
        let state = at(frame, &["state"])?;
        let Json::Object(values) = state else {
            return ConfErr::fail("invalid witness state");
        };
        let mut count = 0;
        for (field, name) in fields.iter().filter(|(k, _)| selected(k, owners)) {
            count += 1;
            let value = at(state, &[field])?;
            if let Some(row) = rows.get(step) {
                if at(row, &["state", string(name, &[])?])? != value {
                    return ConfErr::fail("observed state does not match the witness");
                }
            }
        }
        if count != values.len() {
            return ConfErr::fail("witness state does not match the selected fields");
        }
        let expected = match (refusals, step, frame.get("outcome")) {
            (false, _, None) => "applied",
            (true, 0, Some(Json::Str(v))) if v == "initial" => "initial",
            (true, 1.., Some(Json::Str(v))) if v == "applied" => "applied",
            (true, 1.., Some(Json::Str(v))) if v == "refused" => "rejected",
            _ => return ConfErr::fail("invalid witness outcome"),
        };
        if let Some(row) = rows.get(step).filter(|_| step > 0) {
            if string(row, &["outcome"])? != expected {
                return ConfErr::fail("observed outcome does not match the witness");
            }
        }
    }
    if visible != frames.len() {
        return ConfErr::fail("unexpected witness steps");
    }
    Ok(())
}

struct Replay<'a> {
    status: &'a str,
    cases: Vec<Json>,
}

// On an all-PASS run every request has an observation. Reconstruct coverage
// from those rows, including actions absent from the plan but in the product.
fn check_coverage(report: &Json, mapping: &Json, results: &[Json], status: &str) -> Result<(), ConfErr> {
    let Json::Object(actions) = at(mapping, &["actions"])? else {
        return ConfErr::fail("invalid action mapping");
    };
    let mut counts: BTreeMap<_, _> = actions.iter().map(|(name, _)| (name.as_str(), [0usize; 2])).collect();
    for case in results {
        for row in list(case, &["observations"])?.iter().skip(1) {
            let name = string(row, &["action"])?;
            let pair = counts
                .get_mut(name)
                .ok_or_else(|| ConfErr::msg("unmapped observation"))?;
            pair[usize::from(string(row, &["outcome"])? == "applied")] += 1;
        }
    }
    let mut missing = BTreeSet::new();
    let mut total = 0;
    for (name, [no, yes]) in counts {
        let stats = at(report, &["coverage", "actions", name])?;
        if index(stats, &["applied"])? != yes
            || index(stats, &["rejected"])? != no
            || index(stats, &["attempted"])? != yes + no
        {
            return ConfErr::fail(format!("inconsistent replay coverage for {name}"));
        }
        total += yes;
        if yes == 0 {
            missing.insert(name);
        }
    }
    let never = list(report, &["coverage", "actions_never_applied"])?;
    let required = at(report, &["settings", "require_action_coverage"])?
        .as_bool()
        .ok_or_else(|| ConfErr::msg("invalid coverage setting"))?;
    if never.len() != missing.len()
        || never.iter().any(|a| !missing.remove(a.as_str().unwrap_or("")))
        || (required && !never.is_empty()) != (status == "COVERAGE_INSUFFICIENT")
        || index(report, &["stats", "applied"])? != total
        || index(report, &["stats", "rejected"])? != index(report, &["stats", "steps"])?.saturating_sub(total)
    {
        return ConfErr::fail("inconsistent replay coverage");
    }
    Ok(())
}

fn replay<'a>(
    dir: &Path,
    side: &str,
    report: &'a Json,
    cases: &[Json],
    owners: &BTreeSet<&str>,
) -> Result<Replay<'a>, ConfErr> {
    let folder = dir.join(side);
    let raw = read_utf8_file(&folder.join("plan.json"))?;
    strict_json(&raw, "plan.json")?;
    let plan = parse_json(&raw).map_err(ConfErr::msg)?;
    let mapping = read_json(&folder.join("mapping.json").to_string_lossy())?;
    let status = string(report, &["status"])?;
    if string(report, &["schema"])? != "xiryu-conformance/v1"
        || string(report, &["spec_domain"])? != "protocol"
        || index(report, &["exit_code"])? != usize::from(code(status)?)
        || string(&plan, &["schema"])? != SCHEMA
        || string(&plan, &["domain"])? != "protocol"
        || string(report, &["plan", "sha256"])? != sha256_hex(raw.as_bytes())
        || canonical(at(report, &["plan", "document"])?) != canonical(&plan)
    {
        return ConfErr::fail(format!("{side}: expected a replay of this exact protocol plan"));
    }
    let probes = list(&plan, &["cases"])?;
    let results = list(report, &["plan", "results"])?;
    let settings = at(report, &["settings"])?;
    let continued = match settings.get("continue_on_violation") {
        None => false,
        Some(Json::Bool(b)) => *b,
        _ => return ConfErr::fail("invalid continuation setting"),
    };
    if cases.len() != probes.len()
        || cases.len() != results.len()
        || index(settings, &["episodes"])? != cases.len()
        || at(settings, &["seed"])? != &Json::Null
        || at(settings, &["check_init"])? != &Json::Bool(true)
    {
        return ConfErr::fail(format!("{side}: expected all cases of a fixed plan"));
    }
    let mut summaries = vec![];
    let mut statuses = vec![];
    let mut episodes = 0;
    let mut requests = 0;
    let mut finding = None;
    for (i, ((case, probe), result)) in cases.iter().zip(probes).zip(results).enumerate() {
        let id = case_id(i);
        let invalid = || ConfErr::msg(format!("{side}: inconsistent evidence for {id}"));
        let groups = list(case, &["actions"])?;
        let steps = list(probe, &["steps"])?;
        let rows = list(result, &["observations"])?;
        let state = string(result, &["status"])?;
        if string(case, &["id"])? != id
            || string(probe, &["id"])? != id
            || string(result, &["id"])? != id
            || string(probe, &["purpose"])? != "strict_probe"
            || string(result, &["purpose"])? != "strict_probe"
            || groups.len() != steps.len()
            || steps.len() > MAX_DEPTH
            || index(result, &["planned"])? != steps.len()
            || rows.len() > steps.len() + 1
        {
            return Err(invalid());
        }
        for (group, step) in groups.iter().zip(steps) {
            let action = string(step, &["action"])?;
            if list(group, &[])?.is_empty() || at(&mapping, &["actions", action])? != group {
                return Err(invalid());
            }
        }
        for (n, row) in rows.iter().enumerate() {
            if index(row, &["candidates"])? != 1 || !matches!(at(row, &["state"])?, Json::Object(_)) {
                return Err(invalid());
            }
            if n == 0 {
                if string(row, &["op"])? != "reset" {
                    return Err(invalid());
                }
            } else {
                let applied = match string(row, &["outcome"])? {
                    "applied" => true,
                    "rejected" => false,
                    _ => return Err(invalid()),
                };
                if string(row, &["op"])? != "step"
                    || row.get("action") != steps[n - 1].get("action")
                    || at(row, &["certainly_enabled"])? != &Json::Bool(applied)
                {
                    return Err(invalid());
                }
            }
        }
        let reason = result.get("reason").map(|v| string(v, &[])).transpose()?;
        let mut fields = vec![("status", text(state))];
        let direct = matches!(state, "CONFORMANCE_VIOLATED" | "INVALID_TRACE");
        if !(direct && continued) && (result.get("failure_step").is_some() || result.get("failure_action").is_some()) {
            return Err(invalid());
        }
        if state != "NOT_RUN" {
            episodes += 1;
        }
        let mut driven = rows.len().saturating_sub(1);
        match (state, reason) {
            ("PASS", None) if rows.len() == steps.len() + 1 => {}
            ("NOT_RUN", None) if rows.is_empty() => {}
            (_, Some(why)) if !why.is_empty() && (direct || state == "INCOMPLETE") => {
                fields.push(("reason", text(why)));
                if direct {
                    // The failing answer has no accepted observation row. Generated
                    // products have no safety properties that can fail after a row.
                    driven = rows.len();
                    if driven > steps.len() || continued && index(result, &["failure_step"])? != driven {
                        return Err(invalid());
                    }
                    fields.push(("failure_step", int(driven)));
                    let action = driven.checked_sub(1).and_then(|n| steps[n].get("action"));
                    if continued && result.get("failure_action") != action {
                        return Err(invalid());
                    }
                    if let Some(a) = action {
                        fields.push(("failure_action", a.clone()));
                    }
                }
                if finding.is_none()
                    || state == "INVALID_TRACE"
                    || why == "IMPLEMENTATION_ERROR"
                    || finding.is_some_and(|(_, _, _, s)| s == "INCOMPLETE")
                {
                    finding = Some((i, driven, why, state));
                }
            }
            _ => return Err(invalid()),
        }
        requests += driven;
        for diff in list(case, &["differences"])? {
            if string(diff, &["only_in"])? == side {
                check_witness(diff, owners, &mapping, groups, rows)?;
            }
        }
        summaries.push(obj(fields));
        statuses.push((state, reason));
    }
    let violation = at(report, &["violation"])?;
    let matches = match finding {
        None => violation == &Json::Null,
        Some((i, step, why, _)) => {
            index(violation, &["episode"])? == i
                && index(violation, &["step"])? == step
                && string(violation, &["reason_code"])? == why
        }
    };
    if !consistent(status, continued, &statuses)
        || !matches
        || index(report, &["stats", "episodes"])? != episodes
        || index(report, &["stats", "steps"])? != requests
    {
        return ConfErr::fail(format!("{side}: inconsistent run verdict or totals"));
    }
    if finding.is_none() {
        check_coverage(report, &mapping, results, status)?;
    }
    Ok(Replay {
        status,
        cases: summaries,
    })
}

pub(in crate::cli) fn summarize(files: &[String]) -> Result<(u8, String), ConfErr> {
    let dir = Path::new(&files[0]);
    let suite = read_json(&dir.join("suite.json").to_string_lossy())?;
    let cases = list(&suite, &["cases"])?;
    let owners = list(&suite, &["owners"])?;
    let view = owners
        .iter()
        .map(|v| string(v, &[]))
        .collect::<Result<BTreeSet<_>, _>>()?;
    if string(&suite, &["schema"])? != SUITE
        || string(&suite, &["result"])? != "GENERATED"
        || !(1..=MAX_EPISODES).contains(&cases.len())
        || view.is_empty()
        || view.len() != owners.len()
    {
        return ConfErr::fail("expected a generated composition suite");
    }
    let old_report = read_json(&files[1])?;
    let model_report = read_json(&files[2])?;
    let old = replay(dir, "old", &old_report, cases, &view)?;
    let model = replay(dir, "model", &model_report, cases, &view)?;
    let result = combine(old.status, model.status);
    let mut counts = [0; 6];
    let mut differences = vec![];
    for ((case, left), right) in cases.iter().zip(old.cases).zip(model.cases) {
        let status = combine(string(&left, &["status"])?, string(&right, &["status"])?);
        let mut seen = BTreeSet::new();
        for diff in list(case, &["differences"])? {
            let side = string(diff, &["only_in"])?;
            if !matches!(side, "old" | "model") || !seen.insert(side) {
                return ConfErr::fail("invalid or repeated difference side");
            }
            counts[usize::from(code(status)?)] += 1;
            differences.push(obj(vec![
                ("case_id", at(case, &["id"])?.clone()),
                ("only_in", text(side)),
                ("witness", at(diff, &["witness"])?.clone()),
                ("result", text(status)),
                ("old", left.clone()),
                ("model", right.clone()),
            ]));
        }
        if seen.is_empty() {
            return ConfErr::fail("empty difference case");
        }
    }
    if index(&suite, &["difference_count"])? != differences.len() {
        return ConfErr::fail("inconsistent difference count");
    }
    let report = obj(vec![
        ("schema", text("xiryu-compose-summary/v1")),
        ("result", text(result)),
        ("owners", Json::Array(owners.to_vec())),
        ("old", text(old.status)),
        ("model", text(model.status)),
        ("case_count", int(cases.len())),
        ("difference_count", int(differences.len())),
        (
            "counts",
            obj(vec![
                ("CONFORMS", int(counts[0])),
                ("CONFORMANCE_VIOLATED", int(counts[1])),
                ("INCOMPLETE", int(counts[3])),
                ("INVALID_TRACE", int(counts[5])),
            ]),
        ),
        ("differences", Json::Array(differences)),
    ]);
    Ok((code(result)?, report.to_json_string() + "\n"))
}

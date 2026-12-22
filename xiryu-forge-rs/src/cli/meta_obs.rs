//! `meta --obs`: which surviving mutations an observer can tell from the original. The audit owns the order and the
//! exact resolved bodies.
use xiryu_decl_ir::DeclarativeSchema;

use super::distinguish_cmd::{read, side};
use super::fired_spec::Source;
use super::tools::CliErr;
use crate::conformance::{ConfErr, Limits, Pairing, Side};
use crate::json::Json;

const STATUSES: [&str; 5] = ["DISTINGUISHED", "OBSERVATIONALLY_EQUIVALENT", "INCOMPLETE", "UNSUPPORTED", "ERROR"];

fn text(s: impl Into<String>) -> Json {
    Json::Str(s.into())
}

/// The status of a mutation that could not be compared.
fn failure(e: &ConfErr) -> (&'static str, Vec<(&'static str, Json)>) {
    let (status, stop, detail) = match e {
        ConfErr::Limit(by, m) => ("INCOMPLETE", Some(*by), m.clone()),
        ConfErr::Unsupported(m) => ("UNSUPPORTED", None, m.clone()),
        ConfErr::Msg(m) | ConfErr::Annotation(m) | ConfErr::Cli(CliErr::Spec(m) | CliErr::Msg(m)) => ("ERROR", None, m.clone()),
    };
    (status, stop.map(|by| ("stopped_by", text(by))).into_iter().chain([("detail", text(detail))]).collect())
}

/// Compare one mutation with the original. The checks it may spend do not depend on the ones before it.
fn compare(sides: &mut [Side; 2], limits: Limits) -> Result<(&'static str, Vec<(&'static str, Json)>), ConfErr> {
    sides[0].renew();
    let pairing = Pairing::new(&sides[0], &sides[1])?;
    let driven: Vec<usize> = (0..pairing.inputs.len()).filter(|&i| pairing.inputs[i].role != "env").collect();
    let search = pairing.search(sides, &driven, limits)?;
    let closed = search.stopped_by == "closure";
    let mut row = vec![
        ("explored_product_states", Json::Int(search.explored as i64)),
        ("stopped_by", text(search.stopped_by)),
        ("reached_closure", Json::Bool(closed)),
    ];
    let status = match &search.witness {
        Some(w) => {
            row.push(("input_sequence", Json::Array(pairing.names(&w.inputs()).into_iter().map(text).collect())));
            row.push(("divergence_kind", text(w.kind)));
            "DISTINGUISHED"
        }
        None if closed => "OBSERVATIONALLY_EQUIVALENT",
        None => "INCOMPLETE",
    };
    Ok((status, row))
}

/// `load`: the model of a labelled spec text.
fn rows<'a>(original: &str, load: impl Fn(&str, &str) -> Result<Side, ConfErr>, limits: Limits, survivors: impl Iterator<Item = (String, &'a str)>)
    -> Vec<(&'static str, Json)> {
    let mut left = load("original", original).map(Some);
    let mut out = vec![];
    for (id, body) in survivors {
        // One failure must not hide the results of later survivors.
        let result = match &mut left {
            Err(e) => failure(e),
            Ok(kept) => load(&id, body).and_then(|right| {
                let Some(l) = kept.take() else { return ConfErr::fail("internal error: the original model is gone") };
                let mut sides = [l, right];
                let result = compare(&mut sides, limits);
                let [l, _] = sides;
                *kept = Some(l);
                result
            }).unwrap_or_else(|e| failure(&e)),
        };
        let fields = [("id", text(id)), ("status", text(result.0))].into_iter().chain(result.1);
        out.push((result.0, Json::Object(fields.map(|(k, v)| (k.to_owned(), v)).collect())));
    }
    out
}

pub(crate) fn classify<'a>(options: &Json, original: &str, schema: Option<&DeclarativeSchema>, cases: impl Iterator<Item = (&'a str, &'a str)>)
    -> Json {
    let get = |key: &str| options.get(key).and_then(Json::as_i64).and_then(|n| usize::try_from(n).ok()).unwrap_or(0);
    let limits = Limits { depth: get("depth"), states: get("max_states") };
    let path = options.get("path").and_then(Json::as_str).unwrap_or("");
    // The IDs of `distinguish --list-mutants`, with gaps where a mutation was caught.
    let mut survivors = cases.enumerate().filter(|(_, (status, _))| *status == "SURVIVED")
        .map(|(i, (_, body))| (format!("M{}", i + 1), body)).peekable();
    let rows = if survivors.peek().is_none() {
        vec![]
    } else {
        let obs = read(path, "OBS");
        let load = |label: &str, body: &str| match &obs {
            Ok(obs) => Ok(side(label, Source { text: body, base: None, name: Some(label) }, schema, (obs, path))?.0),
            Err(e) => Err(e.clone()),
        };
        rows(original, load, limits, survivors)
    };
    let count = |status: &str| Json::Int(rows.iter().filter(|r| r.0 == status).count() as i64);
    Json::Object(vec![
        ("options".into(), options.clone()),
        ("total".into(), Json::Int(rows.len() as i64)),
        ("counts".into(), Json::Object(STATUSES.into_iter().map(|s| (s.to_owned(), count(s))).collect())),
        ("mutants".into(), Json::Array(rows.into_iter().map(|r| r.1).collect())),
    ])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_check_limit_stops_one_comparison_only() {
        let original = "mode bmc\nsteps 2\nvar flag\ninit not flag\naction b: not flag or flag => next.flag\n\
                        action z: false => next.flag\naction c: flag => not next.flag\ninvariant true\n";
        let obs = "schema = \"xiryu-obs/v1\"\n[map]\nflag = \"$.flag\"\n";
        // The first pair has two states, but checking b twice and c once exceeds the cap. The second must check b
        // with a fresh budget before it can tell the models apart by z.
        let bodies = [original.replace("not flag or flag", "true"), original.replace("z: false", "z: true")];
        let load = |label: &str, body: &str| {
            Ok(side(label, Source { text: body, base: None, name: Some(label) }, None, (obs, "o.toml"))?.0.cap(2))
        };
        let survivors = bodies.iter().zip(["M1", "M2"]).map(|(b, id)| (id.to_owned(), b.as_str()));
        let got = rows(original, load, Limits { depth: 8, states: 50 }, survivors);
        assert_eq!(got[0].0, "INCOMPLETE", "{:?}", got[0].1);
        assert_eq!(got[0].1.get("stopped_by").and_then(Json::as_str), Some("state_check_limit"));
        assert_eq!(got[1].0, "DISTINGUISHED", "{:?}", got[1].1);
        assert_eq!(got[1].1.get("input_sequence"), Some(&Json::Array(vec![text("z")])));
    }
}

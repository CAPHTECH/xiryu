//! The projection against `tests/golden/obs_projection.golden.json`: inputs, results and messages that the Python
//! reader (`trace_refine.load_obs` / `_project`) gave for the configurations of its own tests.
use super::expr::Scalar;
use super::names::{Names, Target};
use super::obs::{Ghosts, Miss, Obs};
use super::ConfErr;
use crate::json::{parse_json, Json};
use crate::trace_json::loads;

const GOLDEN: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../tests/golden/obs_projection.golden.json");

fn scalar(s: &Scalar) -> Json {
    match s {
        Scalar::Bool(b) => Json::Bool(*b),
        Scalar::Int(i) => Json::Int(*i),
        Scalar::Name(n) => Json::Str(n.clone()),
    }
}

fn sorted(mut fields: Vec<(String, Json)>) -> String {
    fields.sort_by(|a, b| a.0.cmp(&b.0));
    Json::Object(fields).to_json_string()
}

fn message(e: ConfErr) -> String {
    match e {
        ConfErr::Msg(m) | ConfErr::Limit(_, m) => comparable(m),
        other => format!("{other:?}"),
    }
}

/// Without the parenthesised words of the TOML and JSON string readers, which differ from Python's libraries.
fn comparable(m: String) -> String {
    let by_library = m.contains("invalid TOML") || m.contains("invalid string literal");
    match m.find(" (").filter(|_| by_library) {
        Some(i) => m[..i].to_owned(),
        None => m,
    }
}

#[test]
fn projections_match_the_python_reader() {
    let text = std::fs::read_to_string(GOLDEN).expect("golden file");
    let doc = parse_json(&text).expect("golden JSON");
    let field = |v: &Json, k: &str| v.get(k).and_then(Json::as_str).map(str::to_owned);
    let mut wrong = vec![];
    let (mut loads_checked, mut steps_checked) = (0, 0);
    for (n, case) in doc.as_array().expect("a list").iter().enumerate() {
        let spec = crate::xry_parser::parse_xry_spec(&field(case, "spec").expect("spec")).expect("a valid spec");
        let names = Names::xry(&spec);
        let source = field(case, "source").expect("source");
        loads_checked += 1;
        let obs = match (Obs::load(&field(case, "obs").expect("obs"), &source, &names), field(case, "error").map(comparable)) {
            (Ok(o), None) => o,
            (Err(e), Some(want)) => {
                let got = message(e);
                if got != want {
                    wrong.push(format!("{n}: load\n  want {want}\n  got  {got}"));
                }
                continue;
            }
            (got, want) => {
                wrong.push(format!("{n}: load\n  want {want:?}\n  got  {:?}", got.err().map(message)));
                continue;
            }
        };
        for (i, step) in case.get("steps").and_then(Json::as_array).expect("steps").iter().enumerate() {
            steps_checked += 1;
            let raw = loads(&field(step, "raw").expect("raw")).expect("raw JSON");
            let prev = field(step, "prev").map(|p| loads(&p).expect("previous JSON"));
            let old: Ghosts = match step.get("old") {
                Some(Json::Object(ps)) => ps.iter().map(|(k, v)| (k.clone(), match v {
                    Json::Bool(b) => Scalar::Bool(*b),
                    Json::Int(i) => Scalar::Int(*i),
                    other => Scalar::Name(other.as_str().expect("a name").to_owned()),
                })).collect(),
                _ => vec![],
            };
            let at = field(step, "at").expect("where");
            let got = match obs.project(&raw, prev.as_ref().map(|p| (p, &old)), &names, &at) {
                Ok(image) => {
                    let seen = (0..spec.decls.len()).filter(|v| !obs.hidden.contains(v)).map(|v| {
                        let value = match &names.targets[v] {
                            Target::Bool => Json::Bool(image.state[v] == 1),
                            Target::Int(lo, _) => Json::Int(lo + i64::from(image.state[v])),
                            Target::Enum { shown, .. } => Json::Str(shown[image.state[v] as usize].clone()),
                        };
                        (spec.decls[v].name.clone(), value)
                    });
                    let ghosts = image.ghosts.iter().map(|(k, v)| (k.clone(), scalar(v))).collect();
                    format!("{} {} {:?}", sorted(seen.collect()), sorted(ghosts), image.rank)
                }
                Err(Miss::Step(reason, detail)) => format!("{reason}: {detail}"),
                Err(Miss::Error(m)) => format!("error: {m}"),
            };
            let object = |k: &str| match step.get(k) {
                Some(Json::Object(ps)) => sorted(ps.clone()),
                _ => String::new(),
            };
            let want = if let Some(e) = field(step, "error") {
                format!("error: {e}")
            } else if let Some(s) = step.get("step").and_then(Json::as_array) {
                format!("{}: {}", s[0].as_str().unwrap_or(""), s[1].as_str().unwrap_or(""))
            } else {
                format!("{} {} {:?}", object("image"), object("ghosts"), step.get("rank").and_then(Json::as_i64))
            };
            if got != want {
                wrong.push(format!("{n}.{i}\n  want {want}\n  got  {got}"));
            }
        }
    }
    assert!(loads_checked > 100 && steps_checked > 200, "{loads_checked} configurations, {steps_checked} projections");
    assert!(wrong.is_empty(), "{} differences\n{}", wrong.len(), wrong.join("\n"));
}

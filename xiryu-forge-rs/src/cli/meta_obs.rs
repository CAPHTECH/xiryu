//! Optional post-processing only. The audit owns the order and the exact resolved bodies.
use super::tools::{configure_python_tools, find_python_exe, find_repo_root};
use crate::json::{parse_json, Json};
use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};

const STATUSES: [&str; 5] = [
    "DISTINGUISHED",
    "OBSERVATIONALLY_EQUIVALENT",
    "INCOMPLETE",
    "UNSUPPORTED",
    "ERROR",
];

/// Check the evidence required for a positive result before counting it.
/// A difference at reset is the only witness with an empty input sequence.
fn status_index(row: &Json, id: &str, options: &Json) -> Option<usize> {
    if row.get("id")?.as_str()? != id {
        return None;
    }
    let status = row.get("status")?.as_str()?;
    match status {
        "OBSERVATIONALLY_EQUIVALENT" => {
            if !row.get("reached_closure")?.as_bool()?
                || row.get("stopped_by")?.as_str()? != "closure"
                || row.get("input_sequence").is_some()
            {
                return None;
            }
        }
        "DISTINGUISHED" => {
            let inputs = row.get("input_sequence")?.as_array()?;
            let initial = row.get("divergence_kind")?.as_str()? == "initial_observation";
            if row.get("reached_closure")?.as_bool()?
                || row.get("stopped_by")?.as_str()? != "found"
                || initial != inputs.is_empty()
                || inputs.len() as i64 > options.get("depth")?.as_i64()?
                || inputs.iter().any(|a| a.as_str().is_none_or(str::is_empty))
            {
                return None;
            }
        }
        _ => {}
    }
    STATUSES.iter().position(|s| *s == status)
}

pub(crate) fn classify<'a>(
    options: &Json,
    original: String,
    schema_path: Option<&Path>,
    cases: impl Iterator<Item = (&'a str, &'a str)>,
) -> Json {
    // Match meta-generate IDs before filtering, including gaps left by caught mutants.
    let survivors: Vec<_> = cases
        .enumerate()
        .filter(|(_, (status, _))| *status == "SURVIVED")
        .map(|(i, (_, body))| (format!("M{}", i + 1), body))
        .collect();
    let mut counts = [0; STATUSES.len()];
    let results = if survivors.is_empty() {
        Ok(Vec::new())
    } else {
        run(options, original, schema_path, &survivors)
    };
    let rows = survivors
        .into_iter()
        .enumerate()
        .map(|(i, (id, _))| {
            let row = results.as_ref().ok().and_then(|rows| rows.get(i));
            if let Some((row, index)) = row.and_then(|r| Some((r, status_index(r, &id, options)?)))
            {
                counts[index] += 1;
                row.clone()
            } else {
                counts[4] += 1;
                let message = results
                    .as_ref()
                    .err()
                    .map(String::as_str)
                    .unwrap_or("invalid observation response");
                Json::Object(vec![
                    ("id".into(), Json::Str(id)),
                    ("status".into(), Json::Str("ERROR".into())),
                    ("detail".into(), Json::Str(message.into())),
                ])
            }
        })
        .collect::<Vec<_>>();
    Json::Object(vec![
        ("options".into(), options.clone()),
        ("total".into(), Json::Int(rows.len() as i64)),
        (
            "counts".into(),
            Json::Object(
                STATUSES
                    .into_iter()
                    .zip(counts)
                    .map(|(s, n)| (s.into(), Json::Int(n)))
                    .collect(),
            ),
        ),
        ("mutants".into(), Json::Array(rows)),
    ])
}

fn run(
    options: &Json,
    original: String,
    schema_path: Option<&Path>,
    survivors: &[(String, &str)],
) -> Result<Vec<Json>, String> {
    let root = find_repo_root().ok_or("observation requires a xiryu checkout")?;
    let py = find_python_exe().ok_or("observation requires Python 3.11+")?;
    let header = Json::Object(vec![
        ("options".into(), options.clone()),
        ("original".into(), Json::Str(original)),
        // Native disk schemas are absolute. Embedded templates retain their domain name.
        (
            "schema_path".into(),
            schema_path
                .filter(|p| p.is_absolute())
                .map(|p| Json::Str(p.to_string_lossy().into_owned()))
                .unwrap_or(Json::Null),
        ),
    ]);
    let mut cmd = Command::new(py);
    configure_python_tools(&mut cmd, &root);
    let mut child = cmd
        .arg(root.join("xiryu-forge/distinguish.py"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|e| e.to_string())?;
    // One header followed by one [id, body] per line. Keep only one encoded
    // mutant in memory and close stdin before waiting for the aggregate reply.
    let sent = (|| -> std::io::Result<()> {
        let mut stdin = child.stdin.take().unwrap();
        writeln!(stdin, "{}", header.to_json_string())?;
        let mut line = String::new();
        for (id, body) in survivors {
            line.clear();
            line.push('[');
            crate::json::write_json_str(id, &mut line);
            line.push(',');
            crate::json::write_json_str(body, &mut line);
            line.push_str("]\n");
            stdin.write_all(line.as_bytes())?;
        }
        Ok(())
    })();
    let output = child.wait_with_output().map_err(|e| e.to_string())?;
    sent.map_err(|e| e.to_string())?;
    if !output.status.success() {
        return Err(format!("distinguish helper failed: {}", output.status));
    }
    match parse_json(std::str::from_utf8(&output.stdout).map_err(|e| e.to_string())?)? {
        Json::Array(rows) => Ok(rows),
        _ => Err("invalid observation output".into()),
    }
}

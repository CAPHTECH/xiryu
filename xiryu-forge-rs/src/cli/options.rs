//! Command lines, output and exit codes of the commands that drive an implementation.
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use super::tools::{self, split_llm_cmd};
use super::{help_scan, parse_int_text, trace_cmd};
use crate::conformance::ConfErr;
use crate::json::Json;
use crate::py_text::py_repr;
use xiryu_decl_ir::toml::parse_toml;
use xiryu_decl_ir::templates::BUILTIN_TEMPLATES;

/// The options of a command, by whether they take a value.
pub(super) struct Kinds {
    pub flags: &'static [&'static str],
    pub valued: &'static [&'static str],
}

impl Kinds {
    /// The word is an option, or looks like one: not a negative number or a text with spaces.
    fn optionlike(&self, v: &str) -> bool {
        let name = v.split_once('=').map_or(v, |(n, _)| n);
        v.len() > 1 && v.starts_with('-')
            && (self.flags.contains(&name) || self.valued.contains(&name) || !v.contains(' ') && !help_scan::is_negative_number(v))
    }
}

/// File names, and the options in the order given. A flag has an empty value.
pub(super) fn split(argv: &[String], kinds: &Kinds) -> Result<(Vec<String>, Vec<(&'static str, String)>), ConfErr> {
    let (mut files, mut options) = (vec![], vec![]);
    let mut it = argv.iter();
    while let Some(arg) = it.next() {
        if arg == "--" {
            files.extend(it.cloned());
            break;
        }
        if !kinds.optionlike(arg) {
            files.push(arg.clone());
            continue;
        }
        let (name, inline) = arg.split_once('=').map_or((arg.as_str(), None), |(n, v)| (n, Some(v.to_owned())));
        let known = |names: &'static [&'static str]| names.iter().copied().find(|n| *n == name);
        if let Some(name) = known(kinds.flags) {
            if let Some(v) = inline {
                return ConfErr::fail(format!("argument {name}: ignored explicit argument {}", py_repr(&v)));
            }
            options.push((name, String::new()));
        } else if let Some(name) = known(kinds.valued) {
            let Some(value) = inline.or_else(|| it.next().filter(|v| !kinds.optionlike(v)).cloned()) else {
                return ConfErr::fail(format!("argument {name}: expected one argument"));
            };
            options.push((name, value));
        } else {
            return ConfErr::fail(format!("unrecognized arguments: {arg}"));
        }
    }
    Ok((files, options))
}

/// A command line with its options.
pub(super) struct Line {
    pub files: Vec<String>,
    options: Vec<(&'static str, String)>,
    /// Options with two values, such as `--variant NAME COMMAND`.
    pairs: Vec<(&'static str, String, String)>,
}

impl Line {
    /// `wanted`: the names of the files that must be there.
    pub fn parse(argv: &[String], kinds: &Kinds, paired: &[&'static str], wanted: &[&str]) -> Result<Line, ConfErr> {
        let (mut rest, mut pairs) = (vec![], vec![]);
        let mut it = argv.iter();
        while let Some(arg) = it.next() {
            if let Some(name) = paired.iter().find(|p| *p == arg) {
                match (it.next(), it.next()) {
                    (Some(a), Some(b)) if !kinds.optionlike(a) && !kinds.optionlike(b) => pairs.push((*name, a.clone(), b.clone())),
                    _ => return ConfErr::fail(format!("argument {name}: expected 2 arguments")),
                }
                continue;
            }
            rest.push(arg.clone());
            if arg == "--" {
                rest.extend(it.by_ref().cloned());
            }
        }
        let (files, options) = split(&rest, kinds)?;
        if files.len() < wanted.len() {
            return ConfErr::fail(format!("the following arguments are required: {}", wanted[files.len()..].join(", ")));
        }
        Ok(Line { files, options, pairs })
    }
    pub fn all(&self, name: &str) -> Vec<&str> {
        self.options.iter().filter(|o| o.0 == name).map(|o| o.1.as_str()).collect()
    }
    pub fn pairs(&self, name: &str) -> Vec<(&str, &str)> {
        self.pairs.iter().filter(|p| p.0 == name).map(|p| (p.1.as_str(), p.2.as_str())).collect()
    }
    pub fn get(&self, name: &str) -> Option<&str> {
        self.all(name).pop()
    }
    pub fn need(&self, name: &str) -> Result<&str, ConfErr> {
        self.get(name).ok_or_else(|| ConfErr::msg(format!("the following arguments are required: {name}")))
    }
    pub fn number<N: Number>(&self, name: &str) -> Result<Option<N>, ConfErr> {
        self.get(name).map(|v| number(name, v)).transpose()
    }
}

/// A number as Python reads it.
pub(super) trait Number: Sized {
    const KIND: &'static str;
    fn read(text: &str) -> Option<Self>;
}
impl Number for i64 {
    const KIND: &'static str = "int";
    fn read(text: &str) -> Option<Self> {
        parse_int_text(text)
    }
}
impl Number for f64 {
    const KIND: &'static str = "float";
    fn read(text: &str) -> Option<Self> {
        help_scan::py_float(text)
    }
}

pub(super) fn number<N: Number>(name: &str, text: &str) -> Result<N, ConfErr> {
    N::read(text).ok_or_else(|| ConfErr::msg(format!("argument {name}: invalid {} value: {}", N::KIND, py_repr(text))))
}

/// A command line, split into arguments without a shell.
pub(super) fn command(raw: &str, flag: &str) -> Result<Vec<String>, ConfErr> {
    split_llm_cmd(raw).map_err(|e| ConfErr::msg(format!("{flag} cannot be split into a command line ({e}): {}", py_repr(raw))))
}

/// The file of a `--domain`. A built-in one has none, whatever is in the working directory.
pub(super) fn domain_file(domain: &str) -> String {
    Some(tools::resolve_schema_source_arg(domain)).filter(|d| tools::looks_like_schema_path(d)).unwrap_or_default()
}

/// Refuse an output that is a specification, a file that one names, or another input, before anything is written.
pub(super) fn keep_inputs(outputs: &[(&str, Option<&str>)], inputs: &[&str]) -> Result<(), String> {
    if !outputs.iter().any(|(_, p)| p.is_some_and(|p| Path::new(p).is_file())) {
        return Ok(());
    }
    let mut files: Vec<PathBuf> = inputs.iter().map(PathBuf::from).collect();
    let mut queue: Vec<(PathBuf, usize)> = files.iter().map(|p| (p.clone(), 0)).collect();
    let mut seen_d0: HashSet<(PathBuf, PathBuf)> = HashSet::new();
    let mut seen_nested: HashSet<PathBuf> = HashSet::new();
    let mut next = 0;
    while let Some((mut file, depth)) = queue.get(next).cloned() {
        if file.is_dir() {
            file.push("domain.toml");
            files.push(file.clone());
        }
        next += 1;
        if let Ok(canon) = file.canonicalize() {
            if !canon.is_file() {
                continue;
            }
            // Match `resolve_includes` (raw parent at depth 0, canonical parent when nested) AND
            // `schema.rs` (canonical parent for TOML `extends`); dedup depth 0 by `(raw_parent, canon)`
            // so distinct symlinks to the same file both protect their own sibling includes.
            let children = if depth == 0 {
                let raw_parent = std::path::absolute(&file)
                    .ok()
                    .and_then(|a| a.parent().map(Path::to_path_buf))
                    .unwrap_or_else(|| file.parent().unwrap_or(Path::new("")).to_path_buf());
                if !seen_d0.insert((raw_parent, canon.clone())) {
                    continue;
                }
                let mut c = named_files(&file);
                if canon != file {
                    c.extend(named_files(&canon));
                }
                c
            } else {
                if !seen_nested.insert(canon.clone()) {
                    continue;
                }
                named_files(&canon)
            };
            for child in children {
                files.push(child.clone());
                queue.push((child, depth + 1));
            }
        }
    }
    let names: Vec<_> = files.iter().map(|p| p.to_string_lossy()).collect();
    keep_files(outputs, &names.iter().map(|n| &**n).collect::<Vec<_>>())
}

/// The files in `include PATH` lines and in the `extends` of a domain. Read as text, so that a mistake elsewhere hides none.
pub(super) fn named_files(file: &Path) -> Vec<PathBuf> {
    let Ok(bytes) = std::fs::read(file) else { return vec![] };
    let folder = file.parent().unwrap_or(Path::new(""));
    let text = String::from_utf8_lossy(&bytes);
    let text = text.trim_start_matches('\u{feff}');
    if let Ok(doc) = parse_toml(text) {
        let parent = doc.get("domain").and_then(|d| d.get("extends")).and_then(|e| e.as_str());
        return parent.filter(|p| !BUILTIN_TEMPLATES.iter().any(|(name, _)| name == p)).map(|p| folder.join(p)).into_iter().collect();
    }
    let named = |line: &str| {
        let rest = line.trim().strip_prefix("include").filter(|r| r.starts_with(char::is_whitespace))?;
        // A comment starts at a `#` after a space.
        let comment = rest.char_indices().find(|&(i, c)| c == '#' && rest[..i].ends_with(char::is_whitespace));
        Some(rest[..comment.map_or(rest.len(), |(i, _)| i)].trim().to_owned())
    };
    text.split(['\n', '\r']).filter_map(named).filter(|n| !n.is_empty()).map(|n| folder.join(n)).collect()
}

/// Refuse an output that is one of these files, under any name.
pub(super) fn keep_files(outputs: &[(&str, Option<&str>)], inputs: &[&str]) -> Result<(), String> {
    for (flag, path) in outputs {
        // `-` is a file name for the other options.
        if let Some(path) = path.filter(|p| *p != "-" || !matches!(*flag, "--json-out" | "--export-contracts")) {
            if inputs.iter().any(|i| same_file(Path::new(path), Path::new(i))) {
                return Err(format!("{flag} would overwrite the input {}", crate::meta_common::printable(path)));
            }
        }
    }
    Ok(())
}

/// Both names lead to one existing file.
fn same_file(a: &Path, b: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let id = |p: &Path| std::fs::metadata(p).ok().map(|m| (m.dev(), m.ino()));
        id(a).is_some_and(|x| Some(x) == id(b))
    }
    #[cfg(not(unix))]
    a.canonicalize().is_ok_and(|x| b.canonicalize().is_ok_and(|y| x == y))
}

/// Write the report file, unless the user stopped the run; what to print, on one line for `--json`.
pub(super) fn emit(json: &Json, text: String, json_out: Option<&str>, compact: bool) -> Result<String, ConfErr> {
    crate::ending::exit_if_interrupted();
    let pretty = || super::judgment::to_pretty_json(json);
    if let Some(path) = json_out.filter(|p| *p != "-") {
        trace_cmd::write_json_out(path, &pretty())?;
    }
    Ok(if compact {
        json.to_json_string() + "\n"
    } else if json_out == Some("-") {
        pretty()
    } else {
        text
    })
}

/// Print the output and exit with its code, or report why there is no verdict.
pub(super) fn finish(result: Result<(u8, String), ConfErr>) -> ExitCode {
    crate::ending::exit_if_interrupted();
    match result {
        Ok((code, text)) => trace_cmd::write_stdout(&text).map_or_else(|e| e, |()| ExitCode::from(code)),
        Err(ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m)) => trace_cmd::fail("ERROR", &m),
        Err(ConfErr::Annotation(m)) => trace_cmd::fail("ANNOTATION ERROR", &m),
        Err(ConfErr::Cli(e)) => e.print_and_exit(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_output_never_replaces_a_named_file() {
        let folder = std::env::temp_dir().join(format!("xiryu-keep-{}", std::process::id()));
        std::fs::create_dir_all(folder.join("sub")).unwrap();
        let at = |name: &str| folder.join(name).to_string_lossy().into_owned();
        for (name, text) in [
            ("a.xry", "\u{feff}include b.xry\r\n  include\tsub/c.xry # shared\nbroken\nvar z # include note.xry\nincluded note.xry\n"),
            // A cycle ends.
            ("b.xry", "include a.xry\ninclude missing.xry\ninclude sub\n"),
            ("sub/c.xry", "include ../d#1.xry"),
            ("d#1.xry", "var y\n"),
            ("d.toml", "[domain]\n\"extends\" = \"sub/base.toml\" # shared\n"),
            ("sub/base.toml", "[domain]\nextends='../root.toml'\n"),
            ("root.toml", "[domain]\nextends = \"protocol\"\n"),
            ("protocol", "not a domain"),
            ("note.xry", ""),
        ] {
            std::fs::write(at(name), text).unwrap();
        }
        let refused = |out: &str| keep_inputs(&[("--json-out", Some(&at(out)))], &[&at("a.xry"), &at("d.toml")]).is_err();
        let kept: Vec<_> = ["a.xry", "b.xry", "sub/c.xry", "d#1.xry", "sub/../b.xry", "d.toml", "sub/base.toml", "root.toml", "protocol", "note.xry", "new.xry", "missing.xry"]
            .into_iter()
            .filter(|o| !refused(o))
            .collect();
        std::fs::remove_dir_all(&folder).unwrap();
        assert_eq!(kept, ["protocol", "note.xry", "new.xry", "missing.xry"]);
    }
}

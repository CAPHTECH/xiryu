use super::*;

pub(super) fn valid_glob(s: &str) -> Result<(), String> {
    if s.is_empty() || s.starts_with('/') {
        return Err(format!(
            "glob {} must be a non-empty relative pattern",
            py_repr(s)
        ));
    }
    if s.split('/').any(|p| p.contains("**") && p != "**") {
        return Err(format!(
            "glob {}: `**` must be a whole path segment (`**/x`, `a/**`)",
            py_repr(s)
        ));
    }
    Ok(())
}

// Only the most recent star needs to expand when the next literal fails.
// Use the same matcher for path segments (**) and characters (*).
fn matches<T: PartialEq>(pat: &[T], input: &[T], star: T, eq: impl Fn(&T, &T) -> bool) -> bool {
    let (mut i, mut j, mut last) = (0, 0, None);
    while j < input.len() {
        if pat.get(i) == Some(&star) {
            i += 1;
            last = Some((i, j))
        } else if i < pat.len() && eq(&pat[i], &input[j]) {
            i += 1;
            j += 1
        } else if let Some((from, n)) = last {
            i = from;
            j = n + 1;
            last = Some((from, j))
        } else {
            return false;
        }
    }
    pat[i..].iter().all(|p| *p == star)
}

pub(super) fn wild(p: &str, s: &str) -> bool {
    if !p.contains(['*', '?']) {
        return p == s;
    }
    matches(
        &p.chars().collect::<Vec<_>>(),
        &s.chars().collect::<Vec<_>>(),
        '*',
        |a, b| *a == '?' || a == b,
    )
}

pub(super) fn glob(p: &str, s: &str) -> bool {
    matches(
        &p.split('/').collect::<Vec<_>>(),
        &s.split('/').collect::<Vec<_>>(),
        "**",
        |a, b| wild(a, b),
    )
}

fn posix(p: &Path) -> String {
    let s = p.to_string_lossy();
    if cfg!(windows) {
        s.replace('\\', "/")
    } else {
        s.into_owned()
    }
}

fn clean(p: &Path) -> PathBuf {
    let mut path = PathBuf::new();
    for c in p.components() {
        match c {
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                path.pop();
            }
            _ => path.push(c),
        }
    }
    path
}

pub(super) fn relative(p: &Path, cwd: &Path) -> String {
    let abs = clean(&cwd.join(p));
    match abs.strip_prefix(cwd) {
        Ok(s) if s.as_os_str().is_empty() => ".".into(),
        Ok(s) => posix(s),
        Err(_) => posix(&abs),
    }
}

fn listed(s: &str) -> String {
    let s = s.trim();
    if s.is_empty() {
        return String::new();
    }
    posix(Path::new(&super::super::py_path_str(Path::new(s))))
}

pub(super) fn parent(s: &str) -> String {
    Path::new(s)
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .map(posix)
        .unwrap_or(".".into())
}

#[derive(Default)]
pub(super) struct Selection {
    pub units: Vec<Unit>,
    pub skipped: Vec<(String, String)>,
    pub unreadable: BTreeSet<String>,
    pub excluded: usize,
    pub notes: Vec<String>,
    pub unmodeled_kinds: BTreeMap<String, usize>,
    pub sql_no_releases: bool,
}

struct Walk<'a> {
    cwd: &'a Path,
    include: &'a [String],
    exclude: Vec<String>,
    helm: bool,
    seen: BTreeSet<String>,
    files: Vec<String>,
    result: Selection,
}

impl Walk<'_> {
    fn add(&mut self, label: String) {
        if self.seen.insert(label.clone()) {
            self.files.push(label)
        }
    }
    fn skip(&mut self, label: String) {
        self.result
            .skipped
            .push((label, "symbolic link (not followed)".into()))
    }
    fn unreadable(&mut self, path: &Path, e: std::io::Error) {
        let label = relative(path, self.cwd);
        if !self.exclude.iter().any(|p| glob(p, &label))
            && self.result.unreadable.insert(label.clone())
        {
            self.result
                .skipped
                .push((label, format!("cannot read it ({})", py_strerror(&e))))
        }
    }
    fn walk(&mut self, path: &Path, inside: bool) -> Result<(), String> {
        let entries = match fs::read_dir(path) {
            Ok(d) => d,
            Err(e) => {
                self.unreadable(path, e);
                return Ok(());
            }
        };
        let mut dirs = Vec::new();
        let mut files = Vec::new();
        for entry in entries {
            let p = match entry {
                Ok(e) => e.path(),
                Err(e) => {
                    self.unreadable(path, e);
                    continue;
                }
            };
            if p.to_str().is_none() {
                return Err("guard requires UTF-8 paths".into());
            }
            if p.is_dir() {
                dirs.push(p)
            } else {
                files.push(p)
            }
        }
        dirs.sort();
        files.sort();
        let helm = inside || self.helm && path.join("Chart.yaml").is_file();
        let mut keep = vec![];
        for p in dirs {
            if matches!(
                p.file_name().and_then(|n| n.to_str()),
                Some(".git" | ".hg" | ".svn")
            ) {
                continue;
            }
            if p.is_symlink() {
                if !inside {
                    self.skip(relative(&p, self.cwd))
                }
            } else {
                keep.push(p)
            }
        }
        for p in files {
            let label = relative(&p, self.cwd);
            if !self.include.iter().any(|s| glob(s, &label)) {
                continue;
            }
            if self.exclude.iter().any(|s| glob(s, &label)) {
                if !helm {
                    self.result.excluded += 1
                }
                continue;
            }
            if helm {
                self.result.skipped.push((
                    label,
                    "Helm chart (render it, e.g. `helm template`, and pipe it to --from-stdin)"
                        .into(),
                ));
                continue;
            }
            match p.symlink_metadata() {
                Err(e) => self.unreadable(&p, e),
                Ok(m) if m.is_symlink() => self.skip(label),
                Ok(m) if m.is_file() => self.add(label),
                _ => {}
            }
        }
        for p in keep {
            self.walk(&p, helm)?
        }
        Ok(())
    }
}

/// The files that the targets select.
fn find<'a>(a: &'a Args, include: &'a [String], exclude: &[String], format: &str, cwd: &'a Path) -> Result<Walk<'a>, String> {
    let mut w = Walk {
        cwd,
        include: if a.include.is_empty() { include } else { &a.include },
        exclude: [exclude, &a.exclude].concat(),
        helm: matches!(format, "k8s" | "auto"),
        seen: BTreeSet::new(),
        files: vec![],
        result: Selection::default(),
    };
    if a.targets.is_empty() {
        w.walk(Path::new("."), false)?
    }
    for name in &a.targets {
        let path = Path::new(name);
        if path.is_symlink() {
            w.skip(relative(path, cwd))
        } else if path.is_file() {
            w.add(relative(path, cwd))
        } else if path.is_dir() {
            w.walk(path, false)?
        } else {
            return Err(format!("target not found: {name}"));
        }
    }
    Ok(w)
}

/// Collect files inside `dir` that should be protected from output overwrite.
///
/// When `include` is `None`, every existing file or symlink under `dir` is protected
/// (used when a custom pack file exists on disk but fails to parse). When `include`
/// is `Some(globs)`, files and symlinks matching any glob are protected regardless of
/// `--exclude` or symlink skipping; if `releases` is non-empty, sibling manifests with
/// that file name in any walked directory are also protected.
fn walk_protect(
    dir: &Path,
    cwd: &Path,
    include: Option<&[String]>,
    releases: &str,
    out: &mut BTreeSet<String>,
) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut dirs = Vec::new();
    let mut matched_here = false;
    for entry in entries.flatten() {
        let p = entry.path();
        if p.to_str().is_none() {
            continue;
        }
        let Ok(meta) = p.symlink_metadata() else {
            continue;
        };
        if meta.is_dir() {
            if !matches!(
                p.file_name().and_then(|n| n.to_str()),
                Some(".git" | ".hg" | ".svn")
            ) {
                dirs.push(p);
            }
            continue;
        }
        let label = relative(&p, cwd);
        let is_release = !releases.is_empty()
            && p.file_name().and_then(|n| n.to_str()) == Some(releases);
        let matched = match include {
            None => true,
            Some(globs) => is_release || globs.iter().any(|g| glob(g, &label)),
        };
        if matched {
            matched_here |= !is_release;
            out.insert(label);
        }
    }
    if matched_here && !releases.is_empty() {
        let rel_path = dir.join(releases);
        out.insert(relative(&rel_path, cwd));
    }
    dirs.sort();
    for d in dirs {
        walk_protect(&d, cwd, include, releases, out);
    }
}

/// The files that a run may read from its targets, collected defensively before anything is written.
///
/// Missing sibling targets, invalid CLI globs, `--exclude` patterns, symlinks, and unreadable
/// custom pack files never suppress protection of existing target files.
pub(super) fn reads(a: &Args) -> Vec<String> {
    if a.stdin || a.pack.is_empty() {
        return vec![];
    }
    let Ok(cwd) = std::env::current_dir() else {
        return vec![];
    };
    let (include_owned, releases): (Option<Vec<String>>, String) = match pack::selects(&a.pack) {
        Some((pack_inc, _pack_exc, _format, rel)) => {
            let mut inc = pack_inc;
            for g in &a.include {
                if valid_glob(g).is_ok() && !inc.contains(g) {
                    inc.push(g.clone());
                }
            }
            (Some(inc), rel)
        }
        None if Path::new(&a.pack).is_file() => (None, String::new()),
        None => return vec![],
    };
    let include_ref = include_owned.as_deref();
    let mut files = BTreeSet::new();
    let roots: Vec<PathBuf> = if a.targets.is_empty() {
        vec![PathBuf::from(".")]
    } else {
        a.targets.iter().map(PathBuf::from).collect()
    };
    for path in roots {
        let Ok(meta) = path.symlink_metadata() else {
            continue;
        };
        if meta.is_dir() {
            walk_protect(&path, &cwd, include_ref, &releases, &mut files);
        } else {
            let label = relative(&path, &cwd);
            if !releases.is_empty() {
                files.insert(format!("{}/{releases}", parent(&label)));
            }
            files.insert(label);
        }
    }
    files.into_iter().collect()
}

pub(super) fn discover(a: &Args, p: &Pack, cwd: &Path) -> Result<Selection, String> {
    for s in a.include.iter().chain(&a.exclude) {
        pack::validate("glob", s, 300)?;
        valid_glob(s)?
    }
    if a.stdin {
        let name = if a.name.is_empty() {
            "stdin".to_string()
        } else {
            pack::validate("--stdin-name", &a.name, 300)?;
            listed(&a.name)
        };
        if matches!(name.as_str(), "" | "." | "..")
            || name.starts_with("../")
            || Path::new(&name).is_absolute()
        {
            return Err(format!(
                "--stdin-name {}: give a relative name such as charts/app",
                py_repr(&a.name)
            ));
        }
        let mut text = String::new();
        std::io::stdin()
            .read_to_string(&mut text)
            .map_err(|e| format!("cannot read stdin: {e}"))?;
        return Ok(Selection {
            units: vec![Unit {
                name: name.clone(),
                files: vec![name],
                stdin: Some(text.trim_start_matches('\u{feff}').to_owned()),
                na: vec![],
            }],
            ..Selection::default()
        });
    }
    let helm_fmt = if p.extractor == "sql_migration" {
        "sql"
    } else {
        p.fmt.as_str()
    };
    let w = find(a, &p.include, &p.exclude, helm_fmt, cwd)?;
    let mut d = w.result;
    if p.dir {
        let mut groups: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for f in w.files {
            groups.entry(parent(&f)).or_default().push(f)
        }
        for (name, mut files) in groups {
            files.sort();
            d.units.push(Unit {
                name,
                files,
                stdin: None,
                na: vec![],
            })
        }
    } else {
        for name in w.files {
            d.units.push(Unit {
                name: name.clone(),
                files: vec![name],
                stdin: None,
                na: vec![],
            })
        }
    }
    if !a.changed.is_empty() {
        let lines = fs::read_to_string(&a.changed)
            .map_err(|e| format!("cannot read --changed-files {}: {e}", a.changed))?;
        let mut changed = BTreeSet::new();
        for line in lines.lines().map(str::trim).filter(|l| !l.is_empty()) {
            if line.starts_with('"') {
                return Err(format!("--changed-files: quoted path {} (git quotes unusual names): write the list with `git diff -z --name-only` and convert NUL to newline, or the names cannot be matched",py_repr(line)));
            }
            changed.insert(listed(line));
        }
        let mut conditions = vec![];
        if !a.waivers.is_empty() {
            conditions.push(("waivers file", cwd.join(&a.waivers)))
        }
        let src = if let Some(builtin) = p.source.strip_prefix("builtin:") {
            tools::find_repo_root()
                .unwrap_or_else(|| cwd.into())
                .join("xiryu-forge/guard_packs")
                .join(format!("{builtin}.toml"))
        } else {
            cwd.join(&p.source)
        };
        conditions.push(("pack file", src));
        let resolve = |p: &Path| p.canonicalize().unwrap_or_else(|_| clean(p));
        let mut affected = BTreeSet::new();
        for c in &changed {
            for (label, path) in &conditions {
                if resolve(&cwd.join(c)) == resolve(path) {
                    affected.insert(format!("{c} ({label})"));
                }
            }
        }
        if !affected.is_empty() {
            d.notes.push(format!(
                "Changed: {} changes the check conditions; every selected unit is re-checked",
                affected.into_iter().collect::<Vec<_>>().join(", ")
            ))
        } else {
            let dirs: BTreeSet<_> = changed.iter().map(|c| parent(c)).collect();
            let releases_dirs: BTreeSet<_> = if !p.releases.is_empty() {
                changed
                    .iter()
                    .filter(|c| Path::new(c).file_name().and_then(|n| n.to_str()) == Some(p.releases.as_str()))
                    .map(|c| parent(c))
                    .collect()
            } else {
                BTreeSet::new()
            };
            let touched = |s: &str| {
                let par = parent(s);
                changed.contains(s)
                    || (p.dir && dirs.contains(&par))
                    || releases_dirs.contains(&par)
            };
            d.units.retain(|u| {
                u.files.iter().any(|s| touched(s)) || (p.dir && dirs.contains(&u.name))
            });
            d.skipped.retain(|(s, _)| {
                touched(s)
                    || d.unreadable.contains(s)
                        && changed.iter().any(|c| c.starts_with(&format!("{s}/")))
            });
        }
    }
    Ok(d)
}

#[test]
fn glob_matches_whole_path_segments() {
    assert!(glob("**/app?.yaml", "app1.yaml"));
    assert!(glob("**/app?.yaml", "a/b/app東.yaml"));
    assert!(!glob("*/app?.yaml", "a/b/app1.yaml"));
    assert!(glob("a/**/b/**/c", "a/b/b/d/c"));
    assert!(!glob("a/**/b/**/c", "a/d/c"));
    assert!(valid_glob("a/b**").is_err());
}

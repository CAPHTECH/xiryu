//! Opt-in BMC UNSAT proof bundle export (`--proof-bundle`) and solver-free
//! kernel re-verification (`--recheck-bundle`, Issue #199).
//!
//! Exporting writes the exact `.xry` spec bytes, resolved `include` dependencies,
//! every BMC step obligation (`bmc@0..=bmc@steps`) with its DIMACS CNF and
//! DRAT proof bytes, SHA-256 digests, and an atomically finalized `manifest.json`
//! (`schema: "xiryu-proof-bundle/v1"`).
//!
//! Rechecking verifies an externally pinned `manifest.json` SHA-256, rejects
//! duplicate JSON keys, symlinks, leftover `*.tmp` files, and any unreferenced
//! files or directories, validates completeness and every file digest, and
//! re-runs `xiryu-kernel` directly on every saved `(cnf, drat)` pair without
//! invoking CaDiCaL.
//! It proves ONLY that the saved CNF formulas are UNSAT under `xiryu-kernel`;
//! it does NOT establish spec-to-CNF translation soundness, initial-state
//! non-vacuity (`sanity` SAT check), or producer authenticity.

use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::io::Read as _;
use std::path::{Path, PathBuf};

use xiryu_decl_ir::expr::ResolvedDep;

use crate::json::{parse_json, Json};
use crate::sha256::sha256_hex;
use crate::solver::{verify_drat_with_kernel, verify_kernel_protocol, SolveError};
use crate::verify::CapturedObligation;

pub const PROOF_BUNDLE_SCHEMA: &str = "xiryu-proof-bundle/v1";
pub const KERNEL_PROTOCOL_STR: &str = "2";
const MAX_BUNDLE_STEPS: i64 = 1_000_000;
const MAX_MANIFEST_BYTES: usize = 64 * 1024 * 1024;

pub struct ExportRequest<'a> {
    pub bundle_dir: &'a Path,
    pub root_file_name: &'a str,
    pub base_dir: Option<&'a Path>,
    pub root_bytes: &'a [u8],
    pub deps: &'a [ResolvedDep],
    pub steps: usize,
    pub tool_version: &'a str,
    pub obligations: &'a [CapturedObligation],
}

#[derive(Debug, Clone)]
pub struct BundleExportSummary {
    pub schema: &'static str,
    pub bundle_dir: String,
    pub manifest_sha256: String,
    pub spec_sha256: String,
    pub dep_count: usize,
    pub obligation_count: usize,
    pub steps: usize,
}

pub struct LiveSpecCheck<'a> {
    pub root_bytes: &'a [u8],
    pub deps: &'a [ResolvedDep],
    pub steps: usize,
}

#[derive(Debug, Clone)]
pub struct RecheckSummary {
    pub schema: &'static str,
    pub status: &'static str,
    pub bundle_dir: String,
    pub manifest_sha256: String,
    pub spec_sha256: String,
    pub spec_matched_live_input: Option<bool>,
    pub obligation_count: usize,
    pub obligations_checked: usize,
    pub drat_checked_obligations: usize,
    pub rejected_obligations: usize,
    pub steps: usize,
    pub rejected_id: Option<String>,
    pub detail: String,
}

#[derive(Debug, Clone)]
pub enum RecheckError {
    PreKernel(String),
    Kernel(String),
}

impl RecheckError {
    pub fn message(&self) -> &str {
        match self {
            RecheckError::PreKernel(m) | RecheckError::Kernel(m) => m,
        }
    }

    pub fn kernel_stage_ran(&self) -> bool {
        matches!(self, RecheckError::Kernel(_))
    }
}

pub fn validate_sha256_hex(s: &str) -> Result<String, String> {
    if s.len() != 64 || !s.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(format!(
            "invalid SHA-256 digest {s:?}: expected 64 hexadecimal characters"
        ));
    }
    Ok(s.to_ascii_lowercase())
}

/// Strip trailing `/` / `\` and `/.` / `\.` suffixes without resolving leading `.` or `..`
/// and without lossy UTF-8 conversion on Unix, so `lstat("sym_dir/")` and `lstat("sym_dir/.")`
/// cannot traverse a symlinked directory.
fn strip_trailing_sep(path: &Path) -> PathBuf {
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt as _;
        let raw = path.as_os_str().as_bytes();
        if raw.is_empty() {
            return PathBuf::new();
        }
        let mut slice = raw;
        loop {
            if slice.len() > 1 && slice.ends_with(b"/") {
                slice = &slice[..slice.len() - 1];
            } else if slice.len() > 2 && slice.ends_with(b"/.") {
                slice = &slice[..slice.len() - 2];
            } else if slice == b"/." {
                slice = b"/";
                break;
            } else {
                break;
            }
        }
        if slice.len() == raw.len() {
            return path.to_path_buf();
        }
        PathBuf::from(std::ffi::OsStr::from_bytes(slice))
    }
    #[cfg(not(unix))]
    {
        let Some(raw) = path.to_str() else {
            return path.to_path_buf();
        };
        if raw.is_empty() {
            return PathBuf::new();
        }
        let mut s = raw;
        loop {
            let is_drive_root =
                s.len() == 3 && s.as_bytes().get(1) == Some(&b':') && matches!(s.as_bytes()[2], b'/' | b'\\');
            if is_drive_root || s == "/" || s == "\\" || s == "." {
                break;
            }
            if s.ends_with('/') || s.ends_with('\\') {
                s = &s[..s.len() - 1];
                if s.len() == 2 && s.as_bytes().get(1) == Some(&b':') {
                    return PathBuf::from(format!("{s}\\"));
                }
            } else if s.len() > 2 && (s.ends_with("/.") || s.ends_with("\\.")) {
                s = &s[..s.len() - 2];
                if s.len() == 2 && s.as_bytes().get(1) == Some(&b':') {
                    return PathBuf::from(format!("{s}\\"));
                }
            } else if s == "/." || s == "\\." {
                return PathBuf::from("/");
            } else {
                break;
            }
        }
        if s.len() == raw.len() {
            return path.to_path_buf();
        }
        PathBuf::from(s)
    }
}

pub fn validate_output_dir_ready(dir: &Path) -> Result<(), String> {
    if dir.as_os_str().is_empty() {
        return Err("proof bundle directory path must not be empty".to_string());
    }
    let clean = strip_trailing_sep(dir);
    if clean.as_os_str().is_empty() {
        return Err("proof bundle directory path must not be empty".to_string());
    }
    match fs::symlink_metadata(&clean) {
        Ok(meta) => {
            if meta.file_type().is_symlink() || !meta.is_dir() {
                return Err(format!(
                    "proof bundle path '{}' already exists and is not a regular directory",
                    dir.display()
                ));
            }
            let mut entries = fs::read_dir(&clean).map_err(|e| {
                format!("cannot inspect proof bundle directory '{}': {e}", dir.display())
            })?;
            if entries
                .next()
                .transpose()
                .map_err(|e| {
                    format!("cannot read proof bundle directory '{}': {e}", dir.display())
                })?
                .is_some()
            {
                return Err(format!(
                    "proof bundle directory '{}' is not empty; pass a new or empty directory",
                    dir.display()
                ));
            }
            Ok(())
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(format!(
            "cannot inspect proof bundle path '{}': {e}",
            dir.display()
        )),
    }
}

fn validate_safe_rel_path(rel: &str, required_prefix: Option<&str>) -> Result<PathBuf, String> {
    if rel.is_empty()
        || rel.contains('\0')
        || rel.contains('\\')
        || rel.starts_with('/')
        || rel.ends_with('/')
    {
        return Err(format!("invalid bundle relative path: {rel:?}"));
    }
    if rel.as_bytes().get(1) == Some(&b':') {
        return Err(format!("invalid bundle relative path: {rel:?}"));
    }
    let mut pb = PathBuf::new();
    for seg in rel.split('/') {
        if seg.is_empty() || seg == "." || seg == ".." {
            return Err(format!("unsafe bundle relative path: {rel:?}"));
        }
        pb.push(seg);
    }
    if let Some(prefix) = required_prefix {
        if !rel.starts_with(prefix) {
            return Err(format!(
                "bundle path {rel:?} must reside under {prefix:?}"
            ));
        }
    }
    Ok(pb)
}

fn sanitize_root_file_name(name: &str) -> Result<String, String> {
    let base = Path::new(name)
        .file_name()
        .and_then(|s| s.to_str())
        .filter(|s| {
            !s.is_empty()
                && *s != "."
                && *s != ".."
                && !s.contains('\\')
                && !s.contains('/')
                && !s.ends_with(".tmp")
        })
        .ok_or_else(|| format!("cannot determine safe bundle file name from {name:?}"))?;
    Ok(base.to_owned())
}

/// Validate root spec name and all `include` dependency paths before running the SAT solver.
/// Rejects `../` escapes, `.tmp` names, case-insensitive path collisions, and symlinked
/// `include` paths inside `base_dir` that would break `bundle/inputs/` self-containment.
pub fn validate_bundle_inputs_pre_solver(
    root_file_name: &str,
    base_dir: Option<&Path>,
    deps: &[ResolvedDep],
) -> Result<(String, String, Vec<(String, PathBuf)>), String> {
    let root_fname = sanitize_root_file_name(root_file_name)?;
    let root_bundle_rel = format!("inputs/{root_fname}");
    let _ = validate_safe_rel_path(&root_bundle_rel, Some("inputs/"))?;

    let mut used_ci = HashSet::new();
    used_ci.insert(root_bundle_rel.to_ascii_lowercase());
    let mut out_deps = Vec::with_capacity(deps.len());

    for dep in deps {
        if dep.traversed_symlink {
            return Err(format!(
                "cannot bundle symlinked or non-relative include path '{}'",
                dep.rel_path
            ));
        }
        if dep.rel_path.ends_with(".tmp") {
            return Err(format!(
                "cannot bundle include '{}' ending with reserved '.tmp' suffix",
                dep.rel_path
            ));
        }
        validate_safe_rel_path(&dep.rel_path, None).map_err(|_| {
            format!(
                "cannot include '{}' in proof bundle: include paths must be clean relative paths within the spec directory",
                dep.rel_path
            )
        })?;
        if let Some(base) = base_dir {
            let mut cur = base.to_path_buf();
            let segs: Vec<&str> = dep.rel_path.split('/').collect();
            for (idx, seg) in segs.iter().enumerate() {
                cur.push(seg);
                let meta = fs::symlink_metadata(&cur).map_err(|_| {
                    format!(
                        "cannot bundle symlinked or non-lexical include '{}': lexical path '{}' does not exist directly under spec directory",
                        dep.rel_path,
                        cur.display()
                    )
                })?;
                if meta.file_type().is_symlink() {
                    return Err(format!(
                        "cannot bundle symlinked include path '{}' ('{}' is a symlink)",
                        dep.rel_path,
                        cur.display()
                    ));
                }
                if idx + 1 == segs.len() && !meta.is_file() {
                    return Err(format!(
                        "cannot bundle include '{}': '{}' is not a regular file",
                        dep.rel_path,
                        cur.display()
                    ));
                }
            }
        }
        let b_rel = format!("inputs/{}", dep.rel_path);
        let b_pb = validate_safe_rel_path(&b_rel, Some("inputs/"))?;
        if !used_ci.insert(b_rel.to_ascii_lowercase()) {
            return Err(format!(
                "cannot bundle colliding input path '{b_rel}'"
            ));
        }
        out_deps.push((b_rel, b_pb));
    }
    Ok((root_fname, root_bundle_rel, out_deps))
}

fn reject_duplicate_json_keys(val: &Json, ctx: &str) -> Result<(), String> {
    match val {
        Json::Object(entries) => {
            let mut seen = HashSet::with_capacity(entries.len());
            for (k, v) in entries {
                if !seen.insert(k.as_str()) {
                    return Err(format!("duplicate JSON key {k:?} in {ctx}"));
                }
                let child_ctx = format!("{ctx}.{k}");
                reject_duplicate_json_keys(v, &child_ctx)?;
            }
            Ok(())
        }
        Json::Array(items) => {
            for (i, item) in items.iter().enumerate() {
                let child_ctx = format!("{ctx}[{i}]");
                reject_duplicate_json_keys(item, &child_ctx)?;
            }
            Ok(())
        }
        _ => Ok(()),
    }
}

/// Walk `root` and return `(regular_files, subdirectories)` as `/` relative paths from `root`.
/// Rejects symlinks, FIFOs/devices/sockets, non-UTF-8 filenames, and any `*.tmp` entry.
fn scan_bundle_inventory(root: &Path) -> Result<(HashSet<String>, HashSet<String>), String> {
    let mut files = HashSet::new();
    let mut dirs = HashSet::new();
    let mut stack: Vec<(PathBuf, String)> = vec![(root.to_path_buf(), String::new())];

    while let Some((dir_path, rel_prefix)) = stack.pop() {
        let rd = fs::read_dir(&dir_path)
            .map_err(|e| format!("cannot read bundle directory '{}': {e}", dir_path.display()))?;
        for item in rd {
            let entry = item.map_err(|e| {
                format!(
                    "cannot read entry in bundle directory '{}': {e}",
                    dir_path.display()
                )
            })?;
            let os_name = entry.file_name();
            let Some(name) = os_name.to_str() else {
                return Err(format!(
                    "non-UTF-8 filename not permitted inside proof bundle: '{}'",
                    entry.path().display()
                ));
            };
            if name.ends_with(".tmp") {
                return Err(format!(
                    "incomplete temporary file '{}' found in proof bundle",
                    entry.path().display()
                ));
            }
            let path = entry.path();
            let meta = fs::symlink_metadata(&path)
                .map_err(|e| format!("cannot inspect '{}': {e}", path.display()))?;
            let ft = meta.file_type();
            if ft.is_symlink() {
                return Err(format!(
                    "symlink not permitted inside proof bundle: '{}'",
                    path.display()
                ));
            }
            let rel = if rel_prefix.is_empty() {
                name.to_owned()
            } else {
                format!("{rel_prefix}/{name}")
            };
            if ft.is_dir() {
                dirs.insert(rel.clone());
                stack.push((path, rel));
            } else if ft.is_file() {
                files.insert(rel);
            } else {
                return Err(format!(
                    "non-regular file '{}' not permitted inside proof bundle",
                    path.display()
                ));
            }
        }
    }
    Ok((files, dirs))
}

fn expected_parent_dirs(files: &HashSet<String>) -> HashSet<String> {
    let mut dirs = HashSet::new();
    for f in files {
        let mut rest = f.as_str();
        while let Some((parent, _)) = rest.rsplit_once('/') {
            if !parent.is_empty() {
                dirs.insert(parent.to_owned());
            }
            rest = parent;
        }
    }
    dirs
}

fn read_regular_file_bounded(
    path: &Path,
    exact_len: Option<usize>,
    max_len: usize,
    ctx: &str,
) -> Result<Vec<u8>, String> {
    let clean = strip_trailing_sep(path);
    let meta = fs::symlink_metadata(&clean)
        .map_err(|e| format!("missing or unreadable bundle file ({ctx}): {e}"))?;
    if meta.file_type().is_symlink() || !meta.is_file() {
        return Err(format!("bundle path ({ctx}) is not a regular file"));
    }
    let disk_len = meta.len();
    if let Some(exp) = exact_len {
        let exp_u64 = u64::try_from(exp).map_err(|_| format!("invalid size for {ctx}"))?;
        if disk_len != exp_u64 {
            return Err(format!(
                "size mismatch for {ctx}: expected {exp} bytes, got {disk_len}"
            ));
        }
    } else if disk_len > max_len as u64 {
        return Err(format!(
            "bundle file ({ctx}) exceeds maximum size ({max_len} bytes): {disk_len}"
        ));
    }

    let cap = exact_len.unwrap_or(max_len);
    let file = fs::File::open(&clean)
        .map_err(|e| format!("cannot open bundle file ({ctx}): {e}"))?;
    let f_meta = file
        .metadata()
        .map_err(|e| format!("cannot stat open bundle file ({ctx}): {e}"))?;
    if !f_meta.is_file() {
        return Err(format!("bundle path ({ctx}) is not a regular file"));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt as _;
        if f_meta.dev() != meta.dev() || f_meta.ino() != meta.ino() {
            return Err(format!(
                "concurrent file replacement detected while reading bundle file ({ctx})"
            ));
        }
    }

    let mut buf = Vec::with_capacity(usize::try_from(disk_len).unwrap_or(0).min(cap));
    file.take(cap as u64 + 1)
        .read_to_end(&mut buf)
        .map_err(|e| format!("cannot read bundle file ({ctx}): {e}"))?;
    if let Some(exp) = exact_len {
        if buf.len() != exp {
            return Err(format!(
                "size mismatch for {ctx}: expected {exp} bytes, got {}",
                buf.len()
            ));
        }
    } else if buf.len() > max_len {
        return Err(format!(
            "bundle file ({ctx}) exceeds maximum size ({max_len} bytes)"
        ));
    }
    Ok(buf)
}

fn write_bundle_file(bundle_dir: &Path, rel: &Path, bytes: &[u8]) -> Result<(), String> {
    let full = bundle_dir.join(rel);
    if let Some(parent) = full.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("cannot create directory '{}': {e}", parent.display()))?;
    }
    fs::write(&full, bytes).map_err(|e| format!("cannot write '{}': {e}", full.display()))
}

fn cleanup_failed_export(clean_dir: &Path, pre_existed: bool) {
    if pre_existed {
        let _ = fs::remove_file(clean_dir.join("manifest.json.tmp"));
        let _ = fs::remove_file(clean_dir.join("manifest.json"));
        let _ = fs::remove_dir_all(clean_dir.join("inputs"));
        let _ = fs::remove_dir_all(clean_dir.join("obligations"));
    } else {
        let _ = fs::remove_dir_all(clean_dir);
    }
}

pub fn export_bmc_bundle(req: &ExportRequest<'_>) -> Result<BundleExportSummary, String> {
    validate_output_dir_ready(req.bundle_dir)?;
    let clean_dir = strip_trailing_sep(req.bundle_dir);
    let pre_existed = fs::symlink_metadata(&clean_dir).is_ok();

    if req.steps > MAX_BUNDLE_STEPS as usize {
        return Err(format!(
            "BMC steps ({}) exceeds maximum proof bundle limit ({MAX_BUNDLE_STEPS})",
            req.steps
        ));
    }
    let expected_obls = req.steps + 1;
    if req.obligations.len() != expected_obls {
        return Err(format!(
            "internal error: expected {expected_obls} BMC obligations (0..={}), got {}",
            req.steps,
            req.obligations.len()
        ));
    }
    for (idx, obl) in req.obligations.iter().enumerate() {
        let exp_id = format!("bmc@{idx}");
        if obl.depth != idx || obl.id != exp_id || obl.phase != "bmc" {
            return Err(format!(
                "internal error: expected obligation {exp_id}, got {} (phase={}, depth={})",
                obl.id, obl.phase, obl.depth
            ));
        }
    }

    let (root_fname, root_bundle_rel, dep_paths) =
        validate_bundle_inputs_pre_solver(req.root_file_name, req.base_dir, req.deps)?;
    let root_bundle_pb = validate_safe_rel_path(&root_bundle_rel, Some("inputs/"))?;

    let write_res = (|| -> Result<BundleExportSummary, String> {
        fs::create_dir_all(clean_dir.join("inputs"))
            .map_err(|e| format!("cannot create '{}': {e}", clean_dir.display()))?;
        fs::create_dir_all(clean_dir.join("obligations"))
            .map_err(|e| format!("cannot create '{}': {e}", clean_dir.display()))?;

        write_bundle_file(&clean_dir, &root_bundle_pb, req.root_bytes)?;
        let root_sha256 = sha256_hex(req.root_bytes);

        let mut dep_json_items = Vec::with_capacity(req.deps.len());
        for (dep, (b_rel, b_pb)) in req.deps.iter().zip(dep_paths.iter()) {
            write_bundle_file(&clean_dir, b_pb, &dep.bytes)?;
            let dep_sha = sha256_hex(&dep.bytes);
            dep_json_items.push(Json::Object(vec![
                ("rel_path".into(), Json::Str(dep.rel_path.clone())),
                ("bundle_path".into(), Json::Str(b_rel.clone())),
                ("sha256".into(), Json::Str(dep_sha)),
                ("bytes".into(), Json::Int(dep.bytes.len() as i64)),
            ]));
        }

        let mut obl_json_items = Vec::with_capacity(req.obligations.len());
        for obl in req.obligations {
            let cnf_rel = format!("obligations/bmc_{}.cnf", obl.depth);
            let drat_rel = format!("obligations/bmc_{}.drat", obl.depth);
            let cnf_pb = validate_safe_rel_path(&cnf_rel, Some("obligations/"))?;
            let drat_pb = validate_safe_rel_path(&drat_rel, Some("obligations/"))?;
            write_bundle_file(&clean_dir, &cnf_pb, &obl.cnf_bytes)?;
            write_bundle_file(&clean_dir, &drat_pb, &obl.drat_bytes)?;
            let cnf_sha = sha256_hex(&obl.cnf_bytes);
            let drat_sha = sha256_hex(&obl.drat_bytes);
            obl_json_items.push(Json::Object(vec![
                ("id".into(), Json::Str(obl.id.clone())),
                ("phase".into(), Json::Str(obl.phase.clone())),
                ("depth".into(), Json::Int(obl.depth as i64)),
                ("cnf_path".into(), Json::Str(cnf_rel)),
                ("cnf_sha256".into(), Json::Str(cnf_sha)),
                ("cnf_bytes".into(), Json::Int(obl.cnf_bytes.len() as i64)),
                ("drat_path".into(), Json::Str(drat_rel)),
                ("drat_sha256".into(), Json::Str(drat_sha)),
                ("drat_bytes".into(), Json::Int(obl.drat_bytes.len() as i64)),
            ]));
        }

        let manifest = Json::Object(vec![
            ("schema".into(), Json::Str(PROOF_BUNDLE_SCHEMA.into())),
            ("complete".into(), Json::Bool(true)),
            ("tool_version".into(), Json::Str(req.tool_version.into())),
            ("kernel_protocol".into(), Json::Str(KERNEL_PROTOCOL_STR.into())),
            ("mode".into(), Json::Str("bmc".into())),
            ("steps".into(), Json::Int(req.steps as i64)),
            (
                "inputs".into(),
                Json::Object(vec![
                    (
                        "root".into(),
                        Json::Object(vec![
                            ("source_name".into(), Json::Str(root_fname)),
                            ("bundle_path".into(), Json::Str(root_bundle_rel)),
                            ("sha256".into(), Json::Str(root_sha256.clone())),
                            ("bytes".into(), Json::Int(req.root_bytes.len() as i64)),
                        ]),
                    ),
                    ("dependencies".into(), Json::Array(dep_json_items)),
                ]),
            ),
            ("obligations".into(), Json::Array(obl_json_items)),
        ]);

        let mut manifest_text = manifest.to_json_string();
        manifest_text.push('\n');
        let manifest_bytes = manifest_text.into_bytes();
        let manifest_sha256 = sha256_hex(&manifest_bytes);

        let tmp_path = clean_dir.join("manifest.json.tmp");
        let final_path = clean_dir.join("manifest.json");
        {
            let mut f = fs::File::create(&tmp_path)
                .map_err(|e| format!("cannot create '{}': {e}", tmp_path.display()))?;
            use std::io::Write as _;
            f.write_all(&manifest_bytes)
                .map_err(|e| format!("cannot write '{}': {e}", tmp_path.display()))?;
            f.sync_all()
                .map_err(|e| format!("cannot sync '{}': {e}", tmp_path.display()))?;
        }
        fs::rename(&tmp_path, &final_path).map_err(|e| {
            format!(
                "cannot finalize manifest '{}' -> '{}': {e}",
                tmp_path.display(),
                final_path.display()
            )
        })?;

        Ok(BundleExportSummary {
            schema: PROOF_BUNDLE_SCHEMA,
            bundle_dir: crate::cli::tools::printable_str(&req.bundle_dir.to_string_lossy()),
            manifest_sha256,
            spec_sha256: root_sha256,
            dep_count: dep_paths.len(),
            obligation_count: expected_obls,
            steps: req.steps,
        })
    })();

    if write_res.is_err() {
        cleanup_failed_export(&clean_dir, pre_existed);
    }
    write_res
}

fn req_str<'a>(obj: &'a Json, key: &str, ctx: &str) -> Result<&'a str, String> {
    obj.get(key)
        .and_then(Json::as_str)
        .ok_or_else(|| format!("manifest missing or invalid string field '{key}' in {ctx}"))
}

fn req_nonneg_usize(obj: &Json, key: &str, ctx: &str) -> Result<usize, String> {
    let v = obj
        .get(key)
        .and_then(Json::as_i64)
        .ok_or_else(|| format!("manifest missing or invalid integer field '{key}' in {ctx}"))?;
    if v < 0 {
        return Err(format!("manifest negative integer '{key}' in {ctx}: {v}"));
    }
    usize::try_from(v).map_err(|_| format!("manifest integer overflow for '{key}' in {ctx}"))
}

fn verify_bundle_file_digest(
    bundle_dir: &Path,
    rel: &str,
    required_prefix: &str,
    expected_sha: &str,
    expected_len: usize,
    ctx: &str,
) -> Result<Vec<u8>, String> {
    if rel.ends_with(".tmp") {
        return Err(format!("bundle path '{rel}' ({ctx}) must not end with '.tmp'"));
    }
    let pb = validate_safe_rel_path(rel, Some(required_prefix))?;
    let expected_sha = validate_sha256_hex(expected_sha)?;
    let full = bundle_dir.join(pb);
    let label = format!("'{rel}' ({ctx})");
    let bytes = read_regular_file_bounded(&full, Some(expected_len), expected_len, &label)?;
    let actual_sha = sha256_hex(&bytes);
    if actual_sha != expected_sha {
        return Err(format!(
            "SHA-256 mismatch for '{rel}' ({ctx}): expected {expected_sha}, got {actual_sha}"
        ));
    }
    Ok(bytes)
}

pub fn recheck_bmc_bundle(
    bundle_dir: &Path,
    expected_manifest_sha256: &str,
    kernel: &Path,
    live_spec: Option<&LiveSpecCheck<'_>>,
) -> Result<RecheckSummary, RecheckError> {
    let pre = RecheckError::PreKernel;
    if bundle_dir.as_os_str().is_empty() {
        return Err(pre("proof bundle directory path must not be empty".to_string()));
    }
    let expected_manifest_sha = validate_sha256_hex(expected_manifest_sha256).map_err(pre)?;
    let clean_dir = strip_trailing_sep(bundle_dir);
    let dir_meta = fs::symlink_metadata(&clean_dir).map_err(|e| {
        pre(format!(
            "cannot inspect proof bundle directory '{}': {e}",
            bundle_dir.display()
        ))
    })?;
    if dir_meta.file_type().is_symlink() || !dir_meta.is_dir() {
        return Err(pre(format!(
            "proof bundle '{}' is not a regular directory",
            bundle_dir.display()
        )));
    }

    let (on_disk_files, on_disk_dirs) = scan_bundle_inventory(&clean_dir).map_err(pre)?;

    let manifest_path = clean_dir.join("manifest.json");
    let manifest_bytes = read_regular_file_bounded(
        &manifest_path,
        None,
        MAX_MANIFEST_BYTES,
        "'manifest.json'",
    )
    .map_err(pre)?;
    let actual_manifest_sha = sha256_hex(&manifest_bytes);
    if actual_manifest_sha != expected_manifest_sha {
        return Err(pre(format!(
            "manifest SHA-256 mismatch: expected {expected_manifest_sha}, got {actual_manifest_sha}"
        )));
    }

    let manifest_text = String::from_utf8(manifest_bytes)
        .map_err(|_| pre("manifest.json is not valid UTF-8".to_string()))?;
    let manifest = parse_json(&manifest_text)
        .map_err(|e| pre(format!("invalid manifest.json: {e}")))?;
    if !matches!(manifest, Json::Object(_)) {
        return Err(pre("manifest.json root must be a JSON object".to_string()));
    }
    reject_duplicate_json_keys(&manifest, "manifest").map_err(pre)?;

    let schema = req_str(&manifest, "schema", "manifest").map_err(pre)?;
    if schema != PROOF_BUNDLE_SCHEMA {
        return Err(pre(format!(
            "unsupported proof bundle schema {schema:?}; expected {PROOF_BUNDLE_SCHEMA:?}"
        )));
    }
    let complete = manifest
        .get("complete")
        .and_then(Json::as_bool)
        .ok_or_else(|| pre("manifest missing boolean field 'complete'".to_string()))?;
    if !complete {
        return Err(pre(
            "proof bundle manifest is marked incomplete (complete != true)".to_string(),
        ));
    }
    let tool_ver = req_str(&manifest, "tool_version", "manifest").map_err(pre)?;
    if tool_ver.trim().is_empty() {
        return Err(pre("manifest 'tool_version' must not be empty".to_string()));
    }
    let proto = req_str(&manifest, "kernel_protocol", "manifest").map_err(pre)?;
    if proto != KERNEL_PROTOCOL_STR {
        return Err(pre(format!(
            "unsupported kernel_protocol {proto:?} in manifest; expected {KERNEL_PROTOCOL_STR:?}"
        )));
    }
    let mode = req_str(&manifest, "mode", "manifest").map_err(pre)?;
    if mode != "bmc" {
        return Err(pre(format!(
            "unsupported mode {mode:?} in proof bundle; only 'bmc' bundles are supported"
        )));
    }
    let steps_i64 = manifest
        .get("steps")
        .and_then(Json::as_i64)
        .ok_or_else(|| pre("manifest missing integer field 'steps'".to_string()))?;
    if !(0..=MAX_BUNDLE_STEPS).contains(&steps_i64) {
        return Err(pre(format!("invalid 'steps' in manifest: {steps_i64}")));
    }
    let steps = steps_i64 as usize;

    let mut expected_files = HashSet::new();
    let mut seen_paths_ci = HashSet::new();
    expected_files.insert("manifest.json".to_owned());
    seen_paths_ci.insert("manifest.json".to_owned());

    let mut register_path = |p: &str, ctx: &str| -> Result<(), RecheckError> {
        if !seen_paths_ci.insert(p.to_ascii_lowercase()) {
            return Err(pre(format!("duplicate or colliding bundle path {p:?} in {ctx}")));
        }
        expected_files.insert(p.to_owned());
        Ok(())
    };

    let inputs = manifest
        .get("inputs")
        .ok_or_else(|| pre("manifest missing 'inputs' object".to_string()))?;
    let root_obj = inputs
        .get("root")
        .ok_or_else(|| pre("manifest missing 'inputs.root' object".to_string()))?;
    let root_source_name = req_str(root_obj, "source_name", "inputs.root").map_err(pre)?;
    let clean_source = sanitize_root_file_name(root_source_name).map_err(pre)?;
    if clean_source != root_source_name {
        return Err(pre(format!(
            "invalid inputs.root.source_name {root_source_name:?}"
        )));
    }
    let root_bundle_path = req_str(root_obj, "bundle_path", "inputs.root").map_err(pre)?;
    let expected_root_bundle_path = format!("inputs/{root_source_name}");
    if root_bundle_path != expected_root_bundle_path {
        return Err(pre(format!(
            "inputs.root.bundle_path {root_bundle_path:?} does not match {expected_root_bundle_path:?}"
        )));
    }
    register_path(root_bundle_path, "inputs.root")?;
    let root_sha_expected =
        validate_sha256_hex(req_str(root_obj, "sha256", "inputs.root").map_err(pre)?)
            .map_err(pre)?;
    let root_len = req_nonneg_usize(root_obj, "bytes", "inputs.root").map_err(pre)?;
    let saved_root_bytes = verify_bundle_file_digest(
        &clean_dir,
        root_bundle_path,
        "inputs/",
        &root_sha_expected,
        root_len,
        "inputs.root",
    )
    .map_err(pre)?;

    let deps_arr = inputs
        .get("dependencies")
        .and_then(Json::as_array)
        .ok_or_else(|| pre("manifest missing 'inputs.dependencies' array".to_string()))?;
    let mut saved_deps_map: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    for (i, dep) in deps_arr.iter().enumerate() {
        let ctx = format!("inputs.dependencies[{i}]");
        let rel_path = req_str(dep, "rel_path", &ctx).map_err(pre)?;
        validate_safe_rel_path(rel_path, None).map_err(pre)?;
        let b_path = req_str(dep, "bundle_path", &ctx).map_err(pre)?;
        let exp_b_path = format!("inputs/{rel_path}");
        if b_path != exp_b_path {
            return Err(pre(format!(
                "bundle_path {b_path:?} in {ctx} does not match {exp_b_path:?}"
            )));
        }
        register_path(b_path, &ctx)?;
        let d_sha = req_str(dep, "sha256", &ctx).map_err(pre)?;
        let d_len = req_nonneg_usize(dep, "bytes", &ctx).map_err(pre)?;
        let d_bytes =
            verify_bundle_file_digest(&clean_dir, b_path, "inputs/", d_sha, d_len, &ctx)
                .map_err(pre)?;
        if saved_deps_map.insert(rel_path.to_owned(), d_bytes).is_some() {
            return Err(pre(format!("duplicate dependency rel_path {rel_path:?} in {ctx}")));
        }
    }

    let spec_matched_live_input = if let Some(live) = live_spec {
        if live.root_bytes != saved_root_bytes.as_slice() {
            return Err(pre(format!(
                "live spec bytes do not match bundle root input (expected {root_sha_expected}, got {})",
                sha256_hex(live.root_bytes)
            )));
        }
        if live.steps != steps {
            return Err(pre(format!(
                "live spec steps ({}) does not match bundle manifest steps ({steps})",
                live.steps
            )));
        }
        let mut live_deps_map: BTreeMap<String, &[u8]> = BTreeMap::new();
        for dep in live.deps {
            live_deps_map.insert(dep.rel_path.clone(), dep.bytes.as_slice());
        }
        if live_deps_map.len() != saved_deps_map.len() {
            return Err(pre(format!(
                "live spec include count ({}) does not match bundle dependencies ({})",
                live_deps_map.len(),
                saved_deps_map.len()
            )));
        }
        for (rel, saved_bytes) in &saved_deps_map {
            let Some(&live_bytes) = live_deps_map.get(rel) else {
                return Err(pre(format!(
                    "live spec no longer resolves bundled include dependency {rel:?}"
                )));
            };
            if live_bytes != saved_bytes.as_slice() {
                return Err(pre(format!(
                    "live include {rel:?} bytes do not match bundle copy (expected {}, got {})",
                    sha256_hex(saved_bytes),
                    sha256_hex(live_bytes)
                )));
            }
        }
        Some(true)
    } else {
        None
    };

    let obls_arr = manifest
        .get("obligations")
        .and_then(Json::as_array)
        .ok_or_else(|| pre("manifest missing 'obligations' array".to_string()))?;
    let expected_obls = steps + 1;
    if obls_arr.len() != expected_obls {
        return Err(pre(format!(
            "manifest obligations count {} does not match steps+1 ({expected_obls})",
            obls_arr.len()
        )));
    }

    struct VerifiedOblBytes {
        id: String,
        cnf_bytes: Vec<u8>,
        drat_bytes: Vec<u8>,
    }

    let mut ordered_obls: Vec<Option<VerifiedOblBytes>> =
        (0..expected_obls).map(|_| None).collect();
    let mut seen_ids = HashSet::new();

    for (i, obl) in obls_arr.iter().enumerate() {
        let ctx = format!("obligations[{i}]");
        let id = req_str(obl, "id", &ctx).map_err(pre)?;
        let phase = req_str(obl, "phase", &ctx).map_err(pre)?;
        if phase != "bmc" {
            return Err(pre(format!(
                "unexpected obligation phase {phase:?} in {ctx}; expected 'bmc'"
            )));
        }
        let depth = req_nonneg_usize(obl, "depth", &ctx).map_err(pre)?;
        if depth > steps {
            return Err(pre(format!(
                "obligation depth {depth} exceeds steps ({steps}) in {ctx}"
            )));
        }
        let exp_id = format!("bmc@{depth}");
        if id != exp_id {
            return Err(pre(format!(
                "obligation id {id:?} does not match depth {depth} ({exp_id:?}) in {ctx}"
            )));
        }
        if !seen_ids.insert(id.to_owned()) || ordered_obls[depth].is_some() {
            return Err(pre(format!("duplicate obligation for depth {depth} ({id:?})")));
        }

        let cnf_path = req_str(obl, "cnf_path", &ctx).map_err(pre)?;
        register_path(cnf_path, &ctx)?;
        let cnf_sha = req_str(obl, "cnf_sha256", &ctx).map_err(pre)?;
        let cnf_len = req_nonneg_usize(obl, "cnf_bytes", &ctx).map_err(pre)?;
        let cnf_bytes = verify_bundle_file_digest(
            &clean_dir,
            cnf_path,
            "obligations/",
            cnf_sha,
            cnf_len,
            &ctx,
        )
        .map_err(pre)?;

        let drat_path = req_str(obl, "drat_path", &ctx).map_err(pre)?;
        register_path(drat_path, &ctx)?;
        let drat_sha = req_str(obl, "drat_sha256", &ctx).map_err(pre)?;
        let drat_len = req_nonneg_usize(obl, "drat_bytes", &ctx).map_err(pre)?;
        let drat_bytes = verify_bundle_file_digest(
            &clean_dir,
            drat_path,
            "obligations/",
            drat_sha,
            drat_len,
            &ctx,
        )
        .map_err(pre)?;

        ordered_obls[depth] = Some(VerifiedOblBytes {
            id: id.to_owned(),
            cnf_bytes,
            drat_bytes,
        });
    }

    let mut verified_obls = Vec::with_capacity(expected_obls);
    for (depth, slot) in ordered_obls.into_iter().enumerate() {
        let obl = slot
            .ok_or_else(|| pre(format!("missing obligation bmc@{depth} in manifest")))?;
        verified_obls.push(obl);
    }

    // Strict directory inventory check: reject any unreferenced file or unexpected directory.
    if on_disk_files != expected_files {
        let mut extra: Vec<&str> = on_disk_files
            .difference(&expected_files)
            .map(String::as_str)
            .collect();
        extra.sort_unstable();
        if let Some(first) = extra.first() {
            return Err(pre(format!(
                "unreferenced file '{first}' found in proof bundle"
            )));
        }
        return Err(pre(
            "bundle on-disk file inventory does not match manifest".to_string(),
        ));
    }
    let expected_dirs = expected_parent_dirs(&expected_files);
    if on_disk_dirs != expected_dirs {
        let mut extra_d: Vec<&str> = on_disk_dirs
            .difference(&expected_dirs)
            .map(String::as_str)
            .collect();
        extra_d.sort_unstable();
        if let Some(first) = extra_d.first() {
            return Err(pre(format!(
                "unexpected directory '{first}' found in proof bundle"
            )));
        }
        return Err(pre(
            "bundle directory layout does not match manifest".to_string(),
        ));
    }

    verify_kernel_protocol(kernel)
        .map_err(|e| RecheckError::Kernel(e.message().to_owned()))?;

    let bundle_dir_disp = crate::cli::tools::printable_str(&bundle_dir.to_string_lossy());
    let mut drat_checked = 0usize;
    for obl in &verified_obls {
        match verify_drat_with_kernel(kernel, &obl.cnf_bytes, &obl.drat_bytes) {
            Ok(Ok(_)) => {
                drat_checked += 1;
            }
            Ok(Err(reason)) => {
                let clean_reason = crate::cli::tools::one_line(&reason);
                let detail = if clean_reason.is_empty() {
                    format!("REJECTED ({}): xiryu-kernel rejected saved DRAT proof", obl.id)
                } else {
                    format!("REJECTED ({}): {clean_reason}", obl.id)
                };
                return Ok(RecheckSummary {
                    schema: PROOF_BUNDLE_SCHEMA,
                    status: "REJECTED",
                    bundle_dir: bundle_dir_disp,
                    manifest_sha256: actual_manifest_sha,
                    spec_sha256: root_sha_expected,
                    spec_matched_live_input,
                    obligation_count: expected_obls,
                    obligations_checked: drat_checked + 1,
                    drat_checked_obligations: drat_checked,
                    rejected_obligations: 1,
                    steps,
                    rejected_id: Some(obl.id.clone()),
                    detail,
                });
            }
            Err(SolveError::Tool(msg) | SolveError::Solver(msg)) => {
                return Err(RecheckError::Kernel(msg));
            }
        }
    }

    Ok(RecheckSummary {
        schema: PROOF_BUNDLE_SCHEMA,
        status: "VERIFIED",
        bundle_dir: bundle_dir_disp,
        manifest_sha256: actual_manifest_sha,
        spec_sha256: root_sha_expected,
        spec_matched_live_input,
        obligation_count: expected_obls,
        obligations_checked: drat_checked,
        drat_checked_obligations: drat_checked,
        rejected_obligations: 0,
        steps,
        rejected_id: None,
        detail: format!(
            "RECHECK VERIFIED ({expected_obls} saved BMC CNF/DRAT obligations up to {steps} steps, kernel only)"
        ),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_bundle_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "xiryu_pb_unit_{}_{}_{tag}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        let _ = fs::remove_dir_all(&dir);
        dir
    }

    fn kernel_bin() -> PathBuf {
        crate::cli::tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel")
            .expect("xiryu-kernel must be built to run proof_bundle tests")
    }

    fn sample_unsat_cnf() -> &'static [u8] {
        b"p cnf 1 2\n1 0\n-1 0\n"
    }

    fn sample_unsat_drat() -> &'static [u8] {
        b"0\n"
    }

    fn make_req<'a>(
        dir: &'a Path,
        root_bytes: &'a [u8],
        deps: &'a [ResolvedDep],
        obls: &'a [CapturedObligation],
    ) -> ExportRequest<'a> {
        ExportRequest {
            bundle_dir: dir,
            root_file_name: "spec.xry",
            base_dir: None,
            root_bytes,
            deps,
            steps: obls.len() - 1,
            tool_version: "0.4.0",
            obligations: obls,
        }
    }

    #[test]
    fn roundtrip_recheck_inventory_and_tamper_failures() {
        // Empty path rejected
        assert!(validate_output_dir_ready(Path::new("")).is_err());

        let dir = temp_bundle_dir("ok");
        let root = b"mode bmc\nsteps 1\nvar x\ninit x\naction keep: x => next.x\ninvariant x\n";
        let deps = vec![ResolvedDep {
            rel_path: "sub/helper.xry".into(),
            bytes: b"# helper\n".to_vec(),
            traversed_symlink: false,
        }];
        let obls = vec![
            CapturedObligation {
                id: "bmc@0".into(),
                phase: "bmc".into(),
                depth: 0,
                cnf_bytes: sample_unsat_cnf().to_vec(),
                drat_bytes: sample_unsat_drat().to_vec(),
            },
            CapturedObligation {
                id: "bmc@1".into(),
                phase: "bmc".into(),
                depth: 1,
                cnf_bytes: sample_unsat_cnf().to_vec(),
                drat_bytes: sample_unsat_drat().to_vec(),
            },
        ];
        let summary = export_bmc_bundle(&make_req(&dir, root, &deps, &obls)).unwrap();
        let kernel = kernel_bin();

        let ok = recheck_bmc_bundle(
            &dir,
            &summary.manifest_sha256,
            &kernel,
            Some(&LiveSpecCheck {
                root_bytes: root,
                deps: &deps,
                steps: 1,
            }),
        )
        .unwrap();
        assert_eq!(ok.status, "VERIFIED");
        assert_eq!(ok.obligation_count, 2);
        assert_eq!(ok.obligations_checked, 2);
        assert_eq!(ok.drat_checked_obligations, 2);
        assert_eq!(ok.spec_matched_live_input, Some(true));

        // 1. Manifest sha256 mismatch is a PreKernel error
        let wrong_sha = "0".repeat(64);
        let err = recheck_bmc_bundle(&dir, &wrong_sha, &kernel, None).unwrap_err();
        assert!(!err.kernel_stage_ran());

        // 2. Leftover .tmp file rejected
        fs::write(dir.join("stale.tmp"), b"x").unwrap();
        assert!(recheck_bmc_bundle(&dir, &summary.manifest_sha256, &kernel, None).is_err());
        fs::remove_file(dir.join("stale.tmp")).unwrap();

        // 3. Unreferenced extra regular file or rogue directory rejected
        fs::write(dir.join("inputs/extra.xry"), b"x").unwrap();
        assert!(recheck_bmc_bundle(&dir, &summary.manifest_sha256, &kernel, None).is_err());
        fs::remove_file(dir.join("inputs/extra.xry")).unwrap();

        fs::create_dir(dir.join("rogue_dir")).unwrap();
        assert!(recheck_bmc_bundle(&dir, &summary.manifest_sha256, &kernel, None).is_err());
        fs::remove_dir(dir.join("rogue_dir")).unwrap();

        // 4. Tampered DRAT file vs pinned manifest
        let saved_drat = fs::read(dir.join("obligations/bmc_0.drat")).unwrap();
        fs::write(dir.join("obligations/bmc_0.drat"), b"1 0\n").unwrap();
        assert!(recheck_bmc_bundle(&dir, &summary.manifest_sha256, &kernel, None).is_err());
        fs::write(dir.join("obligations/bmc_0.drat"), &saved_drat).unwrap();

        // 5. Live spec steps mismatch or bytes mismatch
        assert!(recheck_bmc_bundle(
            &dir,
            &summary.manifest_sha256,
            &kernel,
            Some(&LiveSpecCheck {
                root_bytes: root,
                deps: &deps,
                steps: 2,
            })
        )
        .is_err());

        // 6. Trailing-slash and trailing `/.` symlinks to bundle dir rejected on Unix
        #[cfg(unix)]
        {
            let sym = temp_bundle_dir("sym");
            std::os::unix::fs::symlink(&dir, &sym).unwrap();
            for suffix in ["/", "/.", "/.//./"] {
                let sym_var = PathBuf::from(format!("{}{suffix}", sym.display()));
                assert!(validate_output_dir_ready(&sym_var).is_err(), "{suffix}");
                assert!(
                    recheck_bmc_bundle(&sym_var, &summary.manifest_sha256, &kernel, None).is_err(),
                    "{suffix}"
                );
            }
            let _ = fs::remove_file(&sym);
        }

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn duplicate_keys_structural_rejections_and_early_kernel_rejection_counts() {
        let dir = temp_bundle_dir("struct");
        let root = b"var x\n";
        let obls = vec![
            CapturedObligation {
                id: "bmc@0".into(),
                phase: "bmc".into(),
                depth: 0,
                cnf_bytes: sample_unsat_cnf().to_vec(),
                drat_bytes: sample_unsat_drat().to_vec(),
            },
            CapturedObligation {
                id: "bmc@1".into(),
                phase: "bmc".into(),
                depth: 1,
                cnf_bytes: sample_unsat_cnf().to_vec(),
                drat_bytes: sample_unsat_drat().to_vec(),
            },
        ];
        export_bmc_bundle(&make_req(&dir, root, &[], &obls)).unwrap();
        let kernel = kernel_bin();

        let rehash_raw = |raw_text: &str| -> String {
            let b = raw_text.as_bytes();
            let h = sha256_hex(b);
            fs::write(dir.join("manifest.json"), b).unwrap();
            h
        };
        let rehash = |manifest_val: &Json| -> String {
            let mut s = manifest_val.to_json_string();
            s.push('\n');
            rehash_raw(&s)
        };

        let orig_str = fs::read_to_string(dir.join("manifest.json")).unwrap();
        let orig = parse_json(&orig_str).unwrap();

        // 1. Duplicate JSON keys rejected (prevents first-wins vs last-wins parser spoofing)
        let dup_json = format!(
            "{},\"steps\":99}}\n",
            orig_str.trim_end().trim_end_matches('}')
        );
        let h_dup = rehash_raw(&dup_json);
        let dup_err = recheck_bmc_bundle(&dir, &h_dup, &kernel, None).unwrap_err();
        assert!(dup_err.message().contains("duplicate JSON key"));

        // 2. complete: false rejected
        if let Json::Object(mut entries) = orig.clone() {
            for (k, v) in &mut entries {
                if k == "complete" {
                    *v = Json::Bool(false);
                }
            }
            let h = rehash(&Json::Object(entries));
            assert!(recheck_bmc_bundle(&dir, &h, &kernel, None).is_err());
        }

        // 3. Path traversal in obligation cnf_path rejected
        if let Json::Object(mut entries) = orig.clone() {
            for (k, v) in &mut entries {
                if k == "obligations" {
                    if let Json::Array(arr) = v {
                        if let Json::Object(o) = &mut arr[0] {
                            for (ok, ov) in o.iter_mut() {
                                if ok == "cnf_path" {
                                    *ov = Json::Str("../secret".into());
                                }
                            }
                        }
                    }
                }
            }
            let h = rehash(&Json::Object(entries));
            assert!(recheck_bmc_bundle(&dir, &h, &kernel, None).is_err());
        }

        // 4. Early kernel rejection at bmc@0 in a 2-obligation bundle reports obligations_checked == 1
        let bad_drat = b"d 1 0\n";
        fs::write(dir.join("obligations/bmc_0.drat"), bad_drat).unwrap();
        let bad_sha = sha256_hex(bad_drat);
        if let Json::Object(mut entries) = orig {
            for (k, v) in &mut entries {
                if k == "obligations" {
                    if let Json::Array(arr) = v {
                        if let Json::Object(o) = &mut arr[0] {
                            for (ok, ov) in o.iter_mut() {
                                if ok == "drat_sha256" {
                                    *ov = Json::Str(bad_sha.clone());
                                } else if ok == "drat_bytes" {
                                    *ov = Json::Int(bad_drat.len() as i64);
                                }
                            }
                        }
                    }
                }
            }
            let h = rehash(&Json::Object(entries));
            let res = recheck_bmc_bundle(&dir, &h, &kernel, None).unwrap();
            assert_eq!(res.status, "REJECTED");
            assert_eq!(res.obligation_count, 2);
            assert_eq!(res.obligations_checked, 1);
            assert_eq!(res.drat_checked_obligations, 0);
            assert_eq!(res.rejected_obligations, 1);
            assert_eq!(res.rejected_id.as_deref(), Some("bmc@0"));
        }

        let _ = fs::remove_dir_all(&dir);
    }
}

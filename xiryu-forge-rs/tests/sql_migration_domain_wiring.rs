//! Integration & parity tests for Issue #425 Phase C: native Tier 2 `sql_migration` (`.sqlm`)
//! wired into `default_verified_domain_registry()` across all 8 unified CLI commands (`check`,
//! `meta`, `refine`, `diff`, `structure`, `capability`, `ambiguity`, `conformance`), plus
//! `prove --domain sql_migration` rejection (exit 2) and Python-free execution.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

use xiryu_forge_rs::json::{parse_json, Json};
use xiryu_forge_rs::verified_domain_spec::{
    NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE, NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY,
    NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION, NATIVE_DOMAIN_SURFACE,
};

static TMP_SEQ: AtomicUsize = AtomicUsize::new(0);

struct TempDir(PathBuf);

impl TempDir {
    fn new(prefix: &str) -> Self {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("{prefix}-{}-{seq}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }

    fn write(&self, name: &str, body: &str) -> PathBuf {
        let p = self.0.join(name);
        std::fs::write(&p, body).expect("write temp file");
        p
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn repo_root() -> &'static Path {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root")
}

fn xiryu_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_xiryu"))
}

fn resolve_cadical() -> PathBuf {
    if let Ok(p) = xiryu_forge_rs::cli::tools::find_cadical() {
        return p;
    }
    if let Ok(home) = std::env::var("HOME") {
        let p = PathBuf::from(home).join(format!(
            ".local/bin/cadical{}",
            std::env::consts::EXE_SUFFIX
        ));
        if p.is_file() {
            return p;
        }
    }
    panic!("cadical not found in XIRYU_CADICAL or PATH");
}

fn resolve_kernel() -> PathBuf {
    if let Ok(p) = xiryu_forge_rs::cli::tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
        return p;
    }
    let cand = repo_root().join(format!(
        "xiryu-kernel/target/release/xiryu-kernel{}",
        std::env::consts::EXE_SUFFIX
    ));
    if cand.is_file() {
        return cand;
    }
    panic!("xiryu-kernel not found in XIRYU_KERNEL or checkout");
}

fn run_xiryu(args: &[&str]) -> Output {
    let cadical = resolve_cadical();
    let kernel = resolve_kernel();
    Command::new(xiryu_bin())
        .args(args)
        .current_dir(repo_root())
        .env("XIRYU_CADICAL", cadical)
        .env("XIRYU_KERNEL", kernel)
        .output()
        .expect("run xiryu binary")
}

fn run_xiryu_no_python(args: &[&str], empty_bin_dir: &Path) -> Output {
    let cadical = resolve_cadical();
    let kernel = resolve_kernel();
    Command::new(xiryu_bin())
        .args(args)
        .current_dir(repo_root())
        .env("PATH", empty_bin_dir)
        .env("XIRYU_CADICAL", cadical)
        .env("XIRYU_KERNEL", kernel)
        .env("XIRYU_TT", "/nonexistent/xiryu-tt")
        .output()
        .expect("run xiryu binary without python")
}

fn collect_sqlm(dir: &Path) -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .expect("read dir")
        .filter_map(|e| e.ok().map(|ent| ent.path()))
        .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("sqlm"))
        .collect();
    files.sort();
    files
}

fn expected_exit(status: &str) -> i32 {
    match status {
        "VERIFIED" => 0,
        "VIOLATION" => 1,
        "VACUOUS" | "INCONCLUSIVE" => 3,
        "REJECTED" => 4,
        _ => 2,
    }
}

#[test]
fn all_shipped_sqlm_examples_pass_native_check_parity_and_tier2_evidence() {
    let repo = repo_root();
    let manifest_raw =
        std::fs::read_to_string(repo.join("domains/sql_migration/examples/manifest.json"))
            .expect("read manifest.json");
    let manifest = parse_json(&manifest_raw).expect("parse manifest.json");
    let mut expected_map: BTreeMap<String, String> = BTreeMap::new();
    if let Json::Object(entries) = manifest {
        for (fname, val) in entries {
            if let Some(exp) = val.get("expected").and_then(Json::as_str) {
                expected_map.insert(fname, exp.to_string());
            }
        }
    }

    let mut cases: Vec<(PathBuf, String)> = Vec::new();
    for path in collect_sqlm(&repo.join("domains/sql_migration/examples")) {
        let fname = path.file_name().unwrap().to_string_lossy().into_owned();
        let exp = expected_map
            .get(&fname)
            .unwrap_or_else(|| panic!("missing manifest entry for {fname}"))
            .clone();
        cases.push((path, exp));
    }
    for path in collect_sqlm(&repo.join("examples/db")) {
        let fname = path.file_name().unwrap().to_string_lossy().into_owned();
        let exp = if fname.contains("_safe") {
            "VERIFIED"
        } else if fname.contains("_unsafe") {
            "VIOLATION"
        } else {
            panic!("unexpected examples/db filename: {fname}");
        };
        cases.push((path, exp.to_string()));
    }
    assert!(
        cases.len() >= 35,
        "expected all shipped .sqlm examples, got {}",
        cases.len()
    );

    for (path, exp_status) in &cases {
        let path_s = path.to_string_lossy().into_owned();
        let out = run_xiryu(&[
            "check",
            "--domain",
            "sql_migration",
            "--json",
            "--evidence",
            &path_s,
        ]);
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(
            out.status.code(),
            Some(expected_exit(exp_status)),
            "{path_s}: stdout={stdout}\nstderr={stderr}"
        );
        let json_line = stdout
            .lines()
            .find(|l| l.starts_with('{'))
            .unwrap_or_else(|| panic!("{path_s}: missing JSON line\nstdout={stdout}"));
        let doc = parse_json(json_line).expect("parse check json");
        assert_eq!(doc.get("domain").and_then(Json::as_str), Some("sql_migration"));
        let rec = doc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("first result record");
        assert_eq!(
            rec.get("status").and_then(Json::as_str),
            Some(exp_status.as_str()),
            "{path_s}: status mismatch"
        );
        let assurance = rec.get("assurance").and_then(Json::as_str).unwrap_or("");
        assert!(
            assurance == NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE
                || assurance == NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY,
            "{path_s}: unexpected assurance {assurance:?}"
        );
        let unmodeled = rec.get("unmodeled").and_then(Json::as_str).unwrap_or("");
        assert!(
            unmodeled.contains("residual correlated-misreading risk"),
            "{path_s}: missing correlated-misreading disclosure in {unmodeled:?}"
        );

        let ev = rec.get("evidence").expect("evidence object");
        assert_eq!(
            ev.get("surface").and_then(Json::as_str),
            Some(NATIVE_DOMAIN_SURFACE),
            "{path_s}"
        );
        assert!(
            ev.get("external_frontend").is_none(),
            "{path_s}: Tier 2 must not emit external_frontend"
        );
        let tv_stage = ev
            .get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .expect("dsfl_translation stage");
        assert_eq!(
            tv_stage.get("tv_status").and_then(Json::as_str),
            Some("PASS"),
            "{path_s}: direct 1-step DRAT TV did not pass"
        );
        assert!(
            tv_stage
                .get("obligations_checked")
                .and_then(Json::as_i64)
                .is_some_and(|n| n > 0),
            "{path_s}: expected >0 TV obligations"
        );
        let nd = ev.get("native_domain").expect("native_domain object");
        assert_eq!(nd.get("present").and_then(Json::as_bool), Some(true), "{path_s}");
        assert_eq!(nd.get("domain").and_then(Json::as_str), Some("sql_migration"), "{path_s}");
        assert_eq!(nd.get("direct_tv").and_then(Json::as_bool), Some(true), "{path_s}");
        assert_eq!(nd.get("shared_frontend").and_then(Json::as_bool), Some(false), "{path_s}");
        assert_eq!(
            nd.get("correlated_misreading_disclosed").and_then(Json::as_bool),
            Some(true),
            "{path_s}"
        );
        assert!(
            ev.get("assumptions")
                .and_then(Json::as_array)
                .is_some_and(|arr| arr
                    .iter()
                    .any(|v| v.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION))),
            "{path_s}: missing correlated-misreading assumption"
        );
        if exp_status == "VERIFIED" {
            assert_eq!(
                ev.get("kernel_certified").and_then(Json::as_bool),
                Some(true),
                "{path_s}: expected kernel_certified=true on {exp_status}"
            );
        }
    }
}

#[test]
fn check_auto_lookup_emit_xry_compat_flags_and_invalid_sqlm() {
    let dir = TempDir::new("xiryu-425-flags");
    let xry_out = dir.0.join("out.xry");
    let xry_out_s = xry_out.to_string_lossy().into_owned();

    // Auto-lookup by .sqlm extension without --domain + --emit-xry + compat notes.
    let out = run_xiryu(&[
        "check",
        "--no-cache",
        "--reference-memory",
        "512",
        "--emit-xry",
        &xry_out_s,
        "examples/db/expand_contract_safe.sqlm",
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("[xiryu] Result: VERIFIED"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");
    assert!(stderr.contains("--no-cache has no effect on native verified domains"), "{stderr}");
    assert!(
        stderr.contains("--reference-memory is ignored for in-process native domain explicit search"),
        "{stderr}"
    );
    assert!(xry_out.is_file());

    // Invalid .sqlm fails closed with SPEC ERROR (exit 2).
    let bad = dir.write("bad.sqlm", "dialect bogus\ntable t { col id pk }\n");
    let bad_s = bad.to_string_lossy().into_owned();
    let out = run_xiryu(&["check", "--domain", "sql_migration", &bad_s]);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stderr={stderr}");
    assert!(stderr.contains("SPEC ERROR"), "{stderr}");
}

#[test]
fn meta_runs_domain_mutants_and_filters_synthetic_by_default() {
    let dir = TempDir::new("xiryu-425-meta");

    // 1. expand_contract_safe.sqlm: user flag-drop mutants (`concurrently`, `not_valid`) killed.
    let out = run_xiryu(&[
        "meta",
        "--domain",
        "sql_migration",
        "examples/db/expand_contract_safe.sqlm",
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("drop_concurrently"), "{stdout}");
    assert!(stdout.contains("drop_not_valid"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 2. Spec with releases & no explicit horizon (so adding `allow_rollback` stays within horizon)
    //    emits synthetic `enable_allow_rollback` mutant filtered by default.
    let synth_sqlm = dir.write(
        "mysql_synth.sqlm",
        "\
dialect mysql
table accounts {
  col id pk
  col code nullable
}
release v1 {
  reads: [accounts.id]
  writes: [accounts.id, accounts.code]
}
migration {
  backfill accounts.code
  set_not_null accounts.code lock_none
  create_index accounts.code unique lock_none
}
check read_write_safety, backfill_safety, zero_downtime_lock
",
    );
    let synth_s = synth_sqlm.to_string_lossy().into_owned();
    let default_json = dir.0.join("meta_default.json");
    let default_json_s = default_json.to_string_lossy().into_owned();
    let out = run_xiryu(&[
        "meta",
        "--domain",
        "sql_migration",
        "--json-out",
        &default_json_s,
        &synth_s,
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    let rep = parse_json(&std::fs::read_to_string(&default_json).unwrap()).unwrap();
    assert_eq!(rep.get("surface").and_then(Json::as_str), Some(NATIVE_DOMAIN_SURFACE));
    assert!(
        rep.get("filtered_synthetic")
            .and_then(Json::as_i64)
            .is_some_and(|n| n >= 1),
        "expected synthetic mutant filtered by default: {rep:?}"
    );
    let muts = rep.get("mutants").and_then(Json::as_array).unwrap();
    assert!(
        muts.iter()
            .all(|m| m.get("role").and_then(Json::as_str) != Some("synthetic")),
        "synthetic mutant leaked into default meta run"
    );

    let inc_json = dir.0.join("meta_inc.json");
    let inc_json_s = inc_json.to_string_lossy().into_owned();
    let out = run_xiryu(&[
        "meta",
        "--domain",
        "sql_migration",
        "--include-synthetic",
        "--json-out",
        &inc_json_s,
        &synth_s,
    ]);
    let rep_inc = parse_json(&std::fs::read_to_string(&inc_json).unwrap()).unwrap();
    assert_eq!(rep_inc.get("filtered_synthetic").and_then(Json::as_i64), Some(0));
    let inc_muts = rep_inc.get("mutants").and_then(Json::as_array).unwrap();
    assert!(
        inc_muts.len() > muts.len(),
        "expected --include-synthetic to restore synthetic mutant (code={:?})",
        out.status.code()
    );
    assert!(
        inc_muts
            .iter()
            .any(|m| m.get("role").and_then(Json::as_str) == Some("synthetic")),
        "expected synthetic mutant present under --include-synthetic"
    );
}

const TINY_SQLM: &str = "\
dialect postgres
table t {
  col id pk
}
migration {
  add_column t.x nullable
}
";

const TINY_MAP: &str = "\
migration.pc := migration.pc
policy.read_write_safety := policy.read_write_safety
policy.backfill_safety := policy.backfill_safety
policy.zero_downtime_lock := policy.zero_downtime_lock
policy.fk_integrity := policy.fk_integrity
policy.soft_delete_integrity := policy.soft_delete_integrity
t.id.exists := t.id.exists
t.id.not_null := t.id.not_null
t.id.has_default := t.id.has_default
t.id.unique := t.id.unique
t.id.has_null := t.id.has_null
t.id.check_not_null := t.id.check_not_null
t.id.check_valid := t.id.check_valid
t.x.exists := t.x.exists
t.x.not_null := t.x.not_null
t.x.has_default := t.x.has_default
t.x.unique := t.x.unique
t.x.has_null := t.x.has_null
t.x.check_not_null := t.x.check_not_null
t.x.check_valid := t.x.check_valid
";

const TINY_OBS_TOML: &str = r#"schema = "xiryu-obs/v1"
[map]
"migration.pc" = "$.pc"
"policy.read_write_safety" = "$.rw"
"policy.backfill_safety" = "$.bf"
"policy.zero_downtime_lock" = "$.lk"
"policy.fk_integrity" = "$.fk"
"policy.soft_delete_integrity" = "$.sd"
"t.id.exists" = "$.id_ex"
"t.id.not_null" = "$.id_nn"
"t.id.has_default" = "$.id_def"
"t.id.unique" = "$.id_uq"
"t.id.has_null" = "$.id_null"
"t.id.check_not_null" = "$.id_chknn"
"t.id.check_valid" = "$.id_chkval"
"t.x.exists" = "$.x_ex"
"t.x.not_null" = "$.x_nn"
"t.x.has_default" = "$.x_def"
"t.x.unique" = "$.x_uq"
"t.x.has_null" = "$.x_null"
"t.x.check_not_null" = "$.x_chknn"
"t.x.check_valid" = "$.x_chkval"
"#;

#[cfg(unix)]
const TINY_MOCK_SH: &str = r#"#!/bin/sh
pc=0
x_ex=false
x_null=false
emit_state() {
  printf '{"pc":%s,"rw":false,"bf":false,"lk":false,"fk":false,"sd":false,"id_ex":true,"id_nn":true,"id_def":false,"id_uq":true,"id_null":false,"id_chknn":false,"id_chkval":false,"x_ex":%s,"x_nn":false,"x_def":false,"x_uq":false,"x_null":%s,"x_chknn":false,"x_chkval":false}' "$pc" "$x_ex" "$x_null"
}
while IFS= read -r line; do
  case "$line" in
    *'"handshake"'*) printf '{"protocol":"xiryu-stdio/v1","env":[],"parallel":false}\n' ;;
    *'"reset"'*) pc=0; x_ex=false; x_null=false; printf '{"state":%s}\n' "$(emit_state)" ;;
    *'"step"'*)
      if [ "$pc" = "0" ]; then
        pc=1; x_ex=true; x_null=true
        printf '{"outcome":"applied","state":%s}\n' "$(emit_state)"
      else
        printf '{"outcome":"rejected","state":%s}\n' "$(emit_state)"
      fi
      ;;
    *) printf '{"state":%s}\n' "$(emit_state)" ;;
  esac
done
"#;

#[cfg(windows)]
const TINY_MOCK_PS1: &str = r#"$pc = 0
$x_ex = 'false'
$x_null = 'false'
function Emit-State {
  '{"pc":' + $pc + ',"rw":false,"bf":false,"lk":false,"fk":false,"sd":false,"id_ex":true,"id_nn":true,"id_def":false,"id_uq":true,"id_null":false,"id_chknn":false,"id_chkval":false,"x_ex":' + $x_ex + ',"x_nn":false,"x_def":false,"x_uq":false,"x_null":' + $x_null + ',"x_chknn":false,"x_chkval":false}'
}
while ($null -ne ($line = [Console]::In.ReadLine())) {
  if ($line.Contains('"handshake"')) {
    [Console]::Out.WriteLine('{"protocol":"xiryu-stdio/v1","env":[],"parallel":false}')
  } elseif ($line.Contains('"reset"')) {
    $pc = 0; $x_ex = 'false'; $x_null = 'false'
    [Console]::Out.WriteLine('{"state":' + (Emit-State) + '}')
  } elseif ($line.Contains('"step"')) {
    if ($pc -eq 0) {
      $pc = 1; $x_ex = 'true'; $x_null = 'true'
      [Console]::Out.WriteLine('{"outcome":"applied","state":' + (Emit-State) + '}')
    } else {
      [Console]::Out.WriteLine('{"outcome":"rejected","state":' + (Emit-State) + '}')
    }
  } else {
    [Console]::Out.WriteLine('{"state":' + (Emit-State) + '}')
  }
  [Console]::Out.Flush()
}
"#;

#[test]
fn all_eight_commands_and_prove_rejection_run_without_python() {
    let dir = TempDir::new("xiryu-425-nopython");
    let empty_bin = dir.0.join("empty_bin");
    std::fs::create_dir_all(&empty_bin).expect("create empty bin");

    let tiny = dir.write("tiny.sqlm", TINY_SQLM);
    let map = dir.write("map.txt", TINY_MAP);
    let obs = dir.write("obs.toml", TINY_OBS_TOML);
    let shlex_q = |p: &Path| format!("'{}'", p.to_string_lossy().replace('\'', "'\"'\"'"));
    #[cfg(unix)]
    let mock_cmd = {
        use std::os::unix::fs::PermissionsExt;
        let mock = dir.write("mock.sh", TINY_MOCK_SH);
        let mut perms = std::fs::metadata(&mock).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&mock, perms).unwrap();
        shlex_q(&mock)
    };
    #[cfg(windows)]
    let mock_cmd = {
        let mock = dir.write("mock.ps1", TINY_MOCK_PS1);
        let sys_root = std::env::var("SystemRoot").unwrap_or_else(|_| r"C:\Windows".to_string());
        let ps_exe = PathBuf::from(sys_root)
            .join("System32")
            .join("WindowsPowerShell")
            .join("v1.0")
            .join("powershell.exe");
        format!(
            "{} -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {}",
            shlex_q(&ps_exe),
            shlex_q(&mock)
        )
    };

    let tiny_s = tiny.to_string_lossy().into_owned();
    let map_s = map.to_string_lossy().into_owned();
    let obs_s = obs.to_string_lossy().into_owned();

    // 1. check
    let out = run_xiryu_no_python(&["check", "--domain", "sql_migration", &tiny_s], &empty_bin);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "check: stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("[xiryu] Result: VERIFIED"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 2. meta (on expand_contract_safe.sqlm which has flag-drop mutants)
    let out = run_xiryu_no_python(
        &["meta", "--domain", "sql_migration", "examples/db/expand_contract_safe.sqlm"],
        &empty_bin,
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "meta: stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 3. refine
    let out = run_xiryu_no_python(
        &["refine", "--domain", "sql_migration", &tiny_s, &tiny_s, &map_s],
        &empty_bin,
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "refine: stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("REFINES"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 4. diff
    let out = run_xiryu_no_python(
        &["diff", "--domain", "sql_migration", "--json", &tiny_s, &tiny_s],
        &empty_bin,
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "diff: stdout={stdout}\nstderr={stderr}");
    let dj = parse_json(stdout.lines().find(|l| l.starts_with('{')).unwrap()).unwrap();
    assert_eq!(dj.get("status").and_then(Json::as_str), Some("MATCH"));
    assert_eq!(
        dj.get("assurance").and_then(Json::as_str),
        Some(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY)
    );
    assert!(dj
        .get("unmodeled")
        .and_then(Json::as_str)
        .is_some_and(|s| s.contains("residual correlated-misreading risk")));

    // 5. structure
    let out = run_xiryu_no_python(
        &[
            "structure",
            "--domain",
            "sql_migration",
            "--checks",
            "determinism",
            &tiny_s,
        ],
        &empty_bin,
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "structure: stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("[structure] Result: PASS"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 6. capability
    let out = run_xiryu_no_python(
        &[
            "capability",
            "--domain",
            "sql_migration",
            "--capability",
            "app_read(v1)",
            "--json",
            "examples/db/rollback_expand_only_safe.sqlm",
        ],
        &empty_bin,
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "capability: stdout={stdout}\nstderr={stderr}");
    let cj = parse_json(stdout.lines().find(|l| l.starts_with('{')).unwrap()).unwrap();
    assert_eq!(cj.get("status").and_then(Json::as_str), Some("SATISFIED"));
    assert_eq!(
        cj.get("assurance").and_then(Json::as_str),
        Some(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY)
    );
    assert!(cj
        .get("scope")
        .and_then(Json::as_str)
        .is_some_and(|s| s.contains("residual correlated-misreading risk")));

    // 7. ambiguity
    let out = run_xiryu_no_python(
        &[
            "ambiguity",
            "--domain",
            "sql_migration",
            "--input-actions",
            "mig[0]: add_column t.x",
            "--observe",
            "migration.pc",
            "--depth",
            "1",
            &tiny_s,
        ],
        &empty_bin,
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "ambiguity: stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("NO_DIVERGENCE"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 8. conformance (zero Python: POSIX /bin/sh on Unix, PowerShell on Windows)
    let out = run_xiryu_no_python(
        &[
            "conformance",
            "--domain",
            "sql_migration",
            "--timeout",
            "30",
            "--cmd",
            &mock_cmd,
            &tiny_s,
            &obs_s,
        ],
        &empty_bin,
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "conformance: stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("[conformance] Result: CONFORMS"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 9. prove --domain sql_migration must reject cleanly with exit 2 without invoking xiryu-tt.
    let out = run_xiryu_no_python(
        &["prove", "--domain", "sql_migration", "--equiv", "true", "true"],
        &empty_bin,
    );
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "prove: stderr={stderr}");
    assert!(
        stderr.contains("not supported for native domain \"sql_migration\""),
        "prove: stderr={stderr}"
    );
}

#[test]
fn check_mixed_auto_detected_sqlm_and_xry_resolves_per_file() {
    // Forward order: .sqlm first, .xry second.
    let out = run_xiryu(&[
        "check",
        "examples/db/expand_contract_safe.sqlm",
        "examples/conformance/booking.xry",
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("=== examples/db/expand_contract_safe.sqlm ==="), "{stdout}");
    assert!(stdout.contains("=== examples/conformance/booking.xry ==="), "{stdout}");
    assert!(
        stdout.contains("[xiryu] Summary: exit 0 VERIFIED: examples/db/expand_contract_safe.sqlm"),
        "{stdout}"
    );
    assert!(
        stdout.contains("[xiryu] Summary: exit 0 VERIFIED: examples/conformance/booking.xry"),
        "{stdout}"
    );

    // Reverse order: .xry first, .sqlm second.
    let rev = run_xiryu(&[
        "check",
        "examples/conformance/booking.xry",
        "examples/db/expand_contract_safe.sqlm",
    ]);
    let r_out = String::from_utf8_lossy(&rev.stdout);
    let r_err = String::from_utf8_lossy(&rev.stderr);
    assert_eq!(rev.status.code(), Some(0), "stdout={r_out}\nstderr={r_err}");
    assert!(
        r_out.contains("[xiryu] Summary: exit 0 VERIFIED: examples/conformance/booking.xry"),
        "{r_out}"
    );
    assert!(
        r_out.contains("[xiryu] Summary: exit 0 VERIFIED: examples/db/expand_contract_safe.sqlm"),
        "{r_out}"
    );

    // Mixed batch under --json fails closed with exit 2 (incompatible schemas).
    let j_out = run_xiryu(&[
        "check",
        "--json",
        "examples/db/expand_contract_safe.sqlm",
        "examples/conformance/booking.xry",
    ]);
    let j_err = String::from_utf8_lossy(&j_out.stderr);
    assert_eq!(j_out.status.code(), Some(2), "stderr={j_err}");
    assert!(j_err.contains("cannot mix core .xry and auto-detected domain specs"), "{j_err}");

    // Mixed batch under --json-out removes any pre-existing stale xiryu-check/v1 or xiryu-domain-check/v1 report.
    let dir = TempDir::new("xiryu-mixed-stale-report");
    let report = dir.0.join("report.json");
    let seed_xry = run_xiryu(&[
        "check",
        "--json-out",
        report.to_str().unwrap(),
        "examples/conformance/booking.xry",
    ]);
    assert_eq!(
        seed_xry.status.code(),
        Some(0),
        "seed xry stderr={}",
        String::from_utf8_lossy(&seed_xry.stderr)
    );
    assert!(report.exists(), "expected seeded xiryu-check/v1 report");

    let mixed_out = run_xiryu(&[
        "check",
        "--json-out",
        report.to_str().unwrap(),
        "examples/db/expand_contract_safe.sqlm",
        "examples/conformance/booking.xry",
    ]);
    let mixed_err = String::from_utf8_lossy(&mixed_out.stderr);
    assert_eq!(mixed_out.status.code(), Some(2), "stderr={mixed_err}");
    assert!(
        mixed_err.contains("cannot mix core .xry and auto-detected domain specs"),
        "{mixed_err}"
    );
    assert!(
        !report.exists(),
        "stale xiryu-check/v1 report.json must be removed on mixed-batch refusal"
    );

    let seed_dom = run_xiryu(&[
        "check",
        "--json-out",
        report.to_str().unwrap(),
        "examples/db/expand_contract_safe.sqlm",
    ]);
    assert_eq!(
        seed_dom.status.code(),
        Some(0),
        "seed domain stderr={}",
        String::from_utf8_lossy(&seed_dom.stderr)
    );
    assert!(report.exists(), "expected seeded xiryu-domain-check/v1 report");

    let mixed_dom_out = run_xiryu(&[
        "check",
        "--json-out",
        report.to_str().unwrap(),
        "examples/db/expand_contract_safe.sqlm",
        "examples/conformance/booking.xry",
    ]);
    let mixed_dom_err = String::from_utf8_lossy(&mixed_dom_out.stderr);
    assert_eq!(mixed_dom_out.status.code(), Some(2), "stderr={mixed_dom_err}");
    assert!(
        !report.exists(),
        "stale xiryu-domain-check/v1 report.json must be removed on mixed-batch refusal"
    );
}

#[test]
fn check_homogeneous_auto_detected_sqlm_batch_allows_reference_options() {
    let out = run_xiryu(&[
        "check",
        "--require-reference",
        "examples/db/expand_contract_safe.sqlm",
        "examples/db/postgres_lock_unsafe.sqlm",
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(1), "stdout={stdout}\nstderr={stderr}");
    assert!(
        stdout.contains("=== examples/db/expand_contract_safe.sqlm ==="),
        "{stdout}"
    );
    assert!(
        stdout.contains("=== examples/db/postgres_lock_unsafe.sqlm ==="),
        "{stdout}"
    );
    assert!(stdout.contains("VERIFIED"), "{stdout}");
    assert!(stdout.contains("VIOLATION"), "{stdout}");

    // --emit-xry remains restricted to a single spec.
    let dir = TempDir::new("xiryu-homog-emit-reject");
    let emit_path = dir.0.join("out.xry");
    let emit_out = run_xiryu(&[
        "check",
        "--emit-xry",
        emit_path.to_str().unwrap(),
        "examples/db/expand_contract_safe.sqlm",
        "examples/db/postgres_lock_unsafe.sqlm",
    ]);
    let emit_err = String::from_utf8_lossy(&emit_out.stderr);
    assert_eq!(emit_out.status.code(), Some(2), "stderr={emit_err}");
    assert!(
        emit_err.contains("--emit-xry can only be used with a single spec"),
        "{emit_err}"
    );
}

#[test]
fn meta_native_verified_domain_rejects_unsupported_flags() {
    let cases: &[(&[&str], &str)] = &[
        (&["--auto-steps", "16"], "--auto-steps"),
        (&["--verify-mutants-tv"], "--verify-mutants-tv"),
        (&["--strict"], "--strict"),
        (&["--depth", "4"], "--depth"),
        (&["--no-reachability"], "--no-reachability"),
        (&["--check-properties"], "--check-properties"),
        (&["--traceability"], "--traceability"),
        (&["--check-liveness-support"], "--check-liveness-support"),
        (&["--check-reachability"], "--check-reachability"),
    ];
    for (flags, expected) in cases {
        let mut args = vec!["meta", "--domain", "sql_migration"];
        args.extend_from_slice(flags);
        args.push("examples/db/expand_contract_safe.sqlm");
        let out = run_xiryu(&args);
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(
            out.status.code(),
            Some(2),
            "flags={flags:?}: stdout={stdout}\nstderr={stderr}"
        );
        assert!(
            stderr.contains(expected) && stderr.contains("not supported with native domain \"sql_migration\""),
            "flags={flags:?}: unexpected stderr={stderr}"
        );
    }

    // --obs requires --json-out; verify it is also rejected cleanly before dispatch.
    let dir = TempDir::new("xiryu-meta-obs-reject");
    let obs_path = dir.write("obs.toml", TINY_OBS_TOML);
    let out_path = dir.0.join("report.json");
    let out = run_xiryu(&[
        "meta",
        "--domain",
        "sql_migration",
        "--obs",
        obs_path.to_str().unwrap(),
        "--json-out",
        out_path.to_str().unwrap(),
        "examples/db/expand_contract_safe.sqlm",
    ]);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stderr={stderr}");
    assert!(
        stderr.contains("--obs") && stderr.contains("not supported with native domain \"sql_migration\""),
        "unexpected stderr={stderr}"
    );
}

#[test]
fn sql_migration_violation_emits_translator_trace_not_reference_witness() {
    // Human output must not attribute translator pipeline trace to an independent reference.
    let text = run_xiryu(&[
        "check",
        "--domain",
        "sql_migration",
        "examples/db/postgres_lock_unsafe.sqlm",
    ]);
    let t_out = String::from_utf8_lossy(&text.stdout);
    let t_err = String::from_utf8_lossy(&text.stderr);
    assert_eq!(text.status.code(), Some(1), "stdout={t_out}\nstderr={t_err}");
    assert!(
        !t_out.contains("Counterexample from the independent reference"),
        "stdout:\n{t_out}"
    );
    assert!(
        t_out.contains("Translator-level .xry trace (NOT independently confirmed):"),
        "stdout:\n{t_out}"
    );

    // JSON output puts the trace under `translator_trace` with no synthetic `step` counter.
    let json = run_xiryu(&[
        "check",
        "--domain",
        "sql_migration",
        "--json",
        "examples/db/postgres_lock_unsafe.sqlm",
    ]);
    let j_out = String::from_utf8_lossy(&json.stdout);
    let j_err = String::from_utf8_lossy(&json.stderr);
    assert_eq!(json.status.code(), Some(1), "stdout={j_out}\nstderr={j_err}");
    assert!(
        !j_out.contains("Counterexample from the independent reference"),
        "stdout:\n{j_out}"
    );
    let doc = parse_json(j_out.trim()).expect("valid json");
    let rec = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(rec.get("status").and_then(Json::as_str), Some("VIOLATION"));
    assert!(rec.get("witness").is_some_and(|w| matches!(w, Json::Null)));
    let tt = rec.get("translator_trace").expect("translator_trace field");
    assert!(matches!(tt, Json::Object(_)), "translator_trace: {tt:?}");
    let init = tt.get("initial").expect("translator_trace.initial");
    assert!(
        init.get("step").is_none(),
        "synthetic step counter must not appear in translator_trace.initial: {init:?}"
    );
    if let Some(changes) = tt.get("changes").and_then(Json::as_array) {
        for ch in changes {
            assert!(
                ch.get("step").is_none(),
                "synthetic step counter must not appear in translator_trace.changes: {ch:?}"
            );
        }
    }

    // Direct API check_verified_domain_spec also keeps reference_witness empty.
    let cadical = resolve_cadical();
    let kernel = resolve_kernel();
    let cfg = xiryu_forge_rs::solver::SolverConfig {
        cadical,
        kernel,
        threads: 1,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let reg = xiryu_forge_rs::verified_domain_registry::default_verified_domain_registry();
    let src = std::fs::read_to_string(repo_root().join("examples/db/postgres_lock_unsafe.sqlm"))
        .expect("read sqlm");
    let (ok, resp, code) = xiryu_forge_rs::verified_domain_registry::check_verified_domain_spec(
        &cfg,
        &reg,
        "sql_migration",
        &src,
        "postgres_lock_unsafe.sqlm",
        None,
        xiryu_forge_rs::verified_domain_registry::default_max_states(),
        None,
        false,
        false,
        false,
    );
    assert!(ok && code == 1, "resp={resp:?}");
    let rw = resp
        .get("reference_witness")
        .and_then(Json::as_array)
        .expect("reference_witness array");
    assert!(rw.is_empty(), "reference_witness must be empty: {rw:?}");
    let rows = resp
        .get("translator_trace")
        .and_then(Json::as_array)
        .expect("translator_trace array");
    assert!(!rows.is_empty(), "translator_trace must be populated");
    assert!(
        rows[0].get("step").is_none(),
        "synthetic step counter must not appear: {:?}",
        rows[0]
    );
}

#[test]
fn sql_migration_emit_xry_suppressed_on_require_reference_truncation() {
    let dir = TempDir::new("xiryu-sqlm-emit-trunc");
    let emit_path = dir.0.join("out.xry");
    let out = run_xiryu(&[
        "check",
        "--domain",
        "sql_migration",
        "--reference-timeout",
        "0",
        "--require-reference",
        "--emit-xry",
        emit_path.to_str().unwrap(),
        "examples/db/expand_contract_safe.sqlm",
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(3), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("[xiryu] Result: INCONCLUSIVE"), "stdout={stdout}");
    assert!(
        !emit_path.exists(),
        "out.xry must not be created when explicit exploration truncates under --require-reference"
    );

    // Direct API check with max_states=0 must return INCONCLUSIVE (exit 3) and omit `xry`.
    let cadical = resolve_cadical();
    let kernel = resolve_kernel();
    let cfg = xiryu_forge_rs::solver::SolverConfig {
        cadical,
        kernel,
        threads: 1,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let reg = xiryu_forge_rs::verified_domain_registry::default_verified_domain_registry();
    let src = std::fs::read_to_string(repo_root().join("examples/db/expand_contract_safe.sqlm"))
        .expect("read sqlm");
    let (ok, resp, code) = xiryu_forge_rs::verified_domain_registry::check_verified_domain_spec(
        &cfg,
        &reg,
        "sql_migration",
        &src,
        "expand_contract_safe.sqlm",
        None,
        0,
        None,
        true,
        true,
        false,
    );
    assert!(ok && code == 3, "resp={resp:?}");
    assert_eq!(resp.get("status").and_then(Json::as_str), Some("INCONCLUSIVE"));
    assert_eq!(resp.get("phase").and_then(Json::as_str), Some("explicit_budget"));
    assert_eq!(resp.get("assurance").and_then(Json::as_str), Some("none"));
    assert!(
        resp.get("xry").is_none(),
        "xry must be omitted on non-verdict INCONCLUSIVE status: {resp:?}"
    );
}

#[test]
fn sql_migration_parse_error_emits_failure_evidence() {
    let dir = TempDir::new("xiryu-r7-sqlm-err-ev");
    let bad = dir.write("bad.sqlm", "this is not valid sqlm syntax\n");
    let bad_s = bad.to_string_lossy().into_owned();
    let out = run_xiryu(&[
        "check",
        "--domain",
        "sql_migration",
        "--json",
        "--evidence",
        &bad_s,
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout={stdout}\nstderr={stderr}");

    let doc = parse_json(stdout.trim()).expect("valid json");
    let rec = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    let ev = rec.get("evidence").expect("failure evidence must be present");
    assert_eq!(ev.get("schema").and_then(Json::as_str), Some("xiryu-evidence/v1"));
    assert_eq!(
        ev.get("surface").and_then(Json::as_str),
        Some(NATIVE_DOMAIN_SURFACE)
    );
    assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(false));
    assert_eq!(
        ev.get("stages")
            .and_then(|s| s.get("parsing"))
            .and_then(|p| p.get("status"))
            .and_then(Json::as_str),
        Some("failed")
    );
    assert_eq!(
        ev.get("native_domain")
            .and_then(|nd| nd.get("translation_validated"))
            .and_then(Json::as_bool),
        Some(false)
    );
    assert_eq!(
        ev.get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .and_then(|t| t.get("tv_status")),
        Some(&Json::Null)
    );
    assert!(
        ev.get("spec_sha256")
            .and_then(Json::as_str)
            .is_some_and(|s| s.len() == 64),
        "expected spec_sha256: {ev:?}"
    );
}

#[test]
fn sql_migration_invalid_auto_steps_reports_unexecuted_solver_stages() {
    let spec = repo_root().join("examples/db/expand_contract_safe.sqlm");
    let spec_s = spec.to_string_lossy().into_owned();
    let out = run_xiryu(&[
        "check",
        "--domain",
        "sql_migration",
        "--auto-steps",
        "4",
        "--json",
        "--evidence",
        &spec_s,
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout={stdout}\nstderr={stderr}");

    let doc = parse_json(stdout.trim()).expect("valid json");
    let rec = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(rec.get("status").and_then(Json::as_str), Some("ERROR"));
    assert!(
        rec.get("error")
            .and_then(Json::as_str)
            .is_some_and(|s| s.contains("--auto-steps")),
        "rec={rec:?}"
    );
    let ev = rec.get("evidence").expect("evidence present");
    assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(false));
    assert_eq!(ev.get("scope_kind").and_then(Json::as_str), Some("no_verdict"));
    let stages = ev.get("stages").expect("stages present");
    assert_eq!(
        stages.get("parsing").and_then(|p| p.get("status")).and_then(Json::as_str),
        Some("executed")
    );
    assert_eq!(
        stages
            .get("dsfl_translation")
            .and_then(|t| t.get("tv_status"))
            .and_then(Json::as_str),
        Some("PASS")
    );
    assert_eq!(
        stages
            .get("cnf_encoding")
            .and_then(|c| c.get("status"))
            .and_then(Json::as_str),
        Some("not_run"),
        "invalid --auto-steps must not mark cnf_encoding executed: {ev:?}"
    );
    assert_eq!(
        stages
            .get("solver")
            .and_then(|s| s.get("status"))
            .and_then(Json::as_str),
        Some("not_run"),
        "invalid --auto-steps must not mark solver failed/executed: {ev:?}"
    );
}

#[test]
fn sql_migration_emit_xry_write_failure_emits_json_error_and_overwrites_stale_report() {
    let dir = TempDir::new("xiryu-r8-sqlm-emit-err");
    let existing_dir = dir.0.join("emit_target_dir");
    std::fs::create_dir_all(&existing_dir).expect("create dir");
    let report = dir.0.join("report.json");
    std::fs::write(&report, r#"{"schema":"xiryu-domain-check/v1","exit_code":0,"stale":true}"#)
        .expect("write stale report");

    let spec = repo_root().join("examples/db/expand_contract_safe.sqlm");
    let out = run_xiryu(&[
        "check",
        "--domain",
        "sql_migration",
        "--emit-xry",
        existing_dir.to_str().unwrap(),
        "--json",
        "--json-out",
        report.to_str().unwrap(),
        "--evidence",
        spec.to_str().unwrap(),
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout={stdout}\nstderr={stderr}");

    let report_text = std::fs::read_to_string(&report).expect("read report.json");
    for (label, text) in [("stdout", stdout.trim()), ("report.json", report_text.trim())] {
        let doc = parse_json(text).unwrap_or_else(|e| panic!("{label} invalid json ({e}): {text}"));
        assert_eq!(
            doc.get("schema").and_then(Json::as_str),
            Some("xiryu-domain-check/v1"),
            "{label}: {doc:?}"
        );
        assert_eq!(doc.get("exit_code").and_then(Json::as_i64), Some(2), "{label}: {doc:?}");
        assert!(doc.get("stale").is_none(), "{label}: stale report was not overwritten");
        let rec = doc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("one result");
        assert_eq!(rec.get("status").and_then(Json::as_str), Some("ERROR"), "{label}: {rec:?}");
        assert_eq!(rec.get("exit_code").and_then(Json::as_i64), Some(2), "{label}: {rec:?}");
        assert!(
            rec.get("error")
                .and_then(Json::as_str)
                .is_some_and(|s| s.contains("--emit-xry")),
            "{label}: {rec:?}"
        );
        let ev = rec.get("evidence").expect("evidence present");
        assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(false), "{label}: {ev:?}");
        assert_eq!(ev.get("scope_kind").and_then(Json::as_str), Some("no_verdict"), "{label}: {ev:?}");
        let assumptions: Vec<&str> = ev
            .get("assumptions")
            .and_then(Json::as_array)
            .expect("assumptions array")
            .iter()
            .filter_map(Json::as_str)
            .collect();
        assert!(
            assumptions.contains(&"emit_xry_export_failed") && assumptions.contains(&"no_verdict"),
            "{label}: {assumptions:?}"
        );
    }
}

#[test]
fn native_sql_migration_batch_prints_summary_lines() {
    let dir = TempDir::new("xiryu-r48-sqlm-batch-sum");
    let missing = dir.0.join("missing.sqlm");
    let missing_s = missing.to_string_lossy().into_owned();
    let out = run_xiryu(&[
        "check",
        "--domain",
        "sql_migration",
        "examples/db/expand_contract_safe.sqlm",
        &missing_s,
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout={stdout}\nstderr={stderr}");
    assert!(
        stdout.contains("[xiryu] Summary: exit 0 VERIFIED: examples/db/expand_contract_safe.sqlm"),
        "missing VERIFIED summary line:\n{stdout}"
    );
    assert!(
        stdout.contains(&format!("[xiryu] Summary: exit 2 ERROR: {missing_s}")),
        "missing ERROR summary line:\n{stdout}"
    );
}

#[test]
fn sql_migration_diff_reports_written_vars_when_modified_empty() {
    let dir = TempDir::new("xiryu-r51-sqlm-diff-vars");
    let old_sqlm = dir.write(
        "old.sqlm",
        "\
dialect postgres
table t {
  col id pk
}
migration {
  add_column t.x nullable
  add_column t.y nullable
}
",
    );
    let new_sqlm = dir.write(
        "new.sqlm",
        "\
dialect postgres
table t {
  col id pk
}
migration {
  add_column t.x not_null
  add_column t.y not_null
}
",
    );
    let out = run_xiryu(&[
        "diff",
        "--domain",
        "sql_migration",
        "--json",
        old_sqlm.to_str().unwrap(),
        new_sqlm.to_str().unwrap(),
    ]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        matches!(out.status.code(), Some(0 | 1)),
        "unexpected exit {:?}\nstdout={stdout}\nstderr={stderr}",
        out.status.code()
    );
    let doc = parse_json(stdout.trim())
        .unwrap_or_else(|e| panic!("invalid json ({e}):\nstdout={stdout}\nstderr={stderr}"));
    let affected_actions: Vec<&str> = doc
        .get("affected_actions")
        .and_then(Json::as_array)
        .expect("affected_actions array")
        .iter()
        .filter_map(Json::as_str)
        .collect();
    assert!(
        affected_actions.len() >= 2,
        "expected both changed add_column actions in affected_actions, got {affected_actions:?}\nstdout={stdout}"
    );
    let affected_vars: Vec<&str> = doc
        .get("affected_vars")
        .and_then(Json::as_array)
        .expect("affected_vars array")
        .iter()
        .filter_map(Json::as_str)
        .collect();
    assert!(
        affected_vars.contains(&"t.x.not_null") && affected_vars.contains(&"t.y.not_null"),
        "expected both t.x.not_null and t.y.not_null in affected_vars, got {affected_vars:?}\nstdout={stdout}"
    );
}

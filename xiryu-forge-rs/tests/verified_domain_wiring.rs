//! Integration / E2E tests for Issue #423 Phase C host wiring:
//! - Test-only Tier 2 `VerifiedDomain` exercised through ALL 8 supported CLI commands
//!   (`check`, `meta`, `refine`, `diff`, `structure`, `capability`, `ambiguity`, `conformance`)
//!   via `run_xiryu_args_with_registry`.
//! - Verifies Tier 2 `Assurance` / `Scope` / `unmodeled` disclosure (including residual Path A/B
//!   correlated-misreading risk), `surface: "native_verified_domain"`, `native_domain`, no Tier 1
//!   `external_frontend`, and `kernel_certified: true` on checked TV + DRAT proof.
//! - Verifies extension-based auto-lookup (without `--domain`).
//! - Verifies `prove --domain <verified_domain>` rejects cleanly with exit 2 (without `xiryu-tt`).
//! - Verifies fault-injected Path A miscompilation fails closed with `DOMAIN MISMATCH` (exit 2).
//! - Verifies Tier 1 + Tier 2 `TierConflict` fails closed (exit 2).
//! - Verifies invalid `SequenceDef` fails closed with `SPEC ERROR` (exit 2) via `emit_xry_checked`.
//! - Verifies `default_verified_domain_registry()` registers built-in `sql_migration` (`.sqlm`).

use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::sequence_spec::{SequenceDef, SequenceOriginMeta, SequenceStepDef};
use xiryu_decl_ir::BoolExpr;
use xiryu_forge_rs::cli::run_xiryu_args_with_registry;
use xiryu_forge_rs::cnf::{DeclKind, Mode, Val};
use xiryu_forge_rs::json::{parse_json, Json};
use xiryu_forge_rs::meta_origin_spec::MetaRole;
use xiryu_forge_rs::solver::SolverConfig;
use xiryu_forge_rs::tv::{BExpr, BSemantics, BTransition, BVar};
use xiryu_forge_rs::verified_domain_impl::DefaultVerifiedDomainRegistry;
use xiryu_forge_rs::verified_domain_registry::{
    default_verified_domain_registry, load_verified_domain_model,
};
use xiryu_forge_rs::verified_domain_spec::{
    DomainActionName, DomainMetaGroup, DomainMutant, DomainNames, DomainOriginEntry,
    DomainVarName, LoweredDomainBundle, VerifiedDomain, VerifiedDomainCommand,
    VerifiedDomainError, VerifiedDomainRegistry, NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE,
    NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY, NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION,
    NATIVE_DOMAIN_SURFACE,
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

struct WiringDomain {
    name: &'static str,
    exts: &'static [&'static str],
    fault_drop_effect: bool,
    tier1_origin_in_entry: bool,
    tier1_origin_in_dsl: bool,
    inject_bad_sequence: bool,
    dsl_annotation: Option<&'static str>,
}

impl WiringDomain {
    fn ok() -> Self {
        Self {
            name: "wiring_sm",
            exts: &[".wsm"],
            fault_drop_effect: false,
            tier1_origin_in_entry: false,
            tier1_origin_in_dsl: false,
            inject_bad_sequence: false,
            dsl_annotation: None,
        }
    }
}

fn parse_wiring_src(source: &str) -> Result<(&'static str, usize, bool), String> {
    let mut mode: Option<&'static str> = None;
    let mut steps: Option<usize> = None;
    let mut sets_ok: Option<bool> = None;
    for raw in source.lines() {
        let line = raw.trim();
        if line.is_empty() {
            continue;
        }
        if line == "mode bmc" {
            mode = Some("bmc");
        } else if line == "mode induction" {
            mode = Some("induction");
        } else if let Some(rest) = line.strip_prefix("steps ") {
            steps = Some(rest.trim().parse::<usize>().map_err(|_| "bad steps")?);
        } else if line == "toggle ok" {
            sets_ok = Some(true);
        } else if line == "skip ok" {
            sets_ok = Some(false);
        } else {
            return Err(format!("unexpected directive: {line}"));
        }
    }
    Ok((
        mode.ok_or("missing mode")?,
        steps.ok_or("missing steps")?,
        sets_ok.ok_or("missing toggle/skip")?,
    ))
}

impl VerifiedDomain for WiringDomain {
    fn name(&self) -> &'static str {
        self.name
    }

    fn description(&self) -> &'static str {
        "Test-only Tier 2 verified domain for #423 Phase C E2E wiring"
    }

    fn extensions(&self) -> &'static [&'static str] {
        self.exts
    }

    fn lower_to_decl(
        &self,
        source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let (mode, steps, sets_ok) =
            parse_wiring_src(source).map_err(|detail| VerifiedDomainError::Spec {
                domain: self.name.to_string(),
                detail,
            })?;
        let effective_ok = if self.fault_drop_effect {
            false
        } else {
            sets_ok
        };
        let effect = if effective_ok { "set ok" } else { "" };
        let header = if self.tier1_origin_in_dsl {
            "#: x.frontend.origin: sneaky/1.0\n"
        } else {
            ""
        };
        let annot = self
            .dsl_annotation
            .map(|line| format!("{line}\n"))
            .unwrap_or_default();
        let dsl = format!(
            "{header}mode {mode}\nsteps {steps}\nstates s0, s1\ninitial s0\nflags ok\n{annot}transition go: s0 -> s1 {effect}\ninvariant state != s1 or ok\n"
        );
        let schema = load_declarative_schema_from_source("state_machine", None, None).map_err(
            |e| VerifiedDomainError::Schema {
                domain: self.name.to_string(),
                detail: e.message,
            },
        )?;
        let mut decl = parse_declarative_spec(
            &schema,
            &dsl,
            &ParseOptions {
                source_name: Some(source_name),
                ..Default::default()
            },
        )
        .map_err(|e| VerifiedDomainError::Spec {
            domain: self.name.to_string(),
            detail: e.message,
        })?;
        if self.inject_bad_sequence {
            // Duplicate step label or empty steps triggers `emit_xry_checked` failure (exit 2).
            decl.sequences.push(SequenceDef {
                name: "bad_seq".to_string(),
                steps: vec![SequenceStepDef {
                    label: "orphan".to_string(),
                    guard: BoolExpr::Const(true),
                    effect: BoolExpr::Const(true),
                    modified: vec!["nonexistent_var".to_string()],
                    sym_writes: Vec::new(),
                    origin: SequenceOriginMeta::default(),
                }],
                origin: SequenceOriginMeta::default(),
            });
        }
        Ok(LoweredDomainBundle {
            decl,
            annotated_dsl: Some(dsl),
            domain_names: DomainNames {
                vars: vec![
                    DomainVarName {
                        xry_name: "wf_state".to_string(),
                        display_name: "state".to_string(),
                        value_labels: vec![
                            ("st_s0".to_string(), "s0".to_string()),
                            ("st_s1".to_string(), "s1".to_string()),
                        ],
                    },
                    DomainVarName {
                        xry_name: "flg_ok".to_string(),
                        display_name: "ok".to_string(),
                        value_labels: Vec::new(),
                    },
                ],
                actions: vec![DomainActionName {
                    xry_name: "act_go".to_string(),
                    display_name: "go".to_string(),
                    group: Some("wiring:go".to_string()),
                    src: vec![format!("{source_name}:3")],
                }],
            },
            meta_groups: vec![DomainMetaGroup {
                group_id: "wiring:go".to_string(),
                role: MetaRole::User,
                src: vec![format!("{source_name}:3")],
                members: vec!["act_go".to_string()],
            }],
            origin_entries: vec![DomainOriginEntry {
                target_name: "act_go".to_string(),
                role: MetaRole::User,
                group: Some("wiring:go".to_string()),
                frontend_origin: if self.tier1_origin_in_entry {
                    Some("sneaky/1.0".to_string())
                } else {
                    None
                },
                src: vec![format!("{source_name}:3")],
            }],
            source_name: source_name.to_string(),
        })
    }

    fn build_reference_semantics(
        &self,
        source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        // Independent line scanner (zero helpers shared with Path A).
        let mut mode = None;
        let mut horizon = None;
        let mut sets_ok = None;
        for line in source.split('\n').map(str::trim).filter(|l| !l.is_empty()) {
            if line == "mode bmc" {
                mode = Some(Mode::Bmc);
            } else if line == "mode induction" {
                mode = Some(Mode::Induction);
            } else if let Some(n) = line.strip_prefix("steps ") {
                horizon = Some(
                    n.trim()
                        .parse::<usize>()
                        .map_err(|_| VerifiedDomainError::Spec {
                            domain: self.name.to_string(),
                            detail: "bad horizon".to_string(),
                        })?,
                );
            } else if line == "toggle ok" {
                sets_ok = Some(true);
            } else if line == "skip ok" {
                sets_ok = Some(false);
            } else {
                return Err(VerifiedDomainError::Spec {
                    domain: self.name.to_string(),
                    detail: format!("unknown token: {line}"),
                });
            }
        }
        let mode = mode.ok_or_else(|| VerifiedDomainError::Spec {
            domain: self.name.to_string(),
            detail: "missing mode".to_string(),
        })?;
        let horizon = horizon.ok_or_else(|| VerifiedDomainError::Spec {
            domain: self.name.to_string(),
            detail: "missing horizon".to_string(),
        })?;
        let sets_ok = sets_ok.ok_or_else(|| VerifiedDomainError::Spec {
            domain: self.name.to_string(),
            detail: "missing toggle/skip".to_string(),
        })?;

        let vars = vec![
            BVar {
                name: "wf_state".to_string(),
                kind: DeclKind::Enum,
                values: vec![Val::Enum("st_s0".to_string()), Val::Enum("st_s1".to_string())],
            },
            BVar {
                name: "flg_ok".to_string(),
                kind: DeclKind::Bool,
                values: vec![Val::Bool(true), Val::Bool(false)],
            },
        ];
        // var 0: 0 = st_s0, 1 = st_s1
        // var 1: 0 = true,  1 = false
        let init = BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Cur(1, 1)]);
        let bad = BExpr::And(vec![BExpr::Cur(0, 1), BExpr::Cur(1, 1)]);
        let preserve = |var_idx: usize| -> BExpr {
            BExpr::Or(vec![
                BExpr::And(vec![BExpr::Cur(var_idx, 0), BExpr::Next(var_idx, 0)]),
                BExpr::And(vec![BExpr::Cur(var_idx, 1), BExpr::Next(var_idx, 1)]),
            ])
        };
        let ok_next = if sets_ok {
            BExpr::Next(1, 0)
        } else {
            preserve(1)
        };
        let go_rel = BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Next(0, 1), ok_next]);
        Ok(BSemantics {
            mode,
            horizon,
            vars,
            init,
            assume: BExpr::Const(true),
            bad,
            transitions: vec![BTransition {
                name: "act_go".to_string(),
                label: "go".to_string(),
                rel: go_rel,
            }],
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            justices: Vec::new(),
            compassions: Vec::new(),
        })
    }

    fn domain_mutants(
        &self,
        _source: &str,
        source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        Ok(vec![
            DomainMutant {
                id: "m_drop_ok".to_string(),
                kind: "drop_effect".to_string(),
                label: "drop ok effect on go".to_string(),
                role: MetaRole::User,
                group: Some("wiring:go".to_string()),
                src: vec![format!("{source_name}:3")],
                mutated_source: "mode bmc\nsteps 1\nskip ok\n".to_string(),
            },
            DomainMutant {
                id: "m_synth_noop".to_string(),
                kind: "synthetic_guard".to_string(),
                label: "synthetic internal mutant".to_string(),
                role: MetaRole::Synthetic,
                group: Some("wiring:synth".to_string()),
                src: vec![format!("{source_name}:1")],
                mutated_source: "mode bmc\nsteps 1\ntoggle ok\n".to_string(),
            },
        ])
    }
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
    let cand = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root")
        .join(format!(
            "xiryu-kernel/target/release/xiryu-kernel{}",
            std::env::consts::EXE_SUFFIX
        ));
    if cand.is_file() {
        return cand;
    }
    panic!("xiryu-kernel not found in XIRYU_KERNEL or checkout");
}

fn ensure_env() -> (PathBuf, PathBuf) {
    (resolve_cadical(), resolve_kernel())
}

fn run_child(mode: &str, args: &[String]) -> Output {
    let (cadical, kernel) = ensure_env();
    let exe = std::env::current_exe().expect("current_exe");
    Command::new(exe)
        .arg("--exact")
        .arg("child_dispatch_entry")
        .arg("--nocapture")
        .env("XIRYU_WIRING_CHILD", "1")
        .env("XIRYU_WIRING_MODE", mode)
        .env("XIRYU_WIRING_ARGS", args.join("\x1f"))
        .env("XIRYU_CADICAL", cadical)
        .env("XIRYU_KERNEL", kernel)
        .output()
        .expect("spawn child test runner")
}

fn build_registry(mode: &str) -> DefaultVerifiedDomainRegistry {
    let mut reg = DefaultVerifiedDomainRegistry::default();
    match mode {
        "ok" => reg.register(Box::new(WiringDomain::ok())).expect("register wiring domain"),
        "fault_a" => reg
            .register(Box::new(WiringDomain {
                fault_drop_effect: true,
                ..WiringDomain::ok()
            }))
            .expect("register wiring domain"),
        "tier1_entry" => reg
            .register(Box::new(WiringDomain {
                tier1_origin_in_entry: true,
                ..WiringDomain::ok()
            }))
            .expect("register wiring domain"),
        "tier1_dsl" => reg
            .register(Box::new(WiringDomain {
                tier1_origin_in_dsl: true,
                ..WiringDomain::ok()
            }))
            .expect("register wiring domain"),
        "ltl_beyond" => reg
            .register(Box::new(BeyondBoundLtlDomain))
            .expect("register ltl beyond domain"),
        "auto_steps_ind" => reg
            .register(Box::new(AutoStepsInductionDomain))
            .expect("register auto-steps induction domain"),
        "meta_empty" => reg
            .register(Box::new(EmptyMutantsDomain {
                synthetic_only: false,
            }))
            .expect("register empty mutants domain"),
        "meta_synth_only" => reg
            .register(Box::new(EmptyMutantsDomain {
                synthetic_only: true,
            }))
            .expect("register synthetic-only mutants domain"),
        "meta_vacuous" => reg
            .register(Box::new(VacuousMetaDomain))
            .expect("register vacuous meta domain"),
        "pre_tv_path_b_reject" => reg
            .register(Box::new(PreTvDomain {
                fail_xry_parse: false,
            }))
            .expect("register pre-tv path-b domain"),
        "pre_tv_xry_reject" => reg
            .register(Box::new(PreTvDomain {
                fail_xry_parse: true,
            }))
            .expect("register pre-tv xry-parse domain"),
        _ => reg.register(Box::new(WiringDomain::ok())).expect("register wiring domain"),
    };
    reg
}

struct PreTvDomain {
    fail_xry_parse: bool,
}

impl VerifiedDomain for PreTvDomain {
    fn name(&self) -> &'static str {
        if self.fail_xry_parse {
            "pre_tv_xry_native"
        } else {
            "pre_tv_pathb_native"
        }
    }

    fn description(&self) -> &'static str {
        "Test-only Tier 2 domain failing before validate_translation_for"
    }

    fn extensions(&self) -> &'static [&'static str] {
        if self.fail_xry_parse {
            &[".ptx"]
        } else {
            &[".ptb"]
        }
    }

    fn lower_to_decl(
        &self,
        _source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let schema = load_declarative_schema_from_source("state_machine", None, None).map_err(
            |e| VerifiedDomainError::Schema {
                domain: self.name().to_string(),
                detail: e.message,
            },
        )?;
        let dsl = "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\ninvariant state != s1\n";
        let mut decl = parse_declarative_spec(
            &schema,
            dsl,
            &ParseOptions {
                source_name: Some(source_name),
                ..Default::default()
            },
        )
        .map_err(|e| VerifiedDomainError::Spec {
            domain: self.name().to_string(),
            detail: e.message,
        })?;
        if self.fail_xry_parse {
            // Valid in DeclarativeSpec, rejected by parse_xry_spec before TV runs.
            decl.decls.push(xiryu_decl_ir::VarDecl {
                domain_name: "havoc".to_string(),
                xry_name: "havoc".to_string(),
                kind: xiryu_decl_ir::VarKind::Var,
                values: xiryu_decl_ir::VarValues::Empty,
                xry_values: xiryu_decl_ir::VarValues::Empty,
                is_internal: false,
                is_container_internal: false,
                display_name: None,
            });
        }
        Ok(LoweredDomainBundle {
            decl,
            annotated_dsl: Some(dsl.to_string()),
            domain_names: DomainNames::default(),
            origin_entries: Vec::new(),
            meta_groups: Vec::new(),
            source_name: source_name.to_string(),
        })
    }

    fn build_reference_semantics(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        Err(VerifiedDomainError::Spec {
            domain: self.name().to_string(),
            detail: "intentional Path B rejection before TV".to_string(),
        })
    }
}

struct EmptyMutantsDomain {
    synthetic_only: bool,
}

impl VerifiedDomain for EmptyMutantsDomain {
    fn name(&self) -> &'static str {
        "empty_meta_native"
    }

    fn description(&self) -> &'static str {
        "Test-only native domain with verified base and zero active mutants"
    }

    fn extensions(&self) -> &'static [&'static str] {
        &[".em"]
    }

    fn lower_to_decl(
        &self,
        _source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let schema = load_declarative_schema_from_source("state_machine", None, None).map_err(
            |e| VerifiedDomainError::Schema {
                domain: self.name().to_string(),
                detail: e.message,
            },
        )?;
        let dsl = "mode bmc\nsteps 1\nstates s0, s1, bad\ninitial s0\ntransition go: s0 -> s1\ninvariant state != bad\n";
        let decl = parse_declarative_spec(
            &schema,
            dsl,
            &ParseOptions {
                source_name: Some(source_name),
                ..Default::default()
            },
        )
        .map_err(|e| VerifiedDomainError::Spec {
            domain: self.name().to_string(),
            detail: e.message,
        })?;
        Ok(LoweredDomainBundle {
            decl,
            annotated_dsl: Some(dsl.to_string()),
            domain_names: DomainNames {
                vars: vec![DomainVarName {
                    xry_name: "wf_state".to_string(),
                    display_name: "state".to_string(),
                    value_labels: vec![
                        ("st_s0".into(), "s0".into()),
                        ("st_s1".into(), "s1".into()),
                        ("st_bad".into(), "bad".into()),
                    ],
                }],
                actions: Vec::new(),
            },
            meta_groups: Vec::new(),
            origin_entries: Vec::new(),
            source_name: source_name.to_string(),
        })
    }

    fn build_reference_semantics(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        Ok(BSemantics {
            mode: Mode::Bmc,
            horizon: 1,
            vars: vec![BVar {
                name: "wf_state".to_string(),
                kind: DeclKind::Enum,
                values: vec![
                    Val::Enum("st_s0".into()),
                    Val::Enum("st_s1".into()),
                    Val::Enum("st_bad".into()),
                ],
            }],
            init: BExpr::Cur(0, 0),
            assume: BExpr::Const(true),
            bad: BExpr::Cur(0, 2),
            transitions: vec![BTransition {
                name: "act_go".to_string(),
                label: "go".to_string(),
                rel: BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Next(0, 1)]),
            }],
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            justices: Vec::new(),
            compassions: Vec::new(),
        })
    }

    fn domain_mutants(
        &self,
        _source: &str,
        source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        if !self.synthetic_only {
            return Ok(Vec::new());
        }
        Ok(vec![DomainMutant {
            id: "synth_only_m".into(),
            kind: "flag_toggle".into(),
            label: "synthetic mutant".into(),
            role: MetaRole::Synthetic,
            group: None,
            src: vec![format!("{source_name}:1")],
            mutated_source: "mutated\n".into(),
        }])
    }
}

struct VacuousMetaDomain;

impl VerifiedDomain for VacuousMetaDomain {
    fn name(&self) -> &'static str {
        "vacuous_meta_native"
    }

    fn description(&self) -> &'static str {
        "Test-only native domain whose base spec is VACUOUS"
    }

    fn extensions(&self) -> &'static [&'static str] {
        &[".vm"]
    }

    fn lower_to_decl(
        &self,
        _source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let schema = load_declarative_schema_from_source("state_machine", None, None).map_err(
            |e| VerifiedDomainError::Schema {
                domain: self.name().to_string(),
                detail: e.message,
            },
        )?;
        let dsl = "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\nassume false\ntransition go: s0 -> s1\ninvariant state != s1\n";
        let decl = parse_declarative_spec(
            &schema,
            dsl,
            &ParseOptions {
                source_name: Some(source_name),
                ..Default::default()
            },
        )
        .map_err(|e| VerifiedDomainError::Spec {
            domain: self.name().to_string(),
            detail: e.message,
        })?;
        Ok(LoweredDomainBundle {
            decl,
            annotated_dsl: Some(dsl.to_string()),
            domain_names: DomainNames {
                vars: vec![DomainVarName {
                    xry_name: "wf_state".to_string(),
                    display_name: "state".to_string(),
                    value_labels: vec![
                        ("st_s0".into(), "s0".into()),
                        ("st_s1".into(), "s1".into()),
                    ],
                }],
                actions: Vec::new(),
            },
            meta_groups: Vec::new(),
            origin_entries: Vec::new(),
            source_name: source_name.to_string(),
        })
    }

    fn build_reference_semantics(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        Ok(BSemantics {
            mode: Mode::Bmc,
            horizon: 1,
            vars: vec![BVar {
                name: "wf_state".to_string(),
                kind: DeclKind::Enum,
                values: vec![Val::Enum("st_s0".into()), Val::Enum("st_s1".into())],
            }],
            init: BExpr::Cur(0, 0),
            assume: BExpr::Const(false),
            bad: BExpr::Cur(0, 1),
            transitions: vec![BTransition {
                name: "act_go".to_string(),
                label: "go".to_string(),
                rel: BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Next(0, 1)]),
            }],
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            justices: Vec::new(),
            compassions: Vec::new(),
        })
    }

    fn domain_mutants(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        panic!("domain_mutants must not be called when base spec is not VERIFIED");
    }
}

struct BeyondBoundLtlDomain;

impl VerifiedDomain for BeyondBoundLtlDomain {
    fn name(&self) -> &'static str {
        "beyond_ltl_native"
    }

    fn description(&self) -> &'static str {
        "Test-only native bounded-LTL domain with counterexample beyond bound"
    }

    fn extensions(&self) -> &'static [&'static str] {
        &[".bltl"]
    }

    fn lower_to_decl(
        &self,
        _source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let schema_toml = r#"[domain]
name = "beyond_ltl_native"
description = "Minimal bounded-LTL state machine"
default_mode = "ltl"
allowed_modes = ["ltl", "ltl_complete"]
default_steps = 2

[limits]
max_steps = 16
max_states = 16
max_enums = 4
max_enum_values = 16
max_flags = 4
max_ints = 2
max_int_width = 8
max_roles = 1
max_users = 0
max_records = 0
max_transitions = 16

[features]
state_machine = true
initial_required = true
roles = true
users = false
flags = false
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = false
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.must_settle]
kind = "always_eventually"
params = [{ name = "from_state", type = "state" }, { name = "to_state", type = "state" }]
trigger = "state == {from_state}"
goal = "state == {to_state}"
"#;
        let tmp = TempDir::new("xiryu-bltl-schema");
        let sp = tmp.write("schema.toml", schema_toml);
        let schema = load_declarative_schema_from_source(&sp.to_string_lossy(), None, None)
            .map_err(|e| VerifiedDomainError::Schema {
                domain: self.name().to_string(),
                detail: e.message,
            })?;
        let dsl = "mode ltl\nsteps 2\nstates s0, s1, s2, bad\ninitial s0\nroles u\ntransition ok1: s0 -> s1 by u\ntransition ok_loop: s1 -> s1 by u\ntransition go2: s0 -> s2 by u\ntransition go3: s2 -> bad by u\ntransition bad_loop: bad -> bad by u\nmust_settle s0 -> s1\n";
        let decl = parse_declarative_spec(
            &schema,
            dsl,
            &ParseOptions {
                source_name: Some(source_name),
                ..Default::default()
            },
        )
        .map_err(|e| VerifiedDomainError::Spec {
            domain: self.name().to_string(),
            detail: e.message,
        })?;
        Ok(LoweredDomainBundle {
            decl,
            annotated_dsl: Some(dsl.to_string()),
            domain_names: DomainNames {
                vars: vec![DomainVarName {
                    xry_name: "wf_state".to_string(),
                    display_name: "state".to_string(),
                    value_labels: vec![
                        ("st_s0".into(), "s0".into()),
                        ("st_s1".into(), "s1".into()),
                        ("st_s2".into(), "s2".into()),
                        ("st_bad".into(), "bad".into()),
                    ],
                }],
                actions: Vec::new(),
            },
            meta_groups: Vec::new(),
            origin_entries: Vec::new(),
            source_name: source_name.to_string(),
        })
    }

    fn build_reference_semantics(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        let tr = |name: &str, label: &str, src: usize, dst: usize| BTransition {
            name: name.to_string(),
            label: label.to_string(),
            rel: BExpr::And(vec![BExpr::Cur(0, src), BExpr::Next(0, dst)]),
        };
        Ok(BSemantics {
            mode: Mode::Ltl,
            horizon: 2,
            vars: vec![BVar {
                name: "wf_state".to_string(),
                kind: DeclKind::Enum,
                values: vec![
                    Val::Enum("st_s0".into()),
                    Val::Enum("st_s1".into()),
                    Val::Enum("st_s2".into()),
                    Val::Enum("st_bad".into()),
                ],
            }],
            init: BExpr::Cur(0, 0),
            assume: BExpr::Const(true),
            bad: BExpr::Const(false),
            transitions: vec![
                tr("act_ok1", "ok1", 0, 1),
                tr("act_ok_loop", "ok_loop", 1, 1),
                tr("act_go2", "go2", 0, 2),
                tr("act_go3", "go3", 2, 3),
                tr("act_bad_loop", "bad_loop", 3, 3),
            ],
            eventuallies: Vec::new(),
            always_eventuallies: vec![(BExpr::Cur(0, 0), BExpr::Cur(0, 1))],
            justices: Vec::new(),
            compassions: Vec::new(),
        })
    }

    fn domain_mutants(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        Ok(Vec::new())
    }
}

struct AutoStepsInductionDomain;

impl VerifiedDomain for AutoStepsInductionDomain {
    fn name(&self) -> &'static str {
        "auto_steps_native"
    }

    fn description(&self) -> &'static str {
        "Test-only native induction domain for --auto-steps horizon parity"
    }

    fn extensions(&self) -> &'static [&'static str] {
        &[".aind"]
    }

    fn lower_to_decl(
        &self,
        _source: &str,
        source_name: &str,
    ) -> Result<LoweredDomainBundle, VerifiedDomainError> {
        let schema = load_declarative_schema_from_source("state_machine", None, None).map_err(
            |e| VerifiedDomainError::Schema {
                domain: self.name().to_string(),
                detail: e.message,
            },
        )?;
        let dsl = "mode induction\nsteps 0\nstates s0, s1, bad1, bad2\ninitial s0\ntransition advance: s0 -> s1\ntransition leak: bad1 -> bad2\ninvariant state != bad2\n";
        let decl = parse_declarative_spec(
            &schema,
            dsl,
            &ParseOptions {
                source_name: Some(source_name),
                ..Default::default()
            },
        )
        .map_err(|e| VerifiedDomainError::Spec {
            domain: self.name().to_string(),
            detail: e.message,
        })?;
        Ok(LoweredDomainBundle {
            decl,
            annotated_dsl: Some(dsl.to_string()),
            domain_names: DomainNames {
                vars: vec![DomainVarName {
                    xry_name: "wf_state".to_string(),
                    display_name: "state".to_string(),
                    value_labels: vec![
                        ("st_s0".into(), "s0".into()),
                        ("st_s1".into(), "s1".into()),
                        ("st_bad1".into(), "bad1".into()),
                        ("st_bad2".into(), "bad2".into()),
                    ],
                }],
                actions: Vec::new(),
            },
            meta_groups: Vec::new(),
            origin_entries: Vec::new(),
            source_name: source_name.to_string(),
        })
    }

    fn build_reference_semantics(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<BSemantics, VerifiedDomainError> {
        Ok(BSemantics {
            mode: Mode::Induction,
            horizon: 0,
            vars: vec![BVar {
                name: "wf_state".to_string(),
                kind: DeclKind::Enum,
                values: vec![
                    Val::Enum("st_s0".into()),
                    Val::Enum("st_s1".into()),
                    Val::Enum("st_bad1".into()),
                    Val::Enum("st_bad2".into()),
                ],
            }],
            init: BExpr::Cur(0, 0),
            assume: BExpr::Const(true),
            bad: BExpr::Cur(0, 3),
            transitions: vec![
                BTransition {
                    name: "act_advance".to_string(),
                    label: "advance".to_string(),
                    rel: BExpr::And(vec![BExpr::Cur(0, 0), BExpr::Next(0, 1)]),
                },
                BTransition {
                    name: "act_leak".to_string(),
                    label: "leak".to_string(),
                    rel: BExpr::And(vec![BExpr::Cur(0, 2), BExpr::Next(0, 3)]),
                },
            ],
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            justices: Vec::new(),
            compassions: Vec::new(),
        })
    }

    fn domain_mutants(
        &self,
        _source: &str,
        _source_name: &str,
    ) -> Result<Vec<DomainMutant>, VerifiedDomainError> {
        Ok(Vec::new())
    }
}

/// Child process entrypoint so we capture exact stdout, stderr, and exit code portably.
#[test]
fn child_dispatch_entry() {
    if std::env::var("XIRYU_WIRING_CHILD").ok().as_deref() != Some("1") {
        return;
    }
    let mode = std::env::var("XIRYU_WIRING_MODE").unwrap_or_else(|_| "ok".to_string());
    let raw = std::env::var("XIRYU_WIRING_ARGS").unwrap_or_default();
    let args: Vec<String> = if raw.is_empty() {
        Vec::new()
    } else {
        raw.split('\x1f').map(str::to_owned).collect()
    };
    let reg = build_registry(&mode);
    let code = run_xiryu_args_with_registry(&args, &reg);
    let status = if code == ExitCode::SUCCESS {
        0
    } else {
        // ExitCode does not expose its raw u8; re-run or map through well-known codes via our marker.
        // We use a tiny helper below so exit code matches strictly.
        let formatted = format!("{code:?}");
        if formatted.contains("1") {
            1
        } else if formatted.contains("2") {
            2
        } else if formatted.contains("3") {
            3
        } else if formatted.contains("4") {
            4
        } else {
            2
        }
    };
    std::process::exit(status);
}

#[test]
fn default_registry_registers_sql_migration() {
    let reg = default_verified_domain_registry();
    assert_eq!(
        reg.lookup_by_name("sql_migration").map(|d| d.name()),
        Some("sql_migration")
    );
    assert_eq!(
        reg.lookup_by_extension("schema.sqlm").map(|d| d.name()),
        Some("sql_migration")
    );
}

#[test]
fn invalid_sequence_fails_closed_via_emit_xry_checked() {
    let (cadical, kernel) = ensure_env();
    let cfg = SolverConfig {
        cadical,
        kernel,
        threads: 1,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };
    let mut reg = DefaultVerifiedDomainRegistry::default();
    reg.register(Box::new(WiringDomain {
        inject_bad_sequence: true,
        ..WiringDomain::ok()
    }))
    .unwrap();
    let err = load_verified_domain_model(
        &reg,
        VerifiedDomainCommand::Check,
        "wiring_sm",
        "mode bmc\nsteps 1\ntoggle ok\n",
        "bad.wsm",
        &cfg,
    )
    .expect_err("invalid SequenceDef must fail closed instead of panicking");
    assert_eq!(err.exit_code(), 2);
    assert!(matches!(err, VerifiedDomainError::Spec { .. }), "{err:?}");
}

#[test]
fn fault_injected_path_a_and_tier1_conflict_and_prove_fail_closed() {
    let dir = TempDir::new("xiryu-423-failclosed");
    let good = dir.write("good.wsm", "mode bmc\nsteps 1\ntoggle ok\n");
    let good_s = good.to_string_lossy().into_owned();

    // 1. Fault-injected Path A miscompilation -> DOMAIN MISMATCH (exit 2).
    let out = run_child(
        "fault_a",
        &["check".into(), "--domain".into(), "wiring_sm".into(), good_s.clone()],
    );
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stderr={stderr}");
    assert!(stderr.contains("DOMAIN MISMATCH"), "stderr={stderr}");

    // 2. Tier 1 origin in origin_entries -> TIER CONFLICT (exit 2).
    let out = run_child(
        "tier1_entry",
        &["check".into(), "--domain".into(), "wiring_sm".into(), good_s.clone()],
    );
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stderr={stderr}");
    assert!(stderr.contains("TIER CONFLICT"), "stderr={stderr}");

    // 3. Tier 1 origin in annotated_dsl -> TIER CONFLICT (exit 2).
    let out = run_child(
        "tier1_dsl",
        &["check".into(), "--domain".into(), "wiring_sm".into(), good_s.clone()],
    );
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stderr={stderr}");
    assert!(stderr.contains("TIER CONFLICT"), "stderr={stderr}");

    // 4. prove --domain wiring_sm rejected cleanly (exit 2) without invoking xiryu-tt.
    let out = run_child(
        "ok",
        &[
            "prove".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--equiv".into(),
            "a".into(),
            "a".into(),
        ],
    );
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stderr={stderr}");
    assert!(
        stderr.contains("not supported for native domain"),
        "stderr={stderr}"
    );
}

fn mock_conformance_script(dir: &TempDir) -> PathBuf {
    let script = dir.write(
        "impl.py",
        r#"import json, sys
state = {"wf_state": "s0", "flg_ok": False}
for line in sys.stdin:
    req = json.loads(line)
    op = req.get("op")
    if op == "handshake":
        print(json.dumps({"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}), flush=True)
    elif op == "reset":
        state = {"wf_state": "s0", "flg_ok": False}
        print(json.dumps({"state": state}), flush=True)
    elif op == "step":
        act = req.get("action")
        if act == "go" and state["wf_state"] == "s0":
            state = {"wf_state": "s1", "flg_ok": True}
            print(json.dumps({"outcome": "applied", "state": state}), flush=True)
        else:
            print(json.dumps({"outcome": "rejected", "state": state}), flush=True)
    else:
        print(json.dumps({"state": state}), flush=True)
"#,
    );
    script
}

#[test]
fn all_eight_commands_support_tier2_verified_domain() {
    let dir = TempDir::new("xiryu-423-all8");
    let good = dir.write("good.wsm", "mode bmc\nsteps 1\ntoggle ok\n");
    let good_s = good.to_string_lossy().into_owned();
    let emit_xry = dir.0.join("out.xry");
    let emit_xry_s = emit_xry.to_string_lossy().into_owned();

    // 1. check (human output + extension auto-lookup without --domain + --emit-xry).
    let out = run_child("ok", &["check".into(), "--emit-xry".into(), emit_xry_s.clone(), good_s.clone()]);
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("[xiryu] Result: VERIFIED"), "{stdout}");
    assert!(
        stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE),
        "{stdout}"
    );
    assert!(
        stdout.contains("residual correlated-misreading risk"),
        "{stdout}"
    );
    assert!(emit_xry.is_file());

    // 1b. check (--json --evidence with explicit --domain).
    let out = run_child(
        "ok",
        &[
            "check".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--json".into(),
            "--evidence".into(),
            good_s.clone(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    let doc_line = stdout.lines().find(|l| l.starts_with('{')).expect("json line");
    let doc = parse_json(doc_line).expect("valid json");
    let rec = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("result record");
    let ev = rec.get("evidence").expect("evidence object");
    assert_eq!(ev.get("surface").and_then(Json::as_str), Some(NATIVE_DOMAIN_SURFACE));
    assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(true));
    assert!(ev.get("external_frontend").is_none());
    let nd = ev.get("native_domain").expect("native_domain object");
    assert_eq!(nd.get("present").and_then(Json::as_bool), Some(true));
    assert_eq!(
        nd.get("assurance").and_then(Json::as_str),
        Some(NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE)
    );
    assert_eq!(nd.get("direct_tv").and_then(Json::as_bool), Some(true));
    assert_eq!(nd.get("shared_frontend").and_then(Json::as_bool), Some(false));
    assert_eq!(
        nd.get("correlated_misreading_disclosed").and_then(Json::as_bool),
        Some(true)
    );
    assert!(ev
        .get("assumptions")
        .and_then(Json::as_array)
        .is_some_and(|arr| arr
            .iter()
            .any(|v| v.as_str() == Some(NATIVE_DOMAIN_CORRELATED_RISK_ASSUMPTION))));

    // 2. meta (default filters out synthetic mutant; --include-synthetic includes it).
    let meta_json_path = dir.0.join("meta.json");
    let out = run_child(
        "ok",
        &[
            "meta".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--json-out".into(),
            meta_json_path.to_string_lossy().into_owned(),
            good_s.clone(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "stdout={stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "stdout={stdout}");
    let meta_j = parse_json(&std::fs::read_to_string(&meta_json_path).unwrap()).unwrap();
    assert_eq!(meta_j.get("surface").and_then(Json::as_str), Some(NATIVE_DOMAIN_SURFACE));
    assert_eq!(meta_j.get("filtered_synthetic").and_then(Json::as_i64), Some(1));
    assert_eq!(
        meta_j.get("mutants").and_then(Json::as_array).map(<[Json]>::len),
        Some(1)
    );

    let meta_inc_path = dir.0.join("meta_inc.json");
    let out = run_child(
        "ok",
        &[
            "meta".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--include-synthetic".into(),
            "--json-out".into(),
            meta_inc_path.to_string_lossy().into_owned(),
            good_s.clone(),
        ],
    );
    assert_eq!(out.status.code(), Some(1), "synthetic noop mutant survives");
    let meta_inc = parse_json(&std::fs::read_to_string(&meta_inc_path).unwrap()).unwrap();
    assert_eq!(meta_inc.get("filtered_synthetic").and_then(Json::as_i64), Some(0));
    assert_eq!(
        meta_inc.get("mutants").and_then(Json::as_array).map(<[Json]>::len),
        Some(2)
    );

    // 3. refine
    let map = dir.write(
        "map.txt",
        "state := case (state == s0) -> s0 | (state == s1) -> s1\nok := ok\n",
    );
    let out = run_child(
        "ok",
        &[
            "refine".into(),
            "--domain".into(),
            "wiring_sm".into(),
            good_s.clone(),
            good_s.clone(),
            map.to_string_lossy().into_owned(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains("REFINES"), "{stdout}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 4. diff
    let out = run_child(
        "ok",
        &[
            "diff".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--json".into(),
            good_s.clone(),
            good_s.clone(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    let diff_j = parse_json(stdout.lines().find(|l| l.starts_with('{')).unwrap()).unwrap();
    assert_eq!(diff_j.get("status").and_then(Json::as_str), Some("MATCH"));
    assert_eq!(
        diff_j.get("assurance").and_then(Json::as_str),
        Some(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY)
    );
    assert!(diff_j
        .get("unmodeled")
        .and_then(Json::as_str)
        .is_some_and(|s| s.contains("residual correlated-misreading risk")));

    // 5. structure
    let out = run_child(
        "ok",
        &[
            "structure".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--checks".into(),
            "determinism".into(),
            good_s.clone(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 6. capability
    let out = run_child(
        "ok",
        &[
            "capability".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--capability".into(),
            "go".into(),
            "--json".into(),
            good_s.clone(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    let cap_j = parse_json(stdout.lines().find(|l| l.starts_with('{')).unwrap()).unwrap();
    assert_eq!(
        cap_j.get("assurance").and_then(Json::as_str),
        Some(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY)
    );
    assert!(cap_j
        .get("scope")
        .and_then(Json::as_str)
        .is_some_and(|s| s.contains("residual correlated-misreading risk")));

    // 7. ambiguity
    let out = run_child(
        "ok",
        &[
            "ambiguity".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--input-actions".into(),
            "go".into(),
            "--observe".into(),
            "ok".into(),
            "--depth".into(),
            "1".into(),
            good_s.clone(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");

    // 8. conformance
    let obs = dir.write(
        "obs.toml",
        "schema = \"xiryu-obs/v1\"\n[map]\n\"state\" = \"$.wf_state\"\n\"ok\" = \"$.flg_ok\"\n",
    );
    let script = mock_conformance_script(&dir);
    let py = std::env::var("XIRYU_PYTHON").unwrap_or_else(|_| {
        if cfg!(windows) {
            "python".to_string()
        } else {
            "python3".to_string()
        }
    });
    let shlex_q = |s: &str| format!("'{}'", s.replace('\'', "'\"'\"'"));
    let cmd = format!("{} {}", shlex_q(&py), shlex_q(&script.to_string_lossy()));
    let out = run_child(
        "ok",
        &[
            "conformance".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--cmd".into(),
            cmd,
            "--episodes".into(),
            "3".into(),
            "--depth".into(),
            "2".into(),
            good_s,
            obs.to_string_lossy().into_owned(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");
    assert!(stdout.contains(NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY), "{stdout}");
    assert!(stdout.contains("residual correlated-misreading risk"), "{stdout}");
    assert!(Path::new(&good).is_file());
}

#[test]
fn native_bounded_ltl_beyond_bound_returns_inconclusive_exit_3() {
    let dir = TempDir::new("xiryu-r6-ltl-beyond");
    let spec = dir.write("beyond.bltl", "placeholder\n");
    let emit_xry = dir.0.join("out.xry");
    let out = run_child(
        "ltl_beyond",
        &[
            "check".into(),
            "--domain".into(),
            "beyond_ltl_native".into(),
            "--emit-xry".into(),
            emit_xry.to_string_lossy().into_owned(),
            "--json".into(),
            "--evidence".into(),
            spec.to_string_lossy().into_owned(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(3), "stdout={stdout}\nstderr={stderr}");
    assert!(!emit_xry.exists(), "out.xry must not be written on INCONCLUSIVE");

    let doc_line = stdout.lines().find(|l| l.starts_with('{')).expect("json line");
    let doc = parse_json(doc_line).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("INCONCLUSIVE"));
    assert_eq!(
        res.get("phase").and_then(Json::as_str),
        Some("bounded_ltl_beyond_bound")
    );
    assert_eq!(res.get("assurance").and_then(Json::as_str), Some("none"));
    let ev = res.get("evidence").expect("evidence present");
    let exp = ev
        .get("stages")
        .and_then(|s| s.get("explicit_search"))
        .expect("explicit_search stage");
    assert_eq!(exp.get("status").and_then(Json::as_str), Some("checked"));
    assert_eq!(
        exp.get("explicit_verdict").and_then(Json::as_str),
        Some("VIOLATION")
    );
    let assumptions: Vec<&str> = ev
        .get("assumptions")
        .and_then(Json::as_array)
        .expect("assumptions array")
        .iter()
        .filter_map(Json::as_str)
        .collect();
    assert!(
        assumptions.contains(&"bounded_ltl_counterexample_beyond_bound"),
        "assumptions: {assumptions:?}"
    );
    assert!(assumptions.contains(&"no_verdict"), "assumptions: {assumptions:?}");
}

#[test]
fn native_auto_steps_emits_final_horizon_xry_and_evidence() {
    let dir = TempDir::new("xiryu-r6-auto-steps");
    let spec = dir.write("ind.aind", "placeholder\n");
    let emit_xry = dir.0.join("out.xry");
    let out = run_child(
        "auto_steps_ind",
        &[
            "check".into(),
            "--domain".into(),
            "auto_steps_native".into(),
            "--auto-steps".into(),
            "2".into(),
            "--emit-xry".into(),
            emit_xry.to_string_lossy().into_owned(),
            "--json".into(),
            "--evidence".into(),
            spec.to_string_lossy().into_owned(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout={stdout}\nstderr={stderr}");

    let doc_line = stdout.lines().find(|l| l.starts_with('{')).expect("json line");
    let doc = parse_json(doc_line).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VERIFIED"));
    assert_eq!(res.get("steps").and_then(Json::as_i64), Some(1));

    let emitted = std::fs::read_to_string(&emit_xry).expect("read emitted xry");
    assert!(
        emitted.contains("steps 1\n") || emitted.contains("steps 1\r\n"),
        "emitted .xry must record final auto-steps horizon (steps 1):\n{emitted}"
    );
    assert!(
        !emitted.contains("steps 0\n") && !emitted.contains("steps 0\r\n"),
        "emitted .xry must not keep initial horizon (steps 0):\n{emitted}"
    );

    // Rechecking the emitted .xry directly must reproduce VERIFIED (exit 0).
    let recheck = run_child("ok", &["check".into(), emit_xry.to_string_lossy().into_owned()]);
    assert_eq!(
        recheck.status.code(),
        Some(0),
        "recheck stdout={}\nstderr={}",
        String::from_utf8_lossy(&recheck.stdout),
        String::from_utf8_lossy(&recheck.stderr)
    );

    let ev = res.get("evidence").expect("evidence present");
    assert_eq!(ev.get("bound_steps").and_then(Json::as_i64), Some(1));
    let raw_ev = ev.to_json_string();
    assert!(
        !raw_ev.contains("steps_0_not_1step"),
        "evidence must be computed from final_steps=1, not initial steps=0: {raw_ev}"
    );
}

#[test]
fn native_meta_fails_when_no_mutants_executed() {
    let dir = TempDir::new("xiryu-r7-meta-empty");
    let spec = dir.write("empty.em", "placeholder\n");
    let spec_s = spec.to_string_lossy().into_owned();

    // Case 1: domain generates zero mutants at all.
    let out = run_child(
        "meta_empty",
        &[
            "meta".into(),
            "--domain".into(),
            "empty_meta_native".into(),
            spec_s.clone(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(1), "stdout={stdout}\nstderr={stderr}");
    assert!(
        stdout.contains("[meta] FAIL: no mutants executed"),
        "expected clear no-mutants failure log:\n{stdout}"
    );

    // Case 2: only synthetic mutant generated and excluded by default -> exit 1.
    let out_synth = run_child(
        "meta_synth_only",
        &[
            "meta".into(),
            "--domain".into(),
            "empty_meta_native".into(),
            spec_s.clone(),
        ],
    );
    let stdout_s = String::from_utf8_lossy(&out_synth.stdout);
    let stderr_s = String::from_utf8_lossy(&out_synth.stderr);
    assert_eq!(
        out_synth.status.code(),
        Some(1),
        "stdout={stdout_s}\nstderr={stderr_s}"
    );
    assert!(
        stdout_s.contains("[meta] FAIL: no mutants executed")
            && stdout_s.contains("--include-synthetic"),
        "expected synthetic exclusion guidance:\n{stdout_s}"
    );

    // With --include-synthetic, the synthetic mutant runs (and survives -> still exit 1, no empty log).
    let out_inc = run_child(
        "meta_synth_only",
        &[
            "meta".into(),
            "--domain".into(),
            "empty_meta_native".into(),
            "--include-synthetic".into(),
            spec_s,
        ],
    );
    let stdout_i = String::from_utf8_lossy(&out_inc.stdout);
    assert_eq!(out_inc.status.code(), Some(1), "stdout={stdout_i}");
    assert!(stdout_i.contains("synth_only_m"), "stdout={stdout_i}");
    assert!(
        !stdout_i.contains("no mutants executed"),
        "should execute synthetic mutant:\n{stdout_i}"
    );
}

#[test]
fn native_meta_vacuous_base_returns_exit_3_without_running_mutants() {
    let dir = TempDir::new("xiryu-r7-meta-vacuous");
    let spec = dir.write("vac.vm", "placeholder\n");
    let out = run_child(
        "meta_vacuous",
        &[
            "meta".into(),
            "--domain".into(),
            "vacuous_meta_native".into(),
            spec.to_string_lossy().into_owned(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(3), "stdout={stdout}\nstderr={stderr}");
    assert!(
        stdout.contains("[meta] Base spec: VACUOUS"),
        "expected VACUOUS base status log:\n{stdout}"
    );
    assert!(
        stdout.contains("[meta] FAIL: Base spec must be VERIFIED before meta-check."),
        "expected short-circuit failure log:\n{stdout}"
    );
}

#[test]
fn native_domain_mismatch_emits_failure_evidence() {
    let dir = TempDir::new("xiryu-r7-mismatch-ev");
    let spec = dir.write("m.wsm", "mode bmc\nsteps 1\ntoggle ok\n");
    let out = run_child(
        "fault_a",
        &[
            "check".into(),
            "--domain".into(),
            "wiring_sm".into(),
            "--json".into(),
            "--evidence".into(),
            spec.to_string_lossy().into_owned(),
        ],
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout={stdout}\nstderr={stderr}");
    let doc_line = stdout.lines().find(|l| l.starts_with('{')).expect("json line");
    let doc = parse_json(doc_line).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("DOMAIN MISMATCH"));
    let ev = res.get("evidence").expect("failure evidence must be present");
    assert_eq!(ev.get("schema").and_then(Json::as_str), Some("xiryu-evidence/v1"));
    assert_eq!(
        ev.get("surface").and_then(Json::as_str),
        Some(NATIVE_DOMAIN_SURFACE)
    );
    assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(false));
    assert_eq!(
        ev.get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .and_then(|t| t.get("tv_status"))
            .and_then(Json::as_str),
        Some("FAIL")
    );
    assert_eq!(
        ev.get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .and_then(|t| t.get("evidence_kind"))
            .and_then(Json::as_str),
        Some("tv_counterexample")
    );
    assert_eq!(
        ev.get("native_domain")
            .and_then(|nd| nd.get("translation_validated"))
            .and_then(Json::as_bool),
        Some(false)
    );
    assert!(
        ev.get("spec_sha256")
            .and_then(Json::as_str)
            .is_some_and(|s| s.len() == 64),
        "expected spec_sha256: {ev:?}"
    );
}

#[test]
fn native_pre_tv_domain_mismatch_does_not_fabricate_tv_counterexample() {
    let dir = TempDir::new("xiryu-r8-pre-tv");
    for (mode, domain, ext, expected_parse_status) in [
        ("pre_tv_path_b_reject", "pre_tv_pathb_native", "ptb", "executed"),
        ("pre_tv_xry_reject", "pre_tv_xry_native", "ptx", "failed"),
    ] {
        let spec = dir.write(&format!("case.{ext}"), "placeholder\n");
        let out = run_child(
            mode,
            &[
                "check".into(),
                "--domain".into(),
                domain.into(),
                "--json".into(),
                "--evidence".into(),
                spec.to_string_lossy().into_owned(),
            ],
        );
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(out.status.code(), Some(2), "{mode}: stdout={stdout}\nstderr={stderr}");
        let doc_line = stdout.lines().find(|l| l.starts_with('{')).expect("json line");
        let doc = parse_json(doc_line).expect("valid json");
        let res = doc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("one result");
        assert_eq!(
            res.get("status").and_then(Json::as_str),
            Some("DOMAIN MISMATCH"),
            "{mode}: {res:?}"
        );
        let ev = res.get("evidence").expect("failure evidence must be present");
        assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(false));
        assert_eq!(
            ev.get("stages")
                .and_then(|s| s.get("parsing"))
                .and_then(|p| p.get("status"))
                .and_then(Json::as_str),
            Some(expected_parse_status),
            "{mode}: {ev:?}"
        );
        let tv = ev
            .get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .expect("dsfl_translation stage");
        assert_eq!(
            tv.get("status").and_then(Json::as_str),
            Some("not_run"),
            "{mode}: pre-TV error must not report tv failure: {ev:?}"
        );
        assert_eq!(
            tv.get("evidence_kind").and_then(Json::as_str),
            Some("none"),
            "{mode}: pre-TV error must not fabricate tv_counterexample: {ev:?}"
        );
        assert_ne!(
            tv.get("tv_status").and_then(Json::as_str),
            Some("FAIL"),
            "{mode}: pre-TV error must not report tv_status=FAIL: {ev:?}"
        );
        assert_eq!(
            tv.get("tv_status"),
            Some(&Json::Null),
            "{mode}: {ev:?}"
        );
        assert_eq!(
            ev.get("native_domain")
                .and_then(|nd| nd.get("translation_validated"))
                .and_then(Json::as_bool),
            Some(false)
        );
    }
}

#[test]
fn tier2_verified_domain_rejects_non_leading_frontend_origin_key() {
    let (cadical, kernel) = ensure_env();
    let cfg = SolverConfig {
        cadical,
        kernel,
        threads: 1,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };

    // 1. Quoted literal containing `x.frontend.origin:` is NOT an annotation key -> accepted.
    let mut quoted_reg = DefaultVerifiedDomainRegistry::default();
    quoted_reg
        .register(Box::new(WiringDomain {
            dsl_annotation: Some("#: id: P1 src: \"foo x.frontend.origin: bar\""),
            ..WiringDomain::ok()
        }))
        .unwrap();
    load_verified_domain_model(
        &quoted_reg,
        VerifiedDomainCommand::Check,
        "wiring_sm",
        "mode bmc\nsteps 1\ntoggle ok\n",
        "quoted.wsm",
        &cfg,
    )
    .expect("quoted literal containing x.frontend.origin: must be accepted");

    // 2. Non-leading `x.frontend.origin:` annotation key MUST fail closed with TierConflict.
    let mut bad_reg = DefaultVerifiedDomainRegistry::default();
    bad_reg
        .register(Box::new(WiringDomain {
            dsl_annotation: Some("#: id: P1 x.frontend.origin: generator"),
            ..WiringDomain::ok()
        }))
        .unwrap();
    let err = load_verified_domain_model(
        &bad_reg,
        VerifiedDomainCommand::Check,
        "wiring_sm",
        "mode bmc\nsteps 1\ntoggle ok\n",
        "non_leading_origin.wsm",
        &cfg,
    )
    .expect_err("non-leading x.frontend.origin: key must fail closed with TierConflict");
    assert_eq!(err.exit_code(), 2);
    assert!(
        matches!(err, VerifiedDomainError::TierConflict { .. }),
        "expected VerifiedDomainError::TierConflict, got: {err:?}"
    );
}

#[test]
fn sql_migration_violation_hint_and_timeout_trace_kind() {
    let (cadical, kernel) = ensure_env();
    let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root");
    let xiryu_bin = PathBuf::from(env!("CARGO_BIN_EXE_xiryu"));
    let run = |args: &[&str]| {
        Command::new(&xiryu_bin)
            .args(args)
            .current_dir(repo_root)
            .env("XIRYU_CADICAL", &cadical)
            .env("XIRYU_KERNEL", &kernel)
            .output()
            .expect("run xiryu")
    };

    // 1. Timeout override under --require-reference preserves translator_trace.kind == "counterexample".
    let timeout_out = run(&[
        "check",
        "--domain",
        "sql_migration",
        "--reference-timeout",
        "0",
        "--require-reference",
        "--json",
        "examples/db/postgres_lock_unsafe.sqlm",
    ]);
    let t_stdout = String::from_utf8_lossy(&timeout_out.stdout);
    let t_stderr = String::from_utf8_lossy(&timeout_out.stderr);
    assert_eq!(
        timeout_out.status.code(),
        Some(3),
        "stdout:\n{t_stdout}\nstderr:\n{t_stderr}"
    );
    let t_doc = parse_json(t_stdout.trim()).expect("valid timeout json");
    let t_res = t_doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        t_res.get("status").and_then(Json::as_str),
        Some("INCONCLUSIVE"),
        "json:\n{t_stdout}"
    );
    assert_eq!(
        t_res.get("phase").and_then(Json::as_str),
        Some("explicit_budget"),
        "json:\n{t_stdout}"
    );
    assert_eq!(
        t_res
            .get("translator_trace")
            .and_then(|tr| tr.get("kind"))
            .and_then(Json::as_str),
        Some("counterexample"),
        "timeout override must preserve original counterexample kind, json:\n{t_stdout}"
    );

    // 2. VIOLATION with null witness points hint at translator_trace (not "read the witness").
    let viol_out = run(&[
        "check",
        "--domain",
        "sql_migration",
        "--json",
        "examples/db/postgres_lock_unsafe.sqlm",
    ]);
    let v_stdout = String::from_utf8_lossy(&viol_out.stdout);
    let v_stderr = String::from_utf8_lossy(&viol_out.stderr);
    assert_eq!(
        viol_out.status.code(),
        Some(1),
        "stdout:\n{v_stdout}\nstderr:\n{v_stderr}"
    );
    let v_doc = parse_json(v_stdout.trim()).expect("valid violation json");
    let v_res = v_doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        v_res.get("status").and_then(Json::as_str),
        Some("VIOLATION"),
        "json:\n{v_stdout}"
    );
    assert_eq!(
        v_res.get("witness"),
        Some(&Json::Null),
        "sql_migration violation must keep witness null, json:\n{v_stdout}"
    );
    assert_eq!(
        v_res
            .get("translator_trace")
            .and_then(|tr| tr.get("kind"))
            .and_then(Json::as_str),
        Some("counterexample"),
        "json:\n{v_stdout}"
    );
    let hint = v_res
        .get("hint")
        .and_then(Json::as_str)
        .expect("hint present");
    assert!(
        hint.contains("translator_trace") && !hint.contains("read the witness"),
        "unexpected hint: {hint:?}\njson:\n{v_stdout}"
    );
}

#[test]
fn sql_migration_meta_auto_detect_accepts_include_synthetic_and_jobs() {
    let (cadical, kernel) = ensure_env();
    let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root");
    let xiryu_bin = PathBuf::from(env!("CARGO_BIN_EXE_xiryu"));
    let run = |args: &[&str]| {
        Command::new(&xiryu_bin)
            .args(args)
            .current_dir(repo_root)
            .env("XIRYU_CADICAL", &cadical)
            .env("XIRYU_KERNEL", &kernel)
            .output()
            .expect("run xiryu")
    };

    // 1. Auto-detected .sqlm accepts --include-synthetic and --jobs without --domain.
    let ok_out = run(&[
        "meta",
        "--include-synthetic",
        "--jobs",
        "1",
        "examples/db/expand_contract_safe.sqlm",
    ]);
    let ok_stdout = String::from_utf8_lossy(&ok_out.stdout);
    let ok_stderr = String::from_utf8_lossy(&ok_out.stderr);
    assert_eq!(
        ok_out.status.code(),
        Some(0),
        "expected exit 0 for auto-detected .sqlm meta --include-synthetic --jobs 1\nstdout:\n{ok_stdout}\nstderr:\n{ok_stderr}"
    );

    // 2. Unsupported native flag (--strict) without --domain fails cleanly with native domain error.
    let strict_out = run(&[
        "meta",
        "--strict",
        "examples/db/expand_contract_safe.sqlm",
    ]);
    let s_stdout = String::from_utf8_lossy(&strict_out.stdout);
    let s_stderr = String::from_utf8_lossy(&strict_out.stderr);
    assert_eq!(
        strict_out.status.code(),
        Some(2),
        "expected exit 2 for auto-detected .sqlm meta --strict\nstdout:\n{s_stdout}\nstderr:\n{s_stderr}"
    );
    assert!(
        s_stderr.contains("not supported with native domain \"sql_migration\""),
        "expected native domain unsupported message, got stderr:\n{s_stderr}\nstdout:\n{s_stdout}"
    );
}

#[test]
fn sql_migration_meta_handles_multiline_assume() {
    let (cadical, kernel) = ensure_env();
    let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root");
    let xiryu_bin = PathBuf::from(env!("CARGO_BIN_EXE_xiryu"));
    let base = std::fs::read_to_string(repo_root.join("examples/db/soft_delete_fk_safe.sqlm"))
        .expect("read soft_delete_fk_safe.sqlm");
    let dir = TempDir::new("xiryu-r38-multiline-assume");

    let run_meta = |spec_path: &Path| {
        Command::new(&xiryu_bin)
            .args([
                "meta",
                "--domain",
                "sql_migration",
                spec_path.to_string_lossy().as_ref(),
            ])
            .current_dir(repo_root)
            .env("XIRYU_CADICAL", &cadical)
            .env("XIRYU_KERNEL", &kernel)
            .output()
            .expect("run xiryu meta")
    };

    // Single-line baseline for comparison.
    let single_path = dir.write("single.sqlm", &format!("{base}\nassume active(v1)\n"));
    let single_out = run_meta(&single_path);
    let single_stdout = String::from_utf8_lossy(&single_out.stdout);
    let single_stderr = String::from_utf8_lossy(&single_out.stderr);
    assert_eq!(
        single_out.status.code(),
        Some(1),
        "single-line assume baseline should survive\nstdout:\n{single_stdout}\nstderr:\n{single_stderr}"
    );
    assert!(
        single_stdout.contains("drop_assume_L") && single_stdout.contains("SURVIVED"),
        "expected surviving drop_assume mutant for single-line assume\nstdout:\n{single_stdout}"
    );

    // Case 1: newline inside parentheses.
    let paren_nl_path = dir.write("paren_nl.sqlm", &format!("{base}\nassume active(\nv1)\n"));
    let paren_nl_out = run_meta(&paren_nl_path);
    let paren_nl_stdout = String::from_utf8_lossy(&paren_nl_out.stdout);
    let paren_nl_stderr = String::from_utf8_lossy(&paren_nl_out.stderr);
    assert_eq!(
        paren_nl_out.status.code(),
        Some(1),
        "multiline assume active(\\nv1) must produce surviving drop_assume mutant\nstdout:\n{paren_nl_stdout}\nstderr:\n{paren_nl_stderr}"
    );
    assert!(
        paren_nl_stdout.contains("drop_assume_L") && paren_nl_stdout.contains("SURVIVED"),
        "expected surviving drop_assume mutant for multiline assume\nstdout:\n{paren_nl_stdout}"
    );

    // Case 2: newline inside parens AND after `and`.
    let conj_nl_path = dir.write(
        "conj_nl.sqlm",
        &format!("{base}\nassume active(\nv1\n) and\n  col_exists(users.deleted_at)\n"),
    );
    let conj_nl_out = run_meta(&conj_nl_path);
    let conj_nl_stdout = String::from_utf8_lossy(&conj_nl_out.stdout);
    let conj_nl_stderr = String::from_utf8_lossy(&conj_nl_out.stderr);
    assert_eq!(
        conj_nl_out.status.code(),
        Some(1),
        "multiline assume with `and\\n` must produce surviving drop_assume mutant\nstdout:\n{conj_nl_stdout}\nstderr:\n{conj_nl_stderr}"
    );
    assert!(
        conj_nl_stdout.contains("drop_assume_L") && conj_nl_stdout.contains("SURVIVED"),
        "expected surviving drop_assume mutant for multiline conjunction assume\nstdout:\n{conj_nl_stdout}"
    );
}

#[test]
fn sql_migration_check_accepts_multiline_rolling_deploy() {
    let (cadical, kernel) = ensure_env();
    let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root");
    let xiryu_bin = PathBuf::from(env!("CARGO_BIN_EXE_xiryu"));
    let base = std::fs::read_to_string(repo_root.join("examples/db/expand_contract_safe.sqlm"))
        .expect("read expand_contract_safe.sqlm");
    let multiline = base.replace(
        "(pods: 3, min_ready: 2)",
        "(\n    pods: 3,\n    min_ready: 2\n  )",
    );
    assert_ne!(multiline, base, "expected rolling_deploy options in fixture");
    let dir = TempDir::new("xiryu-r38-multiline-rolling");
    let spec_path = dir.write("expand_multiline.sqlm", &multiline);

    let out = Command::new(&xiryu_bin)
        .args([
            "check",
            "--domain",
            "sql_migration",
            spec_path.to_string_lossy().as_ref(),
        ])
        .current_dir(repo_root)
        .env("XIRYU_CADICAL", &cadical)
        .env("XIRYU_KERNEL", &kernel)
        .output()
        .expect("run xiryu check");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(0),
        "expected VERIFIED (exit 0) for multiline rolling_deploy\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout.contains("VERIFIED"),
        "expected VERIFIED in stdout\nstdout:\n{stdout}"
    );
}

#[test]
fn sql_migration_fk_labels_match_translator_when_migration_precedes_table() {
    let (cadical, kernel) = ensure_env();
    let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root");
    let xiryu_bin = PathBuf::from(env!("CARGO_BIN_EXE_xiryu"));
    let dir = TempDir::new("xiryu-r38-fk-order");
    let spec = r#"dialect postgres

table users {
  col id pk default
  col email not_null unique
  col deleted_at nullable soft_delete
}

migration {
  add_fk orders.backup_user_id -> users.id on_delete restrict
  create_index orders.user_id concurrently
}

table orders {
  col id pk default
  col user_id not_null
  col backup_user_id nullable
  col total_cents not_null default
  fk user_id -> users.id on_delete cascade
}

release v1 {
  reads: [orders.id, orders.total_cents]
  writes: [users.email, orders.user_id, orders.total_cents]
  soft_deletes: [users]
}

initial_release v1
"#;
    let spec_path = dir.write("mig_before_table.sqlm", spec);
    let out = Command::new(&xiryu_bin)
        .args([
            "check",
            "--domain",
            "sql_migration",
            "--json",
            spec_path.to_string_lossy().as_ref(),
        ])
        .current_dir(repo_root)
        .env("XIRYU_CADICAL", &cadical)
        .env("XIRYU_KERNEL", &kernel)
        .output()
        .expect("run xiryu check --json");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(1),
        "expected VIOLATION (exit 1)\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        res.get("status").and_then(Json::as_str),
        Some("VIOLATION"),
        "json:\n{stdout}"
    );
    let step0_state = res
        .get("translator_trace")
        .and_then(|tr| tr.get("initial"))
        .expect("translator_trace.initial");
    let cascade_key = "fk.orders.user_id->users.id(cascade).active";
    let restrict_key = "fk.orders.backup_user_id->users.id(restrict).active";
    assert_eq!(
        step0_state.get(cascade_key).and_then(Json::as_bool),
        Some(true),
        "table-declared FK must be active at step 0 (not swapped with migration add_fk)\nstep0={step0_state:?}"
    );
    assert_eq!(
        step0_state.get(restrict_key).and_then(Json::as_bool),
        Some(false),
        "migration add_fk FK must be inactive at step 0 (not swapped with table FK)\nstep0={step0_state:?}"
    );
}

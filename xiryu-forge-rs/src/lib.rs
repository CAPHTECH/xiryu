//! Zero-dependency library crates and modules backing both `xiryu` and `xiryu-forge`.

pub mod annotations;
pub mod cli;
pub mod cnf;
pub mod conformance;
pub mod compose;
pub mod config_extract;
pub mod decl;
pub mod decl_meta;
pub mod ending;
pub mod evidence;
pub mod explore;
pub mod frontend_plugin_impl;
pub mod frontend_plugin_spec;
pub mod frontend_plugin_stdio;
pub mod json;
pub mod mem_cap;
pub mod meta_common;
pub mod meta_origin_impl;
pub mod meta_origin_spec;
pub mod proof_bundle;
pub mod py_text;
pub mod refine;
pub mod solver;
pub mod spec_ir;
pub mod sql_extract;
pub mod sql_migration;
pub mod sql_migration_domain_impl;
pub mod sql_migration_domain_spec;
pub mod structure;
pub mod trace_check;
pub mod trace_domain;
pub mod trace_input;
pub mod trace_json;
pub mod trace_map;
pub mod tt_bridge;
pub mod tv;
pub mod verified_domain_impl;
pub mod verified_domain_registry;
pub mod verified_domain_spec;
pub mod verify;
pub mod xry_meta;
pub mod xry_parser;

mod sha256;
#[cfg(windows)]
pub mod win_job;

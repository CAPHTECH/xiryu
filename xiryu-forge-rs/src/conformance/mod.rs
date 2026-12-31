//! `xiryu conformance`: drive an implementation over `xiryu-stdio/v1`, project every reported JSON state to the
//! abstract state (`obs.toml`) and check each answer against the spec.
//!
//! `applied`: the guard held and effect, automatic frame and `trans` explain the new state. `rejected`: the
//! abstract state is unchanged. `error`: always a violation. Two actions fired at once must be
//! explained by one of their serial orders. An action tried while certainly enabled must be applied at least once.
//! A pass is dynamic conformance of the driven runs, never a proof; tool, protocol and process errors have no verdict.
pub mod adequacy;
pub mod bindings;
mod child;
#[cfg(test)]
mod continuation_conformance;
mod continuation_impl;
mod continuation_spec;
pub mod contracts;
mod drive;
pub mod evidence;
pub(crate) mod expr;
mod judge;
mod model;
mod names;
mod contrast;
mod obs;
#[cfg(test)]
mod obs_tests;
pub mod pbt;
mod plan;
mod product;
mod random;
mod replay;
mod report;
mod search;
pub mod select;
pub(crate) mod value;

pub use child::strict_json;
#[cfg(windows)]
pub use child::stop_child;
pub use contrast::{contrast, listing, Compared, Contrast};
pub use drive::{drive, Input, Settings};
pub(crate) use drive::drive_with_policy;
pub use expr::is_ident;
pub use model::{Stop, MAX_CHECKS};
pub use model::Model;
pub use names::{Names, Target};
pub use obs::{Ghosts, Image, Miss, Obs};
pub use plan::{failure_key, reduce_steps, Case, FailureKey, Plan, Purpose, MAX_DEPTH, MAX_EPISODES, SCHEMA};
pub use product::{Limits, Pairing, Side};
pub use report::{document, int, maybe, obj, strings, text, Context, Domain, Report};
pub use search::{Strategy, Unit};

use crate::cli::tools::CliErr;

const MAX_LOG_DETAIL: usize = 300;

/// An error without a verdict (exit 2).
#[derive(Debug, Clone)]
pub enum ConfErr {
    Msg(String),
    /// A search limit, by the name reports give it.
    Limit(&'static str, String),
    /// A model outside the supported fragment.
    Unsupported(String),
    Cli(CliErr),
    Annotation(String),
}

/// A failed check, or an error without a verdict.
enum Halt {
    Violation(Box<drive::Violation>),
    Error(ConfErr),
}
type R<T> = Result<T, Halt>;

impl<E: Into<ConfErr>> From<E> for Halt {
    fn from(e: E) -> Self {
        Halt::Error(e.into())
    }
}

impl ConfErr {
    pub fn msg(m: impl Into<String>) -> Self {
        ConfErr::Msg(m.into())
    }
    pub fn fail<T>(m: impl Into<String>) -> Result<T, ConfErr> {
        Err(ConfErr::Msg(m.into()))
    }
}

impl From<String> for ConfErr {
    fn from(m: String) -> Self {
        ConfErr::Msg(m)
    }
}

impl From<CliErr> for ConfErr {
    fn from(e: CliErr) -> Self {
        ConfErr::Cli(e)
    }
}

/// One line of at most `MAX_LOG_DETAIL` characters.
fn short(text: &str) -> String {
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if text.chars().count() <= MAX_LOG_DETAIL {
        return text;
    }
    text.chars().take(MAX_LOG_DETAIL - 3).collect::<String>() + "..."
}

/// The text a string of the JSON reader stands for.
fn plain(s: &str) -> String {
    crate::trace_json::code_points(s).into_iter().map(|c| char::from_u32(c).unwrap_or(char::REPLACEMENT_CHARACTER)).collect()
}

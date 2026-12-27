//! Zero-dependency declarative DSFL schema loader, expression parser, and lowered AST.

pub mod ast;
pub mod depth;
pub mod expr;
pub mod parser;
pub mod py_text;
pub mod schema;
pub mod sequence_conformance;
pub mod sequence_impl;
pub mod sequence_spec;
pub mod step_macro_impl;
pub mod step_macro_spec;
pub mod sym_write_conformance;
pub mod sym_write_impl;
pub mod sym_write_spec;
pub mod templates;
pub mod toml;

pub use ast::*;

//! Core schema, AST, error, and source-line data structures shared between
//! `xiryu-decl-ir`, Path A (`xiryu-decl-xry`), and Path B (`xiryu-decl-semantics`).

use std::collections::HashMap;
use std::fmt;
use std::path::PathBuf;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeclErrorKind {
    Schema,
    Spec,
    Limit,
}

#[derive(Debug, Clone)]
pub struct DeclError {
    pub kind: DeclErrorKind,
    pub message: String,
}

impl DeclError {
    pub fn schema(msg: impl Into<String>) -> Self {
        Self {
            kind: DeclErrorKind::Schema,
            message: msg.into(),
        }
    }

    pub fn spec(msg: impl Into<String>) -> Self {
        Self {
            kind: DeclErrorKind::Spec,
            message: msg.into(),
        }
    }

    pub fn limit(msg: impl Into<String>) -> Self {
        Self {
            kind: DeclErrorKind::Limit,
            message: msg.into(),
        }
    }

    pub fn kind_str(&self) -> &'static str {
        match self.kind {
            DeclErrorKind::Schema => "schema",
            DeclErrorKind::Spec => "spec",
            DeclErrorKind::Limit => "limit",
        }
    }
}

impl fmt::Display for DeclError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for DeclError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SourceLine {
    pub file: Option<String>,
    pub line_no: usize,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PropertyParam {
    pub name: String,
    pub kind: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PropertyMacro {
    pub name: String,
    pub kind: String, // "forbid" | "eventually" | "always_eventually" | "assume" | "init"
    pub params: Vec<PropertyParam>,
    pub optional_when: bool,
    pub distinct_params: Vec<(String, String)>,
    pub expr: String,
    pub trigger: String,
    pub goal: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExprMacro {
    pub name: String,
    pub params: Vec<PropertyParam>,
    pub distinct_params: Vec<(String, String)>,
    pub expr: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EffectMacro {
    pub name: String,
    pub params: Vec<PropertyParam>,
    pub distinct_params: Vec<(String, String)>,
    pub clauses: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SchemaExample {
    pub name: String,
    pub expect: String,
    pub spec: String,
    pub auto_steps: Option<usize>,
    pub expect_error: Option<String>,
}

#[derive(Debug, Clone)]
pub struct FeaturesConfig {
    pub state_machine: bool,
    pub initial_required: bool,
    pub roles: bool,
    pub users: bool,
    pub flags: bool,
    pub flags_init_false: bool,
    pub vars: bool,
    pub ints: bool,
    pub enums: bool,
    pub init: bool,
    pub assume: bool,
    pub actions: bool,
    pub raw_trans: bool,
    pub raw_forbid: bool,
    pub raw_liveness: bool,
    pub fairness: bool,
    pub includes: bool,
    pub stutter: bool,
    pub default_fairness: String, // "none" | "weak" | "strong"
    pub pools: bool,
    pub queues: bool,
    pub bags: bool,
}

#[derive(Debug, Clone)]
pub struct LimitsConfig {
    pub max_steps: usize,
    pub max_states: usize,
    pub max_enums: usize,
    pub max_enum_values: usize,
    pub max_flags: usize,
    pub max_ints: usize,
    pub max_int_width: usize,
    pub max_roles: usize,
    pub max_users: usize,
    pub max_records: usize,
    pub max_transitions: usize,
    pub max_pools: usize,
    pub max_pool_size: usize,
    pub max_pool_fields: usize,
    pub max_queues: usize,
    pub max_queue_cap: usize,
    pub max_bags: usize,
    pub max_bag_cap: usize,
    pub max_bag_items: usize,
}

#[derive(Debug, Clone)]
pub struct DeclarativeSchema {
    pub path: PathBuf,
    pub name: String,
    pub description: String,
    pub default_mode: String,
    pub allowed_modes: Vec<String>,
    pub default_steps: usize,
    pub limits: LimitsConfig,
    pub features: FeaturesConfig,
    /// Preserved canonical order mapping (`canonical -> surface`)
    pub keywords: HashMap<String, String>,
    /// Preserved insertion order for active directives (`surface -> canonical`)
    pub surface_to_canonical: HashMap<String, String>,
    pub properties: HashMap<String, PropertyMacro>,
    pub own_properties: Vec<String>,
    pub defaults_assumes: Vec<String>,
    pub defaults_forbids: Vec<String>,
    pub defaults_fair: Vec<String>,
    pub examples: Vec<SchemaExample>,
    pub expr_macros: HashMap<String, ExprMacro>,
    pub own_expr_macros: Vec<String>,
    pub effect_macros: HashMap<String, EffectMacro>,
    pub own_effect_macros: Vec<String>,
}

// ------------------------------------------------------------------ AST (Domain Spec)

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IntExpr {
    Const(i64),
    Var { name: String, is_next: bool },
    Neg(Box<IntExpr>),
    Bin { op: char, lhs: Box<IntExpr>, rhs: Box<IntExpr> },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BoolExpr {
    Const(bool),
    StateEq { state: String, positive: bool, is_next: bool },
    BoolRef { name: String, positive: bool, is_next: bool },
    EnumEq { var: String, value: String, positive: bool, is_next: bool },
    EnumEqEnum { var1: String, var2: String, positive: bool, is_next1: bool, is_next2: bool },
    RecEqUser { slot: String, user: String, positive: bool, is_next: bool },
    RecEqRec { slot1: String, slot2: String, positive: bool, is_next1: bool, is_next2: bool },
    RecHasRole { slot: String, role: String, positive: bool, is_next: bool },
    ActorEqSlot { slot: String, positive: bool },
    IntCmp { op: String, lhs: IntExpr, rhs: IntExpr },
    Unchanged(Vec<String>),
    Not(Box<BoolExpr>),
    And(Vec<BoolExpr>),
    Or(Vec<BoolExpr>),
    Imp(Box<BoolExpr>, Box<BoolExpr>),
    Iff(Box<BoolExpr>, Box<BoolExpr>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FairItem {
    Action(String),
    Expr(BoolExpr),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FairImpItem {
    Action(String),
    Imp(BoolExpr, BoolExpr),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VarKind {
    State,
    Flag,
    Var,
    Counter,
    Int,
    Enum,
    Record,
}

impl VarKind {
    pub fn as_str(self) -> &'static str {
        match self {
            VarKind::State => "state",
            VarKind::Flag => "flag",
            VarKind::Var => "var",
            VarKind::Counter => "counter",
            VarKind::Int => "int",
            VarKind::Enum => "enum",
            VarKind::Record => "record",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VarValues {
    Empty,
    Strings(Vec<String>),
    Ints(Vec<i64>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VarDecl {
    pub domain_name: String,
    pub xry_name: String,
    pub kind: VarKind,
    pub values: VarValues,
    pub xry_values: VarValues,
    pub is_internal: bool,
    pub is_container_internal: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionDef {
    pub xry_name: String,
    pub label: String,
    pub guard: BoolExpr,
    pub effect: BoolExpr,
    pub modified: Vec<String>,
    pub is_stutter: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PoolFieldKind {
    Bool,
    Enum(Vec<String>),
    Int(i64, i64),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PoolFieldDefault {
    None,
    Bool(bool),
    Str(String),
    Int(i64),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PoolFieldDef {
    pub name: String,
    pub kind: PoolFieldKind,
    pub default: PoolFieldDefault,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PoolDef {
    pub name: String,
    pub size: usize,
    pub fields: Vec<PoolFieldDef>,
}

impl PoolDef {
    pub fn field(&self, name: &str) -> Option<&PoolFieldDef> {
        self.fields.iter().find(|f| f.name == name)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct QueueDef {
    pub name: String,
    pub cap: usize,
    pub items: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BagDef {
    pub name: String,
    pub cap: usize,
    pub items: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TransitionMeta {
    pub name: String,
    pub roles: Vec<String>,
    pub raw_guard: BoolExpr,
    pub action_names: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct DeclarativeSpec {
    pub schema_name: String,
    pub mode: String,
    pub steps: usize,
    pub decls: Vec<VarDecl>,
    pub decl_idx_by_domain: HashMap<String, usize>,
    pub pools: HashMap<String, PoolDef>,
    pub queues: HashMap<String, QueueDef>,
    pub bags: HashMap<String, BagDef>,
    pub states: Vec<String>,
    pub initial_state: Option<String>,
    pub roles: Vec<String>,
    /// Preserves insertion order for user declaration
    pub users: Vec<(String, Vec<String>)>,
    pub records: Vec<String>,
    pub inits: Vec<BoolExpr>,
    pub assumes: Vec<BoolExpr>,
    pub raw_trans: Vec<BoolExpr>,
    pub actions: Vec<ActionDef>,
    pub forbids: Vec<BoolExpr>,
    pub eventuallies: Vec<BoolExpr>,
    pub always_eventuallies: Vec<(BoolExpr, BoolExpr)>,
    pub fairs: Vec<FairItem>,
    pub weak_fairs: Vec<FairImpItem>,
    pub strong_fairs: Vec<FairImpItem>,
    pub used_macros: Vec<String>,
    pub used_expr_macros: Vec<String>,
    pub used_effect_macros: Vec<String>,
}

impl DeclarativeSpec {
    pub fn decl(&self, domain_name: &str) -> &VarDecl {
        &self.decls[self.decl_idx_by_domain[domain_name]]
    }
}

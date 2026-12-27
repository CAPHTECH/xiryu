//! Core schema, AST, error, and source-line data structures shared between
//! `xiryu-decl-ir`, Path A (`xiryu-decl-xry`), and Path B (`xiryu-decl-semantics`).

use std::collections::HashMap;
use std::fmt;
use std::path::PathBuf;

use crate::sequence_spec::SequenceDef;
use crate::step_macro_spec::StepMacroDef;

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
    pub maps: bool,
    pub sequences: bool,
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
    pub max_maps: usize,
    pub max_map_cells: usize,
    pub max_structs: usize,
    pub max_types: usize,
    pub max_sequences: usize,
    pub max_sequence_steps: usize,
    pub max_step_macros: usize,
    pub max_steps_per_macro: usize,
    pub max_step_macro_depth: usize,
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
    pub step_macros: HashMap<String, StepMacroDef>,
    pub own_step_macros: Vec<String>,
}

// ------------------------------------------------------------------ AST (Domain Spec)

/// Maximum Cartesian product of distinct symbolic index variables in one atomic expression.
pub const MAX_SYM_INDEX_PRODUCT: usize = 4096;

/// Maximum total per-cell conditional framing terms emitted for symbolic writes
/// within a single action: sum over targets of `cells.len() * (unique_cells - 1)`.
pub const MAX_SYM_WRITE_FRAME_TERMS: usize = 4096;

/// Concrete value of a symbolic index variable (`enum` or `int`/`counter`).
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum SymIndexVal {
    Enum(String),
    Int(i64),
}

/// One distinct symbolic index variable and its ordered domain values.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SymIndexAxis {
    pub var: String,
    pub values: Vec<SymIndexVal>,
}

/// Symbolic map/set/pool lookup kept explicit in `xiryu-decl-ir` so Path A
/// (`xiryu-decl-xry`) and Path B (`xiryu-decl-semantics`) lower it independently.
///
/// `cells` stores the target cell `domain_name`s in row-major order over the
/// Cartesian product of `axes` (`cells.len() == axes.iter().map(|a| a.values.len()).product()`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SymLookup {
    pub display: String,
    pub axes: Vec<SymIndexAxis>,
    pub cells: Vec<String>,
    pub is_next: bool,
}

/// One validated symbolic write target attached to an `ActionDef` so Path A
/// (`xiryu-decl-xry`) and Path B (`xiryu-decl-semantics`) independently emit
/// strict per-cell conditional framing (`idx != k -> unchanged(cell_k)`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SymWriteTarget {
    pub display: String,
    pub axes: Vec<SymIndexAxis>,
    /// Row-major cell `domain_name`s over the Cartesian product of `axes`.
    pub cells: Vec<String>,
}

impl SymWriteTarget {
    /// Distinct cell `domain_name`s in deterministic first-seen order.
    pub fn unique_cells(&self) -> Vec<&str> {
        let mut out: Vec<&str> = Vec::new();
        for c in &self.cells {
            if !out.contains(&c.as_str()) {
                out.push(c.as_str());
            }
        }
        out
    }

    /// Number of per-branch non-selected cell frame terms:
    /// `cells.len() * unique_cells().len().saturating_sub(1)`.
    pub fn frame_term_count(&self) -> usize {
        let u = self.unique_cells().len();
        self.cells.len().saturating_mul(u.saturating_sub(1))
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EnumOperand {
    Var { name: String, is_next: bool },
    Sym(SymLookup),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IntExpr {
    Const(i64),
    Var { name: String, is_next: bool },
    SymLookup(SymLookup),
    Neg(Box<IntExpr>),
    Bin { op: char, lhs: Box<IntExpr>, rhs: Box<IntExpr> },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BoolExpr {
    Const(bool),
    StateEq { state: String, positive: bool, is_next: bool },
    BoolRef { name: String, positive: bool, is_next: bool },
    SymBoolRef { lookup: SymLookup },
    EnumEq { var: String, value: String, positive: bool, is_next: bool },
    SymEnumEq { lookup: SymLookup, value: String, positive: bool },
    EnumEqEnum { var1: String, var2: String, positive: bool, is_next1: bool, is_next2: bool },
    SymEnumEqOp { lhs: EnumOperand, rhs: EnumOperand, positive: bool },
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
    pub display_name: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionDef {
    pub xry_name: String,
    pub label: String,
    pub guard: BoolExpr,
    pub effect: BoolExpr,
    pub modified: Vec<String>,
    pub sym_writes: Vec<SymWriteTarget>,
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

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum MapKey {
    Int(i64),
    Label(String),
}

impl MapKey {
    pub fn display(&self) -> String {
        match self {
            MapKey::Int(n) => n.to_string(),
            MapKey::Label(s) => s.clone(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TypeDef {
    KeyDomain(Vec<MapKey>),
    Bool,
    Enum(Vec<String>),
    Int(i64, i64),
    Struct(Vec<PoolFieldDef>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MapValueKind {
    Scalar(PoolFieldKind, PoolFieldDefault),
    Record(Vec<PoolFieldDef>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MapDef {
    pub name: String,
    pub decl_idx: usize,
    pub key_domains: Vec<Vec<MapKey>>,
    pub value: MapValueKind,
    pub is_set: bool,
    pub is_rel: bool,
    pub set_init: Option<Vec<MapKey>>,
}

impl MapDef {
    pub fn arity(&self) -> usize {
        self.key_domains.len()
    }

    pub fn field_index(&self, name: &str) -> Option<(usize, &PoolFieldDef)> {
        match &self.value {
            MapValueKind::Record(fields) => fields.iter().enumerate().find(|(_, f)| f.name == name),
            MapValueKind::Scalar(_, _) => None,
        }
    }

    pub fn key_indices(&self, keys: &[MapKey]) -> Option<Vec<usize>> {
        if keys.len() != self.key_domains.len() {
            return None;
        }
        let mut out = Vec::with_capacity(keys.len());
        for (dom, k) in self.key_domains.iter().zip(keys.iter()) {
            let pos = dom.iter().position(|x| x == k)?;
            out.push(pos);
        }
        Some(out)
    }

    pub fn cell_domain_name(&self, key_indices: &[usize], field_idx: Option<usize>) -> String {
        let kpart: String = key_indices
            .iter()
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join("_");
        match field_idx {
            Some(fi) => format!("__mp_{}__k{kpart}__f{fi}", self.decl_idx),
            None => format!("__mp_{}__k{kpart}", self.decl_idx),
        }
    }

    pub fn cell_xry_name(&self, key_indices: &[usize], field_idx: Option<usize>) -> String {
        let kpart: String = key_indices
            .iter()
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join("_");
        match field_idx {
            Some(fi) => format!("mp_{}_k{kpart}_f{fi}", self.decl_idx),
            None => format!("mp_{}_k{kpart}", self.decl_idx),
        }
    }

    pub fn cell_display_name(&self, key_indices: &[usize], field_name: Option<&str>) -> String {
        let kdisp: String = self
            .key_domains
            .iter()
            .zip(key_indices.iter())
            .map(|(dom, &ki)| dom[ki].display())
            .collect::<Vec<_>>()
            .join(",");
        match field_name {
            Some(fname) => format!("{}[{kdisp}].{fname}", self.name),
            None => format!("{}[{kdisp}]", self.name),
        }
    }

    pub fn all_key_combos(&self) -> Vec<Vec<usize>> {
        let mut combos: Vec<Vec<usize>> = vec![Vec::new()];
        for dom in &self.key_domains {
            let mut nxt = Vec::with_capacity(combos.len() * dom.len());
            for c in &combos {
                for ki in 0..dom.len() {
                    let mut c2 = c.clone();
                    c2.push(ki);
                    nxt.push(c2);
                }
            }
            combos = nxt;
        }
        combos
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StructDef {
    pub name: String,
    pub decl_idx: usize,
    pub fields: Vec<PoolFieldDef>,
}

impl StructDef {
    pub fn field_index(&self, name: &str) -> Option<(usize, &PoolFieldDef)> {
        self.fields.iter().enumerate().find(|(_, f)| f.name == name)
    }

    pub fn field_domain_name(&self, field_idx: usize) -> String {
        format!("__st_{}__f{field_idx}", self.decl_idx)
    }

    pub fn field_xry_name(&self, field_idx: usize) -> String {
        format!("st_{}_f{field_idx}", self.decl_idx)
    }

    pub fn field_display_name(&self, field_idx: usize) -> String {
        format!("{}.{}", self.name, self.fields[field_idx].name)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BoundSource {
    Pool(String),
    Map(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BoundVar {
    pub source: BoundSource,
    pub key_idx: usize,
    pub key: MapKey,
    pub domain: Vec<MapKey>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PoolDef {
    pub name: String,
    pub size: usize,
    pub fields: Vec<PoolFieldDef>,
    pub keys: Vec<MapKey>,
    pub decl_idx: usize,
    pub is_legacy_numeric: bool,
}

impl PoolDef {
    pub fn field(&self, name: &str) -> Option<&PoolFieldDef> {
        self.fields.iter().find(|f| f.name == name)
    }

    pub fn field_index(&self, name: &str) -> Option<(usize, &PoolFieldDef)> {
        self.fields.iter().enumerate().find(|(_, f)| f.name == name)
    }

    pub fn key_index(&self, key: &MapKey) -> Option<usize> {
        self.keys.iter().position(|k| k == key)
    }

    pub fn cell_domain_name(&self, key_idx: usize, field_idx: usize) -> String {
        if self.is_legacy_numeric {
            format!("{}__{key_idx}__{}", self.name, self.fields[field_idx].name)
        } else {
            format!("__pl_{}__k{key_idx}__f{field_idx}", self.decl_idx)
        }
    }

    pub fn cell_xry_name(&self, key_idx: usize, field_idx: usize) -> String {
        if self.is_legacy_numeric {
            format!(
                "pl_{}_{}__{key_idx}__{}",
                self.name.len(),
                self.name,
                self.fields[field_idx].name
            )
        } else {
            format!("pl_{}_k{key_idx}_f{field_idx}", self.decl_idx)
        }
    }

    pub fn cell_display_name(&self, key_idx: usize, field_idx: usize) -> Option<String> {
        if self.is_legacy_numeric {
            None
        } else {
            Some(format!(
                "{}[{}].{}",
                self.name,
                self.keys[key_idx].display(),
                self.fields[field_idx].name
            ))
        }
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
    pub maps: HashMap<String, MapDef>,
    pub structs: HashMap<String, StructDef>,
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
    pub sequences: Vec<SequenceDef>,
    pub forbids: Vec<BoolExpr>,
    pub eventuallies: Vec<BoolExpr>,
    pub always_eventuallies: Vec<(BoolExpr, BoolExpr)>,
    pub fairs: Vec<FairItem>,
    pub weak_fairs: Vec<FairImpItem>,
    pub strong_fairs: Vec<FairImpItem>,
    pub used_macros: Vec<String>,
    pub used_expr_macros: Vec<String>,
    pub used_effect_macros: Vec<String>,
    pub used_step_macros: Vec<String>,
}

impl DeclarativeSpec {
    pub fn decl(&self, domain_name: &str) -> &VarDecl {
        &self.decls[self.decl_idx_by_domain[domain_name]]
    }

    /// All variable declarations in canonical lowered order: base `decls` followed by
    /// each sequence's materialized step-name enum PC (`[Q4]`).
    pub fn effective_decls(&self) -> Vec<VarDecl> {
        let mut out = Vec::with_capacity(self.decls.len() + self.sequences.len());
        out.extend(self.decls.iter().cloned());
        for seq in &self.sequences {
            out.push(seq.pc_var_decl());
        }
        out
    }

    /// Look up a base or sequence-PC `VarDecl` by `.xry` name (`[Q4]`).
    pub fn find_decl_by_xry_name(&self, xry_name: &str) -> Option<VarDecl> {
        if let Some(d) = self.decls.iter().find(|d| d.xry_name == xry_name) {
            return Some(d.clone());
        }
        for seq in &self.sequences {
            if seq.pc_xry_name() == xry_name {
                return Some(seq.pc_var_decl());
            }
        }
        None
    }

    /// All actions in canonical lowered order: `(xry_name, label, is_stutter)`.
    pub fn effective_action_entries(&self) -> Vec<(String, String, bool)> {
        let extra: usize = self.sequences.iter().map(|s| s.steps.len()).sum();
        let mut out = Vec::with_capacity(self.actions.len() + extra);
        for a in &self.actions {
            out.push((a.xry_name.clone(), a.label.clone(), a.is_stutter));
        }
        for seq in &self.sequences {
            for step in &seq.steps {
                out.push((
                    seq.step_action_xry_name(&step.label),
                    seq.step_action_label(&step.label),
                    false,
                ));
            }
        }
        out
    }
}

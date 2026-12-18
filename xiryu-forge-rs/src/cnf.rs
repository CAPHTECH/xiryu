//! NNF, Tseitin CNF emitter, DIMACS serializer, and BMC/k-Induction/LTL CNF builders.
//! Canonical encoding for native and worker verification (untrusted frontend).

use std::cell::Cell;
use std::collections::BTreeMap;
use std::io::Write as _;

use crate::json::{Json, MAX_AST_DEPTH};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Bmc,
    Induction,
    Ltl,
    LtlComplete,
}

impl Mode {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "bmc" => Ok(Mode::Bmc),
            "induction" => Ok(Mode::Induction),
            "ltl" => Ok(Mode::Ltl),
            "ltl_complete" => Ok(Mode::LtlComplete),
            other => Err(format!("unknown mode {other:?}")),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Bmc => "bmc",
            Mode::Induction => "induction",
            Mode::Ltl => "ltl",
            Mode::LtlComplete => "ltl_complete",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Val {
    Bool(bool),
    Enum(String),
    Int(i64),
}

impl Val {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        match j {
            Json::Bool(b) => Ok(Val::Bool(*b)),
            Json::Str(s) => Ok(Val::Enum(s.clone())),
            Json::Int(n) => Ok(Val::Int(*n)),
            other => Err(format!("invalid domain value JSON: {other:?}")),
        }
    }

    pub fn to_json(&self) -> Json {
        match self {
            Val::Bool(b) => Json::Bool(*b),
            Val::Enum(s) => Json::Str(s.clone()),
            Val::Int(n) => Json::Int(*n),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeclKind {
    Bool,
    Enum,
    Int,
}

#[derive(Debug, Clone)]
pub struct Decl {
    pub name: String,
    pub kind: DeclKind,
    /// For Enum/Int: declared domain values; empty for Bool.
    pub values: Vec<Val>,
    /// Precomputed `spec.atoms` indices matching `values` (or single index for Bool).
    pub atom_slots: Vec<usize>,
}

#[derive(Debug, Clone)]
pub enum BoolAst {
    Const(bool),
    Lit {
        positive: bool,
        is_next: bool,
        atom_idx: usize,
    },
    ActionTaken {
        positive: bool,
        name: String,
        act_idx: usize,
    },
    Not(Box<BoolAst>),
    And(Vec<BoolAst>),
    Or(Vec<BoolAst>),
    Imp(Box<BoolAst>, Box<BoolAst>),
    Iff {
        lhs: Box<BoolAst>,
        rhs: Box<BoolAst>,
        negated: bool,
    },
}

/// Budget, in bytes, for decoding the ASTs of one object that carries an `ast_nodes` table.
///
/// It is an allocation limit with a conservative margin: before a container or node is built, the
/// decoder charges the heap allocation it is about to make for the trees (the object's root lists,
/// pair lists, action or transition vector, and each `Box` / `Vec` a node holds), plus the bytes of
/// every string in a node, whether copied (action names) or only looked up (variable names, enum
/// values). So the charge bounds the heap the decoded trees occupy (allocator overhead aside) and
/// the expansion work. Nothing is charged twice: a node's own slot belongs to the container that
/// holds it. Strings outside the trees (action, transition and variable declarations) are not
/// charged; each is spelled out once in the request, so the request size bounds them. Sharing lets a small table describe an exponentially large tree (`and[i-1, i-1]`, or a long
/// name referenced through doubling levels), which the inline encoding cannot; the budget turns
/// such input into an error before the memory is allocated. The largest benchmark request (879 kB
/// inline) decodes to a few MB.
///
/// This is the one intended difference from the inline encoding: a valid DAG whose expansion
/// exceeds the budget is a tool error even though its (very large) inline form would decode, e.g.
/// a `BExpr` table that references a node with a 64 KiB name 4,096 times.
pub const MAX_AST_EXPANDED_BYTES: usize = 256 << 20;

/// Stack for threads that recurse over ASTs (decode, evaluation, CNF encoding, drop): once per
/// nesting level, up to the JSON depth limit (4096) for both request encodings. Reserved, not
/// committed, until used.
pub const AST_COMMAND_STACK_BYTES: usize = 64 << 20;
/// Stack for the parallel obligation workers (CNF encoding and evaluation of one obligation).
pub const AST_WORKER_STACK_BYTES: usize = 16 << 20;

/// Run `workers` copies of `work` (a loop that pulls jobs from a shared queue) on scoped threads with
/// [`AST_WORKER_STACK_BYTES`] of stack, independent of `RUST_MIN_STACK`. A worker that cannot be
/// created is replaced by one run of `work` on the calling thread, which drains the queue.
pub fn run_scoped_workers<F: Fn() + Sync>(workers: usize, work: F) {
    std::thread::scope(|s| {
        let mut missing = false;
        for _ in 0..workers {
            let spawned = std::thread::Builder::new()
                .stack_size(AST_WORKER_STACK_BYTES)
                .spawn_scoped(s, &work);
            missing |= spawned.is_err();
        }
        if missing {
            work();
        }
    });
}

/// The protocol-9 `ast_nodes` table of one serialized `Spec` or `BSemantics`.
///
/// Every AST position of that object may hold either an inline tree (the protocol-8 shape) or an
/// integer index into this table. An entry has the inline shape too, but a child position inside
/// entry `i` may only hold an index below `i`; references therefore always point backwards and the
/// expansion terminates. An entry must be a JSON array (an index cannot point at another index).
/// Decoding expands the references into the same owned trees as the inline encoding.
pub struct AstNodes<'a> {
    nodes: &'a [Json],
    budget: Cell<usize>,
}

impl<'a> AstNodes<'a> {
    /// Read `owner.ast_nodes` with a budget of `budget_bytes`; `Ok(None)` when absent (inline-only
    /// object).
    pub fn from_owner(j: &'a Json, owner: &str, budget_bytes: usize) -> Result<Option<Self>, String> {
        match j.get("ast_nodes") {
            None => Ok(None),
            Some(t) => {
                let nodes = t
                    .as_array()
                    .ok_or_else(|| format!("{owner}.ast_nodes must be a JSON array"))?;
                Ok(Some(Self::with_budget(nodes, budget_bytes)))
            }
        }
    }

    pub fn with_budget(nodes: &'a [Json], budget_bytes: usize) -> Self {
        Self { nodes, budget: Cell::new(budget_bytes) }
    }

    /// Exclusive upper bound for references at an AST root position.
    pub fn len(&self) -> usize {
        self.nodes.len()
    }

    pub fn is_empty(&self) -> bool {
        self.nodes.is_empty()
    }

    /// Follow reference `i` from a position whose references must be below `bound`; returns the
    /// entry and the bound for references inside it.
    pub fn resolve(&self, what: &str, i: i64, bound: usize) -> Result<(&'a Json, usize), String> {
        let idx = usize::try_from(i)
            .ok()
            .filter(|&x| x < bound)
            .ok_or_else(|| format!("{what} node reference {i} out of range (must be in 0..{bound})"))?;
        Ok((&self.nodes[idx], idx))
    }

    /// Remaining memory budget in bytes.
    pub fn remaining(&self) -> usize {
        self.budget.get()
    }

    /// Account for `bytes` of decoded AST memory before it is allocated.
    pub fn charge(&self, what: &str, bytes: usize) -> Result<(), String> {
        let left = self.budget.get();
        if bytes > left {
            return Err(format!(
                "{what} expansion of ast_nodes exceeds {MAX_AST_EXPANDED_BYTES} bytes"
            ));
        }
        self.budget.set(left - bytes);
        Ok(())
    }
}

/// Charge the reservation of a container of `count` items of `item_bytes` each, when decoding
/// against a table (inline-only objects are not charged).
pub fn charge_reservation(tab: Option<&AstNodes<'_>>, what: &str, count: usize, item_bytes: usize) -> Result<(), String> {
    match tab {
        Some(t) => t.charge(what, count.saturating_mul(item_bytes)),
        None => Ok(()),
    }
}

/// Bytes charged for decoding one AST node array (see [`MAX_AST_EXPANDED_BYTES`]): the `Box`es of
/// a `not` (1) or `imp` / `iff` (2), the item `Vec` of an `and` / `or`, and every string the node
/// holds. The node's own slot is charged by its container (a parent's `Box` / `Vec` or a root list).
fn node_cost(arr: &[Json], node_bytes: usize) -> usize {
    let children = match arr.first().and_then(Json::as_str) {
        Some("not") => 1,
        Some("imp" | "iff") => 2,
        Some("and" | "or") => arr.get(1).and_then(Json::as_array).map_or(0, <[Json]>::len),
        _ => 0,
    };
    let strings = arr.iter().fold(0usize, |acc, e| match e {
        Json::Str(s) => acc.saturating_add(s.len()),
        _ => acc,
    });
    children.saturating_mul(node_bytes).saturating_add(strings)
}

/// Shared by `BoolAst` and `tv::BExpr` decoding. Without a table this returns `j` unchanged: an
/// inline-only object is exactly the protocol-8 input, whose depth the JSON parser already bounds.
/// With a table it resolves a reference, checks the depth the node would have in the inline
/// encoding (`depth` = JSON nesting of the node in the request; its elements sit one level deeper
/// and must stay within the parser's limit), and charges the node's memory before it is decoded.
pub fn resolve_ast_node<'a>(
    what: &str,
    j: &'a Json,
    tab: Option<&AstNodes<'a>>,
    bound: usize,
    depth: usize,
    node_bytes: usize,
) -> Result<(&'a Json, usize), String> {
    let Some(t) = tab else {
        if matches!(j, Json::Int(_)) {
            return Err(format!("{what} node reference without ast_nodes table"));
        }
        return Ok((j, bound));
    };
    let (j, bound) = match j {
        Json::Int(i) => t.resolve(what, *i, bound)?,
        _ => (j, bound),
    };
    if let Some(arr) = j.as_array() {
        if !arr.is_empty() && depth + 1 > MAX_AST_DEPTH {
            return Err(format!(
                "{what} nesting too deep: its inline JSON form exceeds the nesting depth {MAX_AST_DEPTH}"
            ));
        }
        t.charge(what, node_cost(arr, node_bytes))?;
    }
    Ok((j, bound))
}

impl BoolAst {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        Self::from_json_in(j, None, 0, 0)
    }

    /// Decode an inline tree or (protocol 9) a reference into `tab`; see [`AstNodes`]. `bound` is the
    /// exclusive limit for references at this position, `depth` the JSON nesting this node has (or
    /// would have, inline) in the request document.
    pub fn from_json_in<'a>(
        j: &'a Json,
        tab: Option<&AstNodes<'a>>,
        bound: usize,
        depth: usize,
    ) -> Result<Self, String> {
        Self::from_json_cached(j, tab, bound, depth, None).map(|(e, _)| e)
    }

    pub(crate) fn from_json_cached<'a>(
        j: &'a Json,
        tab: Option<&AstNodes<'a>>,
        bound: usize,
        depth: usize,
        mut cache: Option<&mut [Option<(BoolAst, usize, usize)>]>,
    ) -> Result<(Self, usize), String> {
        let cache_idx = if let (Some(t), Json::Int(i)) = (tab, j) {
            let idx = usize::try_from(*i)
                .ok()
                .filter(|&x| x < bound)
                .ok_or_else(|| format!("BoolAst node reference {i} out of range (must be in 0..{bound})"))?;
            if let Some(Some((expr, cost, rel_depth))) = cache.as_deref().and_then(|c| c.get(idx)) {
                if depth + *rel_depth > MAX_AST_DEPTH {
                    return Err(format!(
                        "BoolAst nesting too deep: its inline JSON form exceeds the nesting depth {MAX_AST_DEPTH}"
                    ));
                }
                t.charge("BoolAst", *cost)?;
                return Ok((expr.clone(), *rel_depth));
            }
            Some((idx, t.remaining()))
        } else {
            None
        };
        let (j, bound) = resolve_ast_node("BoolAst", j, tab, bound, depth, std::mem::size_of::<BoolAst>())?;
        let arr = j
            .as_array()
            .ok_or_else(|| "BoolAst node must be JSON array".to_string())?;
        let tag = arr
            .first()
            .and_then(Json::as_str)
            .ok_or_else(|| "BoolAst missing string tag".to_string())?;
        let (node, rel_depth) = match tag {
            "const" => {
                let v = arr
                    .get(1)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid const BoolAst".to_string())?;
                (BoolAst::Const(v), 1usize)
            }
            "lit" => {
                let pos = arr
                    .get(1)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid lit pos".to_string())?;
                let is_next = arr
                    .get(2)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid lit is_next".to_string())?;
                let atom_idx = arr
                    .get(3)
                    .and_then(Json::as_i64)
                    .and_then(|x| usize::try_from(x).ok())
                    .ok_or_else(|| "invalid lit atom_idx".to_string())?;
                (
                    BoolAst::Lit {
                        positive: pos,
                        is_next,
                        atom_idx,
                    },
                    1,
                )
            }
            "act" => {
                let pos = arr
                    .get(1)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid act pos".to_string())?;
                let name = arr
                    .get(2)
                    .and_then(Json::as_str)
                    .ok_or_else(|| "invalid act name".to_string())?
                    .to_string();
                let act_idx = arr
                    .get(3)
                    .and_then(Json::as_i64)
                    .and_then(|x| usize::try_from(x).ok())
                    .ok_or_else(|| "invalid act_idx".to_string())?;
                (
                    BoolAst::ActionTaken {
                        positive: pos,
                        name,
                        act_idx,
                    },
                    1,
                )
            }
            "not" => {
                let sub = arr.get(1).ok_or_else(|| "missing not sub".to_string())?;
                let (e, d) = BoolAst::from_json_cached(sub, tab, bound, depth + 1, cache.as_deref_mut())?;
                (BoolAst::Not(Box::new(e)), d + 1)
            }
            "and" => {
                let items_j = arr
                    .get(1)
                    .and_then(Json::as_array)
                    .ok_or_else(|| "missing and items".to_string())?;
                let mut items = Vec::with_capacity(items_j.len());
                let mut max_d = 1usize;
                for item in items_j {
                    let (e, d) = BoolAst::from_json_cached(item, tab, bound, depth + 2, cache.as_deref_mut())?;
                    max_d = max_d.max(d + 2);
                    items.push(e);
                }
                (BoolAst::And(items), max_d)
            }
            "or" => {
                let items_j = arr
                    .get(1)
                    .and_then(Json::as_array)
                    .ok_or_else(|| "missing or items".to_string())?;
                let mut items = Vec::with_capacity(items_j.len());
                let mut max_d = 1usize;
                for item in items_j {
                    let (e, d) = BoolAst::from_json_cached(item, tab, bound, depth + 2, cache.as_deref_mut())?;
                    max_d = max_d.max(d + 2);
                    items.push(e);
                }
                (BoolAst::Or(items), max_d)
            }
            "imp" => {
                let lhs = arr.get(1).ok_or_else(|| "missing imp lhs".to_string())?;
                let rhs = arr.get(2).ok_or_else(|| "missing imp rhs".to_string())?;
                let (l, dl) = BoolAst::from_json_cached(lhs, tab, bound, depth + 1, cache.as_deref_mut())?;
                let (r, dr) = BoolAst::from_json_cached(rhs, tab, bound, depth + 1, cache.as_deref_mut())?;
                (BoolAst::Imp(Box::new(l), Box::new(r)), dl.max(dr) + 1)
            }
            "iff" => {
                let lhs = arr.get(1).ok_or_else(|| "missing iff lhs".to_string())?;
                let rhs = arr.get(2).ok_or_else(|| "missing iff rhs".to_string())?;
                let negated = arr.get(3).and_then(Json::as_bool).unwrap_or(false);
                let (l, dl) = BoolAst::from_json_cached(lhs, tab, bound, depth + 1, cache.as_deref_mut())?;
                let (r, dr) = BoolAst::from_json_cached(rhs, tab, bound, depth + 1, cache.as_deref_mut())?;
                (
                    BoolAst::Iff {
                        lhs: Box::new(l),
                        rhs: Box::new(r),
                        negated,
                    },
                    dl.max(dr) + 1,
                )
            }
            other => return Err(format!("unknown BoolAst tag {other:?}")),
        };
        if let (Some((idx, before)), Some(t), Some(c)) = (cache_idx, tab, cache) {
            let cost = before.saturating_sub(t.remaining());
            c[idx] = Some((node.clone(), cost, rel_depth));
        }
        Ok((node, rel_depth))
    }
}

#[derive(Debug, Clone)]
pub struct ActionSpec {
    pub name: String,
    pub guard: BoolAst,
    pub effect: BoolAst,
}

#[derive(Debug, Clone)]
pub struct Spec {
    pub mode: Mode,
    pub steps: usize,
    pub decls: Vec<Decl>,
    pub num_atoms: usize,
    pub inits: Vec<BoolAst>,
    pub rules: Vec<BoolAst>,
    pub transitions: Vec<BoolAst>,
    pub actions: Vec<ActionSpec>,
    pub forbids: Vec<BoolAst>,
    pub eventuallies: Vec<BoolAst>,
    pub always_eventuallies: Vec<(BoolAst, BoolAst)>,
    pub justices: Vec<BoolAst>,
    pub compassions: Vec<(BoolAst, BoolAst)>,
    /// Finite maps / sets (Issue #119), in declaration order. Empty for specs without `map` / `set`
    /// and for specs decoded from the forge protocol (which carries only the expanded variables).
    pub maps: Vec<MapInfo>,
    /// internal name -> public name, for map cells (`@3.2` -> `m[k]`) and indexed-action instances
    /// (`@a1.0` -> `lock(alice)`) only; every other variable or action name is already public.
    pub public_names: BTreeMap<String, String>,
    /// internal action name -> origin, for indexed-action instances.
    pub action_origins: BTreeMap<String, ActionOrigin>,
    /// Parallel to `inits` when built by the `.xry` parser: `None` for an `init` line, else the
    /// map whose `= <default>` produced it.
    pub init_origins: Vec<Option<InitOrigin>>,
    /// True when the `.xry` source explicitly used `havoc(...)` or `unchanged(...)`.
    pub used_havoc_or_unchanged: bool,
}

/// A map key: an integer (normalized, `m[007]` is key 7) or a label (`m[007]` is the label `007`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MapKey {
    Int(i64),
    Label(String),
}

impl std::fmt::Display for MapKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            MapKey::Int(n) => write!(f, "{n}"),
            MapKey::Label(s) => f.write_str(s),
        }
    }
}

/// A `map` / `set` / `rel` declaration (mirrors `bmc_compiler.MapInfo`). Each key tuple is one
/// ordinary variable (a *cell*) whose internal name is `@<decl_index>.<i0>[.<i1>...]` and public
/// name `name[k0]` or `name[k0,k1,...]`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MapInfo {
    pub name: String,
    pub decl_index: usize,
    pub is_set: bool,
    /// Per-axis key domains (non-empty; arity = `key_domains.len()`). Each axis is all `Int` or
    /// all `Label`, in declaration order.
    pub key_domains: Vec<Vec<MapKey>>,
    pub value_kind: DeclKind,
    /// As `Decl::values` (empty for bool values).
    pub values: Vec<Val>,
    /// Internal cell names, in row-major Cartesian-product order of `key_domains`.
    pub cells: Vec<String>,
    pub line_no: usize,
    pub file: Option<String>,
}

impl MapInfo {
    pub fn arity(&self) -> usize {
        self.key_domains.len()
    }
    pub fn axis_int_keys(&self, axis: usize) -> bool {
        matches!(self.key_domains[axis].first(), Some(MapKey::Int(_)))
    }
    pub fn int_keys(&self) -> bool {
        self.axis_int_keys(0)
    }
    /// Single-axis key domain (panics if arity != 1).
    pub fn single_keys(&self) -> &[MapKey] {
        debug_assert_eq!(self.key_domains.len(), 1);
        &self.key_domains[0]
    }
    /// Flat cell index for a key-index tuple (one index per axis).
    pub fn cell_index(&self, indices: &[usize]) -> usize {
        debug_assert_eq!(indices.len(), self.key_domains.len());
        let mut flat = 0usize;
        for (idx, dom) in indices.iter().zip(&self.key_domains) {
            flat = flat * dom.len() + idx;
        }
        flat
    }
    /// Public cell name `name[k0]` or `name[k0,k1,...]` for a key-index tuple.
    pub fn public_tuple(&self, indices: &[usize]) -> String {
        debug_assert_eq!(indices.len(), self.key_domains.len());
        let mut out = format!("{}[", self.name);
        for (a, (&idx, dom)) in indices.iter().zip(&self.key_domains).enumerate() {
            if a > 0 {
                out.push(',');
            }
            use std::fmt::Write as _;
            let _ = write!(out, "{}", dom[idx]);
        }
        out.push(']');
        out
    }
    /// Public cell name for a 1-arg map at `key_index`.
    pub fn public(&self, key_index: usize) -> String {
        self.public_tuple(&[key_index])
    }
}

/// Origin of an indexed-action instance (`bmc_compiler.Spec.action_origins`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionOrigin {
    pub template: String,
    pub keys: Vec<MapKey>,
    pub line_no: usize,
    pub file: Option<String>,
}

/// Origin of an initial condition built from a map default (`("default", map, line_no, file)`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InitOrigin {
    pub map: String,
    pub line_no: usize,
    pub file: Option<String>,
}

impl Spec {
    /// The public spelling of a variable or action name of this spec.
    pub fn public_name<'a>(&'a self, name: &'a str) -> &'a str {
        self.public_names.get(name).map_or(name, String::as_str)
    }
}

/// Length of an internal name (`@a?[0-9]+(\.[0-9]+)+`, greedy) starting at byte `at` of `text`.
fn internal_name_len(text: &str, at: usize) -> Option<usize> {
    let b = text.as_bytes();
    if b.get(at) != Some(&b'@') {
        return None;
    }
    let digits = |mut i: usize| -> usize {
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        i
    };
    let mut i = at + 1;
    if b.get(i) == Some(&b'a') {
        i += 1;
    }
    let d0 = i;
    i = digits(i);
    if i == d0 {
        return None;
    }
    let mut segs = 0usize;
    while b.get(i) == Some(&b'.') {
        let ds = i + 1;
        let de = digits(ds);
        if de == ds {
            break;
        }
        i = de;
        segs += 1;
    }
    (segs >= 1).then_some(i - at)
}

/// The first internal name in `text` (`_INTERNAL_NAME_RE.search`).
pub fn find_internal_name(text: &str) -> Option<&str> {
    text.match_indices('@')
        .find_map(|(at, _)| internal_name_len(text, at).map(|n| &text[at..at + n]))
}

/// Replace every internal map-cell / action-instance name (`@a?[0-9]+\.[0-9]+`, ASCII digits) in
/// `text` by its public name (mirrors `bmc_compiler.publicize_text` / `_INTERNAL_NAME_RE`).
pub fn publicize_text(text: &str, public_names: &BTreeMap<String, String>) -> String {
    if public_names.is_empty() || !text.contains('@') {
        return text.to_string();
    }
    let mut out = String::with_capacity(text.len());
    let mut i = 0usize;
    while let Some(off) = text[i..].find('@') {
        let at = i + off;
        out.push_str(&text[i..at]);
        match internal_name_len(text, at) {
            Some(n) => {
                let m = &text[at..at + n];
                out.push_str(public_names.get(m).map_or(m, String::as_str));
                i = at + n;
            }
            None => {
                out.push('@');
                i = at + 1;
            }
        }
    }
    out.push_str(&text[i..]);
    out
}

/// `depth`: JSON nesting of the list's items (owner object + 2).
fn parse_ast_list<'a>(
    j: Option<&'a Json>,
    tab: Option<&AstNodes<'a>>,
    depth: usize,
    mut cache: Option<&mut [Option<(BoolAst, usize, usize)>]>,
) -> Result<Vec<BoolAst>, String> {
    let bound = tab.map_or(0, AstNodes::len);
    let arr = j
        .and_then(Json::as_array)
        .ok_or_else(|| "expected JSON array of BoolAst".to_string())?;
    charge_reservation(tab, "BoolAst", arr.len(), std::mem::size_of::<BoolAst>())?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        out.push(BoolAst::from_json_cached(item, tab, bound, depth, cache.as_deref_mut())?.0);
    }
    Ok(out)
}

/// `depth`: JSON nesting of the pair elements (owner object + 3).
fn parse_pair_list<'a>(
    j: Option<&'a Json>,
    tab: Option<&AstNodes<'a>>,
    depth: usize,
    mut cache: Option<&mut [Option<(BoolAst, usize, usize)>]>,
) -> Result<Vec<(BoolAst, BoolAst)>, String> {
    let bound = tab.map_or(0, AstNodes::len);
    let arr = j
        .and_then(Json::as_array)
        .ok_or_else(|| "expected JSON array of BoolAst pairs".to_string())?;
    charge_reservation(tab, "BoolAst", arr.len(), std::mem::size_of::<(BoolAst, BoolAst)>())?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        let pair = item
            .as_array()
            .ok_or_else(|| "pair item must be array".to_string())?;
        if pair.len() != 2 {
            return Err("pair item must have length 2".to_string());
        }
        let a = BoolAst::from_json_cached(&pair[0], tab, bound, depth, cache.as_deref_mut())?.0;
        let b = BoolAst::from_json_cached(&pair[1], tab, bound, depth, cache.as_deref_mut())?.0;
        out.push((a, b));
    }
    Ok(out)
}

pub(crate) fn validate_ast(root: &BoolAst, num_atoms: usize, num_actions: usize) -> Result<(), String> {
    let mut stack = vec![root];
    while let Some(node) = stack.pop() {
        match node {
            BoolAst::Const(_) => {}
            BoolAst::Lit { atom_idx, .. } => {
                if *atom_idx >= num_atoms {
                    return Err(format!("atom index {atom_idx} out of range (num_atoms={num_atoms})"));
                }
            }
            BoolAst::ActionTaken { act_idx, .. } => {
                if *act_idx >= num_actions {
                    return Err(format!(
                        "action index {act_idx} out of range (num_actions={num_actions})"
                    ));
                }
            }
            BoolAst::Not(sub) => stack.push(sub),
            BoolAst::And(items) | BoolAst::Or(items) => {
                for it in items {
                    stack.push(it);
                }
            }
            BoolAst::Imp(lhs, rhs) | BoolAst::Iff { lhs, rhs, .. } => {
                stack.push(lhs);
                stack.push(rhs);
            }
        }
    }
    Ok(())
}

pub(crate) fn checked_vid(v: usize) -> Result<i32, String> {
    i32::try_from(v).map_err(|_| format!("DIMACS variable id {v} overflows i32"))
}

impl Spec {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        Self::from_json_at(j, 0)
    }

    /// Decode a spec object found at JSON nesting `depth` of its request document (0 = the document
    /// root). The depth only matters for `ast_nodes` tables, see [`resolve_ast_node`].
    pub fn from_json_at(j: &Json, depth: usize) -> Result<Self, String> {
        Self::from_json_with_budget(j, depth, MAX_AST_EXPANDED_BYTES)
    }

    /// [`Spec::from_json_at`] with an explicit `ast_nodes` budget (tests use small ones).
    pub fn from_json_with_budget(j: &Json, depth: usize, budget_bytes: usize) -> Result<Self, String> {
        let mode_str = j
            .get("mode")
            .and_then(Json::as_str)
            .ok_or_else(|| "missing spec.mode".to_string())?;
        let mode = Mode::parse(mode_str)?;
        let steps_i = j
            .get("steps")
            .and_then(Json::as_i64)
            .ok_or_else(|| "missing spec.steps".to_string())?;
        let steps = usize::try_from(steps_i).map_err(|_| "negative spec.steps".to_string())?;
        let tab_owned = AstNodes::from_owner(j, "spec", budget_bytes)?;
        let tab = tab_owned.as_ref();
        let bound = tab.map_or(0, AstNodes::len);

        let raw_atoms = j
            .get("atoms")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing spec.atoms".to_string())?;
        let raw_decls = j
            .get("decls")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing spec.decls".to_string())?;

        let mut decls = Vec::with_capacity(raw_decls.len());
        let mut decl_by_name = std::collections::HashMap::with_capacity(raw_decls.len());
        for (di, dj) in raw_decls.iter().enumerate() {
            let name = dj
                .get("name")
                .and_then(Json::as_str)
                .ok_or_else(|| "decl missing name".to_string())?
                .to_string();
            let kind = match dj.get("kind").and_then(Json::as_str) {
                Some("bool") => DeclKind::Bool,
                Some("enum") => DeclKind::Enum,
                Some("int") => DeclKind::Int,
                other => return Err(format!("invalid decl kind {other:?}")),
            };
            let raw_vals = dj
                .get("values")
                .and_then(Json::as_array)
                .ok_or_else(|| "decl missing values".to_string())?;
            let mut values = Vec::with_capacity(raw_vals.len());
            for vj in raw_vals {
                values.push(Val::from_json(vj)?);
            }
            decl_by_name.insert(name.clone(), di);
            decls.push(Decl {
                name,
                kind,
                values,
                atom_slots: Vec::new(),
            });
        }

        let mut atom_meta = Vec::with_capacity(raw_atoms.len());
        for (slot, aj) in raw_atoms.iter().enumerate() {
            let pair = aj
                .as_array()
                .ok_or_else(|| "atom entry must be [decl_name, val_or_null]".to_string())?;
            if pair.len() != 2 {
                return Err("atom entry length != 2".to_string());
            }
            let dname = pair[0]
                .as_str()
                .ok_or_else(|| "atom decl name must be string".to_string())?;
            let &di = decl_by_name
                .get(dname)
                .ok_or_else(|| format!("unknown atom decl {dname:?}"))?;
            if matches!(pair[1], Json::Null) {
                if decls[di].kind != DeclKind::Bool {
                    return Err(format!("non-bool decl {dname:?} has null atom value"));
                }
                decls[di].atom_slots.push(slot);
                atom_meta.push((di, None));
            } else {
                let v = Val::from_json(&pair[1])?;
                let vi = decls[di]
                    .values
                    .iter()
                    .position(|x| x == &v)
                    .ok_or_else(|| format!("atom value missing in decl {dname:?}"))?;
                atom_meta.push((di, Some(vi)));
            }
        }
        // Populate `atom_slots` for enum/int in exact `decl.values` order.
        for (di, d) in decls.iter_mut().enumerate() {
            if d.kind != DeclKind::Bool {
                d.atom_slots = (0..d.values.len())
                    .map(|vi| {
                        atom_meta
                            .iter()
                            .position(|&(adi, avi)| adi == di && avi == Some(vi))
                            .ok_or_else(|| format!("missing atom slot for decl {}", d.name))
                    })
                    .collect::<Result<Vec<_>, _>>()?;
            }
        }

        let mut ast_cache = tab.map(|t| vec![None; t.len()]);
        let raw_actions = j
            .get("actions")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing spec.actions".to_string())?;
        charge_reservation(tab, "BoolAst", raw_actions.len(), std::mem::size_of::<ActionSpec>())?;
        let mut actions = Vec::with_capacity(raw_actions.len());
        for aj in raw_actions {
            let name = aj
                .get("name")
                .and_then(Json::as_str)
                .ok_or_else(|| "action missing name".to_string())?
                .to_string();
            let guard = BoolAst::from_json_cached(
                aj.get("guard")
                    .ok_or_else(|| "action missing guard".to_string())?,
                tab,
                bound,
                depth + 3,
                ast_cache.as_deref_mut(),
            )?
            .0;
            let effect = BoolAst::from_json_cached(
                aj.get("effect")
                    .ok_or_else(|| "action missing effect".to_string())?,
                tab,
                bound,
                depth + 3,
                ast_cache.as_deref_mut(),
            )?
            .0;
            for step in [&guard, &effect] {
                validate_ast(step, raw_atoms.len(), raw_actions.len())?;
            }
            actions.push(ActionSpec {
                name,
                guard,
                effect,
            });
        }

        let num_atoms = raw_atoms.len();
        let num_actions = actions.len();
        let inits = parse_ast_list(j.get("inits"), tab, depth + 2, ast_cache.as_deref_mut())?;
        let rules = parse_ast_list(j.get("rules"), tab, depth + 2, ast_cache.as_deref_mut())?;
        let transitions = parse_ast_list(j.get("transitions"), tab, depth + 2, ast_cache.as_deref_mut())?;
        let forbids = parse_ast_list(j.get("forbids"), tab, depth + 2, ast_cache.as_deref_mut())?;
        let eventuallies = parse_ast_list(j.get("eventuallies"), tab, depth + 2, ast_cache.as_deref_mut())?;
        let always_eventuallies = parse_pair_list(j.get("always_eventuallies"), tab, depth + 3, ast_cache.as_deref_mut())?;
        let justices = parse_ast_list(j.get("justices"), tab, depth + 2, ast_cache.as_deref_mut())?;
        let compassions = parse_pair_list(j.get("compassions"), tab, depth + 3, ast_cache.as_deref_mut())?;

        for ast in inits
            .iter()
            .chain(rules.iter())
            .chain(transitions.iter())
            .chain(forbids.iter())
            .chain(eventuallies.iter())
            .chain(justices.iter())
        {
            validate_ast(ast, num_atoms, num_actions)?;
        }
        for (a, b) in always_eventuallies.iter().chain(compassions.iter()) {
            validate_ast(a, num_atoms, num_actions)?;
            validate_ast(b, num_atoms, num_actions)?;
        }

        Ok(Spec {
            mode,
            steps,
            decls,
            num_atoms,
            inits,
            rules,
            transitions,
            actions,
            forbids,
            eventuallies,
            always_eventuallies,
            justices,
            compassions,
            maps: Vec::new(),
            public_names: BTreeMap::new(),
            action_origins: BTreeMap::new(),
            init_origins: Vec::new(),
            used_havoc_or_unchanged: false,
        })
    }
}

#[derive(Debug, Clone)]
pub struct CompiledCnf {
    pub steps: usize,
    pub num_atoms: usize,
    pub num_vars: usize,
    pub clauses: Vec<Vec<i32>>,
    pub loop_vars: Vec<(usize, i32)>,
}

impl CompiledCnf {
    /// Writes DIMACS CNF directly into a byte buffer without intermediate string per clause.
    pub fn to_dimacs_bytes(&self) -> Vec<u8> {
        #[inline]
        fn push_i32(buf: &mut Vec<u8>, v: i32) {
            let mut tmp = [0u8; 12];
            let mut n = v.unsigned_abs();
            let mut i = tmp.len();
            loop {
                i -= 1;
                tmp[i] = b'0' + (n % 10) as u8;
                n /= 10;
                if n == 0 {
                    break;
                }
            }
            if v < 0 {
                i -= 1;
                tmp[i] = b'-';
            }
            buf.extend_from_slice(&tmp[i..]);
        }

        let mut buf = Vec::with_capacity(64 + self.clauses.len() * 16);
        let _ = writeln!(buf, "p cnf {} {}", self.num_vars, self.clauses.len());
        for clause in &self.clauses {
            for &lit in clause {
                push_i32(&mut buf, lit);
                buf.push(b' ');
            }
            buf.extend_from_slice(b"0\n");
        }
        buf
    }

    pub fn decode_state(&self, decls: &[Decl], assignment: &[bool], t: usize) -> Result<Vec<Val>, String> {
        let base = t * self.num_atoms;
        let mut out = Vec::with_capacity(decls.len());
        for d in decls {
            if d.kind == DeclKind::Bool {
                let vid = base + d.atom_slots[0] + 1;
                out.push(Val::Bool(assignment[vid]));
            } else {
                let mut picked: Option<usize> = None;
                let mut count = 0usize;
                for (vi, &slot) in d.atom_slots.iter().enumerate() {
                    let vid = base + slot + 1;
                    if assignment[vid] {
                        count += 1;
                        if picked.is_none() {
                            picked = Some(vi);
                        }
                    }
                }
                if count != 1 {
                    return Err(format!("step {t}: decl '{}' has {count} values set", d.name));
                }
                out.push(d.values[picked.unwrap()].clone());
            }
        }
        Ok(out)
    }

    pub fn decode_trace(
        &self,
        decls: &[Decl],
        assignment: &[bool],
    ) -> Result<(Vec<Vec<Val>>, Option<usize>), String> {
        let mut trace = Vec::with_capacity(self.steps + 1);
        for t in 0..=self.steps {
            trace.push(self.decode_state(decls, assignment, t)?);
        }
        let loop_start = if self.loop_vars.is_empty() {
            None
        } else {
            let mut starts = Vec::new();
            for &(l, lv) in &self.loop_vars {
                if assignment[lv as usize] {
                    starts.push(l);
                }
            }
            if starts.len() != 1 {
                return Err(format!("CaDiCaL model selects {} loop starts", starts.len()));
            }
            Some(starts[0])
        };
        Ok((trace, loop_start))
    }
}

pub fn make_and(items: Vec<BoolAst>) -> BoolAst {
    let mut flat = Vec::with_capacity(items.len());
    for x in items {
        match x {
            BoolAst::Const(false) => return BoolAst::Const(false),
            BoolAst::Const(true) => {}
            BoolAst::And(sub) => flat.extend(sub),
            other => flat.push(other),
        }
    }
    match flat.len() {
        0 => BoolAst::Const(true),
        1 => flat.into_iter().next().unwrap(),
        _ => BoolAst::And(flat),
    }
}

pub fn make_or(items: Vec<BoolAst>) -> BoolAst {
    let mut flat = Vec::with_capacity(items.len());
    for x in items {
        match x {
            BoolAst::Const(true) => return BoolAst::Const(true),
            BoolAst::Const(false) => {}
            BoolAst::Or(sub) => flat.extend(sub),
            other => flat.push(other),
        }
    }
    match flat.len() {
        0 => BoolAst::Const(false),
        1 => flat.into_iter().next().unwrap(),
        _ => BoolAst::Or(flat),
    }
}

fn is_simple(node: &BoolAst) -> bool {
    matches!(node, BoolAst::Lit { .. } | BoolAst::ActionTaken { .. })
}

pub fn to_nnf(node: &BoolAst, neg: bool) -> BoolAst {
    match node {
        BoolAst::Const(v) => BoolAst::Const(if neg { !*v } else { *v }),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => BoolAst::Lit {
            positive: if neg { !*positive } else { *positive },
            is_next: *is_next,
            atom_idx: *atom_idx,
        },
        BoolAst::ActionTaken {
            positive,
            name,
            act_idx,
        } => BoolAst::ActionTaken {
            positive: if neg { !*positive } else { *positive },
            name: name.clone(),
            act_idx: *act_idx,
        },
        BoolAst::Not(sub) => to_nnf(sub, !neg),
        BoolAst::Imp(lhs, rhs) => {
            if !neg {
                make_or(vec![to_nnf(lhs, true), to_nnf(rhs, false)])
            } else {
                make_and(vec![to_nnf(lhs, false), to_nnf(rhs, true)])
            }
        }
        BoolAst::And(items) => {
            let conv: Vec<BoolAst> = items.iter().map(|x| to_nnf(x, neg)).collect();
            if neg {
                make_or(conv)
            } else {
                make_and(conv)
            }
        }
        BoolAst::Or(items) => {
            let conv: Vec<BoolAst> = items.iter().map(|x| to_nnf(x, neg)).collect();
            if neg {
                make_and(conv)
            } else {
                make_or(conv)
            }
        }
        BoolAst::Iff {
            lhs,
            rhs,
            negated: _,
        } => {
            if is_simple(lhs) && is_simple(rhs) {
                let a_pos = to_nnf(lhs, false);
                let a_neg = to_nnf(lhs, true);
                let b_pos = to_nnf(rhs, false);
                let b_neg = to_nnf(rhs, true);
                if !neg {
                    make_and(vec![
                        make_or(vec![a_neg, b_pos]),
                        make_or(vec![a_pos, b_neg]),
                    ])
                } else {
                    make_and(vec![
                        make_or(vec![a_pos, b_pos]),
                        make_or(vec![a_neg, b_neg]),
                    ])
                }
            } else {
                BoolAst::Iff {
                    lhs: lhs.clone(),
                    rhs: rhs.clone(),
                    negated: neg,
                }
            }
        }
    }
}

pub trait EmitterEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String>;
    fn act_id(&self, t: usize, positive: bool, act_idx: usize) -> Result<i32, String>;
}

pub struct CnfEmitter<'a, E: EmitterEnv> {
    pub next_id: i32,
    pub env: &'a E,
    pub clauses: Vec<Vec<i32>>,
}

impl<'a, E: EmitterEnv> CnfEmitter<'a, E> {
    pub fn new(next_id: i32, env: &'a E) -> Self {
        Self {
            next_id,
            env,
            clauses: Vec::new(),
        }
    }

    pub fn fresh(&mut self) -> i32 {
        let v = self.next_id;
        self.next_id += 1;
        v
    }

    fn leaf_id(&self, node: &BoolAst, t: usize) -> Result<i32, String> {
        match node {
            BoolAst::Lit {
                positive,
                is_next,
                atom_idx,
            } => self.env.lit_id(t, *positive, *is_next, *atom_idx),
            BoolAst::ActionTaken {
                positive, act_idx, ..
            } => self.env.act_id(t, *positive, *act_idx),
            _ => Err("expected leaf AST node".to_string()),
        }
    }

    pub fn tseitin_bool(&mut self, ast: &BoolAst, t: usize) -> Result<i32, String> {
        let z = self.fresh();
        let pos_nnf = to_nnf(ast, false);
        let neg_nnf = to_nnf(ast, true);
        self.emit_implies(&[-z], &pos_nnf, t)?;
        self.emit_implies(&[z], &neg_nnf, t)?;
        Ok(z)
    }

    /// Equivalent to `tseitin_bool(&BoolAst::And(parts_cloned), t)` without cloning `parts`.
    pub fn tseitin_and_refs(&mut self, parts: &[&BoolAst], t: usize) -> Result<i32, String> {
        let z = self.fresh();
        let pos_nnf = make_and(parts.iter().map(|x| to_nnf(x, false)).collect());
        let neg_nnf = make_or(parts.iter().map(|x| to_nnf(x, true)).collect());
        self.emit_implies(&[-z], &pos_nnf, t)?;
        self.emit_implies(&[z], &neg_nnf, t)?;
        Ok(z)
    }

    pub fn emit_implies(&mut self, guards: &[i32], nnf_node: &BoolAst, t: usize) -> Result<(), String> {
        match nnf_node {
            BoolAst::Const(v) => {
                if !*v {
                    self.clauses.push(guards.to_vec());
                }
                Ok(())
            }
            BoolAst::Lit { .. } | BoolAst::ActionTaken { .. } => {
                let mut c = Vec::with_capacity(guards.len() + 1);
                c.extend_from_slice(guards);
                c.push(self.leaf_id(nnf_node, t)?);
                self.clauses.push(c);
                Ok(())
            }
            BoolAst::And(items) => {
                let owned;
                let eff_guards = if guards.len() > 1 && items.len() > 1 {
                    let g = self.fresh();
                    let mut c = Vec::with_capacity(guards.len() + 1);
                    c.extend_from_slice(guards);
                    c.push(g);
                    self.clauses.push(c);
                    owned = [-g];
                    &owned[..]
                } else {
                    guards
                };
                for item in items {
                    self.emit_implies(eff_guards, item, t)?;
                }
                Ok(())
            }
            BoolAst::Or(items) => {
                let mut simple_lits = Vec::new();
                let mut compounds = Vec::new();
                for item in items {
                    match item {
                        BoolAst::Const(true) => return Ok(()),
                        BoolAst::Const(false) => {}
                        BoolAst::Lit { .. } | BoolAst::ActionTaken { .. } => {
                            simple_lits.push(self.leaf_id(item, t)?);
                        }
                        other => compounds.push(other),
                    }
                }
                if compounds.is_empty() {
                    let mut c = Vec::with_capacity(guards.len() + simple_lits.len());
                    c.extend_from_slice(guards);
                    c.extend_from_slice(&simple_lits);
                    self.clauses.push(c);
                    return Ok(());
                }
                if compounds.len() == 1 {
                    if let BoolAst::And(children) = compounds[0] {
                        if children.iter().all(is_simple)
                            && guards.len() + simple_lits.len() <= 4
                        {
                            let mut base = Vec::with_capacity(guards.len() + simple_lits.len() + 1);
                            base.extend_from_slice(guards);
                            base.extend_from_slice(&simple_lits);
                            for child in children {
                                let mut c = base.clone();
                                c.push(self.leaf_id(child, t)?);
                                self.clauses.push(c);
                            }
                            return Ok(());
                        }
                    }
                }
                let mut z_vars = Vec::with_capacity(compounds.len());
                for comp in compounds {
                    let z = self.fresh();
                    z_vars.push(z);
                    self.emit_implies(&[-z], comp, t)?;
                }
                let mut c = Vec::with_capacity(guards.len() + simple_lits.len() + z_vars.len());
                c.extend_from_slice(guards);
                c.extend_from_slice(&simple_lits);
                c.extend_from_slice(&z_vars);
                self.clauses.push(c);
                Ok(())
            }
            BoolAst::Iff { lhs, rhs, negated } => {
                let za = self.tseitin_bool(lhs, t)?;
                let zb = self.tseitin_bool(rhs, t)?;
                let (c1_lits, c2_lits) = if !*negated {
                    ([-za, zb], [za, -zb])
                } else {
                    ([za, zb], [-za, -zb])
                };
                for pair in [c1_lits, c2_lits] {
                    let mut c = Vec::with_capacity(guards.len() + 2);
                    c.extend_from_slice(guards);
                    c.extend_from_slice(&pair);
                    self.clauses.push(c);
                }
                Ok(())
            }
            other => Err(format!("unexpected NNF node: {other:?}")),
        }
    }
}

struct BaseEnv {
    width: usize,
    num_actions: usize,
    act_base: i32,
}

impl BaseEnv {
    fn act_vid(&self, t: usize, act_idx: usize) -> i32 {
        self.act_base + (t * self.num_actions + act_idx) as i32
    }
}

impl EmitterEnv for BaseEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String> {
        let step = if is_next { t + 1 } else { t };
        let vid = checked_vid(step * self.width + atom_idx + 1)?;
        Ok(if positive { vid } else { -vid })
    }

    fn act_id(&self, t: usize, positive: bool, act_idx: usize) -> Result<i32, String> {
        if self.num_actions == 0 || act_idx >= self.num_actions {
            return Err("action index out of range".to_string());
        }
        let vid = self.act_vid(t, act_idx);
        Ok(if positive { vid } else { -vid })
    }
}

fn build_base_system<'a>(
    steps: usize,
    spec: &Spec,
    include_init: bool,
    env: &'a BaseEnv,
) -> Result<CnfEmitter<'a, BaseEnv>, String> {
    let total_act = if !spec.actions.is_empty() && steps > 0 {
        steps
            .checked_mul(spec.actions.len())
            .ok_or_else(|| "DIMACS action variable count overflow".to_string())?
    } else {
        0
    };
    let next_id_usize = (env.act_base as usize)
        .checked_add(total_act)
        .ok_or_else(|| "DIMACS variable count overflow".to_string())?;
    let next_id = checked_vid(next_id_usize)?;
    let mut emitter = CnfEmitter::new(next_id, env);

    if include_init {
        for expr in &spec.inits {
            emitter.emit_implies(&[], &to_nnf(expr, false), 0)?;
        }
    }
    for t in 0..=steps {
        for expr in &spec.rules {
            emitter.emit_implies(&[], &to_nnf(expr, false), t)?;
        }
    }
    for t in 0..steps {
        for expr in &spec.transitions {
            emitter.emit_implies(&[], &to_nnf(expr, false), t)?;
        }
        if !spec.actions.is_empty() {
            let step_acts: Vec<i32> = (0..spec.actions.len())
                .map(|ai| env.act_vid(t, ai))
                .collect();
            emitter.clauses.push(step_acts.clone());
            for i in 0..step_acts.len() {
                for j in (i + 1)..step_acts.len() {
                    emitter.clauses.push(vec![-step_acts[i], -step_acts[j]]);
                }
            }
            for (ai, act) in spec.actions.iter().enumerate() {
                let av = env.act_vid(t, ai);
                emitter.emit_implies(&[-av], &to_nnf(&act.guard, false), t)?;
                emitter.emit_implies(&[-av], &to_nnf(&act.effect, false), t)?;
            }
        }
    }
    Ok(emitter)
}

fn make_base_env(spec: &Spec, steps: usize) -> Result<BaseEnv, String> {
    let width = spec.num_atoms;
    let base_val = (steps + 1)
        .checked_mul(width)
        .and_then(|v| v.checked_add(1))
        .ok_or_else(|| "DIMACS variable count overflow".to_string())?;
    Ok(BaseEnv {
        width,
        num_actions: spec.actions.len(),
        act_base: checked_vid(base_val)?,
    })
}

pub fn sanity_cnf(spec: &Spec) -> Result<CompiledCnf, String> {
    let env = make_base_env(spec, 0)?;
    let emitter = build_base_system(0, spec, true, &env)?;
    Ok(CompiledCnf {
        steps: 0,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

pub fn build_safety(
    spec: &Spec,
    k: usize,
    include_init: bool,
    inductive_step: bool,
) -> Result<CompiledCnf, String> {
    let env = make_base_env(spec, k)?;
    let mut emitter = build_base_system(k, spec, include_init, &env)?;
    if inductive_step {
        for forbid_expr in &spec.forbids {
            let neg_forbid = to_nnf(forbid_expr, true);
            for t in 0..k {
                emitter.emit_implies(&[], &neg_forbid, t)?;
            }
        }
    }
    let mut bad_vars = Vec::with_capacity(spec.forbids.len());
    for forbid_expr in &spec.forbids {
        let bv = emitter.fresh();
        bad_vars.push(bv);
        emitter.emit_implies(&[-bv], &to_nnf(forbid_expr, false), k)?;
    }
    emitter.clauses.push(bad_vars);
    Ok(CompiledCnf {
        steps: k,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Assert that action `action_idx` fires at least once within steps `0..k`.
pub fn build_action_reachability_cnf(
    spec: &Spec,
    k: usize,
    action_idx: usize,
) -> Result<CompiledCnf, String> {
    let env = make_base_env(spec, k)?;
    let mut emitter = build_base_system(k, spec, true, &env)?;
    let fire_clause: Vec<i32> = (0..k).map(|t| env.act_vid(t, action_idx)).collect();
    emitter.clauses.push(fire_clause);
    Ok(CompiledCnf {
        steps: k,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Assert that there exists a legal execution from `init` following the exact action sequence `action_indices`.
pub fn build_action_sequence_cnf(
    spec: &Spec,
    action_indices: &[usize],
) -> Result<CompiledCnf, String> {
    let k = action_indices.len();
    let env = make_base_env(spec, k)?;
    let mut emitter = build_base_system(k, spec, true, &env)?;
    for (t, &action_idx) in action_indices.iter().enumerate() {
        if action_idx >= spec.actions.len() {
            return Err("action index out of range".to_string());
        }
        emitter.clauses.push(vec![env.act_vid(t, action_idx)]);
    }
    Ok(CompiledCnf {
        steps: k,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Assert that there exists a legal execution starting from `init` (if `include_init`)
/// constrained by `initial_atoms` at `t = 0`, following `action_indices` at `0..k`,
/// and satisfying `final_atoms` at `t = k`. When `enforce_safety` is true, every
/// `spec.forbids` must be false at every step `0..=k`.
pub fn build_concrete_sequence_cnf(
    spec: &Spec,
    include_init: bool,
    initial_atoms: &[(usize, bool)],
    action_indices: &[usize],
    final_atoms: &[(usize, bool)],
    enforce_safety: bool,
) -> Result<CompiledCnf, String> {
    let k = action_indices.len();
    let env = make_base_env(spec, k)?;
    let mut emitter = build_base_system(k, spec, include_init, &env)?;
    for &(atom_idx, val) in initial_atoms {
        if atom_idx >= spec.num_atoms {
            return Err("initial atom index out of range".to_string());
        }
        emitter
            .clauses
            .push(vec![env.lit_id(0, val, false, atom_idx)?]);
    }
    for (t, &action_idx) in action_indices.iter().enumerate() {
        if action_idx >= spec.actions.len() {
            return Err("action index out of range".to_string());
        }
        emitter.clauses.push(vec![env.act_vid(t, action_idx)]);
    }
    for &(atom_idx, val) in final_atoms {
        if atom_idx >= spec.num_atoms {
            return Err("final atom index out of range".to_string());
        }
        emitter
            .clauses
            .push(vec![env.lit_id(k, val, false, atom_idx)?]);
    }
    if enforce_safety {
        for forbid_expr in &spec.forbids {
            let neg_forbid = to_nnf(forbid_expr, true);
            for t in 0..=k {
                emitter.emit_implies(&[], &neg_forbid, t)?;
            }
        }
    }
    Ok(CompiledCnf {
        steps: k,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Assert that concrete state `state_atoms` has at least one legal successor under `action_idx`
/// (satisfying rules at both states, transitions, action guard, effect, and frames).
pub fn build_state_action_successor_cnf(
    spec: &Spec,
    state_atoms: &[bool],
    action_idx: usize,
) -> Result<CompiledCnf, String> {
    if state_atoms.len() != spec.num_atoms {
        return Err("state atom length mismatch".to_string());
    }
    if action_idx >= spec.actions.len() {
        return Err("action index out of range".to_string());
    }
    let env = make_base_env(spec, 1)?;
    let mut emitter = build_base_system(1, spec, false, &env)?;
    for (atom_idx, &val) in state_atoms.iter().enumerate() {
        emitter
            .clauses
            .push(vec![env.lit_id(0, val, false, atom_idx)?]);
    }
    emitter.clauses.push(vec![env.act_vid(0, action_idx)]);
    Ok(CompiledCnf {
        steps: 1,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

pub fn build_ltl_lasso_cnf(spec: &Spec, with_property: bool) -> Result<CompiledCnf, String> {
    let steps = spec.steps;
    let env = make_base_env(spec, steps)?;
    let mut emitter = build_base_system(steps, spec, true, &env)?;
    let width = spec.num_atoms;

    let mut loop_vars: Vec<(usize, i32)> = Vec::with_capacity(steps);
    for l in 0..steps {
        let lv = emitter.fresh();
        loop_vars.push((l, lv));
        for i in 0..width {
            let vl = (l * width + i + 1) as i32;
            let vk = (steps * width + i + 1) as i32;
            emitter.clauses.push(vec![-lv, -vl, vk]);
            emitter.clauses.push(vec![-lv, vl, -vk]);
        }
    }

    let lvs: Vec<i32> = loop_vars.iter().map(|&(_, lv)| lv).collect();
    emitter.clauses.push(lvs.clone());
    for i in 0..lvs.len() {
        for j in (i + 1)..lvs.len() {
            emitter.clauses.push(vec![-lvs[i], -lvs[j]]);
        }
    }

    let mut in_loop: Vec<i32> = Vec::with_capacity(steps);
    in_loop.push(lvs[0]);
    for t in 1..steps {
        let il = emitter.fresh();
        let prev = in_loop[t - 1];
        let lvt = lvs[t];
        in_loop.push(il);
        emitter.clauses.push(vec![-prev, il]);
        emitter.clauses.push(vec![-lvt, il]);
        emitter.clauses.push(vec![-il, prev, lvt]);
    }

    for justice in &spec.justices {
        let j_nnf = to_nnf(justice, false);
        let j_sats: Vec<i32> = (0..steps).map(|_| emitter.fresh()).collect();
        emitter.clauses.push(j_sats.clone());
        for (t, &jv) in j_sats.iter().enumerate() {
            emitter.clauses.push(vec![-jv, in_loop[t]]);
            emitter.emit_implies(&[-jv], &j_nnf, t)?;
        }
    }

    for (enabled, taken) in &spec.compassions {
        let e_neg_nnf = to_nnf(enabled, true);
        let t_pos_nnf = to_nnf(taken, false);
        let no_e = emitter.fresh();
        let t_sats: Vec<i32> = (0..steps).map(|_| emitter.fresh()).collect();
        let mut disj = Vec::with_capacity(1 + steps);
        disj.push(no_e);
        disj.extend_from_slice(&t_sats);
        emitter.clauses.push(disj);
        for t in 0..steps {
            emitter.emit_implies(&[-no_e, -in_loop[t]], &e_neg_nnf, t)?;
            emitter.clauses.push(vec![-t_sats[t], in_loop[t]]);
            emitter.emit_implies(&[-t_sats[t]], &t_pos_nnf, t)?;
        }
    }

    if !with_property {
        return Ok(CompiledCnf {
            steps,
            num_atoms: spec.num_atoms,
            num_vars: (emitter.next_id - 1) as usize,
            clauses: emitter.clauses,
            loop_vars,
        });
    }

    let mut bad_vars = Vec::new();
    for goal in &spec.eventuallies {
        let bv = emitter.fresh();
        bad_vars.push(bv);
        let neg_goal = to_nnf(goal, true);
        for t in 0..=steps {
            emitter.emit_implies(&[-bv], &neg_goal, t)?;
        }
    }

    for (trig, goal) in &spec.always_eventuallies {
        let pos_trig = to_nnf(trig, false);
        let neg_goal = to_nnf(goal, true);
        let ngf: Vec<i32> = (0..=steps).map(|_| emitter.fresh()).collect();
        emitter.emit_implies(&[-ngf[steps]], &neg_goal, steps)?;
        for t in 0..steps {
            emitter.emit_implies(&[-ngf[t]], &neg_goal, t)?;
            emitter.clauses.push(vec![-ngf[t], ngf[t + 1]]);
        }
        let ngf_loop = emitter.fresh();
        for &(l, lv) in &loop_vars {
            emitter.clauses.push(vec![-ngf_loop, -lv, ngf[l]]);
        }
        for t in 0..steps {
            let bv_pre = emitter.fresh();
            bad_vars.push(bv_pre);
            emitter.clauses.push(vec![-bv_pre, -in_loop[t]]);
            emitter.emit_implies(&[-bv_pre], &pos_trig, t)?;
            emitter.clauses.push(vec![-bv_pre, ngf[t]]);

            let bv_cyc = emitter.fresh();
            bad_vars.push(bv_cyc);
            emitter.clauses.push(vec![-bv_cyc, in_loop[t]]);
            emitter.emit_implies(&[-bv_cyc], &pos_trig, t)?;
            emitter.clauses.push(vec![-bv_cyc, ngf_loop]);
        }
    }

    emitter.clauses.push(bad_vars);
    Ok(CompiledCnf {
        steps,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars,
    })
}

pub enum CompProp<'a> {
    Eventually(&'a BoolAst),
    AlwaysEventually(&'a BoolAst, &'a BoolAst),
}

pub fn build_ltl_completeness_cnf(spec: &Spec, prop: CompProp<'_>) -> Result<CompiledCnf, String> {
    let steps = spec.steps;
    let env = make_base_env(spec, steps)?;
    let mut emitter = build_base_system(steps, spec, true, &env)?;
    let width = spec.num_atoms;

    let mut extra_bools: Vec<Vec<i32>> = vec![Vec::new(); steps + 1];
    let mut extra_onehots: Vec<Vec<Vec<i32>>> = vec![Vec::new(); steps + 1];

    let mut tr: Vec<i32> = Vec::new();
    let is_ae = matches!(prop, CompProp::AlwaysEventually(_, _));
    match prop {
        CompProp::Eventually(goal) => {
            let neg_goal = to_nnf(goal, true);
            for t in 0..=steps {
                emitter.emit_implies(&[], &neg_goal, t)?;
            }
        }
        CompProp::AlwaysEventually(trig, goal) => {
            let pos_trig = to_nnf(trig, false);
            let neg_goal = to_nnf(goal, true);
            tr = (0..=steps).map(|_| emitter.fresh()).collect();
            for t in 0..=steps {
                extra_bools[t].push(tr[t]);
            }
            emitter.emit_implies(&[-tr[0]], &pos_trig, 0)?;
            for t in 0..=steps {
                emitter.emit_implies(&[-tr[t]], &neg_goal, t)?;
            }
            for t in 0..steps {
                emitter.clauses.push(vec![-tr[t], tr[t + 1]]);
                emitter.emit_implies(&[tr[t], -tr[t + 1]], &pos_trig, t + 1)?;
            }
        }
    }

    let r = spec.compassions.len();
    let m = spec.justices.len();
    let mut in_cyc: Vec<i32> = Vec::new();
    let mut avoid: Vec<Vec<i32>> = Vec::new();
    if r > 0 {
        in_cyc = (0..=steps).map(|_| emitter.fresh()).collect();
        avoid = (0..=steps)
            .map(|_| (0..r).map(|_| emitter.fresh()).collect())
            .collect();
        for t in 0..=steps {
            extra_bools[t].push(in_cyc[t]);
            extra_bools[t].extend_from_slice(&avoid[t]);
            if is_ae {
                emitter.clauses.push(vec![-in_cyc[t], tr[t]]);
            }
            for j in 0..r {
                emitter.clauses.push(vec![in_cyc[t], -avoid[t][j]]);
            }
        }
        for t in 0..steps {
            emitter.clauses.push(vec![-in_cyc[t], in_cyc[t + 1]]);
            for j in 0..r {
                emitter
                    .clauses
                    .push(vec![-in_cyc[t], -avoid[t][j], avoid[t + 1][j]]);
                emitter
                    .clauses
                    .push(vec![-in_cyc[t], avoid[t][j], -avoid[t + 1][j]]);
                let e_neg = to_nnf(&spec.compassions[j].0, true);
                emitter.emit_implies(&[-in_cyc[t], -avoid[t][j]], &e_neg, t)?;
            }
        }
    }

    let total_obs = m + r;
    if total_obs >= 2 {
        let ph: Vec<Vec<i32>> = (0..=steps)
            .map(|_| (0..total_obs).map(|_| emitter.fresh()).collect())
            .collect();
        for t in 0..=steps {
            extra_onehots[t].push(ph[t].clone());
            emitter.clauses.push(ph[t].clone());
            for i in 0..total_obs {
                for j in (i + 1)..total_obs {
                    emitter.clauses.push(vec![-ph[t][i], -ph[t][j]]);
                }
            }
        }
        emitter.clauses.push(vec![ph[0][0]]);

        let act_flag: Option<&Vec<i32>> = if r > 0 {
            Some(&in_cyc)
        } else if is_ae {
            Some(&tr)
        } else {
            None
        };
        if let Some(af) = act_flag {
            for t in 0..=steps {
                emitter.clauses.push(vec![af[t], ph[t][0]]);
            }
            for t in 0..steps {
                emitter.clauses.push(vec![af[t], ph[t + 1][0]]);
            }
        }

        for t in 0..steps {
            let mut guard_buf: Vec<i32> = Vec::with_capacity(4);
            for p in 0..total_obs {
                let nxt_p = (p + 1) % total_obs;
                guard_buf.clear();
                if let Some(af) = act_flag {
                    guard_buf.push(-af[t]);
                }
                let base_len = guard_buf.len();

                let mut cyc_clause = guard_buf.clone();
                cyc_clause.extend_from_slice(&[-ph[t][p], ph[t + 1][p], ph[t + 1][nxt_p]]);
                emitter.clauses.push(cyc_clause);

                if p < m {
                    let o_pos = to_nnf(&spec.justices[p], false);
                    let o_neg = to_nnf(&spec.justices[p], true);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][nxt_p]]);
                    emitter.emit_implies(&guard_buf, &o_neg, t)?;
                    guard_buf.truncate(base_len);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][p]]);
                    emitter.emit_implies(&guard_buf, &o_pos, t)?;
                } else {
                    let j = p - m;
                    let t_pos = to_nnf(&spec.compassions[j].1, false);
                    let t_neg = to_nnf(&spec.compassions[j].1, true);
                    let mut c_skip = guard_buf[..base_len].to_vec();
                    c_skip.extend_from_slice(&[-ph[t][p], ph[t + 1][nxt_p], -avoid[t][j]]);
                    emitter.clauses.push(c_skip);

                    guard_buf.truncate(base_len);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][nxt_p]]);
                    emitter.emit_implies(&guard_buf, &t_neg, t)?;

                    guard_buf.truncate(base_len);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][p], avoid[t][j]]);
                    emitter.emit_implies(&guard_buf, &t_pos, t)?;
                }
            }
        }
    }

    let bool_slots: Vec<usize> = spec
        .decls
        .iter()
        .filter(|d| d.kind == DeclKind::Bool)
        .map(|d| d.atom_slots[0])
        .collect();
    let onehot_slots: Vec<&Vec<usize>> = spec
        .decls
        .iter()
        .filter(|d| d.kind != DeclKind::Bool)
        .map(|d| &d.atom_slots)
        .collect();

    struct Vert {
        bools: Vec<i32>,
        onehots: Vec<Vec<i32>>,
    }
    let mut verts = Vec::with_capacity(steps + 1);
    for t in 0..=steps {
        let base = (t * width + 1) as i32;
        let mut bools: Vec<i32> = bool_slots.iter().map(|&s| base + s as i32).collect();
        bools.extend_from_slice(&extra_bools[t]);
        let mut onehots: Vec<Vec<i32>> = onehot_slots
            .iter()
            .map(|grp| grp.iter().map(|&s| base + s as i32).collect())
            .collect();
        onehots.extend(extra_onehots[t].iter().cloned());
        verts.push(Vert { bools, onehots });
    }

    for i in 0..=steps {
        for j in (i + 1)..=steps {
            let mut diffs = Vec::new();
            for (&bi, &bj) in verts[i].bools.iter().zip(verts[j].bools.iter()) {
                let d = emitter.fresh();
                diffs.push(d);
                emitter.clauses.push(vec![-d, bi, bj]);
                emitter.clauses.push(vec![-d, -bi, -bj]);
            }
            for (gi, gj) in verts[i].onehots.iter().zip(verts[j].onehots.iter()) {
                let d = emitter.fresh();
                diffs.push(d);
                for (&bi, &bj) in gi.iter().zip(gj.iter()) {
                    emitter.clauses.push(vec![-d, -bi, -bj]);
                }
            }
            emitter.clauses.push(diffs);
        }
    }

    Ok(CompiledCnf {
        steps,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Concrete evaluation matching `domain_tv._eval_a` (used on SAT witnesses in `tv.rs`).
pub fn eval_ast(
    node: &BoolAst,
    s_atoms: &[bool],
    s2_atoms: Option<&[bool]>,
    action: Option<&str>,
) -> Result<bool, String> {
    match node {
        BoolAst::Const(v) => Ok(*v),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => {
            let layer = if *is_next {
                s2_atoms.ok_or_else(|| "next-state literal evaluated without s'".to_string())?
            } else {
                s_atoms
            };
            let raw = layer[*atom_idx];
            Ok(if *positive { raw } else { !raw })
        }
        BoolAst::ActionTaken { positive, name, .. } => {
            let eq = action == Some(name.as_str());
            Ok(if *positive { eq } else { !eq })
        }
        BoolAst::Not(sub) => Ok(!eval_ast(sub, s_atoms, s2_atoms, action)?),
        BoolAst::And(items) => {
            for x in items {
                if !eval_ast(x, s_atoms, s2_atoms, action)? {
                    return Ok(false);
                }
            }
            Ok(true)
        }
        BoolAst::Or(items) => {
            for x in items {
                if eval_ast(x, s_atoms, s2_atoms, action)? {
                    return Ok(true);
                }
            }
            Ok(false)
        }
        BoolAst::Imp(lhs, rhs) => {
            if !eval_ast(lhs, s_atoms, s2_atoms, action)? {
                Ok(true)
            } else {
                eval_ast(rhs, s_atoms, s2_atoms, action)
            }
        }
        BoolAst::Iff { lhs, rhs, negated } => {
            let l = eval_ast(lhs, s_atoms, s2_atoms, action)?;
            let r = eval_ast(rhs, s_atoms, s2_atoms, action)?;
            Ok((l == r) != *negated)
        }
    }
}

#[cfg(test)]
mod phase_tests;

#[cfg(test)]
pub(crate) fn transition_clauses(spec: &Spec) -> u64 {
    let count = |steps| {
        let env = make_base_env(spec, steps).unwrap();
        build_base_system(steps, spec, false, &env).unwrap().clauses.len()
    };
    (count(1) - count(0)) as u64
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    #[test]
    fn nnf_and_safety_dimacs_sanity() {
        let j = parse_json(
            r#"{
                "mode":"bmc","steps":1,
                "decls":[{"name":"ok","kind":"bool","values":[]}],
                "atoms":[["ok",null]],
                "inits":[["lit",true,false,0]],
                "rules":[["const",true]],
                "transitions":[["lit",true,true,0]],
                "actions":[],
                "forbids":[["lit",false,false,0]],
                "eventuallies":[],
                "always_eventuallies":[],
                "justices":[],
                "compassions":[]
            }"#,
        )
        .unwrap();
        let sp = Spec::from_json(&j).unwrap();
        let c0 = build_safety(&sp, 0, true, false).unwrap();
        let dim = String::from_utf8(c0.to_dimacs_bytes()).unwrap();
        assert!(dim.starts_with("p cnf "));
        assert!(c0.num_vars >= 2);
    }
}

/// Protocol-9 `ast_nodes` decoding: a DAG decodes to the same trees as the inline encoding, and a
/// malformed table is an error (never a panic, loop or unbounded expansion).
#[cfg(test)]
mod ast_nodes_tests {
    use std::collections::HashMap;

    use super::*;
    use crate::json::parse_json;
    use crate::tv::BSemantics;

    /// Independent test-side encoder: hash-cons one inline AST into `tab` (post-order, children
    /// replaced by indices of earlier entries, structurally equal entries shared).
    fn dagify(node: &Json, tab: &mut Vec<Json>, memo: &mut HashMap<String, usize>) -> Json {
        let arr = node.as_array().expect("inline AST node is an array");
        let mut out = arr.to_vec();
        match arr[0].as_str().expect("tag") {
            "not" => out[1] = dagify(&arr[1], tab, memo),
            "and" | "or" => {
                let items = arr[1].as_array().expect("items").iter().map(|c| dagify(c, tab, memo)).collect();
                out[1] = Json::Array(items);
            }
            "imp" | "iff" => {
                out[1] = dagify(&arr[1], tab, memo);
                out[2] = dagify(&arr[2], tab, memo);
            }
            _ => {}
        }
        let entry = Json::Array(out);
        let key = entry.to_json_string();
        let idx = *memo.entry(key).or_insert_with(|| {
            tab.push(entry);
            tab.len() - 1
        });
        Json::Int(idx as i64)
    }

    fn set(obj: &mut Json, key: &str, v: Json) {
        let Json::Object(fields) = obj else { panic!("object") };
        fields.iter_mut().find(|(k, _)| k == key).expect(key).1 = v;
    }

    /// Rewrite every AST position of a serialized `Spec` (`sem == false`) or `BSemantics` into table
    /// references, append `ast_nodes`, and return the table size and the inline node count.
    fn to_dag(inline: &Json, sem: bool) -> (Json, usize) {
        let mut out = inline.clone();
        let mut tab = Vec::new();
        let mut memo = HashMap::new();
        let lists: &[&str] = if sem {
            &["eventuallies", "justices"]
        } else {
            &["inits", "rules", "transitions", "forbids", "eventuallies", "justices"]
        };
        for &k in lists {
            let v = inline.get(k).unwrap().as_array().unwrap();
            set(&mut out, k, Json::Array(v.iter().map(|x| dagify(x, &mut tab, &mut memo)).collect()));
        }
        for k in ["always_eventuallies", "compassions"] {
            let v = inline.get(k).unwrap().as_array().unwrap();
            let pairs = v
                .iter()
                .map(|p| Json::Array(p.as_array().unwrap().iter().map(|x| dagify(x, &mut tab, &mut memo)).collect()))
                .collect();
            set(&mut out, k, Json::Array(pairs));
        }
        let (arr_key, fields): (&str, &[&str]) = if sem { ("transitions", &["rel"]) } else { ("actions", &["guard", "effect"]) };
        let mut items = inline.get(arr_key).unwrap().as_array().unwrap().to_vec();
        for it in &mut items {
            for &f in fields {
                let r = dagify(it.get(f).unwrap(), &mut tab, &mut memo);
                set(it, f, r);
            }
        }
        set(&mut out, arr_key, Json::Array(items));
        if sem {
            for k in ["init", "assume", "bad"] {
                let r = dagify(inline.get(k).unwrap(), &mut tab, &mut memo);
                set(&mut out, k, r);
            }
        }
        let n = tab.len();
        let Json::Object(fields) = &mut out else { unreachable!() };
        fields.push(("ast_nodes".to_string(), Json::Array(tab)));
        (out, n)
    }

    const SPEC: &str = r#"{
        "mode":"ltl","steps":2,
        "decls":[{"name":"a","kind":"bool","values":[]},{"name":"b","kind":"bool","values":[]}],
        "atoms":[["a",null],["b",null]],
        "inits":[["and",[["lit",false,false,0],["lit",false,false,1]]]],
        "rules":[["or",[["lit",true,false,0],["not",["lit",true,false,1]],["and",[]]]]],
        "transitions":[["imp",["lit",true,false,0],["lit",true,true,0]]],
        "actions":[
            {"name":"go","guard":["not",["lit",true,false,0]],"effect":["and",[["lit",true,true,0],["iff",["lit",true,true,1],["lit",true,false,1],false]]]},
            {"name":"flip","guard":["const",true],"effect":["iff",["lit",true,true,1],["lit",true,false,1],true]}
        ],
        "forbids":[["and",[["lit",true,false,0],["lit",true,false,1]]]],
        "eventuallies":[["lit",true,false,0]],
        "always_eventuallies":[[["act",true,"go",0],["lit",true,false,0]]],
        "justices":[["act",true,"go",0],["act",false,"flip",1]],
        "compassions":[[["not",["lit",true,false,0]],["act",true,"flip",1]]]
    }"#;

    const SEM: &str = r#"{
        "mode":"ltl","horizon":2,
        "vars":[{"name":"a","kind":"bool"},{"name":"st","kind":"enum","values":["s0","s1"]},{"name":"n","kind":"int","values":[0,1,2]}],
        "init":["and",[["cur","a",false],["cur","st","s0"],["cur","n",0]]],
        "assume":["const",true],
        "bad":["and",[["cur","a",true],["cur","n",2]]],
        "transitions":[
            {"name":"go","label":"go","rel":["and",[["cur","st","s0"],["next","st","s1"],["next","a",true],["not",["next","n",0]]]]},
            {"name":"back","label":"back","rel":["or",[["and",[["cur","st","s1"],["next","st","s0"]]],["and",[]]]]}
        ],
        "eventuallies":[["cur","st","s1"]],
        "always_eventuallies":[[["action","go"],["cur","st","s1"]]],
        "justices":[["action","go"]],
        "compassions":[[["cur","st","s0"],["action","back"]]]
    }"#;

    fn spec_dbg(j: &Json) -> Result<String, String> {
        Spec::from_json(j).map(|s| format!("{s:?}"))
    }

    fn sem_dbg(j: &Json) -> Result<String, String> {
        BSemantics::from_json(j).map(|s| format!("{s:?}"))
    }

    #[test]
    fn spec_dag_decodes_to_the_inline_tree() {
        let inline = parse_json(SPEC).unwrap();
        let (dag, n) = to_dag(&inline, false);
        let line = dag.to_json_string();
        assert!(line.len() < inline.to_json_string().len(), "sharing must shrink the request");
        assert!(n > 10, "fixture must exercise the table ({n} entries)");
        let want = spec_dbg(&inline).unwrap();
        assert_eq!(spec_dbg(&parse_json(&line).unwrap()).unwrap(), want);
        // Inline trees and references may be mixed in one object, also inside a table entry.
        let mut mixed = dag.clone();
        set(&mut mixed, "inits", inline.get("inits").unwrap().clone());
        let Json::Object(f) = &mut mixed else { unreachable!() };
        let tab = &mut f.iter_mut().find(|(k, _)| k == "ast_nodes").unwrap().1;
        let Json::Array(t) = tab else { unreachable!() };
        t.push(parse_json(r#"["not",["not",["lit",true,true,0]]]"#).unwrap());
        let last = t.len() as i64 - 1;
        set(&mut mixed, "eventuallies", Json::Array(vec![Json::Int(last)]));
        let mut want_mixed = inline.clone();
        set(&mut want_mixed, "eventuallies", parse_json(r#"[["not",["not",["lit",true,true,0]]]]"#).unwrap());
        assert_eq!(spec_dbg(&mixed).unwrap(), spec_dbg(&want_mixed).unwrap());
    }

    #[test]
    fn semantics_dag_decodes_to_the_inline_tree() {
        let inline = parse_json(SEM).unwrap();
        let (dag, n) = to_dag(&inline, true);
        assert!(n > 10, "fixture must exercise the table ({n} entries)");
        let line = dag.to_json_string();
        assert!(line.len() < inline.to_json_string().len(), "sharing must shrink the request");
        assert_eq!(sem_dbg(&parse_json(&line).unwrap()).unwrap(), sem_dbg(&inline).unwrap());
    }

    /// `SPEC` with `inits` = `[root]` and table `tab` (other AST fields inline).
    fn spec_with(tab: &str, root: &str) -> Json {
        let mut j = parse_json(SPEC).unwrap();
        set(&mut j, "inits", parse_json(&format!("[{root}]")).unwrap());
        let Json::Object(f) = &mut j else { unreachable!() };
        f.push(("ast_nodes".to_string(), parse_json(tab).unwrap()));
        j
    }

    fn sem_with(tab: &str, root: &str) -> Json {
        let mut j = parse_json(SEM).unwrap();
        set(&mut j, "init", parse_json(root).unwrap());
        let Json::Object(f) = &mut j else { unreachable!() };
        f.push(("ast_nodes".to_string(), parse_json(tab).unwrap()));
        j
    }

    #[test]
    fn malformed_references_are_errors() {
        // entry 0: leaf; 1: refers to itself; 2: forward ref; 3: negative; 4: past the end; 5: ref-to-ref root.
        let st = r#"[["lit",true,false,0],["not",1],["not",3],["not",-1],["and",[0,99]]]"#;
        let cases: [(&str, &str); 7] = [
            ("1", "node reference 1 out of range (must be in 0..1)"),
            ("2", "node reference 3 out of range (must be in 0..2)"),
            ("3", "node reference -1 out of range (must be in 0..3)"),
            ("4", "node reference 99 out of range (must be in 0..4)"),
            ("5", "node reference 5 out of range (must be in 0..5)"),
            ("-7", "node reference -7 out of range (must be in 0..5)"),
            ("[\"not\",9223372036854775807]", "node reference 9223372036854775807 out of range (must be in 0..5)"),
        ];
        for (root, want) in cases {
            let e = spec_dbg(&spec_with(st, root)).expect_err(root);
            assert_eq!(e, format!("BoolAst {want}"), "root {root}");
        }
        assert_eq!(spec_dbg(&spec_with(st, "0")).map(|_| ()), Ok(()));
        // A table entry that is itself a reference.
        let e = spec_dbg(&spec_with("[[\"const\",true],0]", "1")).unwrap_err();
        assert_eq!(e, "BoolAst node must be JSON array");
        // A reference without a table, and a table that is not an array.
        let mut no_tab = parse_json(SPEC).unwrap();
        set(&mut no_tab, "inits", parse_json("[0]").unwrap());
        assert_eq!(spec_dbg(&no_tab).unwrap_err(), "BoolAst node reference without ast_nodes table");
        assert_eq!(spec_dbg(&spec_with("{}", "[\"const\",true]")).unwrap_err(), "spec.ast_nodes must be a JSON array");
        // An empty table accepts only inline trees.
        assert_eq!(spec_dbg(&spec_with("[]", "0")).unwrap_err(), "BoolAst node reference 0 out of range (must be in 0..0)");
        assert!(spec_dbg(&spec_with("[]", "[\"const\",true]")).is_ok());

        let tt = r#"[["cur","a",false],["not",1],["not",2],["and",[0,7]]]"#;
        for (root, want) in [
            ("1", "node reference 1 out of range (must be in 0..1)"),
            ("2", "node reference 2 out of range (must be in 0..2)"),
            ("3", "node reference 7 out of range (must be in 0..3)"),
            ("-1", "node reference -1 out of range (must be in 0..4)"),
            ("4", "node reference 4 out of range (must be in 0..4)"),
        ] {
            assert_eq!(sem_dbg(&sem_with(tt, root)).unwrap_err(), format!("BExpr {want}"), "root {root}");
        }
        assert!(sem_dbg(&sem_with(tt, "0")).is_ok());
        let mut no_tab = parse_json(SEM).unwrap();
        set(&mut no_tab, "bad", Json::Int(0));
        assert_eq!(sem_dbg(&no_tab).unwrap_err(), "BExpr node reference without ast_nodes table");
        assert_eq!(sem_dbg(&sem_with("null", "0")).unwrap_err(), "sem.ast_nodes must be a JSON array");
        // The inline-only decoders used by refine mapping predicates / the structure terminal take no table.
        assert_eq!(BoolAst::from_json(&Json::Int(0)).unwrap_err(), "BoolAst node reference without ast_nodes table");
    }

    /// A chain of `n` nested `not`s over one leaf, as table entries 0..=n; root is entry n.
    fn not_chain(n: usize, leaf: &str) -> String {
        let mut t = vec![leaf.to_string()];
        t.extend((0..n).map(|i| format!("[\"not\",{i}]")));
        format!("[{}]", t.join(","))
    }

    /// The same chains, inline.
    fn not_chain_inline(n: usize, leaf: &str) -> String {
        format!("{}{leaf}{}", "[\"not\",".repeat(n), "]".repeat(n))
    }

    /// A chain of `n` nested single-item `and`s (two JSON levels each).
    fn and_chain(n: usize, leaf: &str) -> String {
        let mut t = vec![leaf.to_string()];
        t.extend((0..n).map(|i| format!("[\"and\",[{i}]]")));
        format!("[{}]", t.join(","))
    }

    fn and_chain_inline(n: usize, leaf: &str) -> String {
        format!("{}{leaf}{}", "[\"and\",[".repeat(n), "]]".repeat(n))
    }

    /// Decode `owner_json` (a Spec when `sem == false`) placed under `wrap` extra object levels, as
    /// in a request (`{"payload":{"spec":..}}`), so the decoder must add the enclosing depth.
    fn decode_wrapped(owner_json: &str, sem: bool, wrap: usize) -> Result<(), String> {
        let doc = format!("{}{owner_json}{}", "{\"k\":".repeat(wrap), "}".repeat(wrap));
        let j = parse_json(&doc)?;
        let mut o = &j;
        for _ in 0..wrap {
            o = o.get("k").unwrap();
        }
        if sem {
            BSemantics::from_json_at(o, wrap).map(|_| ())
        } else {
            Spec::from_json_at(o, wrap).map(|_| ())
        }
    }

    /// Spec with `inits = [root]` (and, for the DAG form, the table), as a JSON string.
    fn spec_text(root: &str, tab: Option<&str>) -> String {
        let mut j = parse_json(SPEC).unwrap();
        set(&mut j, "inits", Json::Array(vec![Json::Str("@@ROOT@@".into())]));
        let mut out = j.to_json_string().replace("\"@@ROOT@@\"", root);
        if let Some(t) = tab {
            out = format!("{},\"ast_nodes\":{t}}}", &out[..out.len() - 1]);
        }
        out
    }

    fn sem_text(root: &str, tab: Option<&str>) -> String {
        let mut j = parse_json(SEM).unwrap();
        set(&mut j, "init", Json::Str("@@ROOT@@".into()));
        let mut out = j.to_json_string().replace("\"@@ROOT@@\"", root);
        if let Some(t) = tab {
            out = format!("{},\"ast_nodes\":{t}}}", &out[..out.len() - 1]);
        }
        out
    }

    /// A DAG is accepted exactly when its inline form is: the decoder counts the request nesting
    /// around the object, the levels of the tree (`not` 1, `and` item 2) and the leaf's elements,
    /// as the JSON parser does for the inline encoding. Checked at the boundary for `not` and `and`
    /// chains, Spec and BSemantics roots, and three enclosing depths.
    #[test]
    fn depth_limit_matches_the_inline_encoding_exactly() {
        let body = || {
            let lit = r#"["lit",true,false,0]"#;
            let cur = r#"["cur","a",true]"#;
            for wrap in [0usize, 1, 2] {
                // Spec: `inits` items sit at wrap + 2; BSemantics: `init` at wrap + 1.
                for (sem, leaf, root_depth) in [(false, lit, wrap + 2), (true, cur, wrap + 1)] {
                    let text = |root: &str, tab: Option<&str>| if sem { sem_text(root, tab) } else { spec_text(root, tab) };
                    // Leaf elements at root_depth + levels + 1 must be <= MAX_AST_DEPTH.
                    let not_max = MAX_AST_DEPTH - 1 - root_depth;
                    let and_max = (MAX_AST_DEPTH - 1 - root_depth) / 2;
                    for (max, chains) in [
                        (not_max, (not_chain as fn(usize, &str) -> String, not_chain_inline as fn(usize, &str) -> String)),
                        (and_max, (and_chain, and_chain_inline)),
                    ] {
                        let mut seen = Vec::new();
                        for n in [max - 1, max, max + 1, max + 2] {
                            let inline = decode_wrapped(&text(&chains.1(n, leaf), None), sem, wrap);
                            let dag = decode_wrapped(&text(&n.to_string(), Some(&chains.0(n, leaf))), sem, wrap);
                            assert_eq!(inline.is_ok(), dag.is_ok(), "wrap {wrap} sem {sem} n {n}: {inline:?} / {dag:?}");
                            if let Err(e) = &dag {
                                assert!(e.contains("nesting too deep"), "{e}");
                            }
                            seen.push(dag.is_ok());
                        }
                        assert_eq!(seen, [true, true, false, false], "wrap {wrap} sem {sem} max {max}");
                    }
                }
            }
        };
        // The test harness thread has 2 MiB; the worker runs commands on a 64 MiB thread (main.rs).
        std::thread::Builder::new().stack_size(64 << 20).spawn(body).unwrap().join().unwrap();
    }

    #[test]
    fn shared_expansion_is_bounded_in_bytes() {
        let node = std::mem::size_of::<BoolAst>();
        // Entry i = and[i-1, i-1]: 41 entries describe 2^41 leaves.
        let leaf = r#"["lit",true,false,0]"#;
        let mut t = vec![leaf.to_string()];
        t.extend((0..40).map(|i| format!("[\"and\",[{i},{i}]]")));
        let tab = parse_json(&format!("[{}]", t.join(","))).unwrap();
        let nodes = tab.as_array().unwrap();
        let small = AstNodes::with_budget(nodes, 1 << 20);
        let e = BoolAst::from_json_in(&Json::Int(40), Some(&small), nodes.len(), 0).unwrap_err();
        assert_eq!(e, format!("BoolAst expansion of ast_nodes exceeds {MAX_AST_EXPANDED_BYTES} bytes"));
        // Exact accounting: entry 8 = 2^8 leaves and 2^8 - 1 `and`s; a leaf costs its tag, an `and`
        // its tag and its two-item vector (each node's own slot is in its parent's vector; the
        // root's slot belongs to the caller).
        let cost = 256 * 3 + 255 * (3 + 2 * node);
        assert!(BoolAst::from_json_in(&Json::Int(8), Some(&AstNodes::with_budget(nodes, cost)), nodes.len(), 0).is_ok());
        assert!(BoolAst::from_json_in(&Json::Int(8), Some(&AstNodes::with_budget(nodes, cost - 1)), nodes.len(), 0).is_err());

        // A long action name shared through doubling levels: 2^20 copies of 64 KiB would be 64 GiB;
        // the name's bytes are charged before each copy is made.
        let name = "x".repeat(64 << 10);
        let mut t = vec![format!("[\"act\",true,\"{name}\",0]")];
        t.extend((0..20).map(|i| format!("[\"or\",[{i},{i}]]")));
        let tab = parse_json(&format!("[{}]", t.join(","))).unwrap();
        let nodes = tab.as_array().unwrap();
        let mb = AstNodes::with_budget(nodes, 1 << 20);
        let e = BoolAst::from_json_in(&Json::Int(20), Some(&mb), nodes.len(), 0).unwrap_err();
        assert!(e.ends_with("bytes"), "{e}");
        // One copy costs the tag and the name.
        let one = 3 + (64 << 10);
        assert!(BoolAst::from_json_in(&Json::Int(0), Some(&AstNodes::with_budget(nodes, one)), nodes.len(), 0).is_ok());
        assert!(BoolAst::from_json_in(&Json::Int(0), Some(&AstNodes::with_budget(nodes, one - 1)), nodes.len(), 0).is_err());

        // The same table through the real decoder (Spec::from_json_at) with the default budget:
        // the vector reserved for a huge item list is charged before it is allocated.
        let wide = format!("[[\"const\",true],[\"and\",[{}]]]", vec!["0"; 1000].join(","));
        let owner = parse_json(&spec_text("1", Some(&wide))).unwrap();
        let tab = AstNodes::from_owner(&owner, "spec", MAX_AST_EXPANDED_BYTES).unwrap().unwrap();
        assert_eq!((tab.len(), tab.budget.get()), (2, MAX_AST_EXPANDED_BYTES));
        let tight = AstNodes::with_budget(tab.nodes, 1000 * node);
        assert!(BoolAst::from_json_in(&Json::Int(1), Some(&tight), 2, 0).is_err(), "vector + node > budget");
        assert!(Spec::from_json(&owner).is_ok());
    }

    fn with_table(obj: &mut Json) {
        let Json::Object(fields) = obj else { panic!("object") };
        fields.push(("ast_nodes".to_string(), parse_json(r#"[["const",true]]"#).unwrap()));
    }

    /// The containers whose reservation is charged hold exactly that many slots: none grows past
    /// its charge while it is filled.
    #[test]
    fn root_containers_are_allocated_as_charged() {
        let k = 1000usize; // not a power of two, so a growing `Vec` would end with spare capacity
        let refs = Json::Array(vec![Json::Int(0); k]);
        let pairs = Json::Array(vec![Json::Array(vec![Json::Int(0), Json::Int(0)]); k]);
        let mut j = parse_json(SPEC).unwrap();
        with_table(&mut j);
        for key in ["inits", "rules", "transitions", "forbids", "eventuallies", "justices"] {
            set(&mut j, key, refs.clone());
        }
        for key in ["always_eventuallies", "compassions"] {
            set(&mut j, key, pairs.clone());
        }
        let spec = Spec::from_json(&j).unwrap();
        for (key, v) in [
            ("inits", &spec.inits),
            ("rules", &spec.rules),
            ("transitions", &spec.transitions),
            ("forbids", &spec.forbids),
            ("eventuallies", &spec.eventuallies),
            ("justices", &spec.justices),
        ] {
            assert_eq!((v.len(), v.capacity()), (k, k), "{key}");
        }
        for (key, v) in [("always_eventuallies", &spec.always_eventuallies), ("compassions", &spec.compassions)] {
            assert_eq!((v.len(), v.capacity()), (k, k), "{key}");
        }

        let mut j = parse_json(SEM).unwrap();
        with_table(&mut j);
        for key in ["eventuallies", "justices"] {
            set(&mut j, key, refs.clone());
        }
        for key in ["always_eventuallies", "compassions"] {
            set(&mut j, key, pairs.clone());
        }
        let sem = crate::tv::BSemantics::from_json(&j).unwrap();
        for (key, v) in [("eventuallies", &sem.eventuallies), ("justices", &sem.justices)] {
            assert_eq!((v.len(), v.capacity()), (k, k), "{key}");
        }
        for (key, v) in [("always_eventuallies", &sem.always_eventuallies), ("compassions", &sem.compassions)] {
            assert_eq!((v.len(), v.capacity()), (k, k), "{key}");
        }
    }

    /// Smallest budget with which `decode` succeeds (it is monotone in the budget).
    fn min_budget(decode: impl Fn(usize) -> bool) -> usize {
        let (mut lo, mut hi) = (0usize, 1usize << 30);
        assert!(decode(hi));
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            if decode(mid) {
                hi = mid;
            } else {
                lo = mid + 1;
            }
        }
        lo
    }

    /// The vectors the decoder reserves for an object's root lists, pair lists, actions and
    /// transitions are charged (before they are allocated), so `k` references to a cheap shared
    /// node cost `k` slots plus `k` copies of the node.
    #[test]
    fn root_containers_are_charged() {
        let node = std::mem::size_of::<BoolAst>();
        let pair = std::mem::size_of::<(BoolAst, BoolAst)>();
        let k = 1000usize;
        let refs = |n: usize| Json::Array(vec![Json::Int(0); n]);
        let pairs = |n: usize| Json::Array(vec![Json::Array(vec![Json::Int(0), Json::Int(0)]); n]);
        let spec_cost = |key: &str, v: Json| {
            let mut j = parse_json(SPEC).unwrap();
            with_table(&mut j);
            set(&mut j, key, v);
            if let Err(e) = Spec::from_json_with_budget(&j, 0, 1 << 30) {
                panic!("{key}: {e}");
            }
            min_budget(|b| Spec::from_json_with_budget(&j, 0, b).is_ok())
        };
        // `const` (5 bytes) per copy.
        for key in ["inits", "rules", "transitions", "forbids", "eventuallies", "justices"] {
            assert_eq!(spec_cost(key, refs(k)) - spec_cost(key, refs(0)), k * (node + 5), "{key}");
        }
        for key in ["always_eventuallies", "compassions"] {
            assert_eq!(spec_cost(key, pairs(k)) - spec_cost(key, pairs(0)), k * (pair + 10), "{key}");
        }
        // The fixture's two actions (referenced by its properties) plus `n` more.
        let actions = |n: usize| {
            let mut v = parse_json(SPEC).unwrap().get("actions").and_then(Json::as_array).unwrap().to_vec();
            v.extend((0..n).map(|i| parse_json(&format!(r#"{{"name":"x{i:04}","guard":0,"effect":0}}"#)).unwrap()));
            Json::Array(v)
        };
        let act = std::mem::size_of::<ActionSpec>();
        assert_eq!(spec_cost("actions", actions(k)) - spec_cost("actions", actions(0)), k * (act + 10));

        let bnode = std::mem::size_of::<crate::tv::BExpr>();
        let bpair = std::mem::size_of::<(crate::tv::BExpr, crate::tv::BExpr)>();
        let sem_cost = |key: &str, v: Json| {
            let mut j = parse_json(SEM).unwrap();
            with_table(&mut j);
            set(&mut j, key, v);
            if let Err(e) = crate::tv::BSemantics::from_json_with_budget(&j, 0, 1 << 30) {
                panic!("{key}: {e}");
            }
            min_budget(|b| crate::tv::BSemantics::from_json_with_budget(&j, 0, b).is_ok())
        };
        for key in ["eventuallies", "justices"] {
            assert_eq!(sem_cost(key, refs(k)) - sem_cost(key, refs(0)), k * (bnode + 5), "{key}");
        }
        for key in ["always_eventuallies", "compassions"] {
            assert_eq!(sem_cost(key, pairs(k)) - sem_cost(key, pairs(0)), k * (bpair + 10), "{key}");
        }
        let trans = |n: usize| {
            let mut v = parse_json(SEM).unwrap().get("transitions").and_then(Json::as_array).unwrap().to_vec();
            v.extend((0..n).map(|i| parse_json(&format!(r#"{{"name":"t{i:04}","label":"t","rel":0}}"#)).unwrap()));
            Json::Array(v)
        };
        let bt = std::mem::size_of::<crate::tv::BTransition>();
        assert_eq!(sem_cost("transitions", trans(k)) - sem_cost("transitions", trans(0)), k * (bt + 5));

        // A long list of references to one cheap node is refused by its reservation alone.
        let mut j = parse_json(SPEC).unwrap();
        with_table(&mut j);
        set(&mut j, "forbids", refs(1 << 16));
        let e = Spec::from_json_with_budget(&j, 0, (1 << 16) * node - 1).unwrap_err();
        assert_eq!(e, format!("BoolAst expansion of ast_nodes exceeds {MAX_AST_EXPANDED_BYTES} bytes"));
    }
}

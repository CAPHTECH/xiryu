//! Parallel 1-step DRAT Translation Validation (`tv`).
//!
//! Architectural invariant: Side B uses an independent Tseitin encoder (`BEncoder`)
//! that shares NO CNF-construction code with Side A (`cnf::CnfEmitter`). Every
//! UNSAT equivalence obligation is certified by `xiryu-kernel` via `solver::solve_and_certify`.

use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::Instant;

use crate::cnf::{
    charge_reservation, checked_vid, eval_ast, make_and, make_or, resolve_ast_node, run_scoped_workers,
    AstNodes, BoolAst, CompiledCnf, CnfEmitter, Decl, DeclKind, EmitterEnv, Mode, Spec, Val,
    MAX_AST_EXPANDED_BYTES,
};
use crate::json::{Json, MAX_AST_DEPTH};

/// `sorted(map(str, values))[:12]` as Python prints it (`domain_tv` messages).
fn py_sorted_values(values: &[Val]) -> String {
    let mut v: Vec<String> = values
        .iter()
        .map(|x| match x {
            Val::Bool(b) => if *b { "True" } else { "False" }.to_owned(),
            Val::Enum(s) => s.clone(),
            Val::Int(i) => i.to_string(),
        })
        .collect();
    v.sort();
    v.truncate(12);
    crate::config_extract::py_repr_list(&v)
}
use crate::solver::{solve_and_certify, verify_kernel_protocol, SolveError, SolveOutcome, SolverConfig};

#[derive(Debug, Clone)]
pub struct BVar {
    pub name: String,
    pub kind: DeclKind,
    pub values: Vec<Val>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum BExpr {
    Const(bool),
    Cur(usize, usize),   // (var_idx, val_idx)
    Next(usize, usize),  // (var_idx, val_idx)
    Action(usize),       // action_idx in `sem.transitions`
    Not(Box<BExpr>),
    And(Vec<BExpr>),
    Or(Vec<BExpr>),
}

#[derive(Debug, Clone)]
pub struct BTransition {
    pub name: String,
    pub label: String,
    pub rel: BExpr,
}

#[derive(Debug, Clone)]
pub struct BSemantics {
    pub mode: Mode,
    pub horizon: usize,
    pub vars: Vec<BVar>,
    pub init: BExpr,
    pub assume: BExpr,
    pub bad: BExpr,
    pub transitions: Vec<BTransition>,
    pub eventuallies: Vec<BExpr>,
    pub always_eventuallies: Vec<(BExpr, BExpr)>,
    pub justices: Vec<BExpr>,
    pub compassions: Vec<(BExpr, BExpr)>,
}

impl BExpr {
    pub fn from_json(
        j: &Json,
        var_by_name: &HashMap<String, usize>,
        vars: &[BVar],
        trans_names: Option<&[String]>,
    ) -> Result<Self, String> {
        Self::from_json_in(j, var_by_name, vars, trans_names, None, 0, 0)
    }

    /// Inline tree or (protocol 9) a reference into the hash-consed `ast_nodes` table; see
    /// [`AstNodes`]. `bound` / `depth` as in [`BoolAst::from_json_in`].
    #[allow(clippy::too_many_arguments)]
    pub fn from_json_in<'a>(
        j: &'a Json,
        var_by_name: &HashMap<String, usize>,
        vars: &[BVar],
        trans_names: Option<&[String]>,
        tab: Option<&AstNodes<'a>>,
        bound: usize,
        depth: usize,
    ) -> Result<Self, String> {
        Self::from_json_cached(j, var_by_name, vars, trans_names, tab, bound, depth, None).map(|(e, _)| e)
    }

    #[allow(clippy::too_many_arguments)]
    fn from_json_cached<'a>(
        j: &'a Json,
        var_by_name: &HashMap<String, usize>,
        vars: &[BVar],
        trans_names: Option<&[String]>,
        tab: Option<&AstNodes<'a>>,
        bound: usize,
        depth: usize,
        mut cache: Option<&mut [Option<(BExpr, usize, usize)>]>,
    ) -> Result<(Self, usize), String> {
        let cache_idx = if let (Some(t), Json::Int(i)) = (tab, j) {
            let idx = usize::try_from(*i)
                .ok()
                .filter(|&x| x < bound)
                .ok_or_else(|| format!("BExpr node reference {i} out of range (must be in 0..{bound})"))?;
            if let Some(Some((expr, cost, rel_depth))) = cache.as_deref().and_then(|c| c.get(idx)) {
                if depth + *rel_depth > MAX_AST_DEPTH {
                    return Err(format!(
                        "BExpr nesting too deep: its inline JSON form exceeds the nesting depth {MAX_AST_DEPTH}"
                    ));
                }
                t.charge("BExpr", *cost)?;
                return Ok((expr.clone(), *rel_depth));
            }
            Some((idx, t.remaining()))
        } else {
            None
        };
        let (j, bound) = resolve_ast_node("BExpr", j, tab, bound, depth, std::mem::size_of::<BExpr>())?;
        let arr = j
            .as_array()
            .ok_or_else(|| "BExpr node must be JSON array".to_string())?;
        let tag = arr
            .first()
            .and_then(Json::as_str)
            .ok_or_else(|| "BExpr missing tag".to_string())?;
        let (node, rel_depth) = match tag {
            "const" => (
                BExpr::Const(
                    arr.get(1)
                        .and_then(Json::as_bool)
                        .ok_or_else(|| "invalid BExpr const".to_string())?,
                ),
                1usize,
            ),
            "cur" | "next" => {
                let vname = arr
                    .get(1)
                    .and_then(Json::as_str)
                    .ok_or_else(|| "BExpr missing var name".to_string())?;
                let &vi = var_by_name
                    .get(vname)
                    .ok_or_else(|| format!("unknown semantics var {vname:?}"))?;
                let val_j = arr.get(2).ok_or_else(|| "BExpr missing val".to_string())?;
                let val = Val::from_json(val_j)?;
                let val_i = vars[vi]
                    .values
                    .iter()
                    .position(|x| x == &val)
                    .ok_or_else(|| format!("invalid value {val:?} for var {vname:?}"))?;
                let e = if tag == "cur" {
                    BExpr::Cur(vi, val_i)
                } else {
                    BExpr::Next(vi, val_i)
                };
                (e, 1)
            }
            "action" => {
                let aname = arr
                    .get(1)
                    .and_then(Json::as_str)
                    .ok_or_else(|| "BExpr action missing name".to_string())?;
                let list = trans_names.ok_or_else(|| "action reference without transition table".to_string())?;
                let ai = list
                    .iter()
                    .position(|n| n == aname)
                    .ok_or_else(|| format!("unknown semantics transition {aname:?}"))?;
                (BExpr::Action(ai), 1)
            }
            "not" => {
                let (e, d) = BExpr::from_json_cached(
                    arr.get(1).ok_or_else(|| "BExpr not missing sub".to_string())?,
                    var_by_name,
                    vars,
                    trans_names,
                    tab,
                    bound,
                    depth + 1,
                    cache.as_deref_mut(),
                )?;
                (BExpr::Not(Box::new(e)), d + 1)
            }
            "and" | "or" => {
                let items_j = arr
                    .get(1)
                    .and_then(Json::as_array)
                    .ok_or_else(|| "BExpr logical missing args".to_string())?;
                let mut items = Vec::with_capacity(items_j.len());
                let mut max_d = 1usize;
                for item in items_j {
                    let (e, d) = BExpr::from_json_cached(
                        item,
                        var_by_name,
                        vars,
                        trans_names,
                        tab,
                        bound,
                        depth + 2,
                        cache.as_deref_mut(),
                    )?;
                    max_d = max_d.max(d + 2);
                    items.push(e);
                }
                let e = if tag == "and" {
                    BExpr::And(items)
                } else {
                    BExpr::Or(items)
                };
                (e, max_d)
            }
            other => return Err(format!("unknown BExpr op {other:?}")),
        };
        if let (Some((idx, before)), Some(t), Some(c)) = (cache_idx, tab, cache) {
            let cost = before.saturating_sub(t.remaining());
            c[idx] = Some((node.clone(), cost, rel_depth));
        }
        Ok((node, rel_depth))
    }
}

impl BSemantics {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        Self::from_json_at(j, 0)
    }

    /// Decode a semantics object found at JSON nesting `depth` of its request document (see
    /// `Spec::from_json_at`).
    pub fn from_json_at(j: &Json, depth: usize) -> Result<Self, String> {
        Self::from_json_with_budget(j, depth, MAX_AST_EXPANDED_BYTES)
    }

    /// [`BSemantics::from_json_at`] with an explicit `ast_nodes` budget (tests use small ones).
    pub fn from_json_with_budget(j: &Json, depth: usize, budget_bytes: usize) -> Result<Self, String> {
        let mode = Mode::parse(
            j.get("mode")
                .and_then(Json::as_str)
                .ok_or_else(|| "missing sem.mode".to_string())?,
        )?;
        let horizon = usize::try_from(
            j.get("horizon")
                .and_then(Json::as_i64)
                .ok_or_else(|| "missing sem.horizon".to_string())?,
        )
        .map_err(|_| "negative sem.horizon".to_string())?;

        let tab_owned = AstNodes::from_owner(j, "sem", budget_bytes)?;
        let tab = tab_owned.as_ref();
        let bound = tab.map_or(0, AstNodes::len);
        let mut bexpr_cache = tab.map(|t| vec![None; t.len()]);

        let raw_vars = j
            .get("vars")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing sem.vars".to_string())?;
        let mut vars = Vec::with_capacity(raw_vars.len());
        let mut var_by_name = HashMap::with_capacity(raw_vars.len());
        for (idx, rv) in raw_vars.iter().enumerate() {
            let name = rv
                .get("name")
                .and_then(Json::as_str)
                .ok_or_else(|| "sem.var missing name".to_string())?
                .to_string();
            let kind = match rv.get("kind").and_then(Json::as_str) {
                Some("bool") => DeclKind::Bool,
                Some("enum") => DeclKind::Enum,
                Some("int") => DeclKind::Int,
                other => return Err(format!("invalid sem.var kind {other:?}")),
            };
            let values = if kind == DeclKind::Bool {
                vec![Val::Bool(true), Val::Bool(false)]
            } else {
                let raw_vals = rv
                    .get("values")
                    .and_then(Json::as_array)
                    .ok_or_else(|| format!("sem.var {name:?} missing values"))?;
                raw_vals
                    .iter()
                    .map(Val::from_json)
                    .collect::<Result<Vec<_>, _>>()?
            };
            var_by_name.insert(name.clone(), idx);
            vars.push(BVar { name, kind, values });
        }

        let raw_trans = j
            .get("transitions")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing sem.transitions".to_string())?;
        let trans_names: Vec<String> = raw_trans
            .iter()
            .map(|rt| {
                rt.get("name")
                    .and_then(Json::as_str)
                    .map(str::to_string)
                    .ok_or_else(|| "sem.transition missing name".to_string())
            })
            .collect::<Result<Vec<_>, _>>()?;

        charge_reservation(tab, "BExpr", raw_trans.len(), std::mem::size_of::<BTransition>())?;
        let mut transitions = Vec::with_capacity(raw_trans.len());
        for (i, rt) in raw_trans.iter().enumerate() {
            let label = rt
                .get("label")
                .and_then(Json::as_str)
                .unwrap_or(&trans_names[i])
                .to_string();
            let rel_j = rt
                .get("rel")
                .ok_or_else(|| "sem.transition missing rel".to_string())?;
            let rel = BExpr::from_json_cached(
                rel_j,
                &var_by_name,
                &vars,
                Some(&trans_names),
                tab,
                bound,
                depth + 3,
                bexpr_cache.as_deref_mut(),
            )?
            .0;
            transitions.push(BTransition {
                name: trans_names[i].clone(),
                label,
                rel,
            });
        }

        let mut dec = |x: &Json, at: usize| -> Result<BExpr, String> {
            BExpr::from_json_cached(
                x,
                &var_by_name,
                &vars,
                Some(&trans_names),
                tab,
                bound,
                depth + at,
                bexpr_cache.as_deref_mut(),
            )
            .map(|(e, _)| e)
        };
        let init = dec(
            j.get("init").ok_or_else(|| "missing sem.init".to_string())?,
            1,
        )?;
        let assume = dec(
            j.get("assume").ok_or_else(|| "missing sem.assume".to_string())?,
            1,
        )?;
        let bad = dec(
            j.get("bad").ok_or_else(|| "missing sem.bad".to_string())?,
            1,
        )?;
        let mut parse_list = |key: &str| -> Result<Vec<BExpr>, String> {
            let arr = j
                .get(key)
                .and_then(Json::as_array)
                .ok_or_else(|| format!("missing sem.{key}"))?;
            charge_reservation(tab, "BExpr", arr.len(), std::mem::size_of::<BExpr>())?;
            // Exactly the charged reservation (`collect` into a `Result` may grow past it).
            let mut out = Vec::with_capacity(arr.len());
            for x in arr {
                out.push(dec(x, 2)?);
            }
            Ok(out)
        };
        let eventuallies = parse_list("eventuallies")?;
        let justices = parse_list("justices")?;
        drop(parse_list);
        let mut parse_pairs = |key: &str| -> Result<Vec<(BExpr, BExpr)>, String> {
            let arr = j
                .get(key)
                .and_then(Json::as_array)
                .ok_or_else(|| format!("missing sem.{key}"))?;
            charge_reservation(tab, "BExpr", arr.len(), std::mem::size_of::<(BExpr, BExpr)>())?;
            let mut out = Vec::with_capacity(arr.len());
            for item in arr {
                let pair = item
                    .as_array()
                    .ok_or_else(|| format!("sem.{key} entry must be pair"))?;
                if pair.len() != 2 {
                    return Err(format!("sem.{key} pair length != 2"));
                }
                out.push((dec(&pair[0], 3)?, dec(&pair[1], 3)?));
            }
            Ok(out)
        };
        let always_eventuallies = parse_pairs("always_eventuallies")?;
        let compassions = parse_pairs("compassions")?;

        Ok(BSemantics {
            mode,
            horizon,
            vars,
            init,
            assume,
            bad,
            transitions,
            eventuallies,
            always_eventuallies,
            justices,
            compassions,
        })
    }
}

/// Strictly independent Side B Tseitin CNF encoder (shares no logic with `cnf::CnfEmitter`).
struct BEncoder<'a> {
    next_id: i32,
    width: usize,
    layers: usize,
    vars: &'a [BVar],
    var_to_decl_slots: &'a [Vec<i32>], // per BVar: DIMACS base atom ids (1-based) per val_idx (for Bool: single id)
    trans_action_slot_offset: Option<usize>, // atom offset within a layer for transitions
    clauses: Vec<Vec<i32>>,
    true_var: Option<i32>,
}

impl<'a> BEncoder<'a> {
    fn new(
        next_id: i32,
        width: usize,
        layers: usize,
        vars: &'a [BVar],
        var_to_decl_slots: &'a [Vec<i32>],
        trans_action_slot_offset: Option<usize>,
        clauses: Vec<Vec<i32>>,
    ) -> Self {
        Self {
            next_id,
            width,
            layers,
            vars,
            var_to_decl_slots,
            trans_action_slot_offset,
            clauses,
            true_var: None,
        }
    }

    fn fresh(&mut self) -> i32 {
        let v = self.next_id;
        self.next_id += 1;
        v
    }

    fn const_lit(&mut self, value: bool) -> i32 {
        let tv = match self.true_var {
            Some(v) => v,
            None => {
                let v = self.fresh();
                self.clauses.push(vec![v]);
                self.true_var = Some(v);
                v
            }
        };
        if value {
            tv
        } else {
            -tv
        }
    }

    fn leaf(&self, is_next: bool, var_idx: usize, val_idx: usize) -> Result<i32, String> {
        let t = if is_next { 1 } else { 0 };
        if t >= self.layers {
            return Err("translation validation: next-state reference in a 1-state obligation".to_string());
        }
        let layer_base = (t * self.width) as i32;
        if self.vars[var_idx].kind == DeclKind::Bool {
            let vid = layer_base + self.var_to_decl_slots[var_idx][0] + 1;
            // In BVar::from_json: values = [Bool(true), Bool(false)]
            Ok(if val_idx == 0 { vid } else { -vid })
        } else {
            Ok(layer_base + self.var_to_decl_slots[var_idx][val_idx] + 1)
        }
    }
}

pub fn eval_b(
    e: &BExpr,
    s_vals: &[usize],
    s2_vals: Option<&[usize]>,
    action: Option<&str>,
    trans: &[BTransition],
) -> Result<bool, String> {
    match e {
        BExpr::Const(v) => Ok(*v),
        BExpr::Cur(vi, vali) => Ok(s_vals[*vi] == *vali),
        BExpr::Next(vi, vali) => {
            let s2 = s2_vals.ok_or_else(|| "`next` evaluated without a next state".to_string())?;
            Ok(s2[*vi] == *vali)
        }
        BExpr::Action(ai) => Ok(action == Some(trans[*ai].name.as_str())),
        BExpr::Not(sub) => Ok(!eval_b(sub, s_vals, s2_vals, action, trans)?),
        BExpr::And(args) => {
            for x in args {
                if !eval_b(x, s_vals, s2_vals, action, trans)? {
                    return Ok(false);
                }
            }
            Ok(true)
        }
        BExpr::Or(args) => {
            for x in args {
                if eval_b(x, s_vals, s2_vals, action, trans)? {
                    return Ok(true);
                }
            }
            Ok(false)
        }
    }
}

struct SideAEnv {
    width: usize,
    act_slot_base: Option<usize>,
}

impl EmitterEnv for SideAEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String> {
        let step = if is_next { t + 1 } else { t };
        let vid = checked_vid(step * self.width + atom_idx + 1)?;
        Ok(if positive { vid } else { -vid })
    }

    fn act_id(&self, t: usize, positive: bool, act_idx: usize) -> Result<i32, String> {
        let base = self
            .act_slot_base
            .ok_or_else(|| "translation validation: unexpected action reference".to_string())?;
        let vid = checked_vid(t * self.width + base + act_idx + 1)?;
        Ok(if positive { vid } else { -vid })
    }
}

enum SideAExpr<'a> {
    Owned(BoolAst),
    Ref(&'a BoolAst),
    ActionTrans(&'a [BoolAst], &'a BoolAst, &'a BoolAst),
}

struct TvJob<'a> {
    name: String,
    a_desc: String,
    layers: usize,
    a_ast: SideAExpr<'a>,
    b_expr: &'a BExpr,
    include_actions: bool,
}

static BEXPR_FALSE: BExpr = BExpr::Const(false);

fn collect_and_refs<'a>(x: &'a BoolAst, out: &mut Vec<&'a BoolAst>) -> bool {
    match x {
        BoolAst::Const(false) => false,
        BoolAst::Const(true) => true,
        BoolAst::And(sub) => {
            for s in sub {
                out.push(s);
            }
            true
        }
        other => {
            out.push(other);
            true
        }
    }
}

fn build_one_hot_clauses(decls: &[Decl], layers: usize, width: usize) -> Vec<Vec<i32>> {
    let mut clauses: Vec<Vec<i32>> = Vec::new();
    for t in 0..layers {
        let layer_base = (t * width) as i32;
        for d in decls {
            if d.kind == DeclKind::Bool {
                continue;
            }
            let ids: Vec<i32> = d.atom_slots.iter().map(|&s| layer_base + s as i32 + 1).collect();
            let n = ids.len();
            clauses.reserve(1 + n * n.saturating_sub(1) / 2);
            clauses.push(ids.clone());
            for i in 0..n {
                for j in (i + 1)..n {
                    clauses.push(vec![-ids[i], -ids[j]]);
                }
            }
        }
    }
    clauses
}

pub struct ObligationRecord {
    pub name: String,
    pub status: &'static str,
    pub num_vars: usize,
    pub num_clauses: usize,
    pub seconds: f64,
}

#[derive(Clone)]
pub struct FailWitness {
    pub ob_name: String,
    pub a_desc: String,
    pub val_a: bool,
    pub val_b: bool,
    pub s: Vec<Val>,
    pub s2: Option<Vec<Val>>,
    pub chosen_action: Option<String>,
}

enum TvOutcomeKind {
    Fail {
        reason: String,
        witness: FailWitness,
    },
    Error {
        reason: String,
    },
}

pub struct TvOutput {
    pub status: &'static str,
    pub reason: String,
    obligations: Vec<ObligationRecord>,
    seconds: f64,
    witness: Option<FailWitness>,
}

impl TvOutput {
    pub fn has_rejected(&self) -> bool {
        self.obligations.iter().any(|o| o.status == "REJECTED")
    }

    /// Why there is no verdict, or `None` after a pass. A proof that the kernel refuses is no mismatch.
    pub fn failure(&self, source: &str, domain: &str) -> Option<String> {
        match self.status {
            "PASS" => None,
            "FAIL" => Some(format!(
                "DOMAIN MISMATCH: 1-step translation validation failed on {source} (declarative domain '{domain}'): {}",
                self.reason
            )),
            _ => Some(format!("translation validation did not complete on {source}: {}", self.reason)),
        }
    }

    pub fn obligations_checked(&self) -> usize {
        self.obligations.iter().filter(|o| o.status == "UNSAT").count()
    }

    pub fn seconds(&self) -> f64 {
        self.seconds
    }

    pub fn summary(&self) -> String {
        let n = self.obligations.len();
        format!(
            "{n} obligation{} kernel-checked in {:.2}s",
            if n == 1 { "" } else { "s" },
            self.seconds
        )
    }

    pub fn to_json(&self, sem: &BSemantics) -> Json {
        let obs_j: Vec<Json> = self
            .obligations
            .iter()
            .map(|o| {
                Json::Object(vec![
                    ("name".to_string(), Json::Str(o.name.clone())),
                    ("status".to_string(), Json::Str(o.status.to_string())),
                    ("num_vars".to_string(), Json::Int(o.num_vars as i64)),
                    ("num_clauses".to_string(), Json::Int(o.num_clauses as i64)),
                    ("seconds".to_string(), Json::Float(o.seconds)),
                ])
            })
            .collect();
        let witness_j = match &self.witness {
            None => Json::Null,
            Some(w) => {
                let s_obj = Json::Object(
                    sem.vars
                        .iter()
                        .zip(w.s.iter())
                        .map(|(v, val)| (v.name.clone(), val.to_json()))
                        .collect(),
                );
                let s2_obj = match &w.s2 {
                    None => Json::Null,
                    Some(vals) => Json::Object(
                        sem.vars
                            .iter()
                            .zip(vals.iter())
                            .map(|(v, val)| (v.name.clone(), val.to_json()))
                            .collect(),
                    ),
                };
                let act_j = match &w.chosen_action {
                    Some(a) => Json::Str(a.clone()),
                    None => Json::Null,
                };
                Json::Object(vec![
                    ("ob_name".to_string(), Json::Str(w.ob_name.clone())),
                    ("a_desc".to_string(), Json::Str(w.a_desc.clone())),
                    ("val_a".to_string(), Json::Bool(w.val_a)),
                    ("val_b".to_string(), Json::Bool(w.val_b)),
                    ("s".to_string(), s_obj),
                    ("s2".to_string(), s2_obj),
                    ("chosen_action".to_string(), act_j),
                ])
            }
        };
        Json::Object(vec![
            ("status".to_string(), Json::Str(self.status.to_string())),
            ("reason".to_string(), Json::Str(self.reason.clone())),
            ("obligations".to_string(), Json::Array(obs_j)),
            ("seconds".to_string(), Json::Float(self.seconds)),
            ("witness".to_string(), witness_j),
        ])
    }
}

fn fmt_value(v: &BVar, val: &Val) -> String {
    match (v.kind, val) {
        (DeclKind::Bool, Val::Bool(true)) => "true".to_string(),
        (DeclKind::Bool, Val::Bool(false)) => "false".to_string(),
        (_, Val::Enum(s)) => s.clone(),
        (_, Val::Int(n)) => n.to_string(),
        (_, Val::Bool(b)) => b.to_string(),
    }
}

fn format_state_msg(vars: &[BVar], vals: &[Val], base: Option<&[Val]>) -> String {
    let mut parts = Vec::new();
    for (i, v) in vars.iter().enumerate() {
        if let Some(b) = base {
            if b[i] == vals[i] {
                continue;
            }
        }
        parts.push(format!("{}={}", v.name, fmt_value(v, &vals[i])));
    }
    if base.is_some() {
        if parts.is_empty() {
            "s (unchanged)".to_string()
        } else {
            format!("s except {{{}}}", parts.join(", "))
        }
    } else {
        format!("{{{}}}", parts.join(", "))
    }
}

#[allow(clippy::too_many_arguments)]
fn run_one_obligation(
    cfg: &SolverConfig,
    spec: &Spec,
    sem: &BSemantics,
    var_to_decl_slots: &[Vec<i32>],
    bvar_to_decl_idx: &[usize],
    trans_to_act_idx: &[usize],
    base_clauses_1: &[Vec<i32>],
    base_clauses_2: &[Vec<i32>],
    job: &TvJob<'_>,
) -> Result<(ObligationRecord, Option<TvOutcomeKind>), SolveError> {
    let use_actions = job.include_actions && !spec.actions.is_empty();
    let act_slot_base = if use_actions { Some(spec.num_atoms) } else { None };
    let width = if use_actions {
        spec.num_atoms + spec.actions.len()
    } else {
        spec.num_atoms
    };

    let mut ext_decls_owned: Option<Vec<Decl>> = None;
    let clauses = if use_actions {
        let mut ext_decls = spec.decls.clone();
        ext_decls.push(Decl {
            name: "__tv_action".to_string(),
            kind: DeclKind::Enum,
            values: spec.actions.iter().map(|a| Val::Enum(a.name.clone())).collect(),
            atom_slots: (0..spec.actions.len()).map(|i| spec.num_atoms + i).collect(),
        });
        let c = build_one_hot_clauses(&ext_decls, job.layers, width);
        ext_decls_owned = Some(ext_decls);
        c
    } else if job.layers == 1 {
        base_clauses_1.to_vec()
    } else {
        base_clauses_2.to_vec()
    };

    let side_a_env = SideAEnv {
        width,
        act_slot_base,
    };
    let mut emitter = CnfEmitter::new((job.layers * width + 1) as i32, &side_a_env);
    emitter.clauses = clauses;
    let z_a = match &job.a_ast {
        SideAExpr::Owned(ast) => emitter.tseitin_bool(ast, 0),
        SideAExpr::Ref(ast) => emitter.tseitin_bool(ast, 0),
        SideAExpr::ActionTrans(trans, guard, effect) => {
            let mut parts: Vec<&BoolAst> = Vec::with_capacity(trans.len() + 2);
            let mut ok = true;
            for tr in *trans {
                if !collect_and_refs(tr, &mut parts) {
                    ok = false;
                    break;
                }
            }
            if ok {
                ok = collect_and_refs(guard, &mut parts) && collect_and_refs(effect, &mut parts);
            }
            if !ok {
                emitter.tseitin_bool(&BoolAst::Const(false), 0)
            } else {
                match parts.len() {
                    0 => emitter.tseitin_bool(&BoolAst::Const(true), 0),
                    1 => emitter.tseitin_bool(parts[0], 0),
                    _ => emitter.tseitin_and_refs(&parts, 0),
                }
            }
        }
    }
    .map_err(SolveError::Tool)?;

    let mut trans_slot_ids: Vec<usize> = Vec::new();
    if let Some(base) = act_slot_base {
        trans_slot_ids.extend(trans_to_act_idx.iter().map(|&ai| base + ai));
    }

    let mut benc = BEncoder::new(
        emitter.next_id,
        width,
        job.layers,
        &sem.vars,
        var_to_decl_slots,
        if use_actions { Some(spec.num_atoms) } else { None },
        emitter.clauses,
    );
    let z_b = encode_bexpr(&mut benc, job.b_expr, &trans_slot_ids).map_err(SolveError::Tool)?;
    benc.clauses.push(vec![z_a, z_b]);
    benc.clauses.push(vec![-z_a, -z_b]);

    let compiled = CompiledCnf {
        steps: job.layers - 1,
        num_atoms: width,
        num_vars: (benc.next_id - 1) as usize,
        clauses: benc.clauses,
        loop_vars: Vec::new(),
    };

    let t0 = Instant::now();
    let outcome = solve_and_certify(cfg, &compiled)?;
    let dt = t0.elapsed().as_secs_f64();

    match outcome {
        SolveOutcome::Unsat(_) => Ok((
            ObligationRecord {
                name: job.name.clone(),
                status: "UNSAT",
                num_vars: compiled.num_vars,
                num_clauses: compiled.clauses.len(),
                seconds: dt,
            },
            None,
        )),
        SolveOutcome::Rejected(_) => Ok((
            ObligationRecord {
                name: job.name.clone(),
                status: "REJECTED",
                num_vars: compiled.num_vars,
                num_clauses: compiled.clauses.len(),
                seconds: dt,
            },
            Some(TvOutcomeKind::Error {
                reason: format!(
                    "xiryu-kernel rejected the DRAT certificate of obligation {}",
                    job.name
                ),
            }),
        )),
        SolveOutcome::Sat(assign) => {
            let mut s_atoms = vec![false; spec.num_atoms];
            for idx in 0..spec.num_atoms {
                s_atoms[idx] = assign[idx + 1];
            }
            let s2_atoms_vec = if job.layers == 2 {
                let mut v = vec![false; spec.num_atoms];
                for idx in 0..spec.num_atoms {
                    v[idx] = assign[width + idx + 1];
                }
                Some(v)
            } else {
                None
            };
            let chosen_action: Option<&str> = if let Some(ref ext_decls) = ext_decls_owned {
                let act_vals = compiled
                    .decode_state(ext_decls, &assign, 0)
                    .map_err(SolveError::Solver)?;
                match act_vals.last() {
                    Some(Val::Enum(s)) => spec
                        .actions
                        .iter()
                        .find(|a| &a.name == s)
                        .map(|a| a.name.as_str()),
                    _ => None,
                }
            } else {
                None
            };

            let val_a = match &job.a_ast {
                SideAExpr::Owned(ast) => eval_ast(ast, &s_atoms, s2_atoms_vec.as_deref(), chosen_action),
                SideAExpr::Ref(ast) => eval_ast(ast, &s_atoms, s2_atoms_vec.as_deref(), chosen_action),
                SideAExpr::ActionTrans(trans, guard, effect) => {
                    let mut ok = true;
                    for tr in *trans {
                        if !eval_ast(tr, &s_atoms, s2_atoms_vec.as_deref(), chosen_action)
                            .map_err(SolveError::Tool)?
                        {
                            ok = false;
                            break;
                        }
                    }
                    if ok {
                        ok = eval_ast(guard, &s_atoms, s2_atoms_vec.as_deref(), chosen_action)
                            .map_err(SolveError::Tool)?
                            && eval_ast(effect, &s_atoms, s2_atoms_vec.as_deref(), chosen_action)
                                .map_err(SolveError::Tool)?;
                    }
                    Ok(ok)
                }
            }
            .map_err(SolveError::Tool)?;

            // Reconstruct s_val_idx and s_vals in `sem.vars` order.
            let decl_trace0 = compiled
                .decode_state(&spec.decls, &assign, 0)
                .map_err(SolveError::Solver)?;
            let decl_trace1 = if job.layers == 2 {
                Some(
                    compiled
                        .decode_state(&spec.decls, &assign, 1)
                        .map_err(SolveError::Solver)?,
                )
            } else {
                None
            };

            let map_indices = |vals_by_decl: &[Val]| -> Result<(Vec<Val>, Vec<usize>), SolveError> {
                let mut out_vals = Vec::with_capacity(sem.vars.len());
                let mut out_idxs = Vec::with_capacity(sem.vars.len());
                for (bvi, bv) in sem.vars.iter().enumerate() {
                    let v = &vals_by_decl[bvar_to_decl_idx[bvi]];
                    let vi = bv
                        .values
                        .iter()
                        .position(|x| x == v)
                        .ok_or_else(|| SolveError::Solver(format!("witness value invalid for {}", bv.name)))?;
                    out_vals.push(v.clone());
                    out_idxs.push(vi);
                }
                Ok((out_vals, out_idxs))
            };

            let (s_sem_vals, s_sem_idxs) = map_indices(&decl_trace0)?;
            let s2_mapped = match &decl_trace1 {
                Some(d1) => Some(map_indices(d1)?),
                None => None,
            };
            let s2_sem_idxs = s2_mapped.as_ref().map(|x| x.1.as_slice());

            let val_b = eval_b(
                job.b_expr,
                &s_sem_idxs,
                s2_sem_idxs,
                chosen_action,
                &sem.transitions,
            )
            .map_err(SolveError::Tool)?;

            let ob = ObligationRecord {
                name: job.name.clone(),
                status: "SAT",
                num_vars: compiled.num_vars,
                num_clauses: compiled.clauses.len(),
                seconds: dt,
            };
            if val_a == val_b {
                return Ok((
                    ob,
                    Some(TvOutcomeKind::Error {
                        reason: format!(
                            "internal inconsistency: obligation {} has a SAT model on which both sides \
                             evaluate to {} (encoder disagreement); refusing to decide",
                            job.name,
                            if val_a { "True" } else { "False" }
                        ),
                    }),
                ));
            }
            let mut where_str = format!("s = {}", format_state_msg(&sem.vars, &s_sem_vals, None));
            if let Some((ref s2_vals, _)) = s2_mapped {
                where_str.push_str(&format!(
                    ", s' = {}",
                    format_state_msg(&sem.vars, s2_vals, Some(&s_sem_vals))
                ));
            }
            if let Some(ca) = chosen_action {
                where_str.push_str(&format!(", action = {ca}"));
            }
            let side_a = format!(
                "the translator's .xry ({}) {}",
                job.a_desc,
                if val_a { "holds" } else { "does not hold" }
            );
            let side_b = format!(
                "the independent semantics {}",
                if val_b { "holds" } else { "does not hold" }
            );
            let witness = FailWitness {
                ob_name: job.name.clone(),
                a_desc: job.a_desc.clone(),
                val_a,
                val_b,
                s: s_sem_vals.clone(),
                s2: s2_mapped.as_ref().map(|x| x.0.clone()),
                chosen_action: chosen_action.map(str::to_string),
            };
            Ok((
                ob,
                Some(TvOutcomeKind::Fail {
                    reason: format!(
                        "obligation {} is satisfiable (sides differ; the model was re-evaluated on both \
                         sides): for {where_str}: {side_a}, {side_b}",
                        job.name
                    ),
                    witness,
                }),
            ))
        }
    }
}

fn encode_bexpr(benc: &mut BEncoder<'_>, e: &BExpr, trans_slots: &[usize]) -> Result<i32, String> {
    match e {
        BExpr::Const(v) => Ok(benc.const_lit(*v)),
        BExpr::Cur(vi, vali) => benc.leaf(false, *vi, *vali),
        BExpr::Next(vi, vali) => benc.leaf(true, *vi, *vali),
        BExpr::Action(ti) => {
            if benc.trans_action_slot_offset.is_none() || *ti >= trans_slots.len() {
                return Err("translation validation: unexpected action reference".to_string());
            }
            Ok((trans_slots[*ti] + 1) as i32)
        }
        BExpr::Not(sub) => Ok(-encode_bexpr(benc, sub, trans_slots)?),
        BExpr::And(args) => {
            let mut items = Vec::with_capacity(args.len());
            for x in args {
                items.push(encode_bexpr(benc, x, trans_slots)?);
            }
            if items.is_empty() {
                return Ok(benc.const_lit(true));
            }
            if items.len() == 1 {
                return Ok(items[0]);
            }
            let z = benc.fresh();
            for &a in &items {
                benc.clauses.push(vec![-z, a]);
            }
            let mut big = Vec::with_capacity(items.len() + 1);
            big.push(z);
            for a in items {
                big.push(-a);
            }
            benc.clauses.push(big);
            Ok(z)
        }
        BExpr::Or(args) => {
            let mut items = Vec::with_capacity(args.len());
            for x in args {
                items.push(encode_bexpr(benc, x, trans_slots)?);
            }
            if items.is_empty() {
                return Ok(benc.const_lit(false));
            }
            if items.len() == 1 {
                return Ok(items[0]);
            }
            let z = benc.fresh();
            for &a in &items {
                benc.clauses.push(vec![z, -a]);
            }
            let mut big = Vec::with_capacity(items.len() + 1);
            big.push(-z);
            big.extend(items);
            benc.clauses.push(big);
            Ok(z)
        }
    }
}

fn has_action_taken(node: &BoolAst) -> bool {
    match node {
        BoolAst::Const(_) | BoolAst::Lit { .. } => false,
        BoolAst::ActionTaken { .. } => true,
        BoolAst::Not(sub) => has_action_taken(sub),
        BoolAst::And(items) | BoolAst::Or(items) => items.iter().any(has_action_taken),
        BoolAst::Imp(l, r) | BoolAst::Iff { lhs: l, rhs: r, .. } => {
            has_action_taken(l) || has_action_taken(r)
        }
    }
}

fn kind_name(k: DeclKind) -> &'static str {
    match k {
        DeclKind::Bool => "bool",
        DeclKind::Enum => "enum",
        DeclKind::Int => "int",
    }
}

fn tv_fail_empty(status: &'static str, reason: String) -> TvOutput {
    TvOutput {
        status,
        reason,
        obligations: Vec::new(),
        seconds: 0.0,
        witness: None,
    }
}

/// Structural correspondence check between Side B (`BSemantics`) and parsed `.xry` (`Spec`).
/// Returns `Some(TvOutput { status: "FAIL" | "NOT_APPLICABLE", .. })` if correspondence fails or is N/A.
pub fn check_correspondence(sem: &BSemantics, spec: &Spec) -> Option<TvOutput> {
    if spec.mode != sem.mode {
        return Some(tv_fail_empty(
            "FAIL",
            format!(
                "the .xry uses `mode {}` but the domain semantics uses `mode {}`",
                spec.mode.as_str(),
                sem.mode.as_str()
            ),
        ));
    }
    if spec.steps != sem.horizon {
        return Some(tv_fail_empty(
            "FAIL",
            format!(
                "the .xry has `steps {}` but the domain horizon is {}",
                spec.steps, sem.horizon
            ),
        ));
    }
    let decl_by_name: HashMap<&str, &Decl> =
        spec.decls.iter().map(|d| (d.name.as_str(), d)).collect();
    let sem_names: std::collections::HashSet<&str> =
        sem.vars.iter().map(|v| v.name.as_str()).collect();

    let mut missing: Vec<&str> = sem_names
        .iter()
        .copied()
        .filter(|n| !decl_by_name.contains_key(*n))
        .collect();
    missing.sort_unstable();
    if !missing.is_empty() {
        let head = missing.iter().take(5).copied().collect::<Vec<_>>().join(", ");
        let tail = if missing.len() > 5 { " ..." } else { "" };
        return Some(tv_fail_empty(
            "FAIL",
            format!("the .xry does not declare the domain state variable(s) {head}{tail}"),
        ));
    }

    let mut extra: Vec<&str> = decl_by_name
        .keys()
        .copied()
        .filter(|n| !sem_names.contains(*n))
        .collect();
    extra.sort_unstable();
    if !extra.is_empty() {
        let head = extra.iter().take(5).copied().collect::<Vec<_>>().join(", ");
        let tail = if extra.len() > 5 { " ..." } else { "" };
        return Some(tv_fail_empty(
            "NOT_APPLICABLE",
            format!(
                "TV not applicable: auxiliary state (the .xry declares state variable(s) with no domain counterpart: {head}{tail})"
            ),
        ));
    }

    for v in &sem.vars {
        let d = decl_by_name[v.name.as_str()];
        if v.kind != d.kind {
            return Some(tv_fail_empty(
                "FAIL",
                format!(
                    "state variable {} is {} in the .xry but {} in the domain semantics",
                    crate::py_text::py_repr(&v.name),
                    kind_name(d.kind),
                    kind_name(v.kind)
                ),
            ));
        }
        if v.kind != DeclKind::Bool {
            let same_domain = v.values.iter().all(|vv| d.values.iter().any(|dv| dv == vv))
                && d.values.iter().all(|dv| v.values.iter().any(|vv| vv == dv));
            if !same_domain {
                return Some(tv_fail_empty(
                    "FAIL",
                    format!(
                        "state variable {} has domain {} in the .xry but {} in the domain semantics",
                        crate::py_text::py_repr(&v.name),
                        py_sorted_values(&d.values),
                        py_sorted_values(&v.values)
                    ),
                ));
            }
        }
    }

    for group in [
        &spec.inits,
        &spec.rules,
        &spec.transitions,
        &spec.forbids,
        &spec.eventuallies,
    ] {
        if group.iter().any(has_action_taken) {
            return Some(tv_fail_empty(
                "NOT_APPLICABLE",
                "TV not applicable: the .xry refers to actions outside `action` / fairness lines"
                    .to_string(),
            ));
        }
    }
    if spec
        .always_eventuallies
        .iter()
        .any(|(tr, gl)| has_action_taken(tr) || has_action_taken(gl))
    {
        return Some(tv_fail_empty(
            "NOT_APPLICABLE",
            "TV not applicable: the .xry refers to actions outside `action` / fairness lines"
                .to_string(),
        ));
    }
    if spec
        .actions
        .iter()
        .any(|a| has_action_taken(&a.guard) || has_action_taken(&a.effect))
    {
        return Some(tv_fail_empty(
            "NOT_APPLICABLE",
            "TV not applicable: an `action` refers to other actions".to_string(),
        ));
    }

    if !spec.actions.is_empty() || !sem.transitions.is_empty() {
        let act_names: std::collections::HashSet<&str> =
            spec.actions.iter().map(|a| a.name.as_str()).collect();
        let tr_names: std::collections::HashSet<&str> =
            sem.transitions.iter().map(|t| t.name.as_str()).collect();
        if act_names != tr_names {
            let mut only_a: Vec<&str> = act_names.difference(&tr_names).copied().collect();
            let mut only_b: Vec<&str> = tr_names.difference(&act_names).copied().collect();
            only_a.sort_unstable();
            only_b.sort_unstable();
            let mut msg = "no bijection between domain transitions and .xry actions".to_string();
            if !only_a.is_empty() {
                msg.push_str(&format!(
                    "; .xry-only actions: {}",
                    only_a.into_iter().take(5).collect::<Vec<_>>().join(", ")
                ));
            }
            if !only_b.is_empty() {
                msg.push_str(&format!(
                    "; domain transitions without an action: {}",
                    only_b.into_iter().take(5).collect::<Vec<_>>().join(", ")
                ));
            }
            return Some(tv_fail_empty("FAIL", msg));
        }
    }

    if matches!(sem.mode, Mode::Ltl | Mode::LtlComplete) {
        let counts = [
            ("eventually", spec.eventuallies.len(), sem.eventuallies.len()),
            (
                "always_eventually",
                spec.always_eventuallies.len(),
                sem.always_eventuallies.len(),
            ),
            ("fair (justice)", spec.justices.len(), sem.justices.len()),
            (
                "strong_fair (compassion)",
                spec.compassions.len(),
                sem.compassions.len(),
            ),
        ];
        for (label, a_len, b_len) in counts {
            if a_len != b_len {
                return Some(tv_fail_empty(
                    "FAIL",
                    format!(".xry has {a_len} `{label}` directive(s) but domain semantics has {b_len}"),
                ));
            }
        }
    }

    None
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum TvScope {
    DeclaredHorizon,
    IncludeTransitions,
}

pub fn validate_translation(
    cfg: &SolverConfig,
    sem: &BSemantics,
    spec: &Spec,
) -> Result<TvOutput, SolveError> {
    validate_translation_for(cfg, sem, spec, TvScope::DeclaredHorizon)
}

pub fn validate_translation_for(
    cfg: &SolverConfig,
    sem: &BSemantics,
    spec: &Spec,
    scope: TvScope,
) -> Result<TvOutput, SolveError> {
    validate_translation_for_with_count(cfg, sem, spec, scope).map_err(|(e, _)| e)
}

pub(crate) fn validate_translation_for_with_count(
    cfg: &SolverConfig,
    sem: &BSemantics,
    spec: &Spec,
    scope: TvScope,
) -> Result<TvOutput, (SolveError, usize)> {
    if !cfg.skip_protocol_check {
        verify_kernel_protocol(&cfg.kernel).map_err(|e| (e, 0))?;
    }
    if let Some(fail_or_na) = check_correspondence(sem, spec) {
        return Ok(fail_or_na);
    }
    let t_start = Instant::now();

    let decl_by_name: HashMap<&str, usize> = spec
        .decls
        .iter()
        .enumerate()
        .map(|(i, d)| (d.name.as_str(), i))
        .collect();
    let act_by_name: HashMap<&str, usize> = spec
        .actions
        .iter()
        .enumerate()
        .map(|(i, a)| (a.name.as_str(), i))
        .collect();

    let mut bvar_to_decl_idx = Vec::with_capacity(sem.vars.len());
    let mut var_to_decl_slots = Vec::with_capacity(sem.vars.len());
    for bv in &sem.vars {
        let &di = decl_by_name
            .get(bv.name.as_str())
            .ok_or_else(|| (SolveError::Tool(format!("missing decl for var {}", bv.name)), 0))?;
        bvar_to_decl_idx.push(di);
        if bv.kind == DeclKind::Bool {
            var_to_decl_slots.push(vec![spec.decls[di].atom_slots[0] as i32]);
        } else {
            let mut slots = Vec::with_capacity(bv.values.len());
            for v in &bv.values {
                let d_vi = spec.decls[di]
                    .values
                    .iter()
                    .position(|x| x == v)
                    .ok_or_else(|| {
                        (
                            SolveError::Tool(format!("missing domain value in decl {}", bv.name)),
                            0,
                        )
                    })?;
                slots.push(spec.decls[di].atom_slots[d_vi] as i32);
            }
            var_to_decl_slots.push(slots);
        }
    }

    let mut trans_to_act_idx = Vec::with_capacity(sem.transitions.len());
    if !spec.actions.is_empty() {
        for tr in &sem.transitions {
            let &ai = act_by_name
                .get(tr.name.as_str())
                .ok_or_else(|| (SolveError::Tool(format!("missing action {}", tr.name)), 0))?;
            trans_to_act_idx.push(ai);
        }
    }

    let mut jobs: Vec<TvJob<'_>> = Vec::with_capacity(3 + sem.transitions.len());
    jobs.push(TvJob {
        name: "Init".to_string(),
        a_desc: "init".to_string(),
        layers: 1,
        a_ast: SideAExpr::Owned(make_and(spec.inits.clone())),
        b_expr: &sem.init,
        include_actions: false,
    });
    jobs.push(TvJob {
        name: "Assume".to_string(),
        a_desc: "rule".to_string(),
        layers: 1,
        a_ast: SideAExpr::Owned(make_and(spec.rules.clone())),
        b_expr: &sem.assume,
        include_actions: false,
    });

    if scope == TvScope::DeclaredHorizon && sem.mode == Mode::Bmc && sem.horizon == 0 {
        // A bounded check takes no steps here. A diff still compares actions.
    } else if !spec.actions.is_empty() {
        for (ti, tr) in sem.transitions.iter().enumerate() {
            let a = &spec.actions[trans_to_act_idx[ti]];
            jobs.push(TvJob {
                name: format!("Trans({})", tr.label),
                a_desc: format!("action {}", a.name),
                layers: 2,
                a_ast: SideAExpr::ActionTrans(&spec.transitions, &a.guard, &a.effect),
                b_expr: &tr.rel,
                include_actions: false,
            });
        }
    } else {
        jobs.push(TvJob {
            name: "Trans(no transitions)".to_string(),
            a_desc: "trans".to_string(),
            layers: 2,
            a_ast: SideAExpr::Owned(make_and(spec.transitions.clone())),
            b_expr: &BEXPR_FALSE,
            include_actions: false,
        });
    }

    if matches!(sem.mode, Mode::Bmc | Mode::Induction) {
        jobs.push(TvJob {
            name: "Bad".to_string(),
            a_desc: "forbid".to_string(),
            layers: 1,
            a_ast: SideAExpr::Owned(make_or(spec.forbids.clone())),
            b_expr: &sem.bad,
            include_actions: false,
        });
    } else {
        let has_acts = !spec.actions.is_empty();
        for (i, (a_ev, b_ev)) in spec.eventuallies.iter().zip(sem.eventuallies.iter()).enumerate() {
            jobs.push(TvJob {
                name: format!("Eventually({i})"),
                a_desc: format!("eventually #{i}"),
                layers: 1,
                a_ast: SideAExpr::Ref(a_ev),
                b_expr: b_ev,
                include_actions: false,
            });
        }
        for (i, ((a_tr, a_gl), (b_tr, b_gl))) in spec
            .always_eventuallies
            .iter()
            .zip(sem.always_eventuallies.iter())
            .enumerate()
        {
            jobs.push(TvJob {
                name: format!("AlwaysEventually({i}).trigger"),
                a_desc: format!("always_eventually #{i} trigger"),
                layers: 1,
                a_ast: SideAExpr::Ref(a_tr),
                b_expr: b_tr,
                include_actions: false,
            });
            jobs.push(TvJob {
                name: format!("AlwaysEventually({i}).goal"),
                a_desc: format!("always_eventually #{i} goal"),
                layers: 1,
                a_ast: SideAExpr::Ref(a_gl),
                b_expr: b_gl,
                include_actions: false,
            });
        }
        for (i, (a_j, b_j)) in spec.justices.iter().zip(sem.justices.iter()).enumerate() {
            jobs.push(TvJob {
                name: format!("Justice({i})"),
                a_desc: format!("fair #{i}"),
                layers: 2,
                a_ast: SideAExpr::Ref(a_j),
                b_expr: b_j,
                include_actions: has_acts,
            });
        }
        for (i, ((a_en, a_tk), (b_en, b_tk))) in spec
            .compassions
            .iter()
            .zip(sem.compassions.iter())
            .enumerate()
        {
            jobs.push(TvJob {
                name: format!("Compassion({i}).enabled"),
                a_desc: format!("strong_fair #{i} enabled"),
                layers: 2,
                a_ast: SideAExpr::Ref(a_en),
                b_expr: b_en,
                include_actions: has_acts,
            });
            jobs.push(TvJob {
                name: format!("Compassion({i}).taken"),
                a_desc: format!("strong_fair #{i} taken"),
                layers: 2,
                a_ast: SideAExpr::Ref(a_tk),
                b_expr: b_tk,
                include_actions: has_acts,
            });
        }
    }

    let base_clauses_1 = build_one_hot_clauses(&spec.decls, 1, spec.num_atoms);
    let base_clauses_2 = build_one_hot_clauses(&spec.decls, 2, spec.num_atoms);

    let total = jobs.len();
    let workers = cfg.threads.max(1).min(total.max(1));
    let next_idx = AtomicUsize::new(0);
    let earliest_fail = AtomicUsize::new(usize::MAX);
    let slots: Vec<Mutex<Option<Result<(ObligationRecord, Option<TvOutcomeKind>), SolveError>>>> =
        (0..total).map(|_| Mutex::new(None)).collect();

    if workers <= 1 {
        for idx in 0..total {
            if cfg.is_cancelled() {
                break;
            }
            let res = run_one_obligation(
                cfg,
                spec,
                sem,
                &var_to_decl_slots,
                &bvar_to_decl_idx,
                &trans_to_act_idx,
                &base_clauses_1,
                &base_clauses_2,
                &jobs[idx],
            );
            let fail_or_err = !matches!(&res, Ok((_, None)));
            *slots[idx].lock().unwrap() = Some(res);
            if fail_or_err {
                break;
            }
            #[cfg(test)]
            if idx == 0 {
                tests::maybe_trigger_cancel_after_first();
            }
        }
    } else {
        run_scoped_workers(workers, || loop {
            let idx = next_idx.fetch_add(1, Ordering::Relaxed);
            if idx >= total {
                break;
            }
            if idx >= earliest_fail.load(Ordering::Acquire) || cfg.is_cancelled() {
                break;
            }
            let res = run_one_obligation(
                cfg,
                spec,
                sem,
                &var_to_decl_slots,
                &bvar_to_decl_idx,
                &trans_to_act_idx,
                &base_clauses_1,
                &base_clauses_2,
                &jobs[idx],
            );
            if !matches!(&res, Ok((_, None))) {
                earliest_fail.fetch_min(idx, Ordering::AcqRel);
            }
            if let Ok(mut g) = slots[idx].lock() {
                *g = Some(res);
            }
        });
    }

    let mut obligations = Vec::with_capacity(total);
    for slot in slots {
        let Some(res) = slot.into_inner().ok().flatten() else {
            break;
        };
        let (ob, term) = match res {
            Ok(pair) => pair,
            Err(err) => return Err((err, obligations.len())),
        };
        obligations.push(ob);
        if let Some(kind) = term {
            let elapsed = t_start.elapsed().as_secs_f64();
            return Ok(match kind {
                TvOutcomeKind::Fail { reason, witness } => TvOutput {
                    status: "FAIL",
                    reason,
                    obligations,
                    seconds: elapsed,
                    witness: Some(witness),
                },
                TvOutcomeKind::Error { reason } => TvOutput {
                    status: "ERROR",
                    reason,
                    obligations,
                    seconds: elapsed,
                    witness: None,
                },
            });
        }
    }

    if cfg.is_cancelled() {
        return Err((
            SolveError::Tool("translation validation cancelled".to_string()),
            obligations.len(),
        ));
    }

    Ok(TvOutput {
        status: "PASS",
        reason: String::new(),
        obligations,
        seconds: t_start.elapsed().as_secs_f64(),
        witness: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::xry_parser::parse_xry_spec;

    fn base_ltl_pair() -> (BSemantics, Spec) {
        let sem_j = crate::json::parse_json(
            r#"{
                "mode":"ltl_complete","horizon":2,
                "vars":[{"name":"var_done","kind":"bool"}],
                "init":["cur","var_done",false],
                "assume":["const",true],
                "bad":["const",false],
                "transitions":[{"name":"act_go","label":"go","rel":["next","var_done",true]}],
                "eventuallies":[["cur","var_done",true]],
                "always_eventuallies":[],
                "justices":[["action","act_go"]],
                "compassions":[]
            }"#,
        )
        .unwrap();
        let sem = BSemantics::from_json(&sem_j).unwrap();
        let xry = "mode ltl_complete\nsteps 2\nvar var_done\ninit not var_done\naction act_go: true => next.var_done\neventually var_done\nfair act_go\n";
        let spec = parse_xry_spec(xry).unwrap();
        (sem, spec)
    }

    #[test]
    fn check_correspondence_catches_fault_injections() {
        let (sem, spec) = base_ltl_pair();
        assert!(check_correspondence(&sem, &spec).is_none());

        // B1 Fault 1: Path A drops an `eventually` constraint -> FAIL
        let mut dropped_ev = spec.clone();
        dropped_ev.eventuallies.clear();
        let r_ev = check_correspondence(&sem, &dropped_ev).expect("must fail");
        assert_eq!(r_ev.status, "FAIL");
        assert!(r_ev.reason.contains("eventually"));
        let why = r_ev.failure("s.dsl", "d").expect("no verdict");
        assert!(why.starts_with("DOMAIN MISMATCH: 1-step translation validation failed on s.dsl (declarative domain 'd'): "), "{why}");

        // B1 Fault 2: Path A has 0 actions while Side B has transition `act_go` -> FAIL
        let mut no_acts = spec.clone();
        no_acts.actions.clear();
        let r_act = check_correspondence(&sem, &no_acts).expect("must fail");
        assert_eq!(r_act.status, "FAIL");
        assert!(r_act.reason.contains("no bijection"));

        // B1 Fault 3: Auxiliary var in Path A -> NOT_APPLICABLE
        let mut aux_var = spec.clone();
        aux_var.decls.push(Decl {
            name: "aux".to_string(),
            kind: DeclKind::Bool,
            values: Vec::new(),
            atom_slots: vec![1],
        });
        let r_aux = check_correspondence(&sem, &aux_var).expect("must return N/A");
        assert_eq!(r_aux.status, "NOT_APPLICABLE");

        // B1 Fault 4: mode / horizon mismatch -> FAIL
        let mut bad_horizon = spec.clone();
        bad_horizon.steps = 99;
        assert_eq!(check_correspondence(&sem, &bad_horizon).unwrap().status, "FAIL");
        let mut bad_mode = spec;
        bad_mode.mode = Mode::Ltl;
        assert_eq!(check_correspondence(&sem, &bad_mode).unwrap().status, "FAIL");
    }

    std::thread_local! {
        static CANCEL_AFTER_FIRST: std::cell::RefCell<Option<std::sync::Arc<std::sync::atomic::AtomicBool>>> =
            const { std::cell::RefCell::new(None) };
    }

    pub(super) fn maybe_trigger_cancel_after_first() {
        CANCEL_AFTER_FIRST.with(|slot| {
            if let Some(flag) = slot.borrow().as_ref() {
                flag.store(true, Ordering::Release);
            }
        });
    }

    struct CancelAfterFirstGuard;

    impl CancelAfterFirstGuard {
        fn install(flag: std::sync::Arc<std::sync::atomic::AtomicBool>) -> Self {
            CANCEL_AFTER_FIRST.with(|slot| {
                *slot.borrow_mut() = Some(flag);
            });
            Self
        }
    }

    impl Drop for CancelAfterFirstGuard {
        fn drop(&mut self) {
            CANCEL_AFTER_FIRST.with(|slot| {
                *slot.borrow_mut() = None;
            });
        }
    }

    #[test]
    fn sequential_cancel_after_first_obligation_preserves_count() {
        let cadical =
            crate::cli::tools::find_cadical().expect("cadical binary required for TV unit test");
        let kernel = std::env::var_os("XIRYU_KERNEL")
            .filter(|v| !v.is_empty())
            .map(std::path::PathBuf::from)
            .or_else(|| crate::cli::tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel").ok())
            .or_else(|| {
                let p = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
                    .parent()?
                    .join("xiryu-kernel/target/release/xiryu-kernel");
                p.is_file().then_some(p)
            })
            .expect("xiryu-kernel binary required for TV unit test");

        let (sem, spec) = base_ltl_pair();
        let cancel = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let _guard = CancelAfterFirstGuard::install(std::sync::Arc::clone(&cancel));
        let cfg = SolverConfig {
            cadical,
            kernel,
            threads: 1,
            skip_protocol_check: true,
            cancel: Some(cancel),
            parent_cancel: None,
        };

        let err = match validate_translation_for_with_count(
            &cfg,
            &sem,
            &spec,
            TvScope::DeclaredHorizon,
        ) {
            Err(e) => e,
            Ok(out) => panic!(
                "sequential cancellation after obligation 1 must return Err, got status={}",
                out.status
            ),
        };
        assert!(
            matches!(
                &err,
                (SolveError::Tool(msg), 1) if msg == "translation validation cancelled"
            ),
            "expected Err((SolveError::Tool(\"translation validation cancelled\"), 1)), got: {err:?}"
        );
    }
}

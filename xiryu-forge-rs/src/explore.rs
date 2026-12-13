//! Explicit-state BFS & Fair-SCC LTL explorer. States are bit-packed into one `u64` when they fit
//! (`Layout`), else kept as integer-indexed vectors (`Vec<usize>`).
//! Semantic 1:1 mirror of `domain_tv.{_models, explore, explore_induction, explore_ltl}`.

use std::collections::{HashMap, HashSet, VecDeque};
use std::hash::{BuildHasher, BuildHasherDefault, Hash, Hasher};
use std::time::{Duration, Instant};

use crate::json::Json;
use crate::tv::{eval_b, BExpr, BSemantics, BTransition};

#[derive(Debug)]
pub enum ExploreError {
    Budget(String),
    Tool(String),
}

impl ExploreError {
    pub fn kind(&self) -> &'static str {
        match self {
            ExploreError::Budget(_) => "budget",
            ExploreError::Tool(_) => "tool",
        }
    }

    pub fn message(&self) -> &str {
        match self {
            ExploreError::Budget(m) | ExploreError::Tool(m) => m,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Layer {
    Cur,
    Next,
}

pub(crate) fn check_deadline(deadline: Option<Instant>) -> Result<(), ExploreError> {
    if let Some(dl) = deadline {
        if Instant::now() > dl {
            return Err(ExploreError::Budget("explicit search timed out".to_string()));
        }
    }
    Ok(())
}

pub(crate) fn fold(e: &BExpr) -> BExpr {
    subst(e, None, &[])
}

pub(crate) fn subst(e: &BExpr, layer: Option<Layer>, s: &[usize]) -> BExpr {
    match e {
        BExpr::Const(v) => BExpr::Const(*v),
        BExpr::Cur(vi, vali) => {
            if layer == Some(Layer::Cur) {
                BExpr::Const(s[*vi] == *vali)
            } else {
                BExpr::Cur(*vi, *vali)
            }
        }
        BExpr::Next(vi, vali) => {
            if layer == Some(Layer::Next) {
                BExpr::Const(s[*vi] == *vali)
            } else {
                BExpr::Next(*vi, *vali)
            }
        }
        BExpr::Action(ai) => BExpr::Action(*ai),
        BExpr::Not(sub) => {
            let x = subst(sub, layer, s);
            match x {
                BExpr::Const(v) => BExpr::Const(!v),
                other => BExpr::Not(Box::new(other)),
            }
        }
        BExpr::And(args) | BExpr::Or(args) => {
            let is_and = matches!(e, BExpr::And(_));
            let mut items = Vec::new();
            for sub in args {
                let y = subst(sub, layer, s);
                match y {
                    BExpr::Const(v) if v != is_and => return BExpr::Const(v),
                    BExpr::Const(_) => {}
                    BExpr::And(inner) if is_and => items.extend(inner),
                    BExpr::Or(inner) if !is_and => items.extend(inner),
                    other => items.push(other),
                }
            }
            if items.is_empty() {
                return BExpr::Const(is_and);
            }
            if items.len() == 1 {
                return items.into_iter().next().unwrap();
            }
            if is_and {
                BExpr::And(items)
            } else {
                BExpr::Or(items)
            }
        }
    }
}

fn atom_vars(e: &BExpr, layer: Layer, out: &mut Vec<usize>) {
    match e {
        BExpr::Cur(vi, _) if layer == Layer::Cur => out.push(*vi),
        BExpr::Next(vi, _) if layer == Layer::Next => out.push(*vi),
        BExpr::Not(sub) => atom_vars(sub, layer, out),
        BExpr::And(args) | BExpr::Or(args) => {
            for s in args {
                atom_vars(s, layer, out);
            }
        }
        _ => {}
    }
}

fn eval3(e: &BExpr, layer: Layer, asg: &[Option<usize>]) -> Result<Option<bool>, ExploreError> {
    match e {
        BExpr::Const(v) => Ok(Some(*v)),
        BExpr::Cur(vi, vali) => {
            if layer != Layer::Cur {
                return Err(ExploreError::Tool("unexpected cur atom".to_string()));
            }
            Ok(asg[*vi].map(|v| v == *vali))
        }
        BExpr::Next(vi, vali) => {
            if layer != Layer::Next {
                return Err(ExploreError::Tool("unexpected next atom".to_string()));
            }
            Ok(asg[*vi].map(|v| v == *vali))
        }
        BExpr::Action(_) => Ok(None),
        BExpr::Not(sub) => Ok(eval3(sub, layer, asg)?.map(|x| !x)),
        BExpr::And(args) => {
            let mut unknown = false;
            for sub in args {
                match eval3(sub, layer, asg)? {
                    None => unknown = true,
                    Some(false) => return Ok(Some(false)),
                    Some(true) => {}
                }
            }
            Ok(if unknown { None } else { Some(true) })
        }
        BExpr::Or(args) => {
            let mut unknown = false;
            for sub in args {
                match eval3(sub, layer, asg)? {
                    None => unknown = true,
                    Some(true) => return Ok(Some(true)),
                    Some(false) => {}
                }
            }
            Ok(if unknown { None } else { Some(false) })
        }
    }
}

pub(crate) fn models(
    sem: &BSemantics,
    e: &BExpr,
    layer: Layer,
    cap: usize,
    deadline: Option<Instant>,
) -> Result<Vec<Vec<usize>>, ExploreError> {
    check_deadline(deadline)?;
    if matches!(e, BExpr::Const(false)) {
        return Ok(Vec::new());
    }

    let nvars = sem.vars.len();
    let mut dom: Vec<Vec<usize>> = sem
        .vars
        .iter()
        .map(|v| (0..v.values.len()).collect())
        .collect();

    let empty_conj: [BExpr; 0] = [];
    let single_conj;
    let conj: &[BExpr] = match e {
        BExpr::And(items) => items.as_slice(),
        BExpr::Const(_) => &empty_conj,
        other => {
            single_conj = [other.clone()];
            &single_conj
        }
    };

    let mut rest: Vec<&BExpr> = Vec::new();
    for c in conj {
        match (layer, c) {
            (Layer::Cur, BExpr::Cur(vi, vali)) | (Layer::Next, BExpr::Next(vi, vali)) => {
                if dom[*vi].contains(vali) {
                    dom[*vi].clear();
                    dom[*vi].push(*vali);
                } else {
                    dom[*vi].clear();
                }
            }
            (Layer::Cur, BExpr::Not(sub)) => {
                if let BExpr::Cur(vi, vali) = sub.as_ref() {
                    dom[*vi].retain(|x| x != vali);
                } else {
                    rest.push(c);
                }
            }
            (Layer::Next, BExpr::Not(sub)) => {
                if let BExpr::Next(vi, vali) = sub.as_ref() {
                    dom[*vi].retain(|x| x != vali);
                } else {
                    rest.push(c);
                }
            }
            _ => rest.push(c),
        }
    }

    if dom.iter().any(|d| d.is_empty()) {
        return Ok(Vec::new());
    }

    let mut parent: Vec<usize> = (0..nvars).collect();
    fn find(parent: &mut [usize], mut x: usize) -> usize {
        while parent[x] != x {
            parent[x] = parent[parent[x]];
            x = parent[x];
        }
        x
    }

    let mut cvars: Vec<Vec<usize>> = Vec::with_capacity(rest.len());
    for c in &rest {
        let mut vs = Vec::new();
        atom_vars(c, layer, &mut vs);
        vs.sort_unstable();
        vs.dedup();
        if let Some(&first) = vs.first() {
            for &a in &vs[1..] {
                let ra = find(&mut parent, first);
                let rb = find(&mut parent, a);
                if ra != rb {
                    parent[rb] = ra;
                }
            }
        }
        cvars.push(vs);
    }

    // Group conjunct indices by connected component root, preserving first-seen insertion order
    // (mirroring Python dict insertion order in `domain_tv._models`).
    let mut groups_map: HashMap<usize, Vec<usize>> = HashMap::new();
    let mut group_roots: Vec<usize> = Vec::new();
    for (i, vs) in cvars.iter().enumerate() {
        if vs.is_empty() {
            let empty_asg = vec![None; nvars];
            if eval3(rest[i], layer, &empty_asg)? != Some(true) {
                return Ok(Vec::new());
            }
            continue;
        }
        let root = find(&mut parent, vs[0]);
        groups_map
            .entry(root)
            .or_insert_with(|| {
                group_roots.push(root);
                Vec::new()
            })
            .push(i);
    }

    // Each part is (component vars, Vec<Vec<usize>> assignments for those vars).
    let mut parts: Vec<(Vec<usize>, Vec<Vec<usize>>)> = Vec::new();
    let mut constrained = vec![false; nvars];
    let mut search_ticks: usize = 0;

    for root in group_roots {
        let idxs = &groups_map[&root];
        let mut gvars: Vec<usize> = idxs
            .iter()
            .flat_map(|&i| cvars[i].iter().copied())
            .collect();
        gvars.sort_by(|&a, &b| sem.vars[a].name.cmp(&sem.vars[b].name));
        gvars.dedup();
        for &v in &gvars {
            constrained[v] = true;
        }
        let gcon: Vec<&BExpr> = idxs.iter().map(|&i| rest[i]).collect();

        let mut sols: Vec<Vec<usize>> = Vec::new();
        let mut cur_part = vec![0usize; gvars.len()];
        let mut asg: Vec<Option<usize>> = vec![None; nvars];

        fn search(
            k: usize,
            gvars: &[usize],
            gcon: &[&BExpr],
            dom: &[Vec<usize>],
            layer: Layer,
            cap: usize,
            deadline: Option<Instant>,
            search_ticks: &mut usize,
            cur_part: &mut [usize],
            asg: &mut [Option<usize>],
            sols: &mut Vec<Vec<usize>>,
        ) -> Result<(), ExploreError> {
            *search_ticks += 1;
            if (*search_ticks & 255) == 0 {
                check_deadline(deadline)?;
            }
            if k == gvars.len() {
                sols.push(cur_part.to_vec());
                if sols.len() > cap {
                    return Err(ExploreError::Budget(format!("more than {cap} assignments")));
                }
                return Ok(());
            }
            let vi = gvars[k];
            for &val in &dom[vi] {
                cur_part[k] = val;
                asg[vi] = Some(val);
                let mut ok = true;
                for &c in gcon {
                    if eval3(c, layer, asg)? == Some(false) {
                        ok = false;
                        break;
                    }
                }
                if ok {
                    search(k + 1, gvars, gcon, dom, layer, cap, deadline, search_ticks, cur_part, asg, sols)?;
                }
                asg[vi] = None;
            }
            Ok(())
        }

        search(
            0,
            &gvars,
            &gcon,
            &dom,
            layer,
            cap,
            deadline,
            &mut search_ticks,
            &mut cur_part,
            &mut asg,
            &mut sols,
        )?;
        if sols.is_empty() {
            return Ok(Vec::new());
        }
        parts.push((gvars, sols));
    }

    for vi in 0..nvars {
        if !constrained[vi] {
            let sols: Vec<Vec<usize>> = dom[vi].iter().map(|&val| vec![val]).collect();
            parts.push((vec![vi], sols));
        }
    }

    let mut total: usize = 1;
    for (_, p_sols) in &parts {
        total = total
            .checked_mul(p_sols.len())
            .filter(|&t| t <= cap)
            .ok_or_else(|| ExploreError::Budget(format!("more than {cap} assignments")))?;
    }

    let mut out: Vec<Vec<usize>> = vec![vec![0usize; nvars]; total];
    let mut repeat = total;
    for (p_vars, p_sols) in &parts {
        let block = p_sols.len();
        repeat /= block;
        let stride = block * repeat;
        for (idx, row) in out.iter_mut().enumerate() {
            let choice = (idx % stride) / repeat;
            for (&vi, &val) in p_vars.iter().zip(p_sols[choice].iter()) {
                row[vi] = val;
            }
        }
    }
    Ok(out)
}

#[derive(Debug, Clone)]
pub struct ExploreOutput {
    pub status: &'static str,
    pub depth: Option<usize>,
    pub states: usize,
}

impl ExploreOutput {
    pub fn to_json(&self) -> Json {
        Json::Object(vec![
            ("status".to_string(), Json::Str(self.status.to_string())),
            (
                "depth".to_string(),
                self.depth.map(|d| Json::Int(d as i64)).unwrap_or(Json::Null),
            ),
            ("states".to_string(), Json::Int(self.states as i64)),
        ])
    }
}

// ------------------------------------------------------------------ state spaces
//
// The search loops below (`safety_bfs`, `explore_ltl` and the fair-SCC helpers) are generic over a
// `Space`: how states are stored and how the successors of one state under one transition are
// produced. Two spaces exist:
//
// * `VecSpace` (the original reading): a state is a `Vec<usize>` of value indices and the
//   successors of `s` under `t` are `models(subst(t.rel, cur := s), next)`.
// * `PackedSpace` (Issue #52): a state is one `u64` holding every variable's value index in
//   `ceil(log2(|domain|))` bits, and each transition relation is compiled once into lookup tables
//   (see `CompiledTrans`). It is used only when every domain has 1..=64 values and the fields fit
//   in 64 bits (`Layout::new`); anything else runs on `VecSpace` (never a wrapped / truncated key).
//
// Both spaces return the successors of (s, t) in the same order, so the verdict, depth and state
// count (including the count at the first violation) do not depend on the space; the unit tests
// below check this differentially on random semantics.

trait Space {
    type Key: Clone + Eq + Hash;
    type Hasher: BuildHasher + Default;

    fn seen(&self, initial: usize, _max_states: usize) -> Seen<Self::Key, Self::Hasher> {
        Seen::sparse(initial)
    }

    /// `models(fold(init & assume), cur)` as keys.
    fn init_states(
        &mut self,
        sem: &BSemantics,
        cap: usize,
        deadline: Option<Instant>,
    ) -> Result<Vec<Self::Key>, ExploreError>;

    /// Replace `out` by the successors of `s` under transition `ti`, in `models` order.
    fn successors(
        &mut self,
        sem: &BSemantics,
        ti: usize,
        s: &Self::Key,
        cap: usize,
        deadline: Option<Instant>,
        out: &mut Vec<Self::Key>,
    ) -> Result<(), ExploreError>;

    /// The value indices of `k` (one per variable).
    fn vals<'a>(&self, k: &'a Self::Key, buf: &'a mut Vec<usize>) -> &'a [usize];
}

struct VecSpace;

impl Space for VecSpace {
    type Key = Vec<usize>;
    type Hasher = std::collections::hash_map::RandomState;

    fn init_states(
        &mut self,
        sem: &BSemantics,
        cap: usize,
        deadline: Option<Instant>,
    ) -> Result<Vec<Vec<usize>>, ExploreError> {
        let init_expr = fold(&BExpr::And(vec![sem.init.clone(), sem.assume.clone()]));
        models(sem, &init_expr, Layer::Cur, cap, deadline)
    }

    fn successors(
        &mut self,
        sem: &BSemantics,
        ti: usize,
        s: &Vec<usize>,
        cap: usize,
        deadline: Option<Instant>,
        out: &mut Vec<Vec<usize>>,
    ) -> Result<(), ExploreError> {
        let res = subst(&sem.transitions[ti].rel, Some(Layer::Cur), s);
        *out = models(sem, &res, Layer::Next, cap, deadline)?;
        Ok(())
    }

    fn vals<'a>(&self, k: &'a Vec<usize>, _buf: &'a mut Vec<usize>) -> &'a [usize] {
        k.as_slice()
    }
}

/// Bit layout of a packed state: variable `i` occupies `width[i]` bits at `shift[i]`.
#[derive(Debug, Clone)]
pub(crate) struct Layout {
    shift: Vec<u32>,
    width: Vec<u32>,
    size: Vec<usize>,
    /// All values of variable `i` as a value-index bitmask (`size[i]` low bits set).
    full: Vec<u64>,
}

/// Bits needed for a value index in `0..n` (`n >= 1`).
fn index_bits(n: usize) -> u32 {
    if n <= 1 {
        0
    } else {
        usize::BITS - (n - 1).leading_zeros()
    }
}

impl Layout {
    /// The packed layout of `sem`, or `None` if some domain is empty or has more than 64 values
    /// (value sets are `u64` masks) or the fields need more than 64 bits in total.
    pub(crate) fn new(sem: &BSemantics) -> Option<Layout> {
        let n = sem.vars.len();
        let mut lay = Layout {
            shift: Vec::with_capacity(n),
            width: Vec::with_capacity(n),
            size: Vec::with_capacity(n),
            full: Vec::with_capacity(n),
        };
        let mut used: u32 = 0;
        for v in &sem.vars {
            let size = v.values.len();
            if size == 0 || size > 64 {
                return None;
            }
            let w = index_bits(size);
            if used + w > 64 {
                return None;
            }
            lay.shift.push(used);
            lay.width.push(w);
            lay.size.push(size);
            lay.full.push(if size == 64 { u64::MAX } else { (1u64 << size) - 1 });
            used += w;
        }
        Some(lay)
    }

    #[inline]
    fn field_mask(&self, vi: usize) -> u64 {
        let w = self.width[vi];
        if w == 0 {
            0
        } else {
            ((1u64 << w) - 1) << self.shift[vi]
        }
    }

    #[inline]
    pub(crate) fn get(&self, s: u64, vi: usize) -> usize {
        let w = self.width[vi];
        if w == 0 {
            0
        } else {
            ((s >> self.shift[vi]) & ((1u64 << w) - 1)) as usize
        }
    }

    #[inline]
    fn place(&self, vi: usize, val: usize) -> u64 {
        debug_assert!(val < self.size[vi]);
        if self.width[vi] == 0 {
            0
        } else {
            (val as u64) << self.shift[vi]
        }
    }

    pub(crate) fn pack(&self, vals: &[usize]) -> u64 {
        let mut s = 0u64;
        for (vi, &val) in vals.iter().enumerate() {
            s |= self.place(vi, val);
        }
        s
    }

    pub(crate) fn unpack(&self, s: u64, out: &mut Vec<usize>) {
        out.clear();
        out.extend((0..self.size.len()).map(|vi| self.get(s, vi)));
    }
}

/// splitmix64 finaliser over a `u64` key (the std `RandomState` SipHash is the hot spot otherwise).
#[derive(Default, Clone, Copy)]
struct U64Hasher(u64);

impl Hasher for U64Hasher {
    fn finish(&self) -> u64 {
        self.0
    }

    fn write(&mut self, bytes: &[u8]) {
        for &b in bytes {
            self.write_u64(self.0 ^ u64::from(b));
        }
    }

    fn write_u64(&mut self, x: u64) {
        let mut z = (self.0 ^ x).wrapping_add(0x9E37_79B9_7F4A_7C15);
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        self.0 = z ^ (z >> 31);
    }
}

/// The `subst(leaf, cur := s)` result of one top-level conjunct for one valuation of the cur
/// variables it reads, flattened into `models` conjunct items.
#[derive(Debug, Clone, PartialEq, Eq)]
enum LeafRes {
    /// `Const(false)`: the transition has no successor.
    False,
    /// `next(v) = val` (`true`) / `!next(v) = val` (`false`) atoms; `rest` if some item is
    /// anything else (then the state takes the `VecSpace` path for this transition).
    Items { atoms: Vec<(usize, bool, usize)>, rest: bool },
}

#[derive(Debug, Clone)]
struct Leaf {
    /// (variable, mixed-radix stride) of the cur variables the conjunct reads.
    keys: Vec<(usize, usize)>,
    table: Vec<LeafRes>,
}

/// A conjunction of current-value tests, frame copies and fixed assignments.
/// If any unfrozen variable lacks an assignment, enumeration is still needed.
#[derive(Debug, Clone, Default)]
struct FixedStep {
    mask: u64,
    expected: u64,
    write: u64,
}

impl FixedStep {
    fn compile(lay: &Layout, terms: &[&BExpr], enum_vars: &[usize]) -> Option<Self> {
        let mut step = Self::default();
        let mut assigned = vec![false; lay.size.len()];
        for term in terms {
            match **term {
                BExpr::Cur(i, v) if v < lay.size[i] && step.mask & lay.field_mask(i) == 0 => {
                    step.mask |= lay.field_mask(i);
                    step.expected |= lay.place(i, v);
                }
                BExpr::Next(i, v) if v < lay.size[i] && !assigned[i] => {
                    assigned[i] = true;
                    step.write |= lay.place(i, v);
                }
                _ => return None,
            }
        }
        enum_vars.iter().all(|&i| assigned[i]).then_some(step)
    }
}

/// One transition relation compiled for `PackedSpace`.
///
/// `subst` over an `And` is the flattened concatenation of `subst` over its conjuncts (or
/// `Const(false)` if one of them folds to it), and `subst` of a conjunct depends only on the cur
/// variables it reads. So each top-level conjunct (`leaf`) is tabulated once over those
/// variables. A leaf that is a frame `next(x) = cur(x)` for every value of `x`, on a variable no
/// other leaf constrains, is not looked up at all: the next state copies `x`'s bits (`keep`).
#[derive(Debug, Clone)]
struct CompiledTrans {
    fixed: Option<FixedStep>,
    /// Too large to tabulate: every state takes the `VecSpace` path for this transition.
    slow: bool,
    leaves: Vec<Leaf>,
    keep: u64,
    /// Variables whose next value comes from the value masks, ascending.
    enum_vars: Vec<usize>,
}

/// Largest per-conjunct table (product of the domains of the cur variables it reads).
const LEAF_TABLE_CAP: usize = 4096;

fn and_leaves<'a>(e: &'a BExpr, out: &mut Vec<&'a BExpr>) {
    match e {
        BExpr::And(args) => {
            for a in args {
                and_leaves(a, out);
            }
        }
        other => out.push(other),
    }
}

fn cur_vars(e: &BExpr, out: &mut Vec<usize>) {
    match e {
        BExpr::Cur(vi, _) => out.push(*vi),
        BExpr::Not(sub) => cur_vars(sub, out),
        BExpr::And(args) | BExpr::Or(args) => {
            for a in args {
                cur_vars(a, out);
            }
        }
        _ => {}
    }
}

fn classify(r: BExpr) -> LeafRes {
    let items = match r {
        BExpr::Const(false) => return LeafRes::False,
        BExpr::Const(true) => Vec::new(),
        BExpr::And(items) => items,
        other => vec![other],
    };
    let mut atoms = Vec::with_capacity(items.len());
    let mut rest = false;
    for it in items {
        match it {
            BExpr::Next(vi, val) => atoms.push((vi, true, val)),
            BExpr::Not(sub) => match *sub {
                BExpr::Next(vi, val) => atoms.push((vi, false, val)),
                _ => rest = true,
            },
            _ => rest = true,
        }
    }
    LeafRes::Items { atoms, rest }
}

fn compile_trans(
    lay: &Layout,
    rel: &BExpr,
    deadline: Option<Instant>,
) -> Result<CompiledTrans, ExploreError> {
    check_deadline(deadline)?;
    let nvars = lay.size.len();
    let slow = CompiledTrans {
        fixed: None,
        slow: true,
        leaves: Vec::new(),
        keep: 0,
        enum_vars: Vec::new(),
    };
    let mut raw = Vec::new();
    and_leaves(rel, &mut raw);

    let mut leaves: Vec<Leaf> = Vec::with_capacity(raw.len());
    let mut frame_of: Vec<Option<usize>> = Vec::with_capacity(raw.len());
    let mut asg = vec![0usize; nvars];
    for &leaf in &raw {
        let mut vs = Vec::new();
        cur_vars(leaf, &mut vs);
        vs.sort_unstable();
        vs.dedup();
        let mut entries: usize = 1;
        let mut keys = Vec::with_capacity(vs.len());
        for &vi in vs.iter().rev() {
            keys.push((vi, entries));
            entries = match entries.checked_mul(lay.size[vi]) {
                Some(e) if e <= LEAF_TABLE_CAP => e,
                _ => return Ok(slow),
            };
        }
        keys.reverse();
        let mut table = Vec::with_capacity(entries);
        for idx in 0..entries {
            check_deadline(deadline)?;
            for &(vi, stride) in &keys {
                asg[vi] = (idx / stride) % lay.size[vi];
            }
            table.push(classify(subst(leaf, Some(Layer::Cur), &asg)));
        }
        let frame = match keys.as_slice() {
            [(x, _)] => {
                let x = *x;
                let is_frame = table.iter().enumerate().all(|(v, r)| {
                    *r == LeafRes::Items {
                        atoms: vec![(x, true, v)],
                        rest: false,
                    }
                });
                is_frame.then_some(x)
            }
            _ => None,
        };
        frame_of.push(frame);
        leaves.push(Leaf { keys, table });
    }

    // Variables some non-frame leaf may constrain: a frame on such a variable is looked up too.
    let mut touched = vec![false; nvars];
    for (leaf, fr) in leaves.iter().zip(&frame_of) {
        if fr.is_none() {
            for r in &leaf.table {
                if let LeafRes::Items { atoms, .. } = r {
                    for &(vi, _, _) in atoms {
                        touched[vi] = true;
                    }
                }
            }
        }
    }
    let mut keep = 0u64;
    let mut kept = vec![false; nvars];
    let mut active = Vec::with_capacity(leaves.len());
    let mut terms = Vec::new();
    for ((leaf, fr), term) in leaves.into_iter().zip(frame_of).zip(raw) {
        match fr {
            Some(x) if !touched[x] => {
                keep |= lay.field_mask(x);
                kept[x] = true;
            }
            _ => {
                active.push(leaf);
                terms.push(term);
            }
        }
    }
    let enum_vars: Vec<_> = (0..nvars).filter(|&vi| !kept[vi]).collect();
    Ok(CompiledTrans {
        fixed: FixedStep::compile(lay, &terms, &enum_vars),
        slow: false,
        leaves: active,
        keep,
        enum_vars,
    })
}

struct PackedSpace {
    lay: Layout,
    trans: Vec<CompiledTrans>,
    masks: Vec<u64>,
    multi: Vec<usize>,
    cur: Vec<usize>,
}

impl PackedSpace {
    fn new(sem: &BSemantics, lay: Layout, deadline: Option<Instant>) -> Result<Self, ExploreError> {
        let trans = sem.transitions.iter()
            .map(|t| compile_trans(&lay, &t.rel, deadline))
            .collect::<Result<_, _>>()?;
        let n = lay.size.len();
        Ok(PackedSpace {
            lay,
            trans,
            masks: vec![0; n],
            multi: Vec::with_capacity(n),
            cur: Vec::with_capacity(n),
        })
    }

    /// The `VecSpace` path for one (state, transition).
    fn successors_generic(
        &mut self,
        sem: &BSemantics,
        ti: usize,
        s: u64,
        cap: usize,
        deadline: Option<Instant>,
        out: &mut Vec<u64>,
    ) -> Result<(), ExploreError> {
        self.lay.unpack(s, &mut self.cur);
        let res = subst(&sem.transitions[ti].rel, Some(Layer::Cur), &self.cur);
        for st in models(sem, &res, Layer::Next, cap, deadline)? {
            out.push(self.lay.pack(&st));
        }
        Ok(())
    }

    fn emit(&self, k: usize, acc: u64, out: &mut Vec<u64>) {
        if k == self.multi.len() {
            out.push(acc);
            return;
        }
        let vi = self.multi[k];
        let mut m = self.masks[vi];
        while m != 0 {
            let val = m.trailing_zeros() as usize;
            self.emit(k + 1, acc | self.lay.place(vi, val), out);
            m &= m - 1;
        }
    }
}

impl Space for PackedSpace {
    type Key = u64;
    type Hasher = BuildHasherDefault<U64Hasher>;

    fn seen(&self, initial: usize, max_states: usize) -> Seen<u64, Self::Hasher> {
        // One bit per packed key, including unused encodings of non-power-of-two
        // domains. Limit the bitmap to 16 MiB and one byte per budgeted state.
        let width: u32 = self.lay.width.iter().sum();
        if width <= 27 {
            let bytes = 1usize << width.saturating_sub(3);
            if bytes <= max_states {
                return Seen::Bitmap {
                    bits: vec![0; bytes],
                    index: |key| *key as usize,
                    count: 0,
                };
            }
        }
        Seen::sparse(initial)
    }

    fn init_states(
        &mut self,
        sem: &BSemantics,
        cap: usize,
        deadline: Option<Instant>,
    ) -> Result<Vec<u64>, ExploreError> {
        Ok(VecSpace
            .init_states(sem, cap, deadline)?
            .iter()
            .map(|st| self.lay.pack(st))
            .collect())
    }

    fn successors(
        &mut self,
        sem: &BSemantics,
        ti: usize,
        s: &u64,
        cap: usize,
        deadline: Option<Instant>,
        out: &mut Vec<u64>,
    ) -> Result<(), ExploreError> {
        out.clear();
        let s = *s;
        let ct = &self.trans[ti];
        // With cap zero keep the normal assignment-budget error, including its order.
        if let Some(step) = &ct.fixed {
            if cap != 0 {
                if s & step.mask == step.expected {
                    out.push((s & ct.keep) | step.write);
                }
                return Ok(());
            }
        }
        if ct.slow {
            return self.successors_generic(sem, ti, s, cap, deadline, out);
        }
        for &vi in &ct.enum_vars {
            self.masks[vi] = self.lay.full[vi];
        }
        for leaf in &ct.leaves {
            let mut idx = 0usize;
            for &(vi, stride) in &leaf.keys {
                idx += self.lay.get(s, vi) * stride;
            }
            match &leaf.table[idx] {
                LeafRes::False => return Ok(()),
                LeafRes::Items { rest: true, .. } => {
                    return self.successors_generic(sem, ti, s, cap, deadline, out);
                }
                LeafRes::Items { atoms, .. } => {
                    for &(vi, eq, val) in atoms {
                        let bit = if val < 64 { 1u64 << val } else { 0 };
                        if eq {
                            self.masks[vi] &= bit;
                        } else {
                            self.masks[vi] &= !bit;
                        }
                    }
                }
            }
        }
        // `models` with only atom conjuncts: empty domain -> no model; then the product of the
        // domain sizes against `cap`; then the product with the first variable varying slowest.
        if ct.enum_vars.iter().any(|&vi| self.masks[vi] == 0) {
            return Ok(());
        }
        // (`models` multiplies one factor per variable, frame variables contributing 1, so with
        // at least one variable the check is `product > cap`; with none there is no check.)
        let mut total: Option<usize> = Some(1);
        let mut fixed = s & ct.keep;
        self.multi.clear();
        for &vi in &ct.enum_vars {
            let m = self.masks[vi];
            total = total.and_then(|t| t.checked_mul(m.count_ones() as usize));
            if m.count_ones() == 1 {
                fixed |= self.lay.place(vi, m.trailing_zeros() as usize);
            } else {
                self.multi.push(vi);
            }
        }
        if !self.lay.size.is_empty() && total.map_or(true, |t| t > cap) {
            return Err(ExploreError::Budget(format!("more than {cap} assignments")));
        }
        self.emit(0, fixed, out);
        Ok(())
    }

    fn vals<'a>(&self, k: &'a u64, buf: &'a mut Vec<usize>) -> &'a [usize] {
        self.lay.unpack(*k, buf);
        buf.as_slice()
    }
}

// Safety BFS needs only membership and the number of distinct states.
// The ordered frontiers still determine traversal and first violation.
enum Seen<K, H> {
    Sparse(HashSet<K, H>),
    Bitmap { bits: Vec<u8>, index: fn(&K) -> usize, count: usize },
}

impl<K: Eq + Hash, H: BuildHasher + Default> Seen<K, H> {
    fn sparse(initial: usize) -> Self {
        Self::Sparse(HashSet::with_capacity_and_hasher(initial, H::default()))
    }

    fn contains(&self, key: &K) -> bool {
        match self {
            Self::Sparse(set) => set.contains(key),
            Self::Bitmap { bits, index, .. } => {
                let i = index(key);
                bits[i / 8] & (1 << (i % 8)) != 0
            }
        }
    }

    fn insert(&mut self, key: K) -> bool {
        match self {
            Self::Sparse(set) => set.insert(key),
            Self::Bitmap { bits, index, count } => {
                let i = index(&key);
                let byte = &mut bits[i / 8];
                let mask = 1 << (i % 8);
                let new = *byte & mask == 0;
                *byte |= mask;
                *count += usize::from(new);
                new
            }
        }
    }

    fn len(&self) -> usize {
        match self {
            Self::Sparse(set) => set.len(),
            Self::Bitmap { count, .. } => *count,
        }
    }
}

fn safety_bfs<S: Space>(
    sp: &mut S,
    sem: &BSemantics,
    max_states: usize,
    max_depth: Option<usize>,
    deadline: Option<Instant>,
) -> Result<ExploreOutput, ExploreError> {
    check_deadline(deadline)?;
    let init_states = sp.init_states(sem, max_states, deadline)?;
    if init_states.is_empty() {
        return Ok(ExploreOutput {
            status: "VACUOUS",
            depth: None,
            states: 0,
        });
    }

    let trans = &sem.transitions;
    let eval_err = |e: String| ExploreError::Tool(e);
    let mut buf: Vec<usize> = Vec::with_capacity(sem.vars.len());

    let mut seen = sp.seen(init_states.len().min(max_states), max_states);
    let mut frontier: Vec<S::Key> = Vec::with_capacity(init_states.len());
    for st in init_states {
        if !seen.insert(st.clone()) {
            continue;
        }
        if eval_b(&sem.bad, sp.vals(&st, &mut buf), None, None, trans).map_err(eval_err)? {
            return Ok(ExploreOutput {
                status: "VIOLATION",
                depth: Some(0),
                states: seen.len(),
            });
        }
        frontier.push(st);
    }

    let mut succ: Vec<S::Key> = Vec::new();
    let mut depth = 0usize;
    while !frontier.is_empty() && max_depth.map_or(true, |md| depth < md) {
        depth += 1;
        check_deadline(deadline)?;
        let mut nxt: Vec<S::Key> = Vec::new();
        for st in &frontier {
            check_deadline(deadline)?;
            for ti in 0..trans.len() {
                sp.successors(sem, ti, st, max_states, deadline, &mut succ)?;
                for st2 in succ.drain(..) {
                    if seen.contains(&st2)
                        || !eval_b(&sem.assume, sp.vals(&st2, &mut buf), None, None, trans)
                            .map_err(eval_err)?
                    {
                        continue;
                    }
                    if seen.len() >= max_states {
                        return Err(ExploreError::Budget(format!("more than {max_states} states")));
                    }
                    seen.insert(st2.clone());
                    if eval_b(&sem.bad, sp.vals(&st2, &mut buf), None, None, trans)
                        .map_err(eval_err)?
                    {
                        return Ok(ExploreOutput {
                            status: "VIOLATION",
                            depth: Some(depth),
                            states: seen.len(),
                        });
                    }
                    nxt.push(st2);
                }
            }
        }
        frontier = nxt;
    }

    Ok(ExploreOutput {
        status: "VERIFIED",
        depth: None,
        states: seen.len(),
    })
}

fn tarjan_sccs(
    nodes: &[usize],
    cur_adj: &HashMap<usize, Vec<(usize, usize)>>,
    deadline: Option<Instant>,
) -> Result<Vec<Vec<usize>>, ExploreError> {
    let mut index: usize = 0;
    let mut indices: HashMap<usize, usize> = HashMap::with_capacity(nodes.len());
    let mut lowlink: HashMap<usize, usize> = HashMap::with_capacity(nodes.len());
    let mut stack: Vec<usize> = Vec::new();
    let mut on_stack: HashSet<usize> = HashSet::new();
    let mut sccs: Vec<Vec<usize>> = Vec::new();
    let mut ticks: usize = 0;

    for &start in nodes {
        if indices.contains_key(&start) {
            continue;
        }
        let mut call_stack: Vec<(usize, usize, bool)> = vec![(start, 0, true)];
        while let Some((v, mut ei, entering)) = call_stack.pop() {
            ticks += 1;
            if (ticks & 255) == 0 {
                check_deadline(deadline)?;
            }
            if entering {
                indices.insert(v, index);
                lowlink.insert(v, index);
                index += 1;
                stack.push(v);
                on_stack.insert(v);
            } else {
                let (_, w) = cur_adj[&v][ei - 1];
                let lw = lowlink[&w];
                let lv = lowlink[&v];
                if lw < lv {
                    lowlink.insert(v, lw);
                }
            }

            let edges_v = &cur_adj[&v];
            let mut broke = false;
            while ei < edges_v.len() {
                let (_, w) = edges_v[ei];
                ei += 1;
                if !indices.contains_key(&w) {
                    call_stack.push((v, ei, false));
                    call_stack.push((w, 0, true));
                    broke = true;
                    break;
                } else if on_stack.contains(&w) {
                    let iw = indices[&w];
                    let lv = lowlink[&v];
                    if iw < lv {
                        lowlink.insert(v, iw);
                    }
                }
            }
            if !broke && lowlink[&v] == indices[&v] {
                let mut comp = Vec::new();
                while let Some(w) = stack.pop() {
                    on_stack.remove(&w);
                    comp.push(w);
                    if w == v {
                        break;
                    }
                }
                sccs.push(comp);
            }
        }
    }
    Ok(sccs)
}

/// `eval_b(e, states[u], states[v], action)` for an edge of the explored graph.
fn eval_edge<S: Space>(
    sp: &S,
    states: &[S::Key],
    sem: &BSemantics,
    e: &BExpr,
    u: usize,
    act_idx: usize,
    v: usize,
    bufs: &mut (Vec<usize>, Vec<usize>),
) -> Result<bool, ExploreError> {
    let trans: &[BTransition] = &sem.transitions;
    let act_name = trans[act_idx].name.as_str();
    let (b1, b2) = bufs;
    let su = sp.vals(&states[u], b1);
    let sv = sp.vals(&states[v], b2);
    eval_b(e, su, Some(sv), Some(act_name), trans).map_err(ExploreError::Tool)
}

fn check_fair_scc<S: Space>(
    comp: &[usize],
    cur_adj: &HashMap<usize, Vec<(usize, usize)>>,
    sp: &S,
    states: &[S::Key],
    sem: &BSemantics,
    deadline: Option<Instant>,
) -> Result<bool, ExploreError> {
    check_deadline(deadline)?;
    let cset: HashSet<usize> = comp.iter().copied().collect();
    let mut sub_adj: HashMap<usize, Vec<(usize, usize)>> = HashMap::with_capacity(comp.len());
    for &u in comp {
        let filtered: Vec<(usize, usize)> = cur_adj[&u]
            .iter()
            .copied()
            .filter(|&(_, v)| cset.contains(&v))
            .collect();
        sub_adj.insert(u, filtered);
    }
    if comp.len() == 1 && sub_adj[&comp[0]].is_empty() {
        return Ok(false);
    }

    let mut bufs = (Vec::new(), Vec::new());

    for jexpr in &sem.justices {
        let mut sat = false;
        'outer_j: for &u in comp {
            for &(act_idx, v) in &sub_adj[&u] {
                if eval_edge(sp, states, sem, jexpr, u, act_idx, v, &mut bufs)? {
                    sat = true;
                    break 'outer_j;
                }
            }
        }
        if !sat {
            return Ok(false);
        }
    }

    for (en_expr, tk_expr) in &sem.compassions {
        let mut taken_sat = false;
        'outer_tk: for &u in comp {
            for &(act_idx, v) in &sub_adj[&u] {
                if eval_edge(sp, states, sem, tk_expr, u, act_idx, v, &mut bufs)? {
                    taken_sat = true;
                    break 'outer_tk;
                }
            }
        }
        if taken_sat {
            continue;
        }
        let mut enabled_seen = false;
        'outer_en: for &u in comp {
            for &(act_idx, v) in &sub_adj[&u] {
                if eval_edge(sp, states, sem, en_expr, u, act_idx, v, &mut bufs)? {
                    enabled_seen = true;
                    break 'outer_en;
                }
            }
        }
        if enabled_seen {
            let mut pruned: HashMap<usize, Vec<(usize, usize)>> = HashMap::with_capacity(comp.len());
            for &u in comp {
                let mut edges = Vec::new();
                for &(act_idx, v) in &sub_adj[&u] {
                    if !eval_edge(sp, states, sem, en_expr, u, act_idx, v, &mut bufs)? {
                        edges.push((act_idx, v));
                    }
                }
                pruned.insert(u, edges);
            }
            for sub in tarjan_sccs(comp, &pruned, deadline)? {
                if check_fair_scc(&sub, &pruned, sp, states, sem, deadline)? {
                    return Ok(true);
                }
            }
            return Ok(false);
        }
    }

    Ok(true)
}

fn has_fair_scc<S: Space>(
    subset: &HashSet<usize>,
    starts: &HashSet<usize>,
    adj: &[Vec<(usize, usize)>],
    sp: &S,
    states: &[S::Key],
    sem: &BSemantics,
    deadline: Option<Instant>,
) -> Result<bool, ExploreError> {
    let mut seeds: Vec<usize> = starts.iter().copied().filter(|u| subset.contains(u)).collect();
    seeds.sort_unstable();
    if seeds.is_empty() {
        return Ok(false);
    }
    let mut reach: HashSet<usize> = seeds.iter().copied().collect();
    let mut rq: VecDeque<usize> = seeds.into_iter().collect();
    while let Some(u) = rq.pop_front() {
        for &(_, v) in &adj[u] {
            if subset.contains(&v) && reach.insert(v) {
                rq.push_back(v);
            }
        }
    }
    let mut rlist: Vec<usize> = reach.iter().copied().collect();
    rlist.sort_unstable();
    let mut s_adj: HashMap<usize, Vec<(usize, usize)>> = HashMap::with_capacity(rlist.len());
    for &u in &rlist {
        let filtered: Vec<(usize, usize)> = adj[u]
            .iter()
            .copied()
            .filter(|&(_, v)| reach.contains(&v))
            .collect();
        s_adj.insert(u, filtered);
    }
    for scc in tarjan_sccs(&rlist, &s_adj, deadline)? {
        if check_fair_scc(&scc, &s_adj, sp, states, sem, deadline)? {
            return Ok(true);
        }
    }
    Ok(false)
}

fn explore_ltl<S: Space>(
    sp: &mut S,
    sem: &BSemantics,
    max_states: usize,
    deadline: Option<Instant>,
) -> Result<ExploreOutput, ExploreError> {
    check_deadline(deadline)?;
    let init_states = sp.init_states(sem, max_states, deadline)?;
    if init_states.is_empty() {
        return Ok(ExploreOutput {
            status: "VACUOUS",
            depth: None,
            states: 0,
        });
    }

    let trans = &sem.transitions;
    let eval_err = |e: String| ExploreError::Tool(e);
    let mut buf: Vec<usize> = Vec::with_capacity(sem.vars.len());

    let mut states: Vec<S::Key> = Vec::new();
    let mut idx_by_key: HashMap<S::Key, usize, S::Hasher> = HashMap::default();
    let mut init_nodes: HashSet<usize> = HashSet::new();
    let mut queue: VecDeque<usize> = VecDeque::new();

    for st in init_states {
        let idx = match idx_by_key.get(&st) {
            Some(&i) => i,
            None => {
                if states.len() >= max_states {
                    return Err(ExploreError::Budget(format!("more than {max_states} states")));
                }
                let i = states.len();
                idx_by_key.insert(st.clone(), i);
                states.push(st);
                queue.push_back(i);
                i
            }
        };
        init_nodes.insert(idx);
    }

    let mut succ: Vec<S::Key> = Vec::new();
    let mut adj: Vec<Vec<(usize, usize)>> = Vec::new();
    while let Some(u) = queue.pop_front() {
        check_deadline(deadline)?;
        if adj.len() <= u {
            adj.resize_with(states.len(), Vec::new);
        }
        let mut out_edges: Vec<(usize, usize)> = Vec::new();
        let mut seen_edges: HashSet<(usize, usize)> = HashSet::new();
        let su = states[u].clone();
        for ti in 0..trans.len() {
            sp.successors(sem, ti, &su, max_states, deadline, &mut succ)?;
            for st2 in succ.drain(..) {
                let v = match idx_by_key.get(&st2) {
                    Some(&i) => i,
                    None => {
                        if !eval_b(&sem.assume, sp.vals(&st2, &mut buf), None, None, trans)
                            .map_err(eval_err)?
                        {
                            continue;
                        }
                        if states.len() >= max_states {
                            return Err(ExploreError::Budget(format!("more than {max_states} states")));
                        }
                        let i = states.len();
                        idx_by_key.insert(st2.clone(), i);
                        states.push(st2);
                        queue.push_back(i);
                        i
                    }
                };
                if seen_edges.insert((ti, v)) {
                    out_edges.push((ti, v));
                }
            }
        }
        adj[u] = out_edges;
    }
    drop(idx_by_key);
    if adj.len() < states.len() {
        adj.resize_with(states.len(), Vec::new);
    }

    let all_nodes: HashSet<usize> = (0..states.len()).collect();
    if !has_fair_scc(&all_nodes, &init_nodes, &adj, sp, &states, sem, deadline)? {
        return Ok(ExploreOutput {
            status: "VACUOUS",
            depth: None,
            states: states.len(),
        });
    }

    for goal in &sem.eventuallies {
        let mut sub = HashSet::new();
        for u in 0..states.len() {
            if !eval_b(goal, sp.vals(&states[u], &mut buf), None, None, trans).map_err(eval_err)? {
                sub.insert(u);
            }
        }
        let starts: HashSet<usize> = init_nodes.intersection(&sub).copied().collect();
        if has_fair_scc(&sub, &starts, &adj, sp, &states, sem, deadline)? {
            return Ok(ExploreOutput {
                status: "VIOLATION",
                depth: None,
                states: states.len(),
            });
        }
    }

    for (trig, goal) in &sem.always_eventuallies {
        let mut sub = HashSet::new();
        let mut starts = HashSet::new();
        for u in 0..states.len() {
            let vals = sp.vals(&states[u], &mut buf);
            if !eval_b(goal, vals, None, None, trans).map_err(eval_err)? {
                sub.insert(u);
                if eval_b(trig, vals, None, None, trans).map_err(eval_err)? {
                    starts.insert(u);
                }
            }
        }
        if has_fair_scc(&sub, &starts, &adj, sp, &states, sem, deadline)? {
            return Ok(ExploreOutput {
                status: "VIOLATION",
                depth: None,
                states: states.len(),
            });
        }
    }

    Ok(ExploreOutput {
        status: "VERIFIED",
        depth: None,
        states: states.len(),
    })
}

fn run_in<S: Space>(
    sp: &mut S,
    sem: &BSemantics,
    explore_mode: &str,
    max_states: usize,
    deadline: Option<Instant>,
) -> Result<ExploreOutput, ExploreError> {
    match explore_mode {
        "explore" => safety_bfs(sp, sem, max_states, Some(sem.horizon), deadline),
        "explore_induction" => safety_bfs(sp, sem, max_states, None, deadline),
        "explore_ltl" => explore_ltl(sp, sem, max_states, deadline),
        other => Err(ExploreError::Tool(format!("unknown explore mode {other:?}"))),
    }
}

/// Run an explicit search. States are bit-packed into one `u64` when `Layout::new` accepts the
/// variables, else kept as `Vec<usize>`; the result is the same either way.
pub fn run_explore(
    sem: &BSemantics,
    explore_mode: &str,
    max_states: usize,
    timeout_ms: Option<u64>,
) -> Result<ExploreOutput, ExploreError> {
    let deadline = timeout_ms.map(|ms| Instant::now() + Duration::from_millis(ms));
    if !matches!(explore_mode, "explore" | "explore_induction" | "explore_ltl") {
        return Err(ExploreError::Tool(format!("unknown explore mode {explore_mode:?}")));
    }
    check_deadline(deadline)?;
    match Layout::new(sem) {
        Some(lay) => run_in(&mut PackedSpace::new(sem, lay, deadline)?, sem, explore_mode, max_states, deadline),
        None => run_in(&mut VecSpace, sem, explore_mode, max_states, deadline),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    #[test]
    fn explore_bmc_and_vacuous_and_budget() {
        let j = parse_json(
            r#"{
                "mode":"bmc","horizon":3,
                "vars":[{"name":"x","kind":"int","values":[0,1,2,3]}],
                "init":["cur","x",0],
                "assume":["const",true],
                "bad":["cur","x",2],
                "transitions":[
                    {"name":"inc","label":"inc","rel":["or",[
                        ["and",[["cur","x",0],["next","x",1]]],
                        ["and",[["cur","x",1],["next","x",2]]]
                    ]]}
                ],
                "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]
            }"#,
        )
        .unwrap();
        let sem = BSemantics::from_json(&j).unwrap();
        let out = run_explore(&sem, "explore", 1000, None).unwrap();
        assert_eq!(out.status, "VIOLATION");
        assert_eq!(out.depth, Some(2));

        let err = run_explore(&sem, "explore", 2, None).unwrap_err();
        assert!(err.message().contains("more than 2"));
    }

    #[test]
    fn explore_ltl_fair_scc() {
        let j = parse_json(
            r#"{
                "mode":"ltl_complete","horizon":4,
                "vars":[{"name":"s","kind":"enum","values":["wait","done"]}],
                "init":["cur","s","wait"],
                "assume":["const",true],
                "bad":["const",false],
                "transitions":[
                    {"name":"loop_w","label":"loop_w","rel":["and",[["cur","s","wait"],["next","s","wait"]]]},
                    {"name":"finish","label":"finish","rel":["and",[["cur","s","wait"],["next","s","done"]]]},
                    {"name":"stay_d","label":"stay_d","rel":["and",[["cur","s","done"],["next","s","done"]]]}
                ],
                "eventuallies":[["cur","s","done"]],
                "always_eventuallies":[],
                "justices":[["or",[["cur","s","done"],["action","finish"]]]],
                "compassions":[]
            }"#,
        )
        .unwrap();
        let sem = BSemantics::from_json(&j).unwrap();
        let out = run_explore(&sem, "explore_ltl", 1000, None).unwrap();
        // wait->wait loops infinitely without taking `finish`, so `finish` justice fails there.
        // Every fair SCC must reach `done`!
        assert_eq!(out.status, "VERIFIED");
    }

    // ---- packed state representation (Issue #52) ----------------------------------------

    fn sem_of(json: &str) -> BSemantics {
        BSemantics::from_json(&parse_json(json).unwrap()).unwrap()
    }

    /// `n` bools initially false; `set_last` sets the last bool and preserves the rest.
    fn n_bools(n: usize) -> BSemantics {
        let vars: Vec<String> = (0..n).map(|i| format!(r#"{{"name":"b{i}","kind":"bool"}}"#)).collect();
        let init: Vec<String> = (0..n).map(|i| format!(r#"["cur","b{i}",false]"#)).collect();
        let last = n - 1;
        sem_of(&format!(
            r#"{{"mode":"bmc","horizon":2,"vars":[{}],"init":["and",[{}]],"assume":["const",true],
                "bad":["cur","b{last}",true],
                "transitions":[{{"name":"set_last","rel":["and",[["cur","b{last}",false],["next","b{last}",true],
                    {}]]}}],
                "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]}}"#,
            vars.join(","),
            init.join(","),
            (0..last)
                .map(|i| format!(r#"["or",[["and",[["cur","b{i}",true],["next","b{i}",true]]],["and",[["cur","b{i}",false],["next","b{i}",false]]]]]"#))
                .collect::<Vec<_>>()
                .join(",")
        ))
    }

    #[test]
    fn layout_boundary_falls_back_instead_of_truncating() {
        // 64 bools fill the u64 exactly; the 64th variable lives in the top bit.
        let s64 = n_bools(64);
        let lay = Layout::new(&s64).expect("64 one-bit fields fit");
        let mut vals = vec![0usize; 64];
        vals[63] = 1;
        vals[0] = 1;
        let key = lay.pack(&vals);
        assert_eq!(key, (1u64 << 63) | 1);
        let mut back = Vec::new();
        lay.unpack(key, &mut back);
        assert_eq!(back, vals);
        // 65 bools need 65 bits: no packed layout (the Vec<usize> space runs instead).
        let s65 = n_bools(65);
        assert!(Layout::new(&s65).is_none());
        // ... and the search still sees the 65th variable: set_last reaches bad at depth 1.
        for (sem, n) in [(&s64, 64usize), (&s65, 65usize)] {
            let out = run_explore(sem, "explore", 1000, None).unwrap();
            assert_eq!((out.status, out.depth, out.states), ("VIOLATION", Some(1), 2), "{n} bools");
            let vec_out = run_in(&mut VecSpace, sem, "explore", 1000, None).unwrap();
            assert_eq!((vec_out.status, vec_out.depth, vec_out.states), ("VIOLATION", Some(1), 2));
        }
        // A domain with more than 64 values cannot use u64 value masks.
        let vals65: Vec<String> = (0..65).map(|i| i.to_string()).collect();
        let big = sem_of(&format!(
            r#"{{"mode":"bmc","horizon":1,"vars":[{{"name":"x","kind":"int","values":[{}]}}],
                "init":["cur","x",0],"assume":["const",true],"bad":["cur","x",64],
                "transitions":[{{"name":"jump","rel":["next","x",64]}}],
                "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]}}"#,
            vals65.join(",")
        ));
        assert!(Layout::new(&big).is_none());
        let out = run_explore(&big, "explore", 1000, None).unwrap();
        assert_eq!((out.status, out.depth), ("VIOLATION", Some(1)));
        // Widths: ceil(log2(n)) bits, 0 for a single value.
        assert_eq!(
            [1, 2, 3, 4, 5, 11, 64].map(index_bits),
            [0, 1, 2, 2, 3, 4, 6]
        );
    }

    #[test]
    fn fixed_step_matches_frames_guards_and_assignment_limits() {
        let sem = n_bools(64);
        let mut sp = PackedSpace::new(&sem, Layout::new(&sem).unwrap(), None).unwrap();
        assert!(sp.trans[0].fixed.is_some());
        let mut out = vec![];
        let low = 0x532;
        let high = low | (1 << 63);
        // Boolean domain order is true, false.
        sp.successors(&sem, 0, &high, 1, None, &mut out).unwrap();
        assert_eq!(out, [low]);
        sp.successors(&sem, 0, &low, 1, None, &mut out).unwrap();
        assert!(out.is_empty());
        assert!(matches!(sp.successors(&sem, 0, &high, 0, None, &mut out), Err(ExploreError::Budget(_))));
        let lay = Layout::new(&n_bools(2)).unwrap();
        for rel in [
            // Missing next value, conflicting assignments, and conflicting guards.
            vec![BExpr::Cur(1, 0), BExpr::Next(0, 0)],
            vec![BExpr::Next(0, 0), BExpr::Next(0, 1), BExpr::Next(1, 0)],
            vec![BExpr::Cur(0, 0), BExpr::Cur(0, 1), BExpr::Next(0, 0), BExpr::Next(1, 0)],
        ] {
            assert!(compile_trans(&lay, &BExpr::And(rel), None).unwrap().fixed.is_none());
        }
    }

    #[test]
    fn bitmap_budget_and_key_boundaries() {
        let sem = n_bools(27);
        let sp = PackedSpace::new(&sem, Layout::new(&sem).unwrap(), None).unwrap();
        let bytes = 1 << 24;
        assert!(matches!(sp.seen(1, bytes - 1), Seen::Sparse(_)));
        let mut seen = sp.seen(1, bytes);
        assert!(matches!(seen, Seen::Bitmap { .. }));
        for key in [0, 1, 7, 8, 63, 64, (1 << 27) - 1] {
            assert!(!seen.contains(&key));
            assert!(seen.insert(key));
            assert!(seen.contains(&key));
            assert!(!seen.insert(key));
        }
        assert_eq!(seen.len(), 7);
        let sem = n_bools(28);
        let sp = PackedSpace::new(&sem, Layout::new(&sem).unwrap(), None).unwrap();
        assert!(matches!(sp.seen(1, usize::MAX), Seen::Sparse(_)));
    }

    #[test]
    fn transition_tables_observe_search_deadline() {
        let sem = n_bools(3);
        let expired = Instant::now() - Duration::from_secs(1);
        let result = PackedSpace::new(&sem, Layout::new(&sem).unwrap(), Some(expired));
        assert!(matches!(result, Err(ExploreError::Budget(_))));
    }

    struct Rng(u64);
    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }
        fn below(&mut self, n: usize) -> usize {
            (self.next() % n as u64) as usize
        }
    }

    struct Gen {
        r: Rng,
        sizes: Vec<usize>,
        ntrans: usize,
    }

    impl Gen {
        fn val(&self, vi: usize, k: usize) -> String {
            if self.sizes[vi] == 0 {
                (k == 0).to_string() // bool: index 0 is `true`
            } else {
                format!("\"a{k}\"")
            }
        }
        fn size(&self, vi: usize) -> usize {
            if self.sizes[vi] == 0 {
                2
            } else {
                self.sizes[vi]
            }
        }
        fn atom(&mut self, layer: &str) -> String {
            let vi = self.r.below(self.sizes.len());
            let k = self.r.below(self.size(vi));
            format!(r#"["{layer}","v{vi}",{}]"#, self.val(vi, k))
        }
        /// Random expression over the given atom kinds.
        fn expr(&mut self, depth: usize, layers: &[&str], action: bool) -> String {
            let pick = self.r.below(if depth == 0 { 3 } else { 7 });
            match pick {
                0 => {
                    if action && self.r.below(4) == 0 {
                        format!(r#"["action","t{}"]"#, self.r.below(self.ntrans))
                    } else {
                        format!(r#"["const",{}]"#, self.r.below(5) != 0)
                    }
                }
                1 | 2 => {
                    let l = layers[self.r.below(layers.len())];
                    self.atom(l)
                }
                3 => format!(r#"["not",{}]"#, self.expr(depth - 1, layers, action)),
                _ => {
                    let op = if pick % 2 == 0 { "and" } else { "or" };
                    let n = self.r.below(4);
                    let items: Vec<String> = (0..n).map(|_| self.expr(depth - 1, layers, action)).collect();
                    format!(r#"["{op}",[{}]]"#, items.join(","))
                }
            }
        }
        fn frame(&self, vi: usize) -> String {
            let alts: Vec<String> = (0..self.size(vi))
                .map(|k| format!(r#"["and",[["cur","v{vi}",{v}],["next","v{vi}",{v}]]]"#, v = self.val(vi, k)))
                .collect();
            format!(r#"["or",[{}]]"#, alts.join(","))
        }
        fn rel(&mut self) -> String {
            let mut leaves = Vec::new();
            if self.r.below(2) == 0 {
                leaves.push(self.expr(2, &["cur"], false));
            }
            for vi in 0..self.sizes.len() {
                match self.r.below(9) {
                    0..=3 => leaves.push(self.frame(vi)),
                    4 => leaves.push(self.atom("next")),
                    5 => leaves.push(format!(r#"["not",{}]"#, self.atom("next"))),
                    6 => {
                        // a cur-dependent update: or_k (cur = k & next = f(k))
                        let n = self.size(vi);
                        let alts: Vec<String> = (0..n)
                            .map(|k| {
                                let to = self.r.below(n);
                                format!(
                                    r#"["and",[["cur","v{vi}",{}],["next","v{vi}",{}]]]"#,
                                    self.val(vi, k),
                                    self.val(vi, to)
                                )
                            })
                            .collect();
                        leaves.push(format!(r#"["or",[{}]]"#, alts.join(",")));
                    }
                    7 => {
                        let act = self.r.below(3) == 0;
                        leaves.push(self.expr(3, &["cur", "next"], act));
                    }
                    _ => {} // unconstrained
                }
            }
            if self.r.below(4) == 0 {
                leaves.push(r#"["and",[]]"#.to_string());
            }
            if self.r.below(3) == 0 && leaves.len() >= 2 {
                // nest part of the conjunction
                let tail = leaves.split_off(leaves.len() / 2);
                leaves.push(format!(r#"["and",[{}]]"#, tail.join(",")));
            }
            match leaves.len() {
                0 => r#"["const",true]"#.to_string(),
                1 if self.r.below(2) == 0 => leaves.pop().unwrap(),
                _ => format!(r#"["and",[{}]]"#, leaves.join(",")),
            }
        }
    }

    fn outcome(r: Result<ExploreOutput, ExploreError>) -> String {
        match r {
            Ok(o) => format!("ok {} {:?} {}", o.status, o.depth, o.states),
            Err(e) => format!("err {} {}", e.kind(), e.message()),
        }
    }

    #[test]
    fn packed_space_matches_vec_space_on_random_semantics() {
        let mut g = Gen { r: Rng(0x9E37_79B9_7F4A_7C15), sizes: Vec::new(), ntrans: 0 };
        let mut packed_fast = 0usize;
        let mut viol = 0usize;
        for case in 0..4000 {
            let nvars = 1 + g.r.below(4);
            // 0 = bool, else an enum with that many values (1..=4)
            g.sizes = (0..nvars).map(|_| g.r.below(5)).collect();
            g.ntrans = 1 + g.r.below(4);
            let vars: Vec<String> = (0..nvars)
                .map(|vi| {
                    if g.sizes[vi] == 0 {
                        format!(r#"{{"name":"v{vi}","kind":"bool"}}"#)
                    } else {
                        let vs: Vec<String> = (0..g.sizes[vi]).map(|k| format!("\"a{k}\"")).collect();
                        format!(r#"{{"name":"v{vi}","kind":"enum","values":[{}]}}"#, vs.join(","))
                    }
                })
                .collect();
            let trans: Vec<String> = (0..g.ntrans)
                .map(|ti| format!(r#"{{"name":"t{ti}","rel":{}}}"#, g.rel()))
                .collect();
            let init = if g.r.below(3) == 0 {
                g.expr(2, &["cur"], false)
            } else {
                let mut atoms: Vec<String> = Vec::new();
                for _ in 0..nvars {
                    if g.r.below(3) != 0 {
                        atoms.push(g.atom("cur"));
                    }
                }
                format!(r#"["and",[{}]]"#, atoms.join(","))
            };
            let assume = if g.r.below(3) == 0 { g.expr(2, &["cur"], false) } else { r#"["const",true]"#.to_string() };
            let bad = g.expr(2, &["cur"], false);
            let ev: Vec<String> = (0..g.r.below(2)).map(|_| g.expr(2, &["cur"], false)).collect();
            let ae: Vec<String> = (0..g.r.below(2))
                .map(|_| format!("[{},{}]", g.expr(1, &["cur"], false), g.expr(1, &["cur"], false)))
                .collect();
            let just: Vec<String> = (0..g.r.below(3)).map(|_| g.expr(2, &["cur", "next"], true)).collect();
            let comp: Vec<String> = (0..g.r.below(2))
                .map(|_| format!("[{},{}]", g.expr(1, &["cur", "next"], true), g.expr(1, &["cur", "next"], true)))
                .collect();
            let json = format!(
                r#"{{"mode":"bmc","horizon":{},"vars":[{}],"init":{init},"assume":{assume},"bad":{bad},
                    "transitions":[{}],"eventuallies":[{}],"always_eventuallies":[{}],
                    "justices":[{}],"compassions":[{}]}}"#,
                g.r.below(5),
                vars.join(","),
                trans.join(","),
                ev.join(","),
                ae.join(","),
                just.join(","),
                comp.join(",")
            );
            let sem = sem_of(&json);
            let lay = Layout::new(&sem).expect("small domains pack");
            let mut ps = PackedSpace::new(&sem, lay, None).unwrap();
            // Compare the actual enumeration order, even when no violation exposes it.
            let cur: Vec<_> = ps.lay.size.iter().map(|size| case % size).collect();
            let packed = ps.lay.pack(&cur);
            let mut expected = Vec::new();
            let mut actual = Vec::new();
            for ti in 0..g.ntrans {
                VecSpace.successors(&sem, ti, &cur, 1000, None, &mut expected).unwrap();
                ps.successors(&sem, ti, &packed, 1000, None, &mut actual).unwrap();
                let ordered: Vec<_> = expected.iter().map(|st| ps.lay.pack(st)).collect();
                assert_eq!(actual, ordered, "case {case} transition {ti}\n{json}");
            }
            packed_fast += ps.trans.iter().filter(|t| !t.slow && t.keep != 0).count();
            let max_states = [1, 2, 3, 5, 8, 1000][g.r.below(6)];
            for mode in ["explore", "explore_induction", "explore_ltl"] {
                let want = outcome(run_in(&mut VecSpace, &sem, mode, max_states, None));
                let got = outcome(run_in(&mut ps, &sem, mode, max_states, None));
                assert_eq!(got, want, "case {case} mode {mode} max_states {max_states}\n{json}");
                if want.starts_with("ok VIOLATION") {
                    viol += 1;
                }
            }
        }
        // The generator must exercise the compiled frame path and find violations.
        assert!(packed_fast > 1000, "frame path exercised {packed_fast} times");
        assert!(viol > 500, "violations {viol}");
    }
}

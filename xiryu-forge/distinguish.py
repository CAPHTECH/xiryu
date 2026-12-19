"""Observational distinguishing input-sequence generation and `#29` stdio replay (`xiryu distinguish`, Issue #163).

Given two finite, deterministic state-transition models sharing common inputs — either two spec files
(`--compare OLD NEW`, `.xry` or declarative `.dsl` with `--domain`) or a spec and one of its existing
`#4` `meta` mutations (`--mutant ID`, generated directly via `xiryu-forge meta-generate`, never by
parsing display labels) — and an `obs.toml` observation contract:

1. Projects each model's abstract state onto the mapped (non-hidden) variables of `obs.toml` without
   assuming any inverse mapping (`raw JSON -> abstract state` only).
2. Searches the product automaton `(s_left, s_right)` breadth-first over drivable actions to find a
   shortest input sequence where the first observational difference (`(outcome, obs(state))`) appears.
3. Distinguishes property-strengthening and fairness-only `meta` mutations (which leave the finite
   transition relation unchanged) from transition-changing mutations.
4. When no observational difference exists within the horizon or state budget, reports the exact
   horizon, explored state count, and evidence (never inferring full indistinguishability or
   implementation equivalence), and re-checks hidden variables and undriven `env` actions to suggest
   observation or environment-action candidates that would distinguish the models.
5. Optionally replays the distinguishing sequence against a real implementation via the `#29`
   `xiryu-stdio/v1` protocol (`conformance._Child`), separating measured implementation observations
   from model verdicts, and explicitly preserving the semantic difference between:
     * exact deterministic observation / serial `trace refine` (`REJECTION_GUARD_TRUE` when a
       step is rejected while the spec guard holds), and
     * `#29` `conformance` (per-step `rejected` with unchanged abstract state allowed + run-level
       existential enabledness `NEVER_APPLIED`).
"""
from __future__ import annotations

import itertools
import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import agent_output
import annotation_reader
import bmc_compiler as bc
import conformance as cf
import domain_engine
import declarative_schema as ds
import domain_tv
import runner
import rust_bridge
import trace_check
import trace_refine as tr

SCHEMA_VERSION = "xiryu-distinguish/v1"
DEFAULT_DEPTH = 8
DEFAULT_MAX_STATES = 50_000
DEFAULT_TIMEOUT = cf.DEFAULT_TIMEOUT
MAX_DEPTH = 1_000
MAX_STATES_LIMIT = 1_000_000
MAX_INIT_ENUM = 65_536

REASON_PROPERTY_ONLY_MUTATION = "PROPERTY_ONLY_MUTATION"
REASON_FAIRNESS_ONLY_MUTATION = "FAIRNESS_ONLY_MUTATION"
REASON_HIDDEN_ONLY_DIFFERENCE = "HIDDEN_ONLY_DIFFERENCE"
REASON_UNDRIVEN_ENV_ONLY = "UNDRIVEN_ENV_ONLY"
REASON_DEPTH_LIMIT = "DEPTH_LIMIT"
REASON_STATE_BUDGET = "STATE_BUDGET"
REASON_CLOSURE_NO_DIFFERENCE = "CLOSURE_NO_DIFFERENCE"
REASON_RESPONSE_MISMATCH = "RESPONSE_MISMATCH"
REASON_OBSERVATION_MISMATCH = "OBSERVATION_MISMATCH"
REASON_NO_CMD = "NO_CMD"


# ------------------------------------------------------------------ deterministic model adapter
class _EnumerationLimit(runner.XiryuError):
    """The initial or successor candidate space exceeds the adapter budget."""


class _UnsupportedModel(runner.XiryuError):
    """Outside the deterministic, shared-input fragment."""


def _collect_and_conjuncts(node: Any) -> list[Any]:
    if isinstance(node, bc.AndNode):
        out: list[Any] = []
        for item in node.items:
            out.extend(_collect_and_conjuncts(item))
        return out
    return [node]


def _narrow_domains(
    doms: dict[str, list[Any]],
    exprs: tuple[Any, ...] | list[Any],
    *,
    is_next: bool,
) -> None:
    """Soundly narrow variable domains using top-level positive/negative unit literals in conjunctions."""
    for expr in exprs:
        for conj in _collect_and_conjuncts(expr):
            if isinstance(conj, bc.LitNode) and conj.is_next == is_next:
                vname, val = conj.atom
                if vname not in doms:
                    continue
                if val is None:
                    want = bool(conj.positive)
                    doms[vname] = [x for x in doms[vname] if x is want]
                else:
                    if conj.positive:
                        doms[vname] = [x for x in doms[vname] if x == val]
                    else:
                        doms[vname] = [x for x in doms[vname] if x != val]


class _DetModel:
    """Finite deterministic state-transition model wrapped around `conformance._Model`."""

    def __init__(
        self,
        label: str,
        spec: bc.Spec,
        obs: tr.ObsConfig,
        roles: dict[str, str],
        *,
        naming: tr._Naming | None = None,
        tv_info: dict[str, Any] | None = None,
    ) -> None:
        self.label = label
        self.spec = spec
        self.obs = obs
        self.naming = naming
        self.tv_info = tv_info
        self.model = cf._Model(spec, obs, roles, naming=naming)
        self.disp: tr._Naming | tr._PublicNames | None = (
            naming if naming is not None else (tr._PublicNames(spec) if spec.public_names else None)
        )
        self.names = self.model.names
        self.pub_to_internal_action: dict[str, str] = {}
        for a in spec.actions:
            pub = self.model.pub(a.name)
            if pub in self.pub_to_internal_action and self.pub_to_internal_action[pub] != a.name:
                raise runner.XiryuError(f"{label}: ambiguous action name {pub!r}")
            self.pub_to_internal_action[pub] = a.name
        self.public_actions: tuple[str, ...] = tuple(sorted(self.pub_to_internal_action))
        self.roles_by_pub: dict[str, str] = {
            pub: roles[act] for pub, act in self.pub_to_internal_action.items()
        }
        self.action_name_mapping: dict[str, str] = {
            pub: act for pub, act in sorted(self.pub_to_internal_action.items())
        }
        self.obs_internal_vars: frozenset[str] = frozenset(obs.maps.keys())
        self.all_internal_vars: frozenset[str] = frozenset(self.names)
        self.initial_state: dict[str, Any] = self._find_unique_initial()
        self._step_cache: dict[tuple[tuple, str], tuple[str, dict[str, Any], bool]] = {}

    def state_key(self, s: dict[str, Any]) -> tuple:
        return tuple(s[n] for n in self.names)

    def var_display(self, internal_name: str) -> str:
        if self.disp is not None:
            return self.disp.var_display.get(internal_name, internal_name)
        return internal_name

    def display_image(self, image: dict[str, Any]) -> dict[str, Any]:
        """Convert an internal-keyed partial/full state dict to public/domain display form."""
        if self.disp is not None:
            out = self.disp.state(image)
            assert out is not None
            return out
        return dict(image)

    def project_obs(
        self,
        s: dict[str, Any],
        *,
        observed_internal: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Observable projection of abstract state `s` onto `observed_internal` (default: `obs.toml` `[map]`)."""
        keep = self.obs_internal_vars if observed_internal is None else observed_internal
        partial = {n: s[n] for n in self.names if n in keep}
        return self.display_image(partial)

    def _find_unique_initial(self) -> dict[str, Any]:
        doms = {n: list(self.model._domain(n)) for n in self.names}
        _narrow_domains(doms, self.spec.inits, is_next=False)
        _narrow_domains(doms, self.model.user_rules, is_next=False)
        total = 1
        for n in self.names:
            total *= len(doms[n])
            if total > MAX_INIT_ENUM:
                raise _EnumerationLimit(
                    f"{self.label}: initial-state search space exceeds {MAX_INIT_ENUM} candidates "
                    "(distinguish requires finite deterministic models with enumerable initial states)"
                )
        found: list[dict[str, Any]] = []
        for combo in itertools.product(*(doms[n] for n in self.names)):
            s = dict(zip(self.names, combo))
            if all(domain_tv._eval_a(e, s, None) for e in self.spec.inits) and self.model.rules_hold(s):
                found.append(s)
                if len(found) > 1:
                    raise _UnsupportedModel(
                        f"{self.label}: unsupported nondeterministic initial state "
                        "(more than one legal initial state; distinguish currently supports deterministic models "
                        "with a unique legal initial state)"
                    )
        if not found:
            raise _UnsupportedModel(f"{self.label}: empty legal initial set (init + assume unsatisfiable)")
        return found[0]

    def det_step(self, s: dict[str, Any], pub_act: str) -> tuple[str, dict[str, Any], bool]:
        """Deterministic transition step `(outcome, next_state, guard_held)` under `applied` / `rejected`."""
        skey = (self.state_key(s), pub_act)
        cached = self._step_cache.get(skey)
        if cached is not None:
            return cached
        act = self.pub_to_internal_action[pub_act]
        if not self.model.guard(act, s):
            res = ("rejected", s, False)
            self._step_cache[skey] = res
            return res
        a_obj = self.model.actions[act]
        written = self.model.writes[act]
        doms = {n: list(self.model._domain(n)) for n in written}
        _narrow_domains(doms, [a_obj.effect], is_next=True)
        _narrow_domains(doms, self.spec.transitions, is_next=True)
        total = 1
        for n in written:
            total *= len(doms[n])
            if total > cf.MAX_SUCCESSOR_ENUM:
                raise _EnumerationLimit(
                    f"{self.label}: action `{pub_act}` successor space ({total}) exceeds {cf.MAX_SUCCESSOR_ENUM} (no verdict)"
                )
        succs: list[dict[str, Any]] = []
        for combo in itertools.product(*(doms[n] for n in written)):
            c = dict(s)
            c.update(zip(written, combo))
            if self.model.step_ok(act, s, c) and self.model.rules_hold(c):
                succs.append(c)
                if len(succs) > 1:
                    raise _UnsupportedModel(
                        f"{self.label}: unsupported nondeterministic action `{pub_act}` "
                        "(multiple legal successors from one state)"
                    )
        if not succs:
            # Guard held, but effect / trans / assume left no legal successor: treated as rejected (state unchanged).
            res = ("rejected", s, True)
        else:
            res = ("applied", succs[0], True)
        self._step_cache[skey] = res
        return res


# ------------------------------------------------------------------ model loading & meta reuse
def list_meta_mutants(
    spec_text: str,
    *,
    domain: str | None = None,
    base_dir: Path | None = None,
    source_name: str | None = None,
) -> dict[str, Any]:
    """Reuse existing `#4` `meta` mutation generation directly via `xiryu-forge meta-generate`."""
    schema_source: str | Path | None = None
    if domain is not None:
        import declarative_domain as dd

        schema = dd.resolve_declarative_schema(domain, "distinguish --domain")
        schema_source = schema.path
    return rust_bridge.meta_generate_rust(
        spec_text,
        schema_source=schema_source,
        base_dir=base_dir,
        source_name=source_name,
        forge_bin_path=rust_bridge.active_forge_bin(),
    )


def _load_one_model(
    label: str,
    spec_text: str,
    obs_text: str,
    *,
    domain: str | ds.DeclarativeSchema | None,
    base_dir: Path | None,
    source_name: str | None,
    obs_name: str,
) -> _DetModel:
    naming: tr._Naming | None = None
    tv_info: dict[str, Any] | None = None
    if domain is not None:
        spec, _decl_spec, naming, roles, tv = cf.load_declarative_conformance_spec(
            spec_text, domain, base_dir=base_dir, source_name=source_name, command_label="distinguish --domain"
        )
        tv_info = {
            "status": tv.status,
            "obligations": len(tv.obligations),
            "transitions_included": True,
        }
    else:
        spec = cf._parse_spec(spec_text, base_dir, source_name)
        roles = cf._read_roles(spec, spec_text, base_dir, source_name)
    if not spec.actions:
        raise _UnsupportedModel(f"{label}: distinguish requires a spec with named `action` declarations")
    tr._assert_no_action_refs(spec)
    obs = tr.load_obs(obs_text, spec, obs_name, naming=naming)
    return _DetModel(label, spec, obs, roles, naming=naming, tv_info=tv_info)


def _check_shared_interface(left: _DetModel, right: _DetModel) -> None:
    if left.public_actions != right.public_actions:
        only_l = sorted(set(left.public_actions) - set(right.public_actions))
        only_r = sorted(set(right.public_actions) - set(left.public_actions))
        raise _UnsupportedModel(
            "models do not share the same input action set "
            f"(left-only: {only_l or '-'}; right-only: {only_r or '-'})"
        )
    for act in left.public_actions:
        if left.roles_by_pub[act] != right.roles_by_pub[act]:
            raise _UnsupportedModel(
                f"action `{act}` has mismatched conformance roles "
                f"({left.label}={left.roles_by_pub[act]}, {right.label}={right.roles_by_pub[act]})"
            )
    left_obs_by_disp = {left.var_display(v): v for v in left.obs_internal_vars}
    right_obs_by_disp = {right.var_display(v): v for v in right.obs_internal_vars}
    if sorted(left_obs_by_disp) != sorted(right_obs_by_disp):
        raise _UnsupportedModel(
            f"obs.toml mapped variables differ between models ({sorted(left_obs_by_disp)} vs {sorted(right_obs_by_disp)})"
        )
    for disp_name, lv in sorted(left_obs_by_disp.items()):
        rv = right_obs_by_disp[disp_name]
        ld, rd = left.model.decls[lv], right.model.decls[rv]
        lvals = tuple(left.display_image({lv: val})[disp_name] for val in left.model._domain(lv))
        rvals = tuple(right.display_image({rv: val})[disp_name] for val in right.model._domain(rv))
        if ld.kind != rd.kind or lvals != rvals:
            raise _UnsupportedModel(
                f"observed variable `{disp_name}` has mismatched domain between models "
                f"({ld.kind} {lvals} vs {rd.kind} {rvals})"
            )


# ------------------------------------------------------------------ product BFS search
@dataclass
class _Node:
    sl: dict[str, Any]
    sr: dict[str, Any]
    parent: int | None
    action: str | None
    out_l: str | None
    out_r: str | None
    depth: int


@dataclass
class _SearchResult:
    found: bool
    stopped_by: str  # "found" | "closure" | "depth_limit" | "state_budget"
    explored_product_states: int
    max_depth_explored: int
    exhaustive_within_horizon: bool
    reached_closure: bool
    input_sequence: list[str]
    diverging_step: int | None
    divergence_kind: str | None
    expected_trace: list[dict[str, Any]] | None


def _reconstruct_trace(
    left: _DetModel,
    right: _DetModel,
    queue: list[_Node],
    parent_idx: int,
    last_action: str,
    last_out_l: str,
    last_sl: dict[str, Any],
    last_out_r: str,
    last_sr: dict[str, Any],
    obs_l_vars: frozenset[str],
    obs_r_vars: frozenset[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    chain: list[_Node] = []
    cur: int | None = parent_idx
    while cur is not None:
        chain.append(queue[cur])
        cur = queue[cur].parent
    chain.reverse()

    seq: list[str] = []
    trace: list[dict[str, Any]] = []
    for n in chain:
        ol = left.project_obs(n.sl, observed_internal=obs_l_vars)
        orr = right.project_obs(n.sr, observed_internal=obs_r_vars)
        if n.depth == 0:
            trace.append({
                "step": 0,
                "op": "reset",
                "left_observed": ol,
                "right_observed": orr,
                "differs": False,
            })
        else:
            assert n.action is not None
            seq.append(n.action)
            trace.append({
                "step": n.depth,
                "op": "step",
                "action": n.action,
                "left_outcome": n.out_l,
                "left_observed": ol,
                "right_outcome": n.out_r,
                "right_observed": orr,
                "differs": False,
            })
    seq.append(last_action)
    trace.append({
        "step": len(seq),
        "op": "step",
        "action": last_action,
        "left_outcome": last_out_l,
        "left_observed": left.project_obs(last_sl, observed_internal=obs_l_vars),
        "right_outcome": last_out_r,
        "right_observed": right.project_obs(last_sr, observed_internal=obs_r_vars),
        "differs": True,
    })
    return seq, trace


def _search_distinguishing(
    left: _DetModel,
    right: _DetModel,
    drivable_pub: list[str],
    *,
    depth: int,
    max_states: int,
    obs_l_vars: frozenset[str] | None = None,
    obs_r_vars: frozenset[str] | None = None,
) -> _SearchResult:
    ol_vars = left.obs_internal_vars if obs_l_vars is None else obs_l_vars
    or_vars = right.obs_internal_vars if obs_r_vars is None else obs_r_vars

    obs_l0 = left.project_obs(left.initial_state, observed_internal=ol_vars)
    obs_r0 = right.project_obs(right.initial_state, observed_internal=or_vars)
    if obs_l0 != obs_r0:
        return _SearchResult(
            found=True,
            stopped_by="found",
            explored_product_states=1,
            max_depth_explored=0,
            exhaustive_within_horizon=True,
            reached_closure=False,
            input_sequence=[],
            diverging_step=0,
            divergence_kind="initial_observation",
            expected_trace=[{
                "step": 0,
                "op": "reset",
                "left_observed": obs_l0,
                "right_observed": obs_r0,
                "differs": True,
            }],
        )

    queue: list[_Node] = [
        _Node(left.initial_state, right.initial_state, None, None, None, None, 0)
    ]
    visited: set[tuple[tuple, tuple]] = {
        (left.state_key(left.initial_state), right.state_key(right.initial_state))
    }
    hit_depth_limit = False
    hit_state_limit = False
    witness: _SearchResult | None = None
    max_depth_seen = 0

    idx = 0
    while idx < len(queue):
        node = queue[idx]
        idx += 1
        if node.depth > max_depth_seen:
            # Finish every action from the current BFS layer. Never expand a
            # partially admitted next layer: a shortest witness could be missed.
            if witness is not None or hit_state_limit:
                break
            max_depth_seen = node.depth
        if node.depth >= depth:
            if drivable_pub:
                hit_depth_limit = True
            break
        for act in drivable_pub:
            out_l, next_l, _ = left.det_step(node.sl, act)
            out_r, next_r, _ = right.det_step(node.sr, act)
            if witness is not None:
                # Keep the first shortest trace but still detect nondeterminism
                # in the rest of this layer, regardless of action sort order.
                continue
            obs_l = left.project_obs(next_l, observed_internal=ol_vars)
            obs_r = right.project_obs(next_r, observed_internal=or_vars)
            if (out_l, obs_l) != (out_r, obs_r):
                if out_l != out_r and obs_l != obs_r:
                    div_kind = "outcome_and_state"
                elif out_l != out_r:
                    div_kind = "outcome"
                else:
                    div_kind = "state_observation"
                seq, trace = _reconstruct_trace(
                    left, right, queue, idx - 1, act, out_l, next_l, out_r, next_r, ol_vars, or_vars
                )
                witness = _SearchResult(
                    found=True,
                    stopped_by="found",
                    explored_product_states=len(visited),
                    max_depth_explored=node.depth + 1,
                    exhaustive_within_horizon=True,
                    reached_closure=False,
                    input_sequence=seq,
                    diverging_step=node.depth + 1,
                    divergence_kind=div_kind,
                    expected_trace=trace,
                )
                continue
            if hit_state_limit:
                continue
            pair = (left.state_key(next_l), right.state_key(next_r))
            if pair not in visited:
                if len(visited) >= max_states:
                    hit_state_limit = True
                    continue
                visited.add(pair)
                queue.append(_Node(next_l, next_r, idx - 1, act, out_l, out_r, node.depth + 1))

    if witness is not None:
        return witness
    if hit_state_limit or hit_depth_limit:
        return _SearchResult(
            found=False,
            stopped_by="state_budget" if hit_state_limit else "depth_limit",
            explored_product_states=len(visited),
            max_depth_explored=max_depth_seen,
            exhaustive_within_horizon=not hit_state_limit,
            reached_closure=False,
            input_sequence=[],
            diverging_step=None,
            divergence_kind=None,
            expected_trace=None,
        )
    return _SearchResult(
        found=False,
        stopped_by="closure",
        explored_product_states=len(visited),
        max_depth_explored=max_depth_seen,
        exhaustive_within_horizon=True,
        reached_closure=True,
        input_sequence=[],
        diverging_step=None,
        divergence_kind=None,
        expected_trace=None,
    )


def _suggest_candidates(
    left: _DetModel,
    right: _DetModel,
    drivable_pub: list[str],
    undriven_env: list[str],
    *,
    depth: int,
    max_states: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Re-check with hidden variables exposed and/or undriven env actions enabled to suggest
    additional observation fields or environment actions that would distinguish the models."""
    suggested_obs: list[dict[str, Any]] = []
    suggested_env: list[dict[str, Any]] = []

    left_hidden_by_disp = {left.var_display(h): h for h in left.obs.hidden}
    right_hidden_by_disp = {right.var_display(h): h for h in right.obs.hidden}
    shared_hidden = sorted(set(left_hidden_by_disp) & set(right_hidden_by_disp))

    # 1. Hidden variables under current drivable actions
    if shared_hidden:
        all_check = _search_distinguishing(
            left,
            right,
            drivable_pub,
            depth=depth,
            max_states=max_states,
            obs_l_vars=left.all_internal_vars,
            obs_r_vars=right.all_internal_vars,
        )
        if all_check.found:
            for disp_name in shared_hidden:
                cand_l = left.obs_internal_vars | {left_hidden_by_disp[disp_name]}
                cand_r = right.obs_internal_vars | {right_hidden_by_disp[disp_name]}
                res = _search_distinguishing(
                    left,
                    right,
                    drivable_pub,
                    depth=depth,
                    max_states=max_states,
                    obs_l_vars=cand_l,
                    obs_r_vars=cand_r,
                )
                if res.found and res.expected_trace is not None:
                    last = res.expected_trace[-1]
                    suggested_obs.append({
                        "variable": disp_name,
                        "kind": "hidden_variable",
                        "distinguishing_depth": res.diverging_step,
                        "input_sequence": res.input_sequence,
                        "left_value": last["left_observed"].get(disp_name),
                        "right_value": last["right_observed"].get(disp_name),
                        "detail": (
                            f"exposing hidden variable `{disp_name}` in obs.toml [map] distinguishes "
                            f"the models at step {res.diverging_step} via {res.input_sequence}"
                        ),
                    })
            suggested_obs.sort(key=lambda c: (c["distinguishing_depth"], c["variable"]))

    # 2. Undriven env actions
    if undriven_env:
        all_actions = sorted(set(drivable_pub) | set(undriven_env))
        env_obs_check = _search_distinguishing(
            left,
            right,
            all_actions,
            depth=depth,
            max_states=max_states,
        )
        if env_obs_check.found:
            used_env = sorted({a for a in env_obs_check.input_sequence if a in undriven_env})
            if used_env:
                suggested_env.append({
                    "actions": used_env,
                    "requires_observations": [],
                    "distinguishing_depth": env_obs_check.diverging_step,
                    "input_sequence": env_obs_check.input_sequence,
                    "detail": (
                        f"driving undriven env action(s) {', '.join(used_env)} distinguishes "
                        f"the models at step {env_obs_check.diverging_step} via {env_obs_check.input_sequence}"
                    ),
                })
        elif shared_hidden:
            env_all_check = _search_distinguishing(
                left,
                right,
                all_actions,
                depth=depth,
                max_states=max_states,
                obs_l_vars=left.all_internal_vars,
                obs_r_vars=right.all_internal_vars,
            )
            if env_all_check.found and env_all_check.expected_trace is not None:
                used_env = sorted({a for a in env_all_check.input_sequence if a in undriven_env})
                last = env_all_check.expected_trace[-1]
                diff_hidden = [
                    h
                    for h in shared_hidden
                    if last["left_observed"].get(h) != last["right_observed"].get(h)
                ]
                if used_env:
                    suggested_env.append({
                        "actions": used_env,
                        "requires_observations": diff_hidden,
                        "distinguishing_depth": env_all_check.diverging_step,
                        "input_sequence": env_all_check.input_sequence,
                        "detail": (
                            f"driving undriven env action(s) {', '.join(used_env)}"
                            + (f" and exposing hidden variable(s) {', '.join(diff_hidden)}" if diff_hidden else "")
                            + f" distinguishes the models at step {env_all_check.diverging_step} via {env_all_check.input_sequence}"
                        ),
                    })

    return suggested_obs, suggested_env


# ------------------------------------------------------------------ replay evaluation trackers
class _ExactTracker:
    """Exact deterministic observation + `applied`/`rejected` matcher (aligned with serial `trace refine`)."""

    def __init__(self, side_key: str) -> None:
        self.side_key = side_key  # "left" | "right"
        self.ok = True
        self.mismatch_step: int | None = None
        self.reason_code: str | None = None
        self.detail: str | None = None

    def check_reset(self, measured_obs: dict[str, Any], expected_step: dict[str, Any]) -> None:
        if not self.ok:
            return
        exp_obs = expected_step[f"{self.side_key}_observed"]
        if measured_obs != exp_obs:
            self.ok = False
            self.mismatch_step = 0
            self.reason_code = tr.REASON_INIT_VIOLATED
            self.detail = (
                f"reset observation {json.dumps(measured_obs, sort_keys=True)} "
                f"!= expected {json.dumps(exp_obs, sort_keys=True)}"
            )

    def check_step(
        self,
        step_idx: int,
        action: str,
        outcome: str,
        measured_obs: dict[str, Any] | None,
        prev_obs: dict[str, Any],
        expected_step: dict[str, Any],
        detail_msg: str | None,
    ) -> None:
        if not self.ok:
            return
        if outcome == "error":
            self.ok = False
            self.mismatch_step = step_idx
            self.reason_code = cf.REASON_IMPLEMENTATION_ERROR
            self.detail = (
                f"step {step_idx} (`{action}`): implementation returned outcome \"error\""
                + (f": {cf._short(detail_msg)}" if detail_msg else "")
            )
            return
        assert measured_obs is not None
        exp_out = expected_step[f"{self.side_key}_outcome"]
        exp_obs = expected_step[f"{self.side_key}_observed"]
        if outcome == "rejected" and measured_obs != prev_obs:
            self.ok = False
            self.mismatch_step = step_idx
            self.reason_code = cf.REASON_REJECTED_STATE_CHANGED
            self.detail = (
                f"step {step_idx} (`{action}` rejected): observed abstract state changed "
                f"from {json.dumps(prev_obs, sort_keys=True)} to {json.dumps(measured_obs, sort_keys=True)}"
            )
            return
        if outcome == "rejected" and exp_out == "applied":
            self.ok = False
            self.mismatch_step = step_idx
            self.reason_code = tr.REASON_REJECTION_GUARD_TRUE
            self.detail = (
                f"step {step_idx} (`{action}`): implementation returned `rejected` (state unchanged), "
                f"but the model expects `applied` -> {json.dumps(exp_obs, sort_keys=True)}"
            )
            return
        if outcome == "applied" and exp_out == "rejected":
            self.ok = False
            self.mismatch_step = step_idx
            self.reason_code = tr.REASON_GUARD_FALSE
            self.detail = (
                f"step {step_idx} (`{action}`): implementation returned `applied` -> "
                f"{json.dumps(measured_obs, sort_keys=True)}, but the model expects `rejected`"
            )
            return
        if measured_obs != exp_obs:
            self.ok = False
            self.mismatch_step = step_idx
            self.reason_code = REASON_OBSERVATION_MISMATCH
            self.detail = (
                f"step {step_idx} (`{action}` {outcome}): observed {json.dumps(measured_obs, sort_keys=True)} "
                f"!= expected {json.dumps(exp_obs, sort_keys=True)}"
            )

    def to_json(self) -> dict[str, Any]:
        return {
            "matches": self.ok,
            "mismatch_step": self.mismatch_step,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


class _ConformanceTracker:
    """Per-model `#29` `conformance` evaluator: preserves per-step rejection with unchanged state + `NEVER_APPLIED`."""

    def __init__(self, det: _DetModel, *, check_init: bool) -> None:
        self.det = det
        self.m = det.model
        self.check_init = check_init
        self.belief: list[dict[str, Any]] = []
        self.rank: int | None = None
        self.status = "CONFORMS"
        self.reason_code: str | None = None
        self.failed_step: int | None = None
        self.detail: str | None = None
        self.stats = {
            a: {"attempted": 0, "attempted_enabled": 0, "applied": 0, "rejected": 0}
            for a in self.m.actions
        }

    def _fail(self, status: str, reason: str, step: int | None, detail: str) -> None:
        if self.status == "CONFORMS":
            self.status = status
            self.reason_code = reason
            self.failed_step = step
            self.detail = detail

    def observe_reset(self, image: dict[str, Any], rank: int | None) -> None:
        if self.status != "CONFORMS":
            return
        if rank is not None and rank < 0:
            self._fail("CONFORMANCE_VIOLATED", tr.REASON_RANK_NEGATIVE, 0, f"reset: rank = {rank} < 0")
            return
        cands = [c for c in tr._candidates(self.m.spec, self.m.obs, image) if self.m.rules_hold(c)]
        if not cands:
            self._fail(
                "CONFORMANCE_VIOLATED",
                tr.REASON_ASSUME_VIOLATED,
                0,
                "reset: no abstract state consistent with the observation satisfies `assume`/`rule`",
            )
            return
        b0 = (
            cands
            if not self.check_init
            else [c for c in cands if all(domain_tv._eval_a(i, c, None) for i in self.m.spec.inits)]
        )
        if not b0:
            self._fail(
                "CONFORMANCE_VIOLATED",
                tr.REASON_INIT_VIOLATED,
                0,
                "reset: no abstract state consistent with the observation satisfies `init`",
            )
            return
        self.belief = b0
        self.rank = rank

    def observe_step(
        self,
        step_idx: int,
        pub_act: str,
        outcome: str,
        image: dict[str, Any] | None,
        rank: int | None,
        detail_msg: str | None,
    ) -> None:
        if self.status != "CONFORMS":
            return
        act = self.det.pub_to_internal_action[pub_act]
        certain = all(self.m.can_fire(act, s) for s in self.belief)
        st = self.stats[act]
        st["attempted"] += 1
        if certain:
            st["attempted_enabled"] += 1
        where = f"step {step_idx} (`{pub_act}` {outcome})"
        if outcome == "error":
            self._fail(
                "CONFORMANCE_VIOLATED",
                cf.REASON_IMPLEMENTATION_ERROR,
                step_idx,
                f"{where}: the implementation reported an error"
                + (f": {cf._short(detail_msg)}" if detail_msg else ""),
            )
            return
        assert image is not None
        if rank is not None and rank < 0:
            self._fail("CONFORMANCE_VIOLATED", tr.REASON_RANK_NEGATIVE, step_idx, f"{where}: rank = {rank} < 0")
            return
        cands = [c for c in tr._candidates(self.m.spec, self.m.obs, image) if self.m.rules_hold(c)]
        if not cands:
            self._fail(
                "CONFORMANCE_VIOLATED",
                tr.REASON_ASSUME_VIOLATED,
                step_idx,
                f"{where}: no abstract state consistent with the observation satisfies `assume`/`rule`",
            )
            return
        if outcome == "rejected":
            st["rejected"] += 1
            prev = {cf._key(s, self.m.names) for s in self.belief}
            nb = [c for c in cands if cf._key(c, self.m.names) in prev]
            if not nb:
                self._fail(
                    "CONFORMANCE_VIOLATED",
                    cf.REASON_REJECTED_STATE_CHANGED,
                    step_idx,
                    f"{where}: a rejected request changed the abstract state",
                )
                return
        else:
            st["applied"] += 1
            enabled = [s for s in self.belief if self.m.guard(act, s)]
            if not enabled:
                self._fail(
                    "CONFORMANCE_VIOLATED",
                    tr.REASON_GUARD_FALSE,
                    step_idx,
                    f"{where}: applied, but the spec guard of `{pub_act}` is false in every belief state",
                )
                return
            stutter_ok = self.m.obs.rank is None or (
                rank is not None and self.rank is not None and rank < self.rank
            )
            nb, blocked = [], False
            for c in cands:
                ok = False
                for s in enabled:
                    if self.m.step_ok(act, s, c):
                        if s == c and not stutter_ok:
                            blocked = True
                            continue
                        ok = True
                        break
                if ok:
                    nb.append(c)
            if not nb:
                if blocked:
                    self._fail(
                        "CONFORMANCE_VIOLATED",
                        tr.REASON_STUTTER_NOT_DECREASING,
                        step_idx,
                        f"{where}: abstract state unchanged but rank does not decrease ({self.rank} -> {rank})",
                    )
                else:
                    self._fail(
                        "CONFORMANCE_VIOLATED",
                        tr.REASON_EFFECT_MISMATCH,
                        step_idx,
                        f"{where}: the new state does not match `{pub_act}` effect, auto-frame or `trans`",
                    )
                return
        self.belief = nb
        self.rank = rank

    def finalize(self) -> None:
        if self.status != "CONFORMS":
            return
        never = [a for a, s in self.stats.items() if s["attempted_enabled"] > 0 and s["applied"] == 0]
        if never:
            names = ", ".join(self.m.pub(a) for a in never)
            self._fail(
                "CONFORMANCE_VIOLATED",
                cf.REASON_NEVER_APPLIED,
                None,
                f"action(s) {names} were tried while the spec guard held in every belief state "
                "but were never applied (existential enabledness)",
            )

    def to_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "failed_step": self.failed_step,
            "detail": self.detail,
        }


def _project_for_model(
    det: _DetModel,
    raw: Any,
    prev_raw: Any,
    prev_ghost: dict[str, Any] | None,
    where: str,
) -> tuple[dict[str, Any], dict[str, Any] | None, int | None]:
    return tr._project(det.obs, raw, prev_raw, prev_ghost, where)


# ------------------------------------------------------------------ top-level API
def _resolve_model_env(
    left: _DetModel,
    allow_env: str | None,
) -> tuple[list[str], list[str]]:
    """Determine `(drivable_pub, undriven_env)` when running without `--cmd`."""
    env_actions = [a for a in left.public_actions if left.roles_by_pub[a] == "env"]
    if allow_env is None:
        allowed_env: set[str] = set()
    elif allow_env.strip() == "all":
        allowed_env = set(env_actions)
    else:
        requested = [x.strip() for x in allow_env.split(",") if x.strip()]
        bad = [x for x in requested if x not in env_actions]
        if bad:
            raise runner.XiryuError(
                f"--env names {', '.join(bad)}, which are not env-role actions "
                f"(declared env actions: {', '.join(env_actions) or '-'})"
            )
        allowed_env = set(requested)
    undriven = [a for a in env_actions if a not in allowed_env]
    drivable = [a for a in left.public_actions if a not in undriven]
    return drivable, undriven


def _handshake_child(child: cf._Child, left: _DetModel) -> tuple[dict[str, Any], list[str], list[str]]:
    msg = {
        "op": "handshake",
        "protocol": cf.PROTOCOL,
        "actions": [{"name": a, "role": left.roles_by_pub[a]} for a in left.public_actions],
    }
    resp = child.request(msg, "handshake")
    cf._check_keys(resp, {"protocol", "env", "parallel"}, {"protocol"}, "handshake")
    if resp["protocol"] != cf.PROTOCOL:
        raise runner.XiryuError(
            f"implementation speaks protocol {resp['protocol']!r}, expected {cf.PROTOCOL!r}"
        )
    env = resp.get("env", [])
    if not isinstance(env, list) or not all(isinstance(x, str) for x in env):
        raise runner.XiryuError("implementation answer to handshake: `env` must be a list of action names")
    bad = [x for x in env if left.roles_by_pub.get(x) != "env"]
    if bad:
        raise runner.XiryuError(
            f"implementation answer to handshake: `env` names {', '.join(bad)}, which are not env-role spec actions"
        )
    par = resp.get("parallel", False)
    if not isinstance(par, bool):
        raise runner.XiryuError("implementation answer to handshake: `parallel` must be a boolean")
    hs_env = [a for a in left.public_actions if a in set(env)]
    undriven = [a for a in left.public_actions if left.roles_by_pub[a] == "env" and a not in set(hs_env)]
    drivable = [a for a in left.public_actions if a not in undriven]
    return {"env": hs_env, "parallel": par}, drivable, undriven


def _close_child_checked(child: cf._Child, timeout: float, *, strict_exit: bool) -> int | None:
    exit_code = child.close()
    if strict_exit:
        if exit_code is None:
            raise runner.XiryuError(
                f"implementation did not exit within {timeout:g}s after stdin was closed (killed; no verdict)"
            )
        if child.trailing is not None:
            raise runner.XiryuError(
                f"implementation wrote {child.trailing} to stdout after its last answer (no verdict)"
            )
        if exit_code != 0:
            raise runner.XiryuError(
                f"implementation exited with code {exit_code} (no verdict){child.stderr_tail()}"
            )
    return exit_code


def _obs_contract_doc(left: _DetModel) -> dict[str, Any]:
    return {
        "projection_direction": "implementation_json_to_abstract_state (no inverse mapping)",
        "observed_variables": [left.var_display(v) for v in left.names if v in left.obs_internal_vars],
        "hidden_variables": [left.var_display(h) for h in left.obs.hidden],
        "ghost_variables": [g.name for g in left.obs.ghosts],
        "rank": left.obs.rank is not None,
        "matching_rule": (
            "compare projected implementation observations over observed_variables (and step outcome "
            "`applied`/`rejected`) against each deterministic model's restriction to observed_variables"
        ),
        "outcome_contract": {
            "model_and_exact_replay": (
                "deterministic step is `applied` when the action guard holds and yields a unique legal "
                "successor, else `rejected` with state unchanged; matches serial `trace refine` "
                "(rejecting while guard holds yields REJECTION_GUARD_TRUE)"
            ),
            "conformance_semantics": (
                "#29 conformance allows per-step `rejected` with unchanged abstract state even when the "
                "spec guard holds, and checks existential enabledness across the run (NEVER_APPLIED)"
            ),
        },
        "audit_findings": list(left.obs.audit),
    }


def _scope_and_unmodeled(
    status: str,
    model_doc: dict[str, Any],
    replay_doc: dict[str, Any],
    undriven_env: list[str],
    hidden_vars: list[str],
) -> tuple[str, str]:
    unmodeled_parts = [
        "executions beyond the search horizon or state budget",
        "properties (forbid/invariant/liveness) and fairness unless checked separately",
        "implementation behavior outside the replayed input sequence and obs.toml projection",
    ]
    if hidden_vars:
        unmodeled_parts.append(f"hidden variables ({', '.join(hidden_vars)})")
    if undriven_env:
        unmodeled_parts.append(f"undriven env actions ({', '.join(undriven_env)})")
    unmodeled = "; ".join(unmodeled_parts)

    search = model_doc["search"]
    horizon = search["horizon"]
    explored = search["explored_product_states"]
    if status == "DISTINGUISHED":
        step = model_doc["diverging_step"]
        rstat = replay_doc["status"]
        if rstat == "UNPLAYED":
            return (
                f"shortest observational difference between the two deterministic models at step {step} "
                f"(horizon <= {horizon}, {explored} product state(s) explored); implementation not replayed",
                unmodeled,
            )
        return (
            f"shortest model difference at step {step} replayed via xiryu-stdio/v1 ({rstat}); "
            "dynamic single-sequence replay, not a proof of implementation equivalence",
            unmodeled,
        )
    if status == "REPLAY_MISMATCH":
        return (
            f"shortest model difference at step {model_doc['diverging_step']} replayed via xiryu-stdio/v1, "
            "but measured implementation disagreed with both models (dynamic replay, not a proof)",
            unmodeled,
        )
    if status == "INVALID_TRACE":
        return (
            "not a proof: implementation response failed obs.toml projection during replay",
            unmodeled,
        )
    reason = model_doc.get("reason_code")
    if reason in (REASON_PROPERTY_ONLY_MUTATION, REASON_FAIRNESS_ONLY_MUTATION):
        return (
            f"not a proof of equivalence: selected meta mutation ({reason}) leaves the finite "
            "transition relation unchanged",
            unmodeled,
        )
    return (
        f"no observational difference found within horizon <= {horizon} "
        f"({explored} product state(s) explored, stopped_by={search['stopped_by']}); "
        "does NOT establish full indistinguishability or implementation equivalence",
        unmodeled,
    )


def run_distinguish(
    left_text: str,
    obs_text: str,
    *,
    right_text: str | None = None,
    mutant_id: str | None = None,
    domain: str | None = None,
    left_base_dir: Path | None = None,
    left_source_name: str | None = None,
    right_base_dir: Path | None = None,
    right_source_name: str | None = None,
    obs_name: str = "obs",
    depth: int = DEFAULT_DEPTH,
    max_states: int = DEFAULT_MAX_STATES,
    allow_env: str | None = None,
    cmd_argv: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    check_init: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    """Run observational distinguishing search and optional `#29` stdio replay.

    Returns `(report_dict, measured_jsonl_rows_or_None)`.
    """
    if not 0 <= depth <= MAX_DEPTH:
        raise runner.XiryuError(f"--depth must be in 0..{MAX_DEPTH}")
    if not 1 <= max_states <= MAX_STATES_LIMIT:
        raise runner.XiryuError(f"--max-states must be in 1..{MAX_STATES_LIMIT}")
    if not (timeout > 0 and timeout <= 3600):
        raise runner.XiryuError("--timeout must be in (0, 3600] seconds")
    if (right_text is None) == (mutant_id is None):
        raise runner.XiryuError("provide exactly one of --compare OTHER or --mutant ID")
    if cmd_argv is not None and not cmd_argv:
        raise runner.XiryuError("--cmd is empty")
    if cmd_argv is not None and allow_env is not None:
        raise runner.XiryuError(
            "--env cannot be combined with --cmd (with --cmd, the implementation's handshake.env "
            "determines which env actions are drivable)"
        )

    mutant_meta: dict[str, Any] | None = None
    if mutant_id is not None:
        gen = list_meta_mutants(
            left_text,
            domain=domain,
            base_dir=left_base_dir,
            source_name=left_source_name,
        )
        by_id = {m["id"]: m for m in gen["mutants"]}
        selected = by_id.get(mutant_id)
        if selected is None:
            avail = ", ".join(by_id) or "(none)"
            raise runner.XiryuError(f"unknown mutant id {mutant_id!r} (available: {avail})")
        # Preserve resolved original spec text and exact generated mutant body (never parsing labels).
        left_text_eff = gen["original_text"]
        right_text_eff = selected["mutated_text"]
        left_base_eff, right_base_eff = None, None
        right_label = f"mutant:{mutant_id}"
        mutant_meta = {
            "id": selected["id"],
            "category": selected["category"],
            "kind": selected["kind"],
            "mutation_scope": selected["mutation_scope"],
            "leaves_transitions_unchanged": bool(selected["leaves_transitions_unchanged"]),
            "location": selected["location"],
            "label": selected["label"],
        }
        if "property_id" in selected:
            mutant_meta["property_id"] = selected["property_id"]
    else:
        assert right_text is not None
        left_text_eff = left_text
        right_text_eff = right_text
        left_base_eff, right_base_eff = left_base_dir, right_base_dir
        right_label = right_source_name or "right"

    left_label = left_source_name or "left"
    left = _load_one_model(
        left_label,
        left_text_eff,
        obs_text,
        domain=domain,
        base_dir=left_base_eff,
        source_name=left_source_name,
        obs_name=obs_name,
    )
    right = _load_one_model(
        right_label,
        right_text_eff,
        obs_text,
        domain=domain,
        base_dir=right_base_eff,
        source_name=right_label,
        obs_name=obs_name,
    )
    _check_shared_interface(left, right)

    evidence = (
        "1-step DRAT translation validation (transitions included) on both declarative models; "
        "explicit product-automaton BFS with no equivalence certificate"
        if domain is not None
        else "explicit product-automaton BFS on both .xry models with no equivalence certificate"
    )

    measured_jsonl: list[dict[str, Any]] | None = None

    def _build_report(
        *,
        top_status: str,
        exit_code: int,
        model_doc: dict[str, Any],
        replay_doc: dict[str, Any],
        drivable_pub: list[str],
        undriven_env: list[str],
    ) -> dict[str, Any]:
        hidden_vars = [left.var_display(h) for h in left.obs.hidden]
        scope, unmodeled = _scope_and_unmodeled(top_status, model_doc, replay_doc, undriven_env, hidden_vars)
        rep: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "status": top_status,
            "exit_code": exit_code,
            "mode": "mutant" if mutant_id is not None else "compare",
            "left_spec": left_label,
            "right_spec": right_label,
            "spec_domain": domain,
            "mutant": mutant_meta,
            "roles": dict(left.roles_by_pub),
            "drivable_actions": list(drivable_pub),
            "undriven_env": list(undriven_env),
            "obs_contract": _obs_contract_doc(left),
            "evidence": evidence,
            "model": model_doc,
            "replay": replay_doc,
            "scope": scope,
            "unmodeled": unmodeled,
        }
        if domain is not None:
            rep["action_name_mapping"] = dict(left.action_name_mapping)
            rep["translation_validation"] = {
                "left": left.tv_info,
                "right": right.tv_info,
            }
        return rep

    # Short-circuit for meta mutations that provably leave the finite transition relation unchanged.
    if mutant_meta is not None and mutant_meta["leaves_transitions_unchanged"]:
        reason = (
            REASON_PROPERTY_ONLY_MUTATION
            if mutant_meta["mutation_scope"] == "property_only"
            else REASON_FAIRNESS_ONLY_MUTATION
        )
        detail = (
            f"selected meta mutation {mutant_meta['id']} ({mutant_meta['category']} / {mutant_meta['kind']}) "
            "leaves the finite transition relation unchanged; no finite input sequence can observationally "
            "distinguish the two transition models"
        )
        drivable_pub, undriven_env = _resolve_model_env(left, allow_env)
        model_doc = {
            "status": "NO_DIFFERENCE",
            "reason_code": reason,
            "detail": detail,
            "transitions_changed": False,
            "diverging_step": None,
            "divergence_kind": None,
            "input_sequence": None,
            "expected_trace": None,
            "search": {
                "horizon": depth,
                "max_states": max_states,
                "explored_product_states": 0,
                "max_depth_explored": 0,
                "exhaustive_within_horizon": True,
                "reached_closure": True,
                "stopped_by": mutant_meta["mutation_scope"],
            },
            "suggested_observations": [],
            "suggested_env_actions": [],
        }
        replay_doc = {
            "status": "UNPLAYED",
            "reason_code": reason,
            "detail": "implementation not replayed: selected mutation leaves transitions unchanged",
            "command": list(cmd_argv) if cmd_argv is not None else None,
            "protocol": cf.PROTOCOL if cmd_argv is not None else None,
            "handshake": None,
            "undriven_env": list(undriven_env),
            "implementation_exit_code": None,
            "measured": None,
            "evaluation": None,
        }
        return (
            _build_report(
                top_status="NO_DIFFERENCE",
                exit_code=3,
                model_doc=model_doc,
                replay_doc=replay_doc,
                drivable_pub=drivable_pub,
                undriven_env=undriven_env,
            ),
            None,
        )

    def _run_search_and_suggestions(
        drivable_pub: list[str], undriven_env: list[str]
    ) -> tuple[_SearchResult, dict[str, Any]]:
        sr = _search_distinguishing(left, right, drivable_pub, depth=depth, max_states=max_states)
        if sr.found:
            model_doc = {
                "status": "DISTINGUISHED",
                "reason_code": None,
                "detail": (
                    f"first observational difference ({sr.divergence_kind}) at step {sr.diverging_step} "
                    f"via {sr.input_sequence}"
                ),
                "transitions_changed": True,
                "diverging_step": sr.diverging_step,
                "divergence_kind": sr.divergence_kind,
                "input_sequence": sr.input_sequence,
                "expected_trace": sr.expected_trace,
                "search": {
                    "horizon": depth,
                    "max_states": max_states,
                    "explored_product_states": sr.explored_product_states,
                    "max_depth_explored": sr.max_depth_explored,
                    "exhaustive_within_horizon": sr.exhaustive_within_horizon,
                    "reached_closure": sr.reached_closure,
                    "stopped_by": sr.stopped_by,
                },
                "suggested_observations": [],
                "suggested_env_actions": [],
            }
            return sr, model_doc

        sugg_obs, sugg_env = _suggest_candidates(
            left, right, drivable_pub, undriven_env, depth=depth, max_states=max_states
        )
        if sr.stopped_by == "state_budget":
            m_status = "INCOMPLETE"
            reason = REASON_STATE_BUDGET
            detail = (
                f"no observational difference found before state budget ({max_states} product states); "
                "search stopped early"
            )
        elif sugg_obs:
            m_status = "NO_DIFFERENCE"
            reason = REASON_HIDDEN_ONLY_DIFFERENCE
            names = ", ".join(c["variable"] for c in sugg_obs)
            detail = (
                f"no observational difference under current obs.toml within horizon <= {depth}; "
                f"internal state differs on hidden variable(s): {names}"
            )
        elif sugg_env:
            m_status = "NO_DIFFERENCE"
            reason = REASON_UNDRIVEN_ENV_ONLY
            acts = sorted({a for c in sugg_env for a in c["actions"]})
            detail = (
                f"no observational difference over drivable actions within horizon <= {depth}; "
                f"difference requires undriven env action(s): {', '.join(acts)}"
            )
        elif sr.stopped_by == "depth_limit":
            m_status = "NO_DIFFERENCE"
            reason = REASON_DEPTH_LIMIT
            detail = (
                f"no observational difference found within horizon <= {depth} "
                f"({sr.explored_product_states} product state(s) explored; depth limit reached)"
            )
        else:
            m_status = "NO_DIFFERENCE"
            reason = REASON_CLOSURE_NO_DIFFERENCE
            detail = (
                f"no observational difference found across {sr.explored_product_states} reachable "
                f"product state(s) within horizon <= {depth} (under current obs.toml and drivable actions)"
            )
        model_doc = {
            "status": m_status,
            "reason_code": reason,
            "detail": detail,
            "transitions_changed": bool(sugg_obs or sugg_env) or None,
            "diverging_step": None,
            "divergence_kind": None,
            "input_sequence": None,
            "expected_trace": None,
            "search": {
                "horizon": depth,
                "max_states": max_states,
                "explored_product_states": sr.explored_product_states,
                "max_depth_explored": sr.max_depth_explored,
                "exhaustive_within_horizon": sr.exhaustive_within_horizon,
                "reached_closure": sr.reached_closure,
                "stopped_by": sr.stopped_by,
            },
            "suggested_observations": sugg_obs,
            "suggested_env_actions": sugg_env,
        }
        return sr, model_doc

    # Path A: Model-only (no --cmd)
    if cmd_argv is None:
        drivable_pub, undriven_env = _resolve_model_env(left, allow_env)
        sr, model_doc = _run_search_and_suggestions(drivable_pub, undriven_env)
        replay_doc = {
            "status": "UNPLAYED",
            "reason_code": REASON_NO_CMD if sr.found else model_doc["reason_code"],
            "detail": (
                "no --cmd provided; implementation not replayed"
                if sr.found
                else f"no --cmd provided and no distinguishing sequence found ({model_doc['reason_code']})"
            ),
            "command": None,
            "protocol": None,
            "handshake": None,
            "undriven_env": list(undriven_env),
            "implementation_exit_code": None,
            "measured": None,
            "evaluation": None,
        }
        top_status = model_doc["status"]
        exit_code = 0 if sr.found else 3
        return (
            _build_report(
                top_status=top_status,
                exit_code=exit_code,
                model_doc=model_doc,
                replay_doc=replay_doc,
                drivable_pub=drivable_pub,
                undriven_env=undriven_env,
            ),
            None,
        )

    # Path B: Replay via `#29` stdio driver (`--cmd`)
    with domain_engine._install_termination_handlers():
        child = cf._Child(cmd_argv, timeout)
        try:
            hs, drivable_pub, undriven_env = _handshake_child(child, left)
            sr, model_doc = _run_search_and_suggestions(drivable_pub, undriven_env)
            if not sr.found:
                exit_code_impl = _close_child_checked(child, timeout, strict_exit=True)
                replay_doc = {
                    "status": "UNPLAYED",
                    "reason_code": model_doc["reason_code"],
                    "detail": (
                        f"implementation not replayed: {model_doc['detail']}"
                    ),
                    "command": list(cmd_argv),
                    "protocol": cf.PROTOCOL,
                    "handshake": hs,
                    "undriven_env": list(undriven_env),
                    "implementation_exit_code": exit_code_impl,
                    "measured": None,
                    "evaluation": None,
                }
                return (
                    _build_report(
                        top_status=model_doc["status"],
                        exit_code=3,
                        model_doc=model_doc,
                        replay_doc=replay_doc,
                        drivable_pub=drivable_pub,
                        undriven_env=undriven_env,
                    ),
                    None,
                )

            assert sr.expected_trace is not None
            expected_trace = sr.expected_trace
            input_sequence = sr.input_sequence

            exact_l = _ExactTracker("left")
            exact_r = _ExactTracker("right")
            conf_l = _ConformanceTracker(left, check_init=check_init)
            conf_r = _ConformanceTracker(right, check_init=check_init)

            measured_steps: list[dict[str, Any]] = []
            measured_jsonl = []
            invalid_trace_err: dict[str, Any] | None = None
            stopped_early_at: int | None = None

            # Reset step (step 0)
            reset_resp = child.request({"op": "reset"}, "reset")
            cf._check_keys(reset_resp, {"state"}, {"state"}, "reset")
            raw0 = reset_resp["state"]
            measured_jsonl.append({"state": raw0})
            try:
                img_l0, ghost_l, rank_l0 = _project_for_model(left, raw0, None, None, "replay reset")
                img_r0, ghost_r, rank_r0 = _project_for_model(right, raw0, None, None, "replay reset")
            except tr._StepFailure as e:
                invalid_trace_err = {
                    "step": 0,
                    "reason_code": e.reason,
                    "detail": f"replay reset: {e.detail}",
                }
                measured_steps.append({
                    "step": 0,
                    "op": "reset",
                    "raw_state": raw0,
                    "observed": None,
                })
                img_l0 = img_r0 = {}
                ghost_l = ghost_r = None
                rank_l0 = rank_r0 = None

            if invalid_trace_err is None:
                obs0 = left.display_image(img_l0)
                measured_steps.append({
                    "step": 0,
                    "op": "reset",
                    "raw_state": raw0,
                    "observed": obs0,
                })
                exact_l.check_reset(obs0, expected_trace[0])
                exact_r.check_reset(obs0, expected_trace[0])
                conf_l.observe_reset(img_l0, rank_l0)
                conf_r.observe_reset(img_r0, rank_r0)
                prev_raw = raw0
                prev_obs = obs0

                for t, act in enumerate(input_sequence, start=1):
                    if not exact_l.ok and not exact_r.ok:
                        stopped_early_at = t - 1
                        break
                    what = f"step `{act}` (step {t})"
                    step_resp = child.request({"op": "step", "action": act}, what)
                    outcome, detail_msg = cf._outcome(step_resp, what)
                    cf._check_keys(
                        step_resp,
                        {"outcome", "state", "detail"},
                        set() if outcome == "error" else {"state"},
                        what,
                    )
                    raw_t = step_resp.get("state")
                    jsonl_row: dict[str, Any] = {"action": act, "outcome": outcome, "state": raw_t}
                    measured_jsonl.append(jsonl_row)

                    if outcome == "error":
                        measured_steps.append({
                            "step": t,
                            "op": "step",
                            "action": act,
                            "outcome": outcome,
                            "detail": detail_msg,
                            "raw_state": raw_t,
                            "observed": None,
                        })
                        exact_l.check_step(t, act, outcome, None, prev_obs, expected_trace[t], detail_msg)
                        exact_r.check_step(t, act, outcome, None, prev_obs, expected_trace[t], detail_msg)
                        conf_l.observe_step(t, act, outcome, None, None, detail_msg)
                        conf_r.observe_step(t, act, outcome, None, None, detail_msg)
                        stopped_early_at = t
                        break

                    where = f"replay step {t} (`{act}` {outcome})"
                    try:
                        img_lt, ghost_l, rank_lt = _project_for_model(left, raw_t, prev_raw, ghost_l, where)
                        img_rt, ghost_r, rank_rt = _project_for_model(right, raw_t, prev_raw, ghost_r, where)
                    except tr._StepFailure as e:
                        invalid_trace_err = {
                            "step": t,
                            "reason_code": e.reason,
                            "detail": f"{where}: {e.detail}",
                        }
                        measured_steps.append({
                            "step": t,
                            "op": "step",
                            "action": act,
                            "outcome": outcome,
                            "detail": detail_msg,
                            "raw_state": raw_t,
                            "observed": None,
                        })
                        break

                    obs_t = left.display_image(img_lt)
                    measured_steps.append({
                        "step": t,
                        "op": "step",
                        "action": act,
                        "outcome": outcome,
                        "detail": detail_msg,
                        "raw_state": raw_t,
                        "observed": obs_t,
                    })
                    exact_l.check_step(t, act, outcome, obs_t, prev_obs, expected_trace[t], detail_msg)
                    exact_r.check_step(t, act, outcome, obs_t, prev_obs, expected_trace[t], detail_msg)
                    conf_l.observe_step(t, act, outcome, img_lt, rank_lt, detail_msg)
                    conf_r.observe_step(t, act, outcome, img_rt, rank_rt, detail_msg)
                    prev_raw = raw_t
                    prev_obs = obs_t

                if invalid_trace_err is None:
                    conf_l.finalize()
                    conf_r.finalize()

            exit_code_impl = _close_child_checked(
                child, timeout, strict_exit=(invalid_trace_err is None)
            )
        finally:
            child.kill()

    if invalid_trace_err is not None:
        replay_doc = {
            "status": "INVALID_TRACE",
            "reason_code": invalid_trace_err["reason_code"],
            "detail": invalid_trace_err["detail"],
            "command": list(cmd_argv),
            "protocol": cf.PROTOCOL,
            "handshake": hs,
            "undriven_env": list(undriven_env),
            "implementation_exit_code": exit_code_impl,
            "measured": {
                "steps": measured_steps,
                "completed_steps": len(measured_steps) - 1,
                "planned_steps": len(input_sequence),
                "stopped_early_at": invalid_trace_err["step"],
            },
            "evaluation": None,
        }
        return (
            _build_report(
                top_status="INVALID_TRACE",
                exit_code=5,
                model_doc=model_doc,
                replay_doc=replay_doc,
                drivable_pub=drivable_pub,
                undriven_env=undriven_env,
            ),
            measured_jsonl,
        )

    if exact_l.ok and not exact_r.ok:
        r_status = "MATCHES_LEFT"
        r_reason = None
        r_detail = (
            f"measured replay matches {left_label} (left) and diverges from {right_label} (right) "
            f"at step {exact_r.mismatch_step} ({exact_r.reason_code})"
        )
        matches_model = "left"
        top_status, exit_code = "DISTINGUISHED", 0
    elif exact_r.ok and not exact_l.ok:
        r_status = "MATCHES_RIGHT"
        r_reason = None
        r_detail = (
            f"measured replay matches {right_label} (right) and diverges from {left_label} (left) "
            f"at step {exact_l.mismatch_step} ({exact_l.reason_code})"
        )
        matches_model = "right"
        top_status, exit_code = "DISTINGUISHED", 0
    elif not exact_l.ok and not exact_r.ok:
        r_status = "MISMATCH_BOTH"
        if exact_l.reason_code == cf.REASON_IMPLEMENTATION_ERROR:
            r_reason = cf.REASON_IMPLEMENTATION_ERROR
        elif exact_l.reason_code == cf.REASON_REJECTED_STATE_CHANGED:
            r_reason = cf.REASON_REJECTED_STATE_CHANGED
        else:
            r_reason = REASON_RESPONSE_MISMATCH
        r_detail = (
            f"measured replay disagreed with both models "
            f"(left: {exact_l.reason_code} at step {exact_l.mismatch_step}; "
            f"right: {exact_r.reason_code} at step {exact_r.mismatch_step})"
        )
        matches_model = "neither"
        top_status, exit_code = "REPLAY_MISMATCH", 1
    else:
        raise runner.XiryuError(
            "internal error: measured replay matched both models on a distinguishing sequence (no verdict)"
        )

    replay_doc = {
        "status": r_status,
        "reason_code": r_reason,
        "detail": r_detail,
        "command": list(cmd_argv),
        "protocol": cf.PROTOCOL,
        "handshake": hs,
        "undriven_env": list(undriven_env),
        "implementation_exit_code": exit_code_impl,
        "measured": {
            "steps": measured_steps,
            "completed_steps": len(measured_steps) - 1,
            "planned_steps": len(input_sequence),
            "stopped_early_at": stopped_early_at,
        },
        "evaluation": {
            "exact_observation": {
                "matches_model": matches_model,
                "left": exact_l.to_json(),
                "right": exact_r.to_json(),
            },
            "conformance_semantics": {
                "left": conf_l.to_json(),
                "right": conf_r.to_json(),
            },
        },
    }
    return (
        _build_report(
            top_status=top_status,
            exit_code=exit_code,
            model_doc=model_doc,
            replay_doc=replay_doc,
            drivable_pub=drivable_pub,
            undriven_env=undriven_env,
        ),
        measured_jsonl,
    )


# ------------------------------------------------------------------ formatting & CLI
def format_mutant_list_text(doc: dict[str, Any]) -> str:
    muts = doc["mutants"]
    lines = [
        f"[distinguish] Result: MUTANTS_LISTED ({len(muts)} meta mutant(s))",
        f"[distinguish] Source: {domain_tv.printable(doc['spec'])}"
        + (f" (domain: {domain_tv.printable(doc['spec_domain'])})" if doc.get("spec_domain") else ""),
    ]
    for m in muts:
        loc = m["location"]
        where = f"{loc['file']}:{loc['line']}" if loc.get("file") else f"line {loc['line']}"
        tag = " [transitions unchanged]" if m["leaves_transitions_unchanged"] else ""
        lines.append(
            f"[distinguish]   mutant {m['id']} ({m['category']} / {m['kind']} / {m['mutation_scope']}){tag} @ {where}: "
            f"{domain_tv.printable(m['label'])}"
        )
    lines.append(agent_output.scope_line(doc["scope"], doc["unmodeled"]))
    return "\n".join(lines) + "\n"


def format_text_report(report: dict[str, Any]) -> str:
    m = report["model"]
    r = report["replay"]
    lines = [
        f"[distinguish] Result: {report['status']}",
        f"[distinguish] Model: {m['status']}"
        + (f" ({m['reason_code']})" if m.get("reason_code") else "")
        + f" -- {domain_tv.printable(m['detail'])}",
    ]
    if report.get("mutant") is not None:
        mt = report["mutant"]
        loc = mt["location"]
        where = f"{loc['file']}:{loc['line']}" if loc.get("file") else f"line {loc['line']}"
        lines.append(
            f"[distinguish] Mutant: {mt['id']} ({mt['category']} / {mt['kind']} / {mt['mutation_scope']}, "
            f"transitions_unchanged={str(mt['leaves_transitions_unchanged']).lower()}) @ {where}"
        )
    if report.get("spec_domain") is not None:
        tv = report.get("translation_validation") or {}
        l_ob = (tv.get("left") or {}).get("obligations", 0)
        r_ob = (tv.get("right") or {}).get("obligations", 0)
        lines.append(
            f"[distinguish] Domain: {domain_tv.printable(report['spec_domain'])} "
            f"(1-step DRAT TV: PASS, left={l_ob} / right={r_ob} obligations, transitions included)"
        )
    obs_c = report["obs_contract"]
    lines.append(
        "[distinguish] Observation: "
        f"observed={','.join(obs_c['observed_variables']) or '-'}, "
        f"hidden={','.join(obs_c['hidden_variables']) or '-'}, "
        f"undriven_env={','.join(report['undriven_env']) or '-'}"
    )
    search = m["search"]
    lines.append(
        f"[distinguish] Search: horizon={search['horizon']}, "
        f"explored_product_states={search['explored_product_states']}, "
        f"stopped_by={search['stopped_by']}, "
        f"exhaustive_within_horizon={str(search['exhaustive_within_horizon']).lower()}"
    )
    if m.get("input_sequence") is not None:
        lines.append(f"[distinguish] Input sequence: {json.dumps(m['input_sequence'])}")
        for st in m.get("expected_trace") or []:
            if st["step"] == 0:
                lines.append(
                    f"[distinguish]   step 0 (reset): "
                    f"left={json.dumps(st['left_observed'], sort_keys=True)} | "
                    f"right={json.dumps(st['right_observed'], sort_keys=True)}"
                    + ("  <-- DIFFERS" if st["differs"] else "")
                )
            else:
                lines.append(
                    f"[distinguish]   step {st['step']} ({st['action']}): "
                    f"left={st['left_outcome']} {json.dumps(st['left_observed'], sort_keys=True)} | "
                    f"right={st['right_outcome']} {json.dumps(st['right_observed'], sort_keys=True)}"
                    + ("  <-- DIFFERS" if st["differs"] else "")
                )
    for c in m.get("suggested_observations") or []:
        lines.append(f"[distinguish] Suggested observation: {domain_tv.printable(c['detail'])}")
    for c in m.get("suggested_env_actions") or []:
        lines.append(f"[distinguish] Suggested env action: {domain_tv.printable(c['detail'])}")

    lines.append(
        f"[distinguish] Replay: {r['status']}"
        + (f" ({r['reason_code']})" if r.get("reason_code") else "")
        + f" -- {domain_tv.printable(r['detail'])}"
    )
    if r.get("measured") is not None:
        for ms in r["measured"]["steps"]:
            if ms["step"] == 0:
                lines.append(
                    f"[distinguish]   measured step 0 (reset): {json.dumps(ms['observed'], sort_keys=True)}"
                )
            else:
                lines.append(
                    f"[distinguish]   measured step {ms['step']} ({ms['action']}): "
                    f"{ms['outcome']} {json.dumps(ms['observed'], sort_keys=True)}"
                )
    if r.get("evaluation") is not None:
        ev = r["evaluation"]
        ex = ev["exact_observation"]
        cs = ev["conformance_semantics"]
        lines.append(
            f"[distinguish] Exact observation: matches={ex['matches_model']} "
            f"(left={'match' if ex['left']['matches'] else ex['left']['reason_code']}; "
            f"right={'match' if ex['right']['matches'] else ex['right']['reason_code']})"
        )
        lines.append(
            f"[distinguish] Conformance semantics: "
            f"left={cs['left']['status']}"
            + (f" ({cs['left']['reason_code']})" if cs["left"]["reason_code"] else "")
            + f"; right={cs['right']['status']}"
            + (f" ({cs['right']['reason_code']})" if cs["right"]["reason_code"] else "")
        )
    lines.append(f"[distinguish] Evidence: {report['evidence']}")
    lines.append(agent_output.scope_line(report["scope"], report["unmodeled"]))
    return "\n".join(lines) + "\n"


def run_distinguish_cli(*args: Any, **kwargs: Any) -> int:
    """Fail-closed CLI handler for `xiryu distinguish` (returns 0 | 1 | 3 | 5; errors raise -> 2)."""
    try:
        return _run_distinguish_cli(*args, **kwargs)
    except (
        runner.XiryuError,
        bc.XrySpecError,
        annotation_reader.AnnotationError,
        domain_engine.DomainMismatchError,
    ):
        raise
    except (RecursionError, MemoryError) as e:
        raise runner.XiryuError(f"distinguish: resource limit ({type(e).__name__}); no verdict") from e
    except Exception as e:  # noqa: BLE001 - deliberately fail closed
        raise runner.XiryuError(
            f"distinguish: internal error ({type(e).__name__}: {cf._short(str(e))}); no verdict"
        ) from e


def _read_obs_file(path: str) -> str:
    if trace_check._is_stdin_target(path):
        raise runner.XiryuError("OBS must be a file")
    return runner._read_input(Path(path))


def _run_distinguish_cli(
    spec_arg: str,
    obs_arg: str | None,
    *,
    compare_arg: str | None = None,
    mutant_id: str | None = None,
    list_mutants: bool = False,
    domain: str | None = None,
    depth: int = DEFAULT_DEPTH,
    max_states: int = DEFAULT_MAX_STATES,
    allow_env: str | None = None,
    cmd: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    check_init: bool = True,
    trace_out: str | None = None,
    json_out: str | None = None,
    json_compact: bool = False,
) -> int:
    if trace_check._is_stdin_target(spec_arg):
        raise runner.XiryuError("SPEC must be a file")
    spec_path = Path(spec_arg)
    spec_text = runner._read_input(spec_path)
    base_dir, source_name = runner.include_base(spec_path)

    if list_mutants:
        if cmd is not None or trace_out is not None or obs_arg is not None:
            raise runner.XiryuError("--list-mutants takes only SPEC (and optional --domain / --json / --json-out)")
        gen = list_meta_mutants(
            spec_text,
            domain=domain,
            base_dir=base_dir,
            source_name=source_name,
        )
        muts_public = [
            {k: v for k, v in m.items() if k != "mutated_text"}
            for m in gen["mutants"]
        ]
        doc = {
            "schema": SCHEMA_VERSION,
            "status": "MUTANTS_LISTED",
            "exit_code": 0,
            "mode": "list_mutants",
            "spec": spec_arg,
            "spec_domain": domain,
            "format": gen["format"],
            "mutants": muts_public,
            "scope": (
                f"{len(muts_public)} mutation(s) generated directly by the `#4` meta generator; "
                "not solved or replayed"
            ),
            "unmodeled": "whether any mutation is caught by `meta` or distinguished under an obs.toml",
        }
        cf._emit(doc, json_out, json_compact, format_mutant_list_text(doc))
        return 0

    if obs_arg is None:
        raise runner.XiryuError("distinguish requires OBS (the obs.toml observation contract)")
    obs_text = _read_obs_file(obs_arg)

    right_text: str | None = None
    right_base_dir: Path | None = None
    right_source_name: str | None = None
    if compare_arg is not None:
        if trace_check._is_stdin_target(compare_arg):
            raise runner.XiryuError("--compare OTHER must be a file")
        rpath = Path(compare_arg)
        right_text = runner._read_input(rpath)
        right_base_dir, right_source_name = runner.include_base(rpath)

    cmd_argv: list[str] | None = None
    if cmd is not None:
        try:
            cmd_argv = runner.split_llm_cmd(cmd)
        except ValueError as e:
            raise runner.XiryuError(f"--cmd cannot be split into a command line ({e}): {cmd!r}") from e
    elif trace_out is not None:
        raise runner.XiryuError("--trace-out requires --cmd")

    report, measured_jsonl = run_distinguish(
        spec_text,
        obs_text,
        right_text=right_text,
        mutant_id=mutant_id,
        domain=domain,
        left_base_dir=base_dir,
        left_source_name=source_name,
        right_base_dir=right_base_dir,
        right_source_name=right_source_name,
        obs_name=obs_arg,
        depth=depth,
        max_states=max_states,
        allow_env=allow_env,
        cmd_argv=cmd_argv,
        timeout=timeout,
        check_init=check_init,
    )
    if trace_out is not None and measured_jsonl is not None:
        jsonl_payload = "".join(
            json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=tr._json_default) + "\n"
            for row in measured_jsonl
        )
        trace_check._write_json_out(trace_out, jsonl_payload)
    cf._emit(report, json_out, json_compact, format_text_report(report))
    return int(report["exit_code"])


def _classify_survivors(original: str, options: dict[str, Any],
                        mutants: Iterable[tuple[str, str]], schema_path: str | None = None) -> list[dict[str, Any]]:
    """Read each survivor once, sharing only the resolved original model."""

    def load(label: str, body: str) -> _DetModel:
        return _load_one_model(label, body, obs_text, domain=domain, base_dir=None,
                               source_name=label, obs_name=options["path"])

    def failure(mid: str, exc: Exception) -> dict[str, Any]:
        if isinstance(exc, tr.HiddenAssignmentLimit):
            return {"id": mid, "status": "INCOMPLETE", "stopped_by": "hidden_assignment_limit", "detail": str(exc)}
        if isinstance(exc, cf._BudgetExceeded):
            return {"id": mid, "status": "INCOMPLETE", "stopped_by": "state_check_limit", "detail": str(exc)}
        if isinstance(exc, _EnumerationLimit):
            return {"id": mid, "status": "INCOMPLETE", "stopped_by": "enumeration_limit", "detail": str(exc)}
        status = "UNSUPPORTED" if isinstance(exc, _UnsupportedModel) else "ERROR"
        return {"id": mid, "status": status, "detail": str(exc)}

    try:
        obs_text = _read_obs_file(options["path"])
        # Reuse native schema selection for every model, including explicit paths
        # that would not be found by Python's independent domain-name lookup.
        domain = ds.load_declarative_schema(Path(schema_path)) if schema_path else options["domain"]
        left = load("original", original)
        actions, _ = _resolve_model_env(left, None)
    except Exception as exc:
        return [failure(mid, exc) for mid, _ in mutants]

    rows = []
    for mid, body in mutants:
        try:
            # Count the same candidate checks as a standalone search, irrespective of mutant order.
            left._step_cache.clear()
            left.model.budget[0] = left.model.budget_total
            right = load(mid, body)
            _check_shared_interface(left, right)
            search = _search_distinguishing(left, right, actions, depth=options["depth"],
                                             max_states=options["max_states"])
            row = {"id": mid, "explored_product_states": search.explored_product_states,
                   "stopped_by": search.stopped_by, "reached_closure": search.reached_closure}
            if search.found:
                row.update(status="DISTINGUISHED", input_sequence=search.input_sequence,
                           divergence_kind=search.divergence_kind)
            elif search.reached_closure:
                row["status"] = "OBSERVATIONALLY_EQUIVALENT"
            else:
                row["status"] = "INCOMPLETE"
            rows.append(row)
        except Exception as exc:
            # An invalid mutation must not suppress results for later survivors.
            rows.append(failure(mid, exc))
    return rows


if __name__ == "__main__":
    header = json.loads(sys.stdin.buffer.readline())
    rows = _classify_survivors(header["original"], header["options"], map(json.loads, sys.stdin.buffer),
                               header.get("schema_path"))
    # The native reader expects UTF-8 without a BOM, independent of PYTHONIOENCODING.
    sys.stdout.reconfigure(encoding="utf-8")
    json.dump(rows, sys.stdout)

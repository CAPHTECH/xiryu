"""The Rust forge (`xiryu-forge`) through the Python bridge and the native `xiryu` binary: contracts,
pinned results and robustness (Issue #137 Phase 1b).

Until Phase 1b these tests compared the pure-Python forge with the Rust one. The forge is now
mandatory, so each comparison is replaced by the value both sides agreed on, written down here, and the
robustness tests (fake, spy, lying or stale kernels and forges; worker crashes; signals; RLIMIT; deep
payloads) run against the Rust forge only. A missing forge binary fails these tests; nothing skips."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import CLI, EXAMPLES, REPO, make_python_exe, requires_cadical, requires_kernel, result_line, run_cli  # noqa: E402

import bmc_compiler as bc  # noqa: E402
import declarative_domain as dd  # noqa: E402
import domain_engine  # noqa: E402
import domain_tv  # noqa: E402
import refine  # noqa: E402
import runner  # noqa: E402
import rust_bridge  # noqa: E402
import structure_audit  # noqa: E402
from runner import ToolError, ToolNotFoundError, XiryuError, verify_text  # noqa: E402


_STATE = re.compile(r"\{[^{}]*\}")
_REACH = re.compile(r"\[(reachable|unreachable from init|reachability unknown[^\]]*)\]")


def _mask_model(line: str) -> str:
    """Mask what is the solver's model in a structure line: the witness / component states and whether the
    witness happened to be reachable (seen to change under a `--phase=0` CaDiCaL). The rest stays exact."""
    return _REACH.sub("[<R>]", _STATE.sub("{<S>}", line))


def requires_rust_forge(obj):
    """The forge is mandatory (Issue #137): a missing binary is an error in the test, not a skip."""
    return obj


@contextmanager
def _backend(mode: str):
    """The Rust forge is the only backend; kept so the robustness tests read as before."""
    assert mode == "rust", mode
    yield


def _native_xiryu() -> Path:
    exe = ".exe" if sys.platform == "win32" else ""
    for profile in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / profile / f"xiryu{exe}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise AssertionError("native xiryu binary not built (cd xiryu-forge-rs && cargo build --release)")


def run_native(*args: str, env: dict | None = None, cwd: Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run([str(_native_xiryu()), *args], cwd=cwd, env=env if env is not None else os.environ.copy(),
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


# ---- pinned results (what the Python and the Rust forge both gave before Phase 1b)
# Values that are the solver's model (counterexample values, lasso loop starts, witness states) are
# masked where they are compared: they moved under a `--phase=0 --lucky=0` CaDiCaL, the rest did not.
EXPECTED_NATIVE_CHECK = {'bmc_verified': [0, 'VERIFIED', 'VERIFIED UP TO 3 STEPS (BMC)', 0, False],
 'bmc_shortest_violation': [1, 'VIOLATION', None, 4, False],
 'vacuous_init': [3,
                  'VACUOUS',
                  'init + rule constraints are contradictory (no initial state exists; kernel-certified: VERIFIED '
                  '(UNSAT)), so VERIFIED would be meaningless',
                  0,
                  False],
 'induction_verified': [0, 'VERIFIED', 'INFINITE-STEP VERIFIED (k-Induction)', 0, False],
 'induction_inconclusive': [3,
                            'INCONCLUSIVE',
                            'k-induction step failed (k=2): no violation within 1 steps from init '
                            '(kernel-certified), but no unbounded proof either. The trace above is a counterexample '
                            'to induction (CTI) and may start from an unreachable state. Add a helper `forbid` that '
                            'excludes its Step 0, or increase `steps`.',
                            3,
                            False],
 'ltl_complete_verified': [0, 'VERIFIED', 'INFINITE-STEP VERIFIED (complete LTL, steps=13)', 0, False],
 'ltl_violation_lasso': [1, 'VIOLATION', None, 5, True],
 'ltl_vacuous_fair_run': [3,
                          'VACUOUS',
                          'no fair infinite run (lasso) with 2 transitions exists from init (kernel-certified: '
                          'VERIFIED (UNSAT)), so nothing was checked against the property and VERIFIED would be '
                          'meaningless. Causes: fairness that cannot hold on any loop, every run deadlocks, or '
                          '`steps` too small for a fair loop. Check fair/weak_fair/strong_fair, rule and deadlocks, '
                          'or increase `steps`.',
                          0,
                          False]}
EXPECTED_MAP_VERIFY = {'bmc_violation': ('VIOLATION', 'bmc', '', False),
 'induction_cti': ('INCONCLUSIVE',
                   'inductive_step',
                   'k-induction step failed (k=2): no violation within 1 steps from init (kernel-certified), but no '
                   'unbounded proof either. The trace above is a counterexample to induction (CTI) and may start '
                   'from an unreachable state. Add a helper `forbid` that excludes its Step 0, or increase `steps`.',
                   False),
 'ltl_lasso': ('VIOLATION', 'ltl_lasso', '', True)}
EXPECTED_MAP_PUBLIC_TRACE = {'bmc_violation': [['g', 'n[-1]', 'n[0]', 'n[1]', 's[0]', 's[1]', 's[2]', 'st[a]', 'st[b]'],
                   ['g', 'n[-1]', 'n[0]', 'n[1]', 's[0]', 's[1]', 's[2]', 'st[a]', 'st[b]'],
                   ['g', 'n[-1]', 'n[0]', 'n[1]', 's[0]', 's[1]', 's[2]', 'st[a]', 'st[b]'],
                   ['g', 'n[-1]', 'n[0]', 'n[1]', 's[0]', 's[1]', 's[2]', 'st[a]', 'st[b]']],
 'induction_cti': [['e[a]', 'e[b]', 'm[a]', 'm[b]', 'm[c]'],
                   ['e[a]', 'e[b]', 'm[a]', 'm[b]', 'm[c]'],
                   ['e[a]', 'e[b]', 'm[a]', 'm[b]', 'm[c]']],
 'ltl_lasso': [['m[a]', 'm[b]'], ['m[a]', 'm[b]'], ['m[a]', 'm[b]'], ['m[a]', 'm[b]']]}
EXPECTED_EXPLORE = {'bmc': ('VERIFIED', None, 42), 'induction': ('VIOLATION', 4, 43), 'ltl': ('VERIFIED', None, 4)}
EXPECTED_PACKED = {'aflow viol / explore': ('VIOLATION', 12, 1525),
 'aflow viol / explore_induction': ('VIOLATION', 12, 1525),
 'aflow viol / explore_ltl': ('VERIFIED', None, 3600),
 'aflow safe / explore': ('VERIFIED', None, 1760),
 'aflow safe / explore_induction': ('VERIFIED', None, 3520),
 'aflow safe / explore_ltl': ('VERIFIED', None, 3520),
 '64 bools (packed) / explore': ('VIOLATION', 2, 6),
 '64 bools (packed) / explore_induction': ('VIOLATION', 2, 6),
 '64 bools (packed) / explore_ltl': ('VACUOUS', None, 8),
 '65 bools (Vec fallback) / explore': ('VIOLATION', 2, 6),
 '65 bools (Vec fallback) / explore_induction': ('VIOLATION', 2, 6),
 '65 bools (Vec fallback) / explore_ltl': ('VACUOUS', None, 8)}
EXPECTED_REFINE = {'pass / stop=False': ([['DRuleInit', True],
                        ['DRuleStep(send)', True],
                        ['DRuleStep(manager_pass)', True],
                        ['DRuleStep(send_back)', True],
                        ['DRuleStep(finance_pass)', True],
                        ['DRuleStep(pay)', True],
                        ['MapTotal', True],
                        ['Init', True],
                        ['Rule', True],
                        ['Step(send)', True],
                        ['Step(manager_pass)', True],
                        ['Step(send_back)', True],
                        ['Step(finance_pass)', True],
                        ['Step(pay)', True]],
                       False),
 'pass / stop=True': ([['DRuleInit', True],
                       ['DRuleStep(send)', True],
                       ['DRuleStep(manager_pass)', True],
                       ['DRuleStep(send_back)', True],
                       ['DRuleStep(finance_pass)', True],
                       ['DRuleStep(pay)', True],
                       ['MapTotal', True],
                       ['Init', True],
                       ['Rule', True],
                       ['Step(send)', True],
                       ['Step(manager_pass)', True],
                       ['Step(send_back)', True],
                       ['Step(finance_pass)', True],
                       ['Step(pay)', True]],
                      False),
 'weaken pay guard / stop=False': ([['DRuleInit', True],
                                    ['DRuleStep(send)', True],
                                    ['DRuleStep(manager_pass)', True],
                                    ['DRuleStep(send_back)', True],
                                    ['DRuleStep(finance_pass)', True],
                                    ['DRuleStep(pay)', True],
                                    ['MapTotal', True],
                                    ['Init', True],
                                    ['Rule', True],
                                    ['Step(send)', True],
                                    ['Step(manager_pass)', True],
                                    ['Step(send_back)', True],
                                    ['Step(finance_pass)', True],
                                    ['Step(pay)', False]],
                                   False),
 'weaken pay guard / stop=True': ([['DRuleInit', True],
                                   ['DRuleStep(send)', True],
                                   ['DRuleStep(manager_pass)', True],
                                   ['DRuleStep(send_back)', True],
                                   ['DRuleStep(finance_pass)', True],
                                   ['DRuleStep(pay)', True],
                                   ['MapTotal', True],
                                   ['Init', True],
                                   ['Rule', True],
                                   ['Step(send)', True],
                                   ['Step(manager_pass)', True],
                                   ['Step(send_back)', True],
                                   ['Step(finance_pass)', True],
                                   ['Step(pay)', False]],
                                  False),
 'drop rule / stop=False': ([['DRuleInit', True],
                             ['DRuleStep(send)', True],
                             ['DRuleStep(manager_pass)', True],
                             ['DRuleStep(send_back)', True],
                             ['DRuleStep(finance_pass)', True],
                             ['DRuleStep(pay)', True],
                             ['MapTotal', True],
                             ['Init', True],
                             ['Rule', False],
                             ['Step(send)', True],
                             ['Step(manager_pass)', True],
                             ['Step(send_back)', True],
                             ['Step(finance_pass)', True],
                             ['Step(pay)', True]],
                            False),
 'drop rule / stop=True': ([['DRuleInit', True],
                            ['DRuleStep(send)', True],
                            ['DRuleStep(manager_pass)', True],
                            ['DRuleStep(send_back)', True],
                            ['DRuleStep(finance_pass)', True],
                            ['DRuleStep(pay)', True],
                            ['MapTotal', True],
                            ['Init', True],
                            ['Rule', False]],
                           False),
 'enum gap / stop=False': ([['DRuleInit', True],
                            ['DRuleStep(send)', True],
                            ['DRuleStep(manager_pass)', True],
                            ['DRuleStep(send_back)', True],
                            ['DRuleStep(finance_pass)', True],
                            ['DRuleStep(pay)', True],
                            ['MapTotal', False]],
                           False),
 'enum gap / stop=True': ([['DRuleInit', True],
                           ['DRuleStep(send)', True],
                           ['DRuleStep(manager_pass)', True],
                           ['DRuleStep(send_back)', True],
                           ['DRuleStep(finance_pass)', True],
                           ['DRuleStep(pay)', True],
                           ['MapTotal', False]],
                          False),
 'bad drule init / stop=False': ([['DRuleInit', False]], False),
 'bad drule init / stop=True': ([['DRuleInit', False]], False),
 'vacuous design / stop=False': ([['DRuleInit', True]], True),
 'vacuous design / stop=True': ([['DRuleInit', True]], True)}
EXPECTED_STRUCTURE = {0: ['FAIL',
     1,
     ['[structure] Spec: <REPO>/examples/declarative/peterson_safety.dsl (domain: '
      'peterson_dsl, 1-step DRAT TV: PASS)',
      '[structure] coverage: COVERED (1-state DRAT-certified); 0 reachable deadlocks (10 state(s) explored)',
      '[structure] determinism: CONFLICTS/NON-DETERMINISM FOUND (0 non-deterministic, 9 conflict(s)) (actions=6, '
      'disjoint=6, confluent_overlap=0, conflicts=9)',
      '  action p0_req: DETERMINISTIC (DRAT-certified)',
      '  action p0_enter: DETERMINISTIC (DRAT-certified)',
      '  action p0_exit: DETERMINISTIC (DRAT-certified)',
      '  action p1_req: DETERMINISTIC (DRAT-certified)',
      '  action p1_enter: DETERMINISTIC (DRAT-certified)',
      '  action p1_exit: DETERMINISTIC (DRAT-certified)',
      '  pair (p0_req, p0_enter): DISJOINT (DRAT-certified)',
      '  pair (p0_req, p0_exit): DISJOINT (DRAT-certified)',
      '  pair (p0_req, p1_req): CONFLICT (witness s0 [<R>] = {<S>}: p0_req -> {<S>}, p1_req -> {<S>})',
      '  pair (p0_req, p1_enter): CONFLICT (witness s0 [<R>] = {<S>}: p0_req -> {<S>}, p1_enter -> {<S>})',
      '  pair (p0_req, p1_exit): CONFLICT (witness s0 [<R>] = {<S>}: p0_req -> {<S>}, p1_exit -> {<S>})',
      '  pair (p0_enter, p0_exit): DISJOINT (DRAT-certified)',
      '  pair (p0_enter, p1_req): CONFLICT (witness s0 [<R>] = {<S>}: p0_enter -> {<S>}, p1_req -> {<S>})',
      '  pair (p0_enter, p1_enter): CONFLICT (witness s0 [<R>] = {<S>}: p0_enter -> {<S>}, p1_enter -> {<S>})',
      '  pair (p0_enter, p1_exit): CONFLICT (witness s0 [<R>] = {<S>}: p0_enter -> {<S>}, p1_exit -> {<S>})',
      '  pair (p0_exit, p1_req): CONFLICT (witness s0 [<R>] = {<S>}: p0_exit -> {<S>}, p1_req -> {<S>})',
      '  pair (p0_exit, p1_enter): CONFLICT (witness s0 [<R>] = {<S>}: p0_exit -> {<S>}, p1_enter -> {<S>})',
      '  pair (p0_exit, p1_exit): CONFLICT (witness s0 [<R>] = {<S>}: p0_exit -> {<S>}, p1_exit -> {<S>})',
      '  pair (p1_req, p1_enter): DISJOINT (DRAT-certified)',
      '  pair (p1_req, p1_exit): DISJOINT (DRAT-certified)',
      '  pair (p1_enter, p1_exit): DISJOINT (DRAT-certified)',
      '[structure] idempotence: ALL IDEMPOTENT (stutter=0, dedup_guarded=6, non_idempotent=0)',
      '  action p0_req: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action p0_enter: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action p0_exit: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action p1_req: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action p1_enter: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action p1_exit: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '[structure] commutativity: 1 NON-COMMUTATIVE (commutes=4, diamond_safe=10, non_commutative=1)',
      '  pair (p0_req, p0_enter): DIAMOND-SAFE (order-dependent enablement: p0_req;p0_enter enabled while '
      'p0_enter;p0_req blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p0_req, p0_exit): DIAMOND-SAFE (order-dependent enablement: p0_exit;p0_req enabled while '
      'p0_req;p0_exit blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p0_req, p1_req): NON-COMMUTATIVE (divergent state: witness s0 [<R>] = {<S>}: p0_req;p1_req -> {<S>} '
      '-> {<S>} vs p1_req;p0_req -> {<S>} -> {<S>})',
      '  pair (p0_req, p1_enter): DIAMOND-SAFE (order-dependent enablement: p0_req;p1_enter enabled while '
      'p1_enter;p0_req blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p0_req, p1_exit): COMMUTES (diamond + universal enablement, DRAT-certified)',
      '  pair (p0_enter, p0_exit): DIAMOND-SAFE (order-dependent enablement: p0_enter;p0_exit enabled while '
      'p0_exit;p0_enter blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p0_enter, p1_req): DIAMOND-SAFE (order-dependent enablement: p1_req;p0_enter enabled while '
      'p0_enter;p1_req blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p0_enter, p1_enter): COMMUTES (diamond + universal enablement, DRAT-certified)',
      '  pair (p0_enter, p1_exit): DIAMOND-SAFE (order-dependent enablement: p1_exit;p0_enter enabled while '
      'p0_enter;p1_exit blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p0_exit, p1_req): COMMUTES (diamond + universal enablement, DRAT-certified)',
      '  pair (p0_exit, p1_enter): DIAMOND-SAFE (order-dependent enablement: p0_exit;p1_enter enabled while '
      'p1_enter;p0_exit blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p0_exit, p1_exit): COMMUTES (diamond + universal enablement, DRAT-certified)',
      '  pair (p1_req, p1_enter): DIAMOND-SAFE (order-dependent enablement: p1_req;p1_enter enabled while '
      'p1_enter;p1_req blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p1_req, p1_exit): DIAMOND-SAFE (order-dependent enablement: p1_exit;p1_req enabled while '
      'p1_req;p1_exit blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (p1_enter, p1_exit): DIAMOND-SAFE (order-dependent enablement: p1_enter;p1_exit enabled while '
      'p1_exit;p1_enter blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '[structure] scc: reachable_states=10, scc_count=1, bottom_sccs=1, deadlocks=0, trap_sccs=0',
      '  absorbing ergodic bottom SCC (10 states, contains initial states)',
      "[structure] symmetry: ASYMMETRIC: pc0:pc1,flag0:flag1 (component Trans: s = {<S>} -> s' = {<S>}, sigma(s) = "
      "{<S>} -> sigma(s') = {<S>})",
      '[structure] Result: FAIL']],
 1: ['FAIL',
     1,
     ['[structure] Spec: <TMP>/multi.xry',
      '[structure] coverage: COVERED (1-state DRAT-certified); 0 reachable deadlocks (5 state(s) explored)',
      '[structure] determinism: CONFLICTS/NON-DETERMINISM FOUND (0 non-deterministic, 1 conflict(s)) (actions=4, '
      'disjoint=5, confluent_overlap=0, conflicts=1)',
      '  action step_a: DETERMINISTIC (DRAT-certified)',
      '  action step_b: DETERMINISTIC (DRAT-certified)',
      '  action loop1: DETERMINISTIC (DRAT-certified)',
      '  action loop2: DETERMINISTIC (DRAT-certified)',
      '  pair (step_a, step_b): CONFLICT (witness s0 [<R>] = {<S>}: step_a -> {<S>}, step_b -> {<S>})',
      '  pair (step_a, loop1): DISJOINT (DRAT-certified)',
      '  pair (step_a, loop2): DISJOINT (DRAT-certified)',
      '  pair (step_b, loop1): DISJOINT (DRAT-certified)',
      '  pair (step_b, loop2): DISJOINT (DRAT-certified)',
      '  pair (loop1, loop2): DISJOINT (DRAT-certified)',
      '[structure] idempotence: ALL IDEMPOTENT (stutter=0, dedup_guarded=4, non_idempotent=0)',
      '  action step_a: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action step_b: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action loop1: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action loop2: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '[structure] commutativity: DIAMOND-SAFE (order-dependent enablement) (commutes=3, diamond_safe=3, '
      'non_commutative=0)',
      '  pair (step_a, step_b): COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, '
      'DRAT-certified)',
      '  pair (step_a, loop1): DIAMOND-SAFE (order-dependent enablement: step_a;loop1 enabled while loop1;step_a '
      'blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (step_a, loop2): COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, '
      'DRAT-certified)',
      '  pair (step_b, loop1): DIAMOND-SAFE (order-dependent enablement: step_b;loop1 enabled while loop1;step_b '
      'blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (step_b, loop2): COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, '
      'DRAT-certified)',
      '  pair (loop1, loop2): DIAMOND-SAFE (order-dependent enablement: loop1;loop2 enabled while loop2;loop1 '
      'blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '[structure] scc: reachable_states=5, scc_count=3, bottom_sccs=2, deadlocks=0, trap_sccs=2',
      '  TRAP SCC (2-state absorbing livelock cycle): [{<S>}, {<S>}]',
      '  TRAP SCC (2-state absorbing livelock cycle): [{<S>}, {<S>}]',
      '[structure] conserve: VIOLATION (conserve): c (action step_a: 0 -> 1; s0 = {<S>}, s1 = {<S>})',
      '[structure] monotone: MONOTONE (>=): c (1-step inductive DRAT)',
      '[structure] Result: FAIL']],
 2: ['FAIL',
     1,
     ['[structure] Spec: <TMP>/multi.xry',
      '[structure] coverage: COVERED (1-state DRAT-certified); deadlock search TRUNCATED at --max-states=2 (0 '
      'deadlocks in explored prefix; incomplete)',
      '[structure] determinism: CONFLICTS/NON-DETERMINISM FOUND (0 non-deterministic, 1 conflict(s)) (actions=4, '
      'disjoint=5, confluent_overlap=0, conflicts=1)',
      '  action step_a: DETERMINISTIC (DRAT-certified)',
      '  action step_b: DETERMINISTIC (DRAT-certified)',
      '  action loop1: DETERMINISTIC (DRAT-certified)',
      '  action loop2: DETERMINISTIC (DRAT-certified)',
      '  pair (step_a, step_b): CONFLICT (witness s0 [<R>] = {<S>}: step_a -> {<S>}, step_b -> {<S>})',
      '  pair (step_a, loop1): DISJOINT (DRAT-certified)',
      '  pair (step_a, loop2): DISJOINT (DRAT-certified)',
      '  pair (step_b, loop1): DISJOINT (DRAT-certified)',
      '  pair (step_b, loop2): DISJOINT (DRAT-certified)',
      '  pair (loop1, loop2): DISJOINT (DRAT-certified)',
      '[structure] idempotence: ALL IDEMPOTENT (stutter=0, dedup_guarded=4, non_idempotent=0)',
      '  action step_a: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action step_b: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action loop1: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action loop2: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '[structure] commutativity: DIAMOND-SAFE (order-dependent enablement) (commutes=3, diamond_safe=3, '
      'non_commutative=0)',
      '  pair (step_a, step_b): COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, '
      'DRAT-certified)',
      '  pair (step_a, loop1): DIAMOND-SAFE (order-dependent enablement: step_a;loop1 enabled while loop1;step_a '
      'blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (step_a, loop2): COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, '
      'DRAT-certified)',
      '  pair (step_b, loop1): DIAMOND-SAFE (order-dependent enablement: step_b;loop1 enabled while loop1;step_b '
      'blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '  pair (step_b, loop2): COMMUTES (diamond + universal enablement; vacuously empty 2-step composition, '
      'DRAT-certified)',
      '  pair (loop1, loop2): DIAMOND-SAFE (order-dependent enablement: loop1;loop2 enabled while loop2;loop1 '
      'blocked at witness s0 [<R>] = {<S>}; never diverges when both run, DRAT-certified)',
      '[structure] scc: reachable_states=2 (TRUNCATED at --max-states=2), partial_scc_count=2, deadlocks_in_prefix=0 '
      '(incomplete)',
      '[structure] Result: FAIL']],
 3: ['PASS',
     0,
     ['[structure] Spec: <TMP>/nd_dl.xry',
      '[structure] coverage: HOLE (witness s0 [<R>] = {<S>}); REACHABLE DEADLOCK (1 state(s); first witness = {<S>})',
      '[structure] determinism: CONFLICTS/NON-DETERMINISM FOUND (0 non-deterministic, 1 conflict(s)) (actions=2, '
      'disjoint=0, confluent_overlap=0, conflicts=1)',
      '  action nd_a: DETERMINISTIC (DRAT-certified)',
      '  action set_b: DETERMINISTIC (DRAT-certified)',
      '  pair (nd_a, set_b): CONFLICT (witness s0 [<R>] = {<S>}: nd_a -> {<S>}, set_b -> {<S>})',
      '[structure] idempotence: ALL IDEMPOTENT (stutter=0, dedup_guarded=2, non_idempotent=0)',
      '  action nd_a: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '  action set_b: IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)',
      '[structure] commutativity: ALL COMMUTE (commutes=1, diamond_safe=0, non_commutative=0)',
      '  pair (nd_a, set_b): COMMUTES (diamond + universal enablement, DRAT-certified)',
      '[structure] scc: reachable_states=4, scc_count=4, bottom_sccs=1, deadlocks=1, trap_sccs=1',
      '  DEADLOCK state: {<S>}',
      '  TRAP SCC (1-state non-terminal deadlock): [{<S>}]',
      '[structure] Result: PASS']]}
EXPECTED_REFINE_PHASES = {'rank_conv / stop=False': [['DRuleInit', True, None, False],
                            ['DRuleStep(dec)', True, None, False],
                            ['DRuleStep(finish)', True, None, False],
                            ['MapTotal', True, None, False],
                            ['Init', True, None, False],
                            ['Rule', True, None, False],
                            ['Step(dec)', True, None, False],
                            ['Step(finish)', True, None, False],
                            ['RankNonNeg', True, None, False],
                            ['StutterDecreases(dec)', True, None, False],
                            ['StutterDecreases(finish)', True, None, False],
                            ['DeadlockFree', False, None, False]],
 'rank_conv / stop=True': [['DRuleInit', True, None, False],
                           ['DRuleStep(dec)', True, None, False],
                           ['DRuleStep(finish)', True, None, False],
                           ['MapTotal', True, None, False],
                           ['Init', True, None, False],
                           ['Rule', True, None, False],
                           ['Step(dec)', True, None, False],
                           ['Step(finish)', True, None, False],
                           ['RankNonNeg', True, None, False],
                           ['StutterDecreases(dec)', True, None, False],
                           ['StutterDecreases(finish)', True, None, False],
                           ['DeadlockFree', False, None, False]],
 'rank_spin / stop=False': [['DRuleInit', True, None, False],
                            ['DRuleStep(dec)', True, None, False],
                            ['DRuleStep(finish)', True, None, False],
                            ['MapTotal', True, None, False],
                            ['Init', True, None, False],
                            ['Rule', True, None, False],
                            ['Step(dec)', True, None, False],
                            ['Step(finish)', True, None, False],
                            ['RankNonNeg', True, None, False],
                            ['StutterDecreases(dec)', False, '<model>', False],
                            ['StutterDecreases(finish)', True, None, False]],
 'rank_spin / stop=True': [['DRuleInit', True, None, False],
                           ['DRuleStep(dec)', True, None, False],
                           ['DRuleStep(finish)', True, None, False],
                           ['MapTotal', True, None, False],
                           ['Init', True, None, False],
                           ['Rule', True, None, False],
                           ['Step(dec)', True, None, False],
                           ['Step(finish)', True, None, False],
                           ['RankNonNeg', True, None, False],
                           ['StutterDecreases(dec)', False, '<model>', False]],
 'rank_neg / stop=False': [['DRuleInit', True, None, False],
                           ['DRuleStep(dec)', True, None, False],
                           ['DRuleStep(finish)', True, None, False],
                           ['MapTotal', True, None, False],
                           ['Init', True, None, False],
                           ['Rule', True, None, False],
                           ['Step(dec)', True, None, False],
                           ['Step(finish)', True, None, False],
                           ['RankNonNeg', False, '<model>', False],
                           ['StutterDecreases(dec)', True, None, False],
                           ['StutterDecreases(finish)', True, None, False]],
 'rank_neg / stop=True': [['DRuleInit', True, None, False],
                          ['DRuleStep(dec)', True, None, False],
                          ['DRuleStep(finish)', True, None, False],
                          ['MapTotal', True, None, False],
                          ['Init', True, None, False],
                          ['Rule', True, None, False],
                          ['Step(dec)', True, None, False],
                          ['Step(finish)', True, None, False],
                          ['RankNonNeg', False, '<model>', False]],
 'rank_multivar / stop=False': [['DRuleInit', True, None, False],
                                ['DRuleStep(dec_a)', True, None, False],
                                ['DRuleStep(dec_b)', True, None, False],
                                ['DRuleStep(finish)', True, None, False],
                                ['MapTotal', True, None, False],
                                ['Init', True, None, False],
                                ['Rule', True, None, False],
                                ['Step(dec_a)', True, None, False],
                                ['Step(dec_b)', True, None, False],
                                ['Step(finish)', True, None, False],
                                ['RankNonNeg', True, None, False],
                                ['StutterDecreases(dec_a)', True, None, False],
                                ['StutterDecreases(dec_b)', True, None, False],
                                ['StutterDecreases(finish)', True, None, False],
                                ['DeadlockFree', True, None, False]],
 'rank_multivar / stop=True': [['DRuleInit', True, None, False],
                               ['DRuleStep(dec_a)', True, None, False],
                               ['DRuleStep(dec_b)', True, None, False],
                               ['DRuleStep(finish)', True, None, False],
                               ['MapTotal', True, None, False],
                               ['Init', True, None, False],
                               ['Rule', True, None, False],
                               ['Step(dec_a)', True, None, False],
                               ['Step(dec_b)', True, None, False],
                               ['Step(finish)', True, None, False],
                               ['RankNonNeg', True, None, False],
                               ['StutterDecreases(dec_a)', True, None, False],
                               ['StutterDecreases(dec_b)', True, None, False],
                               ['StutterDecreases(finish)', True, None, False],
                               ['DeadlockFree', True, None, False]],
 'liveness_ok / stop=False': [['DRuleInit', True, None, False],
                              ['DRuleStep(spin)', True, None, False],
                              ['DRuleStep(go)', True, None, False],
                              ['DRuleStep(done_stay)', True, None, False],
                              ['MapTotal', True, None, False],
                              ['Init', True, None, False],
                              ['Rule', True, None, False],
                              ['Step(spin)', True, None, False],
                              ['Step(go)', True, None, False],
                              ['Step(done_stay)', True, None, False],
                              ['DeadlockFree', True, None, False],
                              ['Liveness', True, None, False]],
 'liveness_ok / stop=True': [['DRuleInit', True, None, False],
                             ['DRuleStep(spin)', True, None, False],
                             ['DRuleStep(go)', True, None, False],
                             ['DRuleStep(done_stay)', True, None, False],
                             ['MapTotal', True, None, False],
                             ['Init', True, None, False],
                             ['Rule', True, None, False],
                             ['Step(spin)', True, None, False],
                             ['Step(go)', True, None, False],
                             ['Step(done_stay)', True, None, False],
                             ['DeadlockFree', True, None, False],
                             ['Liveness', True, None, False]],
 'liveness_bad / stop=False': [['DRuleInit', True, None, False],
                               ['DRuleStep(spin)', True, None, False],
                               ['DRuleStep(go)', True, None, False],
                               ['DRuleStep(done_stay)', True, None, False],
                               ['MapTotal', True, None, False],
                               ['Init', True, None, False],
                               ['Rule', True, None, False],
                               ['Step(spin)', True, None, False],
                               ['Step(go)', True, None, False],
                               ['Step(done_stay)', True, None, False],
                               ['DeadlockFree', True, None, False],
                               ['Liveness', False, None, True]],
 'liveness_bad / stop=True': [['DRuleInit', True, None, False],
                              ['DRuleStep(spin)', True, None, False],
                              ['DRuleStep(go)', True, None, False],
                              ['DRuleStep(done_stay)', True, None, False],
                              ['MapTotal', True, None, False],
                              ['Init', True, None, False],
                              ['Rule', True, None, False],
                              ['Step(spin)', True, None, False],
                              ['Step(go)', True, None, False],
                              ['Step(done_stay)', True, None, False],
                              ['DeadlockFree', True, None, False],
                              ['Liveness', False, None, True]]}
EXPECTED_TV_OBLIGATIONS = ['Init',
 'Assume',
 'Trans(p0_req)',
 'Trans(p0_enter)',
 'Trans(p0_exit)',
 'Trans(p1_req)',
 'Trans(p1_enter)',
 'Trans(p1_exit)',
 'Trans(p0_stay)',
 'Trans(p1_stay)',
 'AlwaysEventually(0).trigger',
 'AlwaysEventually(0).goal',
 'AlwaysEventually(1).trigger',
 'AlwaysEventually(1).goal',
 'Justice(0)',
 'Justice(1)',
 'Justice(2)',
 'Justice(3)']

@requires_rust_forge
class RustForgeContractTest(unittest.TestCase):
    def test_protocol_and_fail_closed_missing_binary(self) -> None:
        bin_p = rust_bridge.resolve_forge_bin()
        proc = subprocess.run([str(bin_p), "--protocol"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, rust_bridge.FORGE_PROTOCOL + "\n")

        old_forge = os.environ.get("XIRYU_FORGE")
        try:
            os.environ["XIRYU_FORGE"] = str(Path(tempfile.gettempdir()) / "nonexistent-xiryu-forge-bin")
            with self.assertRaises(ToolNotFoundError):
                rust_bridge.active_forge_bin()
        finally:
            for k, v in (("XIRYU_FORGE", old_forge),):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


@requires_cadical
@requires_kernel
@requires_rust_forge
class VerifyAndTVTest(unittest.TestCase):
    def test_kernel_confirmation_for_core_structure_and_translation_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kernel = make_python_exe(
                Path(td), "kernel",
                "import os, sys\n"
                "if sys.argv[1:] == ['--protocol']:\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "sys.stdin.buffer.read()\n"
                "sys.stdout.write(os.environ['KERNEL_OUTPUT'])\n"
                "sys.exit(int(os.environ['KERNEL_EXIT']))\n",
            )
            spec = Path(td) / "safe.xry"
            spec.write_text("mode bmc\nsteps 1\nvar a\ninit not a\naction stay: true => (next.a <-> a)\nforbid a\n", encoding="utf-8")
            for mode in ("native",):
                if True:
                    for output, code, accepted in (
                        ("VERIFIED\n", 0, True),
                        ("log\n  VERIFIED (UNSAT)  \r\nend\n", 0, True),
                        ("", 0, False),
                        ("NOT VERIFIED\n", 0, False),
                        ("VERIFIED\n", 1, False),
                    ):
                        env = dict(os.environ, XIRYU_KERNEL=str(kernel), KERNEL_OUTPUT=output, KERNEL_EXIT=str(code))
                        with self.subTest(mode=mode, output=output, code=code, command="structure"):
                            p = run_native("structure", str(spec), "--checks", "determinism", env=env)
                            self.assertEqual(p.returncode, 0 if accepted else 4, p.stdout + p.stderr)
                            self.assertIn("Result: PASS" if accepted else "Result: REJECTED", p.stdout)
                        for args, rejected in (
                            ([str(spec)], 4),
                            (["--domain", "cluster", "examples/infra/rolling_deploy_safe.dsl"], 2),
                        ):
                            with self.subTest(mode=mode, output=output, code=code, args=args):
                                p = run_native("check", *args, env=env)
                                self.assertEqual(p.returncode, 0 if accepted else rejected, p.stdout + p.stderr)
                                self.assertEqual("Result: VERIFIED" in p.stdout, accepted, p.stdout + p.stderr)
                                if not accepted and rejected == 4:
                                    self.assertIn("Result: REJECTED", p.stdout)
                                if not accepted and rejected == 2:
                                    self.assertIn("Init", p.stdout + p.stderr)

    def test_native_check_across_all_modes_and_outcomes(self) -> None:
        """Was the Python/Rust `verify_spec` parity: the native `xiryu check` result (exit code, Result and
        Detail lines, trace length and loop start) on each mode and
        outcome, as both backends gave it."""
        cases = [
            ("bmc_verified", "mode bmc\nsteps 3\nvar a\ninit not a\ntrans next.a == a\nforbid a\n"),
            (
                "bmc_shortest_violation",
                "mode bmc\nsteps 4\nenum s = idle | step1 | step2 | bad\n"
                "init s == idle\n"
                "trans (s == idle -> next.s == step1) and (s == step1 -> next.s == step2) "
                "and (s == step2 -> next.s == bad) and (s == bad -> next.s == bad)\n"
                "forbid s == bad\n",
            ),
            ("vacuous_init", "mode bmc\nsteps 2\nvar a\ninit a\nrule not a\ntrans next.a == a\nforbid a\n"),
            ("induction_verified", EXAMPLES / "poc_retry" / "retry_limit.xry"),
            (
                "induction_inconclusive",
                "mode induction\nsteps 1\nvar lock\nvar bad_flag\ninit not lock and not bad_flag\n"
                "trans (not lock -> next.lock and next.bad_flag == bad_flag) and (lock -> next.lock and next.bad_flag)\n"
                "forbid bad_flag\n",
            ),
            ("ltl_complete_verified", EXAMPLES / "poc_peterson" / "peterson_liveness.xry"),
            ("ltl_violation_lasso", EXAMPLES / "poc_ltl" / "liveness_approval.xry"),
            ("ltl_vacuous_fair_run", "mode ltl\nsteps 2\nvar a\ninit not a\ntrans not next.a\nfair a\neventually a\n"),
        ]
        with tempfile.TemporaryDirectory() as td:
            for label, spec in cases:
                with self.subTest(case=label):
                    if isinstance(spec, str):
                        path = Path(td) / f"{label}.xry"
                        path.write_text(spec, encoding="utf-8")
                    else:
                        path = spec
                    p = run_native("check", "--full-trace", str(path))
                    lines = p.stdout.splitlines()
                    steps = [ln.strip() for ln in lines if ln.lstrip().removeprefix("[LOOP START]").lstrip().startswith("Step ")]
                    loop = next((i for i, ln in enumerate(steps) if ln.startswith("[LOOP START]")), None)
                    # The loop start of a lasso is the solver's choice (seen to move under `--phase=0`), its presence is not.
                    got = [p.returncode, result_line(p.stdout), result_line(p.stdout, "[xiryu] Detail: "), len(steps),
                           loop is not None]
                    self.assertEqual(got, EXPECTED_NATIVE_CHECK[label], p.stdout + p.stderr)

    def test_map_specs_cross_the_protocol_with_internal_names(self) -> None:
        """Issue #119: decl / action names of map specs are internal (`@1.2`, `@a3.0`); the worker accepts them
        and keys traces by them unchanged (no protocol change); `public_trace()` renames them afterwards."""
        cases = {
            "bmc_violation": (
                "mode bmc\nsteps 3\nvar g\nmap st : a | b -> idle | busy = idle\nmap n : -1..1 -> 0..3 = 0\n"
                "set s : 0..2 = {1}\naction go(k in st): st[k] == idle => next.st[k] == busy and next.n[0] == n[0] + 1\n"
                "action add(i in s): not s[i] => next.s[i]\nforbid st[a] == busy and st[b] == busy and s[0]\n"
            ),
            "induction_cti": (
                "mode induction\nsteps 1\nmap m : a | b | c -> bool = false\nmap e : a | b -> x | y = x\n"
                "action ab: m[a] => next.m[b] and next.e[b] == y\naction bc: m[b] => next.m[c]\nforbid m[c]\n"
            ),
            "ltl_lasso": (
                "mode ltl\nsteps 3\nmap m : a | b -> bool = false\n"
                "action flip(k in m): true => (next.m[k] <-> not m[k])\neventually m[a] and m[b]\n"
            ),
        }
        for label, text in cases.items():
            with self.subTest(case=label):
                seq_before = rust_bridge._REQ_SEQ
                rs_res = verify_text(text)
                self.assertGreater(rust_bridge._REQ_SEQ, seq_before)
                # Whether the run is a lasso is pinned; where its loop starts is the solver's choice.
                self.assertEqual((rs_res.status, rs_res.phase, rs_res.detail, rs_res.loop_start is not None),
                                 EXPECTED_MAP_VERIFY[label])
                if rs_res.loop_start is not None:
                    self.assertIn(rs_res.loop_start, range(len(rs_res.trace)))
                self.assertIn(rs_res.status, ("VIOLATION", "INCONCLUSIVE"))
                spec = bc.parse_spec(text)
                internal = [d.name for d in spec.decls]
                self.assertTrue(any(n.startswith("@") for n in internal))
                self.assertEqual([list(st) for st in rs_res.trace], [internal] * len(rs_res.trace))
                # The values are the solver's model; the public names and the trace length are not.
                self.assertEqual([sorted(st) for st in rs_res.public_trace()], EXPECTED_MAP_PUBLIC_TRACE[label])
                self.assertFalse(any(k.startswith("@") for st in rs_res.public_trace() for k in st))

    def test_tv_pass_fail_and_ltl_fairness(self) -> None:
        # 1. Declarative LTL complete spec (Peterson) TV PASS
        schema = dd.load_declarative_schema(EXAMPLES / "declarative" / "peterson_dsl.toml")
        dsl_text = (EXAMPLES / "declarative" / "peterson_liveness.dsl").read_text(encoding="utf-8")
        decl = dd.parse_declarative_spec(
            schema,
            dsl_text,
            base_dir=EXAMPLES / "declarative",
            source_name=str(EXAMPLES / "declarative" / "peterson_liveness.dsl"),
        )
        xry_text = dd.emit_xry(decl)
        sem = domain_tv.parse_semantics(json.loads(json.dumps(dd.build_semantics(decl))))
        spec = bc.parse_spec(xry_text)

        rs_tv = domain_tv.validate_translation(sem, spec)
        self.assertEqual(rs_tv.status, domain_tv.TV_PASS)
        self.assertEqual([o.name for o in rs_tv.obligations], EXPECTED_TV_OBLIGATIONS)

        # 2. Intentional mismatch -> TV FAIL with valid witness on both backends
        bad_spec = bc.parse_spec(xry_text.replace("turn == 0", "turn == 1", 1))
        rs_fail = domain_tv.validate_translation(sem, bad_spec)
        self.assertEqual(rs_fail.status, domain_tv.TV_FAIL)
        self.assertIn("sides differ", rs_fail.reason)


@requires_rust_forge
class ExplicitExploreTest(unittest.TestCase):
    def test_explore_bmc_induction_ltl_and_budgets(self) -> None:
        # 1. Safety BFS + Induction BFS + ExploreBudget
        vars_ = [{"name": f"f{i}", "kind": "bool"} for i in range(6)] + [
            {"name": "c", "kind": "int", "values": [0, 1, 2, 3]}
        ]
        init = ["and"] + [["cur", f"f{i}", False] for i in range(6)] + [["cur", "c", 0]]
        trans = []
        for i in range(6):
            unch = [
                [
                    "or",
                    ["and", ["cur", f"f{j}", False], ["next", f"f{j}", False]],
                    ["and", ["cur", f"f{j}", True], ["next", f"f{j}", True]],
                ]
                for j in range(6)
                if j != i
            ]
            unch_c = [["or"] + [["and", ["cur", "c", v], ["next", "c", v]] for v in range(4)]]
            rel = ["and", ["cur", f"f{i}", False], ["next", f"f{i}", True]] + unch + unch_c
            trans.append({"name": f"set_{i}", "rel": rel})

        sem_safe = domain_tv.parse_semantics({
            "mode": "bmc",
            "horizon": 3,
            "vars": vars_,
            "init": init,
            "assume": True,
            "bad": ["and", ["cur", "f0", True], ["cur", "f1", True], ["cur", "f2", True], ["cur", "f3", True]],
            "transitions": trans,
        })
        rs_bmc = domain_tv.explore(sem_safe)
        rs_ind = domain_tv.explore_induction(sem_safe)
        self.assertEqual((rs_bmc.status, rs_bmc.depth, rs_bmc.states), EXPECTED_EXPLORE["bmc"])
        self.assertEqual((rs_ind.status, rs_ind.depth, rs_ind.states), EXPECTED_EXPLORE["induction"])
        self.assertEqual(rs_bmc.status, "VERIFIED")
        self.assertEqual((rs_ind.status, rs_ind.depth), ("VIOLATION", 4))

        # State cap budget & expired deadline
        with _backend("rust"):
            with self.assertRaises(domain_tv.ExploreBudget):
                domain_tv.explore(sem_safe, max_states=5)
            with self.assertRaises(domain_tv.ExploreBudget):
                domain_tv.explore(sem_safe, deadline=time.monotonic() - 1.0)

        # 2. Fair-SCC LTL with both Justice and Compassion pruning
        sem_ltl = domain_tv.parse_semantics({
            "mode": "ltl_complete",
            "horizon": 4,
            "vars": [
                {"name": "phase", "kind": "enum", "values": ["wait", "try", "done"]},
                {"name": "grant", "kind": "bool"},
            ],
            "init": ["and", ["cur", "phase", "wait"], ["cur", "grant", False]],
            "assume": True,
            "bad": False,
            "transitions": [
                {
                    "name": "spin",
                    "rel": ["and", ["cur", "phase", "wait"], ["next", "phase", "wait"], ["next", "grant", False]],
                },
                {
                    "name": "ask",
                    "rel": ["and", ["cur", "phase", "wait"], ["next", "phase", "try"], ["next", "grant", True]],
                },
                {
                    "name": "finish",
                    "rel": ["and", ["cur", "phase", "try"], ["cur", "grant", True], ["next", "phase", "done"], ["next", "grant", True]],
                },
                {
                    "name": "stay_done",
                    "rel": ["and", ["cur", "phase", "done"], ["next", "phase", "done"], ["next", "grant", False]],
                },
            ],
            "eventuallies": [["cur", "phase", "done"]],
            "always_eventuallies": [],
            "justices": [["or", ["cur", "phase", "done"], ["action", "ask"]]],
            "compassions": [[["cur", "grant", True], ["action", "finish"]]],
        })
        rs_ltl = domain_tv.explore_ltl(sem_ltl)
        self.assertEqual((rs_ltl.status, rs_ltl.depth, rs_ltl.states), EXPECTED_EXPLORE["ltl"])
        self.assertEqual(rs_ltl.status, "VERIFIED")

    def test_packed_states_on_aflow_and_past_64_bits(self) -> None:
        # Issue #52: Rust packs a state into one u64 when the value fields fit and keeps
        # Vec<usize> otherwise. Both readings must give Python's verdict, depth and state count
        # (the count at a violation depends on the successor order), on both sides of 64 bits.
        ref = domain_engine._load_module(REPO / "domains/approval_flow/reference.py", "_parity52_ref")

        def aflow(viol: bool) -> str:
            # tests/test_domain_tv.py::_large_spec shape with 3 flags (fin reachable at depth 12 if `viol`).
            lines = ["horizon 12", "states s0, s1, s2, s3, sink", "initial s0", "roles r, auditor",
                     "flags f0, f1, f2", "counter c0 10", "counter c1 10"]
            for i in range(4):
                lines.append(f"transition mv{i}: s{i} -> s{(i + 1) % 4} by r")
                for j in range(3):
                    lines.append(f"transition st{i}_{j}: s{i} -> s{i} by r set f{j}")
                    lines.append(f"transition cl{i}_{j}: s{i} -> s{i} by r clear f{j}")
                for j in range(2):
                    lines.append(f"transition in{i}_{j}: s{i} -> s{i} by r inc c{j}")
                    lines.append(f"transition rs{i}_{j}: s{i} -> s{i} by r reset c{j}")
            lines.append("transition fin: s3 -> sink by auditor when c0 == 8")
            if not viol:
                lines.append("deny auditor fin")
            lines += ["assume c1 <= 9", "forbid_state sink", "forbid_flag f0 when f1 and c0 == 10 and c1 >= 10"]
            return "\n".join(lines) + "\n"

        def bools(n: int) -> domain_tv.BSemantics:
            # n bools; only b0, b_{n-2}, b_{n-1} can be set; bad = b_{n-1} and b0.
            def frame(j: int) -> list:
                return ["or", ["and", ["cur", f"b{j}", False], ["next", f"b{j}", False]],
                        ["and", ["cur", f"b{j}", True], ["next", f"b{j}", True]]]
            movers = (0, n - 2, n - 1)
            trans = [{"name": f"set{i}", "rel": ["and", ["cur", f"b{i}", False], ["next", f"b{i}", True]]
                      + [frame(j) for j in range(n) if j != i]} for i in movers]
            return domain_tv.parse_semantics({
                "mode": "bmc", "horizon": 3,
                "vars": [{"name": f"b{i}", "kind": "bool"} for i in range(n)],
                "init": ["and"] + [["cur", f"b{i}", False] for i in range(n)],
                "assume": True, "bad": ["and", ["cur", f"b{n - 1}", True], ["cur", "b0", True]],
                "transitions": trans,
            })

        cases = [
            ("aflow viol", domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(aflow(True)))))),
            ("aflow safe", domain_tv.parse_semantics(json.loads(json.dumps(ref.semantics(aflow(False)))))),
            ("64 bools (packed)", bools(64)),
            ("65 bools (Vec fallback)", bools(65)),
        ]
        got: dict[tuple[str, str], tuple] = {}
        for label, sem in cases:
            for fn in (domain_tv.explore, domain_tv.explore_induction, domain_tv.explore_ltl):
                rs = fn(sem)
                key = (label, fn.__name__)
                got[key] = (rs.status, rs.depth, rs.states)
                self.assertEqual(got[key], EXPECTED_PACKED[f"{label} / {fn.__name__}"], key)
        # The cases reach what they are meant to reach (so the pins above are not vacuous).
        self.assertEqual(got[("aflow viol", "explore")][:2], ("VIOLATION", 12))
        self.assertEqual(got[("aflow safe", "explore_induction")][0], "VERIFIED")
        self.assertEqual(got[("64 bools (packed)", "explore")][:2], ("VIOLATION", 2))
        self.assertEqual(got[("65 bools (Vec fallback)", "explore")][:2], ("VIOLATION", 2))

    def test_explicit_missing_xiryu_forge_fails_closed(self) -> None:
        old_forge = os.environ.get("XIRYU_FORGE")
        try:
            os.environ["XIRYU_FORGE"] = "/tmp/nonexistent-xiryu-forge-binary-check"
            with self.assertRaises(ToolNotFoundError):
                rust_bridge.active_forge_bin()
        finally:
            if old_forge is None:
                os.environ.pop("XIRYU_FORGE", None)
            else:
                os.environ["XIRYU_FORGE"] = old_forge

    @requires_rust_forge
    def test_gate_fingerprint_tracks_binary_change_and_refuses_wrapper(self) -> None:
        files = domain_engine._read_domain_tree(REPO / "domains" / "approval_flow")
        cad = runner.find_cadical()
        kern = runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")
        real_forge = rust_bridge.resolve_forge_bin()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            forge_copy = td_p / "xiryu-forge-copy"
            shutil.copy2(real_forge, forge_copy)
            forge_copy.chmod(0o755)

            wrapper = td_p / "xiryu-forge-wrap.sh"
            wrapper.write_text(f"#!/bin/sh\necho '{rust_bridge.FORGE_PROTOCOL}'\n", encoding="utf-8")
            wrapper.chmod(0o755)

            old_forge = os.environ.get("XIRYU_FORGE")
            try:
                with _backend("rust"):
                    os.environ["XIRYU_FORGE"] = str(forge_copy)
                    fp1, err1 = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
                    self.assertIsNotNone(fp1, err1)

                    forge_copy.write_bytes(forge_copy.read_bytes() + b"\x00")
                    fp2, err2 = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
                    self.assertIsNotNone(fp2, err2)
                    self.assertNotEqual(fp1, fp2)

                    os.environ["XIRYU_FORGE"] = str(wrapper)
                    fp_wrap, err_wrap = domain_engine._compute_gate_fingerprint("approval_flow", files, 75, 25, 2026, kern, cad)
                    self.assertIsNone(fp_wrap)
                    self.assertIn("wrapper scripts are not cached", err_wrap)
            finally:
                if old_forge is None:
                    os.environ.pop("XIRYU_FORGE", None)
                else:
                    os.environ["XIRYU_FORGE"] = old_forge

    @requires_rust_forge
    def test_persistent_worker_reuse_tmpdir_respawn_and_crash_recovery(self) -> None:
        sem = domain_tv.parse_semantics({
            "mode": "bmc",
            "horizon": 2,
            "vars": [{"name": "a", "kind": "bool"}],
            "init": ["cur", "a", False],
            "assume": True,
            "bad": ["cur", "a", True],
            "transitions": [{"name": "stay", "rel": ["next", "a", False]}],
            "eventuallies": [],
            "always_eventuallies": [],
            "justices": [],
            "compassions": [],
        })
        old_tmp = os.environ.get("TMPDIR")
        try:
            with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2, _backend("rust"):
                rust_bridge.close_worker()
                os.environ["TMPDIR"] = td1
                r1 = domain_tv.explore(sem)
                w1 = rust_bridge._WORKER
                self.assertIsNotNone(w1)
                pid1 = w1[4].pid

                r2 = domain_tv.explore(sem)
                self.assertEqual((r1.status, r1.states), (r2.status, r2.states))
                self.assertEqual(rust_bridge._WORKER[4].pid, pid1)

                # Changing TMPDIR respawns the worker cleanly with zero stray tempdirs.
                os.environ["TMPDIR"] = td2
                r3 = domain_tv.explore(sem)
                self.assertEqual((r3.status, r3.states), ("VERIFIED", 1))
                self.assertNotEqual(rust_bridge._WORKER[4].pid, pid1)

                # Killing the worker between calls causes next invoke to see EOF/poll exit and respawn cleanly.
                w_cur = rust_bridge._WORKER[4]
                w_cur.kill()
                w_cur.wait(timeout=2.0)
                r4 = domain_tv.explore(sem)
                self.assertEqual((r4.status, r4.states), ("VERIFIED", 1))
        finally:
            rust_bridge.close_worker()
            if old_tmp is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = old_tmp

    @requires_rust_forge
    def test_b1_sigalrm_interrupt_never_desyncs_subsequent_verdict(self) -> None:
        if not hasattr(signal, "SIGALRM"):
            self.skipTest("SIGALRM unavailable")
        real_cadical = runner.find_cadical()
        with tempfile.TemporaryDirectory() as td, _backend("rust"):
            td_p = Path(td)
            iso_tmp = td_p / "iso_tmp"
            iso_tmp.mkdir()
            slow_cad = td_p / "slow_cadical.sh"
            flag = td_p / "slept_once"
            slow_cad.write_text(
                f"#!/bin/sh\nif [ ! -f '{flag}' ]; then touch '{flag}'; sleep 1.5; fi\nexec '{real_cadical}' \"$@\"\n",
                encoding="utf-8",
            )
            slow_cad.chmod(0o755)

            old_tmp = os.environ.get("TMPDIR")
            old_cad = os.environ.get("XIRYU_CADICAL")
            old_handler = signal.getsignal(signal.SIGALRM)

            class _AlarmAbort(BaseException):
                pass

            def _on_alarm(_sig, _frame):
                raise _AlarmAbort("interrupted")

            try:
                rust_bridge.close_worker()
                os.environ["TMPDIR"] = str(iso_tmp)
                os.environ["XIRYU_CADICAL"] = str(slow_cad)
                signal.signal(signal.SIGALRM, _on_alarm)
                signal.setitimer(signal.ITIMER_REAL, 0.25)
                with self.assertRaises(_AlarmAbort):
                    verify_text("mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n")
                signal.setitimer(signal.ITIMER_REAL, 0.0)

                # Subsequent spec with a VIOLATION must never read the interrupted VERIFIED response!
                res_b = verify_text("mode bmc\nsteps 1\nvar a\ninit a\nforbid a\n")
                self.assertEqual(res_b.status, "VIOLATION")
                rust_bridge.close_worker()
                self.assertEqual(list(iso_tmp.iterdir()), [])
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0.0)
                signal.signal(signal.SIGALRM, old_handler)
                rust_bridge.close_worker()
                if old_tmp is None:
                    os.environ.pop("TMPDIR", None)
                else:
                    os.environ["TMPDIR"] = old_tmp
                if old_cad is None:
                    os.environ.pop("XIRYU_CADICAL", None)
                else:
                    os.environ["XIRYU_CADICAL"] = old_cad

    @requires_rust_forge
    def test_m1_tv_verifies_obligations_and_init_kernel_rejection(self) -> None:
        schema = dd.load_declarative_schema(EXAMPLES / "declarative" / "peterson_dsl.toml")
        dsl_text = (EXAMPLES / "declarative" / "peterson_safety.dsl").read_text(encoding="utf-8")
        decl = dd.parse_declarative_spec(schema, dsl_text, base_dir=EXAMPLES / "declarative")
        xry_text = dd.emit_xry(decl)
        sem = domain_tv.parse_semantics(json.loads(json.dumps(dd.build_semantics(decl))))
        spec = bc.parse_spec(xry_text)

        # (a1) Spy wrapper: verify xiryu-kernel is invoked once for every TV obligation (including Init).
        real_kernel = runner.KERNEL_BIN
        with tempfile.TemporaryDirectory() as td, _backend("rust"):
            td_p = Path(td)
            spy_log = td_p / "spy_calls.txt"
            spy_kern = td_p / "spy_kernel.py"
            spy_kern.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "raw = sys.stdin.buffer.read()\n"
                "hdr = ''\n"
                "for line in raw.decode('utf-8', 'replace').splitlines():\n"
                "    if line.startswith('p cnf '):\n"
                "        hdr = line.strip()\n"
                "        break\n"
                f"with open({str(spy_log)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(hdr + '\\n')\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            spy_kern.chmod(0o755)
            old_k = runner.KERNEL_BIN
            try:
                runner.KERNEL_BIN = spy_kern
                runner._protocol_ok.clear()
                spy_res = domain_tv.validate_translation(sem, spec)
                self.assertEqual(spy_res.status, domain_tv.TV_PASS)
                self.assertGreaterEqual(len(spy_res.obligations), 3)
                self.assertEqual(spy_res.obligations[0].name, "Init")
                logged_headers = spy_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(logged_headers), len(spy_res.obligations))
                init_header = f"p cnf {spy_res.obligations[0].num_vars} {spy_res.obligations[0].num_clauses}"
                self.assertIn(init_header, logged_headers)
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()

            # (a2) Selective Init-only rejection: reject ONLY Init's CNF header and delegate
            # every other obligation to the real kernel so skipping Init's kernel check cannot pass.
            init_reject_log = td_p / "init_reject_calls.txt"
            init_reject_kern = td_p / "init_reject_kernel.py"
            init_reject_kern.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "raw = sys.stdin.buffer.read()\n"
                "hdr = ''\n"
                "for line in raw.decode('utf-8', 'replace').splitlines():\n"
                "    if line.startswith('p cnf '):\n"
                "        hdr = line.strip()\n"
                "        break\n"
                f"with open({str(init_reject_log)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(hdr + '\\n')\n"
                f"if hdr == {init_header!r}:\n"
                "    sys.stderr.write('simulated Init kernel rejection\\n')\n"
                "    sys.exit(1)\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            init_reject_kern.chmod(0o755)
            try:
                runner.KERNEL_BIN = init_reject_kern
                runner._protocol_ok.clear()
                tv_res = domain_tv.validate_translation(sem, spec)
                self.assertEqual(tv_res.status, domain_tv.TV_ERROR)
                self.assertEqual(tv_res.obligations[0].name, "Init")
                self.assertEqual(tv_res.obligations[0].status, "REJECTED")
                self.assertIn("Init", tv_res.reason)
                self.assertIn("rejected", tv_res.reason)
                self.assertIn(init_header, init_reject_log.read_text(encoding="utf-8").splitlines())
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()

        # (b) Tampered Rust TV response missing obligations is rejected on Python side.
        cad = runner.find_cadical()
        kern = runner._require_kernel(real_kernel, "xiryu-kernel")
        fake_jobs = [
            ("Init", "init", 1, bc.BoolConst(True), ("const", True), False),
            ("Bad", "forbid", 1, bc.BoolConst(False), ("const", False), False),
        ]
        with mock.patch.object(
            rust_bridge,
            "_invoke_forge",
            return_value={
                "status": domain_tv.TV_PASS,
                "reason": "",
                "obligations": [{"name": "Init", "status": "UNSAT", "num_vars": 1, "num_clauses": 1, "seconds": 0.01}],
            },
        ):
            bad_res = rust_bridge.validate_translation_rust(sem, spec, fake_jobs, cad, kern, time.monotonic())
        self.assertEqual(bad_res.status, domain_tv.TV_ERROR)
        self.assertIn("obligations mismatch", bad_res.reason)

        # (c) Malformed TV payloads (bad num_vars / missing or non-dict witness fields) return TV_ERROR cleanly.
        malformed_payloads = [
            {
                "status": domain_tv.TV_PASS,
                "reason": "",
                "obligations": [{"name": "Init", "status": "UNSAT", "num_vars": "x", "num_clauses": 1, "seconds": 0.01}],
            },
            {
                "status": domain_tv.TV_FAIL,
                "reason": "diff",
                "obligations": [{"name": "Init", "status": "SAT", "num_vars": 1, "num_clauses": 1, "seconds": 0.01}],
                "witness": {"ob_name": "Init", "val_a": True, "val_b": False},
            },
            {
                "status": domain_tv.TV_FAIL,
                "reason": "diff",
                "obligations": [{"name": "Init", "status": "SAT", "num_vars": 1, "num_clauses": 1, "seconds": 0.01}],
                "witness": {"ob_name": "Init", "s": {}, "val_b": False},
            },
        ]
        for payload in malformed_payloads:
            with mock.patch.object(rust_bridge, "_invoke_forge", return_value=payload):
                m_res = rust_bridge.validate_translation_rust(sem, spec, fake_jobs, cad, kern, time.monotonic())
            self.assertEqual(m_res.status, domain_tv.TV_ERROR)

    @staticmethod
    def _stop_cli_group(p: subprocess.Popen[str]) -> tuple[str, str]:
        """SIGKILL the CLI's process group (the CLI and its solver children) and the group of its persistent
        `xiryu-forge serve` worker, then reap the CLI and return its output.

        The CLI's group is signalled only while the CLI is unreaped: once `p.returncode` is set its PID (and so the
        group number) may already belong to someone else. The worker leads its own session, so its solver children
        are not in the CLI's group; it is found through /proc where there is one, by the exact command line
        `rust_bridge` starts it with (elsewhere the worker still exits once its parent is gone, but its children
        may outlive it)."""
        groups = [] if p.poll() is not None else [p.pid]
        proc_root = Path("/proc")
        if proc_root.is_dir():
            want = [str(rust_bridge.resolve_forge_bin()), "serve", "--parent-pid", str(p.pid)]
            for d in proc_root.iterdir():
                if not d.name.isdigit():
                    continue
                try:
                    argv = (d / "cmdline").read_bytes().decode("utf-8", "replace").rstrip("\0").split("\0")
                except OSError:
                    continue
                if argv == want:
                    groups.append(int(d.name))
        for pgid in groups:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return p.communicate(timeout=15)

    @requires_rust_forge
    def test_m2_sigint_cleans_up_worker_tempdirs_and_minor_thread_validation(self) -> None:
        real_cadical = runner.find_cadical()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            iso_tmp = td_p / "iso_tmp"
            iso_tmp.mkdir()
            spec_p = td_p / "s.xry"
            spec_p.write_text("mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n", encoding="utf-8")
            slow_cad = td_p / "slow_cad.sh"
            started = td_p / "cad_started"
            slow_cad.write_text(
                f"#!/bin/sh\n: > {shlex.quote(str(started))}\nsleep 2.0\n"
                f"exec {shlex.quote(str(real_cadical))} \"$@\"\n",
                encoding="utf-8",
            )
            slow_cad.chmod(0o755)
            env = {
                **os.environ,
                "TMPDIR": str(iso_tmp),
                "XIRYU_CADICAL": str(slow_cad),
            }
            p = subprocess.Popen(
                [sys.executable, str(REPO / "xiryu.py"), "check", str(spec_p)],
                cwd=REPO,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,  # so a failed run can stop the CLI together with its solver children
            )
            reaped = False
            try:
                # Interrupt while the solver runs, not at the first entry in TMPDIR: that entry can be one being
                # created right then (the stdlib's gettempdir() probe file, or the run's `xiryu-*` directory
                # before its cleanup is armed). A SIGINT in that creation window can leave the entry behind; that
                # is a known limitation (#113), and this sync keeps the test from firing into it by chance.
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not started.exists() and p.poll() is None:
                    time.sleep(0.02)
                if not started.exists():
                    _, err = self._stop_cli_group(p)
                    reaped = True
                    self.fail(f"the solver never started (CLI exit {p.returncode}); stderr: {err.strip()[-2000:]!r}")
                p.send_signal(signal.SIGINT)
                p.communicate(timeout=15)
                reaped = True
            finally:
                if not reaped:
                    self._stop_cli_group(p)
            time.sleep(0.2)
            self.assertEqual(list(iso_tmp.iterdir()), [], f"leaked tempdirs on SIGINT: {list(iso_tmp.iterdir())}")

        # Invalid XIRYU_FORGE_THREADS must fail closed rather than silently defaulting.
        old_th = os.environ.get("XIRYU_FORGE_THREADS")
        try:
            for bad_val in ("0", "-2", "abc"):
                os.environ["XIRYU_FORGE_THREADS"] = bad_val
                with self.assertRaises(ToolError):
                    rust_bridge._default_threads()
        finally:
            if old_th is None:
                os.environ.pop("XIRYU_FORGE_THREADS", None)
            else:
                os.environ["XIRYU_FORGE_THREADS"] = old_th


class Phase3RefineAndStructureTest(unittest.TestCase):
    @requires_kernel
    @requires_cadical
    @requires_rust_forge
    def test_refine_faults_vacuous_and_stop_on_first(self) -> None:
        ref_dir = EXAMPLES / "refine"
        base_d = (ref_dir / "design.xry").read_text(encoding="utf-8")
        base_r = (ref_dir / "requirements.xry").read_text(encoding="utf-8")
        base_m = (ref_dir / "map.txt").read_text(encoding="utf-8")

        cases = [
            ("pass", base_d, base_r, base_m),
            (
                "weaken pay guard",
                base_d.replace("action pay: phase==approved", "action pay: phase==approved or phase==finance_review"),
                base_r,
                base_m,
            ),
            (
                "drop rule",
                base_d.replace("rule phase==approved -> (manager_ok and finance_ok)\n", ""),
                base_r,
                base_m,
            ),
            (
                "enum gap",
                base_d,
                base_r,
                base_m.replace(" | (phase==paid) -> paid", ""),
            ),
            (
                "bad drule init",
                base_d + "\nrule false\n",
                base_r,
                base_m,
            ),
            (
                "vacuous design",
                base_d.replace("init phase==draft and", "init phase==paid and not phase==paid and"),
                base_r,
                base_m,
            ),
        ]

        def _collect(d_txt: str, r_txt: str, m_txt: str, stop_on_first: bool) -> tuple[list[tuple[str, bool]], bool]:
            d = bc.parse_spec(d_txt)
            r = bc.parse_spec(r_txt)
            mp = refine.parse_mapping(m_txt, d, r)
            rows = []
            vac = False
            try:
                for res in refine.obligations(d, r, mp, stop_on_first=stop_on_first):
                    rows.append((res.name, res.design is None))
            except refine.VacuousDesign:
                vac = True
            return rows, vac

        for name, d_txt, r_txt, m_txt in cases:
            for stop in (False, True):
                with self.subTest(case=name, stop_on_first=stop):
                    rows, vac = _collect(d_txt, r_txt, m_txt, stop)
                    self.assertEqual(([list(r) for r in rows], vac), EXPECTED_REFINE[f"{name} / stop={stop}"])

    @requires_kernel
    @requires_cadical
    @requires_rust_forge
    def test_refine_spy_kernel_selective_rejection_and_malformed(self) -> None:
        ref_dir = EXAMPLES / "refine"
        d = bc.parse_spec((ref_dir / "design.xry").read_text(encoding="utf-8"))
        r = bc.parse_spec((ref_dir / "requirements.xry").read_text(encoding="utf-8"))
        mp = refine.parse_mapping((ref_dir / "map.txt").read_text(encoding="utf-8"), d, r)
        real_kernel = runner.KERNEL_BIN

        with tempfile.TemporaryDirectory() as td, _backend("rust"):
            td_p = Path(td)
            spy_log = td_p / "refine_spy.txt"
            spy_kern = td_p / "spy_kern.py"
            spy_kern.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "raw = sys.stdin.buffer.read()\n"
                "hdr = next((l.strip() for l in raw.decode('utf-8', 'replace').splitlines() if l.startswith('p cnf ')), '')\n"
                f"open({str(spy_log)!r}, 'a').write(hdr + '\\n')\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            spy_kern.chmod(0o755)
            old_k = runner.KERNEL_BIN
            try:
                runner.KERNEL_BIN = spy_kern
                runner._protocol_ok.clear()
                res_list = list(refine.obligations(d, r, mp, stop_on_first=False))
                self.assertTrue(all(x.design is None for x in res_list))
                logged = spy_log.read_text(encoding="utf-8").splitlines()
                # All refine obligations are UNSAT (and InitialState is SAT, so 1 kernel call per UNSAT obligation).
                self.assertEqual(len(logged), len(res_list))
                self.assertGreaterEqual(len(logged), 10)
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()

            # Selective rejection on ONLY the first UNSAT header (DRuleInit) while delegating all others.
            first_hdr = logged[0]
            sel_kern = td_p / "sel_reject_first.py"
            sel_kern.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "raw = sys.stdin.buffer.read()\n"
                "hdr = next((l.strip() for l in raw.decode('utf-8', 'replace').splitlines() if l.startswith('p cnf ')), '')\n"
                f"if hdr == {first_hdr!r}:\n"
                "    sys.stderr.write('simulated first-obligation rejection\\n')\n"
                "    sys.exit(1)\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            sel_kern.chmod(0o755)
            try:
                runner.KERNEL_BIN = sel_kern
                runner._protocol_ok.clear()
                with self.assertRaises(ToolError) as ctx:
                    list(refine.obligations(d, r, mp))
                self.assertIn("REJECTED", str(ctx.exception))
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()

        # Malformed Rust refine payloads fail closed with XiryuError.
        bad_payloads = [
            {"status": "BOGUS", "vacuous": False, "results": []},
            {"status": "OK", "vacuous": False, "results": []},
            {"status": "OK", "vacuous": False, "results": [{"name": "Wrong", "status": "UNSAT"}]},
            {"status": "OK", "vacuous": False, "init_state": None, "results": [{"name": "DRuleInit", "status": "UNSAT"}]},
            # Mid-list SAT followed by truncated list when stop_on_first=False must also fail closed.
            {
                "status": "OK",
                "vacuous": False,
                "init_state": {de.name: (False if de.kind == "bool" else de.values[0]) for de in d.decls},
                "results": [{"name": "DRuleInit", "status": "UNSAT"}, {"name": "DRuleStep(send)", "status": "SAT", "trace": []}],
            },
        ]
        with _backend("rust"):
            for p in bad_payloads:
                with mock.patch.object(rust_bridge, "_invoke_forge", return_value=p):
                    with self.assertRaises(XiryuError):
                        list(refine.obligations(d, r, mp, stop_on_first=False))

    @requires_kernel
    @requires_cadical
    @requires_rust_forge
    def test_structure_exact_lines_and_truncation(self) -> None:
        multi_spec = (
            "mode bmc\n"
            "steps 1\n"
            "var a\n"
            "var b\n"
            "enum st = s0 | s1 | s2\n"
            "int c 0..2\n"
            "init not a and not b and st==s0 and c==0\n"
            "action step_a: st==s0 => next.a and (next.b <-> b) and next.st==s1 and next.c==c+1\n"
            "action step_b: st==s0 => (next.a <-> a) and next.b and next.st==s1 and next.c==c+1\n"
            "action loop1: st==s1 => (next.a <-> a) and (next.b <-> b) and next.st==s2 and next.c==c\n"
            "action loop2: st==s2 => (next.a <-> a) and (next.b <-> b) and next.st==s1 and next.c==c\n"
            "forbid false\n"
        )
        # Non-deterministic + deadlock + rel_eq divergent spec (Minor 3 paths).
        nondet_dl_spec = (
            "mode bmc\n"
            "steps 1\n"
            "var a\n"
            "var b\n"
            "init not a and not b\n"
            "action nd_a: not a => next.a\n"
            "action set_b: not b => (next.a <-> a) and next.b\n"
            "forbid false\n"
        )
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "multi.xry"
            sp.write_text(multi_spec, encoding="utf-8")
            nd_p = Path(td) / "nd_dl.xry"
            nd_p.write_text(nondet_dl_spec, encoding="utf-8")

            queries = [
                (EXAMPLES / "declarative" / "peterson_safety.dsl", {"domain": str(EXAMPLES / "declarative" / "peterson_dsl.toml"), "symmetries": ["pc0:pc1,flag0:flag1"]}),
                (sp, {"max_states": 500, "monotones": ["c"], "conserves": ["c"]}),
                (sp, {"max_states": 2, "strict": True}),
                (nd_p, {"max_states": 500}),
            ]
            for i, (path, kw) in enumerate(queries):
                with self.subTest(path=path.name, kw=kw):
                    rs_res = structure_audit.audit_structure(path, **kw)
                    # The checkout and the temporary directory differ per machine (CI: /home/runner/work/...).
                    got = [rs_res.status, rs_res.exit_code,
                           [_mask_model(ln.replace(td, "<TMP>").replace(str(REPO), "<REPO>")) for ln in rs_res.lines]]
                    self.assertEqual(got, EXPECTED_STRUCTURE[i])

    @requires_kernel
    @requires_cadical
    @requires_rust_forge
    def test_structure_spy_kernel_selective_rejection_and_lying_solver(self) -> None:
        spec_txt = (
            "mode bmc\n"
            "steps 1\n"
            "var a\n"
            "var b\n"
            "init not a and not b\n"
            "action set_a: not a => next.a and (next.b <-> b)\n"
            "action set_b: not b => (next.a <-> a) and next.b\n"
            "forbid false\n"
        )
        real_kernel = runner.KERNEL_BIN
        real_cadical = runner.find_cadical()
        with tempfile.TemporaryDirectory() as td, _backend("rust"):
            td_p = Path(td)
            sp = td_p / "s.xry"
            sp.write_text(spec_txt, encoding="utf-8")

            # 1. Spy kernel checks all UNSAT DRAT proofs pass through xiryu-kernel.
            spy_log = td_p / "s_spy.txt"
            spy_kern = td_p / "s_spy.py"
            spy_kern.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "raw = sys.stdin.buffer.read()\n"
                "hdr = next((l.strip() for l in raw.decode('utf-8', 'replace').splitlines() if l.startswith('p cnf ')), '')\n"
                f"open({str(spy_log)!r}, 'a').write(hdr + '\\n')\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            spy_kern.chmod(0o755)
            old_k = runner.KERNEL_BIN
            try:
                runner.KERNEL_BIN = spy_kern
                runner._protocol_ok.clear()
                res = structure_audit.audit_structure(sp, checks="determinism")
                self.assertEqual(res.status, "PASS")
                hdrs = spy_log.read_text(encoding="utf-8").splitlines()
                # determinism (2 intra + 1 overlap or conflict): at least intra-det UNSAT calls go through kernel.
                self.assertGreaterEqual(len(hdrs), 2)
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()

            # 2. Selective single-call rejection (reject ONLY the 2nd kernel invocation while delegating all others) -> REJECTED (exit 4)!
            cnt_file = td_p / "kcnt"
            sel_kern = td_p / "sel_2nd.py"
            sel_kern.write_text(
                f"#!{sys.executable}\n"
                "import fcntl, os, pathlib, subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                f"p = pathlib.Path({str(cnt_file)!r})\n"
                "fd = os.open(str(p) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "    n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "    p.write_text(str(n))\n"
                "finally:\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "    os.close(fd)\n"
                "raw = sys.stdin.buffer.read()\n"
                "if n == 2:\n"
                "    sys.stderr.write('simulated selective batch proof rejection\\n')\n"
                "    sys.exit(1)\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            sel_kern.chmod(0o755)
            try:
                runner.KERNEL_BIN = sel_kern
                runner._protocol_ok.clear()
                rej = structure_audit.audit_structure(sp, checks="determinism")
                self.assertEqual(rej.exit_code, 4)
                self.assertEqual(rej.status, "REJECTED")
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()

            # 2b. Major: Reject ONLY the LAST element of batches (both [sat, unsat] and [unsat1, unsat2]
            # and full audit_structure's final kernel call) under both threads=1 and threads=8!
            sat_cnf = ([[1]], 1)
            unsat_1 = ([[1], [-1]], 1)
            unsat_2 = ([[1, 2], [-1], [-2], [2]], 2)
            unsat_2_hdr = "p cnf 2 4"
            last_hdr_kern = td_p / "sel_last_hdr.py"
            last_hdr_kern.write_text(
                f"#!{sys.executable}\n"
                "import subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "raw = sys.stdin.buffer.read()\n"
                "hdr = next((l.strip() for l in raw.decode('utf-8', 'replace').splitlines() if l.startswith('p cnf ')), '')\n"
                f"if hdr == {unsat_2_hdr!r}:\n"
                "    sys.stderr.write('simulated last-element batch rejection\\n')\n"
                "    sys.exit(1)\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            last_hdr_kern.chmod(0o755)

            last_call_cnt = len(hdrs)
            last_cnt_file = td_p / "kcnt_last"
            last_cnt_kern = td_p / "sel_last_call.py"
            last_cnt_kern.write_text(
                f"#!{sys.executable}\n"
                "import fcntl, os, pathlib, subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                f"p = pathlib.Path({str(last_cnt_file)!r})\n"
                "fd = os.open(str(p) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "    n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "    p.write_text(str(n))\n"
                "finally:\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "    os.close(fd)\n"
                "raw = sys.stdin.buffer.read()\n"
                f"if n == {last_call_cnt}:\n"
                "    sys.stderr.write('simulated final-call batch rejection\\n')\n"
                "    sys.exit(1)\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            last_cnt_kern.chmod(0o755)

            old_th = os.environ.get("XIRYU_FORGE_THREADS")
            try:
                for th in ("1", "8"):
                    os.environ["XIRYU_FORGE_THREADS"] = th
                    for batch in ([sat_cnf, unsat_2], [unsat_1, unsat_2]):
                        st_b, _ = rust_bridge.solve_cnf_batch_rust(
                            batch, cadical_path=real_cadical, kernel_path=str(last_hdr_kern),
                        )
                        self.assertEqual(st_b, "REJECTED", f"threads={th} failed to reject last batch element")

                    last_cnt_file.unlink(missing_ok=True)
                    runner.KERNEL_BIN = last_cnt_kern
                    runner._protocol_ok.clear()
                    rej_last = structure_audit.audit_structure(sp, checks="determinism")
                    self.assertEqual(rej_last.exit_code, 4, f"threads={th} missed last kernel call rejection")
                    self.assertEqual(rej_last.status, "REJECTED")
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()
                if old_th is None:
                    os.environ.pop("XIRYU_FORGE_THREADS", None)
                else:
                    os.environ["XIRYU_FORGE_THREADS"] = old_th

            # 3. Silent or misleading ("NOT VERIFIED") kernel exiting 0 -> REJECTED (exit 4).
            for bad_out in ("OK_NO_MAGIC_WORD", "NOT VERIFIED"):
                silent_kern = td_p / "silent_kern.sh"
                silent_kern.write_text(
                    f"#!/bin/sh\nif [ \"$1\" = \"--protocol\" ]; then echo 'xiryu-kernel protocol 2'; exit 0; fi\necho '{bad_out}'\nexit 0\n",
                    encoding="utf-8",
                )
                silent_kern.chmod(0o755)
                try:
                    runner.KERNEL_BIN = silent_kern
                    runner._protocol_ok.clear()
                    sil = structure_audit.audit_structure(sp, checks="determinism")
                    self.assertEqual(sil.exit_code, 4)
                    self.assertEqual(sil.status, "REJECTED")
                finally:
                    runner.KERNEL_BIN = old_k
                    runner._protocol_ok.clear()

            # 4. Lying solver via solve_cnf_batch -> SolverError.
            liar = td_p / "liar.sh"
            liar.write_text("#!/bin/sh\necho 's SATISFIABLE'\necho 'v -1 0'\nexit 10\n", encoding="utf-8")
            liar.chmod(0o755)
            with self.assertRaises(runner.SolverError) as sctx:
                rust_bridge.solve_cnf_batch_rust([([[1]], 1)], cadical_path=str(liar), kernel_path=str(real_kernel))
            self.assertIn("falsifies clause", str(sctx.exception))

            # 5. Malformed / swapped batch index / mismatched pair_results fail closed with ToolError.
            with mock.patch.object(rust_bridge, "_invoke_forge", return_value={"status": "OK", "results": []}):
                with self.assertRaises(ToolError):
                    rust_bridge.solve_cnf_batch_rust([([[1]], 1)], cadical_path=real_cadical, kernel_path=str(real_kernel))
            with mock.patch.object(
                rust_bridge,
                "_invoke_forge",
                return_value={"status": "OK", "results": [{"index": 1, "assignment": None}, {"index": 0, "assignment": None}]},
            ):
                with self.assertRaises(ToolError):
                    rust_bridge.solve_cnf_batch_rust(
                        [([[1]], 1), ([[1]], 1)], cadical_path=real_cadical, kernel_path=str(real_kernel)
                    )
            with mock.patch.object(rust_bridge, "_invoke_forge", return_value={"status": "OK", "num_vars": 99}):
                with self.assertRaises(ToolError):
                    b_sem, _ = structure_audit._build_bfs_semantics(bc.parse_spec(spec_txt), [], False)
                    rust_bridge.structure_bfs_rust(b_sem, False, 10, {"a": False, "b": False}, ("const", False), False, [], False)
            with mock.patch.object(
                rust_bridge,
                "_invoke_forge",
                return_value={
                    "status": "OK", "num_states": 1, "num_vars": 2, "truncated": False, "scc_count": 1,
                    "bottom_scc_count": 1, "deadlock_count": 0, "deadlock_samples": [],
                    "trap_scc_count": 0, "trap_samples": [], "info_absorbing_sizes": [],
                    "pair_results": [{"pair": [1, 0], "rel_eq": True, "asym_witness": None, "has_reachable_2step": False}],
                    "reachable_flat": None,
                },
            ):
                with self.assertRaises(ToolError):
                    parsed_s = bc.parse_spec(spec_txt)
                    b_sem, _ = structure_audit._build_bfs_semantics(
                        parsed_s, [structure_audit._ActionInfo(a, a.name) for a in parsed_s.actions], True
                    )
                    rust_bridge.structure_bfs_rust(
                        b_sem, True, 10, {"a": False, "b": False}, ("const", False), False, [(0, 1)], False
                    )

    @requires_kernel
    @requires_cadical
    @requires_rust_forge
    def test_refine_phase1_phase2_phase3_and_spy_kernel(self) -> None:
        # Phase 2 ranking (pass, fail RankNonNeg, fail StutterDecreases, multi-var rank decomposition),
        # Phase 1 DeadlockFree, and Phase 3 Liveness, with pinned results.
        req_rank_txt = "var q\ninit q\nforbid false\n"
        d_conv_txt = (
            "var q\nint k 0..2\ninit q and k==2\n"
            "action dec: q and k > 0 => unchanged(q) and next.k==k-1\n"
            "action finish: q and k==0 => not next.q and next.k==0\n"
            "forbid false\n"
        )
        d_spin_txt = d_conv_txt.replace("next.k==k-1", "next.k==k")
        d_neg_txt = d_conv_txt.replace("int k 0..2", "int k -1..2")
        m_rank_txt = "q := q\nrank := k\n"

        # Multi-variable rank whose sum exceeds MAX_INT_CMP_PRODUCT when doubled across (s, s') -> threshold decomposition
        d_multivar_txt = (
            "var q\nint a 0..9\nint b 0..9\ninit q and a==9 and b==9\n"
            "action dec_a: q and a > 0 => unchanged(q, b) and next.a==a-1\n"
            "action dec_b: q and b > 0 => unchanged(q, a) and next.b==b-1\n"
            "action finish: q and a==0 and b==0 => not next.q and next.a==0 and next.b==0\n"
            "forbid false\n"
        )
        m_multivar_txt = "q := q\nrank := a + b\n"

        # Phase 3 Liveness (pass vs fail)
        req_ltl_txt = "mode ltl_complete\nsteps 4\nvar done\ninit not done\neventually done\n"
        d_ltl_ok_txt = (
            "mode ltl_complete\nsteps 4\nenum ph = s0 | s1\ninit ph==s0\n"
            "action spin: ph==s0 => unchanged(ph)\n"
            "action go: ph==s0 => next.ph==s1\n"
            "action done_stay: ph==s1 => unchanged(ph)\n"
            "weak_fair go\neventually ph==s1\n"
        )
        d_ltl_bad_txt = d_ltl_ok_txt.replace("weak_fair go\n", "")
        m_ltl_txt = "done := ph==s1\n"

        cases = [
            ("rank_conv", d_conv_txt, req_rank_txt, m_rank_txt, {"check_deadlock_free": True, "terminal_mode": None, "check_liveness": False}),
            ("rank_spin", d_spin_txt, req_rank_txt, m_rank_txt, {"check_deadlock_free": False, "terminal_mode": None, "check_liveness": False}),
            ("rank_neg", d_neg_txt, req_rank_txt, m_rank_txt, {"check_deadlock_free": False, "terminal_mode": None, "check_liveness": False}),
            ("rank_multivar", d_multivar_txt, req_rank_txt, m_multivar_txt, {"check_deadlock_free": True, "terminal_mode": "not q", "check_liveness": False}),
            ("liveness_ok", d_ltl_ok_txt, req_ltl_txt, m_ltl_txt, {"check_deadlock_free": True, "terminal_mode": None, "check_liveness": True}),
            ("liveness_bad", d_ltl_bad_txt, req_ltl_txt, m_ltl_txt, {"check_deadlock_free": True, "terminal_mode": None, "check_liveness": True}),
        ]

        def _eval(d_txt: str, r_txt: str, m_txt: str, opts: dict, stop_on_first: bool):
            d = bc.parse_spec(d_txt)
            r = bc.parse_spec(r_txt)
            mp = refine.parse_mapping(m_txt, d, r)
            term_ast = (
                bc._parse_expr(opts["terminal_mode"], {de.name: de for de in d.decls}, False, "--terminal", 1, None)
                if opts["terminal_mode"]
                else None
            )
            out = []
            for res in refine.obligations(
                d,
                r,
                mp,
                stop_on_first=stop_on_first,
                check_deadlock_free=opts["check_deadlock_free"],
                terminal_expr=term_ast,
                check_liveness=opts["check_liveness"],
            ):
                # The ranks of a failed obligation are its counterexample (the solver's model): pin only that there are some.
                ranks = res.ranks if res.design is None or res.ranks is None else "<model>"
                out.append((res.name, res.design is None, ranks, res.loop_start is not None))
            return out

        for name, d_txt, r_txt, m_txt, opts in cases:
            for stop in (False, True):
                with self.subTest(case=name, stop_on_first=stop):
                    out = _eval(d_txt, r_txt, m_txt, opts, stop)
                    self.assertEqual([list(r) for r in out], EXPECTED_REFINE_PHASES[f"{name} / stop={stop}"])

        # Spy kernel verifies StutterDecreases + RankNonNeg DRAT proofs go through xiryu-kernel in Rust mode,
        # and selective rejection on the RankNonNeg call fails closed with ToolError.
        real_kernel = runner.KERNEL_BIN
        d_conv = bc.parse_spec(d_conv_txt)
        r_rank = bc.parse_spec(req_rank_txt)
        mp_rank = refine.parse_mapping(m_rank_txt, d_conv, r_rank)
        with tempfile.TemporaryDirectory() as td, _backend("rust"):
            td_p = Path(td)
            spy_log = td_p / "r2_spy.txt"
            spy_kern = td_p / "r2_spy.py"
            spy_kern.write_text(
                f"#!{sys.executable}\n"
                "import fcntl, os, pathlib, subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                "raw = sys.stdin.buffer.read()\n"
                "hdr = next((l.strip() for l in raw.decode('utf-8', 'replace').splitlines() if l.startswith('p cnf ')), '')\n"
                f"p = pathlib.Path({str(spy_log)!r})\n"
                "fd = os.open(str(p) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "    with open(p, 'a') as fh:\n"
                "        fh.write(hdr + '\\n')\n"
                "finally:\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "    os.close(fd)\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            spy_kern.chmod(0o755)
            old_k = runner.KERNEL_BIN
            try:
                runner.KERNEL_BIN = spy_kern
                runner._protocol_ok.clear()
                res_all = list(refine.obligations(d_conv, r_rank, mp_rank, stop_on_first=False))
                self.assertTrue(all(x.design is None for x in res_all))
                hdrs = spy_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(hdrs), len(res_all))
                self.assertIn("RankNonNeg", [x.name for x in res_all])
                self.assertIn("StutterDecreases(dec)", [x.name for x in res_all])
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()

            # Reject ONLY the LAST kernel call (final StutterDecreases obligation) -> ToolError!
            total_calls = len(hdrs)
            cnt_f = td_p / "r2_cnt"
            sel_last = td_p / "r2_sel_last.py"
            sel_last.write_text(
                f"#!{sys.executable}\n"
                "import fcntl, os, pathlib, subprocess, sys\n"
                "if len(sys.argv) == 2 and sys.argv[1] == '--protocol':\n"
                "    print('xiryu-kernel protocol 2')\n"
                "    sys.exit(0)\n"
                f"p = pathlib.Path({str(cnt_f)!r})\n"
                "fd = os.open(str(p) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)\n"
                "try:\n"
                "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "    n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "    p.write_text(str(n))\n"
                "finally:\n"
                "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
                "    os.close(fd)\n"
                "raw = sys.stdin.buffer.read()\n"
                f"if n == {total_calls}:\n"
                "    sys.stderr.write('simulated final StutterDecreases rejection\\n')\n"
                "    sys.exit(1)\n"
                f"res = subprocess.run([{str(real_kernel)!r}, *sys.argv[1:]], input=raw)\n"
                "sys.exit(res.returncode)\n",
                encoding="utf-8",
            )
            sel_last.chmod(0o755)
            try:
                runner.KERNEL_BIN = sel_last
                runner._protocol_ok.clear()
                with self.assertRaises(ToolError) as ctx:
                    list(refine.obligations(d_conv, r_rank, mp_rank, stop_on_first=False))
                self.assertIn("REJECTED", str(ctx.exception))
            finally:
                runner.KERNEL_BIN = old_k
                runner._protocol_ok.clear()


# --- Forge protocol 9: `ast_nodes` DAG encoding vs the protocol-8 inline trees ----------------------

_DAG_SERIALIZE_SPEC = rust_bridge.serialize_spec
_DAG_SERIALIZE_SEMANTICS = rust_bridge.serialize_semantics


def _inline_spec(spec: bc.Spec) -> dict:
    """The protocol-8 request shape: every AST inline, built by `_ast_to_json` (independent of the DAG
    encoder), no `ast_nodes`. A field the DAG encoder adds later and this misses stays a bare index,
    which the worker rejects, so the differential test fails loudly instead of passing vacuously."""
    out = _DAG_SERIALIZE_SPEC(spec)
    del out["ast_nodes"]
    atom_slot = {a: i for i, a in enumerate(spec.atoms)}
    act_slot = {a.name: i for i, a in enumerate(spec.actions)}

    def t(x):
        return rust_bridge._ast_to_json(x, atom_slot, act_slot)

    for k in ("inits", "rules", "transitions", "forbids", "eventuallies", "justices"):
        out[k] = [t(x) for x in getattr(spec, k)]
    for k in ("always_eventuallies", "compassions"):
        out[k] = [[t(a), t(b)] for a, b in getattr(spec, k)]
    out["actions"] = [{"name": a.name, "guard": t(a.guard), "effect": t(a.effect)} for a in spec.actions]
    return out


def _inline_semantics(sem) -> dict:
    """Protocol-8 shape of `serialize_semantics`, built by `_bexpr_to_json` (see `_inline_spec`)."""
    out = _DAG_SERIALIZE_SEMANTICS(sem)
    del out["ast_nodes"]
    b = rust_bridge._bexpr_to_json
    for k in ("init", "assume", "bad"):
        out[k] = b(getattr(sem, k))
    out["transitions"] = [{"name": t.name, "label": t.label, "rel": b(t.rel)} for t in sem.transitions]
    for k in ("eventuallies", "justices"):
        out[k] = [b(x) for x in getattr(sem, k)]
    for k in ("always_eventuallies", "compassions"):
        out[k] = [[b(x), b(y)] for x, y in getattr(sem, k)]
    return out


@contextmanager
def _ast_encoding(kind: str, sent: list):
    """Rust backend with the production DAG encoding (`kind == "dag"`) or the inline trees (`"tree"`).
    Records `(cmd, request carries ast_nodes)` for every worker request into `sent`."""
    real_invoke = rust_bridge._invoke_forge

    def spy(subcmd, payload, **kw):
        sent.append((subcmd, '"ast_nodes"' in json.dumps(payload)))
        return real_invoke(subcmd, payload, **kw)

    with ExitStack() as st:
        st.enter_context(_backend("rust"))
        st.enter_context(mock.patch.object(rust_bridge, "_invoke_forge", spy))
        if kind == "tree":
            st.enter_context(mock.patch.object(rust_bridge, "serialize_spec", _inline_spec))
            st.enter_context(mock.patch.object(rust_bridge, "serialize_semantics", _inline_semantics))
        else:
            assert kind == "dag", kind
        yield


def _run_cli_in_process(argv: list[str]) -> tuple[int, str, str]:
    """`xiryu.py <argv>` in this process (so the encoding patches apply to its worker requests)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("xiryu_cli_dag_test", CLI)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    out, err = StringIO(), StringIO()
    code: int | str | None = 0
    with mock.patch.object(sys, "argv", ["xiryu", *argv]), redirect_stdout(out), redirect_stderr(err):
        try:
            cli.main()
        except SystemExit as e:
            code = e.code
    return code if isinstance(code, int) else (0 if code is None else 1), out.getvalue(), err.getvalue()


@requires_cadical
@requires_kernel
@requires_rust_forge
class AstDagEncodingParityTest(unittest.TestCase):
    """Protocol 9 sends TV / spec / semantics ASTs as a hash-consed DAG. For the same inputs, every
    verdict, exit code and output line must be what the protocol-8 inline encoding gives."""

    def _both(self, run, expect_cmds: set[str]):
        results = {}
        for kind in ("dag", "tree"):
            sent: list = []
            with _ast_encoding(kind, sent):
                results[kind] = run()
            ast_cmds = [(c, has) for c, has in sent if c in expect_cmds]
            self.assertTrue(ast_cmds, f"{kind}: no {sorted(expect_cmds)} request reached the worker ({sent})")
            # Every AST-carrying request uses the table under DAG and never under the inline encoding.
            self.assertEqual({has for _, has in ast_cmds}, {kind == "dag"}, f"{kind}: {sent}")
        self.assertEqual(results["dag"], results["tree"])
        return results["dag"]

    def test_cli_verdicts_exit_codes_and_output_match(self) -> None:
        ex = EXAMPLES
        ref = ex / "refine"
        cases = [
            (["check", str(ex / "poc_approval" / "approval.xry")], {"verify-spec"}, 0),
            (["check", str(ex / "poc_ltl" / "liveness_approval.xry")], {"verify-spec"}, 1),
            (["check", "--json", str(ex / "poc_ltl" / "liveness_approval.xry")], {"verify-spec"}, 1),
            (["check", str(ex / "poc_retry" / "retry_limit.xry")], {"verify-spec"}, 0),
            (["refine", str(ref / "design.xry"), str(ref / "requirements.xry"), str(ref / "map.txt")], {"refine"}, 0),
        ]
        for argv, cmds, want_code in cases:
            with self.subTest(argv=argv[:2] + [Path(argv[-1]).name]):
                code, out, err = self._both(lambda: _run_cli_in_process(argv), cmds)
                self.assertEqual(code, want_code, out + err)
                self.assertTrue(out.strip(), err)

    def test_verify_tv_explore_and_structure_results_match(self) -> None:
        for name in ("retry_limit.xry",):
            text = (EXAMPLES / "poc_retry" / name).read_text(encoding="utf-8")
            res = self._both(lambda: verify_text(text, base_dir=EXAMPLES / "poc_retry"), {"verify-spec"})
            self.assertEqual(res.status, "VERIFIED")

        def tv_case(sem, spec):
            def run():
                r = domain_tv.validate_translation(sem, spec)
                obs = [(o.name, o.status, o.num_vars, o.num_clauses) for o in r.obligations]
                return r.status, r.reason, obs
            return run

        schema = dd.load_declarative_schema(EXAMPLES / "declarative" / "peterson_dsl.toml")
        src = EXAMPLES / "declarative" / "peterson_liveness.dsl"
        decl = dd.parse_declarative_spec(
            schema, src.read_text(encoding="utf-8"), base_dir=src.parent, source_name=str(src)
        )
        xry_text = dd.emit_xry(decl)
        sem = domain_tv.parse_semantics(json.loads(json.dumps(dd.build_semantics(decl))))
        cases = [("peterson", sem, bc.parse_spec(xry_text), domain_tv.TV_PASS),
                 ("peterson mutated", sem, bc.parse_spec(xry_text.replace("turn == 0", "turn == 1", 1)), domain_tv.TV_FAIL)]
        for domain, path in (("sql_migration", EXAMPLES / "db" / "expand_contract_safe.sqlm"),
                             ("approval_flow", EXAMPLES / "approval_flow" / "safe_workflow.aflow")):
            text = path.read_text(encoding="utf-8")
            t_mod = domain_engine._load_module(REPO / f"domains/{domain}/translator.py", f"_dag_{domain}_t")
            r_mod = domain_engine._load_module(REPO / f"domains/{domain}/reference.py", f"_dag_{domain}_r")
            cases.append((path.name, domain_tv.parse_semantics(json.loads(json.dumps(r_mod.semantics(text)))),
                          bc.parse_spec(t_mod.translate(text)), domain_tv.TV_PASS))
        for label, s, sp, want in cases:
            with self.subTest(tv=label):
                status, reason, obs = self._both(tv_case(s, sp), {"tv"})
                self.assertEqual(status, want, reason)
                self.assertTrue(obs)
            with self.subTest(explore=label):
                r = self._both(lambda: domain_tv.explore(s, max_states=20_000), {"explore"})
                self.assertGreater(r.states, 0)

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "multi.xry"
            sp.write_text(
                "mode bmc\nsteps 1\nvar a\nenum st = s0 | s1\ninit not a and st==s0\n"
                "action go: st==s0 => next.a and next.st==s1\naction back: st==s1 => (next.a <-> a) and next.st==s0\n"
                "forbid false\n",
                encoding="utf-8",
            )
            r = self._both(lambda: structure_audit.audit_structure(sp, max_states=500), {"structure_bfs"})
            self.assertTrue(r.lines)

    def test_dag_shares_subtrees_and_keeps_scalar_types_apart(self) -> None:
        # Equal-looking leaves of different JSON types must not share an entry: Python's `True == 1`.
        sem = domain_tv.parse_semantics({
            "mode": "bmc", "horizon": 1,
            "vars": [{"name": "a", "kind": "bool"}, {"name": "n", "kind": "int", "values": [0, 1]}],
            "init": ["and", ["cur", "a", True], ["cur", "n", 1], ["cur", "a", True]],
            "assume": True, "bad": ["and", ["cur", "n", 1], ["cur", "a", True]],
            "transitions": [{"name": "t", "label": "t", "rel": ["and", ["next", "a", True], ["next", "n", 1]]}],
        })
        d = rust_bridge.serialize_semantics(sem)
        tab = d["ast_nodes"]
        self.assertEqual(sum(1 for e in tab if list(e) == ["cur", "a", True]), 1)
        self.assertEqual(sum(1 for e in tab if list(e) == ["cur", "n", 1]), 1)
        cur_entries = [json.dumps(list(e)) for e in tab if e[0] == "cur"]
        self.assertCountEqual(cur_entries, ['["cur", "a", true]', '["cur", "n", 1]'])
        # Expanding the table gives back the inline encoding.
        def expand(x):
            if isinstance(x, int) and not isinstance(x, bool):
                return expand(tab[x])
            e = list(x)
            if e[0] == "not":
                return ["not", expand(e[1])]
            if e[0] in ("and", "or"):
                return [e[0], [expand(c) for c in e[1]]]
            return e
        inline = _inline_semantics(sem)
        for k in ("init", "assume", "bad"):
            self.assertEqual(json.dumps(expand(d[k])), json.dumps(inline[k]), k)
        # The encoder itself, on raw leaves that compare equal in Python but serialize differently.
        raw = ("and", (("cur", "n", 1), ("cur", "n", True), ("const", True), ("const", 1), ("cur", "n", 1.0),
                       ("cur", "n", 1), ("const", True)))
        tab, memo = [], {}
        root = rust_bridge._bexpr_to_dag(raw, tab, memo)
        self.assertEqual(json.dumps(expand(root)), json.dumps(rust_bridge._bexpr_to_json(raw)))
        self.assertEqual(len(tab), 6)  # the repeated `["cur","n",1]` and `["const",true]` are shared


class StaleForgeProtocolTest(unittest.TestCase):
    """A forge that still speaks protocol 8 cannot read `ast_nodes`; it is refused before any request."""

    @requires_cadical
    @requires_kernel
    def test_protocol_8_forge_is_refused_with_one_error_line(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            used = Path(td) / "used"
            fake = make_python_exe(
                Path(td),
                "xiryu-forge",
                "import pathlib\n"
                "if sys.argv[1:] == ['--protocol']:\n"
                "    print('xiryu-forge protocol 8')\n"
                "    sys.exit(0)\n"
                f"pathlib.Path({str(used)!r}).write_text(' '.join(sys.argv[1:]))\n"
                "sys.exit(3)\n",
            )
            want = (
                f"[xiryu] ERROR: {rust_bridge.STALE_FORGE_MSG} ({fake.resolve()}: `--protocol` gave exit 0 and "
                f"'xiryu-forge protocol 8', expected '{rust_bridge.FORGE_PROTOCOL}')"
            )
            self.assertEqual(rust_bridge.FORGE_PROTOCOL, "xiryu-forge protocol 9")
            spec = str(EXAMPLES / "poc_approval" / "approval.xry")
            for extra in ({},):
                with self.subTest(env=extra):
                    env = dict(os.environ)
                    env.update(extra, XIRYU_FORGE=str(fake))
                    proc = run_cli("check", spec, env=env)
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("[xiryu] Result:", proc.stdout)
                    self.assertEqual(proc.stderr.strip().splitlines(), [want])
            self.assertFalse(used.exists(), "the stale forge must never receive a request")

            old = {k: os.environ.get(k) for k in ("XIRYU_FORGE",)}
            try:
                os.environ["XIRYU_FORGE"] = str(fake)
                with self.assertRaises(ToolError) as cm:
                    rust_bridge.active_forge_bin()
                self.assertIn("'xiryu-forge protocol 8', expected 'xiryu-forge protocol 9'", str(cm.exception))
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


def _small_stack():
    """preexec_fn lowering the child's soft main-thread stack limit to 1 MiB (or the hard limit, if
    lower), keeping the hard limit (POSIX; elsewhere None). The baseline worker (protocol 8) aborts
    with SIGABRT at about 2,600 nested `not`s under this limit."""
    try:
        import resource
    except ImportError:
        return None

    def limit() -> None:
        _soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        soft = 1 << 20 if hard == resource.RLIM_INFINITY else min(1 << 20, hard)
        resource.setrlimit(resource.RLIMIT_STACK, (soft, hard))

    return limit


def _deep_semantics(n: int, dag: bool) -> str:
    """Semantics JSON whose `init` is `n` nested `not`s over `cur a false`, inline or as a table."""
    base = {"mode": "bmc", "horizon": 1, "vars": [{"name": "a", "kind": "bool"}],
            "assume": ["const", True], "bad": ["cur", "a", True],
            "transitions": [{"name": "stay", "label": "stay", "rel": ["next", "a", False]}],
            "eventuallies": [], "always_eventuallies": [], "justices": [], "compassions": []}
    if dag:
        base["ast_nodes"] = [["cur", "a", False]] + [["not", i] for i in range(n)]
        base["init"] = n
        return json.dumps(base)
    base["init"] = "@@INIT@@"
    return json.dumps(base).replace('"@@INIT@@"', '["not",' * n + '["cur","a",false]' + "]" * n)


def _explore_payload(sem_json: str) -> str:
    return '{"explore_mode":"explore","max_states":100,"timeout_ms":null,"semantics":' + sem_json + "}"


@requires_rust_forge
class ForgeWorkerAstTableTest(unittest.TestCase):
    """The real worker binary on full protocol-9 requests, one-shot and `serve`."""

    def _oneshot(self, payload: str) -> tuple[int, dict]:
        p = subprocess.run([str(rust_bridge.resolve_forge_bin()), "explore"], input=payload, capture_output=True,
                           text=True, preexec_fn=_small_stack(), timeout=120)
        self.assertEqual(p.stdout.count("\n"), 1, p.stdout[:300] + p.stderr[:300])
        return p.returncode, json.loads(p.stdout)

    def _serve(self, *payloads: str, unparsed: tuple[int, ...] = ()) -> list[dict]:
        """Run `serve` on `payloads`; the responses at `unparsed` are for lines the JSON parser
        rejects (inline, too deep), which carry no `req_id`. Every other response has its own."""
        lines = "".join('{"req_id":%d,"cmd":"explore","payload":%s}\n' % (i, pl) for i, pl in enumerate(payloads))
        p = subprocess.run([str(rust_bridge.resolve_forge_bin()), "serve"], input=lines, capture_output=True,
                           text=True, preexec_fn=_small_stack(), timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr[:300])
        out = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual(len(out), len(payloads), p.stdout[:300])
        for i, o in enumerate(out):
            if i in unparsed:
                self.assertNotIn("req_id", o, o)
                self.assertEqual((o.get("error_kind"), o.get("message")), ("tool", "JSON nesting depth exceeded"), o)
            else:
                self.assertEqual(o.get("req_id"), i, o)
        return out

    def test_depth_boundary_is_the_inline_one_in_oneshot_and_serve(self) -> None:
        # One-shot: `init` sits at nesting 2 and the leaf's elements at n + 3 <= 4096. In `serve` the
        # payload is one level deeper. Both encodings must flip at the same n, with a tool error
        # (never an abort, also with a 1 MiB stack).
        for mode, last_ok in (("oneshot", 4093), ("serve", 4092)):
            for n in (last_ok - 1, last_ok, last_ok + 1, last_ok + 4):
                with self.subTest(mode=mode, n=n):
                    got = {}
                    for dag in (False, True):
                        payload = _explore_payload(_deep_semantics(n, dag))
                        if mode == "oneshot":
                            code, out = self._oneshot(payload)
                        else:
                            unparsed = (0,) if n > last_ok and not dag else ()
                            out = self._serve(payload, _explore_payload(_deep_semantics(0, False)), unparsed=unparsed)
                            self.assertEqual(out[1]["status"], "VERIFIED", out[1])
                            out = out[0]
                            out.pop("req_id", None)
                            code = 2 if "error_kind" in out else 0
                        if n <= last_ok:
                            self.assertEqual(code, 0, out)
                            self.assertEqual(out["status"], "VIOLATION" if n % 2 else "VERIFIED", out)
                        else:
                            self.assertEqual(code, 2, out)
                            self.assertEqual(out["error_kind"], "tool", out)
                            self.assertNotIn("status", out)
                        got[dag] = out if n <= last_ok else code
                    self.assertEqual(got[False], got[True])

    # Defined on Linux only (RLIMIT_AS is not enforced elsewhere); a skip would break the
    # skipped=0 checks of the macOS jobs.
    if sys.platform.startswith("linux"):

        def test_command_thread_that_cannot_start_is_a_tool_error(self) -> None:
            # Under a 48 MiB address-space limit the 64 MiB command thread cannot be created. The worker
            # must not fall back to its (here 1 MiB) main-thread stack, where this valid request aborts.
            import resource

            small_stack = _small_stack()

            def limit() -> None:
                small_stack()
                resource.setrlimit(resource.RLIMIT_AS, (48 << 20, resource.getrlimit(resource.RLIMIT_AS)[1]))

            p = subprocess.run([str(rust_bridge.resolve_forge_bin()), "explore"],
                               input=_explore_payload(_deep_semantics(4092, True)), capture_output=True, text=True,
                               preexec_fn=limit, timeout=120)
            self.assertEqual(p.returncode, 2, p.stdout[:300] + p.stderr[-300:])
            out = json.loads(p.stdout)
            self.assertEqual(out["error_kind"], "tool", out)
            self.assertIn("cannot start the xiryu-forge command thread", out["message"])

    @requires_cadical
    @requires_kernel
    def test_parallel_workers_handle_the_deepest_trees_with_a_small_default_thread_stack(self) -> None:
        # `tv`, `verify-spec` and `refine` encode each obligation on scoped worker threads, which
        # recurse once per nesting level; `RUST_MIN_STACK` (the default for spawned threads) must
        # not decide whether the deepest accepted tree aborts the worker.
        n = 4091  # the deepest `imp` chain an action effect accepts in a one-shot `tv` request
        tab = [["lit", True, True, 0]] + [["imp", ["const", False], i] for i in range(n)]

        def spec(effect: object, forbid: object) -> dict:
            return {"mode": "bmc", "steps": 2,
                    "decls": [{"name": "a", "kind": "bool", "values": []}, {"name": "b", "kind": "bool", "values": []}],
                    "atoms": [["a", None], ["b", None]], "inits": [["lit", False, False, 0]], "rules": [],
                    "transitions": [],
                    "actions": [{"name": "go", "guard": ["const", True], "effect": effect},
                                {"name": "stay", "guard": ["const", True], "effect": ["lit", True, True, 1]}],
                    "forbids": [forbid], "eventuallies": [], "always_eventuallies": [], "justices": [],
                    "compassions": [], "ast_nodes": tab}

        shallow = ["lit", True, True, 0]
        sem = {"mode": "bmc", "horizon": 2, "vars": [{"name": "a", "kind": "bool"}, {"name": "b", "kind": "bool"}],
               "init": ["cur", "a", False], "assume": ["const", True], "bad": ["cur", "b", True],
               "transitions": [{"name": "go", "label": "go", "rel": ["next", "a", True]},
                               {"name": "stay", "label": "stay", "rel": ["next", "b", True]}],
               "eventuallies": [], "always_eventuallies": [], "justices": [], "compassions": []}
        requests = {
            "tv": ({"semantics": sem, "spec": spec(n, ["lit", True, False, 1])}, "FAIL"),
            "verify-spec": (spec(shallow, n), "VIOLATION"),
            "refine": ({"design": spec(n, ["lit", True, False, 1]), "req": spec(shallow, ["lit", True, False, 1]),
                        "mapping_predicates": [["lit", True, False, 0], ["lit", True, False, 1]]}, "OK"),
        }
        argv = ["--cadical", runner.find_cadical(), "--kernel", str(runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")),
                "--threads", "2"]
        env = dict(os.environ, RUST_MIN_STACK=str(1 << 20))
        for cmd, (payload, status) in requests.items():
            with self.subTest(cmd):
                p = subprocess.run([str(rust_bridge.resolve_forge_bin()), cmd, *argv], input=json.dumps(payload),
                                   capture_output=True, text=True, env=env, preexec_fn=_small_stack(), timeout=120)
                self.assertEqual(p.returncode, 0, p.stdout[:300] + p.stderr[-300:])
                self.assertEqual(json.loads(p.stdout)["status"], status, p.stdout[:300])

    def test_malformed_tables_are_tool_errors_and_serve_continues(self) -> None:
        good = _explore_payload(_deep_semantics(2, True))
        bad = {
            "forward reference": ([["cur", "a", False], ["not", 2], ["not", 0]], 1, "out of range"),
            "self reference": ([["cur", "a", False], ["not", 1]], 1, "out of range"),
            "negative reference": ([["cur", "a", False]], -1, "out of range"),
            "entry is a reference": ([["cur", "a", False], 0], 1, "must be JSON array"),
            "table not an array": ({"0": 1}, 0, "ast_nodes must be a JSON array"),
        }
        for label, (tab, root, msg) in bad.items():
            with self.subTest(label):
                sem = json.loads(_deep_semantics(0, True))
                sem["ast_nodes"], sem["init"] = tab, root
                payload = _explore_payload(json.dumps(sem))
                code, out = self._oneshot(payload)
                self.assertEqual(code, 2, out)
                self.assertEqual(out["error_kind"], "tool", out)
                self.assertIn(msg, out["message"])
                self.assertNotIn("status", out)
                first, second = self._serve(payload, good)
                self.assertEqual((first["error_kind"], first["message"]), (out["error_kind"], out["message"]))
                self.assertEqual(second["status"], "VERIFIED", second)
        # A reference where no table was sent.
        sem = json.loads(_deep_semantics(0, False))
        sem["init"] = 0
        code, out = self._oneshot(_explore_payload(json.dumps(sem)))
        self.assertEqual((code, out["error_kind"]), (2, "tool"), out)
        self.assertIn("without ast_nodes table", out["message"])


if __name__ == "__main__":
    unittest.main()

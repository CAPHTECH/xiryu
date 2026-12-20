"""Active stdio conformance driver (`xiryu-forge/delegate.py conformance`) and static contract export.

Phase 4 of issue #29.  `conformance SPEC OBS --cmd CMD` starts the implementation command named by
the user (and nothing else), drives it over a minimal JSON-lines protocol on stdin/stdout
(`handshake` / `reset` / `step` / barrier-synchronised `parallel`), projects every reported raw
JSON state onto the abstract `.xry` state with the same fail-closed `obs.toml` projection as
`trace refine`, and checks each answer against the spec:

* `applied`  -- the spec action's guard must hold and its effect (with the automatic frame) and
  `trans` must explain the new abstract state (an abstract self-loop also needs `rank` to drop);
* `rejected` -- a legitimate business refusal: the abstract state must stay unchanged (no `rank`
  requirement). With --require-enabled, refusing a certainly enabled action fails;
* `error`    -- always a violation (`IMPLEMENTATION_ERROR`);
* `parallel` -- the outcomes and the final state must be explained by some serial order of the
  fired actions (linearizability of one barrier-synchronised firing);
* Existential enabledness -- an action that was tried while its spec guard held in every belief
  state must be `applied` at least once over the run (`NEVER_APPLIED`), so an implementation that
  rejects everything does not conform trivially.

`conformance SPEC --export-contracts PATH` writes every action's pre/post-condition (source text
and a language-independent JSON AST) without running anything.

Every pass is `CONFORMS` (dynamic conformance of the driven runs, never a proof).  Driver or
protocol errors, timeouts and crashes of the implementation exit 2 and never yield `CONFORMS`.
"""
from __future__ import annotations

import itertools
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import agent_output
import annotation_reader
import bmc_compiler as bc
import domain_engine
from declarative_schema import DeclarativeSchema, resolve_declarative_schema
import domain_tv
import runner
import rust_bridge
import trace_check
import test_plan
import stateful_pbt
import pbt_search
import trace_refine as tr

SCHEMA_VERSION = "xiryu-conformance/v1"
CONTRACTS_SCHEMA = "xiryu-contracts/v1"
PROTOCOL = "xiryu-stdio/v1"
ROLE_KEY = "x.conformance.role"
ROLES = ("input", "internal", "env")
OUTCOMES = ("applied", "rejected", "error")

DEFAULT_EPISODES = 20
DEFAULT_DEPTH = 8
DEFAULT_TIMEOUT = 10.0
DEFAULT_PARALLEL_RATE = 0.25
MAX_EPISODES = 10_000
MAX_DEPTH = 1_000
MAX_LINE_BYTES = 1 << 20  # one protocol response line
STDERR_TAIL_BYTES = 4096
MAX_PAIR_STATES = 65_536  # abstract states enumerated for the static parallel-pair analysis
MAX_SUCCESSOR_ENUM = 65_536  # assignments of an action's written variables enumerated per state
MAX_CHECKS = 5_000_000  # state-pair checks per run
MAX_LOG_DETAIL = 300
MAX_QUEUED_LINES = 8
MAX_PAIR_CHECKS = 2_000_000  # separate budget of the static parallel-pair analysis

REASON_IMPLEMENTATION_ERROR = "IMPLEMENTATION_ERROR"
REASON_ENABLED_REJECTED = "ENABLED_REJECTED"
REASON_REJECTED_STATE_CHANGED = "REJECTED_STATE_CHANGED"
REASON_NON_LINEARIZABLE = "NON_LINEARIZABLE"
REASON_NEVER_APPLIED = "NEVER_APPLIED"
REASON_UNDRIVEN_ENV = "UNDRIVEN_ENV"


class _Violation(Exception):
    def __init__(self, status: str, reason: str, detail: str, *, observed: Any = None, belief: Any = None):
        super().__init__(detail)
        self.status = status
        self.reason = reason
        self.detail = detail
        self.observed = observed
        self.belief = belief


class _BudgetExceeded(runner.XiryuError):
    """The state-check budget ran out: no verdict (exit 2)."""


class _EnumTooLarge(runner.XiryuError):
    """An action writes too many variables to enumerate its successors: no verdict (exit 2)."""


def _short(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= MAX_LOG_DETAIL else text[: MAX_LOG_DETAIL - 3] + "..."


# ------------------------------------------------------------------ child process
class _Child:
    """The implementation process: argv list (no shell), own process group, bounded reads, timeouts."""

    def __init__(self, argv: list[str], timeout: float) -> None:
        self.argv = argv
        self.timeout = timeout
        # Bounded: a child that floods stdout blocks on its own pipe instead of growing our memory.
        self._lines: queue.Queue = queue.Queue(maxsize=MAX_QUEUED_LINES)
        self._stderr = bytearray()
        self._killed = False
        self.trailing: str | None = None
        self._stderr_lock = threading.Lock()
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                **domain_engine._popen_session_kwargs(),
            )
        except (OSError, ValueError) as e:
            raise runner.XiryuError(f"cannot start --cmd {argv[0]!r}: {getattr(e, 'strerror', None) or e}") from e
        domain_engine._ACTIVE_PGIDS.add(self.proc.pid)
        # One outstanding request at a time. Keep writes off the caller so a full
        # stdin pipe still has a deadline, without starting a thread per action.
        self._writes = queue.SimpleQueue()
        self._written = queue.SimpleQueue()
        self._t_in = threading.Thread(target=self._write_stdin, daemon=True)
        self._t_in.start()
        self._t_out = threading.Thread(target=self._read_stdout, daemon=True)
        self._t_err = threading.Thread(target=self._read_stderr, daemon=True)
        self._t_out.start()
        self._t_err.start()

    def _write_stdin(self) -> None:
        while (line := self._writes.get()) is not None:
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except (OSError, ValueError):
                self._written.put(False)
                return
            self._written.put(True)

    def _read_stdout(self) -> None:
        fd = self.proc.stdout.fileno()
        buf = bytearray()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    if nl > MAX_LINE_BYTES:
                        self._lines.put(("toolong", None))
                        return
                    self._lines.put(("line", bytes(buf[:nl])))
                    del buf[: nl + 1]
                if len(buf) > MAX_LINE_BYTES:
                    self._lines.put(("toolong", None))
                    return
        except OSError:
            pass
        if buf:
            self._lines.put(("partial", bytes(buf)))
        self._lines.put(("eof", None))

    def _read_stderr(self) -> None:
        fd = self.proc.stderr.fileno()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    return
                with self._stderr_lock:
                    self._stderr += chunk
                    if len(self._stderr) > STDERR_TAIL_BYTES:
                        del self._stderr[: len(self._stderr) - STDERR_TAIL_BYTES]
        except OSError:
            return

    def stderr_tail(self) -> str:
        if self.proc.poll() is not None:
            self._t_err.join(timeout=1.0)  # let the reader drain what the exited child wrote last
        with self._stderr_lock:
            text = " ".join(bytes(self._stderr).decode("utf-8", errors="replace").split())
        if len(text) > MAX_LOG_DETAIL:
            text = "..." + text[-(MAX_LOG_DETAIL - 3):]  # the end of stderr is where the cause usually is
        return f" (stderr tail: {text})" if text else ""

    def _exit_note(self) -> str:
        try:
            code = self.proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            return ""
        return f" (exit code {code})"

    def request(self, msg: dict[str, Any], what: str) -> dict[str, Any]:
        line = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._writes.put(line)
        try:
            written = self._written.get(timeout=self.timeout)
        except queue.Empty:
            raise runner.XiryuError(
                f"implementation did not read {what} within {self.timeout:g}s (--timeout){self.stderr_tail()}"
            ) from None
        if not written:
            raise runner.XiryuError(
                f"implementation stopped reading stdin before {what}{self._exit_note()}{self.stderr_tail()}"
            )
        try:
            kind, data = self._lines.get(timeout=self.timeout)
        except queue.Empty:
            raise runner.XiryuError(
                f"implementation did not answer {what} within {self.timeout:g}s (--timeout){self.stderr_tail()}"
            ) from None
        if kind == "toolong":
            raise runner.XiryuError(f"implementation answer to {what} exceeds {MAX_LINE_BYTES} bytes")
        if kind in ("eof", "partial"):
            self._lines.put(("eof", None))
            note = " (an unterminated line was discarded)" if kind == "partial" else ""
            raise runner.XiryuError(
                f"implementation exited before answering {what}{note}{self._exit_note()}{self.stderr_tail()}"
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise runner.XiryuError(f"implementation answer to {what} is not UTF-8 ({e.reason})") from None
        obj = tr._loads_raw(text, f"implementation answer to {what}")
        if not isinstance(obj, dict):
            raise runner.XiryuError(f"implementation answer to {what} must be a JSON object")
        return obj

    def close(self) -> int | None:
        """EOF on stdin, wait for the exit; returns the exit code or None if it had to be killed."""
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        code: int | None
        try:
            code = self.proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            code = None
        # stdout carries only the protocol: anything written after the last answer is a protocol error.
        self._t_out.join(timeout=1.0)
        while True:
            try:
                kind, data = self._lines.get_nowait()
            except queue.Empty:
                break
            if kind == "eof":
                break
            if self.trailing is None:
                shown = "" if data is None else ": " + _short(data[:200].decode("utf-8", errors="replace"))
                self.trailing = {"line": "an unsolicited line", "partial": "an unterminated line",
                                 "toolong": "an oversized line"}[kind] + shown
        self.kill()
        return code

    def kill(self) -> None:
        if self._killed:
            return
        self._killed = True
        self._writes.put(None)
        domain_engine._kill_pid_or_proc(self.proc.pid, self.proc)
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        self._t_in.join(timeout=1.0)
        domain_engine._ACTIVE_PGIDS.discard(self.proc.pid)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


# ------------------------------------------------------------------ spec model
def _lit_vars(node: Any, *, nxt: bool) -> set[str]:
    return {n.atom[0] for n in bc._walk_ast(node) if isinstance(n, bc.LitNode) and n.is_next == nxt}


class _Model:
    def __init__(
        self,
        spec: bc.Spec,
        obs: tr.ObsConfig | None,
        roles: dict[str, str],
        naming: tr._Naming | None = None,
    ) -> None:
        self.spec = spec
        self.obs = obs
        self.roles = roles
        self.naming = naming
        self.decls = {d.name: d for d in spec.decls}
        self.names = tuple(d.name for d in spec.decls)
        # Issue #119 / #163: everything inside is internal (`@0.1`, `@a0.1`, or emitted `.xry` names for
        # declarative DSFLs); the protocol and the report use public / domain names, converted once when
        # sent / reported and once when received. Without maps or `--domain`, both tables are the identity.
        self.public = dict(spec.public_names)
        self.to_internal = {self.pub(a.name): a.name for a in spec.actions}
        self.user_rules = tuple(spec.rules[bc.domain_expr_count(spec):])
        self.actions = {a.name: a for a in spec.actions}
        self._fire_cache = {}
        self.budget_total = MAX_CHECKS
        self.budget = [MAX_CHECKS]
        self.writes: dict[str, tuple[str, ...]] = {}
        self.reads: dict[str, set[str]] = {}
        for a in spec.actions:
            frame = set(a.frame_vars)
            self.writes[a.name] = tuple(n for n in self.names if n not in frame)
            user_eff = a.effect.items[0] if a.frame_vars and isinstance(a.effect, bc.AndNode) else a.effect
            self.reads[a.name] = _lit_vars(a.guard, nxt=False) | _lit_vars(user_eff, nxt=False)

    def pub(self, name: str) -> str:
        if self.naming is not None:
            if name in self.naming.action_display:
                return self.naming.action_display[name]
            if name in self.naming.var_display:
                return self.naming.var_display[name]
        return self.public.get(name, name)

    def pub_state(self, s: dict[str, Any] | None) -> dict[str, Any] | None:
        if s is None:
            return None
        if self.naming is not None:
            return self.naming.state(s)
        return {self.pub(k): v for k, v in s.items()}

    def _tick(self, n: int = 1) -> None:
        self.budget[0] -= n
        if self.budget[0] < 0:
            raise _BudgetExceeded(f"conformance checking exceeded {self.budget_total} state checks (no verdict)")

    def _domain(self, name: str) -> list[Any]:
        d = self.decls[name]
        return [False, True] if d.kind == "bool" else list(d.values)

    def rules_hold(self, s: dict[str, Any]) -> bool:
        return all(domain_tv._eval_a(r, s, None) for r in self.user_rules)

    def guard(self, act: str, s: dict[str, Any]) -> bool:
        return domain_tv._eval_a(self.actions[act].guard, s, None)

    def step_ok(self, act: str, s: dict[str, Any], c: dict[str, Any]) -> bool:
        self._tick()
        return domain_tv._eval_a(self.actions[act].effect, s, c) and all(
            domain_tv._eval_a(t, s, c, action=act) for t in self.spec.transitions
        )

    def successors(self, act: str, s: dict[str, Any]) -> list[dict[str, Any]]:
        """Every abstract s' with guard(s), effect(s, s'), `trans` and assume/rule (frame vars copied)."""
        if not self.guard(act, s):
            return []
        written = self.writes[act]
        doms = [self._domain(n) for n in written]
        total = 1
        for d in doms:
            total *= len(d)
        if total > MAX_SUCCESSOR_ENUM:
            raise _EnumTooLarge(
                f"action `{self.pub(act)}` writes {len(written)} variables ({total} assignments > {MAX_SUCCESSOR_ENUM}); "
                "parallel linearizability checking needs a smaller write set (no verdict)"
            )
        out = []
        for combo in itertools.product(*doms):
            c = dict(s)
            c.update(zip(written, combo))
            if self.step_ok(act, s, c) and self.rules_hold(c):
                out.append(c)
        return out

    def can_fire(self, act: str, s: dict[str, Any]) -> bool:
        """Guard true and some successor satisfying effect, `trans` and assume/rule.

        Searched with early exit and no size cap; only the state-check budget bounds it, and running out
        of it propagates (exit 2, no verdict) -- it is never read as "enabled" or "disabled".
        """
        if not self.guard(act, s):
            return False
        # Only the pure model query is reusable. Charge the same logical checks
        # on a hit, including for actions with no legal successor.
        key = (act, _key(s, self.names))
        cached = self._fire_cache.get(key)
        if cached is not None:
            possible, cost = cached
            self._tick(cost)
            return possible
        before = self.budget[0]
        possible = self._has_successor(act, s)
        if len(self._fire_cache) < 1024:
            self._fire_cache[key] = possible, before - self.budget[0]
        return possible

    def _has_successor(self, act, s):
        written = self.writes[act]
        for combo in itertools.product(*(self._domain(n) for n in written)):
            c = dict(s)
            c.update(zip(written, combo))
            if self.step_ok(act, s, c) and self.rules_hold(c):
                return True
        return False

    def all_states(self, limit: int) -> list[dict[str, Any]] | None:
        total = 1
        for n in self.names:
            total *= len(self._domain(n))
            if total > limit:
                return None
        out = []
        for combo in itertools.product(*(self._domain(n) for n in self.names)):
            s = dict(zip(self.names, combo))
            if self.rules_hold(s):
                out.append(s)
        return out


def _key(s: dict[str, Any], names: tuple[str, ...]) -> tuple:
    return tuple(s[n] for n in names)


def _pair_analysis(model: _Model, drivable: list[str]) -> list[dict[str, Any]]:
    """Action pairs worth firing in parallel, strongest first.

    A pair (a, b) (a == b allowed) is INTERFERING when one writes a variable the other reads or
    writes. Over every abstract state satisfying assume/rule (when there are at most
    MAX_PAIR_STATES) it is CONFLICT when firing one can disable the other, and NON-COMMUTATIVE when
    the two serial orders reach different state sets -- the same notions `structure` audits with
    SAT, decided here by explicit enumeration (pure Python, no solver).
    """
    pairs = []
    for i, a in enumerate(drivable):
        for b in drivable[i:]:
            wa, wb = set(model.writes[a]), set(model.writes[b])
            if wa & (wb | model.reads[b]) or wb & (wa | model.reads[a]):
                pairs.append([a, b, "INTERFERING"])
    states = model.all_states(MAX_PAIR_STATES)
    saved = model.budget[0], model.budget_total
    model.budget[0] = model.budget_total = MAX_PAIR_CHECKS
    try:
        _classify_pairs(model, pairs, states)
    except (_BudgetExceeded, _EnumTooLarge):
        # Only these two, and only here: the classification orders the parallel firings and never decides a
        # verdict, so pairs it could not classify stay INTERFERING. Every other error propagates.
        pass
    finally:
        model.budget[0], model.budget_total = saved
    rank = {"CONFLICT": 0, "NON-COMMUTATIVE": 1, "INTERFERING": 2}
    pairs.sort(key=lambda p: rank[p[2]])
    return [{"pair": [p[0], p[1]], "kind": p[2], "fired": 0} for p in pairs]


def _classify_pairs(model: _Model, pairs: list[list[str]], states: list[dict[str, Any]] | None) -> None:
    if states is not None:
        for p in pairs:
            a, b = p[0], p[1]
            for s in states:
                if not (model.guard(a, s) and model.guard(b, s)):
                    continue
                sa, sb = model.successors(a, s), model.successors(b, s)
                if any(not model.guard(b, x) for x in sa) or any(not model.guard(a, x) for x in sb):
                    p[2] = "CONFLICT"
                    break
                ab = {_key(y, model.names) for x in sa for y in model.successors(b, x)}
                ba = {_key(y, model.names) for x in sb for y in model.successors(a, x)}
                if ab != ba:
                    p[2] = "NON-COMMUTATIVE"


# ------------------------------------------------------------------ inputs
def _read_roles(spec: bc.Spec, spec_text: str, base_dir: Path | None, source_name: str | None) -> dict[str, str]:
    anns = annotation_reader._read_validated_xry_annotations(spec, spec_text, base_dir, source_name)
    roles: dict[str, str] = {}
    for a in spec.actions:
        ann = anns.by_action.get(a.name)
        role = (ann.ext or {}).get(ROLE_KEY) if ann is not None else None
        if role is None:
            role = "input"
        if role not in ROLES:
            raise runner.XiryuError(
                f"action `{bc.public_name(spec, a.name)}`: `#: {ROLE_KEY}: {role}` must be one of {', '.join(ROLES)}"
            )
        roles[a.name] = role
    return roles


def _resolve_dsl_action_annotation(
    label: str,
    by_action: dict[str, Any],
    base_labels: set[str],
) -> Any:
    """Resolve an expanded declarative action label (e.g. `close by alice`,
    `grant(alice, doc1) by ops`, `step__0`) back to its source transition/action annotation."""
    ann = by_action.get(label)
    if ann is not None:
        return ann
    base = label.rsplit(" by ", 1)[0] if " by " in label else label
    ann = by_action.get(base)
    if ann is not None:
        return ann
    if "(" in base:
        head = base.split("(", 1)[0]
        ann = by_action.get(head)
        if ann is not None:
            return ann
    m = re.match(r"^(.+?)(?:__k\d+(?:_\d+)*|(?:__\d+)+)$", base)
    if m:
        stem = m.group(1)
        if stem not in base_labels:
            ann = by_action.get(stem)
            if ann is not None:
                return ann
    return None


def _read_dsl_roles(
    spec: bc.Spec,
    naming: tr._Naming,
    schema: Any,
    spec_text: str,
    base_dir: Path | None,
    source_name: str | None,
) -> dict[str, str]:
    anns = annotation_reader.read_dsl_annotations(
        spec_text, schema, base_dir=base_dir, source_name=source_name
    )
    base_labels = {
        lbl.rsplit(" by ", 1)[0] if " by " in lbl else lbl
        for lbl in naming.action_display.values()
    }
    roles: dict[str, str] = {}
    for a in spec.actions:
        label = naming.action_display[a.name]
        ann = _resolve_dsl_action_annotation(label, anns.by_action, base_labels)
        role = (ann.ext or {}).get(ROLE_KEY) if ann is not None else None
        if role is None:
            role = "input"
        if role not in ROLES:
            raise runner.XiryuError(
                f"action `{label}`: `#: {ROLE_KEY}: {role}` must be one of {', '.join(ROLES)}"
            )
        roles[a.name] = role
    return roles


def load_declarative_conformance_spec(
    spec_text: str,
    domain: str | DeclarativeSchema,
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    command_label: str = "conformance --domain",
) -> tuple[bc.Spec, Any, tr._Naming, dict[str, str], Any]:
    """Compile a declarative `.dsl` spec to `.xry` + `BSemantics`, run 1-step DRAT translation
    validation covering every transition unconditionally (`include_transitions=True`), validate
    unambiguous domain <-> `.xry` action/variable/enum naming (`_Naming`), and read `#: x.conformance.role:`."""
    import declarative_domain as dd

    schema = dd.resolve_declarative_schema(domain, command_label) if isinstance(domain, str) else domain
    decl_spec = dd.parse_declarative_spec(schema, spec_text, base_dir=base_dir, source_name=source_name)
    xry_text = dd.emit_xry(decl_spec)
    parsed_xry = _parse_spec(xry_text, None, source_name)
    sem_b = domain_tv.parse_semantics(dd.build_semantics(decl_spec))
    tv = domain_tv.validate_translation(sem_b, parsed_xry, include_transitions=True)
    if tv.status == domain_tv.TV_FAIL:
        raise domain_engine.DomainMismatchError(
            f"DOMAIN MISMATCH: 1-step translation validation failed on {source_name or '<spec>'} "
            f"(declarative domain '{schema.name}'): {tv.reason}"
        )
    if tv.status != domain_tv.TV_PASS:
        raise runner.XiryuError(
            f"translation validation did not complete on {source_name or '<spec>'}: {tv.reason}"
        )
    naming = tr._Naming(decl_spec, parsed_xry)
    roles = _read_dsl_roles(parsed_xry, naming, schema, spec_text, base_dir, source_name)
    return parsed_xry, decl_spec, naming, roles, tv


def _parse_spec(spec_text: str, base_dir: Path | None, source_name: str | None) -> bc.Spec:
    """Parse the `.xry` spec (maps and indexed actions included, Issue #119)."""
    return rust_bridge.parse_spec_rust(spec_text, base_dir, source_name)


def _load(spec_arg: str) -> tuple[str, bc.Spec, Path | None, str | None]:
    if trace_check._is_stdin_target(spec_arg):
        raise runner.XiryuError("SPEC must be a file")
    spec_path = Path(spec_arg)
    spec_text = runner._read_input(spec_path)
    base_dir, source_name = runner.include_base(spec_path)
    spec = _parse_spec(spec_text, base_dir, source_name)
    return spec_text, spec, base_dir, source_name


def _check_keys(obj: dict[str, Any], allowed: set[str], required: set[str], what: str) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        raise runner.XiryuError(f"implementation answer to {what}: unknown key(s) {', '.join(extra)}")
    missing = sorted(required - set(obj))
    if missing:
        raise runner.XiryuError(f"implementation answer to {what}: missing key(s) {', '.join(missing)}")


def _outcome(obj: dict[str, Any], what: str) -> tuple[str, str | None]:
    out = obj.get("outcome")
    if out not in OUTCOMES:
        raise runner.XiryuError(f"implementation answer to {what}: `outcome` must be one of {', '.join(OUTCOMES)}")
    detail = obj.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise runner.XiryuError(f"implementation answer to {what}: `detail` must be a string")
    return out, detail


# ------------------------------------------------------------------ driver
class _Episode:
    def __init__(self) -> None:
        self.belief: list[dict[str, Any]] = []
        self.raw: Any = None
        self.ghost: dict[str, Any] | None = None
        self.rank: int | None = None
        self.log: list[dict[str, Any]] = []
        self.deadlock_probed = False


class _Driver:
    def __init__(self, model: _Model, child: _Child, *, check_init: bool, require_enabled: bool = False) -> None:
        self.m = model
        self.child = child
        self.check_init = check_init
        self.require_enabled = require_enabled
        self.n_steps = 0
        self.n_parallel = 0
        self.stats = {
            a: {"role": model.roles[a], "attempted": 0, "attempted_enabled": 0, "applied": 0, "rejected": 0}
            for a in model.actions
        }

    # -- projection -------------------------------------------------------------------------
    def _observe(self, ep: _Episode, raw: Any, where: str, *, first: bool):
        try:
            image, ghost, rank = tr._project(self.m.obs, raw, None if first else ep.raw, None if first else ep.ghost, where)
        except tr._StepFailure as e:
            # `e.detail` already names cells publicly (`ObsConfig.labels`) and shows raw JSON as is.
            raise _Violation("INVALID_TRACE", e.reason, f"{where}: {e.detail}") from None
        if rank is not None and rank < 0:
            raise _Violation("CONFORMANCE_VIOLATED", tr.REASON_RANK_NEGATIVE, f"{where}: rank = {rank} < 0 (RankNonNeg)",
                             observed=image)
        cands = [c for c in tr._candidates(self.m.spec, self.m.obs, image) if self.m.rules_hold(c)]
        if not cands:
            raise _Violation("CONFORMANCE_VIOLATED", tr.REASON_ASSUME_VIOLATED,
                             f"{where}: no abstract state consistent with the observation satisfies `assume`/`rule`",
                             observed=image, belief=ep.belief or None)
        return image, ghost, rank, cands

    def _advance(self, ep: _Episode, raw: Any, ghost: Any, rank: Any, belief: list[dict[str, Any]]) -> None:
        ep.raw, ep.ghost, ep.rank, ep.belief = raw, ghost, rank, belief

    # -- protocol ops -----------------------------------------------------------------------
    def handshake(self) -> dict[str, Any]:
        msg = {
            "op": "handshake",
            "protocol": PROTOCOL,
            "actions": [{"name": self.m.pub(a), "role": self.m.roles[a]} for a in self.m.actions],
        }
        resp = self.child.request(msg, "handshake")
        _check_keys(resp, {"protocol", "env", "parallel"}, {"protocol"}, "handshake")
        if resp["protocol"] != PROTOCOL:
            raise runner.XiryuError(f"implementation speaks protocol {resp['protocol']!r}, expected {PROTOCOL!r}")
        env = resp.get("env", [])
        if not isinstance(env, list) or not all(isinstance(x, str) for x in env):
            raise runner.XiryuError("implementation answer to handshake: `env` must be a list of action names")
        # Received names are public: resolved once here; one that does not resolve is a protocol violation.
        env_int = [self.m.to_internal.get(x) for x in env]
        bad = [x for x, a in zip(env, env_int) if a is None or self.m.roles.get(a) != "env"]
        if bad:
            raise runner.XiryuError(
                f"implementation answer to handshake: `env` names {', '.join(bad)}, which are not env-role spec actions"
            )
        env = env_int
        par = resp.get("parallel", False)
        if not isinstance(par, bool):
            raise runner.XiryuError("implementation answer to handshake: `parallel` must be a boolean")
        return {"env": sorted(set(env), key=list(self.m.actions).index), "parallel": par}

    def reset(self, ep: _Episode, e_idx: int) -> None:
        resp = self.child.request({"op": "reset"}, f"reset (episode {e_idx})")
        _check_keys(resp, {"state"}, {"state"}, "reset")
        where = f"episode {e_idx} reset"
        ep.log.append({"op": "reset", "state": resp["state"]})
        image, ghost, rank, cands = self._observe(ep, resp["state"], where, first=True)
        b0 = cands if not self.check_init else [c for c in cands if all(domain_tv._eval_a(i, c, None) for i in self.m.spec.inits)]
        if not b0:
            raise _Violation("CONFORMANCE_VIOLATED", tr.REASON_INIT_VIOLATED,
                             f"{where}: no abstract state consistent with the reset state satisfies `init`", observed=image)
        self._advance(ep, resp["state"], ghost, rank, b0)

    def step(self, ep: _Episode, e_idx: int, t: int, act: str) -> bool:
        shown = self.m.pub(act)  # the name sent over the protocol and shown in the report
        what = f"step `{shown}` (episode {e_idx}, step {t})"
        # Existential enabledness counts only tries where the spec could really fire `act`: guard true and
        # some successor satisfying effect / `trans` / `assume` in every belief state.
        certain = all(self.m.can_fire(act, s) for s in ep.belief)
        st = self.stats[act]
        st["attempted"] += 1
        if certain:
            st["attempted_enabled"] += 1
        resp = self.child.request({"op": "step", "action": shown}, what)
        outcome, detail = _outcome(resp, what)
        _check_keys(resp, {"outcome", "state", "detail"}, set() if outcome == "error" else {"state"}, what)
        self.n_steps += 1
        ep.log.append({"op": "step", "action": shown, "outcome": outcome, "state": resp.get("state"), "detail": detail})
        where = f"episode {e_idx} step {t} (`{shown}` {outcome})"
        if outcome == "error":
            raise _Violation("CONFORMANCE_VIOLATED", REASON_IMPLEMENTATION_ERROR,
                             f"{where}: the implementation reported an error" + (f": {_short(detail)}" if detail else ""),
                             belief=ep.belief)
        image, ghost, rank, cands = self._observe(ep, resp["state"], where, first=False)
        if outcome == "rejected":
            st["rejected"] += 1
            prev = {_key(s, self.m.names) for s in ep.belief}
            nb = [c for c in cands if _key(c, self.m.names) in prev]
            if not nb:
                raise _Violation("CONFORMANCE_VIOLATED", REASON_REJECTED_STATE_CHANGED,
                                 f"{where}: a rejected request changed the abstract state", observed=image, belief=ep.belief)
            if self.require_enabled and certain:
                raise _Violation("CONFORMANCE_VIOLATED", REASON_ENABLED_REJECTED,
                                 f"{where}: the action could fire in every possible pre-state",
                                 observed=image, belief=ep.belief)
        else:
            st["applied"] += 1
            enabled = [s for s in ep.belief if self.m.guard(act, s)]
            if not enabled:
                raise _Violation("CONFORMANCE_VIOLATED", tr.REASON_GUARD_FALSE,
                                 f"{where}: applied, but the spec guard of `{shown}` is false in every belief state",
                                 observed=image, belief=ep.belief)
            stutter_ok = self.m.obs.rank is None or (rank is not None and ep.rank is not None and rank < ep.rank)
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
                    raise _Violation("CONFORMANCE_VIOLATED", tr.REASON_STUTTER_NOT_DECREASING,
                                     f"{where}: abstract state unchanged but rank does not decrease ({ep.rank} -> {rank})",
                                     observed=image, belief=ep.belief)
                raise _Violation("CONFORMANCE_VIOLATED", tr.REASON_EFFECT_MISMATCH,
                                 f"{where}: the new state does not match `{shown}` effect, auto-frame or `trans`",
                                 observed=image, belief=ep.belief)
        self._advance(ep, resp["state"], ghost, rank, nb)
        return certain

    def parallel(self, ep: _Episode, e_idx: int, t: int, acts: list[str]) -> list[str] | None:
        shown = [self.m.pub(a) for a in acts]  # the names sent over the protocol and shown in the report
        what = f"parallel {' || '.join(shown)} (episode {e_idx}, step {t})"
        # Existential enabledness counts parallel tries too, per action: an action counts as tried while
        # enabled if the spec can fire it in every belief state and still after every other fired action
        # (so a legitimate loss of a CONFLICT race, e.g. `book` after `close`, does not count).
        for i, a in enumerate(acts):
            st = self.stats[a]
            st["attempted"] += 1
            pre = list(ep.belief)
            after_others = [c for j, b in enumerate(acts) if j != i for s in pre for c in self.m.successors(b, s)]
            if all(self.m.can_fire(a, x) for x in pre + after_others):
                st["attempted_enabled"] += 1
        resp = self.child.request({"op": "parallel", "actions": shown}, what)
        if not isinstance(resp.get("results"), list) or len(resp["results"]) != len(acts):
            raise runner.XiryuError(f"implementation answer to {what}: `results` must be a list of {len(acts)} objects")
        outcomes, details = [], []
        for r in resp["results"]:
            if not isinstance(r, dict):
                raise runner.XiryuError(f"implementation answer to {what}: each result must be an object")
            _check_keys(r, {"outcome", "detail"}, {"outcome"}, what)
            o, d = _outcome(r, what)
            outcomes.append(o)
            details.append(d)
        has_error = "error" in outcomes
        _check_keys(resp, {"results", "state"}, set() if has_error else {"state"}, what)
        self.n_parallel += 1
        ep.log.append({"op": "parallel", "actions": shown, "outcomes": outcomes, "state": resp.get("state"),
                       "details": details})
        where = f"episode {e_idx} step {t} ({' || '.join(f'`{a}` {o}' for a, o in zip(shown, outcomes))})"
        if has_error:
            i = outcomes.index("error")
            raise _Violation("CONFORMANCE_VIOLATED", REASON_IMPLEMENTATION_ERROR,
                             f"{where}: the implementation reported an error for `{shown[i]}`"
                             + (f": {_short(details[i])}" if details[i] else ""), belief=ep.belief)
        image, ghost, rank, cands = self._observe(ep, resp["state"], where, first=False)
        cand_keys = {_key(c, self.m.names): c for c in cands}
        reach: dict[tuple, dict[str, Any]] = {}
        witness: list[str] | None = None
        for perm in dict.fromkeys(itertools.permutations(range(len(acts)))):
            frontier = {_key(s, self.m.names): s for s in ep.belief}
            for i in perm:
                if outcomes[i] == "rejected":
                    continue
                nxt: dict[tuple, dict[str, Any]] = {}
                for s in frontier.values():
                    for c in self.m.successors(acts[i], s):
                        nxt[_key(c, self.m.names)] = c
                frontier = nxt
            hit = {k: v for k, v in frontier.items() if k in cand_keys}
            if hit and witness is None:
                witness = [acts[i] for i in perm]
            reach.update(hit)
        for a, o in zip(acts, outcomes):
            self.stats[a]["applied" if o == "applied" else "rejected"] += 1
        if not reach:
            raise _Violation("CONFORMANCE_VIOLATED", REASON_NON_LINEARIZABLE,
                             f"{where}: no serial order of the fired actions explains the outcomes and the final state",
                             observed=image, belief=ep.belief)
        self._advance(ep, resp["state"], ghost, rank, list(reach.values()))
        ep.log[-1]["linearization"] = None if witness is None else [self.m.pub(a) for a in witness]
        return witness


def _planned_case(drv, ep, index, case, result, undriven, check_properties, probe_enabled, generated=None):
    model = drv.m
    purpose = case["purpose"]
    result["status"] = "RUNNING"

    def observe():
        reason = test_plan.observe(model, ep, result, check_properties)
        if reason:
            status = "INCOMPLETE" if reason == "PROPERTY_UNCERTAIN" else "CONFORMANCE_VIOLATED"
            raise _Violation(status, reason, f"case {case['id']}: {result['observations'][-1]['forbids']}",
                             belief=ep.belief)

    drv.reset(ep, index)
    observe()
    for pos, step in enumerate(case["steps"] if generated is None else generated, 1):
        act = model.to_internal[step["action"]]
        if act in undriven:
            raise _Violation("INCOMPLETE", REASON_UNDRIVEN_ENV, f"cannot drive {step['action']}")
        target = "before" in case and pos == len(case["steps"])
        if target:
            states = [model.pub_state(s) for s in ep.belief]
            if case["before"] not in states:
                raise _Violation("INCOMPLETE", "PATH_NOT_REACHED", "target pre-state was not reached")
            if len(states) != 1:
                raise _Violation("INCOMPLETE", "CONDITION_UNCERTAIN", "target pre-state is not fully observed")
        drv.require_enabled = purpose in ("required_path", "strict_probe") or (target and purpose == "must_enable")
        probe = purpose in ("probe", "strict_probe") or (target and purpose == "boundary")
        certain = drv.step(ep, index, pos, act)
        if probe and certain:
            probe_enabled.add(act)
        observe()
        result["observations"][-1]["certainly_enabled"] = certain
        if not probe and ep.log[-1]["outcome"] == "rejected":
            raise _Violation("INCOMPLETE", "PATH_NOT_REACHED", f"{step['action']} was not applied")
    result["status"] = "PASS"


def _choose(rng: random.Random, model: _Model, drivable: list[str], ep: _Episode, stats: dict, pairs: list[dict],
            parallel_rate: float) -> tuple[str, list[str]] | None:
    if pairs and parallel_rate > 0 and rng.random() < parallel_rate:
        enabled_all = [a for a in drivable if all(model.guard(a, s) for s in ep.belief)]
        ok = [p for p in pairs if p["pair"][0] in enabled_all and p["pair"][1] in enabled_all]
        if ok:
            fresh = [p for p in ok if p["fired"] == 0]
            p = rng.choice(fresh or ok)
            p["fired"] += 1
            return "parallel", list(p["pair"])
    action = pbt_search.random_action(rng, model, drivable, ep, stats)
    return ("step", [action]) if action is not None else None


def _scope(report: dict[str, Any]) -> tuple[str, str]:
    st = report["status"]
    s = report.get("stats") or {}
    und = report.get("undriven_env") or []
    unmodeled = (
        "runs, states and interleavings not driven"
        + (f", env actions the implementation did not declare ({', '.join(und)})" if und else "")
        + ", implementation behaviour the projection (obs.toml) does not read, anything not declared in the spec"
    )
    if st == "INCOMPLETE":
        return ("planned case incomplete: " + report["violation"]["reason_code"], unmodeled)
    selection = "fixed plan" if report["settings"]["seed"] is None else f"seed {report['settings']['seed']}"
    if st == "CONFORMS":
        return (
            f"{s.get('episodes', 0)} driven episode(s) ({s.get('steps', 0)} steps, {s.get('parallel', 0)} parallel firings, "
            f"depth <= {report['settings']['depth']}, {selection}) of the implementation conform to "
            "the spec through the projection; dynamic conformance, not a proof",
            unmodeled,
        )
    if st == "COVERAGE_INSUFFICIENT":
        return (
            "the driven episodes conform, but some drivable action was never applied (--require-action-coverage); "
            "dynamic conformance, not a proof",
            unmodeled,
        )
    v = report.get("violation") or {}
    if st == "CONFORMANCE_VIOLATED":
        if v.get("episode") is None:
            return (
                f"the driven episodes never applied an action the spec enabled ({v.get('reason_code')}); "
                "not a proof about other runs",
                unmodeled,
            )
        return (
            f"one driven run (episode {v.get('episode')}) that the spec does not explain ({v.get('reason_code')}); "
            "not a proof about other runs",
            unmodeled,
        )
    if st == "INVALID_TRACE":
        return (f"not a proof: a driven state could not be projected ({v.get('reason_code')}), conformance not judged",
                unmodeled)
    return ("not a proof (no verdict)", "everything")


def drive(
    spec_text: str,
    obs_text: str,
    argv: list[str],
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    obs_name: str = "obs",
    domain: str | None = None,
    episodes: int = DEFAULT_EPISODES,
    depth: int = DEFAULT_DEPTH,
    seed: int = 0,
    timeout: float = DEFAULT_TIMEOUT,
    parallel_rate: float | None = None,
    require_enabled: bool = False,
    plan_path: str | None = None,
    pbt: bool = False,
    pbt_strategy: str = "random",
    mutation_action: str | None = None,
    unit_guidance: dict | None = None,
    _replay_cache: dict | None = None,
    version: str | None = None,
    check_properties: bool = False,
    check_init: bool = True,
    require_action_coverage: bool = False,
) -> dict[str, Any]:
    """Drive `argv` through the spec; returns the `xiryu-conformance/v1` report (raises XiryuError on exit-2 errors)."""
    if not argv:
        raise runner.XiryuError("--cmd is empty")
    if not 1 <= episodes <= MAX_EPISODES:
        raise runner.XiryuError(f"--episodes must be in 1..{MAX_EPISODES}")
    if not 1 <= depth <= MAX_DEPTH:
        raise runner.XiryuError(f"--depth must be in 1..{MAX_DEPTH}")
    if not (timeout > 0 and timeout <= 3600):
        raise runner.XiryuError("--timeout must be in (0, 3600] seconds")
    if pbt:
        if pbt_strategy not in ("random", "coverage", "mutation") or (pbt_strategy == "mutation") != bool(mutation_action):
            raise runner.XiryuError("invalid PBT strategy or mutation action")
        if not domain or plan_path is not None or not check_init or parallel_rate not in (None, 0):
            raise runner.XiryuError("--pbt requires --domain, reset checks, serial execution and no --plan")
        require_enabled = check_properties = True
        parallel_rate = 0.0
    elif plan_path is not None:
        if not domain or not check_init or parallel_rate not in (None, 0) or require_enabled:
            raise runner.XiryuError("--plan requires --domain, reset checks, serial execution and case-specific policies")
        parallel_rate = 0.0
    elif check_properties:
        raise runner.XiryuError("--check-properties requires --plan or --pbt")
    if parallel_rate is None:
        parallel_rate = 0.0 if require_enabled else DEFAULT_PARALLEL_RATE
    if require_enabled and parallel_rate != 0:
        raise runner.XiryuError("--require-enabled needs serial execution (--parallel-rate 0)")
    if not 0 <= parallel_rate <= 1:
        raise runner.XiryuError("--parallel-rate must be in [0, 1]")
    naming: tr._Naming | None = None
    tv_info: dict[str, Any] | None = None
    action_name_mapping: dict[str, str] | None = None
    if domain is not None:
        schema = resolve_declarative_schema(domain, "conformance --domain")
        # A shrink session can share the validated translation, never the live
        # model, checking budget, driver process or its observations.
        compiled = None
        if _replay_cache is not None:
            schema_text = runner._read_input(schema.path)
            key = schema.path, schema_text, spec_text, base_dir, source_name
            compiled = _replay_cache.get(key)
        if compiled is None:
            compiled = load_declarative_conformance_spec(spec_text, schema, base_dir=base_dir, source_name=source_name)
            if _replay_cache is not None and stateful_pbt.self_contained(schema, schema_text, spec_text):
                _replay_cache[key] = compiled
        spec, _decl_spec, naming, roles, tv = compiled
        tv_info = {
            "status": tv.status,
            "obligations": len(tv.obligations),
            "transitions_included": True,
        }
        action_name_mapping = {naming.action_display[a.name]: a.name for a in spec.actions}
    else:
        spec = _parse_spec(spec_text, base_dir, source_name)
        roles = _read_roles(spec, spec_text, base_dir, source_name)
    if not spec.actions:
        raise runner.XiryuError("conformance needs a spec with `action` declarations (the driver fires actions)")
    # One rule for `obs.toml` names, shared with `trace refine`: with maps or `--domain`, cells/variables are
    # named publicly/by domain label and projection messages carry those labels.
    obs = tr.load_obs(obs_text, spec, obs_name, naming=naming)
    model = _Model(spec, obs, roles, naming=naming)

    report: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "status": None,
        "exit_code": None,
        "assurance": "dynamic conformance of the driven runs only; not a proof",
        "command": list(argv),
        "protocol": PROTOCOL,
        "settings": {"episodes": episodes, "depth": depth, "seed": seed, "timeout_s": timeout,
                     "parallel_rate": parallel_rate, "check_init": bool(check_init),
                     "require_action_coverage": bool(require_action_coverage)},
        "roles": {model.pub(a): r for a, r in roles.items()},
    }
    if require_enabled:
        report["settings"]["require_enabled"] = True
    if domain is not None:
        report["spec_domain"] = domain
        report["translation_validation"] = tv_info
        report["action_name_mapping"] = action_name_mapping
    cases = None
    if plan_path is not None or pbt:
        identity = test_plan.inputs(domain, spec_text, obs_text, _decl_spec, schema=schema)
        if pbt:
            if unit_guidance is not None and unit_guidance["inputs"] != identity:
                raise runner.XiryuError("unit review does not match PBT domain, model, spec or observations")
            plan = dict(schema=test_plan.SCHEMA, domain=domain, inputs=identity, cases=[], check_properties=True)
            digest = None
        else:
            plan, digest = test_plan.read(plan_path, domain, model.to_internal, identity, (MAX_EPISODES, MAX_DEPTH))
        check_properties = check_properties or plan.get("check_properties", False)
        cases = plan["cases"]
        valid = None
        for i, case in enumerate(cases):
            if "before" in case:
                before = case["before"]
                if valid is None:
                    valid = {model.pub(n): {json.dumps(model.pub_state({n: v})[model.pub(n)]) for v in model._domain(n)}
                             for n in model.names}
                if before.keys() != valid.keys() or any(type(v) not in (int, bool, str) or json.dumps(v) not in valid[n]
                                                        for n, v in before.items()):
                    raise runner.XiryuError(f"cases[{i}].before: expected complete domain state")
        probe_enabled = set()
        results = [test_plan.record(case) for case in cases]
        if not pbt:
            episodes = len(cases)
            depth = max(len(c["steps"]) for c in cases)
            report["settings"].update(episodes=episodes, depth=depth, seed=None)
        report["settings"]["check_properties"] = check_properties
        report["plan"] = {"document": plan, "sha256": digest, "version": version, "results": results,
                          "hidden": [model.pub(n) for n in obs.hidden],
                          "properties": len(spec.forbids) if check_properties else None}
        report["command"] = ["<external target>"]
    rng = random.Random(seed)
    violation: dict[str, Any] | None = None
    episodes_run = 0
    with domain_engine._install_termination_handlers():
        child = _Child(argv, timeout)
        try:
            drv = _Driver(model, child, check_init=check_init, require_enabled=require_enabled)
            hs = drv.handshake()
            report["handshake"] = {"env": [model.pub(a) for a in hs["env"]], "parallel": hs["parallel"]}
            undriven = [a for a, r in roles.items() if r == "env" and a not in hs["env"]]
            report["undriven_env"] = [model.pub(a) for a in undriven]
            drivable = [a.name for a in spec.actions if a.name not in undriven]
            if not drivable and (cases is None or pbt):
                raise runner.XiryuError(
                    "nothing to drive: every spec action is an env action the implementation did not declare (no verdict)"
                )
            if pbt:
                search = pbt_search.Search(model, drivable, rng, drv.stats, pbt_strategy, mutation_action,
                                           unit_guidance)
                observations = {}
            pairs = _pair_analysis(model, drivable) if hs["parallel"] and cases is None else []
            ep = _Episode()
            e_idx = t = 0
            for e_idx in range(episodes):
                try:
                    ep = _Episode()
                    t = 0
                    episodes_run += 1
                    if cases is not None:
                        generated = None
                        if pbt:
                            case = dict(id=f"pbt/{seed}/{e_idx}", purpose="strict_probe", steps=[])
                            cases.append(case)
                            results.append(test_plan.record(case))
                            generated = search.steps(ep, depth, case, results[-1])
                        _planned_case(drv, ep, e_idx, cases[e_idx], results[e_idx], undriven,
                                      check_properties, probe_enabled, generated)
                        if pbt:
                            stateful_pbt.share_observations(results[-1]["observations"], observations)
                        continue
                    drv.reset(ep, e_idx)
                    for t in range(1, depth + 1):
                        choice = _choose(rng, model, drivable, ep, drv.stats, pairs, parallel_rate)
                        if choice is None:
                            break
                        kind, acts = choice
                        if kind == "parallel":
                            drv.parallel(ep, e_idx, t, acts)
                        else:
                            drv.step(ep, e_idx, t, acts[0])
                except _Violation as v:
                    if cases is not None:
                        t = max(0, len(ep.log) - 1)
                        results[e_idx].update(status=v.status, reason=v.reason)
                    violation = {
                        "status": v.status,
                        "reason_code": v.reason,
                        "episode": e_idx,
                        "step": t,
                        "detail": v.detail,
                        "observed": model.pub_state(v.observed),
                        "prev_belief_size": len(v.belief) if v.belief is not None else None,
                        "prev_belief_sample": ([model.pub_state(x) for x in tr._sample(v.belief)]
                                               if v.belief is not None else None),
                        "log": ep.log if cases is None else [
                            {k: item[k] for k in ("op", "action", "outcome") if k in item}
                            for item in ep.log
                        ],
                    }
                    if pbt or v.status != "INCOMPLETE":
                        break
            exit_code = child.close()
        finally:
            child.kill()
    # Without a violation the verdict would be CONFORMS, so an unclean shutdown must not be ignored.
    if (cases is not None or violation is None) and exit_code is None:
        raise runner.XiryuError(f"implementation did not exit within {timeout:g}s after stdin was closed (killed; no verdict)")
    if (cases is not None or violation is None) and child.trailing is not None:
        raise runner.XiryuError(f"implementation wrote {child.trailing} to stdout after its last answer (no verdict)")
    if (cases is not None or violation is None) and exit_code != 0:
        raise runner.XiryuError(f"implementation exited with code {exit_code} (no verdict){child.stderr_tail()}")
    report["implementation_exit_code"] = exit_code

    if violation is None or violation["status"] == "INCOMPLETE":
        # Unreached witnesses must not create an acceptance obligation. An independent
        # probe with no successful application must still be reported even in a mixed plan.
        if cases is None:
            never = [a for a, s in drv.stats.items() if s["attempted_enabled"] > 0 and s["applied"] == 0]
        else:
            never = [a for a, st in drv.stats.items() if st["applied"] == 0 and a in probe_enabled]
        if never:
            violation = {
                "status": "CONFORMANCE_VIOLATED",
                "reason_code": REASON_NEVER_APPLIED,
                "episode": None,
                "step": None,
                "detail": (
                    f"action(s) {', '.join(model.pub(a) for a in never)} were tried while the spec guard held in every belief state but were "
                    "never applied (existential enabledness; an implementation that rejects them always does not conform)"
                ),
                "observed": None,
                "prev_belief_size": None,
                "prev_belief_sample": None,
                "log": [],
            }
    unapplied = [a for a in drivable if drv.stats[a]["applied"] == 0]
    if violation is not None:
        status = violation.pop("status")
        code = {"INVALID_TRACE": 5, "INCOMPLETE": 3}.get(status, 1)
    elif require_action_coverage and unapplied:
        status, code = "COVERAGE_INSUFFICIENT", 3
    else:
        status, code = "CONFORMS", 0
    report.update({
        "status": status,
        "exit_code": code,
        "stats": {
            "episodes": episodes_run,
            "steps": drv.n_steps,
            "parallel": drv.n_parallel,
            "applied": sum(s["applied"] for s in drv.stats.values()),
            "rejected": sum(s["rejected"] for s in drv.stats.values()),
        },
        "coverage": {
            "actions": {model.pub(a): st for a, st in drv.stats.items()},
            "actions_never_applied": [model.pub(a) for a in unapplied],
            "parallel_pairs": [{**p, "pair": [model.pub(a) for a in p["pair"]]} for p in pairs],
            "counted_over": "every driven step until the first violation",
        },
        "violation": violation,
    })
    if pbt:
        report["plan"]["sha256"] = test_plan.digest(stateful_pbt.encode(plan))
        if search.guidance is not None:
            report["settings"]["pbt_strategy"] = pbt_strategy
            report["coverage"]["guidance"] = search.guidance.summary()
            if mutation_action is not None:
                report["settings"]["mutation_action"] = mutation_action
    if cases is not None:
        if violation and violation["reason_code"] == REASON_NEVER_APPLIED:
            never_names = {model.pub(a) for a in never}
            for result in results:
                if result["status"] == "PASS" and any(row.get("certainly_enabled") and row["action"] in never_names
                                                      for row in result["observations"]):
                    result.update(status=status, reason=REASON_NEVER_APPLIED)
        report["coverage"]["plan"] = test_plan.summarize(results)
    scope, unmodeled = _scope(report)
    report["scope"], report["unmodeled"] = scope, unmodeled
    return report


# ------------------------------------------------------------------ static contract export
def _ast_json(node: Any, pub: Any = lambda n: n) -> Any:
    """The JSON AST of `node`; `pub` gives the public name of a variable or action (identity without maps)."""
    if isinstance(node, bc.BoolConst):
        return {"const": node.value}
    if isinstance(node, bc.LitNode):
        name, val = node.atom
        lit: dict[str, Any] = {"var": pub(name), "next": node.is_next}
        if val is not None:
            lit["eq"] = val
        return lit if node.positive else {"not": lit}
    if isinstance(node, bc.ActionTaken):
        lit = {"action_taken": pub(node.name)}
        return lit if node.positive else {"not": lit}
    if isinstance(node, bc.NotNode):
        return {"not": _ast_json(node.sub, pub)}
    if isinstance(node, bc.AndNode):
        return {"and": [_ast_json(x, pub) for x in node.items]}
    if isinstance(node, bc.OrNode):
        return {"or": [_ast_json(x, pub) for x in node.items]}
    if isinstance(node, bc.ImpNode):
        return {"implies": [_ast_json(node.lhs, pub), _ast_json(node.rhs, pub)]}
    if isinstance(node, bc.IffNode):
        j = {"iff": [_ast_json(node.lhs, pub), _ast_json(node.rhs, pub)]}
        return {"not": j} if node.negated else j
    raise runner.XiryuError(f"cannot export expression node {type(node).__name__}")


def _source_texts(spec_text: str, base_dir: Path | None, source_name: str | None) -> dict[str, Any]:
    """Directive texts in parse order (the order of the `init` lines / rules / transitions / forbids);
    action texts and every line by location `(file, line)`, which `Spec.actions`, `Spec.maps` and the
    origin tables (`action_origins`, `init_origins`) refer to. Names, parameters and keys are never read
    from the text: they come from the compiler's tables."""
    out: dict[str, Any] = {"init": [], "assume": [], "trans": [], "forbid": [], "action": {}, "line": {}}
    for sl in bc.resolve_includes(spec_text, base_dir=base_dir, source_name=source_name):
        line = bc.strip_inline_comment(sl.text).strip()
        loc = {"file": sl.file, "line": sl.line_no}
        out["line"][(sl.file, sl.line_no)] = (line, loc)
        if line.startswith("action "):
            # The same split as the compiler (`_parse_resolved`): pre/post source text only.
            _header, rest = line[7:].split(":", 1)
            guard, effect = rest.split("=>", 1)
            out["action"][(sl.file, sl.line_no)] = (guard.strip(), effect.strip(), loc)
        elif line.startswith(("rule ", "assume ")):
            out["assume"].append((line.split(" ", 1)[1].strip(), loc))
        elif line.startswith(("forbid ", "invariant ")):
            kw, expr = line.split(" ", 1)
            out["forbid"].append((expr.strip(), kw, loc))
        elif line.startswith("init "):
            out["init"].append((line[5:].strip(), loc))
        elif line.startswith("trans "):
            out["trans"].append((line[6:].strip(), loc))
    return out


def _misaligned() -> runner.XiryuError:
    return runner.XiryuError("internal error: directive texts do not line up with the parsed spec (no export)")


def export_contracts(spec_text: str, *, base_dir: Path | None = None, source_name: str | None = None,
                     spec_label: str = "spec") -> dict[str, Any]:
    spec = _parse_spec(spec_text, base_dir, source_name)
    roles = _read_roles(spec, spec_text, base_dir, source_name)
    texts = _source_texts(spec_text, base_dir, source_name)
    user_rules = spec.rules[bc.domain_expr_count(spec):]
    # Issue #119: `init` items are matched through `init_origins` (an `init` line, or the default of a
    # `map` / `set` line), never by count alone; an instance through `action_origins` (its template line).
    init_origins = list(spec.init_origins) if spec.init_origins else [None] * len(spec.inits)
    if not (len(init_origins) == len(spec.inits)
            and len(texts["init"]) == sum(o is None for o in init_origins) and len(texts["assume"]) == len(user_rules)
            and len(texts["trans"]) == len(spec.transitions) and len(texts["forbid"]) == len(spec.forbids)):
        raise _misaligned()
    model = _Model(spec, None, roles)
    pub = model.pub  # internal -> public, once, for every name written out
    variables = []
    for d in spec.decls:
        v: dict[str, Any] = {"name": pub(d.name), "type": d.kind}
        if d.kind == "enum":
            v["values"] = list(d.values)
        elif d.kind == "int":
            v["range"] = [d.values[0], d.values[-1]]
        variables.append(v)

    def item(text: str, loc: dict, ast: Any, **extra: Any) -> dict[str, Any]:
        return {"text": text, **extra, **loc, "ast": _ast_json(ast, pub)}

    maps_at = {(m.file, m.line_no): m.name for m in spec.maps}
    inits = []
    init_lines = iter(texts["init"])
    for ast, origin in zip(spec.inits, init_origins):
        if origin is None:
            t, loc = next(init_lines)
            inits.append(item(t, loc, ast))
            continue
        _kind, map_name, ln, fn = origin
        decl = texts["line"].get((fn, ln))
        if decl is None or maps_at.get((fn, ln)) != map_name:
            raise _misaligned()
        inits.append(item(decl[0], decl[1], ast, default_of=map_name))

    actions = []
    for a in spec.actions:
        origin = spec.action_origins.get(a.name)
        where = (a.file, a.line_no) if origin is None else (origin[3], origin[2])
        src = texts["action"].get(where)
        if src is None or where != (a.file, a.line_no):
            raise _misaligned()
        g_text, e_text, loc = src
        extra: dict[str, Any] = {}
        if origin is not None:
            template, key, _ln, _fn, param = origin
            # The pre/post texts are the template's; `binding` says what its parameter(s) stand for.
            binding = dict(zip(param, key)) if isinstance(param, tuple) else {param: key}
            extra = {"template": template, "binding": binding}
        actions.append({
            "name": pub(a.name),
            "role": roles[a.name],
            **extra,
            **loc,
            "pre": {"text": g_text, "ast": _ast_json(a.guard, pub)},
            "post": {"text": e_text, "ast": _ast_json(a.effect, pub)},
            "writes": [pub(n) for n in model.writes[a.name]],
            "reads": [pub(n) for n in model.names if n in model.reads[a.name]],
            "frame": [pub(n) for n in a.frame_vars],
        })
    return {
        "schema": CONTRACTS_SCHEMA,
        "spec": spec_label,
        "assurance": (
            "the spec's own action relations, exported without verification; run `xiryu check` (DRAT) on the spec "
            "and `xiryu refine` against the requirements first -- an external verifier proving these contracts "
            "for code inherits only what was proved about the spec"
        ),
        "semantics": (
            "post relates the pre-state (next=false) and post-state (next=true) and already includes the frame "
            "(every `frame` variable unchanged); every `trans` must also hold on each step and every `assume` in "
            "every state; each `forbid` ast is the bad-state predicate (an `invariant` text is negated); int "
            "comparisons are lowered to value literals ({var, eq})"
        ),
        "mode": spec.mode,
        "steps": spec.steps,
        "variables": variables,
        "init": inits,
        "assume": [item(t, loc, ast) for (t, loc), ast in zip(texts["assume"], user_rules)],
        "trans": [item(t, loc, ast) for (t, loc), ast in zip(texts["trans"], spec.transitions)],
        "forbid": [item(t, loc, ast, kind=kw) for (t, kw, loc), ast in zip(texts["forbid"], spec.forbids)],
        "actions": actions,
    }


# ------------------------------------------------------------------ text / CLI
def format_text_report(report: dict[str, Any]) -> str:
    s = report["stats"]
    selection = "fixed plan" if report["settings"]["seed"] is None else f"seed {report['settings']['seed']}"
    lines = [
        f"[conformance] Result: {report['status']}",
        f"[conformance] Detail: {s['episodes']} episode(s), {s['steps']} step(s) + {s['parallel']} parallel firing(s) "
        f"({s['applied']} applied, {s['rejected']} rejected); {selection}, "
        f"depth {report['settings']['depth']}; dynamic conformance, not a proof",
    ]
    if "plan" in report:
        for result in report["plan"]["results"]:
            lines.append(f"[conformance] Case {domain_tv.printable(result['id'])}: {result['status']}")
    if "pbt" in report:
        pb = report["pbt"]
        if "mutation" in pb:
            lines.append(f"[conformance] Mutation: {pb['mutation']['status']}")
        lines.append(f"[conformance] PBT: {pb['properties']} state properties, {pb['shrink']['status']}, "
                     f"artifacts in {domain_tv.printable(pb['directory'])}")
    if report.get("spec_domain") is not None:
        tv = report.get("translation_validation") or {}
        lines.append(
            f"[conformance] Domain: {domain_tv.printable(report['spec_domain'])} "
            f"(1-step DRAT TV: {tv.get('status', '?')}, {tv.get('obligations', 0)} obligations, transitions included)"
        )
    roles = ", ".join(f"{a}={r}" for a, r in report["roles"].items())
    und = report.get("undriven_env") or []
    lines.append(f"[conformance] Roles: {roles}; {REASON_UNDRIVEN_ENV}: {', '.join(und) or '-'}")
    acts = report["coverage"]["actions"]
    lines.append("[conformance] Applied: " + ", ".join(f"{a} {v['applied']}" for a, v in acts.items())
                 + f"; never applied: {', '.join(report['coverage']['actions_never_applied']) or '-'}")
    pairs = report["coverage"]["parallel_pairs"]
    if pairs:
        lines.append("[conformance] Parallel pairs: "
                     + ", ".join(f"{p['pair'][0]}||{p['pair'][1]} {p['kind']} x{p['fired']}" for p in pairs))
    elif not report["handshake"]["parallel"]:
        lines.append("[conformance] Parallel pairs: - (the implementation did not declare `parallel`)")
    v = report.get("violation")
    if v is not None:
        lines.append(f"[conformance] Violation ({v['reason_code']}): {domain_tv.printable(v['detail'])}")
        if v.get("observed") is not None:
            lines.append(f"[conformance]   observed abstract: {json.dumps(v['observed'], sort_keys=True, default=str)}")
    lines.append(agent_output.scope_line(report["scope"], report["unmodeled"]))
    return "\n".join(lines) + "\n"


def _emit(report: dict[str, Any], json_out: str | None, json_compact: bool, text: str) -> None:
    def pretty():
        return json.dumps(report, indent=2, ensure_ascii=False, default=tr._json_default) + "\n"

    if json_out not in (None, "-"):
        trace_check._write_json_out(json_out, pretty())
    if json_compact:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, separators=(",", ":"), default=tr._json_default) + "\n")
    elif json_out == "-":
        sys.stdout.write(pretty())
    else:
        sys.stdout.write(text)


def run_conformance_cli(*args: Any, **kwargs: Any) -> int:
    """CLI handler for `xiryu-forge/delegate.py conformance`; returns the exit code (0 | 1 | 3 | 5; errors raise -> 2).

    Fail-closed: an unexpected exception inside the driver or checker is never a verdict. It becomes an
    ERROR (exit 2) instead of a traceback (whose exit 1 would read as CONFORMANCE_VIOLATED).
    """
    try:
        return _run_conformance_cli(*args, **kwargs)
    except (runner.XiryuError, bc.XrySpecError, annotation_reader.AnnotationError, domain_engine.DomainMismatchError):
        raise
    except (RecursionError, MemoryError) as e:
        raise runner.XiryuError(f"conformance: resource limit ({type(e).__name__}); no verdict") from e
    except Exception as e:  # noqa: BLE001 - deliberately fail closed
        raise runner.XiryuError(f"conformance: internal error ({type(e).__name__}: {_short(str(e))}); no verdict") from e


def _run_conformance_cli(
    spec_arg: str,
    obs_arg: str | None,
    *,
    cmd: str | None,
    export_contracts_to: str | None,
    domain: str | None = None,
    episodes: int | None = None,
    depth: int | None = None,
    seed: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    parallel_rate: float | None = None,
    require_enabled: bool = False,
    plan_path: str | None = None,
    pbt_dir: str | None = None,
    pbt_strategy: str | None = None,
    mutation_action: str | None = None,
    unit_guidance: dict | None = None,
    reference_cmd: str | None = None,
    shrink_budget: int | None = None,
    version: str | None = None,
    check_properties: bool = False,
    check_init: bool = True,
    require_action_coverage: bool = False,
    json_out: str | None = None,
    json_compact: bool = False,
) -> int:
    if pbt_strategy is not None and pbt_dir is None:
        raise runner.XiryuError("--pbt-strategy requires --pbt")
    if pbt_strategy == "mutation":
        if not mutation_action or not reference_cmd or not reference_cmd.strip():
            raise runner.XiryuError("mutation requires --mutation-action and --reference-cmd")
    elif mutation_action is not None:
        raise runner.XiryuError("--mutation-action requires --pbt-strategy mutation")
    if reference_cmd is not None and (not pbt_dir or not reference_cmd.strip()):
        raise runner.XiryuError("--reference-cmd requires --pbt and a nonempty command")
    if plan_path is not None and any(v is not None for v in (episodes, depth, seed, export_contracts_to)):
        raise runner.XiryuError("--plan conflicts with --episodes, --depth, --seed and --export-contracts")
    if pbt_dir is not None:
        if export_contracts_to is not None or not domain or plan_path is not None or not check_init or parallel_rate not in (None, 0):
            raise runner.XiryuError("--pbt requires --cmd, --domain, reset checks, serial execution and no --plan")
        if shrink_budget is not None and shrink_budget != 0 and shrink_budget < 2:
            raise runner.XiryuError("--shrink-budget must be 0 or at least 2")
    elif shrink_budget is not None:
        raise runner.XiryuError("--shrink-budget requires --pbt")
    elif check_properties and plan_path is None:
        raise runner.XiryuError("--check-properties requires --plan or --pbt")
    episodes = DEFAULT_EPISODES if episodes is None else episodes
    depth = DEFAULT_DEPTH if depth is None else depth
    seed = 0 if seed is None else seed
    if export_contracts_to is not None:
        if require_enabled:
            raise runner.XiryuError("--require-enabled requires --cmd")
        if domain is not None:
            raise runner.XiryuError(
                "conformance --export-contracts does not support --domain "
                "(emit the validated `.xry` via `xiryu check --domain D --emit-xry out.xry SPEC` first)"
            )
        spec_text, _spec, base_dir, source_name = _load(spec_arg)
        if obs_arg is not None:
            raise runner.XiryuError("--export-contracts takes only SPEC (no OBS)")
        if json_out is not None or json_compact:
            raise runner.XiryuError("--json / --json-out do not apply to --export-contracts (it writes JSON itself)")
        doc = export_contracts(spec_text, base_dir=base_dir, source_name=source_name, spec_label=spec_arg)
        payload = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        if export_contracts_to == "-":
            sys.stdout.write(payload)
        else:
            trace_check._write_json_out(export_contracts_to, payload)
            sys.stdout.write(
                f"[conformance] Result: EXPORTED ({len(doc['actions'])} action contract(s), {CONTRACTS_SCHEMA}) -> "
                f"{domain_tv.printable(export_contracts_to)}\n"
                + agent_output.scope_line(
                    "the spec's action pre/post-conditions as written, not verified by this command, not a proof",
                    "whether the spec itself holds (run `xiryu check`), whether any code meets the contracts",
                )
                + "\n"
            )
        return 0
    if trace_check._is_stdin_target(spec_arg):
        raise runner.XiryuError("SPEC must be a file")
    spec_path = Path(spec_arg)
    spec_text = runner._read_input(spec_path)
    base_dir, source_name = runner.include_base(spec_path)
    if obs_arg is None:
        raise runner.XiryuError("conformance --cmd needs OBS (the obs.toml projection)")
    if trace_check._is_stdin_target(obs_arg):
        raise runner.XiryuError("OBS must be a file (stdin belongs to the protocol with the implementation)")
    try:
        argv = runner.split_llm_cmd(cmd or "")
    except ValueError as e:
        raise runner.XiryuError(f"--cmd cannot be split into a command line ({e}): {cmd!r}") from e
    try:
        reference = runner.split_llm_cmd(reference_cmd) if reference_cmd else None
    except ValueError as e:
        raise runner.XiryuError(f"--reference-cmd cannot be split into a command line ({e})") from e
    obs_text = runner._read_input(Path(obs_arg))
    if pbt_dir is not None:
        stateful_pbt.prepare(Path(pbt_dir), json_out)
    common = dict(base_dir=base_dir, source_name=source_name, obs_name=obs_arg, domain=domain,
                  timeout=timeout, version=version, _replay_cache={} if pbt_dir is not None else None)
    report = drive(
        spec_text, obs_text, argv, **common,
        plan_path=plan_path, pbt=pbt_dir is not None, check_properties=check_properties,
        pbt_strategy=pbt_strategy or "random", mutation_action=mutation_action, unit_guidance=unit_guidance,
        episodes=episodes, depth=depth, seed=seed, parallel_rate=parallel_rate,
        check_init=check_init, require_action_coverage=require_action_coverage, require_enabled=require_enabled,
    )
    if pbt_dir is not None:
        def replay(path, target=argv):
            if runner._read_input(spec_path) != spec_text or runner._read_input(Path(obs_arg)) != obs_text:
                raise runner.XiryuError("PBT inputs changed during reduction, regenerate the plan")
            return drive(spec_text, obs_text, target, **common, plan_path=str(path))

        stateful_pbt.save(Path(pbt_dir), spec_path, Path(obs_arg), report, replay,
                          30 if shrink_budget is None else shrink_budget,
                          reference=(lambda path: replay(path, reference)) if reference else None)
        if json_compact and json_out in (None, "-"):
            with (Path(pbt_dir) / "report.json").open(encoding="utf-8") as saved:
                shutil.copyfileobj(saved, sys.stdout)
            return int(report["exit_code"])
    _emit(report, json_out, json_compact, format_text_report(report))
    return int(report["exit_code"])

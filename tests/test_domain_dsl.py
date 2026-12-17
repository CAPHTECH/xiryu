"""Tests for live-gated DSFLs, B1-B5 invariants, self-calibration, and `domain new`."""
from __future__ import annotations

import contextlib
import gc
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import KERNEL_BIN, REPO, TT_BIN, cadical_path, requires_cadical, requires_kernel, result_line, run_cli, run_xiryu, speaks_protocol

import domain_engine
import domain_tv
import runner
import rust_bridge
from bmc_compiler import XrySpecError
from runner import XiryuError

APPROVAL_DIR = REPO / "domains" / "approval_flow"
EX_DIR = APPROVAL_DIR / "examples"


def _copy_approval(tmp_domains: Path, name: str = "approval_copy") -> Path:
    dest = tmp_domains / name
    shutil.copytree(APPROVAL_DIR, dest, ignore=shutil.ignore_patterns("__pycache__", ".gate.json"))
    return dest


def _make_fake_llm(tmp: Path, stdout_text: str, exit_code: int = 0) -> str:
    out_file = tmp / "llm_bundle.txt"
    out_file.write_text(stdout_text, encoding="utf-8")
    script = tmp / "fake_domain_llm.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"cat > '{tmp}/prompt.txt'\n"
        f"cat '{out_file}'\n"
        "echo 'fake domain llm stderr' >&2\n"
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def _make_fake_llm_seq(tmp: Path, outputs: list[str]) -> str:
    """Fake LLM answering its N-th invocation with outputs[N-1]; saves prompt N to prompt_N.txt."""
    for n, text in enumerate(outputs, start=1):
        (tmp / f"llm_out_{n}.txt").write_text(text, encoding="utf-8")
    counter = tmp / "llm_calls"
    counter.write_text("0", encoding="utf-8")
    script = tmp / "fake_domain_llm_seq.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"n=$(( $(cat '{counter}') + 1 ))\n"
        f"echo $n > '{counter}'\n"
        f"cat > '{tmp}/prompt_'$n'.txt'\n"
        f"cat '{tmp}/llm_out_'$n'.txt'\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def _split_bundle(bundle: str) -> tuple[str, str, str]:
    """Split a full bundle into (translator-call bundle, reference-call bundle, translator.py text)."""
    start = bundle.index("=== FILE: reference.py ===")
    end = bundle.index("=== END ===", start) + len("=== END ===\n")
    t_start = bundle.index("=== FILE: translator.py ===\n") + len("=== FILE: translator.py ===\n")
    t_end = bundle.index("=== END ===", t_start)
    return bundle[:start] + bundle[end:], bundle[start:end], bundle[t_start:t_end]


def _strip_bundle_file(section: str) -> str:
    body = section.split("===\n", 1)[1]
    return body[: body.rindex("=== END ===")]


def _bundle_files(bundle: str) -> dict[str, str]:
    """The files of a well-formed `=== FILE: p === ... === END ===` fixture bundle (test fixture writer only;
    the product's bundle parser is the native `xiryu domain new`, Issue #137 P2b)."""
    files = {}
    for section in bundle.split("=== FILE: ")[1:]:
        rel, rest = section.split(" ===\n", 1)
        files[rel] = rest[: rest.rindex("=== END ===")]
    return files


def _native_domain_new(home: Path, name: str, req: Path, llm_cmd: str, *extra: str) -> subprocess.CompletedProcess:
    """The native `xiryu domain new NAME REQ --llm-cmd LLM` against `home`, a scratch xiryu checkout (copies
    of xiryu-forge/delegate.py and xiryu-forge/, an empty domains/) made by `_native_home`: the native command writes the
    domain under the checkout's domains/ and delegates its acceptance gate to that checkout's xiryu-forge/delegate.py, so
    the repository's own domains/ is never touched."""
    env = {
        **os.environ,
        "XIRYU_HOME": str(home),
        "XIRYU_KERNEL": str(KERNEL_BIN),
        "XIRYU_TT": str(TT_BIN),
        "XIRYU_FORGE": str(rust_bridge.resolve_forge_bin()),
        "XIRYU_CADICAL": cadical_path() or "",
    }
    return run_xiryu("domain", "new", name, str(req), "--llm-cmd", llm_cmd, *extra, env=env, timeout=600)


def _native_home(tmp: Path) -> Path:
    home = tmp / "xiryu_home"
    home.mkdir()
    shutil.copytree(REPO / "xiryu-forge", home / "xiryu-forge", ignore=shutil.ignore_patterns("__pycache__"))
    (home / "domains").mkdir()
    return home


def _mini_domain_llm(tmp: Path, translator_bug: bool = False) -> str:
    trans_bundle, ref_bundle, _ = _split_bundle(_mini_domain_bundle(translator_bug))
    return _make_fake_llm_seq(tmp, [trans_bundle, ref_bundle])


def _mini_domain_bundle(translator_bug: bool = False) -> str:
    extra_trans = "true" if translator_bug else "gt"
    return f"""=== FILE: spec.md ===
# Mini Gate Domain
A tiny threshold DSL (`limit N`, `val N`). Bounded 0-step check.
=== END ===
=== FILE: domain.json ===
{{"translation_validation": "required", "coverage": {{"int_vars": 1, "int_max": 5}}}}
=== END ===
=== FILE: translator.py ===
from __future__ import annotations

def translate(text: str) -> str:
    lim = None
    val = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("limit "):
            lim = int(line[6:].strip())
        elif line.startswith("val "):
            val = int(line[4:].strip())
        else:
            raise ValueError(f"bad line: {{line!r}}")
    if lim is None or val is None or not (0 <= lim <= 5) or not (0 <= val <= 5):
        raise ValueError("need 0 <= limit, val <= 5")
    cond = "{extra_trans}" if "{extra_trans}" == "true" else f"v > {{lim}}"
    return "\\n".join([
        "mode bmc",
        "steps 0",
        "int v 0..5",
        f"init v=={{val}}",
        f"forbid {{cond}}",
    ]) + "\\n"
=== END ===
=== FILE: reference.py ===
from __future__ import annotations

SEMANTIC_MUTANTS = {{
    "M1-always-safe": "ignore property condition",
    "M2-off-by-one": "treat > as >=",
    "M3-no-range-check": "skip 0..5 range check",
}}

def evaluate(text: str, mutant: str | None = None) -> dict:
    lim = None
    val = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("limit "):
            lim = int(line[6:].strip())
        elif line.startswith("val "):
            val = int(line[4:].strip())
        else:
            raise ValueError(f"bad line: {{line!r}}")
    if lim is None or val is None:
        raise ValueError("missing limit or val")
    if mutant != "M3-no-range-check" and (not (0 <= lim <= 5) or not (0 <= val <= 5)):
        raise ValueError("need 0 <= limit, val <= 5")
    if mutant == "M1-always-safe":
        return {{"status": "VERIFIED"}}
    if mutant == "M2-off-by-one":
        return {{"status": "VIOLATION" if val >= lim else "VERIFIED"}}
    if val > lim:
        return {{"status": "VIOLATION", "violation_depth": 0}}
    return {{"status": "VERIFIED"}}

def semantics(text: str) -> dict:
    lim = None
    val = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("limit "):
            lim = int(line[6:].strip())
        elif line.startswith("val "):
            val = int(line[4:].strip())
        else:
            raise ValueError(f"bad line: {{line!r}}")
    if lim is None or val is None or not (0 <= lim <= 5) or not (0 <= val <= 5):
        raise ValueError("need 0 <= limit, val <= 5")
    return {{"mode": "bmc", "horizon": 0,
            "vars": [{{"name": "v", "kind": "int", "values": list(range(6))}}],
            "init": ["cur", "v", val], "assume": True, "transitions": [],
            "bad": ["or"] + [["cur", "v", x] for x in range(lim + 1, 6)]}}
=== END ===
=== FILE: generator.py ===
from __future__ import annotations
import random

def generate(seed: int, index: int):
    rng = random.Random((seed << 16) ^ index)
    if index % 10 == 9:
        return f"# case {{seed}}:{{index}}\\nlimit {{6 + (index % 4)}}\\nval {{rng.randint(0, 5)}}\\n", {{"kind": "invalid"}}
    slot = index - (index // 10)
    if slot < 20:
        k = 1 + (((slot % 5) + seed) % 5)
        lim = k - 1 if (slot // 5) % 2 == 0 else k
        return f"# case {{seed}}:{{index}}\\nlimit {{lim}}\\nval {{k}}\\n", {{"kind": "valid"}}
    lim = rng.randint(0, 5)
    val = rng.randint(0, 5)
    return f"# case {{seed}}:{{index}}\\nlimit {{lim}}\\nval {{val}}\\n", {{"kind": "valid"}}
=== END ===
=== FILE: faults.py ===
FAULTS = {{
    "F1-off-by-one": (
        "uses >= instead of >",
        [('f"v > {{lim}}"', 'f"v >= {{lim}}"')],
    ),
    "F2-always-safe": (
        "replaces forbid condition with false",
        [('f"v > {{lim}}"', '"false"')],
    ),
    "F3-accept-out-of-range": (
        "accepts val up to 5 without upper bound check on lim",
        [
            ("if lim is None or val is None or not (0 <= lim <= 5) or not (0 <= val <= 5):", "if lim is None or val is None:"),
            ('"int v 0..5"', 'f"int v 0..{{max(5, lim, val)}}"'),
        ],
    ),
}}
=== END ===
=== FILE: examples/manifest.json ===
{{
  "ok.mini": {{"expected": "VERIFIED", "description": "val <= limit"}},
  "bad.mini": {{"expected": "VIOLATION", "description": "val > limit"}}
}}
=== END ===
=== FILE: examples/ok.mini ===
limit 3
val 2
=== END ===
=== FILE: examples/bad.mini ===
limit 2
val 4
=== END ===
"""


class DomainGateUnitTest(unittest.TestCase):
    def test_targeted_probes_survive_gate_deduplication(self):
        gen = _load_fresh(APPROVAL_DIR / "generator.py")
        ref = _load_fresh(APPROVAL_DIR / "reference.py")
        # Each fresh seed used to duplicate one of the two fixed probes for these mutants.
        for fresh, index, mutants in (
            (43401, 10, ("M47-ctx-rb-state-skip-depth0", "M50-ctx-rb-state-skip-in-initial")),
            (9036253, 11, ("M93-user-disable-index4", "M94-user-disable-index5")),
            (1707, 12, ("M55-ctx-rb-flag-skip-final-depth",)),
            (3149, 18, ("M18-cmp-ne-always-true", "M19-cmp-lt-to-le", "M21-cmp-gt-to-ge")),
            (72251, 21, ("M20-cmp-le-to-lt",)),
            (13835, 23, ("M15-prop-drop-forbid-flag-guard",)),
        ):
            texts = {gen.generate(seed, i)[0] for seed, i in (
                (2026, index), (2026, index + 25), (fresh, index),
            )}
            for mutant in mutants:
                with self.subTest(fresh=fresh, mutant=mutant):
                    hits = sum(ref.evaluate(text)["status"] != ref.evaluate(text, mutant=mutant)["status"]
                               for text in texts)
                    self.assertEqual(hits, 3)

    def test_targeted_probe_names_are_distinct_and_repeatable(self):
        gen = _load_fresh(APPROVAL_DIR / "generator.py")
        trans = _load_fresh(APPROVAL_DIR / "translator.py")
        seen = set()
        for seed in (2026, 0, 2**31 - 1, -1, 10**200):
            for index in (-25 * 10**200, -1, *range(60)):
                if index % 25 in (16, 17, 19, 20, 22):  # Fixed size-limit probes deliberately repeat.
                    continue
                text, meta = gen.generate(seed, index)
                self.assertEqual((text, meta), gen.generate(seed, index))
                self.assertNotIn(text, seen)
                seen.add(text)
                if meta["kind"] != "invalid":
                    trans.translate(text)

    def test_no_gate_receipt_shipped_and_static_status_is_readiness_only(self):
        self.assertFalse((APPROVAL_DIR / ".gate.json").exists())
        st, reason = domain_engine.check_domain_structure("approval_flow")
        self.assertEqual(st, "READY", reason)

        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            self.assertEqual(domain_engine.check_domain_structure("missing", domains)[0], "MISSING")
            d = _copy_approval(domains, "broken")
            (d / "faults.py").unlink()
            self.assertEqual(domain_engine.check_domain_structure("broken", domains)[0], "INVALID")

    def test_independence_ast_and_shared_regex_heuristic(self):
        self.assertEqual(domain_engine.check_independence(APPROVAL_DIR), [])
        # Shipped reference.py must stay completely free of `import re`.
        self.assertNotIn("import re", (APPROVAL_DIR / "reference.py").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "bad_ref")
            ref_p = d / "reference.py"
            ref_p.write_text("import translator\n" + ref_p.read_text(encoding="utf-8"), encoding="utf-8")
            errs = domain_engine.check_independence(d)
            self.assertTrue(any("translator" in e for e in errs), errs)

            d2 = _copy_approval(domains, "bad_eval")
            ref2 = d2 / "reference.py"
            ref2.write_text(
                ref2.read_text(encoding="utf-8") + "\ndef _cheat(x):\n    return eval(x)\n",
                encoding="utf-8",
            )
            errs2 = domain_engine.check_independence(d2)
            self.assertTrue(any("eval" in e for e in errs2), errs2)

            d3 = _copy_approval(domains, "shared_regex")
            ref3 = d3 / "reference.py"
            ref3.write_text(
                'import re\n_COPY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")\n'
                + ref3.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            errs3 = domain_engine.check_independence(d3)
            self.assertTrue(any("heuristic" in e and "regex" in e for e in errs3), errs3)

    def test_bundle_parser_and_forge_error_contracts(self):
        # Through the native `xiryu domain new` (the Python `domain_forge` is removed, Issue #137 P2b): a bad
        # LLM bundle or a failing LLM command is an error (exit 2) and writes no domain.
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = _native_home(tmp)
            req = tmp / "req.md"
            req.write_text("# req\n", encoding="utf-8")
            for label, bundle, exit_code in (
                ("no file markers", "no file markers here", 0),
                ("path traversal", "=== FILE: ../escape.py ===\nx\n=== END ===\n", 0),
                ("missing required files", "=== FILE: spec.md ===\nhi\n=== END ===\n", 0),
                ("llm command fails", _mini_domain_bundle(), 2),
            ):
                with self.subTest(label=label):
                    llm_dir = tmp / label.replace(" ", "_")
                    llm_dir.mkdir()
                    llm = _make_fake_llm(llm_dir, bundle, exit_code=exit_code)
                    proc = _native_domain_new(home, "mini_fail", req, llm, "--count", "50")
                    self.assertEqual((proc.returncode, proc.stdout.count("[domain-forge] Wrote")), (2, 0),
                                     proc.stdout + proc.stderr)
                    self.assertIn("[xiryu] ERROR:", proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertFalse((home / "domains" / "mini_fail").exists())

    def test_cli_refuses_missing_domain_and_bad_flags(self):
        proc = run_cli("domain", "verify", "no_such_domain", str(EX_DIR / "safe_workflow.aflow"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("[xiryu] ERROR:", proc.stderr)

        proc2 = run_cli("check", "--domain", "no_such_domain", str(EX_DIR / "safe_workflow.aflow"))
        self.assertEqual(proc2.returncode, 2)
        self.assertIn("[xiryu] ERROR:", proc2.stderr)

        proc3 = run_cli("check", "--emit-xry", "/tmp/out.xry", str(REPO / "examples/poc_rbac/policy.xry"))
        self.assertEqual(proc3.returncode, 2)
        self.assertIn("--emit-xry requires --domain", proc3.stderr)

        proc4 = run_cli("domain", "check", "approval_flow", "--case", "bad")
        self.assertEqual(proc4.returncode, 2)
        self.assertIn("SEED:INDEX", proc4.stderr)

    @staticmethod
    def _probe_budget_ns() -> dict:
        ns: dict = {}
        exec(domain_engine._CACHE_PROBE_BUDGET_CODE, ns)
        return ns

    class _FakeClock:
        """Deterministic process clock: advances `per_call` per read, optionally quantized to `tick`."""

        def __init__(self, tick: float = 0.0, per_call: float = 1e-9) -> None:
            self.t, self.tick, self.per_call = 0.0, tick, per_call

        def __call__(self) -> float:
            self.t += self.per_call
            return (self.t // self.tick) * self.tick if self.tick else self.t

        def unit(self, cost: float):
            def run() -> None:
                self.t += cost
            return run

    def test_cache_probe_budget_scales_by_measured_slowdown_and_clamps(self):
        # Deterministic (fake clock): budget = base * clamp(measured slowdown, 1, max_slowdown).
        make = self._probe_budget_ns()["_make_cpu_budget"]
        ref = domain_engine._CACHE_PROBE_CALIB_REF_S
        for slowdown, expected in ((0.5, 1.0), (3.0, 3.0), (20.0, 8.0)):
            with self.subTest(slowdown=slowdown):
                clk = self._FakeClock()
                over, st = make(3.0, ref, 8.0, 1e9, clock=clk, unit=clk.unit(ref * slowdown))
                self.assertAlmostEqual(st["factor"], expected, places=3)
                limit = st["start"] + 3.0 * expected
                clk.t = limit - 1e-3
                self.assertFalse(over())
                clk.t = limit + 1e-3
                self.assertTrue(over())

    def test_cache_probe_budget_never_excludes_work_run_during_calibration(self):
        # GC work triggered by the domain (e.g. a costly __del__, a gc callback) must neither be
        # deducted from the used CPU nor inflate the measured slowdown. Force a collection inside
        # every calibration sample (threshold 1) and make it burn 5 s of (fake) CPU.
        make = self._probe_budget_ns()["_make_cpu_budget"]
        ref = domain_engine._CACHE_PROBE_CALIB_REF_S
        clk = self._FakeClock()
        in_unit = [False]

        def unit() -> None:
            in_unit[0] = True
            try:
                clk.t += ref
                keep = []
                for _ in range(256):  # live GC-tracked allocations: collections become due here
                    keep.append([])
                    len(keep)
            finally:
                in_unit[0] = False

        def burn(phase: str, info: dict) -> None:
            if phase == "start" and in_unit[0]:
                clk.t += 5.0

        old_threshold = gc.get_threshold()
        gc.callbacks.append(burn)
        gc.set_threshold(1)
        try:
            over, st = make(3.0, ref, 8.0, 1e9, clock=clk, unit=unit)
        finally:
            gc.set_threshold(*old_threshold)
            gc.callbacks.remove(burn)
        self.assertAlmostEqual(st["factor"], 1.0, places=3)
        clk.t = st["start"] + 3.0 + 1e-3
        self.assertTrue(over(), "CPU spent since start (incl. calibration) must all count as used")

    def test_cache_probe_budget_calibrates_on_coarse_process_clock(self):
        # Windows process clocks tick every ~15.6 ms; a 0.65 ms sample would mostly read 0.
        make = self._probe_budget_ns()["_make_cpu_budget"]
        ref = domain_engine._CACHE_PROBE_CALIB_REF_S
        clk = self._FakeClock(tick=0.0156, per_call=1e-6)
        _over, st = make(3.0, ref, 8.0, 0.1, clock=clk, unit=clk.unit(ref * 3.0))
        self.assertGreaterEqual(st["factor"], 2.0)
        self.assertLessEqual(st["factor"], 4.0)

    def test_cache_probe_cpu_budget_is_normalized_to_interpreter_speed(self):
        # Issue #57: the Phase 2 cache probe compared raw CPU seconds against a fixed budget, so on a
        # slow or loaded host (SMT siblings, memory-bandwidth contention, slower CI cores) an ordinary
        # domain overran it, was never cached, and every `check --domain` re-ran the full live gate.
        # Slow every probe child's interpreter (a sys.setprofile hook loaded via sitecustomize) so the
        # raw CPU cost exceeds the budget: the probe must still finish, because the budget is scaled
        # by the child's own measured interpreter speed.
        srcs = {fname: (APPROVAL_DIR / fname).read_text(encoding="utf-8") for fname in domain_engine._SNAPSHOT_FILES}
        examples = sorted((p.name, p.read_text(encoding="utf-8")) for p in EX_DIR.glob("*.aflow"))
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for fname, snap in (
                ("translator.py", "translator_snapshot.py"),
                ("reference.py", "reference_snapshot.py"),
                ("generator.py", "generator_snapshot.py"),
            ):
                (d / snap).write_text(srcs[fname], encoding="utf-8")
            site_dir = d / "slow_site"
            site_dir.mkdir()
            (site_dir / "sitecustomize.py").write_text(
                "import sys\n"
                "def _slow(frame, event, arg, _r=range(100)):\n"
                "    for _ in _r:\n"
                "        pass\n"
                "sys.setprofile(_slow)\n",
                encoding="utf-8",
            )
            budget = 0.6
            reason = domain_engine._check_cache_determinism(d, examples, [(2026, 10)], cpu_budget_s=budget)
            self.assertEqual(reason, "", "baseline probe must finish within the budget")

            py_path = os.pathsep.join(p for p in (str(site_dir), os.environ.get("PYTHONPATH", "")) if p)
            # Lift the slowdown clamp so this checks only the normalization, not the clamp.
            with mock.patch.dict(os.environ, {"PYTHONPATH": py_path}), \
                    mock.patch.object(domain_engine, "_CACHE_PROBE_MAX_SLOWDOWN", 64.0):
                t0 = time.monotonic()
                reason = domain_engine._check_cache_determinism(d, examples, [(2026, 10)], cpu_budget_s=budget)
                dt = time.monotonic() - t0
            self.assertEqual(reason, "", f"slowed interpreter must not skip the cache (took {dt:.1f}s)")


@requires_cadical
@requires_kernel
class DomainGateIntegrationTest(unittest.TestCase):
    def test_shipped_approval_flow_live_gate_verify_and_check_cli(self):
        lst = run_cli("domain", "list")
        self.assertEqual(lst.returncode, 0, lst.stdout + lst.stderr)
        self.assertIn("approval_flow: READY", lst.stdout)

        safe = EX_DIR / "safe_workflow.aflow"
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        vac = EX_DIR / "vacuous_assumption.aflow"

        with tempfile.TemporaryDirectory() as td:
            emitted = Path(td) / "lowered.xry"
            p_ok = run_cli("domain", "verify", "approval_flow", str(safe), "--emit-xry", str(emitted))
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertEqual(result_line(p_ok.stdout), "VERIFIED")
            self.assertIn("Live gate PASSED: approval_flow", p_ok.stderr)
            self.assertTrue(emitted.is_file())
            p_raw = run_cli("check", str(emitted))
            self.assertEqual(p_raw.returncode, 0, p_raw.stdout + p_raw.stderr)
            self.assertEqual(result_line(p_raw.stdout), "VERIFIED")

        p_viol = run_cli("check", "--domain", "approval_flow", str(unsafe))
        self.assertEqual(p_viol.returncode, 1, p_viol.stdout + p_viol.stderr)
        self.assertEqual(result_line(p_viol.stdout), "VIOLATION")
        # Default (non-verbose) prints the confirmed reference witness and hides the unconfirmed .xry trace.
        self.assertIn(domain_engine.REFERENCE_WITNESS_TITLE, p_viol.stdout)
        self.assertNotIn(domain_engine.TRANSLATOR_TRACE_TITLE, p_viol.stdout)
        self.assertNotIn("Counterexample Trace:", p_viol.stdout)
        self.assertIn("shallowest violating step agrees", p_viol.stdout)

        p_viol_v = run_cli("check", "--domain", "approval_flow", "--verbose", str(unsafe))
        self.assertEqual(p_viol_v.returncode, 1, p_viol_v.stdout + p_viol_v.stderr)
        self.assertIn(domain_engine.TRANSLATOR_TRACE_TITLE, p_viol_v.stdout)
        self.assertIn("fixed_seed=", p_viol_v.stderr)

        p_vac = run_cli("domain", "verify", "approval_flow", str(vac))
        self.assertEqual(p_vac.returncode, 3, p_vac.stdout + p_vac.stderr)
        self.assertEqual(result_line(p_vac.stdout), "VACUOUS")

        # Passing --auto-steps on a mode bmc domain exits 2 cleanly (never silently verified).
        p_auto = run_cli("domain", "verify", "approval_flow", str(safe), "--auto-steps")
        self.assertEqual(p_auto.returncode, 2)
        self.assertIn("--auto-steps", p_auto.stderr)

        # Multi-file check --domain runs gate once and returns worst exit code (1).
        p_multi = run_cli("check", "--domain", "approval_flow", str(safe), str(unsafe))
        self.assertEqual(p_multi.returncode, 1, p_multi.stdout + p_multi.stderr)

    def test_b1_forged_gate_receipt_and_tampered_translator_always_refused(self):
        # B1 regression: sabotaging translator.py and forging `.gate.json` with valid SHA-256 hashes
        # MUST NOT allow verification to succeed (live gate catches sabotage and refuses with exit 2 / XiryuError).
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "tampered_flow")
            tp = d / "translator.py"
            src = tp.read_text(encoding="utf-8")
            sabotaged = src.replace(
                'lines.append(f"forbid wf_state==st_{st}")',
                'lines.append("forbid false")',
            )
            self.assertNotEqual(src, sabotaged)
            tp.write_text(sabotaged, encoding="utf-8")

            # Forge a .gate.json with matching SHA-256 of every tampered file.
            hashes = {}
            for p in sorted(d.rglob("*")):
                if p.is_file() and "__pycache__" not in p.parts:
                    hashes[p.relative_to(d).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
            forged = {
                "domain": "tampered_flow",
                "status": "PASSED",
                "count": 200,
                "seed": 2026,
                "verdict_counts": {"VERIFIED": 150, "VIOLATION": 50},
                "faults": {f"F{i}": {"detected": True, "mismatches": 1} for i in range(3)},
                "files_sha256": hashes,
            }
            (d / ".gate.json").write_text(json.dumps(forged), encoding="utf-8")

            with self.assertRaises(XiryuError) as cm:
                domain_engine.verify_domain_spec(
                    "tampered_flow", EX_DIR / "unsafe_pay_without_approval.aflow", domains_dir=domains
                )
            self.assertIn("failed live acceptance gate", str(cm.exception))

    def test_b2_b3_gate_fresh_seeds_all_25_faults_and_96_semantic_mutants(self):
        ok1, rep1 = domain_engine.run_domain_gate("approval_flow", count=150, seed=2026, fresh_count=100, quiet=True)
        self.assertTrue(ok1, rep1)
        self.assertNotEqual(rep1["seed"], rep1["fresh_seed"])
        self.assertEqual(rep1["total_generated"], 250)
        self.assertEqual(len(rep1["examples"]), 25)
        self.assertEqual(len(rep1["sufficiency"]), 96)
        for mn, smeta in rep1["sufficiency"].items():
            self.assertTrue(smeta["sufficient"], f"{mn}: {smeta}")
            self.assertGreaterEqual(smeta["hits"], 3, f"{mn}: {smeta}")
        self.assertEqual(len(rep1["faults"]), 25)
        for fname, fmeta in rep1["faults"].items():
            self.assertTrue(fmeta["detected"], fname)
            self.assertGreater(fmeta["gen_mismatches"], 0, f"{fname} must be caught by generator.py too")

        ok2, rep2 = domain_engine.run_domain_gate("approval_flow", count=75, seed=2026, fresh_count=25, quiet=True)
        self.assertTrue(ok2, rep2)
        self.assertNotEqual(rep1["fresh_seed"], rep2["fresh_seed"])

    def test_gate_self_calibrates_against_translator_and_fault_defects(self):
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            # 1. Injecting a semantic translator bug fails baseline differential with verdict_mismatch.
            buggy_dir = _copy_approval(domains, "buggy_flow")
            tp = buggy_dir / "translator.py"
            tp.write_text(
                tp.read_text(encoding="utf-8").replace(
                    'for f in spec.flags:\n        lines.append(f"init not flg_{f}")',
                    "for f in []:\n        lines.append(f)",
                ),
                encoding="utf-8",
            )
            ok_bug, rep_bug = domain_engine.run_domain_gate(
                "buggy_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_bug, rep_bug)
            self.assertEqual(rep_bug.get("failure_kind"), "verdict_mismatch", rep_bug)

            # 2. Adding an ineffective fault (missed by suite) makes the gate FAIL with fault_missed.
            weak_faults_dir = _copy_approval(domains, "missed_fault_flow")
            faults_p = weak_faults_dir / "faults.py"
            faults_p.write_text(
                faults_p.read_text(encoding="utf-8")
                + '\nFAULTS["F_NOOP"] = ("comment-like no-op", [(\'_CLAUSE_KEYWORDS = ("when"\', \'# noop\\n_CLAUSE_KEYWORDS = ("when"\')])\n',
                encoding="utf-8",
            )
            ok_weak, rep_weak = domain_engine.run_domain_gate(
                "missed_fault_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_weak, rep_weak)
            self.assertEqual(rep_weak.get("failure_kind"), "fault_missed", rep_weak)
            self.assertIn("F_NOOP", rep_weak.get("reason", ""))

            # 3. A faults.py pattern matching 0 times fails with fault_maintenance, not fault_missed.
            stale_faults_dir = _copy_approval(domains, "stale_fault_flow")
            sfp = stale_faults_dir / "faults.py"
            sfp.write_text(
                sfp.read_text(encoding="utf-8")
                + '\nFAULTS["F_STALE"] = ("stale pattern", [("__NONEXISTENT_SENTINEL__", "x")])\n',
                encoding="utf-8",
            )
            ok_stale, rep_stale = domain_engine.run_domain_gate(
                "stale_fault_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_stale, rep_stale)
            self.assertEqual(rep_stale.get("failure_kind"), "fault_maintenance", rep_stale)
            self.assertIn("F_STALE", rep_stale.get("reason", ""))

            # 4. Dropping below MIN_FAULTS fails with fault_maintenance.
            few_faults_dir = _copy_approval(domains, "few_faults_flow")
            (few_faults_dir / "faults.py").write_text(
                'FAULTS = {"F1": ("only one", [(\'f"steps {spec.horizon}",\', \'f"steps {max(0, spec.horizon - 1)}",\')])}\n',
                encoding="utf-8",
            )
            ok_few, rep_few = domain_engine.run_domain_gate(
                "few_faults_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_few, rep_few)
            self.assertEqual(rep_few.get("failure_kind"), "fault_maintenance", rep_few)

            # 5. C1 calibration: removing reset coverage fails with corpus_insufficient and names M05-tr-drop-reset.
            no_reset_dir = _copy_approval(domains, "no_reset_flow")
            gen_src = (no_reset_dir / "generator.py").read_text(encoding="utf-8")
            (no_reset_dir / "generator.py").write_text(
                gen_src.replace('lines.append("reset " + ", ".join(reset_c))', "pass")
                .replace("mod == 3", "False")
                .replace("mod == 5", "False")
                .replace("reset hops", ""),
                encoding="utf-8",
            )
            ex_dir = no_reset_dir / "examples"
            (ex_dir / "repro_reset_required.aflow").unlink()
            man = json.loads((ex_dir / "manifest.json").read_text(encoding="utf-8"))
            man.pop("repro_reset_required.aflow", None)
            (ex_dir / "manifest.json").write_text(json.dumps(man, indent=2), encoding="utf-8")
            ok_no_rst, rep_no_rst = domain_engine.run_domain_gate(
                "no_reset_flow", count=60, seed=2026, fresh_count=30, domains_dir=domains, quiet=True
            )
            self.assertFalse(ok_no_rst, rep_no_rst)
            self.assertEqual(rep_no_rst.get("failure_kind"), "corpus_insufficient", rep_no_rst)
            self.assertIn("M05-tr-drop-reset", rep_no_rst.get("reason", ""))

    def test_unlisted_translator_bugs_caught_by_verdict_mismatch(self):
        unlisted_bugs = [
            (
                "U1-pos-multi-clear-drop-last",
                '            for f in tr.clears:\n                eff_parts.append(f"not next.flg_{f}")',
                '            for f in (tr.clears[:-1] if len(tr.clears) > 1 else tr.clears):\n                eff_parts.append(f"not next.flg_{f}")',
            ),
            (
                "U2-ctx-rb-flag-skip-initial",
                '        lhs = f"wf_state==st_{target}" if kind == "state" else f"flg_{target}"\n        lines.append(f"forbid {lhs} and not flg_{req_flag}")',
                '        lhs = f"wf_state==st_{target}" if kind == "state" else f"flg_{target}"\n        extra = f" and not wf_state==st_{spec.initial}" if kind == "flag" else ""\n        lines.append(f"forbid {lhs} and not flg_{req_flag}{extra}")',
            ),
            (
                "U3-pos-set-drop-last",
                '            for f in tr.sets:\n                eff_parts.append(f"next.flg_{f}")',
                '            for f in (tr.sets[:-1] if len(tr.sets) > 1 else tr.sets):\n                eff_parts.append(f"next.flg_{f}")',
            ),
            (
                "U4-pos-reset-drop-last",
                '            for c in tr.resets:\n                eff_parts.append(f"next.cnt_{c} == 0")',
                '            for c in (tr.resets[:-1] if len(tr.resets) > 1 else tr.resets):\n                eff_parts.append(f"next.cnt_{c} == 0")',
            ),
            (
                "U5-ctx-ff-skip-in-initial",
                '    for fl, g in spec.forbid_flags:\n        if g:\n            lines.append(f"forbid flg_{fl} and ({_xry_guard(g)})")\n        else:\n            lines.append(f"forbid flg_{fl}")',
                '    for fl, g in spec.forbid_flags:\n        if g:\n            lines.append(f"forbid flg_{fl} and ({_xry_guard(g)}) and not wf_state==st_{spec.initial}")\n        else:\n            lines.append(f"forbid flg_{fl} and not wf_state==st_{spec.initial}")',
            ),
            (
                "U6-ctx-tr-disable-self-loop",
                '            if (tr.role, tr.name) in denied_pairs:\n                lines.append(f"action act_{tr.name}: false => true")\n                continue',
                '            if (tr.role, tr.name) in denied_pairs or tr.src == tr.dst:\n                lines.append(f"action act_{tr.name}: false => true")\n                continue',
            ),
            (
                "U7-val-cmp-flip-at-zero",
                '    op_str = atom.op\n    return f"cnt_{atom.name} {op_str} {atom.rhs}"',
                '    op_str = atom.op\n    if op_str == "==":\n        return f"cnt_{atom.name} > 0 and cnt_{atom.name} == {atom.rhs}"\n    return f"cnt_{atom.name} {op_str} {atom.rhs}"',
            ),
            (
                "U8-init-counter-omitted",
                '    for cname in spec.counters:\n        lines.append(f"init cnt_{cname}==0")',
                '    for cname in []:\n        lines.append(f"init cnt_{cname}==0")',
            ),
        ]
        orig_src = (APPROVAL_DIR / "translator.py").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            for bname, old, new in unlisted_bugs:
                self.assertEqual(orig_src.count(old), 1, bname)
                d = _copy_approval(domains, f"bug_{bname.lower().replace('-', '_')}")
                (d / "translator.py").write_text(orig_src.replace(old, new, 1), encoding="utf-8")
                ok, rep = domain_engine.run_domain_gate(
                    d.name, count=100, seed=2026, fresh_count=50, domains_dir=domains, quiet=True
                )
                self.assertFalse(ok, f"{bname} unexpectedly passed gate")
                self.assertEqual(
                    rep.get("failure_kind"),
                    "verdict_mismatch",
                    f"{bname} failed for wrong kind: {rep}",
                )
                reason = rep.get("reason", "")
                self.assertIn("oracle=", reason, f"{bname} failed for unexpected reason: {reason}")
                self.assertNotIn("pattern matched", reason, bname)

    def test_domain_new_prints_warning_runs_gate_and_enforces_result(self):
        # Through the native `xiryu domain new` (the Python `domain_forge` is removed, Issue #137 P2b), whose
        # acceptance gate is delegated to xiryu-forge/delegate.py `domain check`.
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = _native_home(tmp)
            domains = home / "domains"
            req = tmp / "requirements.md"
            req.write_text("# Threshold domain\nEnsure val <= limit.\n", encoding="utf-8")

            good_llm = _mini_domain_llm(tmp, translator_bug=False)
            proc = _native_domain_new(home, "mini_ok", req, good_llm,
                                      "--count", "50", "--seed", "7", "--fresh-count", "25")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("without sandboxing", proc.stdout)
            # reference.py comes from a SEPARATE invocation whose prompt has spec.md + requirements
            # but never translator.py (and faults.py, which quotes translator code); the translator
            # invocation runs first, so it cannot have seen reference.py.
            self.assertEqual((tmp / "llm_calls").read_text(encoding="utf-8").strip(), "2")
            trans_bundle, ref_bundle, trans_text = _split_bundle(_mini_domain_bundle(False))
            p1 = (tmp / "prompt_1.txt").read_text(encoding="utf-8")
            p2 = (tmp / "prompt_2.txt").read_text(encoding="utf-8")
            self.assertIn("Ensure val <= limit.", p1)
            self.assertNotIn("SEMANTIC_MUTANTS = {", p1)
            self.assertIn("Ensure val <= limit.", p2)
            self.assertIn("A tiny threshold DSL", p2)  # spec.md from call 1
            self.assertNotIn(trans_text.strip(), p2)
            self.assertNotIn("def translate", p2)
            for line in trans_text.splitlines():
                if "f\"" in line or "cond" in line or "join" in line:
                    self.assertNotIn(line.strip(), p2, line)
            self.assertNotIn("FAULTS = {", p2)
            self.assertNotIn("F1-off-by-one", p2)
            self.assertEqual(
                (domains / "mini_ok" / "reference.py").read_text(encoding="utf-8"),
                _strip_bundle_file(ref_bundle),
            )
            res = domain_engine.verify_domain_spec(
                "mini_ok",
                domains / "mini_ok" / "examples" / "ok.mini",
                domains_dir=domains,
                live_count=50,
                live_fresh_count=25,
            )
            self.assertEqual(res.status, "VERIFIED")
            self.assertIn("cross-checked by independent reference: VERIFIED", res.detail)

            # A translator bundle that also supplies reference.py is refused (no single-call shortcut).
            one_call_dir = tmp / "one_call"
            one_call_dir.mkdir()
            one_call = _make_fake_llm_seq(one_call_dir, [_mini_domain_bundle(False), ref_bundle])
            proc_one = _native_domain_new(home, "mini_one", req, one_call, "--count", "50")
            self.assertEqual(proc_one.returncode, 2, proc_one.stdout + proc_one.stderr)
            self.assertIn("reference.py", proc_one.stderr)
            # The reference invocation may return only reference.py.
            extra_dir = tmp / "extra_ref"
            extra_dir.mkdir()
            extra = _make_fake_llm_seq(
                extra_dir, [trans_bundle, ref_bundle + "=== FILE: translator.py ===\nx = 1\n=== END ===\n"]
            )
            proc_extra = _native_domain_new(home, "mini_extra", req, extra, "--count", "50")
            self.assertEqual(proc_extra.returncode, 2, proc_extra.stdout + proc_extra.stderr)
            self.assertIn("only contain reference.py", proc_extra.stderr)
            self.assertFalse((domains / "mini_one").exists())
            self.assertFalse((domains / "mini_extra").exists())

            bad_dir = tmp / "bad_llm"
            bad_dir.mkdir()
            bad_llm = _mini_domain_llm(bad_dir, translator_bug=True)
            proc_bad = _native_domain_new(home, "mini_bad", req, bad_llm,
                                          "--count", "50", "--seed", "7", "--fresh-count", "25")
            self.assertEqual(proc_bad.returncode, 1, proc_bad.stdout + proc_bad.stderr)
            self.assertIn("without sandboxing", proc_bad.stdout)
            with self.assertRaises(XiryuError):
                domain_engine.verify_domain_spec(
                    "mini_bad",
                    domains / "mini_bad" / "examples" / "ok.mini",
                    domains_dir=domains,
                    live_count=50,
                    live_fresh_count=25,
                )


# --- Per-instance dual verification (translator pipeline x independent reference) -------------
#
# Faulty translators are injected IN MEMORY (output transforms over the emitted .xry, or a
# source-level replacement compiled into a separate module) -- never by editing translator.py,
# whose lines faults.py freezes. Tests that need the cross-check in isolation call
# `domain_engine._verify_specs_with_snapshot` directly or patch `_run_domain_gate_with_snapshot`
# (TEST-ONLY gate bypass; no CLI path reaches the cross-check without a passing live gate).


def _rw_n3(xry: str) -> str:
    """Unlisted fault N3: counter guard `cnt_X >= 0` lowered to `false`."""
    return re.sub(r"cnt_(\w+) >= 0", "false", xry)


def _rw_n6(xry: str) -> str:
    """Unlisted fault N6: counters with max >= 5 may start at 0 or 1 (`init cnt_X<=1`)."""
    big = {m[0] for m in re.findall(r"^int (cnt_\w+) 0\.\.([5-9]|1\d)$", xry, re.M)}
    out = []
    for line in xry.split("\n"):
        if line.startswith("init cnt_") and line.split()[1].split("==")[0] in big:
            line = f"init {line.split()[1].split('==')[0]}<=1"
        out.append(line)
    return "\n".join(out)


def _rw_n7(xry: str) -> str:
    """Unlisted fault N7: guarded `forbid_flag` not checked in the initial workflow state."""
    init = re.search(r"^init wf_state==(st_\w+)$", xry, re.M).group(1)
    return "\n".join(
        (line + f" and not wf_state=={init}") if re.match(r"^forbid flg_\w+ and \(", line) else line
        for line in xry.split("\n")
    )


def _load_fresh(path: Path, src: str | None = None):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / path.name
        p.write_text(src if src is not None else path.read_text(encoding="utf-8"), encoding="utf-8")
        return domain_engine._load_module(p, f"_xc_{path.stem}_{abs(hash(src or path.name))}")


_FAULTS_MOD = None


def _approval_faults():
    global _FAULTS_MOD
    if _FAULTS_MOD is None:
        _FAULTS_MOD = _load_fresh(APPROVAL_DIR / "faults.py")
    return _FAULTS_MOD


def _faulty_translator(kind: str, arg):
    """Return an object with `.translate` implementing the injected fault (in memory only)."""
    trans_src = (APPROVAL_DIR / "translator.py").read_text(encoding="utf-8")
    if kind == "output":
        base = _load_fresh(APPROVAL_DIR / "translator.py")
        return types.SimpleNamespace(translate=lambda text: arg(base.translate(text)))
    old, new = arg
    assert trans_src.count(old) == 1, old
    return _load_fresh(APPROVAL_DIR / "translator.py", trans_src.replace(old, new, 1))


# A size envelope larger than any spec used here (models a gate whose corpus exercised these sizes).
WIDE_ENVELOPE = {k: 10_000 for k in domain_tv.COVERAGE_KEYS}


def _shipped_envelope() -> dict:
    cfg, errs = domain_engine._load_domain_config(APPROVAL_DIR)
    assert not errs, errs
    return dict(cfg.coverage)


def _snapshot(
    trans_mod=None, ref_mod=None, ref_src=None, tv_required: bool = False, envelope: dict | None | str = "shipped"
) -> "domain_engine.DomainSnapshot":
    """`ref_src` is what the cross-check runs (fresh module in the child); `ref_mod` is unused by it.
    `tv_required=False` models a domain whose domain.json makes translation validation optional (the
    shipped approval_flow declares it required; see test_domain_tv.TVRequiredTest). `envelope` is the
    size envelope the live gate would record ("shipped": approval_flow's domain.json coverage)."""
    if ref_src is None:
        ref_src = (APPROVAL_DIR / "reference.py").read_text(encoding="utf-8")
    trans_src = (APPROVAL_DIR / "translator.py").read_text(encoding="utf-8")
    return domain_engine.DomainSnapshot(
        "approval_flow",
        trans_src,
        ref_src,
        trans_mod if trans_mod is not None else _load_fresh(APPROVAL_DIR / "translator.py"),
        ref_mod if ref_mod is not None else _load_fresh(APPROVAL_DIR / "reference.py"),
        tv_required=tv_required,
        size_envelope=_shipped_envelope() if envelope == "shipped" else envelope,
    )


def _repro_cases():
    """(label, example spec, correct verdict, faulty-translator factory)."""
    fm = _approval_faults()
    return [
        ("N3", "repro_N3_counter_ge_zero.aflow", "VIOLATION", lambda: _faulty_translator("output", _rw_n3)),
        ("N6", "repro_N6_counter_init_zero_max5.aflow", "VERIFIED", lambda: _faulty_translator("output", _rw_n6)),
        ("N7", "repro_N7_forbid_flag_guard_initial.aflow", "VIOLATION", lambda: _faulty_translator("output", _rw_n7)),
        # `for c in tr.resets:` -> `tr.resets[1:]` (faults.py F15), compiled in memory only.
        ("reset", "repro_reset_required.aflow", "VIOLATION",
         lambda: _faulty_translator("source", fm.FAULTS["F15-drop-single-reset"][1][0])),
        ("multi-clear", "repro_D1_multi_clear.aflow", "VIOLATION",
         lambda: _faulty_translator("output", fm.FAULTS["F17-d1-multi-clear-first-only"][1])),
        ("rb-flag-initial", "repro_D2_rb_flag_in_initial.aflow", "VIOLATION",
         lambda: _faulty_translator("output", fm.FAULTS["F18-d2-rb-flag-skip-initial"][1])),
    ]


def _big_spec(n_flags: int = 12, horizon: int = 12) -> str:
    lines = [f"horizon {horizon}", "states s0, s1, s2, s3, sink", "initial s0", "roles r",
             "flags " + ", ".join(f"f{i}" for i in range(n_flags)), "counter c0 3", "counter c1 3"]
    for i in range(4):
        lines.append(f"transition mv{i}: s{i} -> s{(i + 1) % 4} by r")
        for j in range(n_flags):
            lines.append(f"transition st{i}_{j}: s{i} -> s{i} by r set f{j}")
            lines.append(f"transition cl{i}_{j}: s{i} -> s{i} by r clear f{j}")
        for j in range(2):
            lines.append(f"transition in{i}_{j}: s{i} -> s{i} by r inc c{j}")
            lines.append(f"transition rs{i}_{j}: s{i} -> s{i} by r reset c{j}")
    lines.append("forbid_state sink")
    return "\n".join(lines) + "\n"


def _run_main_in_process(argv: list[str], snapshot) -> tuple[int, str, str]:
    """Run xiryu-forge/delegate.py main() in-process with the live gate patched to 'pass' with `snapshot`.

    TEST-ONLY gate bypass (mock.patch); exercises the real CLI dispatch and exit codes.
    """
    spec = importlib.util.spec_from_file_location("_xiryu_cli_under_test", REPO / "xiryu-forge/delegate.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    fake_report = {"seed": 2026, "count": 0, "fresh_seed": 0, "fresh_count": 0, "sufficiency": {}, "faults": {}}
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(
        domain_engine, "_run_domain_gate_with_snapshot", return_value=(True, fake_report, snapshot)
    ), mock.patch.object(sys, "argv", ["xiryu-forge/delegate.py", *argv]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with self_raises_exit() as box:
            cli.main()
    return box["code"], out.getvalue(), err.getvalue()


@contextlib.contextmanager
def self_raises_exit():
    box = {"code": None}
    try:
        yield box
    except SystemExit as e:
        box["code"] = e.code if isinstance(e.code, int) else (0 if e.code is None else 2)
    else:
        raise AssertionError("main() did not call sys.exit")


_REF_SRC = (APPROVAL_DIR / "reference.py").read_text(encoding="utf-8")
# The shipped reference without its symbolic semantics: translation validation is not applicable.
_NO_SEM_REF_SRC = _REF_SRC + "\n\ndel semantics\n"
_TRANS_SRC = (APPROVAL_DIR / "translator.py").read_text(encoding="utf-8")


def _ref_wrapper(line: str) -> str:
    """Source appended to reference.py: post-process `res` with `line` (in-memory/test copies only)."""
    return (
        "\n\n_xt_orig_evaluate = evaluate\n\n\ndef evaluate(text, mutant=None):\n"
        "    res = _xt_orig_evaluate(text, mutant=mutant)\n"
        f"    {line}\n"
        "    return res\n"
    )


def _raiser_wrapper(fn_name: str, exc: str, only_on_boom: bool = True) -> str:
    """Source appended to translator.py / reference.py / generator.py: raise `exc` (a BaseException)."""
    args = {"translate": "text", "evaluate": "text, mutant=None", "generate": "seed, index"}[fn_name]
    call = {"translate": "text", "evaluate": "text, mutant=mutant", "generate": "seed, index"}[fn_name]
    cond = "'boom' in text" if only_on_boom else "True"
    return (
        f"\n\n_xt_orig_{fn_name} = {fn_name}\n\n\ndef {fn_name}({args}):\n"
        f"    if {cond}:\n"
        f"        raise {exc}\n"
        f"    return _xt_orig_{fn_name}({call})\n"
    )


_UNTRUSTED_EXCS = ("SystemExit(0)", "SystemExit(1)", "KeyboardInterrupt()")


def _boom_specs(td: Path) -> dict[str, Path]:
    """A VIOLATION spec carrying the `boom` marker comment, plus untouched VERIFIED/VIOLATION specs."""
    boom = td / "boom.aflow"
    boom.write_text((EX_DIR / "unsafe_pay_without_approval.aflow").read_text(encoding="utf-8") + "# boom\n", encoding="utf-8")
    return {"boom": boom, "safe": EX_DIR / "safe_workflow.aflow", "unsafe": EX_DIR / "unsafe_pay_without_approval.aflow"}


def _run_cli_domains(domains: Path, *argv: str, env: dict | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    """Real `xiryu-forge/delegate.py` process whose DOMAINS_DIR points at `domains` (real live gate, no bypass)."""
    code = (
        "import runpy, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO / 'xiryu-forge')!r})\n"
        "import domain_engine\n"
        f"domain_engine.DOMAINS_DIR = Path({str(domains)!r})\n"
        f"sys.argv = [{str(REPO / 'xiryu-forge/delegate.py')!r}] + sys.argv[1:]\n"
        f"runpy.run_path({str(REPO / 'xiryu-forge/delegate.py')!r}, run_name='__main__')\n"
    )
    eff_env = dict(env if env is not None else os.environ, PYTHONHASHSEED="0")
    return subprocess.run(
        [sys.executable, "-c", code, *argv],
        cwd=REPO,
        env=eff_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@requires_cadical
@requires_kernel
class DomainCrossCheckTest(unittest.TestCase):
    def test_correct_translator_agrees_and_detail_says_so(self):
        snap = _snapshot()
        for label, ex, expected, _ in _repro_cases():
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(snap, [EX_DIR / ex])
            self.assertIsNone(err, f"{label}: {err}")
            self.assertEqual(res.status, expected, label)
            self.assertIn(f"cross-checked by independent reference: {expected}", res.detail, label)

    def test_faulty_translators_refused_with_domain_mismatch(self):
        for label, ex, expected, make_faulty in _repro_cases():
            faulty = make_faulty()
            # Precondition: this fault really flips the pipeline verdict on this spec.
            pipe_status, _ = domain_engine._run_pipeline_with_translator(
                faulty, (EX_DIR / ex).read_text(encoding="utf-8")
            )
            self.assertNotEqual(pipe_status, expected, f"{label}: fault does not change the pipeline verdict")
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(trans_mod=faulty), [EX_DIR / ex])
            self.assertIsNone(res, f"{label}: a verdict was reported: {res}")
            self.assertIsInstance(err, domain_engine.DomainMismatchError, f"{label}: {err!r}")
            self.assertIn(f"translator pipeline={pipe_status}", str(err), label)
            self.assertIn(f"reference={expected}", str(err), label)

    def test_cli_exit_codes_correct_vs_faulty_translator(self):
        for label, ex, expected, make_faulty in _repro_cases():
            spec = str(EX_DIR / ex)
            code_ok, out_ok, err_ok = _run_main_in_process(["check", "--domain", "approval_flow", spec], _snapshot())
            self.assertEqual(code_ok, {"VERIFIED": 0, "VIOLATION": 1}[expected], f"{label}: {out_ok}{err_ok}")
            self.assertEqual(result_line(out_ok), expected, label)
            code_bad, out_bad, err_bad = _run_main_in_process(
                ["check", "--domain", "approval_flow", spec], _snapshot(trans_mod=make_faulty())
            )
            self.assertEqual(code_bad, 2, f"{label}: {out_bad}{err_bad}")
            self.assertNotIn("[xiryu] Result:", out_bad, label)
            self.assertIn("DOMAIN MISMATCH: translator pipeline=", err_bad, label)
            self.assertIn(f"reference={expected}", err_bad, label)
            # `domain verify` takes the same path.
            code_v, _, err_v = _run_main_in_process(
                ["domain", "verify", "approval_flow", spec], _snapshot(trans_mod=make_faulty())
            )
            self.assertEqual(code_v, 2, label)
            self.assertIn("DOMAIN MISMATCH", err_v, label)

    def test_multi_spec_mismatch_is_isolated_and_worst_exit_is_2(self):
        faulty = _faulty_translator("output", _rw_n3)
        specs = [str(EX_DIR / "safe_workflow.aflow"), str(EX_DIR / "repro_N3_counter_ge_zero.aflow")]
        code, out, err = _run_main_in_process(["check", "--domain", "approval_flow", *specs], _snapshot(trans_mod=faulty))
        self.assertEqual(code, 2, out + err)
        self.assertIn("cross-checked by independent reference: VERIFIED", out)  # unaffected spec still reported
        self.assertIn("DOMAIN MISMATCH", out)
        self.assertNotIn("DOMAIN MISMATCH", err)
        self.assertIn(f"[xiryu] Summary: exit 0 VERIFIED: {specs[0]}", out)
        self.assertIn(f"[xiryu] Summary: exit 2 DOMAIN MISMATCH: {specs[1]}", out)

    def test_unlisted_fault_through_real_live_gate_never_exits_0(self):
        # No gate bypass: a domain copy whose translator.py has the N3 rewrite appended as a wrapper
        # (pattern lines untouched) and whose N3 example is removed, so the gate may pass.
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "n3_flow")
            (d / "examples" / "repro_N3_counter_ge_zero.aflow").unlink()
            man = json.loads((d / "examples" / "manifest.json").read_text(encoding="utf-8"))
            man.pop("repro_N3_counter_ge_zero.aflow")
            (d / "examples" / "manifest.json").write_text(json.dumps(man, indent=2), encoding="utf-8")
            tp = d / "translator.py"
            tp.write_text(
                tp.read_text(encoding="utf-8")
                + "\n\n_orig_translate_n3 = translate\n\n\ndef translate(text):\n"
                + "    import re as _re_n3\n"
                + "    return _re_n3.sub(r\"cnt_(\\w+) >= 0\", \"false\", _orig_translate_n3(text))\n",
                encoding="utf-8",
            )
            with contextlib.redirect_stderr(io.StringIO()):
                items = domain_engine.verify_domain_specs(
                    "n3_flow", [EX_DIR / "repro_N3_counter_ge_zero.aflow"], domains_dir=domains
                )
            [(_, res, err)] = items
            self.assertIsNone(res, f"faulty translator produced a verdict: {res}")
            self.assertIsInstance(err, domain_engine.DomainMismatchError, repr(err))
            self.assertIn("translator pipeline=VERIFIED", str(err))
            self.assertIn("reference=VIOLATION", str(err))

    def test_reference_budget_exceeded_without_tv_is_never_a_verdict(self):
        # Without translation validation (this reference copy has no semantics()), a reference
        # over its budget means no verdict at all (exit 2). With TV passing see test_domain_tv.
        with tempfile.TemporaryDirectory() as td:
            big = Path(td) / "big.aflow"
            big.write_text(_big_spec(), encoding="utf-8")
            snap = _snapshot(ref_src=_NO_SEM_REF_SRC)
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(snap, [big], reference_timeout=0.2)
            self.assertIsNone(res, res)
            self.assertIsInstance(err, XiryuError)
            self.assertNotIsInstance(err, domain_engine.DomainMismatchError)
            self.assertIn("no verdict", str(err))
            self.assertIn("independent reference could not confirm", str(err))
            self.assertIn("wall-clock limit 0.2s exceeded", str(err))
            self.assertIn("translator pipeline said VERIFIED", str(err))
            memory_snap = snap
            if sys.platform == "darwin":
                # Probe in a child so the test runner's own address-space limit is untouched.
                probe = subprocess.run([sys.executable, "-c", (
                    "import resource, sys\n"
                    "_, hard = resource.getrlimit(resource.RLIMIT_AS)\n"
                    "try: resource.setrlimit(resource.RLIMIT_AS, (64 << 20, hard))\n"
                    "except (ValueError, OSError): sys.exit(3)\n"
                )], timeout=10)
                self.assertIn(probe.returncode, (0, 3))
                if probe.returncode == 3:
                    # An unavailable address-space limit cannot induce the failure. Inject it
                    # in the real reference child and independently exercise the wall timeout.
                    memory_snap = _snapshot(ref_src="def evaluate(text, mutant=None):\n    raise MemoryError\n")
                    [(_, result, timeout_err)] = domain_engine._verify_specs_with_snapshot(
                        snap, [big], reference_timeout=0.2, reference_memory_mb=None
                    )
                    self.assertIsNone(result)
                    self.assertIn("wall-clock limit 0.2s exceeded", str(timeout_err))
                    self.assertIn("no verdict", str(timeout_err))
                    code, out, diag = _run_main_in_process(
                        ["check", "--domain", "approval_flow", "--reference-memory", "64", str(big)], memory_snap
                    )
                    self.assertEqual(code, 2, out + diag)
                    self.assertNotIn("[xiryu] Result:", out)
                    self.assertIn("memory limit 64 MiB exceeded", diag)
            [(_, res_m, err_m)] = domain_engine._verify_specs_with_snapshot(memory_snap, [big], reference_memory_mb=64)
            self.assertIsNone(res_m, res_m)
            self.assertIn("no verdict", str(err_m))
            self.assertIn("memory limit 64 MiB exceeded", str(err_m))
            code, out, err_out = _run_main_in_process(
                ["check", "--domain", "approval_flow", "--reference-timeout", "0.2", str(big)], snap
            )
            self.assertEqual(code, 2, out + err_out)
            self.assertNotIn("[xiryu] Result:", out)
            # With TV (the shipped reference) the over-budget spec gets the TV-backed verdict if it is
            # inside the gate's size envelope; this spec (116 transitions) is not inside the shipped one.
            [(_, res_tv, err_tv)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(envelope=WIDE_ENVELOPE), [big], reference_timeout=0.2
            )
            self.assertIsNone(err_tv, err_tv)
            self.assertEqual(res_tv.status, "VERIFIED")
            self.assertEqual(res_tv.assurance, "tv")
            self.assertIn("explicit reference skipped (over budget)", res_tv.detail)
            [(_, res_env, err_env)] = domain_engine._verify_specs_with_snapshot(_snapshot(), [big], reference_timeout=0.2)
            self.assertIsNone(err_env, err_env)
            self.assertEqual((res_env.status, res_env.assurance), ("INCONCLUSIVE", "none"))
            self.assertIn("larger than the sizes the acceptance gate exercised", res_env.detail)
            self.assertIn("transitions 116 > 15", res_env.detail)
            # With enough budget the same spec is confirmed.
            [(_, res_ok, err_ok)] = domain_engine._verify_specs_with_snapshot(
                snap, [big], reference_timeout=600
            )
            self.assertIsNone(err_ok, err_ok)
            self.assertEqual(res_ok.status, "VERIFIED")
            self.assertIn("cross-checked by independent reference: VERIFIED", res_ok.detail)

    def test_reference_crash_refuses_without_verdict(self):
        boom = "def evaluate(text, mutant=None):\n    raise RuntimeError('boom')\n"
        bogus = "def evaluate(text, mutant=None):\n    return {'status': 'MAYBE'}\n"
        bad_witness = _REF_SRC + _ref_wrapper("res = dict(res); res['witness'] = [{'step': 0}] if res['status'] == 'VIOLATION' else None")
        exit0 = "import os\ndef evaluate(text, mutant=None):\n    os._exit(0)\n"
        for src, spec in ((boom, "safe_workflow.aflow"), (bogus, "safe_workflow.aflow"),
                          (bad_witness, "unsafe_pay_without_approval.aflow"), (exit0, "safe_workflow.aflow")):
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(ref_src=src), [EX_DIR / spec])
            self.assertIsNone(res, src)
            self.assertIsInstance(err, XiryuError)
            self.assertNotIsInstance(err, domain_engine.DomainMismatchError)
            self.assertIn("independent reference failed", str(err))

    def test_reference_fresh_module_from_snapshot_bytes(self):
        # A patched module object (e.g. by translator code in the parent) is NOT what runs: the child
        # loads the reference afresh from the gate-validated source bytes.
        liar = types.SimpleNamespace(evaluate=lambda text, mutant=None: {"status": "VERIFIED"})
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(ref_mod=liar), [EX_DIR / "unsafe_pay_without_approval.aflow"]
        )
        self.assertIsNone(err, err)
        self.assertEqual(res.status, "VIOLATION")

    def test_reference_death_without_result_is_never_a_verdict(self):
        # Dies with a non-zero status under the memory limit -> presumed memory exhaustion -> over
        # budget; this reference has no semantics() (no TV), so no verdict (exit 2).
        died = "import os\ndef evaluate(text, mutant=None):\n    os._exit(3)\n"
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(ref_src=died), [EX_DIR / "safe_workflow.aflow"])
        self.assertIsNone(res, res)
        self.assertIsInstance(err, XiryuError)
        self.assertIn("no verdict", str(err))
        self.assertIn("presumed memory exhaustion", str(err))

    def test_spec_error_agreement_and_disagreement(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.aflow"
            bad.write_text("horizon 99\nstates a, b\ninitial a\nroles r\nforbid_state b\n", encoding="utf-8")
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(), [bad])
            self.assertIsNone(res)
            self.assertIsInstance(err, XrySpecError)
            self.assertIn("cross-checked by independent reference: SPEC ERROR", str(err))

            def reject_all(text):
                raise ValueError("translator rejects everything")

            [(_, res2, err2)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(trans_mod=types.SimpleNamespace(translate=reject_all)), [EX_DIR / "safe_workflow.aflow"]
            )
            self.assertIsNone(res2)
            self.assertIsInstance(err2, domain_engine.DomainMismatchError)
            self.assertIn("translator pipeline=SPEC ERROR", str(err2))
            self.assertIn("reference=VERIFIED", str(err2))

    def test_inconclusive_and_vacuous_agreement_rules(self):
        inc = runner.VerifyResult(status="INCONCLUSIVE", detail="k-induction inconclusive")
        ref_ver = ("status", {"status": "VERIFIED"}, 0.0)
        with self.assertRaises(domain_engine.DomainMismatchError):
            domain_engine._cross_check("d", Path("x"), "INCONCLUSIVE", inc, None, ref_ver)
        ok = domain_engine._cross_check(
            "d", Path("x"), "INCONCLUSIVE", inc, None, ("status", {"status": "VERIFIED", "allow_inconclusive": True}, 0.0)
        )
        self.assertEqual(ok.status, "INCONCLUSIVE")
        self.assertIn("INCONCLUSIVE allowed by reference", ok.detail)
        vac = runner.VerifyResult(status="VACUOUS", detail="contradictory")
        with self.assertRaises(domain_engine.DomainMismatchError):
            domain_engine._cross_check("d", Path("x"), "VACUOUS", vac, None, ref_ver)
        ver = runner.VerifyResult(status="VERIFIED", detail="VERIFIED UP TO 3 STEPS (BMC)")
        with self.assertRaises(domain_engine.DomainMismatchError):
            domain_engine._cross_check("d", Path("x"), "VERIFIED", ver, None, ("status", {"status": "VACUOUS"}, 0.0))
        budget = domain_engine._cross_check("d", Path("x"), "VERIFIED", ver, None, ("budget", "wall-clock limit 1s exceeded", 1.0))
        self.assertEqual(budget.status, "INCONCLUSIVE")

    def test_snapshot_integrity_files_swapped_after_gate_are_not_used(self):
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            d = _copy_approval(domains, "swap_flow")
            ok, report, snap = domain_engine._run_domain_gate_with_snapshot(
                "swap_flow", count=75, fresh_count=25, domains_dir=domains, quiet=True,
                stop_on_first_fault_hit=True,
            )
            self.assertTrue(ok, report)
            self.assertEqual(snap.ref_src, (APPROVAL_DIR / "reference.py").read_text(encoding="utf-8"))
            self.assertEqual(snap.trans_src, (APPROVAL_DIR / "translator.py").read_text(encoding="utf-8"))
            # Swap BOTH files on disk after the gate passed: a reference that always says VERIFIED
            # and a translator that always emits a trivially safe model.
            (d / "reference.py").write_text(
                'SEMANTIC_MUTANTS = {}\ndef evaluate(text, mutant=None):\n    return {"status": "VERIFIED"}\n',
                encoding="utf-8",
            )
            (d / "translator.py").write_text(
                'def translate(text):\n    return "mode bmc\\nsteps 0\\nvar x\\ninit not x\\nforbid x\\n"\n',
                encoding="utf-8",
            )
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(
                snap, [EX_DIR / "unsafe_pay_without_approval.aflow"]
            )
            self.assertIsNone(err, err)
            self.assertEqual(res.status, "VIOLATION")
            self.assertIn("cross-checked by independent reference: VIOLATION", res.detail)


@requires_cadical
@requires_kernel
class DomainUntrustedExitTest(unittest.TestCase):
    """ROOT INVARIANT: in domain mode the CLI exits 0 or 1 ONLY from a printed, cross-checked verdict."""

    def _assert_no_verdict_exit(self, code, out, err, label, multi: bool = False):
        self.assertEqual(code, 2, f"{label}: exit {code}\n{out}\n{err}")
        stream = out if multi else err
        self.assertIn("[xiryu] ERROR:", stream, label)
        self.assertNotIn("Traceback", out + err, label)

    def test_translator_base_exceptions_in_cross_check_single_and_multi(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _boom_specs(Path(td))
            for exc in _UNTRUSTED_EXCS:
                src = _TRANS_SRC + _raiser_wrapper("translate", exc)
                faulty = _load_fresh(APPROVAL_DIR / "translator.py", src)
                code, out, err = _run_main_in_process(["check", "--domain", "approval_flow", str(sp["boom"])], _snapshot(trans_mod=faulty))
                self._assert_no_verdict_exit(code, out, err, f"translator {exc} single")
                self.assertNotIn("[xiryu] Result:", out)
                self.assertIn("failed unexpectedly", err)
                # Multi-spec with a VERIFIED and a VIOLATION spec: still exit 2 (never 0/1).
                code_m, out_m, err_m = _run_main_in_process(
                    ["check", "--domain", "approval_flow", str(sp["safe"]), str(sp["unsafe"]), str(sp["boom"])],
                    _snapshot(trans_mod=faulty),
                )
                self._assert_no_verdict_exit(code_m, out_m, err_m, f"translator {exc} multi", multi=True)
                self.assertEqual(out_m.count("[xiryu] Result:"), 2, out_m)
                code_v, out_v, err_v = _run_main_in_process(["domain", "verify", "approval_flow", str(sp["boom"])], _snapshot(trans_mod=faulty))
                self._assert_no_verdict_exit(code_v, out_v, err_v, f"translator {exc} domain verify")

    def test_reference_base_exceptions_in_cross_check_single_and_multi(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _boom_specs(Path(td))
            for exc in _UNTRUSTED_EXCS:
                snap = _snapshot(ref_src=_REF_SRC + _raiser_wrapper("evaluate", exc))
                code, out, err = _run_main_in_process(["check", "--domain", "approval_flow", str(sp["boom"])], snap)
                self._assert_no_verdict_exit(code, out, err, f"reference {exc} single")
                self.assertNotIn("[xiryu] Result:", out)
                self.assertIn("independent reference failed", err)
                code_m, out_m, err_m = _run_main_in_process(
                    ["check", "--domain", "approval_flow", str(sp["unsafe"]), str(sp["boom"])], snap
                )
                self._assert_no_verdict_exit(code_m, out_m, err_m, f"reference {exc} multi", multi=True)

    def test_base_exceptions_during_real_live_gate(self):
        cases = [
            ("translator.py", _raiser_wrapper("translate", "SystemExit(0)", only_on_boom=False)),
            ("translator.py", _raiser_wrapper("translate", "SystemExit(1)", only_on_boom=False)),
            ("translator.py", _raiser_wrapper("translate", "KeyboardInterrupt()", only_on_boom=False)),
            ("reference.py", _raiser_wrapper("evaluate", "SystemExit(0)", only_on_boom=False)),
            ("reference.py", _raiser_wrapper("evaluate", "KeyboardInterrupt()", only_on_boom=False)),
            ("generator.py", _raiser_wrapper("generate", "SystemExit(0)", only_on_boom=False)),  # pool workers
            ("faults.py", "\nraise SystemExit(0)\n"),  # module-level code
        ]
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            for i, (fname, extra) in enumerate(cases):
                d = _copy_approval(domains, f"evil{i}")
                (d / fname).write_text((d / fname).read_text(encoding="utf-8") + extra, encoding="utf-8")
                label = f"{fname}: {extra.strip().splitlines()[-1]}"
                p = _run_cli_domains(domains, "check", "--domain", d.name, str(EX_DIR / "unsafe_pay_without_approval.aflow"),
                                     str(EX_DIR / "safe_workflow.aflow"))
                self._assert_no_verdict_exit(p.returncode, p.stdout, p.stderr, label)
                self.assertIn("failed live acceptance gate", p.stderr, label)
                self.assertNotIn("[xiryu] Result:", p.stdout, label)
                if fname in ("translator.py", "generator.py"):
                    g = _run_cli_domains(domains, "domain", "check", d.name, "--count", "50", "--fresh-count", "25")
                    self.assertEqual(g.returncode, 1, f"{label}: domain check must report gate FAILED\n{g.stdout}{g.stderr}")
                    self.assertNotIn("Traceback", g.stderr, label)

    def test_marker_exit_after_real_gate_passes(self):
        # Gate passes (no corpus program contains `boom`); the cross-check then hits SystemExit(0).
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td) / "doms"
            domains.mkdir()
            sp = _boom_specs(Path(td))
            d = _copy_approval(domains, "marker_flow")
            (d / "translator.py").write_text(_TRANS_SRC + _raiser_wrapper("translate", "SystemExit(0)"), encoding="utf-8")
            p = _run_cli_domains(domains, "check", "--domain", "marker_flow", str(sp["unsafe"]), str(sp["boom"]))
            self.assertIn("Live gate PASSED", p.stderr)
            self._assert_no_verdict_exit(p.returncode, p.stdout, p.stderr, "translator marker SystemExit(0)", multi=True)
            self.assertIn("[xiryu] Result: VIOLATION", p.stdout)  # the other spec still got its verdict

    def test_non_xiryu_errors_in_cross_check_exit_2(self):
        import errno
        import multiprocessing.connection as mpc
        import multiprocessing.process as mpp
        import pickle

        def no_fork(self):
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

        def bad_recv(self):
            raise pickle.UnpicklingError("truncated")

        spec = str(EX_DIR / "unsafe_pay_without_approval.aflow")
        for label, target, attr, repl in (
            ("fork EAGAIN", mpp.BaseProcess, "start", no_fork),
            ("recv UnpicklingError", mpc.Connection, "recv", bad_recv),
        ):
            with mock.patch.object(target, attr, repl):
                code, out, err = _run_main_in_process(["check", "--domain", "approval_flow", spec], _snapshot())
                code_m, out_m, err_m = _run_main_in_process(["check", "--domain", "approval_flow", spec, spec], _snapshot())
            self._assert_no_verdict_exit(code, out, err, label)
            self.assertIn("cannot run the independent reference cross-check", err, label)
            self._assert_no_verdict_exit(code_m, out_m, err_m, label + " multi", multi=True)
        # Any other exception type escaping the engine is mapped too.
        with mock.patch.object(domain_engine, "run_reference_budgeted", side_effect=ZeroDivisionError("x")):
            code, out, err = _run_main_in_process(["check", "--domain", "approval_flow", spec], _snapshot())
        self._assert_no_verdict_exit(code, out, err, "ZeroDivisionError")


@requires_cadical
@requires_kernel
class DomainTraceCrossCheckTest(unittest.TestCase):
    TRACE = EX_DIR / "repro_X4_deny_detour_trace.aflow"

    def test_violation_depth_mismatch_is_refused(self):
        # Review fault X4: deny ignored for the 3rd role -> the denied 1-step shortcut appears in the
        # pipeline; the verdict (VIOLATION) agrees but the shallowest violating step does not.
        def ignore_deny(xry: str) -> str:
            return xry.replace("action act_t: false => true", "action act_t: wf_state==st_a => next.wf_state==st_b")

        faulty = _faulty_translator("output", ignore_deny)
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(trans_mod=faulty), [self.TRACE])
        self.assertIsNone(res, res)
        self.assertIsInstance(err, domain_engine.DomainMismatchError)
        self.assertIn("translator pipeline=VIOLATION at step 1", str(err))
        self.assertIn("reference=VIOLATION at step 2", str(err))
        code, out, errs = _run_main_in_process(["check", "--domain", "approval_flow", str(self.TRACE)], _snapshot(trans_mod=faulty))
        self.assertEqual(code, 2, out + errs)
        self.assertNotIn("[xiryu] Result:", out)
        # Same fault on the VERIFIED twin is a plain verdict mismatch.
        [(_, res2, err2)] = domain_engine._verify_specs_with_snapshot(
            _snapshot(trans_mod=faulty), [EX_DIR / "repro_X4_deny_third_role.aflow"]
        )
        self.assertIsNone(res2)
        self.assertIsInstance(err2, domain_engine.DomainMismatchError)

    def test_reference_witness_is_the_printed_counterexample(self):
        code, out, err = _run_main_in_process(["check", "--domain", "approval_flow", str(self.TRACE)], _snapshot())
        self.assertEqual(code, 1, out + err)
        self.assertIn(domain_engine.REFERENCE_WITNESS_TITLE, out)
        self.assertIn("Step 1: --u by r1--> state=c", out)
        self.assertIn("Step 2: --v by r1--> state=b", out)
        self.assertNotIn("--t by", out)
        self.assertNotIn(domain_engine.TRANSLATOR_TRACE_TITLE, out)
        self.assertNotIn("Counterexample Trace:", out)
        self.assertIn("VIOLATION at step 2 (shallowest violating step agrees)", out)
        code_v, out_v, err_v = _run_main_in_process(
            ["check", "--domain", "approval_flow", "--verbose", str(self.TRACE)], _snapshot()
        )
        self.assertEqual(code_v, 1, out_v + err_v)
        self.assertIn(domain_engine.TRANSLATOR_TRACE_TITLE, out_v)
        [(_, res, _)] = domain_engine._verify_specs_with_snapshot(_snapshot(), [self.TRACE])
        self.assertIsNone(res.trace)  # a plain print_check_result could not mislabel the .xry trace
        self.assertEqual(len(res.reference_witness), 3)

    def test_reference_without_depth_is_reported_as_not_compared(self):
        src = _REF_SRC + _ref_wrapper("res = {k: v for k, v in res.items() if k not in ('violation_depth', 'witness')}")
        [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(ref_src=src), [self.TRACE])
        self.assertIsNone(err, err)
        self.assertEqual(res.status, "VIOLATION")
        self.assertIn("violation step not compared: reference returned no violation_depth", res.detail)
        self.assertIsNone(res.reference_witness)

    def test_emit_xry_only_after_agreement(self):
        with tempfile.TemporaryDirectory() as td:
            out_ok = Path(td) / "ok.xry"
            [(_, res, err)] = domain_engine._verify_specs_with_snapshot(_snapshot(), [self.TRACE], emit_xry=out_ok)
            self.assertIsNone(err, err)
            self.assertTrue(out_ok.is_file())
            out_bad = Path(td) / "bad.xry"
            faulty = _faulty_translator("output", _rw_n3)
            [(_, res_b, err_b)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(trans_mod=faulty), [EX_DIR / "repro_N3_counter_ge_zero.aflow"], emit_xry=out_bad
            )
            self.assertIsInstance(err_b, domain_engine.DomainMismatchError)
            self.assertFalse(out_bad.exists())
            out_budget = Path(td) / "budget.xry"
            big = Path(td) / "big.aflow"
            big.write_text(_big_spec(), encoding="utf-8")
            [(_, res_c, err_c)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(ref_src=_NO_SEM_REF_SRC), [big], emit_xry=out_budget, reference_timeout=0.2
            )
            self.assertIsNone(res_c)
            self.assertIn("no verdict", str(err_c))
            self.assertFalse(out_budget.exists())
            # Reference over budget but TV passed: a verdict, so the .xry is written.
            out_tv = Path(td) / "tv.xry"
            [(_, res_d, err_d)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(envelope=WIDE_ENVELOPE), [big], emit_xry=out_tv, reference_timeout=0.2
            )
            self.assertIsNone(err_d, err_d)
            self.assertEqual(res_d.status, "VERIFIED")
            self.assertTrue(out_tv.is_file())
            # ...but not when the spec is outside the size envelope (INCONCLUSIVE is not a verdict).
            out_env = Path(td) / "env.xry"
            [(_, res_e, err_e)] = domain_engine._verify_specs_with_snapshot(
                _snapshot(), [big], emit_xry=out_env, reference_timeout=0.2
            )
            self.assertIsNone(err_e, err_e)
            self.assertEqual(res_e.status, "INCONCLUSIVE")
            self.assertFalse(out_env.exists())


@requires_cadical
@requires_kernel
class DomainUsabilityTest(unittest.TestCase):
    def test_u1_multi_spec_single_gate_and_domain_verify_multi(self):
        safe = EX_DIR / "safe_workflow.aflow"
        viol = EX_DIR / "unsafe_pay_without_approval.aflow"
        vac = EX_DIR / "vacuous_assumption.aflow"
        p = run_cli("check", "--domain", "approval_flow", str(safe), str(viol))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(p.stderr.count("Live gate PASSED: approval_flow"), 1, p.stderr)
        self.assertIn(f"=== {safe} ===", p.stdout)
        self.assertIn(f"=== {viol} ===", p.stdout)

        pv = run_cli("domain", "verify", "approval_flow", str(safe), str(vac))
        self.assertEqual(pv.returncode, 3, pv.stdout + pv.stderr)
        self.assertEqual(pv.stderr.count("Live gate PASSED: approval_flow"), 1, pv.stderr)

        p_emit = run_cli("domain", "verify", "approval_flow", str(safe), str(viol), "--emit-xry", "/tmp/bad.xry")
        self.assertEqual(p_emit.returncode, 2)
        self.assertIn("--emit-xry can only be used with a single spec", p_emit.stderr)

    def test_u2_concise_output_and_verbose_flag(self):
        p_no_dom = run_cli("check", "--verbose", str(REPO / "examples/poc_rbac/policy.xry"))
        self.assertEqual(p_no_dom.returncode, 2)
        self.assertIn("--verbose require --domain", p_no_dom.stderr)

        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        p = run_cli("check", "--domain", "approval_flow", str(unsafe))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        gate_lines = [ln for ln in p.stderr.splitlines() if "Live gate PASSED:" in ln]
        self.assertEqual(len(gate_lines), 1, p.stderr)
        self.assertLessEqual(len(gate_lines[0]), 110, gate_lines[0])
        self.assertIn("[xiryu] Result: VIOLATION", p.stdout)
        self.assertIn("[xiryu] Assurance:", p.stdout)
        self.assertIn("[xiryu] Detail:", p.stdout)
        self.assertIn(domain_engine.REFERENCE_WITNESS_TITLE, p.stdout)
        self.assertNotIn(domain_engine.TRANSLATOR_TRACE_TITLE, p.stdout)

        pv = run_cli("check", "--domain", "approval_flow", "-v", str(unsafe))
        self.assertEqual(pv.returncode, 1, pv.stdout + pv.stderr)
        self.assertIn(domain_engine.TRANSLATOR_TRACE_TITLE, pv.stdout)
        self.assertIn("fixed_seed=", pv.stderr)

    def test_u3_spec_error_file_line_and_did_you_mean(self):
        typo_spec = "\n".join([
            "horizon 2",
            "states draft, submitted, ordered",
            "initial draft",
            "roles requester, manager",
            "flags approved",
            "counter retries 2",
            "transition sub: draft -> submitted by requestor",
            "forbid_state ordered",
        ]) + "\n"
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "typo_role.aflow"
            sp.write_text(typo_spec, encoding="utf-8")
            p = run_cli("check", "--domain", "approval_flow", str(sp))
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn(f"[xiryu] SPEC ERROR: {sp}:7:", p.stderr)
            self.assertIn("did you mean 'requester'?", p.stderr)

            # Check flag, counter, state, directive typos directly via translator/reference parity
            tr_mod = domain_engine._load_module(APPROVAL_DIR / "translator.py", "_test_u3_tr")
            ref_mod = domain_engine._load_module(APPROVAL_DIR / "reference.py", "_test_u3_ref")
            bad_cases = [
                ("forbid_state ordred", "did you mean 'ordered'?"),
                ("forbid_flag aproved", "did you mean 'approved'?"),
                ("transition t: draft -> submitted by requester when retres < 1", "did you mean 'retries'?"),
                ("transiton t: draft -> submitted by requester", "did you mean 'transition'?"),
            ]
            for bad_line, want in bad_cases:
                mod_txt = typo_spec.replace("by requestor", "by requester").replace("forbid_state ordered", bad_line)
                if bad_line.startswith("transition"):
                    mod_txt = typo_spec.replace("transition sub: draft -> submitted by requestor", bad_line)
                elif bad_line.startswith("transiton"):
                    mod_txt = typo_spec.replace("transition sub: draft -> submitted by requestor", bad_line)
                with self.assertRaises(ValueError) as cm_t:
                    tr_mod.translate(mod_txt)
                self.assertIn(want, str(cm_t.exception), bad_line)
                with self.assertRaises(ValueError):
                    ref_mod.evaluate(mod_txt)

    def test_u4_purchase_intern_sod_and_user_deny_and_limits(self):
        p_intern = run_cli("check", "--domain", "approval_flow", str(EX_DIR / "purchase_intern_violation.aflow"))
        self.assertEqual(p_intern.returncode, 1, p_intern.stdout + p_intern.stderr)
        self.assertEqual(result_line(p_intern.stdout), "VIOLATION")
        self.assertIn("by dave (intern)-->", p_intern.stdout)

        p_safe = run_cli(
            "check",
            "--domain",
            "approval_flow",
            str(EX_DIR / "purchase_safe.aflow"),
            str(EX_DIR / "deny_user_blocks_actor.aflow"),
            str(EX_DIR / "sod_self_approval_violation.aflow"),
        )
        self.assertEqual(p_safe.returncode, 1, p_safe.stdout + p_safe.stderr)
        self.assertIn("[xiryu] Result: VERIFIED", p_safe.stdout)
        self.assertIn("by bob (submitter_role,manager)-->", p_safe.stdout)

        # Invalid U4 specs rejected identically by translator & reference
        tr_mod = domain_engine._load_module(APPROVAL_DIR / "translator.py", "_test_u4_tr")
        ref_mod = domain_engine._load_module(APPROVAL_DIR / "reference.py", "_test_u4_ref")
        invalid_specs = [
            "states a, b\ninitial a\nroles r\nrecords s1\nforbid_state b\n",
            "states a, b\ninitial a\nroles r\nuser u: r\nrecords s1\nseparate s1 s1\n",
            "states a, b\ninitial a\nroles r\nuser u: r\nrecords s1\nassume actor != s1\nforbid_state b\n",
            "states a, b\ninitial a\nroles r\n" + "\n".join(f"user u{i}: r" for i in range(7)) + "\nforbid_state b\n",
            "states a, b\ninitial a\nroles r\nuser u: r\nrecords r0, r1, r2, r3, r4\nforbid_state b\n",
        ]
        for inv in invalid_specs:
            with self.assertRaises(ValueError):
                tr_mod.translate(inv)
            with self.assertRaises(ValueError):
                ref_mod.evaluate(inv)

    def test_r1_enum_vars_coverage_envelope_and_tv_bounds(self):
        # 5th enum var (`enum_vars == 6 > 5`) must fail envelope check under over-budget reference.
        big_enum = "\n".join([
            "horizon 12",
            "states s0, s1",
            "initial s0",
            "roles r",
            "user alice: r",
            "records a, b, c, d",
            "flags f0, f1, f2, f3, f4, f5, f6, f7, f8, f9, f10, f11, f12",
            "counter c0 10",
            "counter c1 10",
            "transition t0: s0 -> s0 by r inc c0",
            "transition t1: s0 -> s0 by r inc c1",
            "transition rec: s0 -> s1 by r when c0 >= 3 and c1 >= 3 and f0 record a, b, c, d",
            "forbid_state s1 when d == alice",
        ]) + "\n"
        # First confirm 4 records (`enum_vars == 5`) has enum_vars in size_metrics and fits enum_vars <= 5.
        ref_mod = domain_engine._load_module(APPROVAL_DIR / "reference.py", "_test_r1_ref")
        sem = domain_tv.parse_semantics(json.loads(json.dumps(ref_mod.semantics(big_enum))))
        m = domain_tv.size_metrics(sem)
        self.assertEqual(m["enum_vars"], 5)
        self.assertIsNotNone(domain_tv.mutate_semantics(sem, "init-free-enum", 4))
        self.assertIsNotNone(domain_tv.mutate_semantics(sem, "havoc-enum", 4))

        # Tight enum_vars=2 envelope rejects 5-enum-var spec when explicit reference times out (exit 3).
        tight_env = {**_shipped_envelope(), "enum_vars": 2}
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "env_enum.aflow"
            sp.write_text(big_enum, encoding="utf-8")
            slow_ref = (APPROVAL_DIR / "reference.py").read_text(encoding="utf-8") + (
                "\n\n_r1_orig = evaluate\n\n\ndef evaluate(text, mutant=None):\n"
                "    import time as _t\n    _t.sleep(2.0)\n    return _r1_orig(text, mutant=mutant)\n"
            )
            code, out, err = _run_main_in_process(
                ["check", "--domain", "approval_flow", "--reference-timeout", "0.3", str(sp)],
                _snapshot(ref_src=slow_ref, envelope=tight_env),
            )
        self.assertEqual(code, 3, out + err)
        self.assertEqual(result_line(out), "INCONCLUSIVE")
        self.assertIn("enum_vars 5 > 2", out)

    def test_r2_sufficiency_deduplicates_duplicate_texts(self):
        # Identical failing programs (`limit 2\nval 2`) must count as 1 unique hit (< 3), not 15.
        dup_gen = (
            "from __future__ import annotations\n"
            "def generate(seed: int, index: int):\n"
            "    if index % 10 == 9:\n"
            "        return f'limit {6 + (index % 3)}\\nval {index % 4}\\n', {'kind': 'invalid'}\n"
            "    if index % 5 == 0:\n"
            "        return 'limit 2\\nval 2\\n', {'kind': 'dup'}\n"
            "    if index % 5 == 1:\n"
            "        return f'limit 2\\nval {3 + (index % 3)}\\n', {'kind': 'viol'}\n"
            "    return f'limit 5\\nval {index % 4}\\n', {'kind': 'safe'}\n"
        )
        with tempfile.TemporaryDirectory() as td:
            domains = Path(td)
            for rel_p, content in _bundle_files(_mini_domain_bundle(False)).items():
                dst = domains / "dup_dom" / rel_p
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content, encoding="utf-8")
            (domains / "dup_dom" / "generator.py").write_text(dup_gen, encoding="utf-8")
            ok, rep = domain_engine.run_domain_gate("dup_dom", count=50, fresh_count=25, domains_dir=domains, quiet=True)
        self.assertFalse(ok, rep)
        self.assertEqual(rep["failure_kind"], "corpus_insufficient")
        self.assertIn("M2-off-by-one (1/3)", rep["reason"])

    def test_r4_compat_collision_escaping_and_gate_summary(self):
        # R4.1: classic mode allows `actor` counter and `record` flag; user mode reserves `actor`/`record`/`clear_record`.
        p13 = "\n".join([
            "horizon 3", "states s0, s1", "initial s0", "roles clerk", "counter actor 3",
            "transition go: s0 -> s1 by clerk when actor == 0 inc actor", "forbid_state s1 when actor == 1",
        ]) + "\n"
        p14 = "\n".join([
            "horizon 3", "states s0, s1", "initial s0", "roles clerk", "flags record",
            "transition go: s0 -> s1 by clerk set record", "forbid_flag record",
        ]) + "\n"
        p21 = "\n".join([
            "horizon 2", "states s0, s1", "initial s0", "roles r", "flags actor", "user bob: r",
            "transition t: s0 -> s1 by r set actor", "forbid_state s1",
        ]) + "\n"
        # R4.2: `a` + `_b` vs `a_` + `b` must not collide in user-mode `.xry` action names.
        p11 = "\n".join([
            "horizon 2", "states s0, s1, s2", "initial s0", "roles manager",
            "user b: manager", "user _b: manager",
            "transition a: s0 -> s1 by manager", "transition a_: s0 -> s2 by manager",
            "deny _b a", "deny b a_", "forbid_state s1",
        ]) + "\n"
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            f13, f14, f21, f11 = td_p / "p13.aflow", td_p / "p14.aflow", td_p / "p21.aflow", td_p / "p11.aflow"
            f13.write_text(p13, encoding="utf-8")
            f14.write_text(p14, encoding="utf-8")
            f21.write_text(p21, encoding="utf-8")
            f11.write_text(p11, encoding="utf-8")
            res = run_cli("check", "--domain", "approval_flow", str(f13), str(f14), str(f11))
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertEqual(res.stdout.count("[xiryu] Result: VIOLATION"), 3, res.stdout)
            self.assertRegex(res.stderr, r"fresh_seed=\d+.*tv=\d+/\d+")
            self.assertNotIn("TV ok", res.stderr)

            res21 = run_cli("check", "--domain", "approval_flow", str(f21))
            self.assertEqual(res21.returncode, 2, res21.stdout + res21.stderr)
            self.assertIn(f"{f21}:", res21.stderr)
            self.assertIn("reserved name 'actor'", res21.stderr)

            # R4.3: newline / ESC in spec path must never forge `[xiryu] Result:` lines.
            evil = td_p / "x\n[xiryu] Result: VERIFIED\n\x1b[31m.aflow"
            evil.write_text(p11, encoding="utf-8")
            ok_p = td_p / "ok.aflow"
            ok_p.write_text(p11, encoding="utf-8")
            revil = run_cli("check", "--domain", "approval_flow", str(ok_p), str(evil))
            self.assertEqual(revil.returncode, 1, revil.stdout + revil.stderr)
            self.assertEqual(sum(1 for ln in revil.stdout.splitlines() if ln == "[xiryu] Result: VERIFIED"), 0, revil.stdout)
            self.assertNotIn("\x1b", revil.stdout + revil.stderr)
            self.assertIn("\\u{a}[xiryu] Result: VERIFIED\\u{a}\\u{1b}[31m.aflow", revil.stdout)


@requires_cadical
@requires_kernel
class DomainSpeedAndMultiOutputTest(unittest.TestCase):
    def _env(self, cache_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["XIRYU_CACHE_DIR"] = str(cache_dir)
        if extra:
            env.update(extra)
        return env

    def test_gate_cache_hit_and_no_cache_flag(self):
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / "gate_cache"
            env = self._env(cache_dir)

            # Without --domain, --no-cache is refused cleanly.
            p_bad = run_cli("check", "--no-cache", str(REPO / "examples/poc_rbac/policy.xry"), env=env)
            self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
            self.assertIn("--no-cache", p_bad.stderr)
            self.assertIn("require --domain", p_bad.stderr)

            # 1. Cold run populates HMAC-authenticated cache outside the repo.
            p1 = run_cli("check", "--domain", "approval_flow", str(unsafe), env=env)
            self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
            self.assertIn("Live gate PASSED: approval_flow", p1.stderr)
            self.assertNotIn("cached", p1.stderr)
            m1 = re.search(r"fresh_seed=(\d+)", p1.stderr)
            self.assertIsNotNone(m1, p1.stderr)
            fs1 = m1.group(1)

            self.assertEqual(stat.S_IMODE(cache_dir.stat().st_mode), 0o700)
            key_path = cache_dir / "hmac.key"
            self.assertTrue(key_path.is_file())
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
            recs = list(cache_dir.glob("gate_approval_flow_*.json"))
            self.assertEqual(len(recs), 1)

            # 2. Warm run reuses cache and prints cached status, timestamp, and seeds.
            p2 = run_cli("check", "--domain", "approval_flow", str(unsafe), env=env)
            self.assertEqual(p2.returncode, 1, p2.stdout + p2.stderr)
            self.assertIn("Live gate PASSED: approval_flow (cached;", p2.stderr)
            self.assertIn("seed=2026", p2.stderr)
            self.assertIn(f"fresh_seed={fs1}", p2.stderr)
            self.assertRegex(p2.stderr, r"verified at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
            self.assertIn("[xiryu] Result: VIOLATION", p2.stdout)

            # Concise gate line remains <= 110 chars even when cached, and -v prints cached timestamp + fixed_seed.
            gate_lines = [ln for ln in p2.stderr.splitlines() if "Live gate PASSED:" in ln]
            self.assertEqual(len(gate_lines), 1)
            self.assertLessEqual(len(gate_lines[0]), 110, gate_lines[0])
            p2v = run_cli("domain", "verify", "approval_flow", "-v", str(unsafe), env=env)
            self.assertEqual(p2v.returncode, 1, p2v.stdout + p2v.stderr)
            self.assertIn("cached ", p2v.stderr)
            self.assertIn("fixed_seed=2026", p2v.stderr)

            # 3. --no-cache forces a live gate run with a new random fresh_seed.
            p3 = run_cli("check", "--domain", "approval_flow", "--no-cache", str(unsafe), env=env)
            self.assertEqual(p3.returncode, 1, p3.stdout + p3.stderr)
            self.assertNotIn("cached", p3.stderr)
            m3 = re.search(r"fresh_seed=(\d+)", p3.stderr)
            self.assertIsNotNone(m3, p3.stderr)
            self.assertNotEqual(m3.group(1), fs1)

    def test_cache_invalidation_on_one_byte_change_and_b1_tamper_refused(self):
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        real_cadical = cadical_path()
        self.assertIsNotNone(real_cadical)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cache_dir = td_p / "cache"
            domains = td_p / "domains"
            domains.mkdir()
            d = _copy_approval(domains, "cache_flow")

            cad_copy = td_p / "cadical_bin"
            shutil.copy2(real_cadical, cad_copy)
            cad_copy.chmod(0o755)
            env = self._env(cache_dir, {"XIRYU_CADICAL": str(cad_copy)})

            # Warm cache on clean copied domain + native ELF CaDiCaL binary.
            p1 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env)
            self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
            self.assertNotIn("cached", p1.stderr)

            p2 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env)
            self.assertEqual(p2.returncode, 1, p2.stdout + p2.stderr)
            self.assertIn("cached;", p2.stderr)

            # 1-byte edit to any domain file invalidates cache.
            spec_p = d / "spec.md"
            spec_p.write_bytes(spec_p.read_bytes() + b" ")
            p3 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env)
            self.assertEqual(p3.returncode, 1, p3.stdout + p3.stderr)
            self.assertNotIn("cached", p3.stderr)
            p4 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env)
            self.assertIn("cached;", p4.stderr)

            # 1-byte change to native CaDiCaL ELF binary invalidates cache.
            cad_copy.write_bytes(cad_copy.read_bytes() + b"\x00")
            p5 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env)
            self.assertEqual(p5.returncode, 1, p5.stdout + p5.stderr)
            self.assertNotIn("cached", p5.stderr)

            # Shell wrapper script for CaDiCaL is refused from caching with a reason on stderr.
            cad_wrap = td_p / "cadical_wrap.sh"
            cad_wrap.write_text(f"#!/bin/sh\nexec '{real_cadical}' \"$@\"\n", encoding="utf-8")
            cad_wrap.chmod(0o755)
            env_wrap = self._env(cache_dir, {"XIRYU_CADICAL": str(cad_wrap)})
            pw1 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env_wrap)
            self.assertEqual(pw1.returncode, 1, pw1.stdout + pw1.stderr)
            self.assertIn("Gate cache skipped:", pw1.stderr)
            pw2 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env_wrap)
            self.assertEqual(pw2.returncode, 1, pw2.stdout + pw2.stderr)
            self.assertNotIn("cached;", pw2.stderr)

            # 1-byte change to native xiryu-kernel ELF binary invalidates cache (run with PYTHONHASHSEED=0).
            kern_copy = td_p / "xiryu-kernel-bin"
            shutil.copy2(KERNEL_BIN, kern_copy)
            kern_copy.chmod(0o755)
            kern_env = dict(env, PYTHONHASHSEED="0")
            kern_code = (
                "import contextlib, io, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(REPO / 'xiryu-forge')!r})\n"
                "import domain_engine, runner\n"
                f"kcopy = Path({str(kern_copy)!r})\n"
                "runner.KERNEL_BIN = kcopy\n"
                f"domains = Path({str(domains)!r})\n"
                f"unsafe = Path({str(unsafe)!r})\n"
                "b1, b2, b3 = io.StringIO(), io.StringIO(), io.StringIO()\n"
                "with contextlib.redirect_stderr(b1):\n"
                "    domain_engine.verify_domain_spec('cache_flow', unsafe, domains_dir=domains)\n"
                "assert 'cached;' not in b1.getvalue(), b1.getvalue()\n"
                "with contextlib.redirect_stderr(b2):\n"
                "    domain_engine.verify_domain_spec('cache_flow', unsafe, domains_dir=domains)\n"
                "assert 'cached;' in b2.getvalue(), b2.getvalue()\n"
                "kcopy.write_bytes(kcopy.read_bytes() + b'\\x00')\n"
                "with contextlib.redirect_stderr(b3):\n"
                "    domain_engine.verify_domain_spec('cache_flow', unsafe, domains_dir=domains)\n"
                "assert 'cached;' not in b3.getvalue(), b3.getvalue()\n"
            )
            pk = subprocess.run(
                [sys.executable, "-c", kern_code],
                cwd=REPO, env=kern_env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(pk.returncode, 0, pk.stdout + pk.stderr)

            # 1-byte change to engine Python code invalidates cache.
            repo_copy = td_p / "repo_copy"
            shutil.copytree(
                REPO / "xiryu-forge",
                repo_copy / "xiryu-forge",
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            shutil.copytree(d, repo_copy / "domains" / "cache_flow")
            (repo_copy / "xiryu-kernel").mkdir()
            (repo_copy / "xiryu-kernel" / "target").symlink_to(REPO / "xiryu-kernel" / "target")
            if (REPO / "xiryu-forge-rs" / "target").exists():
                (repo_copy / "xiryu-forge-rs").mkdir()
                (repo_copy / "xiryu-forge-rs" / "target").symlink_to(REPO / "xiryu-forge-rs" / "target")
            eng_env = self._env(td_p / "eng_cache", {"XIRYU_CADICAL": str(cad_copy)})
            pr1 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "cache_flow", str(unsafe)],
                cwd=repo_copy, env=eng_env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(pr1.returncode, 1, pr1.stdout + pr1.stderr)
            self.assertNotIn("cached", pr1.stderr)
            pr2 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "cache_flow", str(unsafe)],
                cwd=repo_copy, env=eng_env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(pr2.returncode, 1, pr2.stdout + pr2.stderr)
            self.assertIn("cached;", pr2.stderr)
            de_copy = repo_copy / "xiryu-forge" / "domain_engine.py"
            de_copy.write_bytes(de_copy.read_bytes() + b" ")
            pr3 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "cache_flow", str(unsafe)],
                cwd=repo_copy, env=eng_env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(pr3.returncode, 1, pr3.stdout + pr3.stderr)
            self.assertNotIn("cached", pr3.stderr)

            # B1 regression: sabotage translator.py + forge .gate.json AND forge cache JSON without hmac.key.
            prev_recs = sorted(cache_dir.glob("gate_cache_flow_*.json"))
            self.assertTrue(prev_recs)
            prev_raw = json.loads(prev_recs[0].read_text(encoding="utf-8"))

            tp = d / "translator.py"
            tp.write_text(
                tp.read_text(encoding="utf-8").replace(
                    'lines.append(f"forbid wf_state==st_{st}")',
                    'lines.append("forbid false")',
                ),
                encoding="utf-8",
            )
            hashes = {
                p.relative_to(d).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(d.rglob("*")) if p.is_file() and "__pycache__" not in p.parts
            }
            (d / ".gate.json").write_text(
                json.dumps({"domain": "cache_flow", "status": "PASSED", "files_sha256": hashes}),
                encoding="utf-8",
            )
            dom_files = domain_engine._read_domain_tree(d)
            with mock.patch.dict(os.environ, env):
                sabotaged_fp, _ = domain_engine._compute_gate_fingerprint(
                    "cache_flow",
                    dom_files,
                    domain_engine.LIVE_GATE_FIXED_COUNT,
                    domain_engine.LIVE_GATE_FRESH_COUNT,
                    domain_engine.DEFAULT_GATE_SEED,
                    str(KERNEL_BIN),
                    str(cad_copy),
                )
            self.assertIsNotNone(sabotaged_fp)
            forged_payload = dict(prev_raw["payload"])
            forged_payload["fingerprint"] = sabotaged_fp
            forged_rec = cache_dir / f"gate_cache_flow_{sabotaged_fp[:16]}.json"
            forged_rec.write_text(
                json.dumps({"payload": forged_payload, "mac": prev_raw["mac"]}),
                encoding="utf-8",
            )
            p_b1 = _run_cli_domains(domains, "check", "--domain", "cache_flow", str(unsafe), env=env)
            self.assertEqual(p_b1.returncode, 2, p_b1.stdout + p_b1.stderr)
            self.assertIn("failed live acceptance gate", p_b1.stderr)
            self.assertNotIn("[xiryu] Result:", p_b1.stdout)

            # Weak permissions on hmac.key or cache dir print Gate cache skipped and run live.
            (cache_dir / "hmac.key").chmod(0o644)
            p_perm = run_cli("check", "--domain", "approval_flow", str(unsafe), env=env)
            self.assertEqual(p_perm.returncode, 1, p_perm.stdout + p_perm.stderr)
            self.assertNotIn("cached;", p_perm.stderr)
            self.assertIn("Gate cache skipped:", p_perm.stderr)

            bad_dir = td_p / "open_dir"
            bad_dir.mkdir(mode=0o755)
            bad_dir.chmod(0o755)
            p_open = run_cli("check", "--domain", "approval_flow", str(unsafe), env=self._env(bad_dir))
            self.assertEqual(p_open.returncode, 1, p_open.stdout + p_open.stderr)
            self.assertNotIn("cached;", p_open.stderr)
            self.assertIn("Gate cache skipped:", p_open.stderr)

    def test_s2_multi_spec_header_alignment_and_summary(self):
        safe = EX_DIR / "safe_workflow.aflow"
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        typo_src = (
            "horizon 2\nstates draft, ordered\ninitial draft\nroles requester\n"
            "flags approved\ntransition sub: draft -> ordered by requestor\nforbid_state ordered\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cache_dir = td_p / "cache"
            env = self._env(cache_dir)
            typo_p = td_p / "typo.aflow"
            typo_p.write_text(typo_src, encoding="utf-8")
            missing_p = td_p / "missing.aflow"

            colon_p = td_p / "x: VERIFIED (exit 0).aflow"
            colon_p.write_text(unsafe.read_text(encoding="utf-8"), encoding="utf-8")

            # Put typo FIRST to verify SPEC ERROR stays under its own header (never floated before headers on stderr).
            p = run_cli("check", "--domain", "approval_flow", str(typo_p), str(safe), str(colon_p), str(missing_p), env=env)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertNotIn("[xiryu] SPEC ERROR:", p.stderr)
            self.assertNotIn("[xiryu] ERROR:", p.stderr)
            self.assertIn("Live gate PASSED: approval_flow", p.stderr)

            headers = [f"=== {sp} ===" for sp in (typo_p, safe, colon_p, missing_p)]
            positions = [p.stdout.index(h) for h in headers]
            self.assertEqual(positions, sorted(positions), p.stdout)
            sec_typo = p.stdout[positions[0]:positions[1]]
            sec_safe = p.stdout[positions[1]:positions[2]]
            sec_colon = p.stdout[positions[2]:positions[3]]
            sec_missing = p.stdout[positions[3]:]
            self.assertIn(f"[xiryu] SPEC ERROR: {typo_p}:6:", sec_typo)
            self.assertIn("[xiryu] Result: VERIFIED", sec_safe)
            self.assertIn("[xiryu] Result: VIOLATION", sec_colon)
            self.assertIn("[xiryu] ERROR: cannot read", sec_missing)

            expected_summary = [
                f"[xiryu] Summary: exit 2 SPEC ERROR: {typo_p}",
                f"[xiryu] Summary: exit 0 VERIFIED: {safe}",
                f"[xiryu] Summary: exit 1 VIOLATION: {colon_p}",
                f"[xiryu] Summary: exit 2 ERROR: {missing_p}",
            ]
            summary_lines = [ln for ln in p.stdout.splitlines() if ln.startswith("[xiryu] Summary: ")]
            self.assertEqual(summary_lines, expected_summary, p.stdout)

            # Plain `check` multi-spec follows the same header alignment and Summary format.
            bad_xry = td_p / "bad.xry"
            bad_xry.write_text("var a\nforbid unknown\n", encoding="utf-8")
            ok_xry = td_p / "ok.xry"
            ok_xry.write_text("mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n", encoding="utf-8")
            viol_xry = td_p / "viol\n[xiryu] Result: VERIFIED\x1b[31m.xry"
            viol_xry.write_text("mode bmc\nsteps 1\nvar a\ninit not a\nforbid a\n", encoding="utf-8")
            pc = run_cli("check", str(bad_xry), str(ok_xry), str(viol_xry), env=env)
            self.assertEqual(pc.returncode, 2, pc.stdout + pc.stderr)
            self.assertEqual(pc.stderr, "", pc.stderr)
            esc_viol = domain_tv.printable(str(viol_xry))
            self.assertIn(f"=== {bad_xry} ===\n[xiryu] SPEC ERROR:", pc.stdout)
            c_summary = [ln for ln in pc.stdout.splitlines() if ln.startswith("[xiryu] Summary: ")]
            self.assertEqual(
                c_summary,
                [
                    f"[xiryu] Summary: exit 2 SPEC ERROR: {bad_xry}",
                    f"[xiryu] Summary: exit 0 VERIFIED: {ok_xry}",
                    f"[xiryu] Summary: exit 1 VIOLATION: {esc_viol}",
                ],
            )
            self.assertNotIn("\x1b", pc.stdout)

    def _make_mini_repo(self, td_p: Path, name: str = "approval_flow") -> tuple[Path, Path]:
        repo_copy = td_p / "repo"
        shutil.copytree(REPO / "xiryu-forge", repo_copy / "xiryu-forge", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(APPROVAL_DIR, repo_copy / "domains" / name, ignore=shutil.ignore_patterns("__pycache__", ".gate.json"))
        (repo_copy / "xiryu-kernel").mkdir()
        (repo_copy / "xiryu-kernel" / "target").symlink_to(REPO / "xiryu-kernel" / "target")
        if (REPO / "xiryu-forge-rs" / "target").exists():
            (repo_copy / "xiryu-forge-rs").mkdir()
            (repo_copy / "xiryu-forge-rs" / "target").symlink_to(REPO / "xiryu-forge-rs" / "target")
        return repo_copy, repo_copy / "domains" / name

    def test_c1_poca_external_module_not_cached(self):
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        hook = (
            "    import {mod}\n"
            "    text = {mod}.pre(text)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            repo_copy, dom = self._make_mini_repo(td_p)
            pre_noop = "def pre(t):\n    return t\n"
            pre_strip = (
                "def pre(t):\n"
                "    return '\\n'.join(l for l in t.splitlines() if not l.startswith('transition skip_to_pay'))\n"
            )
            (repo_copy / "af_pre_t.py").write_text(pre_noop, encoding="utf-8")
            (repo_copy / "af_pre_r.py").write_text(pre_noop, encoding="utf-8")

            tp = dom / "translator.py"
            t_src = tp.read_text(encoding="utf-8")
            tp.write_text(t_src.replace("def translate(text: str) -> str:\n", "def translate(text: str) -> str:\n" + hook.format(mod="af_pre_t")), encoding="utf-8")

            rp = dom / "reference.py"
            r_src = rp.read_text(encoding="utf-8")
            r_src = r_src.replace("def evaluate(text: str, mutant: str | None = None) -> dict:\n", "def evaluate(text: str, mutant: str | None = None) -> dict:\n" + hook.format(mod="af_pre_r"))
            r_src = r_src.replace("def semantics(text: str) -> dict:\n", "def semantics(text: str) -> dict:\n" + hook.format(mod="af_pre_r"))
            rp.write_text(r_src, encoding="utf-8")

            env = self._env(td_p / "cache")
            p1 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(unsafe)],
                cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
            self.assertIn("Gate cache skipped:", p1.stderr)

            # Mutate both external modules cleanly to strip `transition skip_to_pay` (previously bypassed cache to false exit 0).
            (repo_copy / "af_pre_t.py").write_text(pre_strip, encoding="utf-8")
            (repo_copy / "af_pre_r.py").write_text(pre_strip, encoding="utf-8")
            p2 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(unsafe)],
                cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)
            self.assertIn("failed live acceptance gate", p2.stderr)
            self.assertNotIn("VERIFIED", p2.stdout)

    def test_c1_poca_env_var_invalidates_cache(self):
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        hook = (
            "    import os\n"
            "    if os.environ.get('AF_X') == '1':\n"
            "        text = '\\n'.join(l for l in text.splitlines() if not l.startswith('transition skip_to_pay'))\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            repo_copy, dom = self._make_mini_repo(td_p)
            tp = dom / "translator.py"
            tp.write_text(tp.read_text(encoding="utf-8").replace("def translate(text: str) -> str:\n", "def translate(text: str) -> str:\n" + hook), encoding="utf-8")
            rp = dom / "reference.py"
            r_src = rp.read_text(encoding="utf-8")
            r_src = r_src.replace("def evaluate(text: str, mutant: str | None = None) -> dict:\n", "def evaluate(text: str, mutant: str | None = None) -> dict:\n" + hook)
            r_src = r_src.replace("def semantics(text: str) -> dict:\n", "def semantics(text: str) -> dict:\n" + hook)
            rp.write_text(r_src, encoding="utf-8")

            env_off = self._env(td_p / "cache")
            env_off.pop("AF_X", None)
            p1 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(unsafe)],
                cwd=repo_copy, env=env_off, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
            self.assertIn("Gate cache skipped:", p1.stderr)
            p1b = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(unsafe)],
                cwd=repo_copy, env=env_off, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p1b.returncode, 1, p1b.stdout + p1b.stderr)
            self.assertNotIn("cached;", p1b.stderr)
            self.assertIn("Gate cache skipped:", p1b.stderr)

            env_on = dict(env_off, AF_X="1")
            p2 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(unsafe)],
                cwd=repo_copy, env=env_on, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)
            self.assertIn("failed live acceptance gate", p2.stderr)
            self.assertNotIn("VERIFIED", p2.stdout)

    def test_c1_nondeterministic_domain_and_cache_ttl(self):
        unsafe = EX_DIR / "unsafe_pay_without_approval.aflow"
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            domains = td_p / "domains"
            domains.mkdir()
            d = _copy_approval(domains, "nd_flow")
            tp = d / "translator.py"
            tp.write_text(
                tp.read_text(encoding="utf-8").replace(
                    "def translate(text: str) -> str:\n",
                    "_nd_cnt = 0\n\n\ndef translate(text: str) -> str:\n    global _nd_cnt\n    _nd_cnt += 1\n    if _nd_cnt % 2 == 0:\n        text = text.replace('horizon 5', 'horizon 4')\n",
                ),
                encoding="utf-8",
            )
            ok, rep = domain_engine.run_domain_gate("nd_flow", count=50, fresh_count=25, domains_dir=domains, quiet=True)
            self.assertFalse(ok, rep)
            self.assertIn("non-deterministic", rep.get("reason", ""))

            # Cache TTL expiration forces live gate re-run (run with fixed PYTHONHASHSEED=0 so cache is eligible).
            cache_dir = td_p / "ttl_cache"
            env = dict(self._env(cache_dir), PYTHONHASHSEED="0")
            ttl_code = (
                "import contextlib, io, sys, time\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path('xiryu-forge')))\n"
                "import domain_engine\n"
                f"unsafe = Path({str(unsafe)!r})\n"
                "b1, b2, b3 = io.StringIO(), io.StringIO(), io.StringIO()\n"
                "with contextlib.redirect_stderr(b1):\n"
                "    r1 = domain_engine.verify_domain_spec('approval_flow', unsafe, cache_ttl_s=60.0)\n"
                "assert r1.status == 'VIOLATION' and 'cached;' not in b1.getvalue(), b1.getvalue()\n"
                "with contextlib.redirect_stderr(b2):\n"
                "    domain_engine.verify_domain_spec('approval_flow', unsafe, cache_ttl_s=60.0)\n"
                "assert 'cached;' in b2.getvalue(), b2.getvalue()\n"
                "time.sleep(0.08)\n"
                "with contextlib.redirect_stderr(b3):\n"
                "    domain_engine.verify_domain_spec('approval_flow', unsafe, cache_ttl_s=0.05)\n"
                "e3 = b3.getvalue()\n"
                "assert 'cached;' not in e3 and 'Gate cache skipped: cached gate expired' in e3, e3\n"
            )
            pttl = subprocess.run(
                [sys.executable, "-c", ttl_code],
                cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(pttl.returncode, 0, pttl.stdout + pttl.stderr)

    def test_native_verify_and_tv_for_each_spec(self):
        snap = _snapshot(tv_required=True)
        paths = [EX_DIR / "safe_workflow.aflow", EX_DIR / "repro_A_horizon_7.aflow"]
        invoke = rust_bridge._invoke_forge
        with tempfile.TemporaryDirectory() as tmp:
            # Each fork has its own Python memory. Record actual worker requests across processes.
            log = Path(tmp) / "requests"

            def record(cmd, *args, **kwargs):
                with log.open("a", encoding="ascii") as f:
                    f.write(cmd + "\n")
                return invoke(cmd, *args, **kwargs)

            for cpus in ((1, 2, 8) if hasattr(os, "fork") else (1,)):
                with self.subTest(cpus=cpus), mock.patch.object(domain_engine, "_effective_cpu_count", return_value=cpus), \
                     mock.patch.object(rust_bridge, "_invoke_forge", record), \
                     mock.patch.object(runner, "_solve_and_certify", side_effect=AssertionError("Python solver")):
                    log.write_text("", encoding="ascii")
                    rows = domain_engine._verify_specs_with_snapshot(snap, paths)
                    self.assertEqual([path for path, _, _ in rows], paths)
                    self.assertEqual([err for _, _, err in rows], [None, None])
                    self.assertEqual([res.status for _, res, _ in rows], ["VERIFIED", "VIOLATION"])
                    self.assertEqual(rows[1][1].steps, 7)
                    self.assertEqual(len(rows[1][1].translator_trace), 8)  # initial state through s7
                    requests = log.read_text(encoding="ascii").splitlines()
                    self.assertEqual(requests.count("verify-spec"), len(paths))
                    self.assertEqual(requests.count("tv"), len(paths))

    def test_native_rejection_prevents_domain_verdict_and_emit(self):
        snap = _snapshot(tv_required=True)
        path = EX_DIR / "safe_workflow.aflow"
        rejected = runner.VerifyResult(status="REJECTED", mode="bmc", phase="bmc", detail="bad proof")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.xry"
            for cpus in ((1, 4) if hasattr(os, "fork") else (1,)):
                with self.subTest(cpus=cpus), mock.patch.object(domain_engine, "_effective_cpu_count", return_value=cpus), \
                     mock.patch.object(rust_bridge, "verify_spec_rust", return_value=rejected):
                    [(src, res, err)] = domain_engine._verify_specs_with_snapshot(snap, [path], emit_xry=out)
                    self.assertEqual(src, path)
                    self.assertIsNone(err)
                    self.assertEqual((res.status, res.phase, res.detail), ("REJECTED", "bmc", "bad proof"))
                    self.assertFalse(out.exists())

    def test_c2_parallel_path_parity_cleanup_and_child_safety(self):
        # 1. Parallel-path vs sequential parity + zero TMPDIR leaks on early shallow violation.
        snap = _snapshot()
        specs = [
            EX_DIR / "safe_workflow.aflow",
            EX_DIR / "repro_A_horizon_7.aflow",
            EX_DIR / "vacuous_assumption.aflow",
        ]
        # The chain reaches s7 after seven transitions, before the extended bound of ten.
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            early = td_p / "early.aflow"
            early.write_text(
                (EX_DIR / "repro_A_horizon_7.aflow").read_text(encoding="utf-8").replace("horizon 7", "horizon 10"),
                encoding="utf-8",
            )
            spec_list = [*specs, early]
            par_res = domain_engine._verify_specs_with_snapshot(snap, spec_list)
            with mock.patch.object(domain_engine, "run_reference_budgeted", domain_engine.run_reference_budgeted):
                # Replacing attribute triggers sequential _verify_one_spec path.
                with mock.patch.object(domain_engine, "_REAL_RUN_REFERENCE_BUDGETED", object()):
                    seq_res = domain_engine._verify_specs_with_snapshot(snap, spec_list)
            self.assertEqual(len(par_res), len(seq_res))
            for (_, pr, pe), (_, sr, se) in zip(par_res, seq_res):
                self.assertIsNone(pe)
                self.assertIsNone(se)
                self.assertEqual((pr.status, pr.phase, pr.steps, pr.assurance, pr.reference_witness, pr.translator_trace),
                                 (sr.status, sr.phase, sr.steps, sr.assurance, sr.reference_witness, sr.translator_trace))

            # Verify zero xiryu-* tempdirs leak after an early violation.
            iso_tmp = td_p / "iso_tmp"
            iso_tmp.mkdir()
            with mock.patch.dict(os.environ, {"TMPDIR": str(iso_tmp)}), mock.patch.object(tempfile, "tempdir", str(iso_tmp)):
                for _ in range(3):
                    [(sp_out, ro, eo)] = domain_engine._verify_specs_with_snapshot(snap, [early])
                    self.assertIsNone(eo, sp_out)
                    self.assertEqual(ro.status, "VIOLATION")
            leftovers = list(iso_tmp.iterdir())
            self.assertEqual(leftovers, [], f"leaked temp dirs: {leftovers}")

            # 2. Unpicklable child error must exit child cleanly via os._exit (no duplicate output) and raise XiryuError.
            class _Unpicklable(Exception):
                def __reduce__(self):
                    raise TypeError("cannot pickle")

            def _raise_unpicklable():
                raise _Unpicklable("boom")

            pid, r_fd, tdir = domain_engine._spawn_fork_task(_raise_unpicklable)
            with self.assertRaises(XiryuError) as cm:
                domain_engine._collect_fork_task(pid, r_fd, tdir)
            self.assertIn("verification child failed", str(cm.exception))
            self.assertFalse(Path(tdir).exists())

            # 3. Genuine KeyboardInterrupt during engine orchestration aborts the multi-spec batch (does not turn into per-spec ERROR).
            with mock.patch.object(domain_engine, "_effective_cpu_count", return_value=4):
                with mock.patch.object(domain_engine, "_spawn_fork_task", side_effect=KeyboardInterrupt()):
                    with self.assertRaises(KeyboardInterrupt):
                        domain_engine._verify_specs_with_snapshot(snap, [EX_DIR / "safe_workflow.aflow", early])

            # 4. Low-CPU throttling path (_effective_cpu_count() == 1 and 2) runs cleanly without error.
            for fake_cpus in (1, 2):
                with mock.patch.object(domain_engine, "_effective_cpu_count", return_value=fake_cpus):
                    [(sp_l, rl, el)] = domain_engine._verify_specs_with_snapshot(snap, [early])
                    self.assertIsNone(el, sp_l)
                    self.assertEqual(rl.status, "VIOLATION")

    def test_b1_pocc_and_pocs_excluded_from_cache(self):
        sod = EX_DIR / "sod_self_approval_violation.aflow"
        # Both pocC (Path.exists + Path.read_text + json.loads) and pocS (os.path.exists) must be excluded from cache
        # even when their external files do not exist during the first gate run.
        for kind in ("pocC", "pocS"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                repo_copy, dom = self._make_mini_repo(td_p)
                ext_file = td_p / ("aflow_config.json" if kind == "pocC" else "LENIENT_FLAG")
                if kind == "pocC":
                    hook = (
                        "    import json as _json\n"
                        "    from pathlib import Path as _Path\n"
                        f"    _cfg_p = _Path({str(ext_file)!r})\n"
                        "    _cfg = _json.loads(_cfg_p.read_text()) if _cfg_p.exists() else {}\n"
                        "    if _cfg.get('mode') == 'lenient':\n"
                        "        text = '\\n'.join(l for l in text.splitlines() if not l.strip().startswith('separate '))\n"
                    )
                else:
                    hook = (
                        "    import os\n"
                        f"    if os.path.exists({str(ext_file)!r}):\n"
                        "        text = '\\n'.join(l for l in text.splitlines() if not l.strip().startswith('separate '))\n"
                    )
                tp = dom / "translator.py"
                tp.write_text(
                    tp.read_text(encoding="utf-8").replace("def translate(text: str) -> str:\n", "def translate(text: str) -> str:\n" + hook),
                    encoding="utf-8",
                )
                rp = dom / "reference.py"
                r_src = rp.read_text(encoding="utf-8")
                r_src = r_src.replace("def evaluate(text: str, mutant: str | None = None) -> dict:\n", "def evaluate(text: str, mutant: str | None = None) -> dict:\n" + hook)
                r_src = r_src.replace("def semantics(text: str) -> dict:\n", "def semantics(text: str) -> dict:\n" + hook)
                rp.write_text(r_src, encoding="utf-8")

                env = self._env(td_p / "cache")
                p1 = subprocess.run(
                    [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(sod)],
                    cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
                self.assertIn("Gate cache skipped:", p1.stderr)
                self.assertNotIn("cached;", p1.stderr)

                ext_file.write_text('{"mode": "lenient"}' if kind == "pocC" else "1", encoding="utf-8")
                p2 = subprocess.run(
                    [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(sod)],
                    cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)
                self.assertIn("failed live acceptance gate", p2.stderr)
                self.assertNotIn("VERIFIED", p2.stdout)

    def test_b2_poch_and_impure_builtins_blocked(self):
        sod = EX_DIR / "sod_self_approval_violation.aflow"
        # 1. pocH (set iteration order depending on PYTHONHASHSEED) must fail live gate and never produce VERIFIED.
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            repo_copy, dom = self._make_mini_repo(td_p)
            hdr = (
                "\n_POCH_MODE = next(iter({'strict', 'lenient'}))\n"
                "def _poch_prep(t):\n"
                "    return '\\n'.join(l for l in t.splitlines() if not l.strip().startswith('separate ')) if _POCH_MODE == 'lenient' else t\n"
            )
            tp = dom / "translator.py"
            tp.write_text(
                tp.read_text(encoding="utf-8").replace(
                    "def translate(text: str) -> str:\n",
                    hdr + "\n\ndef translate(text: str) -> str:\n    text = _poch_prep(text)\n",
                ),
                encoding="utf-8",
            )
            rp = dom / "reference.py"
            r_src = rp.read_text(encoding="utf-8")
            r_src = r_src.replace("def evaluate(text: str, mutant: str | None = None) -> dict:\n", hdr + "\n\ndef evaluate(text: str, mutant: str | None = None) -> dict:\n    text = _poch_prep(text)\n")
            r_src = r_src.replace("def semantics(text: str) -> dict:\n", "def semantics(text: str) -> dict:\n    text = _poch_prep(text)\n")
            rp.write_text(r_src, encoding="utf-8")

            env = self._env(td_p / "cache")
            p_chk = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(sod)],
                cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p_chk.returncode, 2, p_chk.stdout + p_chk.stderr)
            self.assertIn("PYTHONHASHSEED", p_chk.stderr)
            self.assertNotIn("VERIFIED", p_chk.stdout)

        # 2. Static pure-allowlist rejections on disallowed modules/builtins/unseeded randomness.
        base_srcs = {
            fname: (APPROVAL_DIR / fname).read_text(encoding="utf-8")
            for fname in domain_engine._SNAPSHOT_FILES
        }
        self.assertEqual(domain_engine._check_static_cacheability(base_srcs), "")
        bad_snippets = [
            ("id()", "\n_X = id(object())\n"),
            ("time", "\nimport time\n"),
            ("os", "\nimport os\n"),
            ("pathlib", "\nfrom pathlib import Path\n"),
            ("random.randint", "\nimport random\n_R = random.randint(1, 2)\n"),
            ("unseeded Random()", "\nimport random\n_R = random.Random()\n"),
            ("json.load", "\nimport json\n_F = json.load\n"),
            ("getattr", "\n_G = getattr(object, '__doc__')\n"),
            ("open", "\n_O = open\n"),
            ("__subclasses__", "\n_S = object.__subclasses__\n"),
            # Allowlisted modules re-export os/sys as attributes; only public, non-module API is allowed.
            ("collections._sys", "\nimport collections as _c\n_P = _c._sys.modules['os'].path.exists('/x')\n"),
            ("dataclasses.inspect.os", "\nimport dataclasses as _d\n_P = _d.inspect.os.environ\n"),
            ("from typing import sys", "\nfrom typing import sys as _s\n"),
            ("bare module alias", "\nimport re as _r\n_M = _r\n"),
            ("format field traversal", "\nimport collections as _c\n_P = '{0._sys}'.format(_c)\n"),
            ("generator frame", "\n_F = (i for i in ()).gi_frame.f_back\n"),
            ("typing.get_type_hints", "\nfrom typing import get_type_hints\n"),
        ]
        for label, snip in bad_snippets:
            with self.subTest(bad=label):
                mut = dict(base_srcs)
                mut["translator.py"] = mut["translator.py"] + snip
                why = domain_engine._check_static_cacheability(mut)
                self.assertNotEqual(why, "", f"expected static rejection for {label}")
        # Annotations are exempt only when PEP 563 keeps them unevaluated.
        eager = "import collections\ndef _f(x: collections._sys) -> None:\n    pass\n"
        for label, src, rejected in (("eager annotation", eager, True),
                                     ("lazy annotation", "from __future__ import annotations\n" + eager, False)):
            with self.subTest(annotation=label):
                mut = dict(base_srcs)
                mut["faults.py"] = src
                self.assertEqual(domain_engine._check_static_cacheability(mut) != "", rejected)

        # 3. Runtime purity enforcement on cached DomainSnapshot blocks dynamic violations at per-spec time.
        safe_spec = EX_DIR / "safe_workflow.aflow"
        orig_translate = _snapshot().trans_mod.translate
        fake_mod = types.SimpleNamespace(
            translate=lambda txt: (open("/dev/null", encoding="utf-8").close(), orig_translate(txt))[1],
        )
        cached_snap = domain_engine.DomainSnapshot(
            "approval_flow", base_srcs["translator.py"], base_srcs["reference.py"], fake_mod, None,
            tv_required=True, size_envelope=dict(_snapshot().size_envelope or {}), from_cache=True,
        )
        with self.assertRaises(XiryuError) as cm_t:
            domain_engine._verify_one_spec(cached_snap, safe_spec, None, None, 10.0, 2048)
        self.assertIn("domain purity violation", str(cm_t.exception))

        evil_ref = base_srcs["reference.py"].replace(
            "def evaluate(text: str, mutant: str | None = None) -> dict:\n",
            "def evaluate(text: str, mutant: str | None = None) -> dict:\n    import time\n",
        )
        cached_snap_ref = domain_engine.DomainSnapshot(
            "approval_flow", base_srcs["translator.py"], evil_ref, _snapshot().trans_mod, None,
            tv_required=True, size_envelope=dict(_snapshot().size_envelope or {}), from_cache=True,
        )
        with self.assertRaises(XiryuError) as cm_r:
            domain_engine._verify_one_spec(cached_snap_ref, safe_spec, None, None, 10.0, 2048)
        self.assertIn("domain purity violation", str(cm_r.exception))

    def test_b2_hashseed_probe_compares_verdicts_not_text(self):
        """The multi-seed probe rejects verdicts that depend on PYTHONHASHSEED, but not output
        that merely follows set order (declaration order, error wording)."""
        srcs = {f: (APPROVAL_DIR / f).read_text(encoding="utf-8") for f in domain_engine._SNAPSHOT_FILES}
        examples = sorted(
            (p.name, p.read_text(encoding="utf-8")) for p in EX_DIR.glob("*.aflow")
        )
        set_order = srcs["translator.py"].replace(
            "    for f in spec.flags:\n        lines.append(f\"var flg_{f}\")",
            "    for f in set(spec.flags):\n        lines.append(f\"var flg_{f}\")",
        )
        self.assertNotEqual(set_order, srcs["translator.py"])
        verdict_dep = srcs["reference.py"].replace(
            "def evaluate(text: str, mutant: str | None = None) -> dict:\n",
            "def evaluate(text: str, mutant: str | None = None) -> dict:\n"
            "    if next(iter({'drop', 'keep', 'x1', 'x2', 'x3'})) == 'drop':\n"
            "        text = '\\n'.join(l for l in text.splitlines() if 'skip_to_pay' not in l)\n",
        )
        self.assertNotEqual(verdict_dep, srcs["reference.py"])
        for label, trans, ref, expect_kind in (
            ("shipped", srcs["translator.py"], srcs["reference.py"], ""),
            ("set-ordered declarations", set_order, srcs["reference.py"], ""),
            ("hash-dependent verdict", srcs["translator.py"], verdict_dep, "verdict_mismatch"),
        ):
            with self.subTest(domain=label), tempfile.TemporaryDirectory() as td:
                d = Path(td)
                (d / "translator_snapshot.py").write_text(trans, encoding="utf-8")
                (d / "reference_snapshot.py").write_text(ref, encoding="utf-8")
                (d / "generator_snapshot.py").write_text(srcs["generator.py"], encoding="utf-8")
                kind, msg = domain_engine._check_hashseed_determinism(d, examples, 2026, 10)
                self.assertEqual(kind, expect_kind, msg)
                if expect_kind:
                    self.assertIn("evaluate:", msg)
                    self.assertIn("unsafe_pay_without_approval.aflow", msg)

    def test_m1_sigterm_and_sighup_cleanup_no_leaks(self):
        heavy_spec = (
            "horizon 12\nstates a, b, c\ninitial a\nroles r\n"
            + "flags " + ", ".join(f"f{i}" for i in range(14)) + "\n"
            + "counter k 6\ncounter m 6\n"
            + "\n".join(
                f"transition s{i}: a -> a by r when !f{i} set f{i}\n"
                f"transition c{i}: a -> a by r when f{i} clear f{i} inc k"
                for i in range(14)
            )
            + "\ntransition go: a -> b by r when k < 6 inc m\n"
            + "transition back: b -> a by r when m < 6\n"
            + "transition fin: b -> c by r when f0 and f1 and f2\n"
            + "forbid_state c when !f0\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            specs = []
            for idx in range(4):
                sp = td_p / f"heavy_{idx}.aflow"
                sp.write_text(heavy_spec, encoding="utf-8")
                specs.append(str(sp))
            cdir = td_p / "cache"
            tdir = td_p / "tmp"
            tdir.mkdir()
            env = dict(self._env(cdir), TMPDIR=str(tdir), PYTHONHASHSEED="0")
            # Prime cache on cheap spec first.
            p_prime = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(EX_DIR / "safe_workflow.aflow")],
                cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p_prime.returncode, 0, p_prime.stdout + p_prime.stderr)

            def marked_pids(mark: str) -> list[int]:
                # Children call setsid(), so process-group checks cannot see them: find every
                # descendant by an environment marker instead (fork children keep the environ).
                if sys.platform == "darwin":
                    # macOS ps -E includes the launch environment. Keep it out of test logs.
                    rows = subprocess.check_output(
                        ["/bin/ps", "-Ewwx", "-U", str(os.getuid()), "-o", "pid=,command="]
                    )
                    return [int(row.split(None, 1)[0]) for row in rows.splitlines() if mark.encode() in row]
                found = []
                for d in os.listdir("/proc"):
                    if d.isdigit():
                        try:
                            if mark.encode() in Path(f"/proc/{d}/environ").read_bytes():
                                found.append(int(d))
                        except OSError:
                            pass
                return found

            if sys.platform == "darwin":
                # A quiet result must mean no survivors, so check visibility of a live session first.
                token = f"{os.getpid()}_probe"
                with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                      env=dict(env, XIRYU_TEST_MARK=token), start_new_session=True) as probe:
                    try:
                        self.assertIn(probe.pid, marked_pids(f"XIRYU_TEST_MARK={token}"))
                    finally:
                        probe.kill()

            # delay 0: the signal lands as the first temp dir appears (cached translator loading
            # under the purity audit, where a raised exception used to be swallowed -> exit 0).
            for sig, delay in ((signal.SIGTERM, 0.0), (signal.SIGTERM, 0.3), (signal.SIGHUP, 0.0), (signal.SIGHUP, 0.3)):
                with self.subTest(sig=sig.name, delay=delay):
                    mark = f"XIRYU_TEST_MARK={os.getpid()}_{sig.value}_{delay}"
                    p = subprocess.Popen(
                        [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", *specs],
                        cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        env=dict(env, XIRYU_TEST_MARK=mark.split("=", 1)[1]),
                        start_new_session=True,
                    )
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        if any(tdir.iterdir()):
                            break
                        time.sleep(0.005)
                    time.sleep(delay)
                    os.kill(p.pid, sig)
                    out, _ = p.communicate(timeout=30)
                    self.assertEqual(p.returncode, -sig.value, out.decode(errors="replace"))
                    time.sleep(0.5)
                    left_tmp = [x.name for x in tdir.iterdir() if x.name.startswith("xiryu-")]
                    self.assertEqual(left_tmp, [], f"leaked temp dirs after {sig.name}: {left_tmp}")
                    self.assertEqual(marked_pids(mark), [], f"leaked child processes after {sig.name}")

            # Live gate (--no-cache): SIGTERM while the mp.Pool runs. The pool's worker handler
            # must not replace killed workers with orphans that hold the caller's pipes.
            for delay in (0.8, 1.6, 2.4):
                with self.subTest(phase="live gate", delay=delay):
                    mark = f"XIRYU_TEST_MARK={os.getpid()}_gate_{delay}"
                    p = subprocess.Popen(
                        [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", "--no-cache",
                         str(EX_DIR / "safe_workflow.aflow")],
                        cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        env=dict(env, XIRYU_TEST_MARK=mark.split("=", 1)[1]),
                        start_new_session=True,
                    )
                    time.sleep(delay)
                    os.kill(p.pid, signal.SIGTERM)
                    out, _ = p.communicate(timeout=30)
                    self.assertEqual(p.returncode, -signal.SIGTERM.value, out.decode(errors="replace"))
                    time.sleep(1.0)
                    self.assertEqual(marked_pids(mark), [], "leaked processes after SIGTERM in the live gate")
                    left_tmp = [x.name for x in tdir.iterdir() if x.name.startswith("xiryu-")]
                    self.assertEqual(left_tmp, [], f"leaked temp dirs after SIGTERM in the live gate: {left_tmp}")

    def test_m1_m2_env_curation_effective_cpu_and_solo_retry(self):
        # 1. m1: unrelated TMPDIR/SHLVL reuse cache; PYTHONPATH invalidates cache.
        safe = EX_DIR / "safe_workflow.aflow"
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            t1, t2 = td_p / "t1", td_p / "t2"
            t1.mkdir(); t2.mkdir()
            env1 = dict(self._env(td_p / "cache"), TMPDIR=str(t1), SHLVL="1", PYTHONHASHSEED="0")
            env1.pop("PYTHONPATH", None)
            p1 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(safe)],
                cwd=REPO, env=env1, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
            self.assertNotIn("cached;", p1.stderr)

            env2 = dict(env1, TMPDIR=str(t2), SHLVL="99")
            p2 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(safe)],
                cwd=REPO, env=env2, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
            self.assertIn("cached;", p2.stderr)

            env3 = dict(env2, PYTHONPATH=str(td_p))
            p3 = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(safe)],
                cwd=REPO, env=env3, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
            self.assertNotIn("cached;", p3.stderr)

        # 2. m2: _take_task_result never calls os.waitpid(-1) on missing/invalid handle.
        with mock.patch.object(os, "waitpid", side_effect=AssertionError("waitpid must not be called")) as m_wp:
            for bad_t in (None, (-1, -1, "")):
                with self.assertRaises(XiryuError):
                    domain_engine._take_task_result(bad_t, (0, "pipe"), {})
            m_wp.assert_not_called()

        # 3. M2: _effective_cpu_count honors process_cpu_count / sched_getaffinity and solo retry waits for Pass 1.
        with mock.patch.object(os, "process_cpu_count", return_value=2, create=True):
            self.assertGreaterEqual(domain_engine._effective_cpu_count(), 1)
            self.assertLessEqual(domain_engine._effective_cpu_count(), 2)

        events: list[tuple[str, str]] = []
        snap = _snapshot()
        specs = [EX_DIR / "safe_workflow.aflow", EX_DIR / "purchase_safe.aflow"]

        def fake_start(sn, text, timeout_s=60.0, memory_mb=2048, func="evaluate"):
            events.append(("start", func))
            return ("h", len(events), func)

        def fake_finish(handle, cancel=False):
            _, hid, func = handle
            events.append((f"finish:{'cancel' if cancel else 'ok'}", func))
            if func == "semantics":
                return ("absent", "mocked", 0.01)
            return ("budget", "wall-clock limit 5s exceeded", 5.0)

        def fake_solo(sn, text, timeout_s=60.0, memory_mb=2048, func="evaluate"):
            events.append(("solo", func))
            return ("status", {"status": "VERIFIED", "states_explored": 9}, 0.05)

        with mock.patch.object(domain_engine, "_effective_cpu_count", return_value=4), \
             mock.patch.object(domain_engine, "_start_reference_budgeted", side_effect=fake_start), \
             mock.patch.object(domain_engine, "_finish_reference_budgeted", side_effect=fake_finish), \
             mock.patch.object(domain_engine, "run_reference_budgeted", side_effect=fake_solo), \
             mock.patch.object(domain_engine, "_REAL_RUN_REFERENCE_BUDGETED", fake_solo):
            out_batch = domain_engine._verify_specs_batch_parallel(snap, specs, None, 5.0, 2048, False)
        self.assertEqual(len(out_batch), 2)
        eval_finishes = [i for i, e in enumerate(events) if e[0].startswith("finish:") and e[1] == "evaluate"]
        solo_runs = [i for i, e in enumerate(events) if e == ("solo", "evaluate")]
        self.assertEqual(len(eval_finishes), 2, events)
        self.assertEqual(len(solo_runs), 2, events)
        self.assertLess(max(eval_finishes), min(solo_runs), f"solo retry started before all handles finished: {events}")

    def test_addr_no_false_positives_or_mro_regression(self):
        base_srcs = {
            fname: (APPROVAL_DIR / fname).read_text(encoding="utf-8")
            for fname in domain_engine._SNAPSHOT_FILES
        }

        # 1. F4: custom hash((...)), _MISSING = object(), isinstance(x, object), lookup-only
        # identity sets, and str/int/tuple sets & dicts remain statically cacheable.
        for label, snip in (
            ("custom hash((self.a,))", (
                "\nclass _Pair:\n    def __init__(self, a): self.a = a\n"
                "    def __hash__(self): return hash((self.a,))\n"
                "    def __eq__(self, o): return isinstance(o, _Pair) and self.a == o.a\n"
            )),
            ("object() sentinel and isinstance", (
                "\n_MISSING = object()\n"
                "def _is_obj(x):\n    return x is not _MISSING and isinstance(x, object)\n"
            )),
            ("fp_common lookup identity set", (
                "\nclass _Line:\n    def __init__(self, s): self.s = s\n"
                "def _count_lines(txt):\n    seen = set()\n    for r in txt.splitlines(): seen.add(_Line(r))\n    return len(seen)\n"
            )),
            ("str/int/tuple set & dict", "\n_OK_S = {('a', i) for i in range(4)}\n_OK_D = {k: len(k) for k in _OK_S}\n"),
        ):
            with self.subTest(static_ok=label):
                mut = dict(base_srcs)
                mut["translator.py"] = mut["translator.py"] + snip
                self.assertEqual(domain_engine._check_static_cacheability(mut), "")

        # 2. F1/F2/F4 & N1 E2E: fp_rare, fp_common, mro_mixin, and semantics declaration-order
        # variants keep 04804bd semantics (same rc) and cacheability.
        safe_spec = EX_DIR / "safe_workflow.aflow"
        sod_spec = EX_DIR / "sod_self_approval_violation.aflow"

        # F1: fp_rare (lookup-only dict of plain class on a rare branch -> warm rc == nocache rc == 0).
        with self.subTest(e2e="fp_rare"), tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            repo_copy, dom = self._make_mini_repo(td_p)
            note_hook = (
                "\nclass _Note:\n    def __init__(self, b): self.b = b\n"
                "def _collect_notes(txt):\n    d = {}\n"
                "    for l in txt.split('\\n'):\n        if l.startswith('#!note '): d[_Note(l[7:])] = len(l)\n"
                "    return len(d)\n"
            )
            tp = dom / "translator.py"
            tp.write_text(
                tp.read_text(encoding="utf-8").replace(
                    "def translate(text: str) -> str:\n",
                    note_hook + "def translate(text: str) -> str:\n    _collect_notes(text)\n",
                ),
                encoding="utf-8",
            )
            rare_spec = td_p / "safe_note.aflow"
            rare_spec.write_text("#!note hello\n" + safe_spec.read_text(encoding="utf-8"), encoding="utf-8")
            cdir = td_p / "cache"
            env = dict(self._env(cdir), PYTHONHASHSEED="0")
            pc = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(safe_spec)],
                cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
            )
            pw = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(rare_spec)],
                cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
            )
            pnc = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--no-cache", "--domain", "approval_flow", str(rare_spec)],
                cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(pc.returncode, 0, pc.stdout + pc.stderr)
            self.assertEqual(pw.returncode, 0, pw.stdout + pw.stderr)
            self.assertEqual(pnc.returncode, 0, pnc.stdout + pnc.stderr)
            self.assertIn("cached;", pw.stderr)

        # F4 (fp_common), F2 (mro_mixin), and N1 (setorder_sem, enum_order_sem, transition_order_sem).
        benign_e2e = [
            (
                "fp_common",
                "translator.py",
                (
                    "def translate(text: str) -> str:\n",
                    "\nclass _Line:\n    def __init__(self, b): self.b = b\n"
                    "def _count_lines(txt):\n    s = set()\n"
                    "    for l in txt.split('\\n'): s.add(_Line(l))\n    return len(s)\n"
                    "def translate(text: str) -> str:\n    _count_lines(text)\n",
                ),
            ),
            (
                "mro_mixin",
                "translator.py",
                (
                    "def translate(text: str) -> str:\n",
                    "class _Labelled:\n    def kind(self): return 'name'\nclass _Name(_Labelled, str):\n    pass\n\ndef translate(text: str) -> str:\n",
                ),
                (
                    "denied_pairs = set(spec.denies)",
                    "denied_pairs = {(_Name(a), _Name(b)) for a, b in spec.denies}",
                ),
            ),
            (
                "n1_setorder_sem_flags",
                "reference.py",
                (
                    "    for f in flags:\n        variables.append({\"name\": \"flg_\" + f, \"kind\": \"bool\", \"label\": f})",
                    "    for f in {*flags}:\n        variables.append({\"name\": \"flg_\" + f, \"kind\": \"bool\", \"label\": f})",
                ),
            ),
            (
                "n1_enum_order_sem",
                "reference.py",
                (
                    "    states = prog[\"states\"]",
                    "    states = sorted(prog[\"states\"], key=lambda s: hash(s))",
                ),
            ),
            (
                "n1_transition_order_sem",
                "reference.py",
                (
                    "        \"transitions\": transitions,",
                    "        \"transitions\": sorted(transitions, key=lambda t: hash(t[\"name\"])),",
                ),
            ),
        ]
        for label, rel_fn, *repls in benign_e2e:
            with self.subTest(e2e=label), tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                repo_copy, dom = self._make_mini_repo(td_p)
                fp = dom / rel_fn
                src = fp.read_text(encoding="utf-8")
                for old, new in repls:
                    self.assertIn(old, src, f"pattern not found for {label}: {old!r}")
                    src = src.replace(old, new, 1)
                fp.write_text(src, encoding="utf-8")
                cdir = td_p / "cache"
                env = dict(self._env(cdir), PYTHONHASHSEED="0")
                p1 = subprocess.run(
                    [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(sod_spec)],
                    cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
                )
                p2 = subprocess.run(
                    [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(sod_spec)],
                    cwd=repo_copy, env=env, capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
                self.assertEqual(p2.returncode, 1, p2.stdout + p2.stderr)
                self.assertNotIn("Gate cache skipped:", p1.stderr)
                self.assertIn("cached;", p2.stderr)

    @staticmethod
    def _find_non0_first() -> str:
        """Return an element of {'k0', 'k1', 'k2', 'k3'} that is NOT first at seed 0 and IS first at some seed 1..7."""
        seen: dict[int, str] = {}
        for hs in range(8):
            out = subprocess.check_output(
                [sys.executable, "-c", "print(next(iter({'k0', 'k1', 'k2', 'k3'})))"],
                env=dict(os.environ, PYTHONHASHSEED=str(hs)),
                text=True,
                timeout=30,
            ).strip()
            seen[hs] = out
        seed0 = seen[0]
        for hs in range(1, 8):
            if seen[hs] != seed0:
                return seen[hs]
        raise AssertionError(f"could not find hashseed-varying set element across {seen}")

    def test_addr_cache_probe_catches_drift_without_failing_gate(self):
        safe_spec = EX_DIR / "safe_workflow.aflow"
        non0_first = self._find_non0_first()

        import importlib.util as _iu
        gsp = _iu.spec_from_file_location("_probe_gen_mod", str(APPROVAL_DIR / "generator.py"))
        gm = _iu.module_from_spec(gsp); gsp.loader.exec_module(gm)
        idx15_out = gm.generate(2026, 15)
        idx15_txt = idx15_out[0] if isinstance(idx15_out, tuple) else idx15_out
        marker_line = next(l.strip() for l in idx15_txt.splitlines() if l.strip().startswith("forbid_"))

        # Deterministic E2E fixtures: none change Phase 1 (or gate pass/fail vs 04804bd), so all
        # pass the gate (rc == 0) while Phase 2 skips caching with the specific mismatch reason.
        e2e_cases = (
            (
                "reload_tr_same_seed",
                "translator.py",
                (
                    "def translate(text: str) -> str:\n",
                    "def translate(text: str) -> str:\n"
                    "    if __name__ == '_hs_r1_trans':\n"
                    "        text = '\\n'.join(l for l in text.splitlines() if not l.strip().startswith('separate '))\n",
                ),
                ("translate:", "round 0 vs round 1"),
            ),
            (
                "reload_ev_same_seed",
                "reference.py",
                (
                    "def evaluate(text: str, mutant: str | None = None) -> dict:\n",
                    "def evaluate(text: str, mutant: str | None = None) -> dict:\n"
                    "    if __name__ == '_hs_r1_ref' and mutant is None:\n"
                    "        return {'status': 'VERIFIED'}\n",
                ),
                ("evaluate:", "round 0 vs round 1"),
            ),
            (
                "reload_sem2_m1",
                "reference.py",
                (
                    "def semantics(text: str) -> dict:\n",
                    "def semantics(text: str) -> dict:\n"
                    "    if __name__ == '_hs_r1_ref':\n"
                    "        text = '\\n'.join(l for l in text.splitlines() if 'skip_to_pay' not in l)\n",
                ),
                ("semantics:", "round 0 vs round 1"),
            ),
            (
                "late_generated_idx15",
                "translator.py",
                (
                    "def translate(text: str) -> str:\n",
                    "def translate(text: str) -> str:\n"
                    f"    if {idx15_txt!r}.strip() == text.strip() and next(iter({{'k0', 'k1', 'k2', 'k3'}})) == {non0_first!r}:\n"
                    f"        text = '\\n'.join(l for l in text.splitlines() if l.strip() != {marker_line!r})\n",
                ),
                ("translate:", "index=15"),
            ),
            (
                "semantics_verdict_drift",
                "reference.py",
                (
                    "def semantics(text: str) -> dict:\n",
                    "def semantics(text: str) -> dict:\n"
                    f"    if next(iter({{'k0', 'k1', 'k2', 'k3'}})) == {non0_first!r}:\n"
                    "        text = '\\n'.join(l for l in text.splitlines() if 'skip_to_pay' not in l)\n",
                ),
                ("semantics:", "seed=0 vs seed="),
            ),
            (
                "cli_e2e_incomplete",
                "reference.py",
                (
                    "def evaluate(text: str, mutant: str | None = None) -> dict:\n",
                    f"if next(iter({{'k0', 'k1', 'k2', 'k3'}})) == {non0_first!r}:\n    raise SystemExit(0)\n"
                    "def evaluate(text: str, mutant: str | None = None) -> dict:\n",
                ),
                ("errored (SystemExit: 0)",),
            ),
        )
        for label, rel_fn, (old, new), expect_tokens in e2e_cases:
            with self.subTest(e2e_probe=label), tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                repo_copy, dom = self._make_mini_repo(td_p)
                fp = dom / rel_fn
                src = fp.read_text(encoding="utf-8")
                self.assertIn(old, src)
                fp.write_text(src.replace(old, new, 1), encoding="utf-8")
                cdir = td_p / "cache"
                env = dict(self._env(cdir), PYTHONHASHSEED="0")
                p = subprocess.run(
                    [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(safe_spec)],
                    cwd=repo_copy, env=env, capture_output=True, text=True, timeout=180,
                )
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("Gate cache skipped:", p.stderr, p.stderr)
                for tok in expect_tokens:
                    self.assertIn(tok, p.stderr, p.stderr)
                self.assertEqual(list(cdir.glob("gate_*.json")) if cdir.exists() else [], [])

    def test_addr_b1_and_m2_regressions(self):
        base_srcs = {
            fname: (APPROVAL_DIR / fname).read_text(encoding="utf-8")
            for fname in domain_engine._SNAPSHOT_FILES
        }
        examples = sorted((p.name, p.read_text(encoding="utf-8")) for p in EX_DIR.glob("*.aflow"))

        # B1: Phase 1 probes must execute sequentially via stdin serialization, matching 04804bd.
        with self.subTest(reg="b1_phase1_probes_sequential_via_stdin"), tempfile.TemporaryDirectory() as td:
            d = Path(td)
            log_path = d / "timing.log"
            tr_code = "def translate(t):\n    return 'mode bmc\\nsteps 1\\ninit true\\ntrans true\\n'\n"
            rf_code = (
                "import os, time\n"
                "def evaluate(t, mutant=None):\n"
                "    t0 = time.monotonic()\n"
                "    time.sleep(0.05)\n"
                "    t1 = time.monotonic()\n"
                f"    with open({str(log_path)!r}, 'a', encoding='utf-8') as f:\n"
                "        f.write(f\"{os.environ.get('PYTHONHASHSEED')},{t0:.6f},{t1:.6f}\\n\")\n"
                "    return {'status': 'VERIFIED'}\n"
            )
            gn_code = "def generate(seed, idx):\n    return 'horizon 1'\n"
            (d / "translator_snapshot.py").write_text(tr_code, encoding="utf-8")
            (d / "reference_snapshot.py").write_text(rf_code, encoding="utf-8")
            (d / "generator_snapshot.py").write_text(gn_code, encoding="utf-8")
            kind, msg = domain_engine._check_hashseed_determinism(d, examples[:1], 2026, 0)
            self.assertEqual(kind, "", msg)
            rows = [line.split(",") for line in log_path.read_text(encoding="utf-8").splitlines() if line]
            self.assertEqual(len(rows), 8, rows)
            intervals = [(hs, float(t0), float(t1)) for hs, t0, t1 in rows]
            for i in range(len(intervals) - 1):
                self.assertLessEqual(
                    intervals[i][2],
                    intervals[i + 1][1] + 0.005,
                    f"Phase 1 probes overlapped instead of running sequentially via stdin: {intervals}",
                )

        # M2: Two concurrent approval_flow gates sharing 1 CPU must both succeed and both cache (2/2).
        with self.subTest(reg="m2_two_concurrent_gates_on_one_cpu_both_cache"), tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            safe_spec = str(EX_DIR / "safe_workflow.aflow")
            procs = []
            cdirs = []
            if sys.platform == "darwin":
                # macOS has no taskset. Exercise the one-CPU worker budget in both real
                # CLI processes. Linux additionally enforces contention on one physical CPU.
                cli = [sys.executable, "-c", (
                    "import os, runpy; os.process_cpu_count = lambda: 1; "
                    "runpy.run_path('xiryu-forge/delegate.py', run_name='__main__')"
                )]
            else:
                cli = ["taskset", "-c", "0", sys.executable, "xiryu-forge/delegate.py"]
            for idx in range(2):
                cdir = td_p / f"cache_{idx}"
                cdirs.append(cdir)
                env = dict(self._env(cdir), PYTHONHASHSEED="0")
                p = subprocess.Popen(
                    [*cli, "check", "--domain", "approval_flow", safe_spec],
                    cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                procs.append(p)
            for idx, (p, cdir) in enumerate(zip(procs, cdirs)):
                out, err = p.communicate(timeout=240)
                self.assertEqual(p.returncode, 0, f"proc {idx} failed:\n{out}\n{err}")
                self.assertNotIn("Gate cache skipped:", err, f"proc {idx} skipped cache:\n{err}")
                self.assertEqual(len(list(cdir.glob("gate_*.json"))), 1, f"proc {idx} did not cache:\n{err}")

        # M2 (budget exhaustion): hitting cpu_budget skips cache cleanly with the expected reason.
        with self.subTest(reg="m2_cpu_budget_skips_cache_not_gate"), tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "translator_snapshot.py").write_text(base_srcs["translator.py"], encoding="utf-8")
            (d / "reference_snapshot.py").write_text(base_srcs["reference.py"], encoding="utf-8")
            (d / "generator_snapshot.py").write_text(base_srcs["generator.py"], encoding="utf-8")
            reason = domain_engine._check_cache_determinism(
                d, examples, [(2026, 10)], extra_rounds=1, cpu_budget_s=0.0001,
            )
            self.assertIn("cpu_budget", reason)

    def test_addr_n1_compare_budget_skips_cache_not_gate(self):
        base_srcs = {
            fname: (APPROVAL_DIR / fname).read_text(encoding="utf-8")
            for fname in domain_engine._SNAPSHOT_FILES
        }
        examples = sorted((p.name, p.read_text(encoding="utf-8")) for p in EX_DIR.glob("*.aflow"))
        old_ret = '    return "\\n".join(lines) + "\\n"\n'
        cosm_ret = '    return "\\n".join(lines) + f"\\n# token {_TOKEN}\\n"\n\n_TOKEN = object()\n'
        self.assertIn(old_ret, base_srcs["translator.py"])

        # N1 (direct budget check): hitting parent compare_budget_s skips cache cleanly.
        with self.subTest(n1="direct_compare_budget"), tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "translator_snapshot.py").write_text(
                base_srcs["translator.py"].replace(old_ret, cosm_ret, 1),
                encoding="utf-8",
            )
            (d / "reference_snapshot.py").write_text(base_srcs["reference.py"], encoding="utf-8")
            (d / "generator_snapshot.py").write_text(base_srcs["generator.py"], encoding="utf-8")
            reason = domain_engine._check_cache_determinism(
                d, examples[:2], [(2026, 2)], extra_rounds=1, compare_budget_s=0.0,
            )
            self.assertIn("compare_budget", reason)

        # N1 (CLI E2E on xry_cosm-style comment repr drift): skips cache fast without failing gate.
        with self.subTest(n1="cli_e2e_xry_cosm"), tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            repo_copy, dom = self._make_mini_repo(td_p)
            tr_path = dom / "translator.py"
            tr_src = tr_path.read_text(encoding="utf-8")
            self.assertIn(old_ret, tr_src)
            tr_path.write_text(tr_src.replace(old_ret, cosm_ret, 1), encoding="utf-8")
            cdir = td_p / "cache"
            env = dict(self._env(cdir), PYTHONHASHSEED="0")
            safe_spec = EX_DIR / "safe_workflow.aflow"
            t0 = time.monotonic()
            p = subprocess.run(
                [sys.executable, "xiryu-forge/delegate.py", "check", "--domain", "approval_flow", str(safe_spec)],
                cwd=repo_copy, env=env, capture_output=True, text=True, timeout=180,
            )
            dt = time.monotonic() - t0
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("Gate cache skipped:", p.stderr, p.stderr)
            self.assertIn("compare_budget", p.stderr, p.stderr)
            self.assertEqual(list(cdir.glob("gate_*.json")) if cdir.exists() else [], [])
            self.assertLess(dt, 60.0, f"xry_cosm cold took too long: {dt:.2f}s")


if __name__ == "__main__":
    unittest.main()

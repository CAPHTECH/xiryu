"""Tests for Wave B Declarative DSFL ergonomics:
- `havoc` transition/action clause (bool/int/enum/record/pool-field, conflicts, keyword rename, TV + explicit)
- `[properties.<name>]` macros with `kind = "assume"` and `kind = "init"` (plus `domain check` non-vacuity gate)
- `rule` directive alias for `assume`
- `features["flags_init_false"] = false` for unconstrained initial flags
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import requires_cadical, requires_kernel, result_line, run_xiryu

import bmc_compiler as bc
import declarative_domain as dd
import domain_tv
from test_native_declarative import native_gate


def _native_gate(schema_path):
    """`(passed, report)` of the declarative gate, from the native `xiryu domain check` (Issue #137 P2b: the gate
    is native only; `report` has the keys the Python report had, see `test_native_declarative.native_gate`)."""
    report = native_gate(schema_path)
    return report["passed"], report


def _write_schema(td: Path, body: str, name: str = "dom.toml") -> Path:
    p = td / name
    p.write_text(body, encoding="utf-8")
    return p


def _verify(schema: dd.DeclarativeSchema, spec_text: str, *, auto_steps: int | None = None):
    return dd._verify_one_declarative(
        schema,
        spec_text,
        base_dir=None,
        source_name="<test>",
        emit_xry_path=None,
        auto_steps=auto_steps,
        require_reference=False,
        reference_timeout=60.0,
        max_states=dd.DEFAULT_EXPLICIT_MAX_STATES,
    )


class HavocClauseParserAndValidationTest(unittest.TestCase):
    """Frontend parsing, keyword renaming, conflict checks, and target validation for `havoc`."""

    def test_keyword_allowlist_and_havoc_non_renameable(self):
        self.assertEqual(
            dd.RENAMEABLE_KEYWORDS,
            frozenset({"steps", "states", "initial", "transition", "assume", "forbid"}),
        )
        self.assertIn("havoc", dd.CANONICAL_KEYWORDS)
        self.assertIn("havoc", dd._CLAUSE_KEYWORDS)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            # Allowlisted `[keywords]` renames work cleanly alongside built-in `havoc`
            sp_ok = _write_schema(
                td_p,
                '[domain]\nname = "ren_allow"\nextends = "state_machine"\n'
                '[keywords]\n'
                'steps = "horizon"\n'
                'states = "phases"\n'
                'initial = "start_phase"\n'
                'transition = "step"\n'
                'assume = "fact"\n'
                'forbid = "ban"\n',
                "ok.toml",
            )
            schema = dd.load_declarative_schema(sp_ok)
            spec = dd.parse_declarative_spec(
                schema,
                """
                mode bmc
                horizon 2
                phases s0, s1
                start_phase s0
                flags ok
                var x
                fact state == s1 -> ok
                step go: s0 -> s1 havoc x set ok
                ban state == s1 and not ok
                """,
            )
            self.assertEqual(spec.actions[0].modified, ("flg_ok", "var_x", "wf_state"))

            # `havoc` remains reserved as a clause keyword in state_machine mode
            with self.assertRaises(bc.XrySpecError) as ctx_res:
                dd.parse_declarative_spec(
                    schema,
                    "phases s0, s1\nstart_phase s0\nflags havoc\nban state == s1\n",
                )
            self.assertIn("reserved", str(ctx_res.exception))

            # Non-allowlisted `[keywords]` keys (e.g. `mode`, `havoc`, `action`, `include`, unknown) raise XiryuError
            for bad_key in ("mode", "havoc", "apply", "rule", "action", "pool", "include", "roles", "unknown_kw"):
                sp_bad_k = _write_schema(
                    td_p,
                    f'[domain]\nname = "bad_{bad_key}"\nextends = "state_machine"\n'
                    f'[keywords]\n{bad_key} = "custom_kw"\n',
                    f"bad_{bad_key}.toml",
                )
                with self.assertRaises(dd.XiryuError) as ctx_bk:
                    dd.load_declarative_schema(sp_bad_k)
                for allowed_kw in ("steps", "states", "initial", "transition", "assume", "forbid"):
                    self.assertIn(allowed_kw, str(ctx_bk.exception))

            # Renaming an allowlisted keyword to a structural/reserved keyword fails schema load
            for bad_target in ("mode", "action", "havoc", "apply", "rule", "pool", "include", "fair", "when", "forbid"):
                sp_bad_t = _write_schema(
                    td_p,
                    f'[domain]\nname = "bad_tgt_{bad_target}"\nextends = "state_machine"\n'
                    f'[keywords]\nassume = "{bad_target}"\n',
                    f"bad_tgt_{bad_target}.toml",
                )
                with self.assertRaises(dd.XiryuError):
                    dd.load_declarative_schema(sp_bad_t)

    def test_havoc_conflicts_and_invalid_targets(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                '[domain]\nname = "havoc_val"\nextends = "workflow"\n'
                '[features]\nusers = true\npools = true\nqueues = true\n',
            )
            schema = dd.load_declarative_schema(sp)
            base_hdr = (
                "mode bmc\nhorizon 2\n"
                "states s0, s1\ninitial s0\nroles r\nuser alice: r\nrecords owner\n"
                "flags f\nvar b\ncounter c 3\nenum col = red | blue\n"
                "pool nodes 2 { ok: bool = false }\n"
                "queue q cap 2 of (msg)\n"
            )

            conflict_specs = [
                base_hdr + "transition t: s0 -> s1 by r set f havoc f\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r clear f havoc f\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r inc c havoc c\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r dec c havoc c\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r reset c havoc c\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r record owner havoc owner\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r clear_record owner havoc owner\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r do next.b havoc b\nforbid_state s1\n",
                base_hdr + "transition t: s0 -> s1 by r do unchanged(col) havoc col\nforbid_state s1\n",
                base_hdr + "transition t(n in nodes): s0 -> s1 by r set nodes[0].ok havoc n.ok\nforbid_state s1\n",
            ]
            for sp_txt in conflict_specs:
                with self.assertRaises(bc.XrySpecError) as ctx:
                    dd.parse_declarative_spec(schema, sp_txt)
                self.assertIn("cannot be both explicitly updated and in `havoc`", str(ctx.exception))

            bad_targets = [
                (base_hdr + "transition t: s0 -> s1 by r havoc state\nforbid_state s1\n", "not a mutable state variable"),
                (base_hdr + "transition t: s0 -> s1 by r havoc q\nforbid_state s1\n", "cannot target container/pool"),
                (base_hdr + "transition t: s0 -> s1 by r havoc nodes\nforbid_state s1\n", "cannot target container/pool"),
                (base_hdr + "transition t: s0 -> s1 by r havoc q__len\nforbid_state s1\n", "'__'"),
                (base_hdr + "transition t: s0 -> s1 by r havoc set f\nforbid_state s1\n", "cannot be empty"),
                (base_hdr + "transition t: s0 -> s1 by r havoc b havoc f\nforbid_state s1\n", "duplicate `havoc`"),
                (base_hdr + "transition t: s0 -> s1 by r havoc owner_typo\nforbid_state s1\n", 'did you mean "owner"'),
            ]
            for sp_txt, expected_sub in bad_targets:
                with self.assertRaises(bc.XrySpecError) as ctx:
                    dd.parse_declarative_spec(schema, sp_txt)
                self.assertIn(expected_sub, str(ctx.exception))


@requires_cadical
@requires_kernel
class HavocTVAndVerificationTest(unittest.TestCase):
    """End-to-end 1-step DRAT TV + explicit cross-check for `havoc` across all modes & types."""

    def test_havoc_all_var_types_bmc_and_framing(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                '[domain]\nname = "havoc_types"\nextends = "workflow"\n'
                '[features]\nusers = true\npools = true\nraw_forbid = true\n',
            )
            schema = dd.load_declarative_schema(sp)

            # Non-havoced `kept` must stay framed at 0, while havoced flag/var/int/counter/enum/record/pool-field
            # can take arbitrary next-step values.
            spec_kept_verified = """
            mode bmc
            horizon 2
            states s0, s1
            initial s0
            roles r
            user alice: r
            user bob: r
            records owner
            flags f
            var b
            counter kept 3
            int temp -1..2
            enum phase = idle | work | done
            pool slots 2 { val: int 0..2 = 0 }
            init not b and temp == 0 and phase == idle
            transition step: s0 -> s1 by r havoc f, b, temp, phase, owner, slots[1].val
            forbid kept != 0
            """
            res_ok = _verify(schema, spec_kept_verified)
            self.assertEqual(res_ok.status, "VERIFIED", res_ok.detail)
            self.assertEqual(res_ok.assurance, "declarative_tv_explore")

            # Verify each havoced kind can actually reach non-initial values in 1 step
            for label, forbid_line in [
                ("flag", "forbid f"),
                ("var", "forbid b"),
                ("int", "forbid temp == -1"),
                ("enum", "forbid phase == done"),
                ("record", "forbid owner == bob"),
                ("pool-field", "forbid slots[1].val == 2"),
            ]:
                spec_viol = spec_kept_verified.replace("forbid kept != 0", forbid_line)
                res_v = _verify(schema, spec_viol)
                self.assertEqual(res_v.status, "VIOLATION", f"{label}: {res_v.detail}")
                self.assertEqual(res_v.assurance, "declarative_tv_explore")

    def test_havoc_induction_and_ltl_complete_with_parameterized_actions(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                '[domain]\nname = "havoc_prot"\nextends = "protocol"\n'
                '[features]\npools = true\n',
            )
            schema = dd.load_declarative_schema(sp)

            # `not locked -> (c == 0 and tag == a)` is 1-inductive even though `spin` havocs `c, tag` when `locked`
            ind_safe = """
            mode induction
            steps 1
            var locked
            counter c 3
            enum tag = a | b
            init not locked and c == 0 and tag == a
            action spin: when locked havoc c, tag
            action lock: when not locked set locked
            invariant not locked -> (c == 0 and tag == a)
            """
            res_ind_ok = _verify(schema, ind_safe)
            self.assertEqual(res_ind_ok.status, "VERIFIED", res_ind_ok.detail)
            self.assertEqual(res_ind_ok.assurance, "declarative_tv_explore")

            ind_bad = ind_safe.replace("when locked havoc c, tag", "when not locked havoc c, tag")
            res_ind_bad = _verify(schema, ind_bad)
            self.assertEqual(res_ind_bad.status, "VIOLATION", res_ind_bad.detail)

            # `ltl_complete` with parameterized `action` using `<bound>.<field>` + `<pool>[idx].<field>` in `havoc`
            ltl_safe = """
            mode ltl_complete
            steps 1
            pool nodes 2 { active: bool = false; val: int 0..1 = 0 }
            var done
            init not done
            action tick(n in nodes): when not n.active set n.active havoc n.val, nodes[0].val
            action finish: when forall(n in nodes: n.active) set done
            action stay: when done
            weak_fair tick
            weak_fair finish
            eventually done
            """
            res_ltl_ok = _verify(schema, ltl_safe, auto_steps=8)
            self.assertEqual(res_ltl_ok.status, "VERIFIED", res_ltl_ok.detail)
            self.assertEqual(res_ltl_ok.assurance, "declarative_tv_explore")

            # Havocing `n.active` allows `n.active` to drop back to false, breaking liveness
            ltl_viol = ltl_safe.replace("set n.active havoc n.val, nodes[0].val", "havoc n.active, n.val")
            res_ltl_bad = _verify(schema, ltl_viol, auto_steps=6)
            self.assertEqual(res_ltl_bad.status, "VIOLATION", res_ltl_bad.detail)
            self.assertEqual(res_ltl_bad.assurance, "declarative_tv_explore")


@requires_cadical
@requires_kernel
class AssumeInitMacrosAndGateTest(unittest.TestCase):
    """Tests for `kind = "assume"` / `kind = "init"` macros and `domain check` non-vacuity."""

    def test_assume_and_init_macros_pass_gate_and_tv(self):
        with tempfile.TemporaryDirectory() as td:
            sp = _write_schema(
                Path(td),
                """
[domain]
name = "macro_assume_init"
extends = "state_machine"

[features]
initial_required = false

[properties.init_clear]
kind = "init"
params = [{ name = "f", type = "flag" }]
expr = "not {f}"

[properties.auth_before_done]
kind = "assume"
params = [{ name = "s", type = "state" }, { name = "f", type = "flag" }]
expr = "state == {s} -> {f}"

[properties.always_zero_guard]
kind = "init"
params = []
expr = "true or false"
""",
                "bad_kind.toml",
            )
            # Remove the tautological 0-param macro first and test valid schema with both init & assume macros
            sp_good = _write_schema(
                Path(td),
                """
[domain]
name = "macro_assume_init"
extends = "state_machine"

[features]
initial_required = false

[properties.init_clear]
kind = "init"
params = [{ name = "f", type = "var" }]
expr = "not {f}"

[properties.auth_before_done]
kind = "assume"
params = [{ name = "s", type = "state" }, { name = "f", type = "flag" }]
expr = "state == {s} -> {f}"

[properties.done_ready]
kind = "init"
params = []
expr = "state == idle"

[[examples]]
name = "verified_with_macros"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
states idle, mid, done
var ready
var authed
init_clear ready
done_ready
auth_before_done done authed
transition go: idle -> done
never (state == idle and ready) or (state == mid) or (state == done and not authed)
\"\"\"

[[examples]]
name = "viol_missing_auth"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
states idle, mid, done
initial idle
flags authed
transition go: idle -> done
never state == done and not authed
\"\"\"
""",
                "bad_param.toml",
            )
            # Note: `type = "var"` is invalid param type (flags/bools use `type = "flag"`).
            with self.assertRaises(dd.XiryuError):
                dd.load_declarative_schema(sp_good)

            sp_good.write_text(
                sp_good.read_text(encoding="utf-8").replace('type = "var"', 'type = "flag"'),
                encoding="utf-8",
            )
            passed, report = _native_gate(sp_good)
            self.assertTrue(passed, report)
            self.assertEqual(report["examples_passed"], 2)

            # Check invalid macro kind fails schema loading cleanly
            sp_bad_kind = _write_schema(
                Path(td),
                '[domain]\nname = "bk"\n[properties.p]\nkind = "bogus"\nexpr = "true"\n',
                "bk.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx:
                dd.load_declarative_schema(sp_bad_kind)
            self.assertIn("'assume', or 'init'", str(ctx.exception))

    def test_gate_catches_vacuous_or_untested_assume_and_init_macros(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # Case 1: Tautological `assume` macro does not change VERIFIED outcome when disabled -> FAIL
            sp_dead_assume = _write_schema(
                td_p,
                """
[domain]
name = "dead_assume"
extends = "state_machine"

[properties.taut_assume]
kind = "assume"
params = [{ name = "f", type = "flag" }]
expr = "{f} or not {f}"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
flags fl
taut_assume fl
transition go: a -> b set fl
never state == b and not fl
\"\"\"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
transition go: a -> b
never state == b
\"\"\"
""",
                "dead_assume.toml",
            )
            passed_a, rep_a = _native_gate(sp_dead_assume)
            self.assertFalse(passed_a)
            self.assertTrue(any("vacuous/dead" in f for f in rep_a["failures"]), rep_a)

            # Case 2: Redundant `init` macro does not change VERIFIED outcome when disabled -> FAIL
            sp_dead_init = _write_schema(
                td_p,
                """
[domain]
name = "dead_init"
extends = "state_machine"

[properties.redundant_init]
kind = "init"
params = [{ name = "f", type = "flag" }]
expr = "not {f}"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
flags fl
redundant_init fl
transition go: a -> b
never state == b and fl
\"\"\"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
transition go: a -> b
never state == b
\"\"\"
""",
                "dead_init.toml",
            )
            passed_i, rep_i = _native_gate(sp_dead_init)
            self.assertFalse(passed_i)
            self.assertTrue(any("vacuous/dead" in f for f in rep_i["failures"]), rep_i)

            # Case 3: `assume` macro only used in a VIOLATION example (no VERIFIED example) -> FAIL
            sp_no_ver = _write_schema(
                td_p,
                """
[domain]
name = "assume_no_ver"
extends = "state_machine"

[properties.req_flag]
kind = "assume"
params = [{ name = "f", type = "flag" }]
expr = "{f}"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
transition go: a -> b
never state == a and state == b
\"\"\"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
var fl
req_flag fl
transition go: a -> b
never state == b
\"\"\"
""",
                "assume_no_ver.toml",
            )
            passed_nv, rep_nv = _native_gate(sp_no_ver)
            self.assertFalse(passed_nv)
            self.assertTrue(any("no VERIFIED example" in f for f in rep_nv["failures"]), rep_nv)

    def test_gate_catches_assume_and_init_macros_freezing_all_transitions(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # Case 1: `kind = "assume"` macro freezes the only declared transition (`not {v}` blocks `when v`)
            sp_freeze_assume = _write_schema(
                td_p,
                """
[domain]
name = "freeze_assume"
extends = "state_machine"

[features]
flags_init_false = false

[properties.block_v]
kind = "assume"
params = [{ name = "v", type = "flag" }]
expr = "not {v}"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
flags fl
block_v fl
transition go: a -> b when fl
never state == b
\"\"\"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
flags fl
transition go: a -> b when fl
never state == b
\"\"\"
""",
                "freeze_assume.toml",
            )
            passed_fa, rep_fa = _native_gate(sp_freeze_assume)
            self.assertFalse(passed_fa, rep_fa)
            self.assertTrue(
                any("freezes all transitions (possible violation masking)" in f for f in rep_fa["failures"]),
                rep_fa,
            )

            # Case 2: `kind = "init"` macro leaves all declared transitions deadlocked
            sp_freeze_init = _write_schema(
                td_p,
                """
[domain]
name = "freeze_init"
extends = "state_machine"

[features]
flags_init_false = false

[properties.init_block]
kind = "init"
params = [{ name = "v", type = "flag" }]
expr = "not {v}"

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
flags fl
init_block fl
transition go: a -> b when fl
never state == b
\"\"\"

[[examples]]
name = "viol"
expect = "VIOLATION"
spec = \"\"\"
mode bmc
steps 2
states a, b
initial a
flags fl
transition go: a -> b when fl
never state == b
\"\"\"
""",
                "freeze_init.toml",
            )
            passed_fi, rep_fi = _native_gate(sp_freeze_init)
            self.assertFalse(passed_fi, rep_fi)
            self.assertTrue(
                any("freezes all transitions (possible violation masking)" in f for f in rep_fi["failures"]),
                rep_fi,
            )


@requires_cadical
@requires_kernel
class RuleDirectiveAndFlagsInitFalseTest(unittest.TestCase):
    """Tests for `rule` alias for `assume` and `features["flags_init_false"]`."""

    def test_rule_alias_keywords_feature_and_tv(self):
        self.assertIn("rule", dd.CANONICAL_KEYWORDS)
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sp = _write_schema(
                td_p,
                '[domain]\nname = "rule_dom"\nextends = "state_machine"\n',
                "rule_dom.toml",
            )
            schema = dd.load_declarative_schema(sp)
            spec_txt = """
            mode induction
            steps 1
            states a, b
            initial a
            flags ok
            rule state == b -> ok
            transition go: a -> b
            never state == b and not ok
            """
            res = _verify(schema, spec_txt)
            self.assertEqual(res.status, "VERIFIED", res.detail)
            self.assertEqual(res.assurance, "declarative_tv_explore")

            # Allowlisted `assume = "fact"` works alongside built-in `rule` while rejecting old `assume`
            sp_fact = _write_schema(
                td_p,
                '[domain]\nname = "ren_assume"\nextends = "state_machine"\n[keywords]\nassume = "fact"\n',
                "ren_assume.toml",
            )
            sch_fact = dd.load_declarative_schema(sp_fact)
            self.assertEqual(sch_fact.surface_to_canonical.get("fact"), "assume")
            self.assertEqual(sch_fact.surface_to_canonical.get("rule"), "rule")
            res_fact = _verify(
                sch_fact,
                spec_txt.replace("rule state == b -> ok", "fact state == b -> ok"),
            )
            self.assertEqual(res_fact.status, "VERIFIED", res_fact.detail)
            res_rule_still_works = _verify(sch_fact, spec_txt)
            self.assertEqual(res_rule_still_works.status, "VERIFIED", res_rule_still_works.detail)
            with self.assertRaises(bc.XrySpecError) as ctx_old_assume:
                dd.parse_declarative_spec(
                    sch_fact,
                    spec_txt.replace("rule state == b -> ok", "assume state == b -> ok"),
                )
            self.assertIn('unknown directive "assume"', str(ctx_old_assume.exception))

            # Non-allowlisted `rule` key or renaming to structural `"rule"` / `"havoc"` raises XiryuError
            for bad_name, kw_block in [
                ("ren_rule.toml", '[keywords]\nrule = "invariant_rule"\n'),
                ("compat_rule.toml", '[keywords]\nassume = "rule"\n'),
                ("compat_havoc.toml", '[keywords]\ntransition = "havoc"\n'),
            ]:
                sp_bad = _write_schema(
                    td_p,
                    f'[domain]\nname = "bad_kw"\nextends = "state_machine"\n{kw_block}',
                    bad_name,
                )
                with self.assertRaises(dd.XiryuError):
                    dd.load_declarative_schema(sp_bad)

            # Explicit duplicate surface assignments among allowlisted keywords raise duplicate surface keyword error
            sp_col = _write_schema(
                td_p,
                '[domain]\nname = "col_rule"\nextends = "state_machine"\n[keywords]\nassume = "foo"\nforbid = "foo"\n',
                "dup_explicit_foo.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx_col:
                dd.load_declarative_schema(sp_col)
            self.assertIn("duplicate surface keyword", str(ctx_col.exception))

            # Disabled when `features.assume = false`
            sp_dis = _write_schema(
                td_p,
                '[domain]\nname = "dis_rule"\nextends = "state_machine"\n[features]\nassume = false\n',
                "dis_rule.toml",
            )
            sch_dis = dd.load_declarative_schema(sp_dis)
            with self.assertRaises(bc.XrySpecError) as ctx_dis:
                dd.parse_declarative_spec(sch_dis, spec_txt)
            self.assertIn("`rule` is not enabled", str(ctx_dis.exception))

    def test_flags_init_false_feature(self):
        self.assertTrue(dd.resolve_declarative_schema("workflow").features["flags_init_false"])
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)

            # Non-boolean `flags_init_false` fails schema validation
            sp_bad = _write_schema(
                td_p,
                '[domain]\nname = "bad_fif"\n[features]\nflags_init_false = "no"\n',
                "bad.toml",
            )
            with self.assertRaises(dd.XiryuError) as ctx_b:
                dd.load_declarative_schema(sp_bad)
            self.assertIn("must be a boolean", str(ctx_b.exception))

            # Default (`flags_init_false = true`) initializes flags to false
            sp_def = _write_schema(
                td_p,
                '[domain]\nname = "def_fif"\nextends = "state_machine"\n',
                "def.toml",
            )
            sch_def = dd.load_declarative_schema(sp_def)
            spec_flag_unmodified = """
            mode bmc
            steps 1
            states idle, done
            initial idle
            flags admin
            transition step: idle -> done
            never admin
            """
            res_def = _verify(sch_def, spec_flag_unmodified)
            self.assertEqual(res_def.status, "VERIFIED", res_def.detail)

            # `flags_init_false = false` + `initial_required = false` leaves flags unconstrained at step 0
            sp_free = _write_schema(
                td_p,
                '[domain]\nname = "free_fif"\nextends = "state_machine"\n'
                '[features]\nflags_init_false = false\ninitial_required = false\n',
                "free.toml",
            )
            sch_free = dd.load_declarative_schema(sp_free)
            res_free_viol = _verify(sch_free, spec_flag_unmodified)
            self.assertEqual(res_free_viol.status, "VIOLATION", res_free_viol.detail)
            self.assertEqual(res_free_viol.assurance, "declarative_tv_explore")

            # Explicit `init not admin` restores VERIFIED
            res_free_init = _verify(
                sch_free,
                spec_flag_unmodified.replace("flags admin", "flags admin\ninit not admin"),
            )
            self.assertEqual(res_free_init.status, "VERIFIED", res_free_init.detail)

            # Any-state-start induction + rule also verifies cleanly with TV + explicit cross-check
            ind_any_start = """
            mode induction
            steps 1
            states s0, s1
            flags ok
            rule state == s1 -> ok
            transition go: s0 -> s1 set ok
            transition stay: s1 -> s1
            never state == s1 and not ok
            """
            res_ind = _verify(sch_free, ind_any_start)
            self.assertEqual(res_ind.status, "VERIFIED", res_ind.detail)
            self.assertEqual(res_ind.assurance, "declarative_tv_explore")

    def test_builtin_cluster_and_workflow_gates_unaffected(self):
        p_cluster = run_xiryu("domain", "check", "cluster")
        self.assertEqual(p_cluster.returncode, 0, p_cluster.stdout + p_cluster.stderr)
        self.assertIn("Declarative gate PASSED: cluster", p_cluster.stdout)

        p_wf = run_xiryu("domain", "check", "workflow")
        self.assertEqual(p_wf.returncode, 0, p_wf.stdout + p_wf.stderr)
        self.assertIn("Declarative gate PASSED: workflow", p_wf.stdout)


if __name__ == "__main__":
    unittest.main()

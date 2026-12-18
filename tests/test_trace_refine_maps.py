"""Tests for Issue #119 Phase 3: whole-map `object($path, expr[, default = expr])`
projection in `obs.toml`, `MAP_NOT_TOTAL` (exit 5), read-path-only unprojected-field
coverage (§5.6), DSFL Phase 2 map/set support, and `trace attest` / `conformance` /
`distinguish` compatibility.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from helpers import REPO, requires_cadical, requires_kernel, run_xiryu

FORGE_DIR = REPO / "xiryu-forge"
if str(FORGE_DIR) not in sys.path:
    sys.path.insert(0, str(FORGE_DIR))

import runner
import trace_refine as tr


LOCKS_SPEC = """\
mode bmc
steps 4
map locked : alice | bob | carol -> bool = false
var busy
init not busy
action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy
action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy
forbid locked[alice] and locked[bob]
"""

LOCKS_OBS = """\
schema = "xiryu-obs/v1"

[map]
locked = 'object($.locks, @)'
busy = '$.busy'
"""

LOCKS_OBS_DEFAULT = """\
schema = "xiryu-obs/v1"

[map]
locked = 'object($.locks, @, default = false)'
busy = '$.busy'
"""

INT_KEY_SPEC = """\
mode bmc
steps 3
map slot : -1..2 -> idle | held = idle
action claim(k in slot): slot[k] == idle => next.slot[k] == held
action release(k in slot): slot[k] == held => next.slot[k] == idle
forbid false
"""

USERS_SPEC = """\
mode bmc
steps 3
map status : alice | bob -> idle | busy | done = idle
map counts : alice | bob -> 0..3 = 0
action start(u in status): status[u] == idle and counts[u] < 3 => next.status[u] == busy and next.counts[u] == counts[u] + 1
action finish(u in status): status[u] == busy => next.status[u] == done
forbid false
"""

DSFL_MAPS_SCHEMA = """\
[domain]
name = "maps_p3_test"
extends = "cluster"
default_mode = "bmc"
allowed_modes = ["bmc", "induction", "ltl", "ltl_complete"]
default_steps = 3

[features]
maps = true
pools = true
stutter = false

[limits]
max_steps = 16
max_maps = 8
max_map_cells = 128
max_structs = 8
max_types = 16
"""


def _run_api(spec_text: str, obs_text: str, trace_obj: dict, **kwargs) -> dict:
    return tr.check_traces(spec_text, obs_text, [("t.json", json.dumps(trace_obj))], **kwargs)


def _one(rep: dict) -> dict:
    assert len(rep["traces"]) == 1
    return rep["traces"][0]


def _cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return run_xiryu(*args)


def _write(tmp: Path, name: str, content: str) -> Path:
    p = tmp / name
    p.write_text(content, encoding="utf-8")
    return p


class WholeMapProjectionXryTest(unittest.TestCase):
    def test_label_keyed_map_conforms_and_violation(self):
        good = {
            "steps": [
                {"state": {"locks": {"alice": False, "bob": False, "carol": False}, "busy": False}},
                {"action": "lock(alice)", "state": {"locks": {"alice": True, "bob": False, "carol": False}, "busy": True}},
                {"action": "unlock(alice)", "state": {"locks": {"alice": False, "bob": False, "carol": False}, "busy": False}},
                {"action": "lock(bob)", "state": {"locks": {"alice": False, "bob": True, "carol": False}, "busy": True}},
            ]
        }
        rep = _run_api(LOCKS_SPEC, LOCKS_OBS, good, strict_obs=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))
        self.assertEqual(rep["obs_audit"]["findings"], [])
        self.assertEqual(rep["obs_audit"]["leaf_values"], {"read": 16, "ignored": 0, "unmapped": 0})
        self.assertEqual(
            _one(rep)["steps"][1]["observed"],
            {"locked[alice]": True, "locked[bob]": False, "locked[carol]": False, "busy": True},
        )

        # Effect mismatch violation (exit 1)
        bad = {
            "steps": [
                {"state": {"locks": {"alice": False, "bob": False, "carol": False}, "busy": False}},
                {"action": "lock(alice)", "state": {"locks": {"alice": False, "bob": True, "carol": False}, "busy": True}},
            ]
        }
        rep_bad = _run_api(LOCKS_SPEC, LOCKS_OBS, bad)
        self.assertEqual((rep_bad["status"], rep_bad["exit_code"]), ("REFINEMENT_VIOLATED", 1))
        self.assertEqual(_one(rep_bad)["reason_code"], "EFFECT_MISMATCH")

    def test_set_and_general_value_expressions(self):
        spec = """\
mode bmc
steps 3
set members : alice | bob | carol = {alice}
action join(k in members): not members[k] => next.members[k]
forbid false
"""
        obs = """\
schema = "xiryu-obs/v1"

[map]
members = 'object($.roles, @ == "member")'
"""
        trace = {
            "steps": [
                {"state": {"roles": {"alice": "member", "bob": "guest", "carol": "guest"}}},
                {"action": "join(bob)", "state": {"roles": {"alice": "member", "bob": "member", "carol": "guest"}}},
            ]
        }
        rep = _run_api(spec, obs, trace, strict_obs=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))

    def test_enum_and_int_maps_with_nested_field_and_case(self):
        obs = """\
schema = "xiryu-obs/v1"

[map]
status = 'object($.users, case { @.state == "IDLE" -> idle; @.state == "BUSY" -> busy; else -> done })'
counts = 'object($.users, @.n)'
"""
        trace = {
            "steps": [
                {"state": {"users": {"alice": {"state": "IDLE", "n": 0}, "bob": {"state": "IDLE", "n": 0}}}},
                {"action": "start(alice)", "state": {"users": {"alice": {"state": "BUSY", "n": 1}, "bob": {"state": "IDLE", "n": 0}}}},
                {"action": "finish(alice)", "state": {"users": {"alice": {"state": "DONE", "n": 1}, "bob": {"state": "IDLE", "n": 0}}}},
            ]
        }
        rep = _run_api(USERS_SPEC, obs, trace, strict_obs=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))
        self.assertEqual(
            _one(rep)["steps"][1]["observed"],
            {"status[alice]": "busy", "status[bob]": "idle", "counts[alice]": 1, "counts[bob]": 0},
        )

    def test_int_keyed_map_and_non_canonical_key_rejection(self):
        obs = 'schema = "xiryu-obs/v1"\n[map]\nslot = \'object($.slots, @)\'\n'
        obs_def = 'schema = "xiryu-obs/v1"\n[map]\nslot = \'object($.slots, @, default = "idle")\'\n'
        good = {
            "steps": [
                {"state": {"slots": {"-1": "idle", "0": "idle", "1": "idle", "2": "idle"}}},
                {"action": "claim(-1)", "state": {"slots": {"-1": "held", "0": "idle", "1": "idle", "2": "idle"}}},
                {"action": "release(-1)", "state": {"slots": {"-1": "idle", "0": "idle", "1": "idle", "2": "idle"}}},
            ]
        }
        rep = _run_api(INT_KEY_SPEC, obs, good, strict_obs=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))

        # Non-canonical decimal keys ("007", "01", "+1", "-0") must fail with MAP_NOT_TOTAL (exit 5),
        # both without AND with `default`.
        for bad_key in ("007", "01", "+1", "-0"):
            bad_state = {"slots": {"-1": "idle", "0": "idle", "1": "idle", "2": "idle", bad_key: "idle"}}
            for label, cur_obs in (("no_default", obs), ("with_default", obs_def)):
                with self.subTest(bad_key=bad_key, mode=label):
                    res = _run_api(INT_KEY_SPEC, cur_obs, {"steps": [{"state": bad_state}]})
                    self.assertEqual((res["status"], res["exit_code"]), ("INVALID_TRACE", 5))
                    self.assertEqual(_one(res)["reason_code"], "MAP_NOT_TOTAL")
                    self.assertIn(repr(bad_key), _one(res)["diagnostic"]["detail"])

        # Replacing "1" with "01" (same count, non-canonical key) must also fail MAP_NOT_TOTAL
        non_canon_replace = {"steps": [{"state": {"slots": {"-1": "idle", "0": "idle", "01": "idle", "2": "idle"}}}]}
        res_rep = _run_api(INT_KEY_SPEC, obs_def, non_canon_replace)
        self.assertEqual((res_rep["status"], res_rep["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(res_rep)["reason_code"], "MAP_NOT_TOTAL")

    def test_label_keys_007_and_7_are_distinct(self):
        spec = """\
mode bmc
steps 2
map m : 007 | 7 -> bool = false
action flip(k in m): not m[k] => next.m[k]
forbid false
"""
        obs = 'schema = "xiryu-obs/v1"\n[map]\nm = \'object($.m, @)\'\n'
        trace = {
            "steps": [
                {"state": {"m": {"007": False, "7": False}}},
                {"action": "flip(007)", "state": {"m": {"007": True, "7": False}}},
            ]
        }
        rep = _run_api(spec, obs, trace, strict_obs=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))
        self.assertEqual(_one(rep)["steps"][1]["observed"], {"m[007]": True, "m[7]": False})

    def test_map_not_total_missing_extra_and_default(self):
        # 1. Missing key without default -> MAP_NOT_TOTAL (exit 5)
        missing_tr = {"steps": [{"state": {"locks": {"alice": False, "bob": False}, "busy": False}}]}
        rep = _run_api(LOCKS_SPEC, LOCKS_OBS, missing_tr)
        self.assertEqual((rep["status"], rep["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep)["reason_code"], "MAP_NOT_TOTAL")
        self.assertIn("'carol'", _one(rep)["diagnostic"]["detail"])

        # 2. Missing key WITH default -> CONFORMS (exit 0)
        rep_def = _run_api(LOCKS_SPEC, LOCKS_OBS_DEFAULT, {
            "steps": [
                {"state": {"locks": {}, "busy": False}},
                {"action": "lock(alice)", "state": {"locks": {"alice": True}, "busy": True}},
            ]
        }, strict_obs=True)
        self.assertEqual((rep_def["status"], rep_def["exit_code"]), ("CONFORMS", 0))
        self.assertEqual(
            _one(rep_def)["steps"][0]["observed"],
            {"locked[alice]": False, "locked[bob]": False, "locked[carol]": False, "busy": False},
        )
        self.assertEqual(
            _one(rep_def)["steps"][1]["observed"],
            {"locked[alice]": True, "locked[bob]": False, "locked[carol]": False, "busy": True},
        )

        # 3. Extra/unknown key WITHOUT default -> MAP_NOT_TOTAL (exit 5)
        extra_tr = {"steps": [{"state": {"locks": {"alice": False, "bob": False, "carol": False, "dave": False}, "busy": False}}]}
        rep_ex1 = _run_api(LOCKS_SPEC, LOCKS_OBS, extra_tr)
        self.assertEqual((rep_ex1["status"], rep_ex1["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep_ex1)["reason_code"], "MAP_NOT_TOTAL")
        self.assertIn("'dave'", _one(rep_ex1)["diagnostic"]["detail"])

        # 4. Extra/unknown key WITH default -> STILL MAP_NOT_TOTAL (exit 5)!
        extra_tr_partial = {"steps": [{"state": {"locks": {"alice": False, "dave": False}, "busy": False}}]}
        rep_ex2 = _run_api(LOCKS_SPEC, LOCKS_OBS_DEFAULT, extra_tr_partial)
        self.assertEqual((rep_ex2["status"], rep_ex2["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep_ex2)["reason_code"], "MAP_NOT_TOTAL")
        self.assertIn("'dave'", _one(rep_ex2)["diagnostic"]["detail"])

        # 5. Base path missing or non-object -> MAP_NOT_TOTAL (exit 5)
        for bad_snap in (
            {"busy": False},
            {"locks": None, "busy": False},
            {"locks": 42, "busy": False},
            {"locks": [False, False, False], "busy": False},
            {"locks": "none", "busy": False},
        ):
            with self.subTest(bad_snap=bad_snap):
                r = _run_api(LOCKS_SPEC, LOCKS_OBS, {"steps": [{"state": bad_snap}]})
                self.assertEqual((r["status"], r["exit_code"]), ("INVALID_TRACE", 5))
                self.assertEqual(_one(r)["reason_code"], "MAP_NOT_TOTAL")

        # 6. Cell value type / enum / int-range mismatch -> MAP_NOT_TOTAL (exit 5)
        bad_bool = {"steps": [{"state": {"locks": {"alice": "yes", "bob": False, "carol": False}, "busy": False}}]}
        r_bool = _run_api(LOCKS_SPEC, LOCKS_OBS, bad_bool)
        self.assertEqual((r_bool["status"], r_bool["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(r_bool)["reason_code"], "MAP_NOT_TOTAL")
        self.assertEqual(_one(r_bool)["diagnostic"]["item"], "map locked[alice]")

        obs_u = 'schema = "xiryu-obs/v1"\n[map]\nstatus = \'object($.s, @)\'\ncounts = \'object($.c, @)\'\n'
        for s_val, c_val, want_item in (
            ({"alice": "weird", "bob": "idle"}, {"alice": 0, "bob": 0}, "map status[alice]"),
            ({"alice": 123, "bob": "idle"}, {"alice": 0, "bob": 0}, "map status[alice]"),
            ({"alice": "idle", "bob": "idle"}, {"alice": 99, "bob": 0}, "map counts[alice]"),
            ({"alice": "idle", "bob": "idle"}, {"alice": "zero", "bob": 0}, "map counts[alice]"),
            ({"alice": "idle", "bob": "idle"}, {"alice": 1.5, "bob": 0}, "map counts[alice]"),
        ):
            with self.subTest(s_val=s_val, c_val=c_val):
                r = _run_api(USERS_SPEC, obs_u, {"steps": [{"state": {"s": s_val, "c": c_val}}]})
                self.assertEqual((r["status"], r["exit_code"]), ("INVALID_TRACE", 5))
                self.assertEqual(_one(r)["reason_code"], "MAP_NOT_TOTAL")
                self.assertEqual(_one(r)["diagnostic"]["item"], want_item)

    def test_default_bare_enum_int_and_dynamic_path(self):
        # Bare enum symbol default + int default + root object($, @)
        obs_bare = """\
schema = "xiryu-obs/v1"

[map]
status = 'object($.users, @.status, default = idle)'
counts = 'object($.users, @.n, default = 0)'
"""
        tr_bare = {
            "steps": [
                {"state": {"users": {}}},
                {"action": "start(alice)", "state": {"users": {"alice": {"status": "busy", "n": 1}}}},
            ]
        }
        rep = _run_api(USERS_SPEC, obs_bare, tr_bare, strict_obs=True)
        self.assertEqual((rep["status"], rep["exit_code"]), ("CONFORMS", 0))

        # Dynamic default expression referencing `$`
        obs_dyn = """\
schema = "xiryu-obs/v1"

[map]
slot = 'object($.slots, @, default = $.fallback)'
"""
        rep_dyn = _run_api(INT_KEY_SPEC, obs_dyn, {"steps": [{"state": {"slots": {"-1": "idle"}, "fallback": "idle"}}]})
        self.assertEqual((rep_dyn["status"], rep_dyn["exit_code"]), ("CONFORMS", 0))

        # Dynamic default expression referencing `ghost`
        obs_ghost = """\
schema = "xiryu-obs/v1"

[ghost.def_slot]
type = "enum"
values = ["idle", "held"]
init = "$.fb"
next = "$.fb"

[map]
slot = 'object($.slots, @, default = ghost.def_slot)'
"""
        rep_gh = _run_api(INT_KEY_SPEC, obs_ghost, {"steps": [{"state": {"slots": {"-1": "idle"}, "fb": "idle"}}]})
        self.assertEqual((rep_gh["status"], rep_gh["exit_code"]), ("CONFORMS", 0))

        # Root object projection `object($, @)` covers top-level scalars and rejects nested unmapped fields
        spec_root = "mode bmc\nsteps 2\nmap m : alice | bob -> bool = false\nforbid false\n"
        obs_root = 'schema = "xiryu-obs/v1"\n[map]\nm = \'object($, @)\'\n'
        rep_r_ok = _run_api(spec_root, obs_root, {"steps": [{"state": {"alice": False, "bob": False}}]}, strict_obs=True)
        self.assertEqual((rep_r_ok["status"], rep_r_ok["exit_code"]), ("CONFORMS", 0))
        rep_r_bad = _run_api(spec_root, obs_root, {"steps": [{"state": {"alice": {"nested": 1}, "bob": False}}]})
        self.assertEqual((rep_r_bad["status"], rep_r_bad["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep_r_bad)["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(_one(rep_r_bad)["diagnostic"]["item"], "$.alice.nested")

    def test_read_path_only_unprojected_field_coverage(self):
        # 1. object($.users, @.status) covers ONLY $.users[*].status; sibling $.users.alice.secret MUST fail UNMAPPED_FIELD
        obs_users = """\
schema = "xiryu-obs/v1"

[map]
status = 'object($.users, @.status)'
counts = 'object($.users, @.n)'
"""
        tr_secret = {
            "steps": [
                {
                    "state": {
                        "users": {
                            "alice": {"status": "idle", "n": 0, "secret": "leak"},
                            "bob": {"status": "idle", "n": 0},
                        }
                    }
                }
            ]
        }
        rep = _run_api(USERS_SPEC, obs_users, tr_secret)
        self.assertEqual((rep["status"], rep["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep)["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(_one(rep)["diagnostic"]["item"], "$.users.alice.secret")

        # Ignoring only the sibling field lets it conform and counts leaves accurately
        obs_ign = 'ignore = ["$.users[*].secret"]\n' + obs_users
        rep_ign = _run_api(USERS_SPEC, obs_ign, tr_secret)
        self.assertEqual((rep_ign["status"], rep_ign["exit_code"]), ("CONFORMS", 0))
        self.assertEqual(rep_ign["obs_audit"]["leaf_values"], {"read": 4, "ignored": 1, "unmapped": 0})

        # 2. object($.locks, @) covers ONLY scalar leaves at $.locks[*], NOT nested subtrees!
        # Use `not is_null(@)` so the expression itself would evaluate to bool even on a nested dict;
        # unmapped_fields = "reject" MUST still catch $.locks.alice.nested!
        obs_nonnull = """\
schema = "xiryu-obs/v1"

[map]
locked = 'object($.locks, not is_null(@))'
busy = '$.busy'
"""
        tr_nested = {
            "steps": [
                {
                    "state": {
                        "locks": {"alice": {"nested": 1}, "bob": None, "carol": None},
                        "busy": True,
                    }
                }
            ]
        }
        rep_nest = _run_api(LOCKS_SPEC, obs_nonnull, tr_nested)
        self.assertEqual((rep_nest["status"], rep_nest["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep_nest)["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(_one(rep_nest)["diagnostic"]["item"], "$.locks.alice.nested")

        # 3. Direct object($.locks, @) with nested object under reject -> UNMAPPED_FIELD; under allow -> MAP_NOT_TOTAL
        rep_nest2 = _run_api(LOCKS_SPEC, LOCKS_OBS, tr_nested)
        self.assertEqual((rep_nest2["status"], rep_nest2["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep_nest2)["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(_one(rep_nest2)["diagnostic"]["item"], "$.locks.alice.nested")

        obs_allow = 'unmapped_fields = "allow"\n' + LOCKS_OBS
        rep_allow = _run_api(LOCKS_SPEC, obs_allow, tr_nested)
        self.assertEqual((rep_allow["status"], rep_allow["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep_allow)["reason_code"], "MAP_NOT_TOTAL")

        # 4. Nested aggregate over @ (`any(@.jobs, @.done)`) covers ONLY $.users[*].jobs[*].done, NOT sibling $.users.alice.jobs[0].secret
        spec_agg = "mode bmc\nsteps 2\nmap ok : alice | bob -> bool = false\nforbid false\n"
        obs_agg = 'schema = "xiryu-obs/v1"\n[map]\nok = \'object($.users, any(@.jobs, @.done))\'\n'
        tr_agg_bad = {
            "steps": [
                {"state": {"users": {"alice": {"jobs": [{"done": False, "secret": 1}]}, "bob": {"jobs": []}}}}
            ]
        }
        rep_agg_bad = _run_api(spec_agg, obs_agg, tr_agg_bad)
        self.assertEqual((rep_agg_bad["status"], rep_agg_bad["exit_code"]), ("INVALID_TRACE", 5))
        self.assertEqual(_one(rep_agg_bad)["reason_code"], "UNMAPPED_FIELD")
        self.assertEqual(_one(rep_agg_bad)["diagnostic"]["item"], "$.users.alice.jobs[0].secret")

        tr_agg_good = {
            "steps": [
                {"state": {"users": {"alice": {"jobs": [{"done": False}]}, "bob": {"jobs": []}}}}
            ]
        }
        rep_agg_good = _run_api(spec_agg, obs_agg, tr_agg_good, strict_obs=True)
        self.assertEqual((rep_agg_good["status"], rep_agg_good["exit_code"]), ("CONFORMS", 0))

    def test_static_audit_constant_vs_observing(self):
        # object($.locks, true) without default has constant values -> CONSTANT_PROJECTION warning
        obs_const = """\
schema = "xiryu-obs/v1"
unmapped_fields = "allow"

[map]
locked = 'object($.locks, true)'
busy = '$.busy'
"""
        rep = _run_api(
            LOCKS_SPEC,
            obs_const,
            {"steps": [{"state": {"locks": {"alice": 1, "bob": 1, "carol": 1}, "busy": False}}]},
        )
        codes = [f["code"] for f in rep["obs_audit"]["findings"]]
        self.assertIn("CONSTANT_PROJECTION", codes)

        # object($.present, true, default = false) observes key presence -> NOT constant!
        obs_presence = """\
schema = "xiryu-obs/v1"
ignore = ["$.present[*]"]

[map]
locked = 'object($.present, true, default = false)'
busy = '$.busy'
"""
        rep2 = _run_api(
            LOCKS_SPEC,
            obs_presence,
            {"steps": [{"state": {"present": {}, "busy": False}}]},
        )
        codes2 = [f["code"] for f in rep2["obs_audit"]["findings"]]
        self.assertNotIn("CONSTANT_PROJECTION", codes2)

    def test_static_obs_errors_exit_2(self):
        multi_spec = """\
mode bmc
steps 2
rel perm : alice | bob, d1 | d2 = false
var x
init not x
forbid false
"""
        bad_obs_cases = [
            # Scalar variable with object(...)
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @)\'\nbusy = \'object($.b, @)\'\n', "1-arg"),
            # Undeclared map name
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nunknown = \'object($.locks, @)\'\nbusy = \'$.busy\'\n', "undeclared"),
            # Multi-arg map / rel
            (multi_spec, 'schema = "xiryu-obs/v1"\n[map]\nperm = \'object($.perm, @)\'\nx = \'$.x\'\n', "multi-argument"),
            # Mixing whole-map then per-cell
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @)\'\n"locked[alice]" = \'$.a\'\nbusy = \'$.busy\'\n',
                "cannot mix",
            ),
            # Mixing per-cell then whole-map
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\n"locked[alice]" = \'$.a\'\nlocked = \'object($.locks, @)\'\nbusy = \'$.busy\'\n',
                "cannot mix",
            ),
            # Mixing whole-map with hidden cell
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\nhidden = ["locked[alice]"]\n[map]\nlocked = \'object($.locks, @)\'\nbusy = \'$.busy\'\n',
                "cannot mix",
            ),
            # Whole map in hidden
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\nhidden = ["locked"]\n[map]\nbusy = \'$.busy\'\n',
                "hidden",
            ),
            # Whole map without object(...)
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'$.locks\'\nbusy = \'$.busy\'\n',
                "object(",
            ),
            # First argument not a $ path
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object(123, @)\'\nbusy = \'$.busy\'\n', "first argument"),
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object("$.locks", @)\'\nbusy = \'$.busy\'\n', "first argument"),
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object(@, @)\'\nbusy = \'$.busy\'\n', "only allowed inside"),
            # @ inside default
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, default = @)\'\nbusy = \'$.busy\'\n',
                "only allowed inside",
            ),
            # Nested object(...)
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, object($.a, @))\'\nbusy = \'$.busy\'\n',
                "top-level",
            ),
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'not object($.locks, @)\'\nbusy = \'$.busy\'\n',
                "object(",
            ),
            # Bad argument count / keyword syntax
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks)\'\nbusy = \'$.busy\'\n', "second argument"),
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, false)\'\nbusy = \'$.busy\'\n', "default ="),
            (LOCKS_SPEC, 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, foo = false)\'\nbusy = \'$.busy\'\n', "default ="),
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, default = false, default = true)\'\nbusy = \'$.busy\'\n',
                "expected ')'",
            ),
            # Static default type / enum / range errors
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, default = "yes")\'\nbusy = \'$.busy\'\n',
                "invalid default",
            ),
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, default = 0)\'\nbusy = \'$.busy\'\n',
                "invalid default",
            ),
            (
                LOCKS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, default = bogus)\'\nbusy = \'$.busy\'\n',
                "bare identifier",
            ),
            (
                USERS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nstatus = \'object($.s, @, default = "bogus")\'\ncounts = \'object($.c, @)\'\n',
                "invalid default",
            ),
            (
                USERS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nstatus = \'object($.s, @, default = bogus)\'\ncounts = \'object($.c, @)\'\n',
                "not a value of enum",
            ),
            (
                USERS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nstatus = \'object($.s, @)\'\ncounts = \'object($.c, @, default = 99)\'\n',
                "invalid default",
            ),
            (
                USERS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nstatus = \'object($.s, @)\'\ncounts = \'object($.c, @, default = -1)\'\n',
                "invalid default",
            ),
            (
                USERS_SPEC,
                'schema = "xiryu-obs/v1"\n[map]\nstatus = \'object($.s, @)\'\ncounts = \'object($.c, @, default = $.x == $.y)\'\n',
                "produces bool",
            ),
        ]
        dummy = {"steps": [{"state": {}}]}
        for idx, (sp, obs, want_sub) in enumerate(bad_obs_cases):
            with self.subTest(case=idx, want_sub=want_sub):
                with self.assertRaises(tr.ObsError) as cm:
                    _run_api(sp, obs, dummy)
                self.assertIn(want_sub, str(cm.exception))

    def test_cli_exit_codes_0_1_2_5(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sp = _write(tmp, "locks.xry", LOCKS_SPEC)
            obs = _write(tmp, "obs.toml", LOCKS_OBS)
            bad_obs = _write(tmp, "bad_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nlocked = \'object($.locks, @, default = 99)\'\nbusy = \'$.busy\'\n')
            t_ok = _write(tmp, "ok.json", json.dumps({
                "steps": [
                    {"state": {"locks": {"alice": False, "bob": False, "carol": False}, "busy": False}},
                    {"action": "lock(alice)", "state": {"locks": {"alice": True, "bob": False, "carol": False}, "busy": True}},
                ]
            }))
            t_viol = _write(tmp, "viol.json", json.dumps({
                "steps": [
                    {"state": {"locks": {"alice": False, "bob": False, "carol": False}, "busy": False}},
                    {"action": "lock(alice)", "state": {"locks": {"alice": False, "bob": True, "carol": False}, "busy": True}},
                ]
            }))
            t_missing = _write(tmp, "missing.json", json.dumps({
                "steps": [{"state": {"locks": {"alice": False, "bob": False}, "busy": False}}]
            }))

            p0 = _cli(["trace", "refine", "--strict-obs", "--json", str(sp), str(obs), str(t_ok)])
            self.assertEqual(p0.returncode, 0, p0.stdout + p0.stderr)
            self.assertEqual(json.loads(p0.stdout)["status"], "CONFORMS")

            p1 = _cli(["trace", "refine", "--json", str(sp), str(obs), str(t_viol)])
            self.assertEqual(p1.returncode, 1, p1.stdout + p1.stderr)
            self.assertEqual(json.loads(p1.stdout)["status"], "REFINEMENT_VIOLATED")

            p2 = _cli(["trace", "refine", str(sp), str(bad_obs), str(t_ok)])
            self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)

            p5 = _cli(["trace", "refine", "--json", str(sp), str(obs), str(t_missing)])
            self.assertEqual(p5.returncode, 5, p5.stdout + p5.stderr)
            doc5 = json.loads(p5.stdout)
            self.assertEqual(doc5["status"], "INVALID_TRACE")
            self.assertEqual(doc5["traces"][0]["reason_code"], "MAP_NOT_TOTAL")

    @requires_cadical
    @requires_kernel
    def test_hidden_var_and_emit_certificate_with_object_projection(self):
        obs_hid = """\
schema = "xiryu-obs/v1"
hidden = ["busy"]

[map]
locked = 'object($["lock table"].cur, @)'
"""
        bad = {
            "steps": [
                {"state": {"lock table": {"cur": {"alice": False, "bob": False, "carol": False}}}},
                {"action": "lock(alice)", "state": {"lock table": {"cur": {"alice": False, "bob": True, "carol": False}}}},
            ]
        }
        with tempfile.TemporaryDirectory() as d:
            cert_dir = Path(d) / "certs"
            rep = _run_api(LOCKS_SPEC, obs_hid, bad, certificate_dir=cert_dir)
            self.assertEqual((rep["status"], rep["exit_code"]), ("REFINEMENT_VIOLATED", 1))
            cert = _one(rep)["certificate"]
            self.assertEqual(cert["status"], "KERNEL_ACCEPTED")
            self.assertTrue(Path(cert["cnf"]).is_file())
            self.assertTrue(Path(cert["drat"]).is_file())

    def test_work_budget_exhaustion_in_object_projection_is_guarded(self):
        # Exhausting MAX_AGGREGATE_STEPS on an earlier expression must surface as a clean guarded
        # XiryuError naming the object map cell (exit 2), never an unguarded internal _WorkBudgetExceeded.
        obs_budget = """\
schema = "xiryu-obs/v1"

[map]
busy = 'count($.big, @ > 0) >= 0'
locked = 'object($.locks, @)'
"""
        snap = {"big": [1, 2], "locks": {"alice": False, "bob": False, "carol": False}}
        with mock.patch.object(tr, "MAX_AGGREGATE_STEPS", 2):
            with self.assertRaises(runner.XiryuError) as cm:
                _run_api(LOCKS_SPEC, obs_budget, {"steps": [{"state": snap}]})
        msg = str(cm.exception)
        self.assertIn("map locked[alice]", msg)
        self.assertIn("aggregate element visits", msg)
        self.assertNotIn("internal error", msg)


class WholeMapProjectionDsflTest(unittest.TestCase):
    @requires_cadical
    @requires_kernel
    def test_dsfl_scalar_map_set_and_record_field_projection(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            schema = _write(tmp, "schema.toml", DSFL_MAPS_SCHEMA)
            dsl = _write(
                tmp,
                "spec.dsl",
                """\
mode bmc
steps 3
set members of (alice, bob) = {alice}
map holder : -1..1 -> enum(none, alice, bob) = none
map u : alice | bob -> {
    status: enum(active, locked) = active
    failed: int 0..3 = 0
}
action add_bob: when not members.has(bob) insert members bob
action claim: holder[-1] == none => next.holder[-1] == alice
action lock_alice: u[alice].status == active => next.u[alice].status == locked and next.u[alice].failed == 1
forbid false
""",
            )
            obs = _write(
                tmp,
                "obs.toml",
                """\
schema = "xiryu-obs/v1"

[map]
members = 'object($.members, @)'
holder = 'object($.holder, @, default = none)'
"u.status" = 'object($.users, @.status)'
"u.failed" = 'object($.users, @.failed)'
""",
            )
            good = _write(
                tmp,
                "good.json",
                json.dumps({
                    "steps": [
                        {
                            "state": {
                                "members": {"alice": True, "bob": False},
                                "holder": {},
                                "users": {
                                    "alice": {"status": "active", "failed": 0},
                                    "bob": {"status": "active", "failed": 0},
                                },
                            }
                        },
                        {
                            "action": "add_bob",
                            "state": {
                                "members": {"alice": True, "bob": True},
                                "holder": {},
                                "users": {
                                    "alice": {"status": "active", "failed": 0},
                                    "bob": {"status": "active", "failed": 0},
                                },
                            },
                        },
                        {
                            "action": "claim",
                            "state": {
                                "members": {"alice": True, "bob": True},
                                "holder": {"-1": "alice"},
                                "users": {
                                    "alice": {"status": "active", "failed": 0},
                                    "bob": {"status": "active", "failed": 0},
                                },
                            },
                        },
                        {
                            "action": "lock_alice",
                            "state": {
                                "members": {"alice": True, "bob": True},
                                "holder": {"-1": "alice"},
                                "users": {
                                    "alice": {"status": "locked", "failed": 1},
                                    "bob": {"status": "active", "failed": 0},
                                },
                            },
                        },
                    ]
                }),
            )
            p_ok = _cli(["trace", "refine", "--domain", str(schema), "--strict-obs", "--json", str(dsl), str(obs), str(good)])
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertEqual(json.loads(p_ok.stdout)["status"], "CONFORMS")

            # Unmapped sibling field under record-valued map -> UNMAPPED_FIELD (exit 5)
            unmapped_tr = _write(
                tmp,
                "unmapped.json",
                json.dumps({
                    "steps": [
                        {
                            "state": {
                                "members": {"alice": True, "bob": False},
                                "holder": {},
                                "users": {
                                    "alice": {"status": "active", "failed": 0, "secret": "x"},
                                    "bob": {"status": "active", "failed": 0},
                                },
                            }
                        }
                    ]
                }),
            )
            p_unm = _cli(["trace", "refine", "--domain", str(schema), "--json", str(dsl), str(obs), str(unmapped_tr)])
            self.assertEqual(p_unm.returncode, 5, p_unm.stdout + p_unm.stderr)
            self.assertEqual(json.loads(p_unm.stdout)["traces"][0]["reason_code"], "UNMAPPED_FIELD")
            self.assertEqual(json.loads(p_unm.stdout)["traces"][0]["diagnostic"]["item"], "$.users.alice.secret")

            # Non-canonical int key "-0" on DSFL int-keyed map -> MAP_NOT_TOTAL (exit 5)
            noncanon_tr = _write(
                tmp,
                "noncanon.json",
                json.dumps({
                    "steps": [
                        {
                            "state": {
                                "members": {"alice": True, "bob": False},
                                "holder": {"-0": "none"},
                                "users": {
                                    "alice": {"status": "active", "failed": 0},
                                    "bob": {"status": "active", "failed": 0},
                                },
                            }
                        }
                    ]
                }),
            )
            p_nc = _cli(["trace", "refine", "--domain", str(schema), "--json", str(dsl), str(obs), str(noncanon_tr)])
            self.assertEqual(p_nc.returncode, 5, p_nc.stdout + p_nc.stderr)
            self.assertEqual(json.loads(p_nc.stdout)["traces"][0]["reason_code"], "MAP_NOT_TOTAL")

            # Bare record-valued map `u = 'object(...)'` -> ObsError (exit 2)
            bad_rec_obs = _write(
                tmp,
                "bad_rec.toml",
                """\
schema = "xiryu-obs/v1"

[map]
members = 'object($.members, @)'
holder = 'object($.holder, @, default = none)'
u = 'object($.users, @)'
""",
            )
            p_rec = _cli(["trace", "refine", "--domain", str(schema), str(dsl), str(bad_rec_obs), str(good)])
            self.assertEqual(p_rec.returncode, 2, p_rec.stdout + p_rec.stderr)
            self.assertIn("record-valued", p_rec.stderr)

            # Multi-arg DSFL `rel` -> ObsError (exit 2)
            rel_dsl = _write(
                tmp,
                "rel.dsl",
                """\
mode bmc
steps 2
rel perm : alice | bob, d1 | d2 = false
forbid false
""",
            )
            rel_obs = _write(tmp, "rel_obs.toml", 'schema = "xiryu-obs/v1"\n[map]\nperm = \'object($.perm, @)\'\n')
            p_rel = _cli(["trace", "refine", "--domain", str(schema), str(rel_dsl), str(rel_obs), str(good)])
            self.assertEqual(p_rel.returncode, 2, p_rel.stdout + p_rel.stderr)
            self.assertIn("multi-argument", p_rel.stderr)

    @requires_cadical
    @requires_kernel
    def test_dsfl_symbolic_reads_with_object_projection(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            schema = _write(tmp, "schema.toml", DSFL_MAPS_SCHEMA)
            dsl = _write(
                tmp,
                "sym_locks.dsl",
                """\
mode bmc
steps 4
map locks : alice | bob -> bool = false
enum cur = alice | bob
enum winner = alice | bob
var granted
init cur == alice and winner == alice and not granted
action grant_cur: not locks[cur] and not granted => next.winner == cur and next.granted
action lock_alice: not locks[alice] and not (granted and winner == alice) => next.locks[alice]
action switch_bob: cur == alice => next.cur == bob
forbid granted and locks[winner]
""",
            )
            obs = _write(
                tmp,
                "obs.toml",
                """\
schema = "xiryu-obs/v1"

[map]
locks = 'object($.locks, @)'
cur = '$.cur'
winner = '$.winner'
granted = '$.granted'
""",
            )
            # 1. Verify the DSFL spec with symbolic reads m[x] directly first.
            p_chk = _cli(["check", "--domain", str(schema), str(dsl)])
            self.assertEqual(p_chk.returncode, 0, p_chk.stdout + p_chk.stderr)

            # 2. Conforming trace through whole-map object($.locks, @) projection.
            good_tr = _write(
                tmp,
                "good.json",
                json.dumps({
                    "steps": [
                        {"state": {"locks": {"alice": False, "bob": False}, "cur": "alice", "winner": "alice", "granted": False}},
                        {"action": "switch_bob", "state": {"locks": {"alice": False, "bob": False}, "cur": "bob", "winner": "alice", "granted": False}},
                        {"action": "grant_cur", "state": {"locks": {"alice": False, "bob": False}, "cur": "bob", "winner": "bob", "granted": True}},
                    ]
                }),
            )
            p_ok = _cli(["trace", "refine", "--domain", str(schema), "--strict-obs", "--check-properties", "--json", str(dsl), str(obs), str(good_tr)])
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertEqual(json.loads(p_ok.stdout)["status"], "CONFORMS")

            # 3. Symbolic-read guard violation: grant_cur when locks[cur] is true.
            bad_guard_tr = _write(
                tmp,
                "bad_guard.json",
                json.dumps({
                    "steps": [
                        {"state": {"locks": {"alice": False, "bob": False}, "cur": "alice", "winner": "alice", "granted": False}},
                        {"action": "lock_alice", "state": {"locks": {"alice": True, "bob": False}, "cur": "alice", "winner": "alice", "granted": False}},
                        {"action": "grant_cur", "state": {"locks": {"alice": True, "bob": False}, "cur": "alice", "winner": "alice", "granted": True}},
                    ]
                }),
            )
            p_viol = _cli(["trace", "refine", "--domain", str(schema), "--json", str(dsl), str(obs), str(bad_guard_tr)])
            self.assertEqual(p_viol.returncode, 1, p_viol.stdout + p_viol.stderr)
            self.assertEqual(json.loads(p_viol.stdout)["status"], "REFINEMENT_VIOLATED")

            # 4. Extra key in $.locks -> INVALID_TRACE / MAP_NOT_TOTAL (exit 5).
            extra_tr = _write(
                tmp,
                "extra.json",
                json.dumps({
                    "steps": [
                        {"state": {"locks": {"alice": False, "bob": False, "carol": False}, "cur": "alice", "winner": "alice", "granted": False}},
                    ]
                }),
            )
            p_inv = _cli(["trace", "refine", "--domain", str(schema), "--json", str(dsl), str(obs), str(extra_tr)])
            self.assertEqual(p_inv.returncode, 5, p_inv.stdout + p_inv.stderr)
            self.assertEqual(json.loads(p_inv.stdout)["traces"][0]["reason_code"], "MAP_NOT_TOTAL")


class WholeMapProjectionIntegrationTest(unittest.TestCase):
    def _write_driver(self, path: Path, *, mode: str = "good") -> Path:
        code = textwrap.dedent(f"""\
            import json, sys

            MODE = {mode!r}
            locks = {{"alice": False, "bob": False, "carol": False}}
            busy = False

            def snap():
                if MODE == "extra_key":
                    return {{"locks": dict(locks, dave=False), "busy": busy}}
                return {{"locks": dict(locks), "busy": busy}}

            for raw in sys.stdin:
                msg = json.loads(raw)
                op = msg["op"]
                if op == "handshake":
                    out = {{"protocol": "xiryu-stdio/v1", "env": [], "parallel": False}}
                elif op == "reset":
                    locks = {{"alice": False, "bob": False, "carol": False}}
                    busy = False
                    out = {{"state": snap()}}
                elif op == "step":
                    act = msg["action"]
                    if act.startswith("lock(") and act.endswith(")"):
                        k = act[5:-1]
                        if not locks[k] and not busy:
                            locks[k] = True
                            busy = True
                            out = {{"outcome": "applied", "state": snap()}}
                        else:
                            out = {{"outcome": "rejected", "state": snap()}}
                    elif act.startswith("unlock(") and act.endswith(")"):
                        k = act[7:-1]
                        if locks[k]:
                            locks[k] = False
                            busy = False
                            out = {{"outcome": "applied", "state": snap()}}
                        else:
                            out = {{"outcome": "rejected", "state": snap()}}
                    else:
                        out = {{"outcome": "error", "detail": "unknown"}}
                else:
                    break
                sys.stdout.write(json.dumps(out) + "\\n")
                sys.stdout.flush()
        """)
        path.write_text(code, encoding="utf-8")
        return path

    def test_conformance_with_object_projection(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sp = _write(tmp, "locks.xry", LOCKS_SPEC)
            obs = _write(tmp, "obs.toml", LOCKS_OBS)
            good_drv = self._write_driver(tmp / "good_drv.py", mode="good")
            bad_drv = self._write_driver(tmp / "bad_drv.py", mode="extra_key")

            p_ok = _cli([
                "conformance", "--episodes", "3", "--depth", "6", "--seed", "1", "--json",
                "--cmd", f"{sys.executable} {good_drv}", str(sp), str(obs),
            ])
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertEqual(json.loads(p_ok.stdout)["status"], "CONFORMS")

            p_bad = _cli([
                "conformance", "--episodes", "1", "--depth", "4", "--seed", "1", "--json",
                "--cmd", f"{sys.executable} {bad_drv}", str(sp), str(obs),
            ])
            self.assertEqual(p_bad.returncode, 5, p_bad.stdout + p_bad.stderr)
            doc_bad = json.loads(p_bad.stdout)
            self.assertEqual(doc_bad["status"], "INVALID_TRACE")
            self.assertEqual(doc_bad["violation"]["reason_code"], "MAP_NOT_TOTAL")

    def test_distinguish_with_object_projection(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sp_left = _write(tmp, "left.xry", LOCKS_SPEC)
            # Buggy right model: forgets `and not busy` on lock(k), allowing two locks at once
            sp_right = _write(
                tmp,
                "right.xry",
                LOCKS_SPEC.replace("not locked[k] and not busy =>", "not locked[k] =>"),
            )
            obs = _write(tmp, "obs.toml", LOCKS_OBS)
            good_drv = self._write_driver(tmp / "good_drv.py", mode="good")
            bad_drv = self._write_driver(tmp / "bad_drv.py", mode="extra_key")

            # Pure model distinguishing under object(...) obs.toml
            p_dist = _cli(["distinguish", "--compare", str(sp_right), "--depth", "4", "--json", str(sp_left), str(obs)])
            self.assertEqual(p_dist.returncode, 0, p_dist.stdout + p_dist.stderr)
            doc_dist = json.loads(p_dist.stdout)
            self.assertEqual(doc_dist["status"], "DISTINGUISHED")

            # Replay against good driver -> MATCHES_LEFT (exit 0)
            p_replay = _cli([
                "distinguish", "--compare", str(sp_right), "--depth", "4", "--json",
                "--cmd", f"{sys.executable} {good_drv}", str(sp_left), str(obs),
            ])
            self.assertEqual(p_replay.returncode, 0, p_replay.stdout + p_replay.stderr)
            self.assertEqual(json.loads(p_replay.stdout)["replay"]["status"], "MATCHES_LEFT")

            # Replay against extra-key driver -> INVALID_TRACE (exit 5)
            p_inv = _cli([
                "distinguish", "--compare", str(sp_right), "--depth", "4", "--json",
                "--cmd", f"{sys.executable} {bad_drv}", str(sp_left), str(obs),
            ])
            self.assertEqual(p_inv.returncode, 5, p_inv.stdout + p_inv.stderr)
            doc_inv = json.loads(p_inv.stdout)
            self.assertEqual(doc_inv["status"], "INVALID_TRACE")

    def test_trace_attest_with_object_projection(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            src_py = _write(
                tmp,
                "app.py",
                "def do_lock(k):\n    return k  # xiryu-anchor: lock\ndef do_unlock(k):\n    return k  # xiryu-anchor: unlock\n",
            )
            spec_text = (
                "mode bmc\nsteps 4\n"
                "map locked : alice | bob -> bool = false\n"
                "var busy\ninit not busy\n"
                "#: src: app.py#@lock\n"
                "action lock(k in locked): not locked[k] and not busy => next.locked[k] and next.busy\n"
                "#: src: app.py#@unlock\n"
                "action unlock(k in locked): locked[k] => not next.locked[k] and not next.busy\n"
                "forbid locked[alice] and locked[bob]\n"
            )
            sp = _write(tmp, "locks.xry", spec_text)
            obs = _write(tmp, "obs.toml", LOCKS_OBS)
            tr_path = _write(
                tmp,
                "run.json",
                json.dumps({
                    "steps": [
                        {"state": {"locks": {"alice": False, "bob": False}, "busy": False}},
                        {"action": "lock(alice)", "state": {"locks": {"alice": True, "bob": False}, "busy": True}},
                        {"action": "unlock(alice)", "state": {"locks": {"alice": False, "bob": False}, "busy": False}},
                    ]
                }),
            )
            lcov = _write(
                tmp,
                "cov.info",
                f"SF:{src_py.resolve()}\nDA:2,1\nDA:4,1\nend_of_record\n",
            )
            p_att = _cli([
                "trace", "attest", "--json",
                "--lcov", str(lcov),
                "--src-root", str(tmp),
                str(sp), str(obs), str(tr_path),
            ])
            self.assertEqual(p_att.returncode, 0, p_att.stdout + p_att.stderr)
            self.assertEqual(json.loads(p_att.stdout)["status"], "ATTESTED")

            # Missing key in trace -> INVALID_TRACE (exit 5) even through trace attest
            bad_tr = _write(
                tmp,
                "bad.json",
                json.dumps({"steps": [{"state": {"locks": {"alice": False}, "busy": False}}]}),
            )
            p_bad = _cli([
                "trace", "attest", "--json",
                "--lcov", str(lcov),
                "--src-root", str(tmp),
                str(sp), str(obs), str(bad_tr),
            ])
            self.assertEqual(p_bad.returncode, 5, p_bad.stdout + p_bad.stderr)
            self.assertEqual(json.loads(p_bad.stdout)["status"], "INVALID_TRACE")


if __name__ == "__main__":
    unittest.main()

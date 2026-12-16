"""The native .xry parser supplies complete trace and conformance inputs (Issue #137 P7)."""
from contextlib import chdir
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # puts the forge modules on sys.path
import bmc_compiler as bc
import conformance
import rust_bridge
import trace_refine


class SpecIRTest(unittest.TestCase):
    def test_included_actions_maps_and_defaults(self):
        # Start the worker outside the spec directory before using a relative include base.
        rust_bridge.parse_spec_rust("var g\nsteps 1\nforbid g")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "defs.xry").write_text(
                "var g\nmap m : a | b -> bool = false\nset s : 0..1 = {1}\n"
                "action plain: true => havoc(g)\n"
                "action put(k in m): not m[k] => next.m[k]\n", encoding="utf-8")
            text = "mode bmc\nsteps 2\ninclude defs.xry\ninit g\nforbid m[b]\n"
            with chdir(root):
                spec = rust_bridge.parse_spec_rust(text, Path("."), "main.xry")
        self.assertEqual(spec.atoms, (("g", None), ("@1.0", None), ("@1.1", None),
                                      ("@2.0", None), ("@2.1", None)))
        self.assertEqual(spec.init_origins, [None] + [("default", "m", 2, "defs.xry")] * 2
                         + [("default", "s", 3, "defs.xry")] * 2)
        self.assertEqual(spec.maps[1].keys, (0, 1))
        self.assertTrue(spec.maps[1].is_set)
        self.assertEqual(spec.actions[0].frame_vars, ("@1.0", "@1.1", "@2.0", "@2.1"))
        self.assertEqual(spec.actions[1].frame_vars, ("g", "@1.1", "@2.0", "@2.1"))
        self.assertEqual(spec.action_origins["@a1.1"], ("put", "b", 5, "defs.xry", "k"))
        self.assertEqual(spec.public_names["@a1.1"], "put(b)")
        self.assertEqual(spec.forbids, [bc.LitNode(True, False, ("@1.1", None))])

    def test_fairness_and_liveness(self):
        spec = rust_bridge.parse_spec_rust(
            "mode ltl\nsteps 3\nvar x\naction flip: not x => next.x\n"
            "eventually x\nalways_eventually not x -> x\nfair flip\nstrong_fair flip\n")
        x = bc.LitNode(True, False, ("x", None))
        taken = bc.ActionTaken(True, "flip")
        self.assertEqual(spec.eventuallies, [x])
        self.assertEqual(spec.always_eventuallies, [(spec.actions[0].guard, x)])
        self.assertEqual(spec.justices, [taken])
        self.assertEqual(spec.compassions, [(spec.actions[0].guard, taken)])

    def test_trace_and_contract_readers_do_not_reparse_in_python(self):
        with mock.patch.object(bc, "parse_resolved", side_effect=AssertionError("Python parser used")):
            d = helpers.EXAMPLES / "trace_refine"
            report = trace_refine.check_traces(
                (d / "approval.xry").read_text(), (d / "obs.toml").read_text(),
                [("good.json", (d / "good.json").read_text())])
            self.assertEqual(report["status"], "CONFORMS")
            path = helpers.EXAMPLES / "conformance/booking.xry"
            spec = conformance._parse_spec(path.read_text(), path.parent, path.name)
            self.assertEqual([a.name for a in spec.actions], ["book", "cancel", "close"])

    def test_bad_ir_does_not_produce_a_spec(self):
        ir = rust_bridge._invoke_forge("spec-ir", {"spec_text": "var x\ninit x\nforbid x\nsteps 1\n"})
        for row in (["not", -1], ["and", [0]], ["unknown"]):
            with self.subTest(row=row), mock.patch.object(rust_bridge, "_invoke_forge",
                                                         return_value=dict(ir, ast_nodes=[row])):
                with self.assertRaises(rust_bridge.ToolError):
                    rust_bridge.parse_spec_rust("var x")

"""Supplemental deterministic replay of the upstream invariant on one overwrite."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path("tests").resolve()))
from test_bidict import BidictStateMachine
from bidict import bidict

machine = BidictStateMachine()
machine.bi = bidict({"a": 1, "b": 2, "c": 3})
machine.assert_values_correspond_to_keys()
machine.bi.forceput("b", 4)
machine.assert_values_correspond_to_keys()

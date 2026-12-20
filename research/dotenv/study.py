"""Standalone configuration of the frozen ordered-set replay for python-dotenv."""
import json
from pathlib import Path
import sys

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent/"ordered"))
import evaluate as study


def existing_plan(arm):
    case = dict(id=arm, purpose="strict_probe", steps=[dict(action=arm)])
    return dict(schema="xiryu-test-plan/v1", domain="protocol", check_properties=True, cases=[case])


def configure(existing):
    study.period = "e67796720403941538f826463f9fc610a431e899..4fbc6ff07215367ece731006855e732d1405992c"
    study.source = lambda path: path.startswith("src/dotenv/")
    study.tests = lambda path: path == "tests/test_parser.py"
    study.here = here
    study.plans = json.loads((here/"plans.json").read_bytes())
    if existing:
        study.here = here/"existing"
        study.methods = ["unit", "spaces", "tabbed"]
        study.plan = existing_plan


if __name__ == "__main__":
    configure(sys.argv[2:] == ["--existing"])
    study.main()

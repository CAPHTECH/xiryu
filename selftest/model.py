"""Replay observations through the checked declarative relation, without generating expectations."""
from functools import lru_cache
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "xiryu-forge"))
import conformance
import domain_tv


def compile_flow(text):
    core, decl, _, _, _ = conformance.load_declarative_conformance_spec(text, "workflow")
    return core, domain_tv.parse_semantics(decl.semantics)


@lru_cache
def relation(area):
    _, sem = compile_flow((ROOT / area / "requirements.dsl").read_text())
    return sem


def state(name, **flags):
    return {"wf_state": "st_" + name, **{"flg_" + k: v for k, v in flags.items()}}


def replay(area, initial, events):
    sem = relation(area)
    steps = {t.label: t.rel for t in sem.transitions}
    current = initial
    if not domain_tv.eval_b(sem.init, current, None):
        raise AssertionError(f"{area}: invalid initial state {current}")
    for action, after in events:
        if not domain_tv.eval_b(steps[action], current, after) or domain_tv.eval_b(sem.bad, after, None):
            raise AssertionError(f"{area}: {action}: {current} -> {after}")
        current = after

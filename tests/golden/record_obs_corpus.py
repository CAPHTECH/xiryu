#!/usr/bin/env python3
"""Record `obs_projection.golden.json`: what the Python projection (`trace_refine.load_obs` / `_project`) gives for the
specs, `obs.toml` texts and snapshots of its own tests. `xiryu-forge-rs/src/conformance/obs_tests.rs` checks the native
projection against it. Record again only while `trace_refine.py` is still the reference.

Usage: python3 tests/golden/record_obs_corpus.py
"""
from __future__ import annotations

import decimal
import io
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parents[1] / "xiryu-forge")]

import runner  # noqa: E402
import rust_bridge  # noqa: E402
import trace_refine as tr  # noqa: E402

TESTS = ["test_trace_refine", "test_trace_refine_maps", "test_conformance"]
MAX_STEPS = 12
specs: dict[int, tuple] = {}  # the specs are kept, so that an id is never reused
configs: dict[int, tuple] = {}
cases: dict[tuple, dict] = {}
parse, load, project = rust_bridge.parse_spec_rust, tr.load_obs, tr._project


def raw(v) -> str:
    """JSON text that reads back as `v`, decimals included."""
    if isinstance(v, decimal.Decimal):
        return str(v) if any(c in str(v) for c in ".E") else f"{v}e0"
    if isinstance(v, list):
        return "[" + ",".join(map(raw, v)) + "]"
    if isinstance(v, dict):
        return "{" + ",".join(f"{json.dumps(k)}:{raw(x)}" for k, x in v.items()) + "}"
    return json.dumps(v)


def parse_spec(text, base=None, name=None):
    spec = parse(text, base, name)
    specs[id(spec)] = spec, text
    return spec


def load_obs(text, spec, source="obs", naming=None, extra_keys=frozenset()):
    known = specs.get(id(spec))
    key = (known[1], text, source) if known and naming is None and not extra_keys and "include " not in known[1] else None
    try:
        obs = load(text, spec, source, naming, extra_keys)
    except tr.ObsError as e:
        if key:
            cases.setdefault(key, {"error": str(e), "steps": []})
        raise
    if key:
        cases.setdefault(key, {"error": None, "steps": []})
        configs[id(obs)] = obs, key
    return obs


def project_step(obs, now, before, ghosts, where):
    result = {}
    try:
        image, ghost, rank = project(obs, now, before, ghosts, where)
        result = {"image": image, "ghosts": ghost, "rank": rank}
        return image, ghost, rank
    except tr._StepFailure as e:
        result = {"step": [e.reason, e.detail]}
        raise
    except runner.XiryuError as e:
        result = {"error": str(e)}
        raise
    finally:
        # A test that lowers a limit records what no command line gives.
        if id(obs) in configs and result and tr.MAX_AGGREGATE_STEPS == LIMIT:
            steps = cases[configs[id(obs)][1]]["steps"]
            step = {"raw": raw(now), "prev": None if ghosts is None else raw(before), "old": ghosts, "at": where, **result}
            if step not in steps and len(steps) < MAX_STEPS:
                steps.append(step)


LIMIT = tr.MAX_AGGREGATE_STEPS


def main() -> int:
    rust_bridge.parse_spec_rust, tr.load_obs, tr._project = parse_spec, load_obs, project_step
    suite = unittest.defaultTestLoader.loadTestsFromNames(TESTS)
    unittest.TextTestRunner(stream=io.StringIO()).run(suite)
    docs = [{"spec": k[0], "obs": k[1], "source": k[2], **v} for k, v in cases.items()]
    docs.sort(key=lambda d: (d["spec"], d["obs"], d["source"]))
    for d in docs:
        d["steps"].sort(key=json.dumps)
    out = HERE / "obs_projection.golden.json"
    out.write_text(json.dumps(docs, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    print(f"{len(docs)} configurations, {sum(len(d['steps']) for d in docs)} projections -> {out.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

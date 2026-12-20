"""One parametrized function per suite, with a session-local result."""
import json
import subprocess
import sys

import pytest


def plan_test(bridge, config, driver):
    def invoke(op, *args):
        p = subprocess.run([sys.executable, str(bridge), op, str(config), *args],
                           capture_output=True, text=True)
        if p.returncode:
            pytest.fail(p.stderr or "xiryu bridge failed", pytrace=False)
        return json.loads(p.stdout)

    ids = invoke("list")
    key = pytest.StashKey()

    @pytest.mark.parametrize("case_id", ids, ids=ids)
    def test_plan(case_id, request):
        if hasattr(request.config, "workerinput"):
            pytest.fail("run xiryu plans without xdist (-n0) to preserve a single driver")
        cache = request.session.stash
        if key not in cache:
            cache[key] = None
            cache[key] = invoke("run", *driver)
        if cache[key] is None:
            pytest.skip("NOT_RUN: bridge failed")
        row = cache[key]["cases"][case_id]
        if row["status"] == "NOT_RUN":
            pytest.skip(row["message"])
        if row["status"] != "PASS":
            pytest.fail(row["message"], pytrace=False)
    return test_plan

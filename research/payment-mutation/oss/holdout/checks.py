import json
import os
import sys
from pathlib import Path
import driver
from xiryu_testing.plugin import plan_test

here = Path(__file__).resolve().parent
arm = os.environ["ARM"]
plan = ("H" if driver.fifo else "F") if arm=="R" else arm
test_dsfl = plan_test(here.parents[3]/"sdk/bridge.py",here/(plan+"-suite.json"),
                      [sys.executable,"-B",here/"driver.py"])


def test_direct():
    for case in json.loads((here/(plan+".json")).read_bytes())["cases"]:
        driver.reset()
        ref = {}
        assert not any(driver.snapshot().values())
        for step in case["steps"]:
            op = step["action"]
            driver.step(op)
            if driver.fifo:
                k = op[-1]
                if op.startswith("put_"):
                    ref.pop(k,None)
                    ref[k] = k
                    if len(ref)>2:
                        del ref[next(iter(ref))]
                elif op=="clear":
                    ref.clear()
                else:
                    assert k in ref
                expected = dict(a="a" in ref,b="b" in ref,c="c" in ref,inconsistent=False)
            else:
                if op.endswith("_pair"):
                    ref = dict(a=False,b=False)
                elif op=="mark_both":
                    ref.update(a=True,b=True)
                elif op=="mark_one":
                    ref["a"] = True
                expected = dict(a=True,b=True,ma=ref["a"],mb=ref["b"],inconsistent=False,bad_ids=False)
            assert driver.snapshot()==expected, (case["id"],op)

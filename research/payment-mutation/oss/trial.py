"""Native direct reference checks, conventional tests and SDK suite."""
import json
import sys
from pathlib import Path
from subject import KEY,Target
from xiryu_testing.plugin import plan_test

HERE=Path(__file__).resolve().parent
SUITE=HERE/KEY
test_dsfl=plan_test(HERE.parents[2]/"sdk/bridge.py",SUITE/"suite.json",[sys.executable,"-B",HERE/"subject.py"])

def test_examples():
    app=Target()
    if KEY=="tinydb":
        app.step("put_a")
        app.step("put_b")
        app.step("mark_a")
        assert app.db.get(app.q.key=="a")["marked"]
        app.step("drop_a")
        assert len(app.db)==1
        app.step("truncate")
        assert len(app.db)==0
    else:
        app.step("put_a")
        app.step("put_b")
        assert app.step("get_a")
        app.step("put_c")
        assert set(app.cache)=={"a","c"}
        app.step("clear")
        assert len(app.cache)==0

def test_direct():
    for case in json.loads((SUITE/"plan.json").read_bytes())["cases"]:
        app=Target()
        assert not any(app.snapshot().values())
        ref={}
        for step in case["steps"]:
            action=step["action"]
            k=action[-1]
            accepted=True
            if KEY=="tinydb":
                if action.startswith("put_"): ref[k]=False
                elif action=="mark_all": ref=dict.fromkeys(ref,True)
                elif action=="mark_a" and "a" in ref: ref["a"]=True
                elif action=="drop_a": ref.pop("a",None)
                elif action=="truncate": ref.clear()
                expect=dict(a="a" in ref,b="b" in ref,marked_a=ref.get("a",False),
                            marked_b=ref.get("b",False),inconsistent=False)
            else:
                if action=="clear": ref.clear()
                elif action.startswith("get_") and k not in ref: accepted=False
                else:
                    ref.pop(k,None)
                    ref[k]=None
                    if len(ref)>2: del ref[next(iter(ref))]
                expect=dict(a="a" in ref,b="b" in ref,c="c" in ref,inconsistent=False)
            assert app.step(action)==accepted, (case["id"],action)
            assert app.snapshot()==expect, (case["id"],action)

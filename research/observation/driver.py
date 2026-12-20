"""Load the copied TinyDB package before importing the shared application adapter."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [sys.argv[1], str(ROOT/"sdk/python"), str(ROOT/"research/payment-mutation/oss")]
os.environ["STUDY_PROJECT"] = "tinydb"
import tinydb
from subject import Target
from xiryu_testing import serve

assert Path(tinydb.__file__).resolve().parent == Path(sys.argv[1]).resolve()/"tinydb"


def reset():
    global app, result
    app = Target()
    result = {}


def step(action):
    global result
    if action not in ("mark_all", "drop_by_id"):
        result = {}
        app.step(action)
    else:
        keys = {doc.doc_id: doc["key"] for doc in app.db.all()}
        if action == "mark_all":
            ids = app.db.update(dict(marked=True))
        else:
            selected = [i for i, key in keys.items() if key == "a"]
            if not selected:
                return "rejected", None
            ids = app.db.remove(doc_ids=selected)
        valid = (isinstance(ids, list) and all(type(i) is int and i in keys for i in ids)
                 and len(ids) == len(set(ids)))
        returned = {keys[i] for i in ids} if valid else set()
        result = dict(invalid_ids=not valid, returned_a="a" in returned, returned_b="b" in returned)
    return "applied", None


def snapshot():
    return dict(app.snapshot(), **(result or dict(invalid_ids=False, returned_a=False, returned_b=False)))


serve(reset, step, snapshot)

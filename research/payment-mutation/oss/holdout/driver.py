import os
from xiryu_testing import serve

fifo = os.environ["STUDY_PROJECT"] == "cachetools"
if fifo:
    from cachetools import FIFOCache
else:
    from tinydb import TinyDB, Query
    from tinydb.table import Document
    from tinydb.storages import MemoryStorage


def reset():
    global db, bad, wrong
    db = FIFOCache(maxsize=2) if fifo else TinyDB(storage=MemoryStorage)
    bad = wrong = False


def step(action):
    global bad, wrong
    if fifo:
        key = action[-1]
        if action.startswith("put_"):
            db[key] = key
        elif action == "clear":
            db.clear()
        elif action.startswith("get_"):
            wrong = db[key] != key
        else:
            raise ValueError(action)
    else:
        if action.endswith("_pair"):
            items = [dict(key=k, marked=False) for k in "ab"]
            if action == "explicit_pair":
                items = [Document(d, doc_id=i) for d,i in zip(items,[7,9])]
            result = db.insert_multiple(items)
            keys = "ab"
        else:
            keys = {"mark_one":"a","mark_both":"ab","mark_none":"z"}[action]
            result = db.update_multiple([(dict(marked=True),Query().key == k) for k in keys])
        expected = [r.doc_id for r in db.all() if r["key"] in keys]
        bad = not isinstance(result,list) or sorted(result) != sorted(expected)
    return "applied", None


def snapshot():
    if fifo:
        return dict(a="a" in db,b="b" in db,c="c" in db,
                    inconsistent=wrong or db.currsize != len(db))
    rows = db.all()
    items = {r["key"]:r for r in rows}
    mismatch = len(rows)!=len(items) or len(db)!=len(rows)
    for k in "ab":
        cond = Query().key == k
        mismatch |= (db.contains(cond)!=(k in items) or db.get(cond)!=items.get(k)
                     or db.count(cond)!=int(k in items))
    state = dict(a="a" in items,b="b" in items,ma=items.get("a",{}).get("marked",False),
                 mb=items.get("b",{}).get("marked",False),inconsistent=mismatch)
    if os.environ["ARM"] != "S":
        state["bad_ids"] = bad
    return state


if __name__ == "__main__":
    serve(reset,step,snapshot)

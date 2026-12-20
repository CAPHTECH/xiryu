import os
from tinydb import TinyDB
from tinydb.storages import MemoryStorage
from tinydb.utils import LRUCache
from xiryu_testing import serve

def reset():
    global db, cache, doc, result, last
    db = TinyDB(storage=MemoryStorage)
    cache = LRUCache(capacity=3)
    doc = result = last = None

def step(action):
    global doc, result, last
    last = result = None
    if action == "insert_a":
        doc = db.insert({"marked": False})
    elif action == "mark_all":
        result = db.update({"marked": True})
    elif action == "remove_by_id":
        result = db.remove(doc_ids=[doc])
    elif action == "write_one":
        cache["a"] = 1
    elif action == "write_two":
        cache["a"] = 2
    elif action == "fetch_value":
        last = cache["a"]
    else:
        raise ValueError(action)
    return "applied", None

def snapshot():
    if os.environ["MODEL"] == "history":
        return dict(stored="a" in cache, fetched=last is not None, read_new=last == 2)
    rows = db.all()
    return dict(present=bool(rows), marked=bool(rows and rows[0]["marked"]),
                returned_a=result == [doc], malformed=result is not None and not isinstance(result,list))

if __name__ == "__main__":
    serve(reset, step, snapshot)

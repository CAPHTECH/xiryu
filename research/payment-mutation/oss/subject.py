"""Shared API calls and observations. No reads of private implementation state."""
import os

KEY=os.environ["STUDY_PROJECT"]
if KEY=="tinydb":
    from tinydb import TinyDB, Query
    from tinydb.storages import MemoryStorage

    class Target:
        def __init__(self):
            self.db=TinyDB(storage=MemoryStorage)
            self.q=Query()
        def step(self, action):
            if action in ("put_a","put_b"):
                k=action[-1]
                self.db.upsert(dict(key=k,marked=False),self.q.key==k)
            elif action=="mark_a":
                self.db.update(dict(marked=True),self.q.key=="a")
            elif action=="mark_all":
                self.db.update(dict(marked=True))
            elif action=="drop_a":
                self.db.remove(self.q.key=="a")
            elif action=="truncate":
                self.db.truncate()
            else:
                raise ValueError(action)
            return True
        def snapshot(self):
            docs=self.db.all()
            marked={r["key"] for r in self.db.search(self.q.marked==True)}
            keys={r["key"] for r in docs}
            return dict(a="a" in keys,b="b" in keys,marked_a="a" in marked,marked_b="b" in marked,
                        inconsistent=len(keys)!=len(docs) or marked!={r["key"] for r in docs if r["marked"]})
else:
    from cachetools import LRUCache

    class Target:
        def __init__(self):
            self.cache=LRUCache(maxsize=2)
            self.wrong_value=False
        def step(self, action):
            key=action[-1]
            if action.startswith("put_"):
                self.cache[key]=key
            elif action.startswith("get_"):
                try:
                    self.wrong_value=self.cache[key]!=key
                except KeyError:
                    return False
            elif action=="clear":
                self.cache.clear()
            else:
                raise ValueError(action)
            return True
        def snapshot(self):
            return dict(a="a" in self.cache,b="b" in self.cache,c="c" in self.cache,
                        inconsistent=self.wrong_value or self.cache.currsize!=len(self.cache))

if __name__=="__main__":
    from xiryu_testing import serve
    def reset():
        global app
        app=Target()
    def step(action):
        return ("applied" if app.step(action) else "rejected"),None
    serve(reset,step,lambda:app.snapshot())

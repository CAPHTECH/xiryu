from pathlib import Path
import os
import sys
from tinydb import TinyDB
from tinydb.storages import MemoryStorage
from xiryu_testing.plugin import plan_test

here = Path(__file__).resolve().parent
test_dsfl = plan_test(here.parents[3]/"sdk/bridge.py", here/(os.environ["MODEL"]+"-suite.json"),
                      [sys.executable, "-B", here/"driver.py"])

def test_update():
    db = TinyDB(storage=MemoryStorage)
    doc = db.insert({"marked": False})
    assert db.update({"marked": True}) == [doc]
    assert db.all()[0]["marked"]

def test_remove():
    db = TinyDB(storage=MemoryStorage)
    doc = db.insert({"marked": False})
    assert db.remove(doc_ids=[doc]) == [doc]
    assert not db.all()

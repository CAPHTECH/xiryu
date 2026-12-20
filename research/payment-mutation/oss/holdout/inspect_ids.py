"""After scoring, inspect the two new detections without SDK or shared driver."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from prepare import cohort

work = Path(sys.argv[1])
group = json.loads(Path("edits.json").read_bytes())["tinydb"]
src, file, _ = cohort.projects["tinydb"]
for mid in ("base","vt32","vt35","restore"):
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)/"app"
        shutil.copytree(work/src,cwd,ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        target = cwd/file
        if mid.startswith("v"):
            edit = next(e for e in group["edits"] if e["id"]==mid)
            target.write_text(cohort.amend(target.read_text(),edit))
            assert cohort.sha(target.read_bytes())==edit["sha"]
        else:
            assert cohort.sha(target.read_bytes())==group["source"]
        data = subprocess.check_output([sys.executable,"-B","-c",'''
from tinydb import Query, TinyDB
from tinydb.storages import MemoryStorage
from tinydb import table
import json
from pathlib import Path
assert Path(table.__file__).resolve()==Path("tinydb/table.py").resolve()
db = TinyDB(storage=MemoryStorage)
ids = db.insert_multiple([dict(key=k,marked=False) for k in "ab"])
result = db.update_multiple([({"marked":True}, Query().key=="a")])
print(json.dumps([ids,result,[(r.doc_id,r["marked"]) for r in db.all()]]))
'''],env=dict(os.environ,PYTHONPATH=str(cwd)),cwd=cwd)
        obs = json.loads(data)
        assert obs==[[1,2],{"vt32":[],"vt35":None}.get(mid,[1]),[[1,True],[2,False]]]
        print(mid,obs)

"""Run the original upstream tests in the target interpreter."""
import json
import os
import subprocess
import sys

p = subprocess.run([os.environ["BLIND_PYTHON"], "-I", "-B", "-c", open("suite.txt").read()],
                   capture_output=True, timeout=25)
row = json.loads(p.stdout)
if p.returncode or row["errors"] or row["skipped"] or not row["n"]:
    sys.exit(2)
if row["failed"]:
    print(json.dumps(dict(status="failed", test=row["failed"][0])))
    sys.exit(1)
if not row["ok"]:
    sys.exit(2)
print(json.dumps(dict(status="pass")))

"""Re-run the upstream-green set and controls in fresh directories."""
import sys
from pathlib import Path
work, out = sys.argv[1:]
sys.argv = ["run.py",work,out,"base-only"]
from run import trial, groups

for key, group in groups.items():
    for e in group["edits"]:
        if e["id"] in ("vt32","vt35"):
            trial(key,e)
    trial(key,dict(id=key+"-restore"))

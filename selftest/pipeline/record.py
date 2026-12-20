"""Test-only executable body installed by helpers.make_python_exe."""
import os
from pathlib import Path
import subprocess
import sys


def record(event):
    with open(os.environ["SELF_LOG"], "a", encoding="utf8") as log:
        print(event, os.getpid(), file=log)


tool = Path(sys.argv[0]).stem
args = sys.argv[1:]
mode = os.environ["SELF_MODE"]
if tool == "kernel" and args == ["--protocol"]:
    record("protocol")
    if mode == "stale":
        print("xiryu-kernel protocol 1")
        sys.exit(0)
elif tool == "kernel":
    record("begin")
    if mode == "reject":
        # Substitute an empty certificate without touching the solver's output.
        args[-1] = os.environ["SELF_EMPTY"]
else:
    record("solve")
rc = subprocess.call([os.environ["SELF_" + tool.upper()], *args])
if tool == "kernel" and args != ["--protocol"]:
    record("accept" if rc == 0 else "reject")
sys.exit(rc)

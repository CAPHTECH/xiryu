#!/usr/bin/env python3
import os
import subprocess
import sys
from pathlib import Path

p = subprocess.run([os.environ["REAL_CLI"], *sys.argv[1:]], stdout=subprocess.PIPE)
name = os.environ.get("__STRYKER_ACTIVE_MUTANT__", "base") or "base"
Path(os.environ["STATS"], name + ".json").write_bytes(p.stdout)
sys.stdout.buffer.write(p.stdout)
sys.exit(p.returncode)

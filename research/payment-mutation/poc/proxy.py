#!/usr/bin/env python3
import os
import subprocess
import sys
from pathlib import Path

p = subprocess.run([os.environ["REAL_CLI"], *sys.argv[1:]], stdout=subprocess.PIPE)
with Path(os.environ["RAW"]).open("xb") as f:
    f.write(p.stdout)
sys.stdout.buffer.write(p.stdout)
sys.exit(p.returncode)

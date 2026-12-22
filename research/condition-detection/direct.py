"""Run cases without xiryu on the revision in PYTHONPATH and print one JSON result per case."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine import run_case

if __name__ == "__main__":
    print(json.dumps({c["id"]: run_case(c) for c in json.loads(Path(sys.argv[1]).read_bytes())}, ensure_ascii=False))

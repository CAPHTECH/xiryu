"""Compatibility entry point for the original draft-2 study."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from dsfl_audit import main

if __name__ == "__main__":
    main()

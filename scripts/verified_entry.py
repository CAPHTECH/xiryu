"""Load a trusted Python adapter and record execution of the isolated target."""
import hashlib
from pathlib import Path
import runpy
import sys


def main():
    source, expected, marker = sys.argv[1:4]
    sys.argv = sys.argv[4:]
    sys.path[0] = str(Path(sys.argv[0]).resolve().parent)
    target = Path(source).resolve()

    def audit(event, args):
        if event == "exec" and Path(args[0].co_filename).resolve() == target:
            if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                raise ValueError("unexpected target contents")
            Path(marker).write_text(expected)

    sys.addaudithook(audit)
    runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    main()

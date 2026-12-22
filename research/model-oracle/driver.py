"""xiryu-stdio/v1 driver for one lockstep case. driver.py LIBRARY PROJECT_DIR CASE_ID"""
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "examples/conformance/payment")]
from lockstep import KINDS, Session
from stdio_driver import serve


def main():
    library, project, name = sys.argv[1:]
    sys.path.insert(0, project)
    import cases
    import model
    case = next(c for c in cases.CASES if c.id == name)
    now = {}

    def reset():
        now.update(session=Session(case, library, model), found={})

    def step(action):
        now["found"] = now["session"].step()
        return "applied", "; ".join(f"{k}: {v}" for k, v in now["found"].items())[:1500] or None

    def snapshot():
        return {"state": "diverged" if now["found"] else "agrees", **{k + "_diff": k in now["found"] for k in KINDS}}

    serve(reset, step, snapshot)


if __name__ == "__main__":
    main()

"""Position of the first failure of every case on the library in PYTHONPATH, as JSON.

replay.py LIBRARY PROJECT_DIR   (test_cases.py for ordinary tests, otherwise cases.py and model.py)
Ordinary tests report the line inside the test function, lockstep cases the step number.
"""
import contextlib
import io
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), sys.argv[2]]
sys.dont_write_bytecode = True


def ordinary(folder):
    import pytest

    rows = {}

    class Collect:
        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            yield
            if call.when == "call" or call.excinfo:
                row = dict(at=None)
                if call.excinfo:
                    lines = [e.lineno for e in call.excinfo.traceback if Path(str(e.path)).name == "test_cases.py"]
                    row = dict(at=lines[0] + 1 if lines else 0, detail=call.excinfo.exconly()[:700])
                rows[item.name.removeprefix("test_")] = row

    with contextlib.redirect_stdout(io.StringIO()):
        code = pytest.main(["-q", "-p", "no:cacheprovider", "--timeout", "2", "-c", "/dev/null", "--rootdir", folder,
                            str(Path(folder, "test_cases.py"))], plugins=[Collect()])
    return rows if code in (0, 1) else dict(rows, error=str(code))


def lockstep(library):
    import cases
    import model
    from lockstep import run_case

    rows = {}
    for case in cases.CASES:
        try:
            rows[case.id] = run_case(case, library, model)
        except Exception as exc:
            rows[case.id] = dict(at=0, invalid=repr(exc))
    return rows


if __name__ == "__main__":
    folder = sys.argv[2]
    rows = ordinary(folder) if Path(folder, "test_cases.py").exists() else lockstep(sys.argv[1])
    print(json.dumps(rows, ensure_ascii=False))

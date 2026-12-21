"""One deterministic public function call per fresh driver."""
import json
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root / "examples/conformance/payment"))
from stdio_driver import serve

sys.path.insert(0, str(Path.cwd() / "src"))
import humanize.number as number

assert Path(number.__file__).resolve() == Path.cwd()/"src/humanize/number.py"
probe = json.loads(Path("call.json").read_text())


def reset():
    global matches
    matches = False


def step(action):
    global matches
    assert action == "invoke"
    fn = getattr(number, probe["fn"])
    try:
        value = fn(*probe["args"])
    except (ArithmeticError, TypeError, ValueError, IndexError) as error:
        result = {"exception": type(error).__name__}
    else:
        result = {"value": value}
    Path("response.json").write_text(json.dumps(result))
    expected = probe["expected"]
    matches = type(result.get("value")) is type(expected) and result.get("value") == expected
    return "applied", None


serve(reset, step, lambda: {"matches": matches})

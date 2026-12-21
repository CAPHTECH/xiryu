"""Replay the pre-change, corrected and over-constrained editor models."""
import json
from pathlib import Path
from experiment import EDITS, revision
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
X = HERE.parents[2]/"xiryu-forge-rs/target/release/xiryu"


def check(code, message, *args):
    r = subprocess.run([X, *args], cwd=HERE, capture_output=True, text=True, timeout=30)
    text = r.stdout+r.stderr
    if code != r.returncode or message not in text:
        raise AssertionError((args, r.returncode, text))
    print(code, message)
    return r.stdout


DRIVER = shlex.join([sys.executable, "-B", str(HERE/"driver.py")])


def variant_command(tmp):
    # Only shadow editor.py. Use the same adapter and observations in both runs.
    original = "import runpy,sys; sys.path.insert(0,sys.argv[1]); runpy.run_path('driver.py',run_name='__main__')"
    return shlex.join([sys.executable, "-B", "-c", original, str(tmp)])


def replay(tmp):
    domain = ["--domain", "protocol"]
    for path in ("job.xry", "dict.xry", "ui.xry"):
        check(0, "VERIFIED", "check", path)
    for path in ("implementation.dsl", "requirement.dsl"):
        check(0, "VERIFIED", "check", *domain, path)
    check(1, "REMOVED", "diff", *domain, "implementation.dsl", "requirement.dsl")
    check(0, "at step 3", "distinguish", *domain, "implementation.dsl", "fixture/obs.toml",
          "--compare", "requirement.dsl")
    check(0, "SATISFIED", "capability", *domain, "requirement.dsl",
          "--capability", "job_start -> job_finish_and_ui_show")
    for name, code, result in [("original", 1, "VIOLATION"), ("accepted", 0, "SAFE"),
                               ("masked", 0, "SAFE"), ("blocked", 1, "BLOCKED")]:
        check(code, "Result: "+result, "compose", name+".toml")
    check(0, "MATCH", "compose", "accepted.toml", "accepted.toml")
    check(3, "INCOMPLETE", "compose", "--depth", "1", "accepted.toml")
    check(2, "column", "compose", "accepted.toml", "../../../examples/composition/system.toml")
    delta = json.loads(check(1, "CHANGED", "compose", "--json", "accepted.toml", "original.toml"))
    first = delta["delta"]["impact"]["first_divergence"]["violations"]["stale"]
    assert first["step"] == 3 and first["failed_guards"] == ["job.finish"]
    fixture = tmp/"generated"
    check(0, '"cases": 24', "test", "plan", "generate", "--compose", "accepted.toml", "--out", fixture)
    assert {p.name for p in fixture.iterdir()} == {p.name for p in (HERE/"fixture").iterdir()}
    for file in fixture.iterdir():
        assert file.read_bytes() == (HERE/"fixture"/file.name).read_bytes(), file

    # Keep the first request, public names and all observed fields identical.
    (tmp/"editor.py").write_text(revision(EDITS["M1"]))
    before = variant_command(tmp)
    after = DRIVER

    def run(driver, spec, code, reason):
        return check(code, reason, "conformance", *domain, spec, fixture/"obs.toml",
                     "--plan", fixture/"plan.json", "--cmd", driver)

    # The generated plan is bound to its model. An independent minimal pair
    # can also be replayed against the implementation description.
    for model, driver, code, result in [
            ("implementation.dsl", before, 0, "CONFORMS"),
            ("requirement.dsl", before, 1, "GUARD_FALSE"),
            ("requirement.dsl", after, 0, "CONFORMS")]:
        check(code, result, "conformance", *domain, model, fixture/"obs.toml", "--plan",
              "pair.json", "--cmd", driver)
    clean = run(after, fixture/"model.dsl", 0, "24 episode(s), 64 step(s)")
    run(before, fixture/"model.dsl", 1, "GUARD_FALSE")
    restored = run(after, fixture/"model.dsl", 0, "CONFORMS")
    assert clean == restored
    # A rejected callback writing unexpected text used to look like no display.
    invalid = revision(('if token != self.active or self.requests[token] != self.version:',
                        'if token != self.active or self.requests[token] != self.version:\n'
                        '            self.display = "other"'))
    (tmp/"editor.py").write_text(invalid)
    check(1, "IMPLEMENTATION_ERROR", "conformance", *domain, "requirement.dsl",
          fixture/"obs.toml", "--plan", "pair.json", "--cmd", before)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("evidence checks require Python assertions; disable -O")
    with tempfile.TemporaryDirectory() as folder:
        replay(Path(folder))

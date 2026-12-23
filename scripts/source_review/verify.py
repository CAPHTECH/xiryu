"""Opt-in six-language regression suite, run with the pinned grammar pack."""
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
EX = ROOT / "research/observation/outbox"
CLI = ROOT / "scripts/dsfl_source.py"


class Languages(unittest.TestCase):
    def scan(self, path, *args, exit_code=3):
        p = subprocess.run([sys.executable, "-B", CLI, "--source", path, "--domain", "protocol",
                            *args, EX/"initial.dsl", EX/"initial.toml"], cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, exit_code, p.stdout+p.stderr)
        if exit_code == 2:
            self.assertEqual(p.stdout, "")
            self.assertNotIn("Traceback", p.stderr)
            return p.stderr
        report = json.loads(p.stdout)
        self.assertEqual(report["schema"], "xiryu-source-review/v1")
        return report

    def test_order_review(self):
        files = {"ts": "typescript", "rs": "rust", "swift": "swift", "go": "go", "kt": "kotlin",
                 "py": "python"}
        for ext, lang in files.items():
            with self.subTest(language=lang):
                path = EX/"service.py" if ext == "py" else EX/"languages"/("orders."+ext)
                report = self.scan(path)
                self.assertEqual(report["language"], lang)
                submit, *others = report["operations"]
                self.assertEqual(submit["action"], "submit")
                self.assertNotIn("missing_action", submit)
                self.assertEqual([s["candidates"][0]["review"] for s in submit["signals"][-2:]],
                                 ["declare_state", "observe_hidden"])
                for signal, key in zip(submit["signals"][-2:], ("queued", "receipt")):
                    candidate, = signal["candidates"]
                    self.assertEqual(candidate["mapping_example"], {key: "$."+key})
                    self.assertIn("outbox" if key == "queued" else "order",
                                  path.read_text().splitlines()[signal["lines"][0]-1])
                if ext != "py":
                    cancel, = others
                    self.assertEqual(cancel["missing_action"]["name"], "cancel")
                    self.assertEqual(cancel["signals"][0]["kind"], "write")

    def test_rank_with_shared_python_driver(self):
        # Test the language adapter -> scoring boundary on identical behavior.
        # The five non-Python fixtures are parsed, never used as executables.
        driver = shlex.join([sys.executable, "-B", str(EX/"service.py")])
        expected = json.loads((EX/"ranking.json").read_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run([ROOT/"xiryu-forge-rs/target/release/xiryu", "conformance",
                            "--domain", "protocol", EX/"model.dsl", EX/"obs.toml", "--cmd", driver,
                            "--pbt", root/"sample", "--pbt-strategy", "coverage", "--episodes", "3",
                            "--depth", "4", "--seed", "7"], capture_output=True, timeout=60, check=True)
            for ext in ("ts", "rs", "kt", "go", "swift"):
                with self.subTest(extension=ext):
                    args = [ROOT/"xiryu-forge-rs/target/release/xiryu", "test", "rank", "--domain", "protocol",
                            "--source", EX/"languages"/("orders."+ext), "--req", EX/"required.txt",
                            "--cmd", driver, "--pbt-plan", root/"sample/plan.json", "--out", root/ext,
                            EX/"model.dsl", EX/"obs.toml"]
                    for label, mode in dict(saved="unsaved", message="missing_message",
                                            receipt="missing_receipt", both="both", retry="lost_on_retry").items():
                        args.extend(["--variant", label, driver+" "+mode])
                    p = subprocess.run(args, capture_output=True, text=True, timeout=90,
                                       env={**os.environ, "XIRYU_PYTHON": sys.executable})
                    self.assertEqual(p.returncode, 3, p.stdout+p.stderr)
                    report = json.loads(p.stdout)
                    for key in ("ranking", "baseline_detected", "additional_detected", "comparable"):
                        self.assertEqual(report[key], expected[key])
                    self.assertEqual(report["deferred"], [dict(symbol="Orders.cancel", reason="missing_action")])

    def test_scope_and_selector(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp)/"sample.ts"
            f.write_text("""class A {
  send() {
    // fake.push(5)
    const f = () => { other.push(1); return 2 }
    this.outbox.push(7)
  }
  snapshot() { return {queued: this.outbox.length} }
}
class B {
  snapshot() { return {wrong: this.outbox.length} }
}
""")
            op, = self.scan(f, "--operation", "A.send=submit")["operations"]
            sig, = op["signals"]
            self.assertEqual(sig["lines"], [5])
            self.assertEqual([c["field"] for c in sig["candidates"]], ["queued"])

    def test_parse_errors_do_not_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            for ext in ("ts", "rs", "go", "swift", "kt"):
                with self.subTest(extension=ext):
                    f = Path(tmp)/("invalid."+ext)
                    f.write_text("} } }\n")
                    self.assertIn("parse error", self.scan(f, exit_code=2))

    def test_expression_bodies(self):
        with tempfile.TemporaryDirectory() as tmp:
            for ext, code in [("ts", "const submit = (x: number) => x"),
                              ("kt", "fun submit(x: Int) = x"),
                              ("swift", "func submit(_ x: Int) -> Int { x }"),
                              ("rs", "fn submit(x: i32) -> i32 { x }")]:
                with self.subTest(extension=ext):
                    f = Path(tmp)/("expr."+ext)
                    f.write_text(code+"\n")
                    op, = self.scan(f)["operations"]
                    signal, = op["signals"]
                    self.assertEqual((signal["kind"], signal["target"]), ("return", "x"))


if __name__ == "__main__":
    unittest.main()

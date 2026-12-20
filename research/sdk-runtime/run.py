"""Rebuild real SDK payment applications in a temporary tree. Run from a prepared Linux checkout."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CLI = ROOT/"xiryu-forge-rs/target/release/xiryu"
SDK = ROOT/"sdk"
PAY = ROOT/"examples/conformance/payment"
# Only edit the application guard and state update.
SUBJECTS = {
    "python": (PAY/"payment.py", 'st["auth_retries"] < limit', 'st["auth_retries"] += 1'),
    "typescript": (PAY/"service.mjs", "retries < limit", "retries++"),
    "rust": (SDK/"rust/src/bin/payment.rs", "self.retries < self.limit", "self.retries += 1"),
    "go": (SDK/"go/cmd/payment/main.go", "p.retries < p.limit", "p.retries++"),
    "kotlin": (SDK/"kotlin/src/test/kotlin/PaymentDriver.kt", "retries < limit", "retries++"),
    "swift": (SDK/"swift/Sources/PaymentDriver/Payment.swift", "current.auth_retries < limit",
              "current.auth_retries += 1"),
}


def build(lang, root, src, content):
    directory = root/"sdk"/lang
    def run(*cmd):
        subprocess.run(cmd, cwd=directory, stdout=sys.stderr, timeout=240, check=True)

    target = root/src.relative_to(ROOT)
    if lang == "typescript":
        target = target.with_suffix(".mts")
        content = content.replace("step(action)", "step(action: string)").replace(
            "let state, risk, authorized, retries;", "let state: string, risk: boolean, authorized: boolean, retries: number;")
    target.write_text(content)
    if lang == "python":
        argv = [sys.executable, "-B", directory/"payment_driver.py"]
    elif lang == "typescript":
        run(SDK/"typescript/node_modules/.bin/tsc", "--strict", "--module", "NodeNext", "--target", "es2022", target)
        argv = ["node", directory/"driver.mjs"]
    elif lang == "rust":
        run("cargo", "build", "--offline", "--locked", "--bin", "payment")
        argv = [directory/"target/debug/payment"]
    elif lang == "go":
        run("go", "build", "-buildvcs=false", "-o", directory/"payment", "./cmd/payment")
        argv = [directory/"payment"]
    elif lang == "kotlin":
        run("gradle", "--offline", "--max-workers=3", "paymentClasspath")
        argv = ["java", "-cp", (directory/"classpath").read_text(), "PaymentDriverKt"]
    else:
        run("swift", "build", "--product", "PaymentDriver", "-j", "4")
        argv = [directory/".build/debug/PaymentDriver"]
    assert target.read_text() == content
    return shlex.join(map(str, argv)), hashlib.sha256(target.read_bytes()).hexdigest()


def execute(lang):
    src, guard, effect = SUBJECTS[lang]
    original = src.read_text()
    assert original.count(guard) == original.count(effect) == 1
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        directory = root/"sdk"/lang
        shutil.copytree(SDK/lang, directory, ignore=shutil.ignore_patterns(
            "node_modules", ".build", ".gradle", "target", "__pycache__", "build"))
        for d in (SDK/"contracts", PAY):
            shutil.copytree(d, root/d.relative_to(ROOT))
        if lang == "kotlin":
            with (directory/"build.gradle.kts").open("a") as f:
                f.write('\ntasks.register("paymentClasspath") { dependsOn("testClasses"); '
                        'doLast { file("classpath").writeText(sourceSets["test"].runtimeClasspath.asPath) } }\n')
        if lang == "typescript":
            shutil.copytree(SDK/lang/"dist", directory/"dist", dirs_exist_ok=True)
        def drive(command, *options):
            start = time.perf_counter()
            p = subprocess.run([CLI, "conformance", "--domain", "workflow", HERE/"retry.dsl",
                                ROOT/"examples/api/payment_diff_obs.toml", "--json", "--cmd", command,
                                *options], capture_output=True, timeout=60)
            if p.returncode not in (0, 1):
                raise RuntimeError(p.stderr or p.stdout[:500])
            return json.loads(p.stdout), round(1000*(time.perf_counter()-start), 2)

        variants = [("original", original), ("boundary", original.replace(guard, guard.replace("<", "<="))),
                    ("no_update", original.replace(effect, effect.replace("+= 1", "+= 0").replace("++", " += 0"))),
                    ("restored", original)]
        results = {}
        for label, content in variants:
            start = time.perf_counter()
            cmd, sha = build(lang, root, src, content)
            build_ms = round(1000*(time.perf_counter()-start), 2)
            if label == "original":
                clean, generation_ms = drive(cmd, "--pbt", root/"sample", "--seed", "7",
                                              "--pbt-strategy", "coverage", "--episodes", "8", "--depth", "12")
                assert clean["status"] == "CONFORMS"
            durations = []
            expected = {"boundary": "GUARD_FALSE", "no_update": "EFFECT_MISMATCH"}.get(label)
            for i in range(3):
                doc, elapsed = drive(cmd, "--plan", root/"sample/plan.json")
                durations.append(elapsed)
                assert doc["plan"]["sha256"] == clean["plan"]["sha256"]
                v = doc["violation"]
                if expected:
                    assert doc["status"] == "CONFORMANCE_VIOLATED" and v["reason_code"] == expected, v
                    assert v["log"][-1]["action"] == "retry_gateway_timeout"
                else:
                    assert doc["status"] == "CONFORMS"
                if i:
                    assert v == previous
                previous = v
            results[label] = dict(sha256=sha, build_ms=build_ms, runs_ms=durations,
                                  median_ms=statistics.median(durations), reason=expected, steps=doc["stats"]["steps"],
                                  episode=v and v["episode"], step=v and v["step"])
        assert results["original"]["sha256"] == results["restored"]["sha256"]
        assert len({v["sha256"] for v in results.values()}) == 3
        assert src.read_text() == original
        return dict(language=lang, plan=clean["plan"]["sha256"], generation_ms=generation_ms, results=results)


if __name__ == "__main__":
    assert __debug__
    for var in ("CARGO_TARGET_DIR", "XIRYU_SUITE", "PAYMENT_LIMIT"):
        os.environ.pop(var, None)
    for language in sys.argv[1:] or SUBJECTS:
        print(json.dumps(execute(language)), flush=True)

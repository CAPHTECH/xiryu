"""Smoke checks for the other SDKs, without an external mutation engine."""

import hashlib
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
from pathlib import Path

lang = sys.argv[1]
dest = Path(sys.argv[2]).resolve() / lang
dest.mkdir(parents=True, exist_ok=False)
cli = Path.cwd() / "xiryu-forge-rs/target/release/xiryu"
file, guard, update, empty, cmd = {
    "go": (
        "cmd/payment/main.go",
        "p.retries < p.limit",
        "p.retries++",
        "_ = p.retries",
        ["go", "test", "-v", "-count=1", "."],
    ),
    "swift": (
        "Sources/PaymentDriver/Payment.swift",
        "current.auth_retries < limit",
        "current.auth_retries += 1",
        "break",
        ["swift", "test", "-j", "4"],
    ),
    "kotlin": (
        "src/test/kotlin/PaymentDriver.kt",
        "retries < limit",
        "retries++",
        "Unit",
        ["gradle", "--offline", "--console=plain", "--max-workers=4", "test"],
    ),
}[lang]
with tempfile.TemporaryDirectory() as td:
    w = Path(td)
    sp.run(
        [
            "git",
            "archive",
            "HEAD",
            "sdk",
            "examples/api",
            "examples/conformance/payment",
            "-o",
            w / "a.tar",
        ],
        check=True,
    )
    sp.run(["tar", "xf", "a.tar"], cwd=w, check=True)
    proxy = w / "proxy"
    shutil.copy(Path(__file__).with_name("proxy.py"), proxy)
    proxy.chmod(0o755)
    cwd = w / "sdk" / lang
    target = cwd / file
    base = target.read_text()
    assert base.count(guard) == base.count(update) == 1
    changes = {
        "original": base,
        "M1": base.replace(guard, guard.replace("<", "<=")),
        "M3": base.replace(guard, "true"),
        "M4": base.replace(update, empty),
        "restored": base,
    }
    for key, text in changes.items():
        target.write_text(text)
        path = dest / (key + ".json")
        env = dict(
            os.environ, XIRYU_BIN=str(proxy), REAL_CLI=str(cli), RAW=str(path), PAYMENT_LIMIT="2"
        )
        env.pop("XIRYU_SUITE", None)
        p = sp.run(cmd, cwd=cwd, env=env, stdout=sp.PIPE, stderr=sp.STDOUT, timeout=180)
        (dest / (key + ".log")).write_bytes(p.stdout)
        r = json.loads(path.read_bytes())
        expected = {"M1": "GUARD_FALSE", "M3": "GUARD_FALSE", "M4": "EFFECT_MISMATCH"}.get(key)
        actual = (r.get("violation") or {}).get("reason_code")
        print(
            lang,
            key,
            hashlib.sha256(text.encode()).hexdigest(),
            p.returncode,
            r["status"],
            actual,
            flush=True,
        )
        assert expected == actual and bool(p.returncode) == bool(expected)
        assert r["status"] == ("CONFORMANCE_VIOLATED" if expected else "CONFORMS")

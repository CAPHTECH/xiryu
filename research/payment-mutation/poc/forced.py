"""mutmut 3.10.0 diagnostic only. Use the instrumented tree, never the checkout."""

import json
import os
import shutil
import subprocess as sp
import sys
from pathlib import Path

work = Path(sys.argv[1]).resolve()
dest = Path(sys.argv[2]).resolve()
dest.mkdir(parents=True, exist_ok=False)
code = (work / "examples/conformance/payment/payment.py").read_text()
sdk = work / "sdk/python"
here = Path(__file__).resolve().parent
shutil.copy(here / "unit.py", sdk / "test_unit.py")
proxy = work / "spy"
shutil.copy(here / "proxy.py", proxy)
proxy.chmod(0o755)
rows = []
for i in ["base", *range(70, 81), "restored"]:
    key = f"payment.x_payment__mutmut_{i}" if isinstance(i, int) else ""
    if key:
        body = code.split("def " + key.split(".")[1] + "(")[1].split("return reset, step, st.copy")[0]
        (line,) = [l.strip() for l in body.splitlines() if "limit:" in l and "st[" in l]
        (dest / f"{i}.txt").write_text(line)
    for arm in ("U", "D", "UD", "Uplus", "UplusD"):
        tag = f"{i}-{arm}"
        raw = dest / (tag + ".json")
        env = dict(
            os.environ,
            XIRYU_BIN=str(proxy),
            RAW=str(raw),
            REAL_CLI=str(Path.cwd() / "xiryu-forge-rs/target/release/xiryu"),
            MUTANT_UNDER_TEST=key,
            PAYMENT_LIMIT="2",
        )
        for name in ["STRONG", "RESET_TEST", "XIRYU_SUITE"]:
            env.pop(name, None)
        if "plus" in arm:
            env["STRONG"] = "1"
        files = ["test_unit.py"] * ("U" in arm) + ["test_payment.py"] * ("D" in arm)
        p = sp.run(
            [sys.executable, "-B", "-m", "pytest", "-q", *files],
            cwd=sdk,
            env=env,
            stdout=sp.PIPE,
            stderr=sp.STDOUT,
            timeout=45,
        )
        (dest / (tag + ".log")).write_bytes(p.stdout)
        if not key:
            assert not p.returncode
        assert raw.exists() == ("D" in arm)
        result = json.loads(raw.read_bytes()) if raw.exists() and raw.stat().st_size else {}
        rows.append(
            [
                i,
                arm,
                p.returncode,
                result.get("status"),
                (result.get("violation") or {}).get("reason_code"),
            ]
        )
    (dest / "rows.json").write_text(json.dumps(rows, indent=2))

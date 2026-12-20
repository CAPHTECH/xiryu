"""One isolated tree per language. Run from a built checkout, not under python -O."""

import difflib
import hashlib
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

here = Path(__file__).resolve().parent
root = Path.cwd()
cli = root / "xiryu-forge-rs/target/release/xiryu"
lang = sys.argv[1]
out = Path(sys.argv[2]).resolve() / lang
out.mkdir(parents=True, exist_ok=False)
work = Path(tempfile.mkdtemp(prefix="payment-"))
print(work, flush=True)
sp.run(
    [
        "git",
        "archive",
        "HEAD",
        "sdk",
        "examples/api",
        "examples/conformance/payment",
        "-o",
        work / "source.tar",
    ],
    check=True,
)
sp.run(["tar", "xf", "source.tar"], cwd=work, check=True)
sdk = work / "sdk" / lang
pay = work / "examples/conformance/payment"
proxy = work / "proxy"
shutil.copy(here / "proxy.py", proxy)
proxy.chmod(0o755)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def write(path, obj):
    path.write_text(json.dumps(obj, indent=2) + "\n")


plan = json.loads((pay / "plan.json").read_bytes())
extra = [
    dict(id=key, purpose="probe", steps=[dict(action="submit_payment"), dict(action=act)])
    for key, act in [("early_retry", "retry_gateway_timeout"), ("duplicate_submit", "submit_payment")]
]
write(pay / "plus.json", dict(plan, cases=plan["cases"] + extra))
cfg = work / "sdk/contracts/payment.json"
plus = cfg.with_name("plus.json")
write(plus, dict(json.loads(cfg.read_bytes()), plan="../../examples/conformance/payment/plus.json"))
if lang == "python":
    source = pay / "payment.py"
    shutil.copy(here / "unit.py", sdk / "test_unit.py")
    base = source.read_text()
    marker = "    def step(act):"
    trace = """\n        with open(__import__("os").environ["TRACE"],"a") as f: print("TOKEN", __import__("os").getpid(),act,file=f)"""
    guard = 'st["auth_retries"] < limit'
    mutations = [
        (guard, guard.replace("<", "<=")),
        (guard, guard + " - 1"),
        (" and " + guard, ""),
        ('st["auth_retries"] += 1', "pass"),
        ('st["state"] = "gateway_retry"', "pass"),
        (
            'and s == "gateway_retry" and ' + guard,
            'and s in ("fraud_screening","gateway_retry") and ' + guard,
        ),
        ('"auth_retries": 0', '"auth_retries": old'),
        ('and s == "received"', 'and s in ("received","fraud_screening")'),
    ]

    # One reset mutation: omit the counter assignment on subsequent resets.
    def mutate(s, i):
        if i == 7:
            s = s.replace("st.clear()", 'old = st.get("auth_retries", 0)\n        st.clear()')
        return s

    def cmd(u, d):
        return (
            [sys.executable, "-B", "-m", "pytest", "-q", "-s"]
            + ["test_unit.py"] * u
            + ["test_payment.py"] * d
        )
elif lang == "typescript":
    (sdk / "node_modules").symlink_to(root / "sdk/typescript/node_modules", target_is_directory=True)
    shutil.copy(here / "unit.mjs", sdk / "unit.vitest.test.mjs")
    source = pay / "service.mts"
    base = (
        (pay / "service.mjs")
        .read_text()
        .replace(
            "let state, risk, authorized, retries;",
            "let state: string, risk: boolean, authorized: boolean, retries: number;",
        )
        .replace("step(action)", "step(action: string)")
    )
    (pay / "service.mjs").unlink()
    marker = "    step(action: string) {"
    base = 'import {appendFileSync} from "node:fs";\n' + base
    trace = '\n      appendFileSync(process.env.TRACE!, "TOKEN "+process.pid+" "+action+"\\n");'
    guard = "retries < limit"
    mutations = [
        (guard, "retries <= limit"),
        (guard, guard + " - 1"),
        (" && " + guard, ""),
        ("retries++;", "{}"),
        ('state = "gateway_retry";', ";"),
        (
            'if (action !== "dispatch_async_checks")',
            'if (action === "retry_gateway_timeout") {retries++; break;}\n          if (action !== "dispatch_async_checks")',
        ),
        ("retries = 0;", "retries ??= 0;"),
        (
            'case "fraud_screening":',
            'case "fraud_screening":\n          if (action === "submit_payment") break;',
        ),
    ]

    def cmd(u, d):
        return (
            ["node_modules/.bin/vitest", "run", "--no-file-parallelism", "--reporter=verbose"]
            + ["unit.vitest.test.mjs"] * u
            + ["payment.vitest.test.mjs"] * d
        )

    sp.run(["node_modules/.bin/tsc"], cwd=sdk, check=True)
    write(
        sdk / "app.json",
        dict(
            compilerOptions=dict(
                target="ES2022",
                module="Node16",
                strict=True,
                types=["node"],
                skipLibCheck=True,
                noEmitOnError=True,
            ),
            files=[str(source)],
        ),
    )
else:
    source = sdk / "src/bin/payment.rs"
    base = source.read_text() + (here / "unit.rs").read_text()
    marker = "    fn step(&mut self, action: &str) -> bool {"
    trace = """\n        use std::io::Write;
        let mut log = std::fs::OpenOptions::new().append(true).create(true).open(std::env::var("TRACE").unwrap()).unwrap();
        writeln!(log, "TOKEN {} {}", std::process::id(),action).unwrap();"""
    guard = "self.retries < self.limit"
    mutations = [
        (guard, "self.retries <= self.limit"),
        (guard, "self.retries + 1 < self.limit"),
        (" if " + guard, ""),
        ("self.retries += 1", "()"),
        ('self.phase = "gateway_retry"', "()"),
        (
            '("gateway_retry", "retry_gateway_timeout")',
            '("gateway_retry" | "fraud_screening", "retry_gateway_timeout")',
        ),
        ("self.retries = 0;", ""),
        ('("received", "submit_payment")', '("received" | "fraud_screening", "submit_payment")'),
    ]

    def cmd(u, d):
        return (
            ["cargo", "test", "--locked", "--offline", "--no-fail-fast"]
            + ["--bin", "payment"] * u
            + ["--test", "payment"] * d
            + ["--", "--nocapture"]
        )


write(
    out / "manifest.json",
    dict(
        commit=sp.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        cli=sha(cli.read_bytes()),
        plan=sha((pay / "plan.json").read_bytes()),
        source=str(source.relative_to(work)),
        mutations=mutations,
    ),
)
(out / "base.txt").write_text(base)
rows = []
for i in range(10):
    phase = "original" if not i else "restored" if i == 9 else f"M{i}"
    target = base
    if 1 <= i <= 8:
        a, b = mutations[i - 1]
        assert base.count(a) == 1, a
        if lang == "python":
            target = mutate(target, i)
        target = target.replace(a, b)
        (out / (phase + ".diff")).write_text(
            "".join(difflib.unified_diff(base.splitlines(True), target.splitlines(True)))
        )
    token = sha(target.encode())
    source.write_text(target.replace(marker, marker + trace.replace("TOKEN", token)))
    build = time.monotonic()
    if lang == "typescript":
        sp.run(["node_modules/.bin/tsc", "-p", "app.json"], cwd=sdk, check=True)
    if lang == "rust":
        sp.run(["cargo", "build", "--locked", "--offline", "--bin", "payment"], cwd=sdk, check=True)
    build = time.monotonic() - build
    artifact = {
        "python": source,
        "typescript": pay / "service.mjs",
        "rust": sdk / "target/debug/payment",
    }[lang]
    for arm in ["U", "D", "UD", "Uplus", "UplusD", "Ureset", "UresetD", "Dplus"]:
        u, d = "U" in arm, "D" in arm
        path = out / (phase + "-" + arm)
        path.mkdir()
        env = dict(
            os.environ,
            REAL_CLI=str(cli),
            XIRYU_BIN=str(proxy),
            XIRYU_SUITE=str(plus if arm == "Dplus" else cfg),
            TRACE=str(path / "trace"),
            RAW=str(path / "cli.json"),
            PYTHONDONTWRITEBYTECODE="1",
            PAYMENT_LIMIT="2",
        )
        env.pop("STRONG", None)
        env.pop("RESET_TEST", None)
        if arm.startswith(("Uplus", "Ureset")):
            env["STRONG"] = "1"
        if arm.startswith("Ureset"):
            env["RESET_TEST"] = "1"
        t = time.monotonic()
        p = sp.run(cmd(u, d), cwd=sdk, env=env, stdout=sp.PIPE, stderr=sp.STDOUT, text=True, timeout=80)
        elapsed = time.monotonic() - t
        (path / "runner.log").write_text(p.stdout)
        lines = (path / "trace").read_text().splitlines()
        assert lines and all(x.split()[0] == token for x in lines)
        assert len(set(x.split()[1] for x in lines)) == int(u) + int(d)
        result = dict(
            phase=phase,
            arm=arm,
            sha=token,
            file_sha=sha(source.read_bytes()),
            artifact_sha=sha(artifact.read_bytes()),
            exit=p.returncode,
            seconds=round(elapsed, 3),
            build_once_s=round(build, 3),
            command=cmd(u, d),
        )
        if d:
            report = json.loads((path / "cli.json").read_bytes())
            assert report["status"] in ["CONFORMS", "CONFORMANCE_VIOLATED"], report["status"]
            result.update(
                cli=report["status"], cases={r["id"]: r["status"] for r in report["plan"]["results"]}
            )
            v = report.get("violation")
            if v:
                result.update(
                    reason=v["reason_code"],
                    step=v["step"],
                    case=report["plan"]["results"][v["episode"]]["id"]
                    if v["episode"] is not None
                    else None,
                )
            if not u:
                assert bool(p.returncode) == bool(v)
        if phase in ["original", "restored"]:
            assert p.returncode == 0
        if u and not d and p.returncode:
            assert {
                "python": "FAILED test_unit.py::test_unit - ",
                "typescript": "AssertionError",
                "rust": "assertion",
            }[lang] in p.stdout
        if u and d:
            prior = {r["arm"]: r for r in rows if r["phase"] == phase}
            assert bool(p.returncode) == bool(prior[arm[:-1]]["exit"] or prior["D"]["exit"])
            assert result["cases"] == prior["D"]["cases"]
        rows.append(result)
        write(out / "runs.json", rows)
        print(phase, arm, p.returncode, result.get("reason"), flush=True)
source.write_text(base)
assert sha(source.read_bytes()) == rows[0]["sha"] == rows[-1]["sha"]

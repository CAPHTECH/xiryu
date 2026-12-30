"""Optional live bridge check for xiryu 0.15.0 and codegraphen 0.20.0 (#479)."""
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "xiryu-forge-rs/target/release/xiryu"
MANIFEST = """schema = "xiryu-contract/v1"
name = "payment"
[[contract]]
name = "retry"
spec = "payment_v2_design.dsl"
domain = "workflow"
code_refs = ["payment.py#payment"]
"""
DRIVER = """
[contract.conformance]
cmd = [EXECUTABLE, "-B", "payment.py", "2"]
obs = "payment_diff_obs.toml"
plan = "plan.json"
""".replace("EXECUTABLE", json.dumps(sys.executable, ensure_ascii=False))
MISSING = {"exit_code", "grounding", "conformance_status", "shared_frontend",
           "assumptions", "stages"}


def run(repo, *args, expected=0):
    result = subprocess.run(args, cwd=repo, capture_output=True, text=True, encoding="utf8")
    assert result.returncode == expected, result
    return result


def prepare(repo, model_only=False):
    repo.mkdir()
    for src in ("api/payment_v2_design.dsl", "api/payment_diff_obs.toml",
                "conformance/payment/plan.json", "conformance/payment/payment.py",
                "conformance/payment/stdio_driver.py"):
        shutil.copy(ROOT / "examples" / src, repo)
    (repo / "xiryu-contract.toml").write_text(MANIFEST + ("" if model_only else DRIVER),
                                              encoding="utf8")


def edit(file, before, after):
    source = file.read_text(encoding="utf8")
    assert source.count(before) == 1
    file.write_text(source.replace(before, after), encoding="utf8")


def contract(repo, case, output):
    expected = {"model": 0, "success": 0, "mismatch": 1, "denied": 2}[case]
    flags = ["--allow-exec"] if case in ("success", "mismatch") else []
    assert not output.exists()
    proc = run(repo, CLI, "contract", "check", *flags, "--json", "--evidence-out",
               output, expected=expected)
    if case == "denied":
        assert "--allow-exec" in proc.stderr and not output.exists()
        print(json.dumps(dict(case=case, exit=expected, envelope=False, ingested=False)))
        return
    report = json.loads(proc.stdout)
    envelope = json.loads(output.read_text(encoding="utf8"))
    assert envelope["schema"] == "xiryu-contract-evidence/v1"
    record, = envelope["records"]
    checks = [(item["check"], item["status"]) for item in report["contracts"][0]["checks"]]
    status = "FAIL" if case == "mismatch" else "PASS"
    expected_checks = [("check", "VERIFIED")]
    if case != "model":
        expected_checks.append(("conformance", status))
    assert checks == expected_checks
    assert record["status"] == report["result"] == status and record["exit_code"] == expected
    assert record["conformance_status"] == (None if case == "model" else status)
    assert record["grounding"]["runtime_grounding"] == ("conformance" if case == "success" else "none")
    return record


def ingest(repo, case, output, db, record):
    run(repo, "codegraphen", "sync", ".", "--db", db)
    run(repo, "codegraphen", "evidence", "--action", "ingest", "--format", "xiryu",
        "--path", output, "--db", db)
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
    try:
        (review, raw), = conn.execute("SELECT review_status, witness_json FROM hg_evidence")
    finally:
        conn.close()
    witness = json.loads(raw)
    evidence = record["evidence"]
    assert review == witness["review_status"] == "unreviewed"
    assert witness["matched_ref"]["symbol"] == "payment"
    assert witness["status"] == ("VIOLATION" if case == "mismatch" else "VERIFIED")
    for field in ("schema", "surface", "spec_sha256", "scope_kind", "bound_steps", "kernel_certified"):
        assert witness[field] == evidence[field], field
    assert (witness["scope_kind"], witness["kernel_certified"]) == ("unbounded_proof", True)
    assert evidence["assumptions"] and evidence["stages"] and evidence["shared_frontend"]
    assert MISSING <= record.keys() | evidence.keys() and MISSING.isdisjoint(witness)
    print(json.dumps(dict(case=case, exit=record["exit_code"], contract=record["status"],
                          conformance=record["conformance_status"], grounding=record["grounding"],
                          assumptions=evidence["assumptions"], stored_status=witness["status"],
                          stored_fields=sorted(witness), absent=sorted(MISSING), review=review)))
    return witness


def drift(repo, db, change, expected, code):
    file, before, after = change
    edit(repo / file, before, after)
    run(repo, "codegraphen", "sync", ".", "--db", db)
    impact = run(repo, "codegraphen", "diff-impact", "--git-diff", "HEAD", "--json", "--db", db)
    warnings = json.loads(impact.stdout)["obstructions"]
    kinds = [obj["obstruction_type"] for obj in warnings]
    assert kinds == [expected] and warnings[0]["provenance"]["review_status"] == "unreviewed", warnings
    # Recheck current behavior separately, without replacing the baseline in the graph.
    result = run(repo, CLI, "contract", "check", "--json", "--allow-exec", expected=code)
    checks = json.loads(result.stdout)["contracts"][0]["checks"]
    assert checks[0]["status"] == "VERIFIED"
    assert checks[1]["check"] == "conformance" and checks[1]["exit_code"] == code
    assert checks[1]["status"] == ("PASS" if code == 0 else "FAIL")
    print(json.dumps(dict(file=file, before=before, after=after, warnings=kinds,
                          conformance=checks[1]["status"], exit=code)))


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run without -O (checks use assert)")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for program in (CLI, "codegraphen"):
            print(run(root, program, "--version").stdout.strip())
        for case in ("model", "success", "mismatch", "denied"):
            repo = root / case
            prepare(repo, model_only=case == "model")
            if case == "mismatch":
                edit(repo / "payment.py", "< limit:", "< 1:")
            output = root / (case + ".json")
            record = contract(repo, case, output)
            if record:
                witness = ingest(repo, case, output, root / (case + ".db"), record)
                if case == "model":
                    model = witness
                if case == "success":
                    assert witness == model, "Compare what distinguishes runtime success from model only"
        for name, mutation, warning, code in [
            ("spec", ("payment_v2_design.dsl", "auth_retries < 2", "auth_retries < 1"),
             "custom:stale_verification_evidence", 1),
            ("code", ("payment.py", "< limit:", "< 1:"), "custom:asymmetric_contract_drift", 1),
            ("refactor", ("payment.py", "< limit:", "< (limit):"), "custom:asymmetric_contract_drift", 0),
        ]:
            repo = root / name
            prepare(repo)
            run(repo, "git", "init", "-q")
            run(repo, "git", "add", ".")
            run(repo, "git", "-c", "user.name=xiryu", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
            db = root / (name + ".db")
            run(repo, "codegraphen", "sync", ".", "--db", db)
            run(repo, "codegraphen", "evidence", "--action", "ingest", "--format", "xiryu",
                "--path", root / "success.json", "--db", db)
            drift(repo, db, mutation, warning, code)

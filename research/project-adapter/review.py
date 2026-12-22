"""Design checks only. No inventory parser, target or language server."""
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path

from check import CLI, ROOT, invoke

ARGS = ROOT / "scripts/api_audit/arguments.dsl"
EVIDENCE = ROOT / "scripts/api_audit/evidence.dsl"
DECISIONS = {
    "hold": "conflict",
    "credit": "not conflict and complete_match",
    "insufficient": "not conflict and not complete_match and (missing or not differs)",
    "mismatch": "not conflict and not complete_match and not missing and differs",
}
RECORDS = ("full_call", "first_key_only", "second_key_only", "incomplete_record",
           "different_call", "foreign_run", "wrong_step")


def structure(model, terminal, checks, actions=()):
    args = [CLI, "structure", "--domain", "workflow", "--strict", "--terminal", terminal,
            "--checks", checks]
    if actions:
        args.extend(["--actions", ",".join(actions)])
    proc = subprocess.run([*args, model], text=True, capture_output=True, timeout=45)
    if proc.returncode or "[structure] Result: PASS" not in proc.stdout:
        raise ValueError((proc.stdout, proc.stderr))
    print(model.name, checks, "PASS")


def capabilities(model, expected, paths):
    args = [arg for path in paths for arg in ("--capability", " -> ".join(path.split()))]
    report = invoke(0 if expected == "SATISFIED" else 1, "capability", "--domain", "workflow",
                    model, *args)
    checks = report["checks"]
    if len(checks) != len(paths) or any(c["status"] != expected for c in checks):
        raise ValueError(checks)
    print(model.name, expected, len(paths))


def weaken(tmp, model, old, new, required):
    text = model.read_text()
    if text.count(old) != 1:
        raise ValueError(old)
    copy = tmp / model.name
    copy.write_text(text.replace(old, new))
    bad, = invoke(1, "check", "--domain", "workflow", copy)["results"]
    path = [change["transition"] for change in bad["witness"]["changes"]]
    if bad["status"] != "VIOLATION" or not set(required.split()).issubset(path):
        raise ValueError(bad)
    print("VIOLATION", *path)


def main():
    for model in (ARGS, EVIDENCE):
        result, = invoke(0, "check", "--domain", "workflow", model)["results"]
        if result["status"] != "VERIFIED" or result["assurance"] != "declarative+tv+explore":
            raise ValueError(result)
        print(model.name, result["status"], result["assurance"])
    terminal = " or ".join("state == " + name for name in
                           "candidate excluded unmapped unresolved no_plan absent skipped held unknown different reached".split())
    structure(ARGS, "state == omission or state == present or state == value or state == null_value or state == unknown",
              "coverage,scc")
    structure(EVIDENCE, terminal, "coverage,determinism,scc", DECISIONS)
    structure(EVIDENCE, terminal, "commutativity,idempotence", RECORDS)

    rules = [arg for name, expr in DECISIONS.items()
             for arg in ("--must-enable", f"{name} when state == deciding and ({expr})")]
    report = invoke(0, "capability", "--domain", "workflow", EVIDENCE, *rules)
    if (not report["complete"] or len(report["checks"]) != len(DECISIONS)
            or any(c["status"] != "SATISFIED" or not c["matched_states"] for c in report["checks"])):
        raise ValueError(report)
    print("decisions", {k: c["matched_states"] for k, c in zip(DECISIONS, report["checks"], strict=True)})

    capabilities(ARGS, "SATISFIED", [
        "absent_arg claim_omitted", "absent_arg claim_null", "explicit_null claim_supplied",
        "explicit_null claim_null", "explicit_value claim_value", "explicit_value claim_supplied",
        "only_resolved_null form_unknown", "only_resolved_null claim_null",
        "no_observation form_unknown", "no_observation value_unknown"])
    capabilities(ARGS, "UNSATISFIED", [
        "only_resolved_null claim_omitted", "only_resolved_null claim_supplied",
        "explicit_null claim_omitted", "explicit_null claim_value", "absent_arg claim_supplied",
        "no_observation claim_null"])

    plan = "include_mode bind_action plan_action "
    start = plan + "observe_step "
    capabilities(EVIDENCE, "SATISFIED", [
        "defer_review", "exclude_with_reason", "include_mode no_action", "include_mode unknown_action",
        "include_mode bind_action no_document", "include_mode bind_action no_occurrence",
        plan + "all_unrun", plan + "cannot_join", plan + "no_execution_evidence",
        start + "close_records insufficient", start + "different_call close_records mismatch",
        start + "first_key_only second_key_only close_records insufficient",
        start + "different_call incomplete_record close_records insufficient",
        start + "full_call incomplete_record different_call close_records credit",
        start + "full_call foreign_run close_records hold", start + "wrong_step full_call close_records hold"])
    capabilities(EVIDENCE, "UNSATISFIED", [
        "defer_review bind_action", "include_mode no_action plan_action",
        plan + "all_unrun observe_step", plan + "cannot_join credit",
        start + "full_call credit", start + "close_records credit",
        start + "first_key_only second_key_only close_records credit",
        start + "full_call foreign_run close_records credit",
        start + "wrong_step full_call close_records credit",
        start + "different_call incomplete_record close_records mismatch",
        start + "full_call close_records different_call"])

    with TemporaryDirectory() as directory:
        tmp = Path(directory)
        weaken(tmp, ARGS, "omission when omitted", "omission when omitted or post_default",
               "only_resolved_null claim_omitted")
        guard = "reached when not conflict and complete_match"
        # Sound but incomplete: one partial observation now cancels an independent hit.
        narrow = tmp / "narrow.dsl"
        narrow.write_text(EVIDENCE.read_text().replace(guard, guard + " and not missing"))
        safe, = invoke(0, "check", "--domain", "workflow", narrow)["results"]
        obligation, = invoke(1, "capability", "--domain", "workflow", narrow,
                              "--must-enable", "credit when state == deciding and not conflict and complete_match")["checks"]
        last = obligation["counterexample"][-1]["state"]
        if (safe["status"] != "VERIFIED" or obligation["status"] != "UNSATISFIED"
                or not last["missing"] or not last["complete_match"] or last["conflict"]):
            raise ValueError(obligation)
        print("narrow", safe["status"], "credit", obligation["status"])
        weaken(tmp, EVIDENCE, guard, "reached when complete_match", "full_call credit")
        weaken(tmp, EVIDENCE, guard,
               "reached when not conflict and (complete_match or (left_only and right_only))",
               "first_key_only second_key_only credit")
        weaken(tmp, EVIDENCE, "not complete_match and not missing and differs",
               "not complete_match and differs", "different_call mismatch")


if __name__ == "__main__":
    main()

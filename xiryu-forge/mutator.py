import tempfile
from pathlib import Path
from bmc_compiler import XrySpecError
from runner import _read_input, run_pipeline


def run_meta_verification(xry_path: Path) -> bool:
    """Delete each `rule`/`trans` line in turn. Only a VIOLATION (a real counterexample
    from `init`) counts as caught. Returns True iff the base spec is VERIFIED and every
    mutant was caught. Errors in the base spec propagate (XrySpecError / XiryuError)."""
    original_lines = _read_input(xry_path).splitlines()

    base = run_pipeline(xry_path)
    print(f"[meta] Base spec: {base.status}")
    if base.status != "VERIFIED":
        print("[meta] FAIL: Base spec must be VERIFIED before meta-check.")
        return False

    target_indices = [
        i
        for i, line in enumerate(original_lines)
        if line.strip().startswith(("rule ", "trans "))
    ]
    all_caught = True

    with tempfile.TemporaryDirectory() as tmp:
        for idx in target_indices:
            mutated = original_lines[:idx] + original_lines[idx + 1 :]
            mut_path = Path(tmp) / f"mutant_{idx}.xry"
            mut_path.write_text("\n".join(mutated) + "\n")

            removed = original_lines[idx].strip()
            try:
                status = run_pipeline(mut_path).status
            except XrySpecError as e:
                status = f"SPEC ERROR: {e}"
            if status == "VIOLATION":
                print(f"[meta] PASS (caught): '{removed}'")
            elif status == "VERIFIED":
                print(f"[meta] WARN (redundant or weak check -> VERIFIED): '{removed}'")
                all_caught = False
            else:
                # INCONCLUSIVE / VACUOUS / REJECTED / SPEC ERROR: no counterexample from
                # init, so the deletion was not shown to matter.
                print(f"[meta] UNDECIDED (mutant -> {status}; not counted as caught): '{removed}'")
                all_caught = False

    return all_caught

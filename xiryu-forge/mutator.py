from pathlib import Path
from bmc_compiler import XrySpecError
from runner import _read_input, verify_text


def run_meta_verification(xry_path: Path) -> bool:
    """Delete each `rule`/`trans` line in turn. Only a VIOLATION (a real counterexample
    from `init`) counts as caught. Returns True iff the base spec is VERIFIED and every
    mutant was caught. Errors in the base spec propagate (XrySpecError / XiryuError), and
    so do tool errors on a mutant (XiryuError).

    The file is read once: the base verdict and every mutant come from that one snapshot."""
    text = _read_input(xry_path)
    original_lines = text.splitlines()

    base = verify_text(text)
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

    for idx in target_indices:
        mutated = "\n".join(original_lines[:idx] + original_lines[idx + 1 :]) + "\n"
        removed = original_lines[idx].strip()
        try:
            status = verify_text(mutated).status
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

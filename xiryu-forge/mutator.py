from pathlib import Path
from bmc_compiler import XrySpecError
from runner import _read_input, verify_text


def run_meta_verification(xry_path: Path) -> bool:
    """Weaken the spec one line at a time: delete each `rule` / `trans` / `fair` /
    `weak_fair` / `strong_fair` line, and replace the guard of each `action` line with
    `true`. Every mutant allows at least the behaviours of the base spec. Only a VIOLATION
    (a real counterexample from `init`) counts as caught. Returns True iff the base spec
    is VERIFIED, at least one mutant was generated, and every mutant was caught. Errors in
    the base spec propagate (XrySpecError / XiryuError), and so do tool errors on a
    mutant (XiryuError).

    The file is read once: the base verdict and every mutant come from that one snapshot."""
    text = _read_input(xry_path)
    original_lines = text.split("\n")

    base = verify_text(text)
    print(f"[meta] Base spec: {base.status}")
    if base.status != "VERIFIED":
        print("[meta] FAIL: Base spec must be VERIFIED before meta-check.")
        return False

    mutants: list[tuple[str, str]] = []  # (description, mutated text)
    for idx, line in enumerate(original_lines):
        stripped = line.strip()
        if stripped.startswith(("rule ", "trans ", "fair ", "weak_fair ", "strong_fair ")):
            body = original_lines[:idx] + original_lines[idx + 1 :]
            mutants.append((stripped, "\n".join(body) + "\n"))
        elif stripped.startswith("action ") and ":" in stripped and "=>" in stripped:
            head, rest = stripped.split(":", 1)
            guard, effect = rest.split("=>", 1)
            if guard.strip() == "true":
                continue
            weakened = f"{head}: true => {effect.strip()}"
            body = original_lines[:idx] + [weakened] + original_lines[idx + 1 :]
            mutants.append((f"{stripped}  [guard -> true]", "\n".join(body) + "\n"))

    if not mutants:
        print("[meta] FAIL: no mutants generated (no rule / trans / action / fairness lines); "
              "nothing was shown to matter.")
        return False

    all_caught = True
    for removed, mutated in mutants:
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

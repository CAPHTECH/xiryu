import tempfile
from pathlib import Path
from runner import run_pipeline


def run_meta_verification(xry_path: Path) -> bool:
    original_lines = xry_path.read_text().splitlines()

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

            res = run_pipeline(mut_path)
            removed = original_lines[idx].strip()
            if res.status == "VIOLATION":
                print(f"[meta] PASS (caught): '{removed}'")
            else:
                print(f"[meta] WARN (redundant or weak check -> {res.status}): '{removed}'")
                all_caught = False

    return all_caught

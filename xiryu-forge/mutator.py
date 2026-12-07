from pathlib import Path
import bmc_compiler as compiler
from bmc_compiler import XrySpecError
import runner
from runner import XiryuError, _read_input, verify_text


def run_meta_verification(xry_path: Path, depth: int | None = None) -> bool:
    """Weaken the spec one line at a time: delete each `rule` / `assume` / `trans` / `fair` /
    `weak_fair` / `strong_fair` line, and replace the guard of each `action` line with
    `true`. Every mutant allows at least the behaviours of the base spec. Only a VIOLATION
    (a real counterexample from `init`) counts as caught.

    When `depth` is given and an `induction` mutant returns `INCONCLUSIVE`, runs BMC
    base cases from `steps + 1` up to `depth` to look for a deeper counterexample.

    Returns True iff the base spec is VERIFIED, at least one mutant was generated, and
    every mutant was caught. Errors in the base spec propagate (XrySpecError / XiryuError),
    and so do tool errors on a mutant (XiryuError).

    The file (and any `include`d files) is read once: the base verdict and every mutant
    come from that one snapshot."""
    if depth is not None and depth < 0:
        raise XiryuError("--depth must be a non-negative integer")

    text = _read_input(xry_path)
    base_dir, source_name = runner.include_base(xry_path)
    try:
        resolved_lines = compiler.resolve_includes(text, base_dir=base_dir, source_name=source_name)
        base_spec = compiler.parse_resolved(resolved_lines)
    except XrySpecError:
        raise
    except (ValueError, IndexError, KeyError) as e:  # same mapping as runner._parse
        raise XrySpecError(f"malformed spec ({type(e).__name__}: {e})") from e
    original_lines = [sl.text for sl in resolved_lines]

    base = runner.verify_spec(base_spec)
    print(f"[meta] Base spec: {base.status}")
    if base.status != "VERIFIED":
        print("[meta] FAIL: Base spec must be VERIFIED before meta-check.")
        return False

    mutants: list[tuple[str, str]] = []  # (description, mutated text)
    for idx, sl in enumerate(resolved_lines):
        stripped = compiler.strip_inline_comment(sl.text).strip()
        if not stripped:
            continue
        loc = f"{sl.file}:{sl.line_no}: " if sl.file is not None else ""
        if stripped.startswith(("rule ", "assume ", "trans ", "fair ", "weak_fair ", "strong_fair ")):
            body = original_lines[:idx] + original_lines[idx + 1 :]
            mutants.append((f"{loc}{stripped}", "\n".join(body) + "\n"))
        elif stripped.startswith("action ") and ":" in stripped and "=>" in stripped:
            head, rest = stripped.split(":", 1)
            guard, effect = rest.split("=>", 1)
            if guard.strip() == "true":
                continue
            weakened = f"{head}: true => {effect.strip()}"
            body = original_lines[:idx] + [weakened] + original_lines[idx + 1 :]
            mutants.append((f"{loc}{stripped}  [guard -> true]", "\n".join(body) + "\n"))

    if not mutants:
        print("[meta] FAIL: no mutants generated (no rule / assume / trans / action / fairness lines); "
              "nothing was shown to matter.")
        return False

    all_caught = True
    for removed, mutated in mutants:
        try:
            res = verify_text(mutated)
            status = res.status
            if (
                status == "INCONCLUSIVE"
                and res.mode == "induction"
                and depth is not None
            ):
                mspec = compiler.parse_spec(mutated)
                for d in range(mspec.steps + 1, depth + 1):
                    st, _, _, _ = runner._solve_and_certify(
                        compiler._build_safety(mspec, d, True, False)
                    )
                    if st == "SAT":
                        status = "VIOLATION"
                        break
                    if st == "REJECTED":
                        status = "REJECTED"
                        break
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

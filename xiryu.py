#!/usr/bin/env python3
import argparse
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "xiryu-forge"))

from bmc_compiler import XrySpecError
from forge import forge_from_requirements
from mutator import run_meta_verification
from runner import XiryuError, print_check_result, run_pipeline, run_tt_proof

# Exit codes (README "Results and exit codes"):
#   check/forge: VERIFIED 0, VIOLATION 1, SPEC ERROR / ERROR 2, INCONCLUSIVE / VACUOUS 3, REJECTED 4
#   meta:        0 every mutant caught, 1 otherwise (base not VERIFIED, WARN or UNDECIDED), 2 errors
#   prove:       VERIFIED 0, REJECTED 1 (the proof term does not type-check), ERROR 2
#                (including xiryu-tt killed by a signal or exiting with another code)


def main() -> None:
    # Messages may echo non-ASCII spec text; on a console whose encoding cannot represent it
    # print an escape instead of failing with UnicodeEncodeError (a traceback, not exit 2).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(
        prog="xiryu",
        description="xiryu (犀龍): AI-forged DSFL + Minimal Trusted Proof Kernels (DRAT & Dependent Types)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Verify one or more .xry specs (BMC / k-Induction / LTL)")
    p_check.add_argument("specs", nargs="+", type=Path, metavar="spec")
    p_check.add_argument(
        "--auto-steps",
        nargs="?",
        const=32,
        type=int,
        default=None,
        metavar="MAX",
        help="Automatically increase `steps` up to MAX (default: 32) on INCONCLUSIVE in `ltl_complete`/`induction`",
    )

    p_meta = sub.add_parser("meta", help="Run mutation meta-verification on a .xry spec")
    p_meta.add_argument("spec", type=Path)
    p_meta.add_argument(
        "--depth",
        type=int,
        default=None,
        metavar="N",
        help="Search BMC up to depth N when an `induction` mutant returns INCONCLUSIVE",
    )

    p_forge = sub.add_parser("forge", help="Generate .xry from requirements.md and verify")
    p_forge.add_argument("requirements", type=Path)
    p_forge.add_argument("-o", "--out", type=Path, default=Path("generated.xry"))
    p_forge.add_argument(
        "--llm-cmd",
        type=str,
        default="claude -p",
        help="CLI command accepting prompt via stdin (default: 'claude -p')",
    )

    p_prove = sub.add_parser("prove", help="Check a dependent-type theorem proof (.xrytt) via xiryu-tt")
    p_prove.add_argument("proof", type=Path)

    args = parser.parse_args()
    try:
        _dispatch(args)
    except XrySpecError as e:
        print(f"[xiryu] SPEC ERROR: {_one_line(e)}", file=sys.stderr)
        sys.exit(2)
    except XiryuError as e:
        print(f"[xiryu] ERROR: {_one_line(e)}", file=sys.stderr)
        sys.exit(2)


def _one_line(e: Exception) -> str:
    return " ".join(str(e).split())


def _dispatch(args: argparse.Namespace) -> None:
    if args.cmd == "check":
        if len(args.specs) == 1:
            sys.exit(print_check_result(run_pipeline(args.specs[0], auto_steps=args.auto_steps)))
        worst = 0
        for spec_path in args.specs:
            print(f"=== {spec_path} ===")
            try:
                code = print_check_result(run_pipeline(spec_path, auto_steps=args.auto_steps))
            except XrySpecError as e:
                print(f"[xiryu] SPEC ERROR: {_one_line(e)}", file=sys.stderr)
                code = 2
            except XiryuError as e:
                print(f"[xiryu] ERROR: {_one_line(e)}", file=sys.stderr)
                code = 2
            worst = max(worst, code)
        sys.exit(worst)

    elif args.cmd == "meta":
        ok = run_meta_verification(args.spec, depth=args.depth)
        sys.exit(0 if ok else 1)

    elif args.cmd == "forge":
        try:
            llm_cmd = shlex.split(args.llm_cmd)
        except ValueError as e:
            raise XiryuError(f"--llm-cmd cannot be split into a command line ({e}): {args.llm_cmd!r}") from e
        sys.exit(forge_from_requirements(args.requirements, args.out, llm_cmd))

    elif args.cmd == "prove":
        res = run_tt_proof(args.proof)
        print(f"[xiryu-tt] Result: {res.status}")
        if res.detail:
            print(res.detail)
        sys.exit(0 if res.status == "VERIFIED" else 1)


if __name__ == "__main__":
    main()

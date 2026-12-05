#!/usr/bin/env python3
import argparse
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "xiryu-forge"))

from forge import forge_from_requirements
from mutator import run_meta_verification
from runner import ToolNotFoundError, format_trace, run_pipeline, run_tt_proof


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="xiryu",
        description="xiryu (犀龍): AI-forged DSFL + Minimal Trusted Proof Kernels (DRAT & Dependent Types)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Verify a .xry spec (BMC / k-Induction / LTL)")
    p_check.add_argument("spec", type=Path)

    p_meta = sub.add_parser("meta", help="Run mutation meta-verification on a .xry spec")
    p_meta.add_argument("spec", type=Path)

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
    except ToolNotFoundError as e:
        print(f"[xiryu] ERROR: {e}", file=sys.stderr)
        sys.exit(2)


def _dispatch(args: argparse.Namespace) -> None:
    if args.cmd == "check":
        res = run_pipeline(args.spec)
        print(f"[xiryu] Result: {res.status}")
        if res.trace:
            print(format_trace(res.trace, res.loop_start))
        if res.detail:
            print(f"[xiryu] Detail: {res.detail}")
        sys.exit(0 if res.status == "VERIFIED" else 1)

    elif args.cmd == "meta":
        ok = run_meta_verification(args.spec)
        sys.exit(0 if ok else 1)

    elif args.cmd == "forge":
        code = forge_from_requirements(
            args.requirements, args.out, shlex.split(args.llm_cmd)
        )
        sys.exit(code)

    elif args.cmd == "prove":
        res = run_tt_proof(args.proof)
        print(f"[xiryu-tt] Result: {res.status}")
        if res.detail:
            print(res.detail)
        sys.exit(0 if res.status == "VERIFIED" else 1)


if __name__ == "__main__":
    main()

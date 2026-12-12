"""Check oversized int declarations in an isolated child with an allocation bound."""

import resource
import sys
from pathlib import Path


def check_ranges(parser, spec_error, bounds):
    limit = 512 << 20
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ValueError, OSError):
        if sys.platform != "darwin":
            raise
        # macOS may already map more than the requested address space. Catch the
        # range construction before materialization and measure peak Python allocations.
        import tracemalloc

        def checked_range(*args):
            values = range(*args)
            if len(values) > 1024:
                raise AssertionError("oversized domain reached range construction")
            return values

        parser.range = checked_range
        tracemalloc.start()
    else:
        tracemalloc = None

    for hi in bounds:
        try:
            parser.parse_spec(f"int n 0..{hi}\nforbid n==0\n")
        except spec_error as exc:
            print("SPEC ERROR", exc)
    if tracemalloc is not None and tracemalloc.get_traced_memory()[1] > limit:
        raise AssertionError("parser exceeded 512 MiB in Python allocations")


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    if sys.argv[1] == "compiler":
        sys.path.insert(0, str(here.parent / "xiryu-forge"))
        import bmc_compiler as bc

        check_ranges(bc, bc.XrySpecError, ("1000000000", "99999999999999999999"))
    elif sys.argv[1] == "reference":
        sys.path.insert(0, str(here / "differential"))
        import reference as ref

        check_ranges(ref, ref.SpecError, ("1000000000", "9" * 4000))

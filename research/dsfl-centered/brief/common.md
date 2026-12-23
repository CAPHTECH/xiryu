# Task: write the automated checks for two small services

You get two service folders, `A` and `B`. Each has `SPEC.md` (numbered requirements, the authority) and `service.py`
(an implementation believed correct). Write for each service a check suite that will be kept in CI, so that later
changes which break any requirement are caught, while other correct implementations of the same SPEC.md still pass.

Rules, the same for every author:

- Work only in your own folder. Do not look at other folders except those named here. No network, no other agents.
- Put the suite for service A in `suite/A` and for B in `suite/B`. Everything the suite needs is in that folder.
- The entry point is `check.sh PART`, run with `sh` from the suite folder. Exit 0 means pass. These variables are set:
  `SERVICE_DIR` (folder holding the `service.py` under test; import it from there, never from another place),
  `PYTHON` (Python 3.13 with pytest and hypothesis) and `XIRYU`. HOME is an empty folder. No network.
- At most 400 non-blank lines per service, counting every file in `suite/A` (or `suite/B`) that is not marked as
  supplied. Do not evade the limit with very long lines (keep to 120 columns).
- All parts together must finish within 30 seconds per service on the given `service.py`, and give the same result
  every time: fix every random seed.
- You may run your suite on the given `service.py` as often as you like. Do not write or run faulty versions of the
  service, and do not use mutation testing. Judge the suite by reading it against SPEC.md.
- Expected values come from SPEC.md. Do not check what SPEC.md leaves unspecified.
- You work alone in one turn. Cover both services with similar care, then stop. Report in a few lines what each part
  covers, what you left out, and the line count per service.

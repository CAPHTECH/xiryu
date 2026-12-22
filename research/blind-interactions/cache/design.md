# DiskCache transaction histories

Selection was informed by reading the supplied tutorial and core.py, including
Cache._transact and its handling of filenames on nested writes. The hypothesis
is that a change to an existing large value can survive an aborted transaction
even when a marker written in the same transaction rolls back. No target was
executed during selection.

Run `python3 -B research/blind-interactions/plan.py cache` from the repository
root with the release CLI built. A Complete compose graph and #327 history
enumeration retain different mutations reaching the same state. The two flags
record a 64 KiB original string (above the default file threshold) and a
deliberate exception leaving the transaction. Depth four exhausts 16 histories.
The base and extra arms partition the eight histories with one flag, swapping
which two operations use large values. The overlap arm takes all four with
both flags. The four small commits without flags are unused. Budgets match by
history length, operation mix and observations, not by bytes or elapsed time.

After freezing, supply one arm as a JSON array on standard input to
`python3 -B research/blind-interactions/cache/probe.py` with the target on
PYTHONPATH. Each history has a fresh directory. The tutorial's Transactions
section promises atomic groups. The exceptional exit rollback interpretation
also follows the explicit ROLLBACK in core.py. A marker and an item mutation
must both be visible inside the transaction. On reopen both must persist on
commit and neither may persist on abort. Check exact values, mutation results,
tags, and deadlines. Advance a fixed clock by 11 seconds to distinguish the
original ten-second lifetime from the replacement's twenty seconds. The trace
abbreviates exact original matches after comparison. Unexpected exceptions
outside the deliberate abort interrupt the run and require separate diagnosis.

The model selects inputs only. No concurrency, lock timeout, exact expiration
boundary, crash recovery or physical file reclamation is tested. Multiple
failing histories could share one cause. This source-informed comparison does
not estimate performance on arbitrary blind tasks.

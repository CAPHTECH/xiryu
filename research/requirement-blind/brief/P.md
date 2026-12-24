# Your method: Plain-text reading and structured checklist

Analyze both specifications using careful plain-text reading and structured checklists only:

- List the states, actors, inputs, timers/windows, and external effects.
- Build state-by-event matrices in your head or in `notes.md` inside your assigned folder.
- Cross-check every rule across all sections for conflicts, dead/unreachable states, ordering interactions, cancellation/retry/revocation/expiry interactions, and boundary values.
- Confirm every candidate finding against the exact wording of `SPEC.md` so you do not raise items that are already decided or explicitly declared implementation freedom.

Constraints:
- Do **not** run `xiryu` or create `.dsl` / `.xry` files.
- Keep notes (if any) inside your assigned folder.
- Write your final `findings.json` (at most 18 findings per spec) following `common.md`.

# Task: Find specification defects before implementation

You are reviewing two prose specifications before any code is written:

- `/home/rizumita/workspace/xiryu/research/requirement-blind/targets/A/SPEC.md`
- `/home/rizumita/workspace/xiryu/research/requirement-blind/targets/B/SPEC.md`

Find genuine specification defects that stakeholders must decide or fix before implementation:
- **Contradictions** (two rules cannot both be satisfied)
- **Unreachable states / transitions** (a required state or action can never occur under the stated rules)
- **Ambiguities** (the same sequence of inputs/events permits two materially different observable outcomes)
- **Missing cases** (an input, state combination, boundary, or lifecycle event has no specified outcome)

## Rules (same for every reviewer)

- Read only the two `SPEC.md` files (plus any reference explicitly permitted by your method brief). Do **not** read `research/` (other than the two `SPEC.md` files and your assigned brief/folder), `docs/dsfl-adoption.ja.md`, or any other reviewer's folder. Do not use the network or other agents.
- Write your final output to `findings.json` inside your assigned proposal folder.
- **Budget cap:** at most **18** findings for `spec_A` and at most **18** findings for `spec_B`. Quality and precision matter; do not pad with generic questions (e.g., logging format, metrics naming, database engine) or items that `SPEC.md` already decides or explicitly declares implementation freedom.
- Give each finding a concrete scenario, the exact rule IDs involved, and either the exact conflicting rules or the two concrete outcomes both permitted.
- Use this exact JSON schema for `findings.json`:

```json
{
  "spec_A": [
    {
      "id": "A-01",
      "kind": "ambiguity",
      "sections": ["R2.1", "R4.2"],
      "scenario": "Concrete step-by-step sequence of inputs/events",
      "outcomes_or_conflict": "The two concrete outcomes both permitted, or the exact conflicting/unreachable rules",
      "question": "Concrete decision question for the stakeholder"
    }
  ],
  "spec_B": []
}
```

Valid values for `"kind"`: `"ambiguity"`, `"contradiction"`, `"unreachable"`, `"missing_case"`.
Every finding must have non-empty `id`, `kind`, `sections` (array of strings), `scenario`, `outcomes_or_conflict`, and `question`.

When finished, briefly confirm the output file path and finding counts (no extra speculation).

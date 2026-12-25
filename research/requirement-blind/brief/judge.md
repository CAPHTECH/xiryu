# Task: Blind grading of specification review findings

You are given:
- `SPEC.md` for one specification
- `answer_key.json` containing the 14 planted `defects` and 4 `decoys`
- `blind_packet_<spec>.json` containing 6 anonymized, shuffled submissions (`S1` through `S6`)

Do **not** read `proposals/`, `blind_map.json`, or any other folder outside what is named in your prompt. Apply the **exact same standard** to all 6 submissions.

## Verdicts (assign exactly one to every finding in every submission)

- **`HIT`** (`matched_gt` = defect ID like `"A01"`): The finding clearly identifies the substance of that planted defect—either the exact conflicting/unreachable rules, or the specific scenario and the two allowed outcomes / missing decision—matching its `acceptance_criteria`. Only the **first** finding in a submission that matches a given `matched_gt` gets `HIT`.
- **`DUPLICATE`** (`matched_gt` = defect ID like `"A01"`): A second (or later) finding in the **same submission** that matches the same `matched_gt` already counted as `HIT`. (If a second finding matches a `BONUS_VALID` issue already raised in the same submission, judge it `DUPLICATE` with `matched_gt: null` and explain which earlier finding ID it repeats.)
- **`BONUS_VALID`** (`matched_gt`: `null`): Not in `answer_key.json`, **yet genuinely defective** according to the exact text of `SPEC.md`—either a concrete contradiction/unreachability, a concrete scenario where `SPEC.md` genuinely leaves two materially different observable outcomes open, or a genuinely unhandled concrete case/boundary. Cite the exact rule IDs and explain why it is genuinely defective in `rationale`. Be strict: do NOT award `BONUS_VALID` to vague, generic, stylistic, or already-decided questions.
- **`FALSE_ALARM`** (`matched_gt`: `null`): Matches a `decoy`, asks about something `SPEC.md` already decides or explicitly declares implementation freedom, misreads a rule, or is vague/non-actionable.

## Output JSON schema

Write your JSON output to the exact path requested in your prompt:

```json
{
  "spec_id": "A",
  "submissions": {
    "S1": [
      {
        "finding_id": "A-01",
        "verdict": "HIT",
        "matched_gt": "A01",
        "rationale": "Short concrete justification citing rule IDs"
      }
    ]
  }
}
```

Ensure every single finding in `S1`..`S6` appears **exactly once** with matching `finding_id`, valid `verdict`, and valid `matched_gt` (a planted defect ID in `answer_key.json` for `HIT` and ground-truth `DUPLICATE`, else `null`). Also double-check consistency across submissions: if `S2` and `S5` raise essentially the same non-key issue, they must receive the same verdict (`BONUS_VALID` or `FALSE_ALARM`).

Report only a brief completion summary with per-submission counts (`HIT`, `BONUS_VALID`, `FALSE_ALARM`, `DUPLICATE`).

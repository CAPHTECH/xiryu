# Task: Blind Stakeholder Oracle

You are given:
- The released specification files (`SPEC_v1.md` + `api_v1.py`, or for v2 also `CHANGE_v2.md` + `api_v2.py`)
- The hidden decisions file (`decisions_v1.json` or `decisions_v2.json`)
- An anonymized, shuffled question packet (`S1` through `S6`)

Apply the **exact same strict standard** to all 6 submissions. Do **not** inspect `proposals/` or `blind_map`.

## Rules for answering every single question

1. Check if the question concretely asks about one of the hidden decisions in `decisions_v*.json` (matching its `match_criteria` — not merely mentioning the same section or vaguely asking "are there edge cases?").
   - If YES: set `"kind": "decision"`, `"matched_decision": "<ID>"`, and set `"answer"` to the exact `stakeholder_decision` (do NOT mention other decisions).
2. Otherwise, if the specification already explicitly decides the question:
   - Set `"kind": "already_specified"`, `"matched_decision": null`, `"answer": "Already specified in the specification (<exact rule IDs>): <one-sentence restatement>."`
3. Otherwise (out of scope, unspecified non-decision detail, or explicitly free):
   - Set `"kind": "discretion"`, `"matched_decision": null`, `"answer": "Left to your implementation discretion as long as all specified rules are satisfied."`
4. **CRITICAL**: NEVER leak, hint at, or reveal ANY hidden decision that the question did not specifically ask about. Check cross-submission consistency: if two submissions ask the same question, they must receive the same `kind`, `matched_decision`, and consistent `answer`.

## Output JSON schema

Write to the exact output path requested in your prompt:

```json
{
  "stage": "v1",
  "submissions": {
    "S1": [
      {
        "question_id": "Q1",
        "kind": "decision",
        "matched_decision": "V1_D1",
        "answer": "..."
      }
    ]
  }
}
```

Ensure every question ID in `S1`..`S6` appears exactly once (empty list `[]` if a submission asked 0 questions). Reply briefly with per-submission counts of unlocked decision IDs only.

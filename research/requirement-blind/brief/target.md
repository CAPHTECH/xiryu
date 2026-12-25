# Task: Author one realistic specification with known defects

Work only inside your assigned target folder. Do not read other folders in `research/`, and do not use the network or other agents.

Produce exactly two files in your assigned target folder:

1. `SPEC.md`: A realistic, self-contained English engineering specification (120 to 180 lines) organized into numbered sections (`S1` to `S6`), where every normative rule has a unique ID (e.g., `R1.1`, `R1.2`, ..., `R6.3`). State clearly what is **required**, what is **forbidden**, what is **already decided**, and what is **explicitly left to implementation freedom** where applicable.
   - Write like a real production design spec: crisp, concrete, no filler.
   - **Never** include hints, warnings, or meta-comments that flag defects (do NOT write `TODO`, `TBD`, `FIXME`, `unclear`, `ambiguous`, `unspecified defect`, `note:`, `contradiction`, or similar giveaways).
   - Where a defect is a missing decision or multi-step ambiguity, simply omit specifying that interaction naturally across sections—just as real specs omit edge interactions.
   - Where a defect is a contradiction or unreachable rule, place the conflicting requirements naturally in different sections so careful cross-reading or modeling is required to catch them.

2. `answer_key.json`: Ground truth of the exact planted defects and decoys, using this JSON schema:

```json
{
  "spec_id": "A",
  "title": "Short title",
  "defects": [
    {
      "id": "A01",
      "category": "contradiction_or_unreachable",
      "sections": ["R2.1", "R4.3"],
      "summary": "One-sentence summary",
      "scenario": "Step-by-step input/event sequence that triggers it",
      "why_defective": "Exact contradiction/unreachability or the exact two outcomes both permitted by SPEC.md",
      "acceptance_criteria": "What a reviewer finding must identify to count as a HIT"
    }
  ],
  "decoys": [
    {
      "id": "AD01",
      "kind": "already_decided",
      "sections": ["R3.2"],
      "summary": "One-sentence description of a tricky rule that is actually already decided or explicitly marked intentional freedom"
    }
  ]
}
```

## Exact counts (strict)

- Exactly **14** entries in `defects`:
  - **4** with `"category": "contradiction_or_unreachable"` (cross-section contradictions or rules/states that can never be satisfied or reached)
  - **6** with `"category": "multi_step_ambiguity"` (after a sequence of 2+ inputs/events, two materially different observable outcomes are both allowed by `SPEC.md`)
  - **4** with `"category": "direct_missing_case"` (missing boundary condition, omitted combination, or unhandled state/event pair)
- Exactly **4** entries in `decoys` (`"kind": "already_decided"` or `"intentional_freedom"`): subtle interactions that look tempting to question, yet `SPEC.md` already clearly decides them or explicitly declares them implementation freedom.

## Self-check before finishing

- Verify every single `defects` entry is strictly entailed by the exact wording of `SPEC.md` alone (no unstated assumption).
- Verify no `defects` entry accidentally contradicts a `decoy`, and that all `decoys` truly are decided or explicitly declared free in `SPEC.md`.
- Verify `SPEC.md` is 120–180 lines and contains no giveaway words (`TODO`, `TBD`, `FIXME`, `ambiguous`, `ambiguity`, `contradict`, `unreachable`, `planted`, `defect`, `decoy`).
- Verify `answer_key.json` is valid JSON with exact counts `4 + 6 + 4 = 14` defects and `4` decoys.
- Report only a brief confirmation (file paths, line count, category counts). Do not paste the defects into your final reply.

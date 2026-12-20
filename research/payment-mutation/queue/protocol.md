Before mutation runs, compare upstream Queue tests (U), an independent array/deque oracle (R),
and shared SDK Plan (S hides pop return, D observes it). Use four identical examples, 18 actions
and identical API observations for R and D. Limit the handwritten behavior description to 24 physical
lines per language (R source or DSL + requirements + full observation map). Separately account for
the SDK adapters, suite and generators. This matches example and line budgets, not human time.
Paired single source edits per language, no SDK/test mutations. Exclude the known equivalent control.
Count assertion failures or confirmed CLI violations only, with matching target marker. Primary
endpoints are U-pass/D-kill, U-pass/R-kill and paired score gains on fully resolved edits.
Neither language is an independent sample of defect families. Keep all surviving edits in scope.

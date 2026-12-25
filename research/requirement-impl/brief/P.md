# Your method: Plain-text engineering and `unittest`

- Read `api_v1.py` / `SPEC_v1.md` (and in v2, `api_v2.py` / `CHANGE_v2.md`) carefully.
- Use plain-text analysis, state/event tables, and edge-case checklists to identify any ambiguities, conflicts, or missing decisions before coding. You may keep notes in `notes.md` inside your folder.
- After receiving stakeholder answers, write clean, well-structured `service.py` and thorough `unittest` suites in `test_service.py` (testing explicit rules, boundaries, multi-step sequences, stakeholder decisions, and in v2 regressions against v1).
- Constraints: Do **not** run `xiryu` or create `.dsl` / `.xry` files.

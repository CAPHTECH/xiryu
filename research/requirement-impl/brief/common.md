# Task: Implement and evolve the Escrow & Milestone Settlement Engine

You will work in **four sequential phases** in this single conversation:
1. **v1 Phase 1 (Questions)**: Read `api_v1.py` and `SPEC_v1.md`, analyze them using your assigned method, and write `v1/questions.json` (at most **12** questions; 0 is allowed). Wait for stakeholder answers.
2. **v1 Phase 2 (Implementation)**: Read `v1/answers.json`, implement `v1/service.py` (Python 3.13 stdlib only, matching `api_v1.py` exactly) and `v1/test_service.py` (`unittest`), and run your tests until they pass.
3. **v2 Phase 1 (Change Questions)**: After `api_v2.py` and `CHANGE_v2.md` are released, analyze the change against v1 using your assigned method, and write `v2/questions.json` (at most **8** questions; 0 is allowed). Wait for stakeholder answers.
4. **v2 Phase 2 (Update)**: Read `v2/answers.json`, write `v2/service.py` (matching `api_v2.py` exactly, preserving all v1 behavior except where `CHANGE_v2.md` / answers change it) and `v2/test_service.py` (`unittest`), and run your tests until they pass.

## Rules (same for every engineer)

- Only read files inside `/home/rizumita/workspace/xiryu/research/requirement-impl/targets/escrow/` (only what has been released for the current phase), your own assigned proposal folder, and references explicitly permitted by your method brief.
- Never read `research/` outside those paths, `docs/dsfl-adoption.ja.md`, or any other engineer's folder. No network, no other agents.
- **Stakeholder behavior**: The stakeholder answers **only** the specific issues you actually ask about. Unasked ambiguities will receive no answer, so ask concrete, targeted questions grounded in exact rule IDs and scenarios.
- `questions.json` exact schema:
  ```json
  {
    "questions": [
      {
        "id": "Q1",
        "sections": ["R2.3", "R4.1"],
        "scenario": "Concrete step-by-step sequence",
        "question": "Concrete decision question for the stakeholder"
      }
    ]
  }
  ```
- Keep `questions.json` strictly in the vocabulary and rule IDs of the specification (do **not** mention `xiryu`, `DSFL`, `.dsl`, model variable names, or CLI verdicts).
- `service.py` must be completely self-contained in its folder (`v1/service.py`, `v2/service.py`) and importable directly by file path using only the Python 3.13 standard library.
- Do not use `pytest` (not installed in this environment); use `python3 -m unittest`.
- Report briefly at the end of each phase (file paths, counts, test status).

"""Summarize deterministic evaluation grid, Q&A unlocks, and timing into results.json."""
import json
from pathlib import Path
import re
import sys

ARMS_P = ["P1", "P2", "P3"]
ARMS_D = ["D1", "D2", "D3"]
ALL_ARMS = ARMS_P + ARMS_D
BUCKETS = ["v1_explicit", "v1_decision", "v2_regression", "v2_explicit", "v2_decision"]
DECISION_RE = re.compile(r"test_v[12]_decision_(V[12]_D\d+)_[ab]")


def dominance_reading(p_vals: list[int | float], d_vals: list[int | float]) -> str:
    if min(d_vals) > max(p_vals):
        return "increase observed"
    if max(d_vals) < min(p_vals):
        return "decrease observed"
    return "no difference established"


def bucket_of(stage: str, name: str) -> str:
    for b in BUCKETS:
        if name.startswith(f"test_{b}_"):
            return b
    raise ValueError(f"unexpected test name {stage}/{name}")


def summarize(grid: dict, qa_audit: dict, timing: dict) -> dict:
    per_arm = {}
    for arm in ALL_ARMS:
        unlocked_v1 = set(qa_audit["v1"]["unlocked"][arm])
        unlocked_v2 = set(qa_audit["v2"]["unlocked"][arm])
        unlocked = unlocked_v1 | unlocked_v2
        buckets = {b: 0 for b in BUCKETS}
        unasked_fail = 0
        asked_or_explicit_fail = 0
        passed_total = 0
        failed_tests = []
        for stage in ("v1", "v2"):
            for tname, status in sorted(grid["arms"][arm][stage].items()):
                b = bucket_of(stage, tname)
                if status == "pass":
                    buckets[b] += 1
                    passed_total += 1
                else:
                    m = DECISION_RE.match(tname)
                    if m and m.group(1) not in unlocked:
                        unasked_fail += 1
                        reason = "unasked_decision"
                    else:
                        asked_or_explicit_fail += 1
                        reason = "asked_or_explicit"
                    failed_tests.append({"stage": stage, "test": tname, "status": status, "reason": reason})
        tinfo = timing.get(arm, {})
        per_arm[arm] = {
            "total_passed": passed_total,
            "total_tests": 48,
            "buckets": buckets,
            "questions_v1": qa_audit["v1"]["question_counts"][arm],
            "questions_v2": qa_audit["v2"]["question_counts"][arm],
            "unlocked_v1": sorted(unlocked_v1),
            "unlocked_v2": sorted(unlocked_v2),
            "unlocked_count": len(unlocked),
            "unasked_decision_failures": unasked_fail,
            "asked_or_explicit_failures": asked_or_explicit_fail,
            "failed_tests": failed_tests,
            "elapsed_v1_sec": tinfo.get("elapsed_v1_sec"),
            "elapsed_v2_sec": tinfo.get("elapsed_v2_sec"),
            "elapsed_total_sec": tinfo.get("elapsed_total_sec"),
            "service_lines_v2": tinfo.get("service_lines_v2"),
            "test_lines_v2": tinfo.get("test_lines_v2"),
            "dsfl_lines": tinfo.get("dsfl_lines"),
        }

    def pair(fn):
        pv = [fn(per_arm[a]) for a in ARMS_P]
        dv = [fn(per_arm[a]) for a in ARMS_D]
        return {"P": pv, "D": dv, "reading": dominance_reading(pv, dv)}

    return {
        "total_tests": 48,
        "reference_passed": {
            "v1": sum(v == "pass" for v in grid["reference"]["v1"].values()),
            "v2": sum(v == "pass" for v in grid["reference"]["v2"].values()),
        },
        "per_arm": per_arm,
        "summary": {
            "total_passed": pair(lambda x: x["total_passed"]),
            "unlocked_count": pair(lambda x: x["unlocked_count"]),
            "unasked_decision_failures": pair(lambda x: x["unasked_decision_failures"]),
            "asked_or_explicit_failures": pair(lambda x: x["asked_or_explicit_failures"]),
            "buckets": {b: pair(lambda x, b=b: x["buckets"][b]) for b in BUCKETS},
        },
    }


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: summarize.py GRID.json QA_AUDIT.json TIMING.json", file=sys.stderr)
        return 2
    out = summarize(
        json.loads(Path(argv[1]).read_text(encoding="utf-8")),
        json.loads(Path(argv[2]).read_text(encoding="utf-8")),
        json.loads(Path(argv[3]).read_text(encoding="utf-8")),
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

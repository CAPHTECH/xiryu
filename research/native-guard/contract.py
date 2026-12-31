"""Accounting invariants for the fixed Guard cohort."""
from collections import Counter


def validate(report, code):
    assert report["schema"] == "xiryu-guard/v1"
    assert code in (0, 1, 2) and report["exit_code"] == code
    assert report["result"] == ("PASS", "FAIL", "ERROR")[code]
    summary = report["summary"]
    if summary is None:
        assert code == 2 and "no input matched" in report["error"]
        assert not report["units"] and not report["results"]
        return
    assert summary["units_selected"] == len(report["units"]) == sum(
        summary[k] for k in ("units_with_verdict", "units_without_verdict", "units_not_applicable"))
    assert summary["files_skipped"] == len(report["skipped"])
    assert Counter(r["status"] for r in report["results"]) == summary["results"]

"""Check the fixed cross-language cohort and write a flat run ledger."""

import csv
import json
import sys
from pathlib import Path

source = Path(sys.argv[1])
out = Path(sys.argv[2])
result = []
for language in ("python", "typescript", "rust"):
    folder = source / language
    rows = json.loads((folder / "runs.json").read_bytes())
    keys = {(r["phase"], r["arm"]): r for r in rows}
    assert len(keys) == len(rows) == 80
    for r in rows:
        phase, arm = r["phase"], r["arm"]
        path = folder / f"{phase}-{arm}"
        events = [line.split() for line in (path / "trace").read_text().splitlines()]
        assert {e[0] for e in events} == {r["sha"]}
        assert len({e[1] for e in events}) == int("U" in arm) + int("D" in arm)
        assert keys[phase, "U"]["sha"] == r["sha"]
        if phase in ("original", "restored"):
            assert r["exit"] == 0
            for key in ("sha", "file_sha", "artifact_sha"):
                assert r[key] == keys["original", arm][key]
        if "D" in arm:
            report = json.loads((path / "cli.json").read_bytes())
            assert report["status"] == r["cli"]
            assert report["exit_code"] == int(r["cli"] == "CONFORMANCE_VIOLATED")
            if arm.startswith("U"):
                assert bool(r["exit"]) == bool(
                    keys[phase, arm[:-1]]["exit"] or keys[phase, "D"]["exit"]
                )
                assert r["cases"] == keys[phase, "D"]["cases"]
            else:
                assert bool(r["exit"]) == bool(report["exit_code"])
        elif r["exit"]:
            assert {
                "python": "FAILED test_unit.py::test_unit - ",
                "typescript": "AssertionError",
                "rust": "assertion",
            }[language] in (path / "runner.log").read_text()
        result.append(
            dict(
                language=language,
                phase=phase,
                arm=arm,
                runner_exit=r["exit"],
                cli=r.get("cli", ""),
                case=r.get("case", ""),
                step=r.get("step", ""),
                reason=r.get("reason", ""),
                seconds=r["seconds"],
                source=r["sha"],
                artifact=r["artifact_sha"],
            )
        )
    assert len({r["sha"] for r in rows}) == 9
    for arm in dict.fromkeys(r["arm"] for r in rows):
        group = [r for r in rows if r["arm"] == arm and r["phase"].startswith("M")]
        killed = [r["phase"] for r in group if r["exit"]]
        print(language, arm, len(killed), killed, round(sum(r["seconds"] for r in group), 2))
with out.open("w", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=result[0].keys())
    writer.writeheader()
    writer.writerows(result)

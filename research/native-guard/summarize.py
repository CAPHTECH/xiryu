"""Print aggregate counts only. Keep third-party inputs and diagnostics local."""
from collections import Counter
import csv
import json
from pathlib import Path
import sys

from contract import validate

HERE = Path(__file__).resolve().parent
FIELDS = ("units_selected", "units_with_verdict", "units_without_verdict",
          "units_not_applicable", "files_skipped", "files_excluded")


def cause(message):
    for fragment, label in (
        ("Helm chart", "helm"),
        ("YAML parse error", "yaml"),
        ("collides with", "collision"),
        ("max_replicas", "replicas"),
        ("unknown non-benign", "unknown_attribute"),
        ("reference to undeclared table", "missing_table"),
        ("composite ", "composite"),
        ("unsupported ", "unsupported"),
        ("only supported in PostgreSQL", "dialect"),
        ("invalid index name", "index_name"),
        ("baseline columns", "columns"),
        ("already exists", "duplicate"),
        ("unexpected character", "character"),
    ):
        if fragment in message:
            return label
    raise ValueError("Unclassified refusal")


def summarize(out):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["repository", "commit", "pack", "seconds", "exit", "result",
                     *FIELDS, "verified", "violation", "error", "na_rows", "causes", "sample"])
    for line in (HERE / "targets").read_text().splitlines():
        repo, rev, packs, *_ = line.split()
        for pack in packs.split(","):
            base = out / (rev + "-" + pack)
            commit, seconds, code = base.with_suffix(".meta").read_text().split()
            assert commit.startswith(rev)
            data = json.loads(base.with_suffix(".json").read_text())
            validate(data, int(code))
            summary = data["summary"] or {}
            counts = summary.get("results", {})
            causes = Counter(cause(r["message"]) for r in data["results"] if r["status"] == "ERROR")
            if not summary:
                causes["no_match"] += 1
            elif summary["nothing_checked"] and not causes:
                causes["none_applicable"] += 1
            sample = {}
            if pack == "compose" and summary:
                sample = json.loads(base.with_suffix(".sample").read_text())
            writer.writerow([repo, commit, pack, seconds, code, data["result"],
                             *(summary.get(k, "") for k in FIELDS),
                             *(counts.get(k, 0) for k in ("VERIFIED", "VIOLATION", "ERROR", "NOT_APPLICABLE")),
                             json.dumps(causes, sort_keys=True), json.dumps(sample, sort_keys=True)])


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Enable assertions")
    summarize(Path(sys.argv[1]))

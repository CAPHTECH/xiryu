"""Summarize blind-judged specification review findings into results.json."""
import json
from pathlib import Path
import sys

ARMS_P = ["P1", "P2", "P3"]
ARMS_D = ["D1", "D2", "D3"]
ALL_ARMS = ARMS_P + ARMS_D
CATEGORIES = ["contradiction_or_unreachable", "multi_step_ambiguity", "direct_missing_case"]


def dominance_reading(p_vals: list[int | float], d_vals: list[int | float]) -> str:
    if min(d_vals) > max(p_vals):
        return "increase observed"
    if max(d_vals) < min(p_vals):
        return "decrease observed"
    return "no difference established"


def summarize(targets_dir: Path, proposals_dir: Path, judgement: dict, timing: dict) -> dict:
    gt_cat: dict[str, str] = {}
    gt_spec: dict[str, str] = {}
    for spec_id in ("A", "B"):
        ak = json.loads((targets_dir / spec_id / "answer_key.json").read_text(encoding="utf-8"))
        for d in ak["defects"]:
            gt_cat[d["id"]] = d["category"]
            gt_spec[d["id"]] = spec_id
    total_gt = len(gt_cat)

    per_arm: dict[str, dict] = {}
    hit_sets: dict[str, set[str]] = {}
    for arm in ALL_ARMS:
        prop = json.loads((proposals_dir / arm / "findings.json").read_text(encoding="utf-8"))
        submitted_A = len(prop["spec_A"])
        submitted_B = len(prop["spec_B"])
        total_submitted = submitted_A + submitted_B

        hits: set[str] = set()
        bonus = 0
        false_alarm = 0
        duplicate = 0
        cat_counts = {c: 0 for c in CATEGORIES}
        spec_hits = {"A": 0, "B": 0}
        for spec_id in ("A", "B"):
            rows = judgement["specs"][spec_id][arm]
            for r in rows:
                v = r["verdict"]
                if v == "HIT":
                    gid = r["matched_gt"]
                    if gid not in gt_cat:
                        raise ValueError(f"unknown matched_gt {gid!r} in {spec_id}/{arm}")
                    if gid in hits:
                        raise ValueError(f"duplicate HIT for {gid!r} in {spec_id}/{arm}")
                    hits.add(gid)
                    cat_counts[gt_cat[gid]] += 1
                    spec_hits[gt_spec[gid]] += 1
                elif v == "BONUS_VALID":
                    bonus += 1
                elif v == "FALSE_ALARM":
                    false_alarm += 1
                elif v == "DUPLICATE":
                    duplicate += 1
                else:
                    raise ValueError(f"invalid verdict {v!r} in {spec_id}/{arm}")
        hit_sets[arm] = hits
        total_valid = len(hits) + bonus
        precision = round(total_valid / total_submitted, 4) if total_submitted else 0.0
        tinfo = timing.get(arm, {})
        per_arm[arm] = {
            "submitted": total_submitted,
            "submitted_by_spec": {"A": submitted_A, "B": submitted_B},
            "planted_hits": len(hits),
            "planted_hits_by_spec": spec_hits,
            "by_category": cat_counts,
            "bonus_valid": bonus,
            "total_valid": total_valid,
            "false_alarms": false_alarm,
            "duplicates": duplicate,
            "precision": precision,
            "elapsed_sec": tinfo.get("elapsed_sec"),
            "dsfl_lines": tinfo.get("dsfl_lines"),
        }

    p_hits = [per_arm[a]["planted_hits"] for a in ARMS_P]
    d_hits = [per_arm[a]["planted_hits"] for a in ARMS_D]
    p_valid = [per_arm[a]["total_valid"] for a in ARMS_P]
    d_valid = [per_arm[a]["total_valid"] for a in ARMS_D]
    p_fa = [per_arm[a]["false_alarms"] for a in ARMS_P]
    d_fa = [per_arm[a]["false_alarms"] for a in ARMS_D]
    p_prec = [per_arm[a]["precision"] for a in ARMS_P]
    d_prec = [per_arm[a]["precision"] for a in ARMS_D]

    union_p = set().union(*(hit_sets[a] for a in ARMS_P))
    union_d = set().union(*(hit_sets[a] for a in ARMS_D))
    all_gt = set(gt_cat.keys())

    cat_summary = {}
    for c in CATEGORIES:
        pv = [per_arm[a]["by_category"][c] for a in ARMS_P]
        dv = [per_arm[a]["by_category"][c] for a in ARMS_D]
        cat_summary[c] = {"P": pv, "D": dv, "reading": dominance_reading(pv, dv)}

    return {
        "total_planted_defects": total_gt,
        "per_arm": per_arm,
        "summary": {
            "planted_hits": {"P": p_hits, "D": d_hits, "reading": dominance_reading(p_hits, d_hits)},
            "total_valid": {"P": p_valid, "D": d_valid, "reading": dominance_reading(p_valid, d_valid)},
            "false_alarms": {"P": p_fa, "D": d_fa, "reading": dominance_reading(p_fa, d_fa)},
            "precision": {"P": p_prec, "D": d_prec, "reading": dominance_reading(p_prec, d_prec)},
            "by_category": cat_summary,
            "union_planted_hits": {
                "P": len(union_p),
                "D": len(union_d),
                "both": len(union_p & union_d),
                "P_only": sorted(union_p - union_d),
                "D_only": sorted(union_d - union_p),
                "missed_by_all": sorted(all_gt - (union_p | union_d)),
            },
        },
    }


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: summarize.py TARGETS_DIR PROPOSALS_DIR JUDGEMENT.json TIMING.json", file=sys.stderr)
        return 2
    out = summarize(
        Path(argv[1]),
        Path(argv[2]),
        json.loads(Path(argv[3]).read_text(encoding="utf-8")),
        json.loads(Path(argv[4]).read_text(encoding="utf-8")),
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

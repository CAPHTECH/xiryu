"""Collect independent PBT failures without changing the conformance verdict or adoption gate."""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "xiryu-forge"))
import conformance
import runner
import test_plan


def read_guidance(folder, arm):
    report = json.loads((folder / "report.json").read_bytes())
    sample = report.get("unit_gaps") if isinstance(report, dict) else None
    if not isinstance(sample, dict) or sample.get("status") != "sampled":
        raise ValueError("need a sampled --unit-gaps review")
    arms = sample.get("guidance")
    hints = arms.get(arm) if isinstance(arms, dict) else None
    if not isinstance(hints, dict):
        raise ValueError("need a sampled --unit-gaps review for the selected arm")
    actions, pairs = hints.get("actions"), hints.get("pairs")
    if not (isinstance(hints.get("inputs"), dict) and isinstance(actions, list)
            and all(isinstance(a, str) for a in actions) and isinstance(pairs, list)
            and all(isinstance(p, list) and len(p) == 2 and all(isinstance(a, str) for a in p) for p in pairs)):
        raise ValueError("invalid unit guidance")
    if not actions and not pairs:
        raise ValueError("no sampled gaps linked to actions for the selected arm")
    return dict(arm=arm, inputs=hints["inputs"], actions=actions, pairs=pairs)


def campaign(args):
    unit = read_guidance(args.unit_review, args.arm or "baseline") if args.unit_review else None
    args.out.mkdir()
    runs, findings = [], {}
    identity = None
    for seed in range(args.seed, args.seed + args.runs):
        directory = args.out / f"seed-{seed}"
        # Keep the normal CLI's input validation, process lifecycle and replay budget.
        with redirect_stdout(io.StringIO()):
            code = conformance.run_conformance_cli(
                args.spec, args.obs, domain=args.domain, cmd=args.cmd, export_contracts_to=None,
                pbt_dir=str(directory), pbt_strategy=args.pbt_strategy, seed=seed,
                episodes=args.episodes, depth=args.depth, shrink_budget=args.shrink_budget,
                timeout=args.timeout, unit_guidance=unit)
        report = json.loads((directory / "report.json").read_bytes())
        inputs = report["plan"]["document"]["inputs"]
        if identity is None:
            identity = inputs
        elif inputs != identity:
            raise runner.XiryuError("PBT inputs changed between runs")
        shrink = report["pbt"]["shrink"]
        violation = report["violation"] or {}
        row = dict(seed=seed, status=report["status"], exit_code=code,
                   reason=violation.get("reason_code"), shrink=shrink["status"],
                   report=f"{directory.name}/report.json")
        if unit:
            stats = report["coverage"]["guidance"]["unit"]
            row.update(action_requests=stats["action_requests"], pair_requests=stats["pair_requests"],
                       untried_state_actions=stats["untried_state_actions"])
        runs.append(row)
        if (code == 1 and shrink["status"] == "reproduced"
                and row["reason"] != conformance.REASON_IMPLEMENTATION_ERROR):
            key = test_plan.failure_key(report)
            signature = json.dumps(key, sort_keys=True)
            finding = findings.setdefault(signature, dict(id=f"F{len(findings)+1}", key=key, seeds=[]))
            finding["seeds"].append(seed)
            if "steps" not in finding or shrink["steps"] < finding["steps"]:
                finding.update(steps=shrink["steps"], plan=f"{directory.name}/regression.json")
            row["finding"] = finding["id"]
        del report
        if code == 5:
            break

    codes = {row["exit_code"] for row in runs}
    code = next(c for c in (5, 1, 3, 0) if c in codes)
    result = dict(schema="xiryu-test-triage/v1", inputs=identity, requested=args.runs,
                  exit_code=code, runs=runs, findings=list(findings.values()))
    if unit:
        result["unit_guidance"] = unit
        print(f"[triage] unit gaps ({unit['arm']}): {sum(r['action_requests'] for r in runs)} action, "
              f"{sum(r['pair_requests'] for r in runs)} successor requests")
    (args.out / "findings.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"[triage] {len(runs)}/{args.runs} runs, {len(findings)} reproduced signatures")
    for item in findings.values():
        print(item["id"], *item["key"][:2], item["plan"])
    if codes - {0}:
        print("[triage] Non-passing runs are retained in findings.json, including unconfirmed results.")
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec")
    parser.add_argument("obs")
    parser.add_argument("--domain", required=True)
    parser.add_argument("--cmd", required=True)
    parser.add_argument("--out", required=True, type=Path, help="new directory")
    parser.add_argument("--runs", required=True, type=int, help="number of consecutive seeds")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--episodes", type=int, default=1)
    parser.add_argument("--depth", type=int, default=conformance.DEFAULT_DEPTH)
    parser.add_argument("--timeout", type=float, default=conformance.DEFAULT_TIMEOUT)
    parser.add_argument("--pbt-strategy", choices=("random", "coverage"), default="coverage")
    parser.add_argument("--unit-review", type=Path, help="prioritize observed action links from a --unit-gaps review")
    parser.add_argument("--arm", choices=("baseline", "alternative"), help="review arm (default baseline)")
    parser.add_argument("--shrink-budget", type=int, default=30, help="replay limit per run")
    args = parser.parse_args()
    if args.arm and not args.unit_review:
        parser.error("--arm requires --unit-review")
    if args.unit_review and args.pbt_strategy != "coverage":
        parser.error("--unit-review requires coverage guidance")
    if args.runs < 1:
        parser.error("--runs must be positive")
    try:
        return campaign(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())

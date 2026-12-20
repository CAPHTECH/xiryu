"""Observed gaps and proposed discriminating experiments. No automatic edits."""
import json
from implementation_mutations import sha


def integrate(args, result, source):
    gaps = []

    def add(kind, target, fact, focus, tests):
        key = json.dumps([kind, target], sort_keys=True).encode()
        gaps.append(dict(id="D"+sha(key)[:16], kind=kind, target=target, fact=fact, focus=focus,
                         hypotheses=[dict(cause=k, experiment=v) for k, v in tests.items()]))

    sample = result.get("unit_gaps", {})
    if sample and result["baseline"]["mapped_fields"] <= 1:
        add("projection", "baseline", "at_most_one_mapped_field", "unit-gaps", {
            "observation": "Check if a single field masks a wrong return, rejection or input side effect.",
            "contract": "Expose only independently justified behavior and replay the same inputs."})
    for item in sample.get("gaps", []):
        add("unit_gap", [item["api"], item["kind"], item["value"]], item["examples"], "unit-gaps", {
            "input": "Check legality in the public contract. Propose a reset path and argument.",
            "oracle": "Check the unit assertions and observe rejection, state and input consumption separately."})
    mutations = result.get("mutations", {})
    arm = "alternative" if "alternative" in mutations.get("detected", {}) else "baseline"
    if "priorities" not in result:
        for key in mutations.get("survived", {}).get(arm, []):
            add("survival", key, "untraced", "mutation/"+key, {
                "unknown": "Repeat with --explain-survivors to inspect reach and propagation."})
    for item in result.get("priorities", []):
        key = item["id"]
        trace = result["mutations"]["explanations"][key]["arms"][item["arm"]]
        add("survival", key, {k: trace.get(k) for k in (
            "reach", "hit_scope", "infection", "propagation", "reveal")}, "survivor/"+key, {
            "input_or_path": item["next"] + ". Keep observations and assertions fixed.",
            "observation": "Replay the same sequence with one additional raw observable.",
            "requirement": "Keep inputs and projection fixed. Check an independently sourced obligation.",
            "implementation": "Compare original and edit with a trusted oracle. Check for equivalent edits."})
    for op in source["operations"]:
        name = op["symbol"]
        focus = "operation/"+name
        if "missing_action" in op or op.get("dispatch") in ("not_observed", "not_exercised"):
            add("api", name, op.get("dispatch", "missing_action"), focus, {
                "driver": "Check indirect calls and replay from reset with a legal enabling prefix.",
                "model": "Confirm public scope and justify a separate action before adding one."})
        signals = sorted({c["review"] for s in op.get("signals", []) for c in s["candidates"]
                          if c["review"] != "check_semantics"})
        if signals:
            add("observation", name, signals, focus, {
                "projection": "Trace the raw field before and after mapping on the same requests.",
                "scope": "Check observable API commitments before exposing internal state."})
        missing = {s["id"]: s["coverage"]["missing"] for s in op.get("boundary_sites", [])
                   if s.get("coverage", {}).get("missing")}
        if missing or op.get("input_gaps"):
            add("input", name, dict(boundaries=missing, other=op.get("input_gaps", [])), focus, {
                "input": "Supply one missing argument class at the same prestate.",
                "guard": "Verify legal range and branch reach separately."})
    for diff in source["probe"]["differences"]:
        add(diff["law"], diff["actions"], diff["cases"], "trace/"+str(diff["cases"][0]), {
            "model": "Check whether the states permit different future operations.",
            "observation": "Compare both traces with just the disputed field hidden."})

    alt = result.get("alternative", {})
    history = result.get("history", [])
    reasons = []
    if sample.get("status") == "unknown":
        reasons.append("unmeasured_unit_calls")
    if result.get("retention", {}).get("status") == "hold":
        reasons.append("restore_protected_evidence")
    if mutations.get("truncated"):
        reasons.append("mutation_limit")
    if mutations.get("excluded"):
        reasons.append("incomparable_mutations")
    if alt:
        if alt.get("status") != "review":
            reasons.append("unconfirmed_candidate")
        elif alt.get("extra_properties"):
            reasons.append("check_overconstraint")
        if alt.get("status") == "review" and history[-1]["candidate"]["model.dsl"] != result["basis"]["inputs"]["spec"]:
            reasons.append("confirm_model_change")
        if alt.get("sources"):
            original = json.loads((args.propose/"plan.json").read_bytes())
            existing = {c.get("requirement") for c in original["cases"]}
            added = {k: v for k, v in alt["sources"]["requirements"].items() if k not in existing}
            if any(v["kind"] not in ("user", "spec") for v in added.values()):
                reasons.append("unsupported_requirement")
            if added or alt["sources"]["bindings"]:
                reasons.append("confirm_sources")
        if alt.get("sources", {}).get("observations"):
            reasons.append("confirm_observation_contract")
            add("observation_contract", "alternative", alt.get("driver_check", {}).get("status"), "driver_check", {
                "contract": "Confirm observable effects and exception classes against an independent source.",
                "overconstraint": "Try another permitted implementation. Avoid matching incidental error wording."})
    progress = None
    if history:
        row = history[-1]
        facts = dict(gaps=[(g["id"], g["fact"]) for g in gaps],
                     detected=row.get("detected"), comparable=row.get("comparable"),
                     preservation=row["preservation"], status=row["status"], reasons=reasons[:],
                     replay=alt.get("replay"), structure=row.get("structure"))
        if sample:
            facts["unit_sample"] = sample
        if "observations" in alt.get("driver_check", {}):
            facts["observations"] = alt["driver_check"]["observations"]
        row["evidence_digest"] = sha(json.dumps(facts, sort_keys=True).encode())
        row["gap_ids"] = sorted(g["id"] for g in gaps)
        if len(history) > 1:
            prev = history[-2]
            if "gap_ids" in prev:
                a, b = set(prev["gap_ids"]), set(row["gap_ids"])
                progress = dict(new=sorted(b-a), recurring=sorted(a & b), no_longer_reported=sorted(a-b))
            if prev.get("evidence_digest") == row["evidence_digest"]:
                reasons.append("no_new_evidence")
        if args.max_rounds and len(history) >= args.max_rounds:
            reasons.append("budget_exhausted")
    decision = dict(status="hold" if reasons else "review", reasons=reasons, auto_adopt=False,
                    delta=progress, structure=result["baseline"]["structure"],
                    candidate_replay=alt.get("replay"), protected=result.get("retention", {}).get("status"))
    result["diagnosis"] = dict(gaps=gaps, decision=decision)

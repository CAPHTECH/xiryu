"""Extract observations from saved native CLI reports without replaying drivers."""


def _fields(record, *names):
    if not isinstance(record, dict):
        raise ValueError("expected report object")
    return {name: record[name] for name in names if name in record}


def _conformance(doc):
    status = doc.get("status")
    if status not in ("CONFORMS", "CONFORMANCE_VIOLATED", "INCOMPLETE",
                      "COVERAGE_INSUFFICIENT", "INVALID_TRACE"):
        raise ValueError("unknown conformance status")
    report = _fields(doc, "schema", "status", "exit_code")
    if doc.get("violation"):
        report["violation"] = _fields(doc["violation"], "reason_code", "episode", "step")
    if "pbt" in doc:
        report["pbt"] = _fields(doc["pbt"], "properties", "shrink", "mutation")
        if "settings" in doc:
            report.update(_fields(doc["settings"], "seed", "pbt_strategy"))

    rows = []
    if "plan" in doc:
        plan = doc["plan"]
        cases = plan.get("results") if isinstance(plan, dict) else None
        if not isinstance(cases, list) or not all(isinstance(c, dict) for c in cases):
            raise ValueError("expected plan.results array of cases")
        report["results"] = [_fields(c, "id", "purpose", "status", "reason") for c in cases]
        statuses = [c.get("status") for c in cases]
        # Early termination leaves NOT_RUN entries. Only count reported violations.
        attempted = [s for s in statuses if s != "NOT_RUN"]
        if (status in ("CONFORMS", "CONFORMANCE_VIOLATED") and attempted
                and all(s in ("PASS", "CONFORMANCE_VIOLATED", "INCOMPLETE") for s in attempted)):
            rows.append(dict(path=["plan", "results"], observations=dict(
                global_failure=status == "CONFORMANCE_VIOLATED",
                case_failure="CONFORMANCE_VIOLATED" in statuses)))
    return dict(rows=rows, evidence=[report])


def _mutation(doc):
    if not isinstance(doc.get("variants"), list):
        raise ValueError("expected mutation variants")
    rows = []
    evidence = [_fields(doc, "schema", "source", "function", "exit_code", "truncated")]
    for variant in doc["variants"]:
        if not isinstance(variant, dict) or not isinstance(variant.get("id"), str):
            raise ValueError("expected mutation id")
        detail = _fields(variant, "id", "line", "before", "after", "build")
        observations = {}
        for method in ("unit", "fixed", "pbt"):
            if method in variant:
                result = variant[method]
                detail[method] = _fields(result, "outcome", "status", "reason", "case", "step")
                if result.get("outcome") in ("killed", "survived"):
                    observations[method + "_killed"] = result["outcome"] == "killed"
        evidence.append(detail)
        if observations:
            rows.append(dict(path=["variants", variant["id"]], observations=observations))
    return dict(rows=rows, evidence=evidence)


def extract(doc):
    """Return report evidence and separate per-run or per-edit observations."""
    if isinstance(doc, dict):
        schema = doc.get("schema")
        if schema == "xiryu-conformance/v1":
            return _conformance(doc)
        if schema == "xiryu-mutation/v1":
            return _mutation(doc)
        audit = doc.get("structure")
        if (schema == "xiryu-source-review/v1" and isinstance(audit, dict)
                and audit.get("result") in ("PASS", "FAIL")):
            report = _fields(doc, "schema", "source")
            report["structure"] = _fields(audit, "result", "summary", "repeatable", "commuting")
            return dict(rows=[], evidence=[report])
    raise ValueError("unsupported xiryu report")

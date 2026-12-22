"""Offline draft-2 inventory and call classification, independent of source language."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def fields(obj, keys):
    require(isinstance(obj, dict) and set(obj) == set(keys.split()), f"expected fields: {keys}")


def names(values):
    require(isinstance(values, list) and all(map(text, values)) and len(set(values)) == len(values),
            "expected distinct nonempty strings")


def facts(values):
    require(isinstance(values, dict) and all(text(k) and text(v) for k, v in values.items()),
            "expected string classifications")
    for key, value in values.items():
        if key.endswith("_form"):
            require(value in ("supplied", "omitted"), f"{key}: the _form suffix is reserved for supplied or omitted")
        if key.endswith("_effective"):
            require(value in ("null", "value"), f"{key}: the _effective suffix is reserved for null or value")


def inventory(doc):
    fields(doc, "schema target scope apis")
    require(doc["schema"] == "xiryu-api-inventory/draft-2" and text(doc["target"]), "bad inventory")
    fields(doc["scope"], "include exclude unresolved")
    for entries in doc["scope"].values():
        names(entries)
    require(isinstance(doc["apis"], list), "expected apis")
    seen = set()
    for api in doc["apis"]:
        review = api.get("review") if isinstance(api, dict) else None
        fields(api, "id origin review modes" + (" reason" if review == "excluded" else ""))
        require(text(api["id"]) and api["id"] not in seen and text(api["origin"]), "invalid API or origin")
        seen.add(api["id"])
        require(review in ("candidate", "included", "excluded"), "invalid review")
        if review == "excluded":
            require(text(api["reason"]), "exclusion needs a reason")
        modes = api["modes"]
        require(isinstance(modes, list) and bool(modes) == (review == "included"),
                "only included APIs must have modes")
        ids = set()
        for mode in modes:
            fields(mode, "id when actions")
            require(text(mode["id"]) and mode["id"] not in ids, "bad or duplicate mode")
            ids.add(mode["id"])
            facts(mode["when"])
            names(mode["actions"])
    return seen


def validate_calls(doc):
    fields(doc, "schema target run_id inventory_sha256 plan_sha256 report_sha256 calls")
    require(doc["schema"] == "xiryu-api-calls/draft-2" and isinstance(doc["calls"], list), "bad calls")
    for key in ("target", "run_id", "inventory_sha256", "plan_sha256", "report_sha256"):
        require(text(doc[key]), f"invalid {key}")
    for call in doc["calls"]:
        fields(call, "case step action api facts")
        require(all(text(call[k]) for k in ("case", "action", "api")) and
                type(call["step"]) is int and call["step"] > 0, "invalid call coordinates")
        facts(call["facts"])


def classify(when, observed):
    keys = list(when)
    missing = sorted(when.keys() - observed.keys())
    different = sorted(k for k in keys if k in observed and when[k] != observed[k])
    if missing:
        label = "incomplete_record"
        if len(keys) == 2 and len(missing) == 1 and not different:
            label = "first_key_only" if keys[0] in observed else "second_key_only"
    else:
        label = "different_call" if different else "full_call"
    return dict(event=label, missing=missing, different=different,
                observed={k: observed[k] for k in keys if k in observed})


def decide(api, mode, actions, planned, attempted, calls, conflict):
    """One condition. Preserve the classifier inputs separately from the decision."""
    row = dict(api=api["id"], origin=api["origin"], mode=mode and mode["id"],
               mapping=None, plan=None, runtime=None, evidence=[], trace=[])
    trace = row["trace"]

    def finish(event, status):
        trace.append(event)
        row["status"] = status
        if status in ("held", "unknown", "reached", "skipped", "different"):
            row["runtime"] = status
        return row

    if api["review"] == "candidate":
        return finish("defer_review", "candidate")
    if api["review"] == "excluded":
        row["reason"] = api["reason"]
        return finish("exclude_with_reason", "excluded")
    trace.append("include_mode")
    bound = set(mode["actions"])
    if not bound:
        row["mapping"] = "unmapped"
        return finish("no_action", "unmapped")
    if bound - actions:
        row.update(mapping="unresolved", unresolved=sorted(bound - actions))
        return finish("unknown_action", "unresolved")
    row["mapping"] = "bound"
    trace.append("bind_action")
    if planned is None:
        return finish("no_document", "no_plan")
    sites = [site for site in planned if site[2] in bound]
    row["plan"] = [dict(case=c, step=i, action=a) for c, i, a in sites]
    if not sites:
        return finish("no_occurrence", "absent")
    trace.append("plan_action")
    if conflict:
        row["reason"] = conflict
        return finish("cannot_join", "held")
    if attempted is None:
        return finish("no_execution_evidence", "unknown")
    actual = [s for s in sites if s in attempted]
    if not actual:
        return finish("all_unrun", "skipped")
    trace.append("observe_step")
    for site in actual:
        c, i, action = site
        observations = calls.get((*site, api["id"]), [])
        for values in observations or [None]:
            detail = (classify(mode["when"], values) if values is not None
                      else dict(event="incomplete_record", reason="no call record"))
            trace.append(detail["event"])
            row["evidence"].append(dict(case=c, step=i, action=action,
                                        outcome=attempted[site], **detail))
    trace.append("close_records")
    if "full_call" in trace:
        return finish("credit", "reached")
    if any(event in trace for event in ("first_key_only", "second_key_only", "incomplete_record")):
        return finish("insufficient", "unknown")
    return finish("mismatch", "different")

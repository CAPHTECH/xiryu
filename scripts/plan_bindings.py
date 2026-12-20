"""Optional per-reset aliases for trusted drivers. Concrete IDs never leave the driver."""
import re


class Bindings:
    def __init__(self, digest):
        self.document = dict(schema="xiryu-bindings/v1", plan_sha256=digest, cases=[])
        self.values = {}

    def reset(self, case):
        self.values.clear()
        self.events = []
        self.document["cases"].append(dict(id=case, events=self.events))

    def create(self, step, alias, value):
        if type(value) not in (str, int) or alias in self.values or value in self.values.values():
            raise ValueError("ambiguous binding")
        self.values[alias] = value
        self.events.append(dict(step=step, create=alias))

    def use(self, step, alias, value):
        actual = next((k for k, v in self.values.items() if type(value) is type(v) and v == value), None)
        self.events.append(dict(step=step, use=alias, actual=actual))


def analyze(doc, plan, digest, results=None):
    if (doc["schema"] != "xiryu-bindings/v1" or doc["plan_sha256"] != digest
            or not isinstance(doc["cases"], list)):
        raise ValueError("expected bindings for this plan")
    issues = []
    uses = matched = 0
    links = []
    for index, (case, row) in enumerate(zip(plan["cases"], doc["cases"], strict=True)):
        if row["id"] != case["id"] or not isinstance(row["events"], list):
            raise ValueError("bindings must follow plan resets")
        created = {}
        last = 0
        for event in row["events"]:
            step = event["step"]
            if type(step) is not int or not max(1, last) <= step <= len(case["steps"]):
                raise ValueError("invalid binding step")
            last = step
            if set(event) not in ({"step", "create"}, {"step", "use", "actual"}):
                raise ValueError("invalid binding event")
            alias = event.get("create", event.get("use"))
            if not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", alias):
                raise ValueError("invalid alias")
            if "create" in event:
                if alias in created:
                    raise ValueError("duplicate alias")
                if results and results[index]["observations"][step]["outcome"] != "applied":
                    raise ValueError("binding created on rejected action")
                created[alias] = step
                continue
            uses += 1
            if created.get(alias, step) >= step:
                reason = "unbound"
            elif event["actual"] != alias:
                reason = "wrong_binding" if event["actual"] in created else "unknown_value"
            else:
                links.append(dict(case=row["id"], alias=alias, producer=created[alias], consumer=step))
                matched += 1
                continue
            issues.append(dict(case=row["id"], step=step, reason=reason))
    return dict(status="hold" if issues else "observed" if uses else "unmeasured",
                scope="reported uses only", matched=matched, uses=uses, issues=issues, links=links)

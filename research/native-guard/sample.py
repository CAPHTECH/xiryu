"""Independent static reading of simple Compose healthcheck declarations."""
from collections import Counter
import re
import yaml


def review(root, report):
    counts = Counter()
    for unit in report["units"]:
        path = unit["unit"]
        raw = (root / path).read_text()
        if any(token in raw for token in ("<<:", "extends:", "include:", "&", "*")):
            continue
        try:
            obj = yaml.safe_load(raw)
        except yaml.YAMLError:
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("services"), dict):
            continue
        for name, service in obj["services"].items():
            if not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9]*", name):
                continue
            if not isinstance(service, dict):
                continue
            if "healthcheck" not in service:
                expected = "VIOLATION"
            else:
                check = service["healthcheck"]
                if not isinstance(check, dict) or not check.get("test") or "disable" in check:
                    continue
                if "NONE" in str(check["test"]):
                    continue
                expected = "VERIFIED"
            matches = [r for r in report["results"] if r["unit"] == path and
                       r["check"] == "compose.healthcheck" and
                       r["entity"] == f"svc_{name}_healthcheck"]
            if len(matches) == 1:
                counts[expected + "/" + matches[0]["status"]] += 1
            else:
                counts["unpaired"] += 1
    counts["total"] = sum(r["check"] == "compose.healthcheck" for r in report["results"])
    counts["unreviewed"] = counts["total"] - sum(v for k, v in counts.items() if "/" in k)
    return counts

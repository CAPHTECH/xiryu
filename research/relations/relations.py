"""Small, typed observation checks. The caller supplies the meaning of the fields."""
from collections import Counter
import json

RULES = {
    "correspondence": ("member readable", "存在するなら読める必要がありますか？"),
    "agreement": ("left right", "同じ時点で両方の値は一致する必要がありますか？"),
    "preservation": ("aborted before after", "中断時は以前の値を復元する必要がありますか？"),
    "inverse": ("forward inverse", "逆方向も同じ組と重複数を示す必要がありますか？"),
    "order": ("keys values items", "同じ位置のキーと値を組にすると項目列と一致しますか？"),
    "aggregate": ("count items", "件数に含める対象は列挙した項目と同じですか？"),
    "attribution": ("global_failure cases", "対象ケースの違反と全体の違反は同値で、対象外には帰属しない必要がありますか？"),
}


def token(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def pairs(values):
    return isinstance(values, list) and all(isinstance(p, list) and len(p) == 2 for p in values)


def holds(kind, args):
    a, b, *tail = args
    if kind == "agreement":
        return token(a) == token(b)
    if kind == "correspondence" and type(a) is bool and type(b) is bool:
        return b if a else None
    if kind == "preservation" and type(a) is bool:
        return token(b) == token(tail[0]) if a else None
    if kind == "inverse" and pairs(a) and pairs(b):
        return Counter(token([v, k]) for k, v in a) == Counter(map(token, b))
    if kind == "order" and isinstance(a, list) and isinstance(b, list) and pairs(tail[0]):
        return len(a) == len(b) and token(list(zip(a, b))) == token(tail[0])
    if kind == "aggregate" and type(a) is int and isinstance(b, list):
        return a == len(b)
    if kind == "attribution" and type(a) is bool and isinstance(b, list):
        if all(isinstance(c, dict) and type(c.get("eligible")) is bool and
               type(c.get("failed")) is bool for c in b):
            return (a == any(c["failed"] for c in b)
                    and all(c["eligible"] or not c["failed"] for c in b))
    raise ValueError("incompatible observations")


def inspect_rows(rows, kinds=None):
    """Rows have a path and a snapshot. Preserve the first mismatch for each relation."""
    reports = {}
    names = {key for row in rows for key in row["observations"]}
    for kind in RULES if kinds is None else kinds:
        raw, question = RULES[kind]
        fields = raw.split()
        if kinds is None and not names.issuperset(fields):
            continue
        report = reports[kind] = dict(fields=fields, question=question, checked=0,
                                      missing=0, inactive=0, conflicts=0)
        for row in rows:
            state = row["observations"]
            try:
                values = {field: state[field] for field in fields}
                matches = holds(kind, list(values.values()))
            except (KeyError, ValueError):
                report["missing"] += 1
                continue
            if matches is None:
                report["inactive"] += 1
                continue
            report["checked"] += 1
            if not matches:
                report["conflicts"] += 1
                report.setdefault("first", {"path": row["path"], "observations": values})
        report["status"] = ("CONFLICT" if report["conflicts"] else
                            "UNCHECKED" if not report["checked"] else
                            "PARTIAL" if report["missing"] else "AGREE_ON_CHECKED")
    return reports

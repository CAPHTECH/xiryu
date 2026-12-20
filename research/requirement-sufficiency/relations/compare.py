"""Check named projections of independent runs. No dynamic expression evaluation."""
import json


def same(a,b):
    # Inputs are JSON values. Equality must distinguish false, zero and null.
    return json.dumps(a,sort_keys=True,allow_nan=False) == json.dumps(b,sort_keys=True,allow_nan=False)


def compare(rules, mode, observe):
    differences = {}
    for kind, name, left, right, source, *guard in rules:
        if guard and mode not in guard:
            continue
        if not source:
            raise ValueError("missing requirement source")
        values = []
        for endpoint in (left,right):
            try:
                values.append(observe(endpoint))
            except Exception as exc:
                differences[name] = dict(error=type(exc).__name__, endpoint=endpoint)
                break
        else:
            if not same(*values):
                differences[name] = dict(left=values[0],right=values[1])
    return differences

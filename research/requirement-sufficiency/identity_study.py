"""Synthetic elicitation, model checks and implementation replay for two orders."""
import argparse
from itertools import combinations, product
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from identity.service import Dispatch
from probe import CLI, HERE, run

DATA = HERE/"identity"
WORDS = ["".join(seq) for seq in product("ab", repeat=3)]


def keys(fields, first, rows):
    """Inclusion-minimal equality keys consistent with the supplied example labels."""
    candidates = []
    for size in range(1, len(fields)+1):
        for group in combinations(range(len(fields)), size):
            if any(set(key).issubset(group) for key in candidates):
                continue
            if all((1 if all(first[i] == other[i] for i in group) else 2) == count
                   for _, other, count in rows):
                candidates.append(group)
    return [[fields[i] for i in group] for group in candidates]


def validate_keys(fields, first, rows, candidates):
    # Represent a pair of real keys by A,A or A,B and read the model's actual count.
    counts = {}
    for action in ("notify_a", "notify_b"):
        doc = run("capability", DATA/"orders.dsl", "--capability", f"pair: notify_a -> {action}")
        counts[action] = doc["checks"][0]["witness"][-1]["state"]["total"]
    mismatches = {}
    for key in candidates:
        errors = []
        for name, event, count in rows:
            equal = all(event[fields.index(f)] == first[fields.index(f)] for f in key)
            if counts["notify_a" if equal else "notify_b"] != count:
                errors.append(name)
        mismatches["+".join(key)] = errors
    return mismatches


def infer():
    data = json.loads((DATA/"examples.json").read_bytes())
    first, fields, rows = data["first"], data["fields"], data["examples"]
    expanded = rows + data["challenges"]
    # The coarse input is always two notifications for this customer.
    visible = ["customer", "event_id"]
    indices = [fields.index(f) for f in visible]
    seen = {}
    for name, event, count in expanded:
        observation = tuple(event[i] for i in indices)
        if observation in seen and seen[observation][1] != count:
            collision = [seen[observation], [name, count]]
            break
        seen[observation] = [name, count]
    else:
        raise ValueError("expected a pair requiring different outcomes")
    # A split shipment for the same order may require two dispatches.
    # Deliberately withhold its distinguishing line identifier first.
    with_split = expanded + [data["split"]]
    if fields[-1] != "line":
        raise ValueError("expected the extra line identifier last")
    initial = keys(fields[:-1], first, rows)
    refined = keys(fields[:-1], first, expanded)
    final = keys(fields, first, with_split)
    return dict(visible=visible, collision=collision, initial_keys=initial,
                challenged_keys=refined, missing_line=keys(fields[:-1], first, with_split),
                supplied_line=final,
                model_mismatches=validate_keys(fields, first, with_split, initial + final))


def model_checks(name):
    model = DATA/f"{name}.dsl"
    check = run("check", model)
    caps = run("capability", model, "--req", DATA/"positive.txt")
    if check["status"] != "VERIFIED" or caps["status"] != "SATISFIED":
        raise ValueError("model failed baseline checks")
    pairs = {}
    for inputs in ("notify_a,notify_a", "notify_a,notify_b"):
        doc = run("ambiguity", model, "--input-actions", "notify_a,notify_b,close,stay",
                  "--observe", "total", "--inputs", inputs)
        pairs[inputs] = doc["status"]
    return dict(check=check["status"], capabilities=caps["detail"], ambiguity=pairs)


def direct(policy, words):
    for word in words:
        target = Dispatch(policy)
        expected = []
        for key in word:
            if key not in expected:
                expected.append(key)
            target.notify(key)
            if target.log != expected:
                return word
    return None


def replay(policy, model, obs, path):
    cmd = shlex.join([sys.executable, "-B", str(DATA/"service.py"), policy,
                      "full" if obs == "full" else "total"])
    proc = subprocess.run([CLI, "conformance", "--domain", "workflow", DATA/f"{model}.dsl",
                           DATA/f"{obs}.toml", "--cmd", cmd, "--check-properties", "--plan", path, "--json"],
                          capture_output=True, timeout=30)
    if proc.returncode not in (0, 1):
        raise ValueError(proc.stderr[:300])
    doc = json.loads(proc.stdout)
    if proc.returncode == 0 and doc["status"] == "CONFORMS" and doc["stats"]["steps"] == 3 * len(WORDS):
        return None
    failure = doc.get("violation") or {}
    if (proc.returncode == 1 and doc["status"] == "CONFORMANCE_VIOLATED"
            and failure.get("reason_code") == "EFFECT_MISMATCH"):
        return dict(word=WORDS[failure["episode"]], step=failure["step"], observed=failure["observed"])
    raise ValueError(f"unscored outcome: {doc['status']}, {failure.get('reason_code')}")


def experiment(folder):
    result = dict(inference=infer(), models={s: model_checks(s) for s in ("aggregate", "orders")})
    cases = [dict(id=word, purpose="required_path", steps=[dict(action="notify_"+k) for k in word])
             for word in WORDS]
    path = folder/"plan.json"
    path.write_text(json.dumps(dict(schema="xiryu-test-plan/v1", domain="workflow", cases=cases)))
    rows = {}
    for policy in ("correct", "always", "global", "swap", "last_only"):
        row = rows[policy] = dict(unit=direct(policy, ["aa", "ab"]), equal_inputs=direct(policy, WORDS))
        for label, model, obs in (("aggregate", "aggregate", "total"),
                                  ("keyed_total", "orders", "hidden"), ("keyed_full", "orders", "full")):
            first = replay(policy, model, obs, path)
            if replay(policy, model, obs, path) != first:
                raise ValueError("unstable replay")
            row[label] = first
    if any(v is not None for v in rows["correct"].values()):
        raise ValueError("reference rejected")
    result["first_failures"] = rows
    result["detected"] = {method: [policy for policy, row in rows.items() if row[method] is not None]
                          for method in rows["correct"]}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = experiment(Path(tmp))
    if args.verify:
        if result != json.loads((DATA/"results.json").read_bytes()):
            raise SystemExit("identity results changed")
        print("Matched identity and replay controls.")
    else:
        print(json.dumps(result, indent=2))

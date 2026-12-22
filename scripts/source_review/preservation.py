"""Compare deterministic protocol models over the original action alphabet."""
import tomllib

import native


def load(args):
    properties = {" ".join(line.partition("#")[0].split()) for line in native.read(args.spec).splitlines()}
    properties = {line for line in properties if line.startswith(("invariant ", "never "))}
    return native.Model(args), properties, tomllib.loads(native.read(args.obs).lstrip("\ufeff")).get("map", {})


def initial(model):
    if any(role != "input" for role in model.roles.values()) or not model.explore():
        raise ValueError("requires input actions and at most 1024 state assignments")
    if len(model.initial) != 1:
        raise ValueError("requires one initial state")
    return model.initial[0]


def compare(original, candidate):
    old, props, mapping = load(original)
    new, revised, projection = load(candidate)
    # A bounded check and an induction proof can both report VERIFIED.
    if new.mode == "bmc" and (old.mode != "bmc" or new.steps < old.steps):
        return dict(status="changed", reason="weaker verification scope",
                    original=dict(mode=old.mode, steps=old.steps),
                    candidate=dict(mode=new.mode, steps=new.steps))
    missing = sorted(props-revised)
    changed = sorted(k for k, v in mapping.items() if projection.get(k) != v)
    removed = sorted(old.roles.keys()-new.roles.keys())
    if missing or changed or removed:
        return dict(status="changed", properties=missing, observations=changed, actions=removed)
    queue = [(initial(old), initial(new), [])]
    added = sorted(new.roles.keys()-old.roles.keys())
    # A new action can move to a different old state. Check the continuation there.
    names = tuple(old.states[0])

    def project(values):
        return tuple((type(values.get(k)), values.get(k)) for k in names)

    states = {project(s): i for i, s in enumerate(old.states)}
    seen = set()
    for left, right, path in queue:
        if (left, right) in seen:
            continue
        seen.add((left, right))
        if len(seen) > 1024:
            raise ValueError("more than 1024 reachable pairs")
        projected = new.states[right]
        for name, value in old.states[left].items():
            if name not in projected or type(value) is not type(projected[name]) or value != projected[name]:
                return dict(status="changed", path=path, variable=name, before=value, after=projected.get(name))
        for label, a in old.next[left].items():
            b = new.next[right][label]
            if len(a) > 1 or len(b) > 1:
                raise ValueError("requires deterministic transitions")
            if bool(a) != bool(b):
                return dict(status="changed", path=path+[label], enabled_before=bool(a), enabled_after=bool(b))
            if a:
                queue.append((a[0], b[0], path+[label]))
        for label in added:
            successors = new.next[right][label]
            if len(successors) > 1:
                raise ValueError("requires deterministic transitions")
            for nxt in successors:
                match = states.get(project(new.states[nxt]))
                if match is None:
                    return dict(status="changed", path=path+[label], reason="no original state")
                queue.append((match, nxt, path+[label]))
    result = dict(status="preserved", pairs=len(seen))
    if added:
        result["added"] = added
    return result

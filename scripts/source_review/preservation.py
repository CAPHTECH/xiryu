"""Compare deterministic protocol models over the original action alphabet."""
import tomllib

import dsfl_plan as plans


def load(args):
    text = plans.runner._read_input(args.spec)
    base, name = plans.runner.include_base(args.spec)
    spec, _, naming, roles, _ = plans.cf.load_declarative_conformance_spec(
        text, args.domain, base_dir=base, source_name=name)
    raw = plans.runner._read_input(args.obs)
    obs = plans.cf.tr.load_obs(raw, spec, str(args.obs), naming=naming)
    model = plans.cf._Model(spec, obs, roles, naming)
    properties = {" ".join(line.partition("#")[0].split()) for line in text.splitlines()}
    properties = {line for line in properties if line.startswith(("invariant ", "never "))}
    return model, properties, tomllib.loads(raw.lstrip("\ufeff")).get("map", {})


def initial(model):
    states = model.all_states(1024)
    if states is None or any(role != "input" for role in model.roles.values()):
        raise ValueError("requires input actions and at most 1024 state assignments")
    starts = [s for s in states if all(plans.cf.domain_tv._eval_a(i, s, None) for i in model.spec.inits)]
    if len(starts) != 1:
        raise ValueError("requires one initial state")
    return starts[0]


def compare(original, candidate):
    old, props, mapping = load(original)
    new, revised, projection = load(candidate)
    # A bounded check and an induction proof can both report VERIFIED.
    if new.spec.mode == "bmc" and (old.spec.mode != "bmc" or new.spec.steps < old.spec.steps):
        return dict(status="changed", reason="weaker verification scope",
                    original=dict(mode=old.spec.mode, steps=old.spec.steps),
                    candidate=dict(mode=new.spec.mode, steps=new.spec.steps))
    missing = sorted(props-revised)
    changed = sorted(k for k, v in mapping.items() if projection.get(k) != v)
    removed = sorted(old.to_internal.keys()-new.to_internal.keys())
    if missing or changed or removed:
        return dict(status="changed", properties=missing, observations=changed, actions=removed)
    queue = [(initial(old), initial(new), [])]
    added = sorted(new.to_internal.keys()-old.to_internal.keys())
    if added:
        # A new action can move to a different old state. Check the continuation there.
        possible = old.all_states(1024)
        names = tuple(old.pub_state(queue[0][0]))

        def project(values):
            return tuple((type(values.get(k)), values.get(k)) for k in names)

        states = {project(old.pub_state(s)): s for s in possible}
    seen = set()
    for left, right, path in queue:
        key = (plans.cf._key(left, old.names), plans.cf._key(right, new.names))
        if key in seen:
            continue
        seen.add(key)
        if len(seen) > 1024:
            raise ValueError("more than 1024 reachable pairs")
        projected = new.pub_state(right)
        for name, value in old.pub_state(left).items():
            if name not in projected or type(value) is not type(projected[name]) or value != projected[name]:
                return dict(status="changed", path=path, variable=name, before=value, after=projected.get(name))
        for label, act in old.to_internal.items():
            a = old.successors(act, left)
            b = new.successors(new.to_internal[label], right)
            if len(a) > 1 or len(b) > 1:
                raise ValueError("requires deterministic transitions")
            if bool(a) != bool(b):
                return dict(status="changed", path=path+[label], enabled_before=bool(a), enabled_after=bool(b))
            if a:
                queue.append((a[0], b[0], path+[label]))
        for label in added:
            successors = new.successors(new.to_internal[label], right)
            if len(successors) > 1:
                raise ValueError("requires deterministic transitions")
            for nxt in successors:
                match = states.get(project(new.pub_state(nxt)))
                if match is None:
                    return dict(status="changed", path=path+[label], reason="no original state")
                queue.append((match, nxt, path+[label]))
    result = dict(status="preserved", pairs=len(seen))
    if added:
        result["added"] = added
    return result

"""Serial request selection only. Conformance owns the process, observations and verdicts."""
import runner


def random_action(rng, model, drivable, ep, stats):
    enabled_some, disabled = [], []
    for a in drivable:
        pool = enabled_some if any(model.guard(a, s) for s in ep.belief) else disabled
        pool.append(a)
    if not enabled_some:
        if ep.deadlock_probed:
            return None  # abstract deadlock: one negative probe was made, end the episode
        ep.deadlock_probed = True
    if enabled_some and (not disabled or rng.random() < 0.8):
        unapplied = [a for a in enabled_some if stats[a]["applied"] == 0]
        pool = unapplied if unapplied and rng.random() < 0.5 else enabled_some
    elif disabled:
        pool = disabled
    else:
        return None
    return rng.choice(pool)


class Guidance:
    """Serial request priorities. Only observed singleton states contribute to the map."""

    def __init__(self, model, drivable, focus, unit=None):
        self.model = model
        self.actions = drivable
        self.focus = model.to_internal.get(focus) if focus is not None else None
        if focus is not None and self.focus not in drivable:
            raise runner.XiryuError("--mutation-action must be a drivable public action")
        self.visits = {}
        self.probes = 0
        self.total = dict.fromkeys(drivable, 0)
        self.unit = unit
        if unit is not None:
            def resolve(name):
                action = model.to_internal.get(name)
                if action not in drivable:
                    raise runner.XiryuError("unit review contains an undrivable action")
                return action

            self.targets = {resolve(a) for a in unit["actions"]}
            self.follow = {}
            for a, b in unit["pairs"]:
                self.follow.setdefault(resolve(a), set()).add(resolve(b))
            self.attempted_pairs = set()
            self.remaining = {}
            self.direct = 0

    def unit_choice(self, ep, key, counts, enabled, rng):
        if key not in self.remaining:
            self.remaining[key] = self.targets.intersection(enabled)
        # Leave ordinary coverage (including negative probes) a chance even
        # when every new state has the same set of enabled hints.
        if rng.random() >= 0.5:
            return None
        # Try a missing successor even if it was tried after another predecessor.
        last = ep.log[-1]
        previous = self.model.to_internal.get(last.get("action"))
        if last.get("outcome") == "applied" and previous in self.follow:
            choices = [a for a in enabled if a in self.follow[previous]
                       and (key, previous, a) not in self.attempted_pairs]
            if choices:
                action = self.least_tried(choices, counts, rng)
                self.attempted_pairs.add((key, previous, action))
                return action
        unseen = [a for a in enabled if a not in counts]
        choices = [a for a in unseen if a in self.targets] or [a for a in unseen if a in self.follow]
        if choices:
            self.direct += 1
            return self.least_tried(choices, self.total, rng)
        return None

    def choose(self, ep, rng):
        # For ambiguous beliefs the caller keeps the ordinary belief-aware generator.
        state = ep.belief[0]
        key = tuple(state[name] for name in self.model.names)
        counts = self.visits.setdefault(key, {})
        enabled, disabled = [], []
        for a in self.actions:
            (enabled if self.model.guard(a, state) else disabled).append(a)
        if not enabled:
            if ep.deadlock_probed:
                return None
            ep.deadlock_probed = True

        # Revisit the mutation site once per new pre-state, including the first
        # state in which the guard stops holding. Then explore other transitions.
        preferred = self.unit_choice(ep, key, counts, enabled, rng) if self.unit is not None else None
        if preferred is not None:
            action = preferred
        elif self.focus is not None and self.focus not in counts:
            action = self.focus
        else:
            previous = self.model.to_internal.get(ep.log[-1].get("action"))
            if previous in disabled and previous not in counts and ep.log[-1]["outcome"] == "applied":
                action = previous
            else:
                # Keep negative probes, with a bias toward previously unseen edges.
                negative = [a for a in disabled if a not in counts]
                if not enabled or (negative and rng.random() < 0.2):
                    pool = negative or disabled
                else:
                    new = [a for a in enabled if not self.total[a]]
                    pool = new or enabled
                action = self.least_tried(pool, counts, rng)
        if self.unit is not None:
            self.remaining[key].discard(action)
        counts[action] = counts.get(action, 0) + 1
        self.probes += 1
        self.total[action] += 1
        return action

    @staticmethod
    def least_tried(pool, counts, rng):
        fewest = min(counts.get(a, 0) for a in pool)
        return rng.choice([a for a in pool if counts.get(a, 0) == fewest])

    def summary(self):
        result = dict(source_states=len(self.visits), state_action_pairs=sum(map(len, self.visits.values())),
                      guided_requests=self.probes)
        if self.unit is not None:
            examples = []
            for key, actions in self.remaining.items():
                if actions and len(examples) < 3:
                    examples.append(dict(state=self.model.pub_state(dict(zip(self.model.names, key))),
                                         actions=sorted(self.model.pub(a) for a in actions)))
            result["unit"] = dict(untried_state_actions=sum(map(len, self.remaining.values())), examples=examples,
                                  arm=self.unit["arm"], actions=self.unit["actions"], pairs=self.unit["pairs"],
                                  action_requests=self.direct, pair_requests=len(self.attempted_pairs))
        return result


class Search:
    """One seeded campaign. Selection resumes only after the caller checks the previous reply."""

    def __init__(self, model, drivable, rng, stats, strategy, focus, unit=None):
        self.model = model
        self.actions = drivable
        self.rng = rng
        self.stats = stats
        self.labels = {a: {"action": model.pub(a)} for a in drivable}
        self.guidance = Guidance(model, drivable, focus, unit) if strategy != "random" else None

    def steps(self, ep, depth, case, result):
        for _ in range(depth):
            if self.guidance is not None and len(ep.belief) == 1:
                action = self.guidance.choose(ep, self.rng)
            else:
                action = random_action(self.rng, self.model, self.actions, ep, self.stats)
            if action is None:
                break
            step = self.labels[action]
            case["steps"].append(step)
            result["planned"] += 1
            yield step

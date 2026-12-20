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

    def __init__(self, model, drivable, focus):
        self.model = model
        self.actions = drivable
        self.focus = model.to_internal.get(focus) if focus is not None else None
        if focus is not None and self.focus not in drivable:
            raise runner.XiryuError("--mutation-action must be a drivable public action")
        self.visits = {}
        self.probes = 0
        self.total = dict.fromkeys(drivable, 0)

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
        if self.focus is not None and self.focus not in counts:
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
        counts[action] = counts.get(action, 0) + 1
        self.probes += 1
        self.total[action] += 1
        return action

    @staticmethod
    def least_tried(pool, counts, rng):
        fewest = min(counts.get(a, 0) for a in pool)
        return rng.choice([a for a in pool if counts.get(a, 0) == fewest])

    def summary(self):
        return dict(source_states=len(self.visits), state_action_pairs=sum(map(len, self.visits.values())),
                    guided_requests=self.probes)


class Search:
    """One seeded campaign. Selection resumes only after the caller checks the previous reply."""

    def __init__(self, model, drivable, rng, stats, strategy, focus):
        self.model = model
        self.actions = drivable
        self.rng = rng
        self.stats = stats
        self.labels = {a: {"action": model.pub(a)} for a in drivable}
        self.guidance = Guidance(model, drivable, focus) if strategy != "random" else None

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

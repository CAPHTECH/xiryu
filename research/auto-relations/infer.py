"""Infer hypotheses from names and repeated snapshots without deciding policy."""
from itertools import combinations
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "relations"))
from relations import RULES, holds, inspect_rows, pairs, token


def words(name):
    return set(re.findall("[a-z0-9]+", re.sub("([a-z])([A-Z])", r"\1_\2", name).lower()))


def stem(word):
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith(("ss", "us")):
        return word[:-1]
    return word


def infer(rows, inventory=()):
    samples = {}
    for row in rows:
        for name, value in row["observations"].items():
            samples.setdefault(name, []).append(value)
    names = sorted(set(inventory) | set(samples))
    tags = {name: words(name) for name in names}
    hypotheses = {}

    def add(kind, *fields, reason):
        if len(set(fields)) == len(fields):
            hypotheses.setdefault((kind, *fields), reason)

    def tagged(*tokens):
        return [n for n in names if tags[n].intersection(tokens)]

    # Canonical roles are useful but are not required.
    for kind, (roles, _) in RULES.items():
        if set(roles.split()) <= set(names):
            add(kind, *roles.split(), reason="roles")
    for a, b in combinations(names, 2):
        common = tags[a] & tags[b]
        if common & {"failure", "failed", "violation", "killed", "passed"}:
            add("agreement", a, b, reason="shared outcome")
    for a in tagged("member", "present", "contains", "exists"):
        for b in tagged("readable", "original", "found"):
            add("correspondence", a, b, reason="presence and read")
    for a in tagged("abort", "aborted", "rollback"):
        for b in tagged("before"):
            after = b.replace("before", "after")
            if after in names:
                add("preservation", a, b, after, reason="before and after")
    for a in tagged("keys"):
        for b in tagged("values"):
            for c in tagged("items", "entries", "forward"):
                add("order", a, b, c, reason="views")

    # A data-only hypothesis needs repeated support across different values.
    # Never select it solely because the two names are available.
    def supported(kind, a, b):
        distinct = set()
        matched = checked = 0
        for row in rows:
            state = row["observations"]
            if a not in state or b not in state:
                continue
            try:
                ok = holds(kind, [state[a], state[b]])
            except ValueError:
                continue
            checked += 1
            if ok:
                distinct.add(token(state[a]))
                matched += 1
        return matched >= 3 and len(distinct) >= 2 and matched * 4 >= checked * 3

    for a, b in combinations(sorted(samples), 2):
        x, y = samples[a], samples[b]
        if supported("agreement", a, b):
            add("agreement", a, b, reason="repeated equality")
        if any(pairs(v) and v for v in x) and any(pairs(v) and v for v in y):
            if supported("inverse", a, b):
                add("inverse", a, b, reason="reversed pairs")
        for count, items in ((a, b), (b, a)):
            if (any(type(v) is int for v in samples[count]) and
                    any(isinstance(v, list) for v in samples[items])):
                # Name evidence can surface a persistent disagreement as well.
                stems = {stem(s) for s in tags[count] - {"count", "number", "size", "num", "len", "of"}}
                related = {s for s in stems if len(s) > 1} & {stem(s) for s in tags[items]}
                if related and tags[count] & {"count", "number", "size", "num", "len"}:
                    add("aggregate", count, items, reason="count and collection")
                elif supported("aggregate", count, items):
                    add("aggregate", count, items, reason="repeated length")
    return hypotheses


def measure(rows, hypothesis):
    kind, *fields = hypothesis
    mapping = dict(zip(RULES[kind][0].split(), fields, strict=True))
    projected = [{"path": row["path"], "observations": {
        k: row["observations"][v] for k, v in mapping.items() if v in row["observations"]}}
        for row in rows]
    return inspect_rows(projected, [kind])[kind]

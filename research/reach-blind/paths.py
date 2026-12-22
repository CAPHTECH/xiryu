"""Enumerate simple paths on tiny graphs, independently of NetworkX."""
from collections import defaultdict


def paths(edges, directed, start, end):
    adj = defaultdict(dict)
    for u, v, w in edges:
        adj[u][v] = w
        if not directed:
            adj[v][u] = w

    def visit(path, cost):
        if path[-1] == end:
            yield cost, path
            return
        for node, weight in adj[path[-1]].items():
            if node not in path:
                yield from visit(path + [node], cost + weight)

    return sorted(visit([start], 0))


def validate(initial, proposed):
    for template, case in zip(initial, proposed, strict=True):
        if case != dict(template, edges=case["edges"]):
            raise ValueError("only edges may change")
        edges = case["edges"]
        seen = set()
        if not isinstance(edges, list) or len(edges) > 12:
            raise ValueError("edge budget exceeded")
        for u, v, w in edges:
            key = (u, v) if case["directed"] else tuple(sorted([u, v]))
            if not all(type(n) is int for n in (u, v, w)) or not (0 <= u < 6 and 0 <= v < 6):
                raise ValueError("invalid edge")
            if u == v or key in seen:
                raise ValueError("expected a simple graph")
            seen.add(key)
            if case["method"] == "bellman_ford_path":
                if not case["directed"] or u >= v or w > 6:
                    raise ValueError("expected a weighted DAG")
            elif not int(not case["directed"]) <= w <= 6:
                raise ValueError("bad weight")
            if case["method"] == "single_source_shortest_path_length" and w != 1:
                raise ValueError("expected unit weights")

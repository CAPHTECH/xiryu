"""Execute a fixed public query and independently check its result."""
import json
import sys

from paths import paths


def query(case):
    import networkx as nx
    method, edges, directed, target = (case[k] for k in ("method", "edges", "directed", "target"))
    g = nx.DiGraph() if directed else nx.Graph()
    g.add_nodes_from(range(6))
    g.add_weighted_edges_from(edges)
    actual = list(g.edges(data="weight"))
    choices = paths(actual, g.is_directed(), 0, target)
    best = choices[0][0] if choices else None
    optimal = [p for d, p in choices if d == best]
    before = dict(cost=best, ties=len(optimal), paths=len(choices),
                  hops=min((len(p) - 1 for p in optimal), default=None))
    args = dict(source=0, target=target, directed=g.is_directed())
    event = dict(call=method, args=args, before=before)
    try:
        if method == "all_shortest_paths":
            observed = sorted(nx.all_shortest_paths(g, 0, target, weight="weight"))
            ok = observed == optimal
        elif method == "bidirectional_dijkstra":
            cost, path = nx.bidirectional_dijkstra(g, 0, target)
            observed = [cost, path]
            ok = cost == best and path in optimal
        elif method == "shortest_path_length":
            observed = nx.shortest_path_length(g, 0, target, weight="weight")
            ok = observed == best
        elif method in ("astar_path", "dijkstra_path", "bellman_ford_path", "shortest_path"):
            observed = getattr(nx, method)(g, 0, target, weight="weight")
            ok = observed in optimal
        elif method in ("single_source_dijkstra_path_length", "single_source_shortest_path_length"):
            weighted = method == "single_source_dijkstra_path_length"
            if not weighted:
                if any(w != 1 for _, _, w in actual):
                    raise ValueError("expected unit weights")
            observed = getattr(nx, method)(g, 0, cutoff=3).get(target)
            ok = observed == (best if best is not None and best <= 3 else None)
        else:
            raise ValueError(method)
    except nx.NetworkXNoPath:
        observed = "NetworkXNoPath"
        ok = not choices and not method.startswith("single_source")
    except Exception as exc:
        return dict(event, error=type(exc).__name__)
    return dict(event, after=dict(correct=ok, observed=observed, optimal=optimal))


if __name__ == "__main__":
    print(json.dumps([query(case) for case in json.load(sys.stdin)]))

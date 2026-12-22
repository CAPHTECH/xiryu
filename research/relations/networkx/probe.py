"""Blind histories. Read NetworkX from the caller's PYTHONPATH."""
import json

import networkx as nx


def observer(view, target):
    multi = view.is_multigraph()
    directed = view.is_directed()
    edges = view.edges
    data = edges(data=True, **({"keys": True} if multi else {}))
    degree = view.degree
    weighted = view.degree(weight="weight")
    adj = view.adj
    pred = view.pred if directed else adj

    def incidence(mapping):
        return [[u, v] for u, nbrs in mapping.items() for v, d in nbrs.items()
                for _ in (d if multi else [None])]

    def snapshot():
        items = [[list(e[:-1]), dict(e[-1])] for e in data]
        totals = {n: [0, 0] for n in view}
        loops = []
        for edge, attrs in items:
            u, v = edge[:2]
            if u == v:
                loops.append(edge)
            for n in (u, v):
                totals.setdefault(n, [0, 0])
                totals[n][0] += 1
                totals[n][1] += attrs.get("weight", 1)
        return dict(
            member=target in edges,
            readable=view.get_edge_data(*target) is not None,
            keys=[list(e) for e in edges.keys()],
            values=[dict(d) for d in edges.values()],
            items=items,
            count=view.number_of_edges(),
            forward=incidence(adj),
            inverse=incidence(pred),
            left=[len(edges), len(data), sorted(map(list, degree)),
                  sorted(map(list, weighted)),
                  sorted(map(list, nx.selfloop_edges(view, keys=multi)))],
            right=[len(items), len(items),
                   sorted([n, d] for n, (d, _) in totals.items()),
                   sorted([n, w] for n, (_, w) in totals.items()), sorted(loops)],
        )

    return snapshot


def history(cls, mode):
    g = cls()
    multi = g.is_multigraph()
    directed = g.is_directed()

    def edge(u, v, key=7):
        return (u, v, key) if multi else (u, v)

    primary = edge(0, 1)
    hidden = edge(1, 2)
    g.add_nodes_from(range(5))
    g.add_edge(*primary, weight=3)
    g.add_edge(*hidden)
    g.add_edge(*edge(2, 2), weight=0)
    g.add_edge(*edge(3, 0), weight=4)
    if multi:
        g.add_edge(*edge(0, 1, 0), weight=2)
        g.add_edge(*edge(2, 2, 0))

    target = primary
    nodes = set(range(5))
    if mode == "reset":
        view = g
    elif mode == "filter":
        view = nx.restricted_view(g, [3], [hidden]).subgraph([0, 1, 2])
        nodes = {0, 1, 2}
        if directed:
            view = view.reverse(copy=False)
            target = edge(1, 0)
    else:
        view = g.to_undirected(as_view=True) if directed else g.to_directed(as_view=True)

    observe = observer(view, target)
    path = [cls.__name__, mode]
    base, rows = [], []

    def record(action, present):
        path.append(action)
        if set(view.nodes) != nodes:
            base.append(f"{len(rows)}:nodes")
        if view.has_edge(*target) != present:
            base.append(f"{len(rows)}:target")
        rows.append(dict(path=path.copy(), observations=observe()))

    record("seed", True)
    if mode == "reset":
        g.remove_edges_from([primary, edge(4, 0)])
        record("remove primary and absent edge", False)
        g.clear_edges()
        record("clear edges", False)
        g.add_weighted_edges_from([(1, 1, 6), (2, 0, -1)])
        record("add weighted loop and link", False)
        g.clear()
        nodes.clear()
        record("clear graph", False)
        g.add_edge(*primary)
        nodes.update([0, 1])
        record("rebuild primary", True)
    elif mode == "filter":
        g.edges[primary]["weight"] = -2
        record("edit primary weight", True)
        g.add_edge(*edge(2, 1, 9), weight=5)
        g.add_edge(*edge(0, 4))
        record("add return and outside edges", True)
        g.remove_node(1)
        nodes.remove(1)
        record("remove endpoint", False)
        g.add_edge(*hidden)
        nodes.add(1)
        record("restore endpoint via hidden edge", False)
        g.add_edge(*primary, weight=8)
        record("restore primary", True)
    else:
        g.add_edge(*edge(1, 0), weight=3)
        record("add opposite orientation", True)
        g.remove_edge(*primary)
        record("remove original orientation", directed)
        g.remove_nodes_from([2, 4])
        nodes.difference_update([2, 4])
        record("drop loop node and isolate", directed)
        g.add_edges_from([(0, 0), (1, 3)])
        record("bulk insert loop and link", directed)
        g.add_edge(*primary, weight=3)
        record("restore primary", True)
    return dict(base=base, rows=rows)


def run(cls, mode):
    try:
        return history(cls, mode)
    except Exception as exc:
        return dict(base=[], rows=[], error=f"{cls.__name__}/{mode}: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    print(json.dumps([run(cls, mode)
                      for cls in (nx.Graph, nx.DiGraph, nx.MultiGraph, nx.MultiDiGraph)
                      for mode in ("reset", "filter", "convert")], allow_nan=False))

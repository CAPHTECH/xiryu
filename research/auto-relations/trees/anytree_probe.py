"""Collect public observations from eight independent anytree histories."""

import json

# Each initial letter is a node handle. The remaining letters are arguments.
HISTORIES = (
    "ar ba cb dc da",
    "ar br cr dr ba ca",
    "ar br ca da ec ab",
    "ar ba ca db b- br",
    "ar br ca db er r=eba",
    "ar br ca da eb b=dce",
    "ar ba cb dr eb b= bd",
    "ar br ca dc eb a- ae",
)


def names(nodes):
    return [node.name for node in nodes]


def observe(api, nodes, n):
    return {
        "n.name": n.name,
        "n.root.name": n.root.name,
        "n.parent.name": n.parent.name if n.parent is not None else None,
        "n.is_root": n.is_root,
        "n.is_leaf": n.is_leaf,
        "n.height": n.height,
        "n.depth": n.depth,
        "n.size": n.size,
        "n.children": names(n.children),
        "n.siblings": names(n.siblings),
        "n.leaves": names(n.leaves),
        "n.path": names(n.path),
        "n.iter_path_reverse()": names(n.iter_path_reverse()),
        "n.ancestors": names(n.ancestors),
        "n.descendants": names(n.descendants),
        "PreOrderIter(n)": names(api.PreOrderIter(n)),
        "PostOrderIter(n)": names(api.PostOrderIter(n)),
        "LevelOrderIter(n)": names(api.LevelOrderIter(n)),
        "findall(n)": names(api.findall(n)),
        "PreOrderIter(n.root)": names(api.PreOrderIter(n.root)),
        "[(p,c) for p in nodes for c in p.children]": [
            (p.name, c.name) for p in nodes for c in p.children
        ],
        "[(x.parent,x) for x in nodes if x.parent]": [
            (x.parent.name, x.name) for x in nodes if x.parent is not None
        ],
    }


def history(api, actions):
    root = api.Node("r")
    nodes = {"r": root}
    path = ["Node(r)"]
    rows, base = [], []
    for action in actions.split():
        key, arg = action[0], action[1:]
        if arg.startswith("="):
            nodes[key].children = tuple(nodes[c] for c in arg[1:])
            path.append(f"{key}.children={list(arg[1:])}")
        elif key in nodes:
            nodes[key].parent = None if arg == "-" else nodes[arg]
            path.append(f"{key}.parent={arg if arg != '-' else 'None'}")
        else:
            nodes[key] = api.Node(key, parent=nodes[arg])
            path.append(f"Node({key},parent={arg})")
        if root.root is not root:
            base.append(f"{len(path)} root identity")
        for handle, node in nodes.items():
            rows.append({"path": path + [f"n={handle}"],
                         "observations": observe(api, nodes.values(), node)})
    return {"base": base, "rows": rows}


if __name__ == "__main__":
    try:
        import anytree
        result = [history(anytree, actions) for actions in HISTORIES]
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}", "rows": [], "base": []}
    print(json.dumps(result))

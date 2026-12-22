"""Collect public observations from eight independent treelib histories."""

import json

HISTORIES = (
    "ar ba cb dc >da",
    "ar br cr dr >ba >ca",
    "ar br ca da ec >ab",
    "ar ba ca db -b br",
    "ar br ca db er a=x",
    "ar br ca da eb ~a",
    "ar ba cb dr eb /b",
    "ar br ca dc eb r=z >ab",
)


def ids(nodes):
    return [n.identifier for n in nodes]


def observe(t, i):
    parent = t.parent(i)
    return {
        "t.root": t.root,
        "t[i].identifier": t[i].identifier,
        "t[i].tag": t[i].tag,
        "t[i].is_root(t.identifier)": t[i].is_root(t.identifier),
        "t[i].is_leaf(t.identifier)": t[i].is_leaf(t.identifier),
        "t.parent(i)": parent.identifier if parent is not None else None,
        "t.children(i)": ids(t.children(i)),
        "t.siblings(i)": ids(t.siblings(i)),
        "t.leaves(i)": ids(t.leaves(i)),
        "t.level(i)": t.level(i),
        "t.depth(t[i])": t.depth(t[i]),
        "t.rsearch(i)": list(t.rsearch(i)),
        "t.expand_tree(i)": list(t.expand_tree(i)),
        "t.expand_tree(i, mode=t.WIDTH)": list(t.expand_tree(i, mode=t.WIDTH)),
        "len(t)": len(t),
        "t.size()": t.size(),
        "t.depth()": t.depth(),
        "t.all_nodes()": ids(t.all_nodes()),
        "t.nodes.keys()": list(t.nodes),
        "t.leaves()": ids(t.leaves()),
        "t.expand_tree()": list(t.expand_tree()),
        "t.expand_tree(mode=t.WIDTH)": list(t.expand_tree(mode=t.WIDTH)),
        "[(p,c) for p in t.nodes for c in t.children(p)]": [
            (p, c.identifier) for p in t.nodes for c in t.children(p)
        ],
        "[(t.parent(x),x) for x in t.nodes if t.parent(x)]": [
            (t.parent(x).identifier, x) for x in t.nodes if t.parent(x) is not None
        ],
    }


def history(api, actions):
    t = api.Tree(identifier="probe")
    root = t.create_node("r", "r")
    path = ["create_node(r,r)"]
    rows, base = [], []
    for action in actions.split():
        key, arg = action[0], action[1:]
        if key in "-~/":
            method = {"-": "remove_node", "~": "link_past_node", "/": "remove_subtree"}[key]
            getattr(t, method)(arg)
            path.append(f"{method}({arg})")
        elif arg.startswith("="):
            t.update_node(key, identifier=arg[1:])
            path.append(f"update_node({key},identifier={arg[1:]})")
        elif key == ">":
            key, arg = arg
            t.move_node(key, arg)
            path.append(f"move_node({key},{arg})")
        else:
            t.create_node(key, key, parent=arg)
            path.append(f"create_node({key},{key},parent={arg})")
        if t.get_node(t.root) is not root:
            base.append(f"{len(path)} root identity")
        for i in t.nodes:
            rows.append({"path": path + [f"i={i}"], "observations": observe(t, i)})
    return {"base": base, "rows": rows}


if __name__ == "__main__":
    try:
        import treelib
        result = [history(treelib, actions) for actions in HISTORIES]
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}", "rows": [], "base": []}
    print(json.dumps(result))

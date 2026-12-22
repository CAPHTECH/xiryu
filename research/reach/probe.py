"""Trusted adapters for three examples. Emit calls from the driver boundary."""
from contextlib import redirect_stdout
from io import StringIO
import json
import sys


def glob(steps):
    from anytree import Node, Resolver
    nodes = {"r": Node("r")}
    events = []
    for step in steps:
        args = step["args"]
        if step["call"] == "Node":
            parent, name = args["parent"], args["name"]
            nodes[parent + "/" + name] = Node(name, parent=nodes[parent])
            events.append(dict(call="Node", args=dict(name=name, parent=parent)))
        elif step["call"] == "glob":
            pattern = args["pattern"]
            before = dict(paths=["/".join(n.name for n in v.path) for v in nodes.values()])
            result = Resolver().glob(nodes["r"], pattern)
            paths = ["/".join(n.name for n in v.path) for v in result]
            events.append(dict(call="glob", args=dict(pattern=pattern), before=before,
                               after=dict(paths=paths)))
        else:
            raise ValueError(step)
    return events


def tree(steps):
    from treelib import Tree
    from treelib.exceptions import LoopError, NodePropertyError
    t = Tree()
    t.create_node("r", "r")
    events = []
    for step in steps:
        args = step["args"]
        key = args["id"]
        if step["call"] == "create_node":
            parent = args["parent"]
            t.create_node(key, key, parent=parent)
            events.append(dict(call="create_node", args=dict(id=key, parent=parent)))
        elif step["call"] == "move_node":
            parent = args["parent"]
            before = dict(parent=t.parent(key).identifier)
            error = None
            try:
                t.move_node(key, parent)
            except LoopError as exc:
                error = type(exc).__name__
            after = dict(exception=error, parent=t.parent(key).identifier,
                         children=[n.identifier for n in t.children("r")],
                         self_children=[n.identifier for n in t.children(key)])
            events.append(dict(call="move_node", args=dict(id=key, parent=parent),
                               before=before, after=after))
        elif step["call"] == "update_node":
            node = t[key]
            changes = dict(args["changes"])
            before = dict(tag=node.tag, registered=t.get_node(key) is node)
            error = None
            try:
                with redirect_stdout(StringIO()) as output:
                    t.update_node(key, **changes)
            except NodePropertyError as exc:
                error = type(exc).__name__
            after = dict(exception=error, registered=t.get_node(key) is node, tag=node.tag,
                         identifier=node.identifier, keys=list(t.nodes), stdout=output.getvalue())
            events.append(dict(call="update_node", args=dict(id=key, changes=list(changes.items())),
                               before=before, after=after))
        else:
            raise ValueError(step)
    return events


if __name__ == "__main__":
    driver = {"anytree": glob, "treelib": tree}[sys.argv[1]]
    print(json.dumps([driver(steps) for steps in json.load(sys.stdin)]))

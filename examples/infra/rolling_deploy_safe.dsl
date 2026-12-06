# Safe 3-node rolling upgrade: at most one node is drained at a time (`count > 2`),
# and weak fairness ensures every node finishes upgrading and recovers.
mode ltl_complete
steps 8

pool nodes 3 {
  healthy: bool = true
  version: enum(v1, v2) = v1
}

action begin_upgrade(n in nodes): n.healthy and n.version == v1 and count(m in nodes: m.healthy) > 2 => not next(n.healthy) and next(n.version) == v2
action finish_upgrade(n in nodes): not n.healthy => next(n.healthy) and unchanged(n.version)
action steady: forall(n in nodes: n.healthy and n.version == v2) => true

weak_fair begin_upgrade
weak_fair finish_upgrade

always_recovers exists(n in nodes: not n.healthy) -> forall(n in nodes: n.healthy)
eventually forall(n in nodes: n.healthy and n.version == v2)

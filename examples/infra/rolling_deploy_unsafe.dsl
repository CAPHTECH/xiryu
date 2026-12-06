# Unsafe 3-node rolling upgrade: missing the quorum guard allows two nodes to drain
# concurrently, violating `quorum_ready nodes` (`count(n in nodes: n.healthy) >= 2`).
mode bmc
steps 2

pool nodes 3 {
  healthy: bool = true
  version: enum(v1, v2) = v1
}

action begin_upgrade(n in nodes): n.healthy and n.version == v1 => not next(n.healthy) and next(n.version) == v2
action finish_upgrade(n in nodes): not n.healthy => next(n.healthy) and unchanged(n.version)

quorum_ready nodes

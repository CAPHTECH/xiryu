# Three servers get a new version, one step at a time.
# A server may start only while all 3 are healthy.
mode induction
steps 2

pool nodes 3 {
  healthy: bool = true
  version: enum(v1, v2) = v1
}

action begin_upgrade(n in nodes): n.healthy and n.version == v1 and count(m in nodes: m.healthy) == 3 => not next(n.healthy) and next(n.version) == v2
action finish_upgrade(n in nodes): not n.healthy => next(n.healthy) and unchanged(n.version)

# At least 2 of the 3 servers must stay healthy.
quorum_ready nodes

# Quorum check for the rolling upgrade of `rolling_deploy_safe.dsl`: same pool and actions, checked for
# `quorum_ready nodes` (at least 2 healthy nodes) at any depth. `mode ltl_complete` takes no safety property,
# so the quorum and the liveness goals are checked in two files.
mode induction
steps 2

pool nodes 3 {
  healthy: bool = true
  version: enum(v1, v2) = v1
}

action begin_upgrade(n in nodes): n.healthy and n.version == v1 and count(m in nodes: m.healthy) > 2 => not next(n.healthy) and next(n.version) == v2
action finish_upgrade(n in nodes): not n.healthy => next(n.healthy) and unchanged(n.version)
action steady: forall(n in nodes: n.healthy and n.version == v2) => true

quorum_ready nodes

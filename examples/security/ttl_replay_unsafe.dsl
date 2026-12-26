# TTL Replay unsafe example (security_protocol template, Issue #400)
# cache_ttl (1) < token_ttl (3): cache evicts t1 while the token is still valid,
# allowing a duplicated network token to be replayed and accepted.
mode bmc
steps 7

int token_age 0..4
int token_ttl 0..4
int cache_ttl 0..4
map seen : t1 -> bool = false
bag net cap 2 of (t1)
var accepted
var replayed_accept

init token_age == 0 and token_ttl == 3 and cache_ttl == 1 and not accepted and not replayed_accept

action issue_tok: when token_age == 0 and net.empty enqueue net t1
action attacker_dup: duplicate net t1
action attacker_drop: drop net t1
action tick: token_age < 4 => next.token_age == token_age + 1
action accept_fresh: when not seen[t1] and token_age <= token_ttl dequeue net t1 set seen[t1], accepted
action evict_cache: when seen[t1] and token_age > cache_ttl clear seen[t1]
action accept_replay: when not seen[t1] and accepted and token_age <= token_ttl dequeue net t1 set replayed_accept

forbid_replay_accept replayed_accept

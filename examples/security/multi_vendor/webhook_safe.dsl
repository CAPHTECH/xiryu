# Scenario 1 (Safe): Terminal `refunded` state prevents rollback, and webhook
# replays past `cache_ttl` are rejected (cache_ttl >= token_ttl).
mode bmc
steps 6

enum order_st = pending | paid | shipped | refunded
int token_age 0..3
int cache_ttl 0..3
var stale_accepted

init order_st == pending and token_age == 0 and cache_ttl == 3 and not stale_accepted

action receive_paid: order_st == pending and not stale_cache_accept(token_age, cache_ttl) => next.order_st == paid
action ship_order: order_st == paid => next.order_st == shipped
action receive_refund: order_st == paid or order_st == shipped => next.order_st == refunded
action tick: token_age < 3 => next.token_age == token_age + 1

forbid_replay_accept stale_accepted
forbid_boundary_bypass order_st == paid and stale_accepted

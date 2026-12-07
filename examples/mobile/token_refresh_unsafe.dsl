# Unsafe concurrent mobile OAuth2 Refresh Token Rotation (`--domain protocol`):
# Two concurrent API requests hit `401` simultaneously and both snapshot `client_rt_gen == 1`
# to call `/oauth/token` in parallel without a single-flight mutex. After `req1` rotates the
# token to generation 2, `req2`'s in-flight request replays generation 1, triggering server
# reuse-detection revocation / forced user logout (`session_revoked`).
mode bmc
steps 4

int server_rt_gen 1..3
int client_rt_gen 1..3
int req1_sent_rt 1..3
int req2_sent_rt 1..3
var session_revoked
enum req1 = idle | refreshing | succeeded
enum req2 = idle | refreshing | succeeded

init server_rt_gen == 1 and client_rt_gen == 1 and req1_sent_rt == 1 and req2_sent_rt == 1 and not session_revoked and req1 == idle and req2 == idle

# BUG: no single-flight mutex; both 401 handlers dispatch parallel refresh calls with the same token!
action req1_start_parallel_refresh: req1 == idle => next.req1 == refreshing and next.req1_sent_rt == client_rt_gen
action req2_start_parallel_refresh: req2 == idle => next.req2 == refreshing and next.req2_sent_rt == client_rt_gen

action server_handle_refresh_req1: req1 == refreshing and not session_revoked and server_rt_gen < 3 => (req1_sent_rt == server_rt_gen and next.server_rt_gen == server_rt_gen + 1 and next.client_rt_gen == server_rt_gen + 1 and next.req1 == succeeded and not next.session_revoked) or (req1_sent_rt != server_rt_gen and next.session_revoked and unchanged(server_rt_gen, client_rt_gen) and next.req1 == idle)
action server_handle_refresh_req2: req2 == refreshing and not session_revoked and server_rt_gen < 3 => (req2_sent_rt == server_rt_gen and next.server_rt_gen == server_rt_gen + 1 and next.client_rt_gen == server_rt_gen + 1 and next.req2 == succeeded and not next.session_revoked) or (req2_sent_rt != server_rt_gen and next.session_revoked and unchanged(server_rt_gen, client_rt_gen) and next.req2 == idle)

never session_revoked

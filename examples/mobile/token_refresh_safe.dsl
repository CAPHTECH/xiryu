# Safe concurrent mobile OAuth2 Refresh Token Rotation (`--domain protocol`).
# Server enforces single-use rotating refresh tokens with reuse-detection revocation:
# presenting an already-rotated token (`inflight_rt_gen != server_rt_gen`) revokes the
# session (`session_revoked`). Client single-flight refresh mutex ensures concurrent 401
# interceptors share one in-flight refresh and never replay a rotated token (`mode induction`).
mode induction
steps 1

int server_rt_gen 1..3
int client_rt_gen 1..3
int inflight_rt_gen 1..3
int access_token_gen 0..3
var session_revoked
enum refresh_lock = free | held_by_req1 | held_by_req2
enum req1 = idle | got_401 | refreshing | awaiting_flight | succeeded
enum req2 = idle | got_401 | refreshing | awaiting_flight | succeeded

init server_rt_gen == 1 and client_rt_gen == 1 and inflight_rt_gen == 1 and access_token_gen == 0 and not session_revoked and refresh_lock == free and req1 == idle and req2 == idle

action req1_hit_401: req1 == idle and access_token_gen < server_rt_gen => next.req1 == got_401
action req2_hit_401: req2 == idle and access_token_gen < server_rt_gen => next.req2 == got_401

action req1_acquire_singleflight: req1 == got_401 and refresh_lock == free and access_token_gen < client_rt_gen => next.req1 == refreshing and next.refresh_lock == held_by_req1 and next.inflight_rt_gen == client_rt_gen
action req2_acquire_singleflight: req2 == got_401 and refresh_lock == free and access_token_gen < client_rt_gen => next.req2 == refreshing and next.refresh_lock == held_by_req2 and next.inflight_rt_gen == client_rt_gen

action req1_join_inflight: req1 == got_401 and refresh_lock == held_by_req2 => next.req1 == awaiting_flight
action req2_join_inflight: req2 == got_401 and refresh_lock == held_by_req1 => next.req2 == awaiting_flight

action req1_use_fresh_token: (req1 == got_401 or req1 == awaiting_flight) and refresh_lock == free and access_token_gen == client_rt_gen => next.req1 == succeeded
action req2_use_fresh_token: (req2 == got_401 or req2 == awaiting_flight) and refresh_lock == free and access_token_gen == client_rt_gen => next.req2 == succeeded

# Server refresh endpoint with active reuse-detection revocation when `inflight_rt_gen != server_rt_gen`.
action server_handle_refresh_req1: req1 == refreshing and not session_revoked and server_rt_gen < 3 => next.refresh_lock == free and ((inflight_rt_gen == server_rt_gen and next.server_rt_gen == server_rt_gen + 1 and next.client_rt_gen == server_rt_gen + 1 and next.access_token_gen == server_rt_gen + 1 and next.req1 == succeeded and not next.session_revoked) or (inflight_rt_gen != server_rt_gen and next.session_revoked and unchanged(server_rt_gen, client_rt_gen, access_token_gen) and next.req1 == idle))
action server_handle_refresh_req2: req2 == refreshing and not session_revoked and server_rt_gen < 3 => next.refresh_lock == free and ((inflight_rt_gen == server_rt_gen and next.server_rt_gen == server_rt_gen + 1 and next.client_rt_gen == server_rt_gen + 1 and next.access_token_gen == server_rt_gen + 1 and next.req2 == succeeded and not next.session_revoked) or (inflight_rt_gen != server_rt_gen and next.session_revoked and unchanged(server_rt_gen, client_rt_gen, access_token_gen) and next.req2 == idle))

never session_revoked
invariant client_rt_gen == server_rt_gen
invariant access_token_gen <= client_rt_gen
invariant (req1 == refreshing) <-> (refresh_lock == held_by_req1)
invariant (req2 == refreshing) <-> (refresh_lock == held_by_req2)
invariant (refresh_lock != free) -> (inflight_rt_gen == server_rt_gen)

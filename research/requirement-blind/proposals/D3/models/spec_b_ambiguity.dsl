# Production Rollout Controller ambiguity probe (R1.6, R3.3, R4.3, R5.2-R5.3, R5.6, R6.1)
mode bmc
steps 4

states READY, DECIDED
initial READY

enum req_kind = none | blank_rb_after_manual_rb | degraded_gap_insuff | soak_after_pause
enum outcome = pending | restore_serving_v1 | restore_lkg_v2 | fire_degraded | reset_streak | soak_wall_clock | soak_resume_elapsed | soak_reset

init req_kind == none and outcome == pending

# External inputs
transition in_blank_rb: READY -> READY when req_kind == none do next.req_kind == blank_rb_after_manual_rb
transition in_insuff_gap: READY -> READY when req_kind == none do next.req_kind == degraded_gap_insuff
transition in_soak_pause: READY -> READY when req_kind == none do next.req_kind == soak_after_pause

# Outcomes permitted by SPEC B
transition r_rb_v1: READY -> DECIDED when req_kind == blank_rb_after_manual_rb do next.outcome == restore_serving_v1
transition r_rb_v2: READY -> DECIDED when req_kind == blank_rb_after_manual_rb do next.outcome == restore_lkg_v2

transition r_gap_fire: READY -> DECIDED when req_kind == degraded_gap_insuff do next.outcome == fire_degraded
transition r_gap_reset: READY -> DECIDED when req_kind == degraded_gap_insuff do next.outcome == reset_streak

transition r_soak_wall: READY -> DECIDED when req_kind == soak_after_pause do next.outcome == soak_wall_clock
transition r_soak_accum: READY -> DECIDED when req_kind == soak_after_pause do next.outcome == soak_resume_elapsed
transition r_soak_reset: READY -> DECIDED when req_kind == soak_after_pause do next.outcome == soak_reset

forbid outcome == restore_serving_v1 and req_kind == none

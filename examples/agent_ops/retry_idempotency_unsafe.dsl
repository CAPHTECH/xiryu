# Unsafe AI agent irreversible tool retry policy (--domain state_machine).
# BUG 1: retries omit idempotency-key deduplication, allowing double execution (`exec_count == 2`).
# BUG 2: retries are not capped at 2, allowing unbounded attempts (`retries > 2`).
mode bmc
steps 6

states idle, executing, done, failed
initial idle
flags idem_recorded
int retries 0..3
int exec_count 0..2

init not idem_recorded and retries == 0 and exec_count == 0

transition start_call: idle -> executing when not idem_recorded and exec_count == 0
transition commit_and_ack: executing -> done when not idem_recorded and exec_count < 2 set idem_recorded do next.exec_count == exec_count + 1
transition crash_after_commit: executing -> executing when exec_count < 2 set idem_recorded do next.exec_count == exec_count + 1
# BUG: blind retry ignores `idem_recorded` and allows `retries` to exceed 2.
transition retry_blind: executing -> executing when retries < 3 do next.retries == retries + 1
transition replay_no_dedup: executing -> done when idem_recorded and exec_count < 2 do next.exec_count == exec_count + 1
transition exhaust_retries: executing -> failed when retries == 3 and not idem_recorded
transition ack_done: done -> done
transition stay_failed: failed -> failed

never exec_count > 1
invariant retries <= 2
invariant state != done or (idem_recorded and exec_count == 1)

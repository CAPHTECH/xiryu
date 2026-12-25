# Safe AI agent irreversible tool retry policy (--domain state_machine).
# Enforces idempotency-key deduplication (at most one irreversible execution even after
# crash/timeout) and a strict retry cap (`retries <= 2`) for all depths (`mode induction`).
mode induction
steps 1

states idle, executing, done, failed
initial idle
flags idem_recorded
int retries 0..3
int exec_count 0..2

init not idem_recorded and retries == 0 and exec_count == 0

transition start_call: idle -> executing when not idem_recorded and exec_count == 0
transition commit_and_ack: executing -> done when not idem_recorded and exec_count == 0 set idem_recorded do next.exec_count == 1
transition crash_after_commit: executing -> executing when not idem_recorded and exec_count == 0 set idem_recorded do next.exec_count == 1
transition retry_after_timeout: executing -> executing when retries < 2 do next.retries == retries + 1
transition replay_dedup: executing -> done when idem_recorded and exec_count == 1
transition exhaust_retries: executing -> failed when retries == 2 and not idem_recorded
transition ack_done: done -> done
transition stay_failed: failed -> failed

# Inductive helper invariants connecting `idem_recorded` and `exec_count` across all states.
invariant idem_recorded <-> exec_count == 1
invariant state != idle or (not idem_recorded and exec_count == 0 and retries == 0)
invariant state != failed or (not idem_recorded and exec_count == 0)

never exec_count > 1
invariant retries <= 2
invariant state != done or (idem_recorded and exec_count == 1)

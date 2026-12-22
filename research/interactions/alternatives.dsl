mode induction
steps 6
flags notified, sent, ready, owed, stopped, done, global_failure, case_failure
init not notified and not sent and not ready and not owed and not stopped and not done and not global_failure and not case_failure
action submit_payment: not sent and not done => next.sent
action dispatch_async_checks: sent and not ready and not done => next.ready
action receive_auth_webhook: ready and not notified and not stopped and not done => next.notified
action retry_gateway_timeout: ready and not stopped and not done => next.owed
action pass_fraud_check: ready and not stopped and not done => next.stopped
action report: not done => next.done and (next.global_failure <-> owed) and (next.case_failure -> owed) and ((owed and not stopped) -> next.case_failure)
invariant done -> (global_failure <-> owed)
invariant done and not stopped -> (case_failure <-> owed)
invariant done and not owed -> not case_failure

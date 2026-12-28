# Same final capabilities, different acquisition times. Observe one grant.
mode induction
steps 4
states start, logging, enabled, granted, logged, reporting
initial start
flags roles, capture, historical_grant

transition capture_first: start -> logging set capture
transition enable_after_capture: logging -> enabled set roles
transition enable_first: start -> enabled set roles
transition grant_recorded: enabled -> granted when capture set historical_grant
transition grant_unrecorded: enabled -> granted when not capture
transition ensure_logging: granted -> logged set capture
transition enable_report: logged -> reporting

invariant state == reporting -> (roles and capture and historical_grant)

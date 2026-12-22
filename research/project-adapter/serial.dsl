# Serial Plan subset. The harness marks case boundaries and classifies rejections.
mode induction
horizon 16
states fresh, connected, active, between, failed, conforms, violated
initial fresh
roles runner
flags connected_once, initialized, completed, failed_required

transition handshake: fresh -> connected by runner set connected_once
transition reset_first: connected -> active by runner set initialized
transition reset_next: between -> active by runner set initialized
transition apply: active -> active by runner
transition allowed_rejection: active -> active by runner
transition required_rejection: active -> failed by runner set failed_required
transition case_pass: active -> between by runner set completed clear initialized
transition report_success: between -> conforms by runner
transition report_failure: failed -> violated by runner

forbid_state active when not connected_once or not initialized
forbid_state between when initialized or not completed
forbid_state conforms when not completed or failed_required or initialized
forbid_state violated when not failed_required
# A mandatory rejection ends the case, so execution cannot remain active.
forbid_state active when failed_required

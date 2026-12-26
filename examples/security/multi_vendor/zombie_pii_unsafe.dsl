# Scenario 4 (Unsafe): Zombie Data / PII Resurrection.
# Delayed external SaaS sync retry writes deleted PII back into the store.
mode bmc
steps 6

enum pii = present | deleted
bag sync_q cap 2 of (write_pii)
var resurrected

init pii == present and sync_q.empty and not resurrected

action enqueue_sync: when pii == present and not sync_q.full enqueue sync_q write_pii
action delete_account: when pii == present do next.pii == deleted
action apply_sync: when not sync_q.empty dequeue sync_q write_pii do next.pii == present and (pii == deleted -> next.resurrected)

forbid_secret_leak resurrected

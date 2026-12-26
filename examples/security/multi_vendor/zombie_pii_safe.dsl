# Scenario 4 (Safe): Tombstone guard drops delayed SaaS sync writes after deletion.
mode bmc
steps 6

enum pii = present | deleted
var tombstoned
bag sync_q cap 2 of (write_pii)
var resurrected

init pii == present and not tombstoned and sync_q.empty and not resurrected

action enqueue_sync: when pii == present and not tombstoned and not sync_q.full enqueue sync_q write_pii
action delete_account: when pii == present do next.pii == deleted and next.tombstoned
action apply_sync: when not sync_q.empty and not tombstoned dequeue sync_q write_pii do next.pii == present
action drop_stale_sync: when not sync_q.empty and tombstoned dequeue sync_q write_pii

forbid_secret_leak resurrected

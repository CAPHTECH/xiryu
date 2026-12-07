# Safe mobile offline sync with ETag `If-Match` & 3-way conflict merge (`--domain protocol`).
# While mobile edits offline, another device commits a remote update (`server_rev` advances).
# On reconnect, `PUT` with stale `client_base_rev` gets HTTP `412 Precondition Failed`,
# prompting a pull + merge before pushing so remote edits are never overwritten (`mode induction`).
mode induction
steps 1

int server_rev 0..3
int client_base_rev 0..3
var mobile_offline
var local_dirty
var client_has_remote_edit
var remote_edit_committed
var server_doc_includes_remote
var server_doc_includes_mobile
var conflict_detected

init server_rev == 0 and client_base_rev == 0 and not mobile_offline and not local_dirty and not client_has_remote_edit and not remote_edit_committed and not server_doc_includes_remote and not server_doc_includes_mobile and not conflict_detected

action go_offline: not mobile_offline => next.mobile_offline
action edit_locally_offline: mobile_offline and not local_dirty => next.local_dirty
action other_device_remote_update: not remote_edit_committed and server_rev < 3 => next.remote_edit_committed and next.server_doc_includes_remote and next.server_rev == server_rev + 1
action reconnect_online: mobile_offline => not next.mobile_offline

# ETag `If-Match: client_base_rev` succeeds only when base revision matches `server_rev`.
action sync_put_if_match_ok: not mobile_offline and local_dirty and not conflict_detected and client_base_rev == server_rev and server_rev < 3 => not next.local_dirty and next.server_doc_includes_mobile and (next.server_doc_includes_remote <-> client_has_remote_edit) and next.server_rev == server_rev + 1 and next.client_base_rev == server_rev + 1
# Stale `If-Match` rejected with 412; server state stays intact until client pulls and merges.
action sync_put_412_conflict: not mobile_offline and local_dirty and not conflict_detected and client_base_rev != server_rev => next.conflict_detected
action pull_and_merge_conflict: not mobile_offline and local_dirty and conflict_detected => not next.conflict_detected and (next.client_has_remote_edit <-> server_doc_includes_remote) and next.client_base_rev == server_rev

never remote_edit_committed and not server_doc_includes_remote
invariant client_base_rev <= server_rev
invariant remote_edit_committed <-> server_doc_includes_remote
invariant (client_base_rev == server_rev) -> (client_has_remote_edit <-> server_doc_includes_remote)

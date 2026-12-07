# Unsafe mobile offline sync with blind Last-Write-Wins `PUT` (`--domain protocol`):
# Mobile edits locally while offline, another device commits an update to the server
# (`server_rev` advances), and on reconnect mobile pushes its stale full-document snapshot
# without an `If-Match` revision guard, silently erasing the remote update!
mode bmc
steps 5

int server_rev 0..3
int client_base_rev 0..3
var mobile_offline
var local_dirty
var client_has_remote_edit
var remote_edit_committed
var server_doc_includes_remote
var server_doc_includes_mobile

init server_rev == 0 and client_base_rev == 0 and not mobile_offline and not local_dirty and not client_has_remote_edit and not remote_edit_committed and not server_doc_includes_remote and not server_doc_includes_mobile

action go_offline: not mobile_offline => next.mobile_offline
action edit_locally_offline: mobile_offline and not local_dirty => next.local_dirty
action other_device_remote_update: not remote_edit_committed and server_rev < 3 => next.remote_edit_committed and next.server_doc_includes_remote and next.server_rev == server_rev + 1
action reconnect_online: mobile_offline => not next.mobile_offline

# BUG: blind `PUT` without `client_base_rev == server_rev` overwrites server document with stale client snapshot!
action sync_put_blind_lww: not mobile_offline and local_dirty and server_rev < 3 => not next.local_dirty and next.server_doc_includes_mobile and (next.server_doc_includes_remote <-> client_has_remote_edit) and next.server_rev == server_rev + 1 and next.client_base_rev == server_rev + 1

never remote_edit_committed and not server_doc_includes_remote

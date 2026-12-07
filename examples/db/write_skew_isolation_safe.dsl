# Safe concurrent seat booking with Optimistic Concurrency Control (`--domain protocol`).
# Under Snapshot Isolation, `tx1` and `tx2` both read `booked < 2`, but committing performs
# a compare-and-swap on `db_ver` (`tx_snap_ver == db_ver`), aborting and retrying the loser.
mode induction
steps 1

int booked 0..3
int db_ver 0..3
int tx1_snap_booked 0..3
int tx2_snap_booked 0..3
int tx1_snap_ver 0..3
int tx2_snap_ver 0..3
enum tx1_state = idle | read_ok | committed | aborted
enum tx2_state = idle | read_ok | committed | aborted

init booked == 1 and db_ver == 0 and tx1_state == idle and tx2_state == idle and tx1_snap_booked == 1 and tx2_snap_booked == 1 and tx1_snap_ver == 0 and tx2_snap_ver == 0

action tx1_begin_read: tx1_state == idle and booked < 2 => next.tx1_state == read_ok and next.tx1_snap_booked == booked and next.tx1_snap_ver == db_ver
action tx1_commit_cas: tx1_state == read_ok and tx1_snap_booked < 2 and tx1_snap_ver == db_ver and db_ver < 3 and booked < 3 => next.tx1_state == committed and next.booked == booked + 1 and next.db_ver == db_ver + 1
action tx1_abort_conflict: tx1_state == read_ok and tx1_snap_ver != db_ver => next.tx1_state == aborted
action tx1_retry: tx1_state == aborted => next.tx1_state == idle

action tx2_begin_read: tx2_state == idle and booked < 2 => next.tx2_state == read_ok and next.tx2_snap_booked == booked and next.tx2_snap_ver == db_ver
action tx2_commit_cas: tx2_state == read_ok and tx2_snap_booked < 2 and tx2_snap_ver == db_ver and db_ver < 3 and booked < 3 => next.tx2_state == committed and next.booked == booked + 1 and next.db_ver == db_ver + 1
action tx2_abort_conflict: tx2_state == read_ok and tx2_snap_ver != db_ver => next.tx2_state == aborted
action tx2_retry: tx2_state == aborted => next.tx2_state == idle

never booked > 2
invariant tx1_snap_ver <= db_ver and tx2_snap_ver <= db_ver
invariant (tx1_state == read_ok and tx1_snap_ver == db_ver) -> (tx1_snap_booked == booked)
invariant (tx2_state == read_ok and tx2_snap_ver == db_ver) -> (tx2_snap_booked == booked)

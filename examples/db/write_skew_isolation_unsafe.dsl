# Unsafe concurrent seat booking under Snapshot Isolation (`--domain protocol`):
# Both `tx1` and `tx2` read `booked == 1 < 2` in their respective snapshots and commit
# an `INSERT`/`UPDATE` without a `version` CAS or `SELECT ... FOR UPDATE` lock,
# producing classic Write Skew / overbooking (`booked == 3 > 2`).
mode bmc
steps 4

int booked 0..3
int tx1_snap_booked 0..3
int tx2_snap_booked 0..3
enum tx1_state = idle | read_ok | committed
enum tx2_state = idle | read_ok | committed

init booked == 1 and tx1_state == idle and tx2_state == idle and tx1_snap_booked == 1 and tx2_snap_booked == 1

action tx1_begin_read: tx1_state == idle and booked < 2 => next.tx1_state == read_ok and next.tx1_snap_booked == booked
# BUG: commits based solely on snapshot read `tx1_snap_booked < 2` without conflict detection.
action tx1_commit_blind: tx1_state == read_ok and tx1_snap_booked < 2 and booked < 3 => next.tx1_state == committed and next.booked == booked + 1

action tx2_begin_read: tx2_state == idle and booked < 2 => next.tx2_state == read_ok and next.tx2_snap_booked == booked
# BUG: second concurrent transaction commits on stale snapshot, overbooking `booked` to 3.
action tx2_commit_blind: tx2_state == read_ok and tx2_snap_booked < 2 and booked < 3 => next.tx2_state == committed and next.booked == booked + 1

never booked > 2

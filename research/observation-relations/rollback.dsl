mode induction
steps 4
flags changed, ended, aborted, reopened, member, marker, original
init not changed and not ended and not aborted and not reopened and not member and not marker and not original
action mark_delete: not changed => next.changed
action abort: changed and not ended => next.ended and next.aborted
action commit: changed and not ended => next.ended
action reopen: ended and not reopened => next.reopened and (next.member <-> aborted) and (next.marker <-> not aborted) and (next.original -> aborted)
invariant reopened -> (member <-> aborted)
invariant reopened -> (marker <-> not aborted)
invariant reopened and not aborted -> not original

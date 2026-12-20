mode induction
steps 2
states created, paid, packed, routed, loaded, dispatched, delivered, archived
initial created
transition charge: created -> paid
transition pack: paid -> packed
transition route: packed -> routed
transition load: routed -> loaded
transition dispatch: loaded -> dispatched
transition deliver: dispatched -> delivered
transition archive: delivered -> archived
forbid state == delivered and state == created

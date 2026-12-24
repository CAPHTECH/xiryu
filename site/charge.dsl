# A shop charges a card. The reply can get lost on the way back.
mode induction
horizon 3

states unpaid, waiting, paid
initial unpaid
counter charges 2

transition pay: unpaid -> waiting inc charges
transition reply_arrives: waiting -> paid
transition reply_lost: waiting -> unpaid

# Never charge the same order twice.
forbid charges > 1

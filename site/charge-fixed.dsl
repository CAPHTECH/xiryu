# A shop charges a card. The reply can get lost on the way back.
# The card company records the order number, so it can spot a repeat.
mode induction
horizon 3

states unpaid, waiting, paid
initial unpaid
flags recorded
counter charges 2

transition pay: unpaid -> waiting when not recorded inc charges set recorded
transition pay_again: unpaid -> waiting when recorded
transition reply_arrives: waiting -> paid
transition reply_lost: waiting -> unpaid

# Never charge the same order twice.
forbid charges > 1

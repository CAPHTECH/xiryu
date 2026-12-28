# Compare two separate orders with different cancellation causes.
mode induction
steps 3
states start, first_saved, both_saved
initial start
flags left_cancelled, right_cancelled, left_stock, right_stock

transition customer_cancel: start -> first_saved set left_cancelled
transition stock_cancel: first_saved -> both_saved set right_cancelled, right_stock
invariant state == both_saved -> (left_cancelled and right_cancelled)
invariant state == both_saved -> (not left_stock and right_stock)

# Scenario 5 (Safe): Strict expand-switch-retire ordering prevents key-rotation failure.
mode bmc
steps 4
enum signer = old_k | new_k
var accepts_old
var accepts_new
var verify_failed

init signer == old_k and accepts_old and not accepts_new and not verify_failed

action enable_new_verifier: not accepts_new => next.accepts_new
action switch_signer: signer == old_k and accepts_new => next.signer == new_k
action retire_old_verifier: accepts_old and signer == new_k => not next.accepts_old

forbid verify_failed

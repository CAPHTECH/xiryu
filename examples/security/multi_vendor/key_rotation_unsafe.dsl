# Scenario 5 (Unsafe): Retiring old key before verifier accepts new key causes outage/drift.
mode bmc
steps 4
enum signer = old_k | new_k
var accepts_old
var accepts_new
var verify_failed

init signer == old_k and accepts_old and not accepts_new and not verify_failed

action enable_new_verifier: not accepts_new => next.accepts_new
action switch_signer: signer == old_k => next.signer == new_k and (not accepts_new -> next.verify_failed)
action retire_old_verifier: accepts_old => not next.accepts_old and (signer == old_k -> next.verify_failed)

forbid verify_failed

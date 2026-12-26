# CI/CD release governance control (Safe, Issue #405).
# Forbids tagging without review + green QA, and forbids production promotion
# without a tagged commit and verified artifact signature.
mode bmc
steps 6

var review_approved
var qa_green
var tagged
var sig_verified
var promoted

init not review_approved and not qa_green and not tagged and not sig_verified and not promoted

action approve_review: not review_approved => next.review_approved
action pass_qa: review_approved and not qa_green => next.qa_green
action tag_release: review_approved and qa_green and not tagged => next.tagged
action verify_sig: tagged and not sig_verified => next.sig_verified
action promote_prod: tagged and sig_verified and not promoted => next.promoted

forbid tagged and (not review_approved or not qa_green)
forbid promoted and (not tagged or not sig_verified)

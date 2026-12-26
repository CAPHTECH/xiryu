# CI/CD release governance control (Unsafe, Issue #405).
# Permits tagging before QA passes and promoting while skipping signature check.
mode bmc
steps 6

var review_approved
var qa_green
var tagged
var sig_verified
var promoted

init not review_approved and not qa_green and not tagged and not sig_verified and not promoted

action approve_review: not review_approved => next.review_approved
action tag_release: review_approved and not tagged => next.tagged
action promote_prod: tagged and not promoted => next.promoted

forbid tagged and (not review_approved or not qa_green)
forbid promoted and (not tagged or not sig_verified)

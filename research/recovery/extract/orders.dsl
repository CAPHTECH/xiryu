mode induction
steps 3
flags saved, receipt, queued
init not saved and not receipt and not queued
action submit: not saved => next.saved and next.receipt and next.queued
forbid false
action cancel: saved => not next.saved and not next.receipt and not next.queued

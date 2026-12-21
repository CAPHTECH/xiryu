mode induction
steps 3
flags job_started, job_pending, dict_changed, ui_shown
init not job_started and not job_pending and not dict_changed and not ui_shown
action job_start: not job_started => next.job_started and next.job_pending
action dict_update: job_pending and not dict_changed => next.dict_changed
action job_cancel: job_pending => not next.job_pending
action job_finish_and_ui_show: job_pending and not dict_changed => not next.job_pending and next.ui_shown
invariant ui_shown -> not job_pending
invariant dict_changed -> (job_started and not ui_shown)

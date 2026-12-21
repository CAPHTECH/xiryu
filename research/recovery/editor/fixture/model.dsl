mode bmc
steps 1
var dict_changed
var job_pending
var job_started
var ui_shown
init (not dict_changed and not job_pending and not job_started and not ui_shown)
action dict_update: (not dict_changed and job_pending and job_started and not ui_shown) => ((not dict_changed and job_pending and job_started and not ui_shown) and (next.dict_changed))
action job_cancel: (not dict_changed and job_pending and job_started and not ui_shown) or (dict_changed and job_pending and job_started and not ui_shown) => ((not dict_changed and job_pending and job_started and not ui_shown) and (not next.job_pending)) or ((dict_changed and job_pending and job_started and not ui_shown) and (not next.job_pending))
action job_finish_and_ui_show: (not dict_changed and job_pending and job_started and not ui_shown) => ((not dict_changed and job_pending and job_started and not ui_shown) and (not next.job_pending and next.ui_shown))
action job_start: (not dict_changed and not job_pending and not job_started and not ui_shown) => ((not dict_changed and not job_pending and not job_started and not ui_shown) and (next.job_pending and next.job_started))
forbid false

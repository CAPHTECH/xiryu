mode induction
horizon 1
states ready, observed, model, coverage, checked
initial ready
roles reviewer
flags measured, mismatch, counterexample, implied
transition old_report: ready -> observed by reviewer set measured, mismatch, counterexample
transition current_report: ready -> model by reviewer set measured, counterexample
transition no_measurement: ready -> coverage by reviewer set implied
transition constrained: ready -> checked by reviewer set measured, implied
transition no_model: ready -> checked by reviewer set measured
forbid mismatch and not measured
forbid counterexample and implied
forbid_state observed when not mismatch
forbid_state model when mismatch or not counterexample
forbid_state coverage when measured
forbid_state checked when not measured or mismatch or counterexample

mode induction
horizon 1
states ready, stopped, diverged, unknown, error, unobserved, mismatch, matched
initial ready
roles reviewer
flags reached, missing, conflict
transition short_run: ready -> stopped by reviewer
transition wrong_time: ready -> diverged by reviewer
transition no_clock: ready -> unknown by reviewer set missing
transition failed_run: ready -> error by reviewer
transition no_result: ready -> unobserved by reviewer set reached, missing
transition late: ready -> mismatch by reviewer set reached, conflict
transition partial: ready -> mismatch by reviewer set reached, missing, conflict
transition expired: ready -> matched by reviewer set reached
forbid conflict and not reached
forbid_state matched when not reached or missing or conflict
forbid_state unobserved when not reached or not missing or conflict
forbid_state mismatch when not conflict

mode induction
horizon 6
states ready, sampled, checked, confirmed, reduced, published, withheld, disabled, diagnosed, ranked, reviewed
initial ready
roles tool
flags original_ok, detected, repeated, rechecked, exported, review_needed, credited, independent, disjoint, fixed_order
transition sample: ready -> sampled by tool
transition reference: sampled -> checked by tool set original_ok
transition confirm: checked -> confirmed by tool set detected
transition repeat: confirmed -> reduced by tool set repeated
transition publish: reduced -> published by tool set rechecked, exported
transition reject: reduced -> withheld by tool
transition disable: confirmed -> disabled by tool
transition diagnose: ready -> diagnosed by tool set review_needed
transition rank: diagnosed -> ranked by tool set independent, disjoint, fixed_order
transition review: ranked -> reviewed by tool clear review_needed set credited
forbid detected and not original_ok
forbid exported and not (detected and repeated and rechecked)
forbid credited and review_needed
forbid_state reviewed when not (independent and disjoint and fixed_order)

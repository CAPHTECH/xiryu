mode induction
horizon 6
states open, ready, delivered
initial open
roles courier
flags packed, signed
counter attempts 3
transition pack: open -> ready by courier set packed
transition try_delivery: ready -> ready by courier when attempts < 2 inc attempts
transition sign: ready -> delivered by courier when attempts == 2 set signed
forbid attempts > 2
forbid_state delivered when not signed

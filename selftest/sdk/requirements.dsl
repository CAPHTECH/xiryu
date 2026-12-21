mode induction
horizon 4
states idle, collected, passed, stopped, uncovered, incomplete, invalid, failed
initial idle
roles runner
counter calls 2
transition collect: idle -> collected by runner
transition normal: collected -> passed by runner inc calls
transition one_retry: collected -> stopped by runner inc calls
transition coverage: collected -> uncovered by runner inc calls
transition env: collected -> incomplete by runner inc calls
transition projection: collected -> invalid by runner inc calls
transition version: collected -> failed by runner inc calls
transition timeout: collected -> failed by runner inc calls
transition malformed: collected -> failed by runner inc calls
transition absent: collected -> failed by runner
transition read_next: passed -> passed by runner
transition read_stopped: stopped -> stopped by runner
forbid_state collected when calls > 0
forbid calls > 1
forbid_state stopped when calls == 0

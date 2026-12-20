mode induction
horizon 4
states idle, active
initial idle
roles client
flags started
counter retries 3
transition start: idle -> active by client set started
transition stage: idle -> active by client
transition retry: active -> active by client when started and retries < 2 inc retries
forbid retries > 2
forbid retries > 0 and not started

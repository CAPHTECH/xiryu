# Replay decision D177-1

Source: synthetic incident `lag` in replay.rs, based on #177. No production
telemetry was supplied. This is a single AI-authored proposal frozen before
the evaluation fixtures. No online generator or automatic policy update runs.

At tick 0 the API and bank both speak v1. At tick 1 both upgrades complete.
The bank reports activation, the API does not, and the availability probe
fails. At tick 2 the API reports activation and the probe succeeds.
The completion model predicts success at both ticks. The first disagreement
is at tick 1. The service must remain available throughout, so explaining
this outage does not make it acceptable.

Hypothesis: the API still offers only v1 when the bank drops v1. A coincident
network outage could produce the same probe results. Capture both endpoints'
negotiated protocol offers, activation acknowledgements and network reachability
at the failed handshake to discriminate. If both already offer v2, activation
lag alone cannot explain the failure.

Candidate: keep the completion mask and add one active mask. Feed the active
versions into the unchanged mandatory-link predicate. Preserve atomic updates,
API-first success and bank-first failure followed by recovery. Reject the
alternative that every joint completion causes an outage if it breaks the
atomic example. Do not infer activation from the availability label.

Human decision: accepted for these simulated cases only. The requester
selected this option because activation lag explains the simulated incident.
Source: the #177 implementation review in this session, after proposal
`f7e2905`. This decision authorizes no change to the availability requirement,
the baseline model or any production policy. Recheck D177-1 with the incident,
atomic and historical traces and the #173 laws on every example run.

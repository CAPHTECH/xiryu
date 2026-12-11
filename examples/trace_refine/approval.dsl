# Declarative `.dsl` upper spec for `trace refine --domain state_machine` (see obs_dsl.toml, good_dsl.jsonl).
mode bmc
steps 8

states draft, submitted, approved, paid
initial draft
flags sod_ok, audited

transition submit: draft -> submitted
transition reject: submitted -> draft
transition approve: submitted -> approved set sod_ok
transition audit: approved -> approved when not audited set audited
transition pay: approved -> paid when audited

never state == paid and not sod_ok

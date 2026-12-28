# Generated declarative verdict contract demonstrating Issue #421 origin/synthetic annotations.
mode induction
horizon 3
states ready, checked, verified, violation, inconclusive, rejected, error, audited
initial ready
roles cli
flags tv_checked, proof_accepted, emitted_xry

#: Complete TV and kernel proof checks before producing a verdict
#: src: xiryu-forge-rs/src/verify.rs:1
#: x.frontend.origin: selftest-v014/0.14
#: x.meta.role: user
#: x.meta.group: cli/verdict:check
transition check_proof: ready -> checked by cli set tv_checked, proof_accepted

#: Verdict VERIFIED requires TV + proof acceptance (exit 0, --emit-xry allowed)
#: src: xiryu-forge-rs/src/cli/mod.rs:1
#: x.frontend.origin: selftest-v014/0.14
#: x.meta.role: user
#: x.meta.group: cli/verdict:verified
transition emit_verified: checked -> verified by cli when tv_checked and proof_accepted set emitted_xry

#: Verdict VIOLATION requires TV + proof acceptance (exit 1, --emit-xry allowed)
#: src: xiryu-forge-rs/src/cli/mod.rs:1
#: x.frontend.origin: selftest-v014/0.14
#: x.meta.role: user
#: x.meta.group: cli/verdict:violation
transition emit_violation: checked -> violation by cli when tv_checked and proof_accepted set emitted_xry

#: Non-verdict INCONCLUSIVE suppresses --emit-xry (exit 3)
#: src: xiryu-forge-rs/src/verified_domain_registry.rs:1
#: x.frontend.origin: selftest-v014/0.14
#: x.meta.role: user
#: x.meta.group: cli/verdict:non_verdict
transition emit_inconclusive: ready -> inconclusive by cli set tv_checked

#: Non-verdict REJECTED suppresses --emit-xry (exit 4)
#: src: xiryu-forge-rs/src/frontend_plugin_stdio.rs:1
#: x.frontend.origin: selftest-v014/0.14
#: x.meta.role: user
#: x.meta.group: cli/verdict:non_verdict
transition emit_rejected: ready -> rejected by cli

#: Non-verdict ERROR / DOMAIN MISMATCH suppresses --emit-xry (exit 2)
#: src: xiryu-forge-rs/src/frontend_plugin_stdio.rs:1
#: x.frontend.origin: selftest-v014/0.14
#: x.meta.role: user
#: x.meta.group: cli/verdict:non_verdict
transition emit_error: ready -> error by cli

#: Synthetic scaffolding transition excluded by default during `xiryu meta`
#: src: selftest/v014/generated_verdict_contract.dsl:56
#: x.frontend.origin: selftest-v014/0.14
#: x.meta.role: synthetic
#: x.meta.group: gen/scaffolding:audit
transition audit_done: verified -> audited by cli when tv_checked and proof_accepted

forbid_state verified when not (tv_checked and proof_accepted)
forbid_state violation when not (tv_checked and proof_accepted)
forbid_state inconclusive when emitted_xry
forbid_state rejected when emitted_xry
forbid_state error when emitted_xry

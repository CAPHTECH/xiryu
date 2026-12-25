# Safe AI agent tool-call permission & human-approval policy (--domain workflow).
# Read-only tools execute directly; destructive tools require non-self human approval
# bound to the approved argument digest (`args_digest == approved_digest`).
mode induction
horizon 1

states idle, proposed, approved, executed, rejected
initial idle
roles agent, approver
user llm_agent: agent
user reviewer: approver
records proposer, approver_rec
flags read_done, approved_ok
enum args_digest = unset | v1 | v2
enum approved_digest = unset | v1 | v2

init args_digest == unset and approved_digest == unset and not read_done and not approved_ok

transition run_readonly: idle -> idle by agent set read_done
transition propose_destructive: idle -> proposed by agent record proposer do next.args_digest == v1
transition approve_destructive: proposed -> approved by approver when actor != proposer and args_digest != unset record approver_rec set approved_ok do next.approved_digest == args_digest
transition tamper_args: approved -> approved by agent when args_digest == v1 do next.args_digest == v2
transition reject_destructive: proposed -> rejected by approver when actor != proposer clear approved_ok
transition execute_destructive: approved -> executed by agent when approved_ok and args_digest == approved_digest
transition abort_tampered: approved -> rejected by agent when args_digest != approved_digest clear approved_ok
transition reset: rejected -> idle by agent clear approved_ok clear_record proposer, approver_rec do next.args_digest == unset and next.approved_digest == unset

# Inductive invariants (proved for all depths by k-induction; no unchecked `assume`s).
forbid_state idle when approved_ok or proposer != none or approver_rec != none or approved_digest != unset
forbid_state proposed when approved_ok or approver_rec != none or args_digest == unset or approved_digest != unset
forbid_state approved when not approved_ok or proposer == none or approver_rec == none or approved_digest == unset
forbid_state executed when not approved_ok or proposer == none or approver_rec == none or approved_digest == unset
forbid_state rejected when approved_ok
forbid state == executed and args_digest != approved_digest
separate proposer approver_rec

# Self-verification model of xiryu v0.14.0 Tier 1 / Tier 2 / plugin verdict, exit-code,
# and --emit-xry suppression contracts (Issues #423, #425, #426).
mode induction
steps 4

enum kind = native_tier2 | plugin_tier1 | plugin_tier2
enum phase = idle | running | answered
enum verdict = none | verified | violation | inconclusive | rejected | domain_mismatch | tier_conflict | error
int exit_code 0..4
var tv_ok
var proof_ok
var budget_ok
var emitted_xry

init phase == idle and verdict == none and exit_code == 0 and not tv_ok and not proof_ok and not budget_ok and not emitted_xry

sequence start {
  step load_ok: phase == idle and not emitted_xry => next.phase == running
}

action finish_verified: phase == running => next.phase == answered and next.verdict == verified and next.exit_code == 0 and next.tv_ok and next.proof_ok and next.budget_ok and next.emitted_xry
action finish_violation: phase == running => next.phase == answered and next.verdict == violation and next.exit_code == 1 and next.tv_ok and next.proof_ok and next.emitted_xry
action finish_inconclusive: phase == running => next.phase == answered and next.verdict == inconclusive and next.exit_code == 3 and next.tv_ok and not next.budget_ok and not next.emitted_xry
action finish_rejected: phase == running => next.phase == answered and next.verdict == rejected and next.exit_code == 4 and not next.proof_ok and not next.emitted_xry
action finish_mismatch: phase == running and (kind == native_tier2 or kind == plugin_tier2) => next.phase == answered and next.verdict == domain_mismatch and next.exit_code == 2 and not next.tv_ok and not next.emitted_xry
action finish_conflict: phase == running => next.phase == answered and next.verdict == tier_conflict and next.exit_code == 2 and not next.emitted_xry
action finish_error: phase == running => next.phase == answered and next.verdict == error and next.exit_code == 2 and not next.emitted_xry

forbid emitted_xry and not emit_allowed(verdict)
forbid verdict == verified and (not tv_ok or not proof_ok or not budget_ok or exit_code != 0)
forbid verdict == violation and (not tv_ok or not proof_ok or exit_code != 1)
forbid verdict == inconclusive and (exit_code != 3 or emitted_xry)
forbid verdict == rejected and (exit_code != 4 or emitted_xry)
forbid (verdict == domain_mismatch or verdict == tier_conflict or verdict == error) and (exit_code != 2 or emitted_xry)

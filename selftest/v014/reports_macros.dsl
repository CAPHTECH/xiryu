# Dogfooding `enum_value` step macros (Issue #437) alongside selftest/artifacts/reports.dsl.
mode bmc
steps 2

enum report = genuine | wrong_status | wrong_exit | other_schema | other_plan | repeated_key | missing_state | missing_candidates | truncated | extra_field | other_version
enum answer = none | accepted | refused

init report == genuine and answer == none

sequence tamper_status {
  apply t: tamper_report(wrong_status)
  apply d: decide_extract(report)
}

sequence tamper_exit {
  apply t: tamper_report(wrong_exit)
  apply d: decide_extract(report)
}

sequence tamper_schema {
  apply t: tamper_report(other_schema)
  apply d: decide_extract(report)
}

sequence tamper_repeat {
  apply t: tamper_report(repeated_key)
  apply d: decide_extract(report)
}

sequence tamper_truncated {
  apply t: tamper_report(truncated)
  apply d: decide_extract(report)
}

sequence tamper_extra {
  apply t: tamper_report(extra_field)
  apply d: decide_extract(report)
}

forbid answer == accepted and is_hard_tamper(report)

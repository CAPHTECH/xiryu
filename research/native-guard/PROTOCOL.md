# Native Guard corpus (#478)

Freeze the 14 repository prefixes, sparse paths and 21 pack invocations in
targets from docs/guard-corpus.md at 25e1b41. Check the archive commit and
read only regular configuration inputs. Never build or execute the samples.
Use the release binary with each input tree as cwd and a fresh --json-out
destination outside it. Measure elapsed wall time per process including startup,
excluding download and extraction. Keep the no-match errors in the denominator.

Separate selected units into verdict, no verdict and not applicable. Count
excluded and skipped files separately. Keep check results separate from units.
Reject inconsistent totals or mismatched exit codes. Count refusal causes,
including skipped inputs and errors before selection. Do not infer an improvement
from the old checked column. Retain all missing data and differences in scope.

Independently compare compose.healthcheck with PyYAML on all single-document
Compose mappings with simple service names, literal service mappings and either
an explicit healthcheck with a test or no healthcheck. Exclude indirection and
overrides from this comparison. Count mismatches and unreviewed results.
This checks agreement with the static policy only. No deployment inference.

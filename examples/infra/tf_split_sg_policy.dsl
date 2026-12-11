# Policy for the Terraform plan `fixtures/tf_plan_split_sg.json` (60-second demo in README.md).
# The `orders` database is not `publicly_accessible` and is encrypted, and neither of its two
# security groups opens 0.0.0.0/0 (one allows 0.0.0.0/1, the other 128.0.0.0/1). Their union is
# every IPv4 address, so `domain extract` sets `public_db_exposed` and this policy is VIOLATED.
# Regenerate the include with:
#   xiryu domain extract terraform examples/infra/fixtures/tf_plan_split_sg.json -o examples/infra/tf_split_sg_extracted.dsl
mode bmc
steps 0

include tf_split_sg_extracted.dsl

forbid_flag publicly_accessible
require_encryption not has_unencrypted_storage
forbid_public_db public_db_exposed

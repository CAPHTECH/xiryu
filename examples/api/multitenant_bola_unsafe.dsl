# Unsafe multi-tenant object endpoint (`GET/PATCH /documents/{id}`, `--domain workflow`):
# Endpoint checks authentication/role (`by api_client`) without verifying object-level
# ownership (`actor == doc_owner`), allowing `tenant_b` to read/overwrite `tenant_a`'s
# document (OWASP API1 Broken Object Level Authorization / IDOR).
mode bmc
horizon 2

states uninitialized, active
initial uninitialized
roles api_client
user tenant_a: api_client
user tenant_b: api_client
records doc_owner, last_reader, last_writer

transition create_doc: uninitialized -> active by api_client record doc_owner
# BUG: checks authenticated role `by api_client`, omitting object ownership `when actor == doc_owner`!
transition get_doc_bola: active -> active by api_client record last_reader
transition patch_doc_bola: active -> active by api_client record last_writer

forbid (last_reader != none and last_reader != doc_owner) or (last_writer != none and last_writer != doc_owner)

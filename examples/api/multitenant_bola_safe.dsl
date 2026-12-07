# Safe multi-tenant object endpoint (`GET/PATCH /documents/{id}`, `--domain workflow`).
# Both `tenant_a` and `tenant_b` hold the authenticated `api_client` role, so role/JWT
# checks alone are insufficient: object-level ownership (`actor == doc_owner`) is enforced
# on every read and write, preventing OWASP API1 BOLA / IDOR at all depths (`mode induction`).
mode induction
horizon 1

states uninitialized, active
initial uninitialized
roles api_client
user tenant_a: api_client
user tenant_b: api_client
records doc_owner, last_reader, last_writer
flags rejected_cross_tenant

assume state == uninitialized -> (doc_owner == none and last_reader == none and last_writer == none)
assume state == active -> doc_owner != none

transition create_doc: uninitialized -> active by api_client record doc_owner
transition get_doc_authorized: active -> active by api_client when actor == doc_owner clear rejected_cross_tenant record last_reader
transition patch_doc_authorized: active -> active by api_client when actor == doc_owner clear rejected_cross_tenant record last_writer
transition reject_bola_attempt: active -> active by api_client when actor != doc_owner set rejected_cross_tenant

forbid (last_reader != none and last_reader != doc_owner) or (last_writer != none and last_writer != doc_owner)

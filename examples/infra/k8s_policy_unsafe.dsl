# Policy verification for unsafe Kubernetes manifest (`k8s_deploy_unsafe.yml`).
mode bmc
steps 0

include k8s_unsafe_extracted.dsl

forbid_flag has_public_ingress
forbid_flag has_broad_public_ingress
require_auth default_deny_ingress and has_network_policy
require_healthy cfg_web_api_has_pdb and (cfg_web_api_replicas - cfg_web_api_max_unavailable) >= 2
no_single_point_of_failure cfg_web_api_replicas

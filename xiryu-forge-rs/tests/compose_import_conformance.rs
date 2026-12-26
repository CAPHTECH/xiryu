//! Persistent BoDD conformance runner for `compose::import_spec::ComposeImportPolicy`.

use xiryu_forge_rs::compose::import_impl::DefaultComposeImportPolicy;
use xiryu_forge_rs::compose::import_spec::conformance;

#[test]
fn accepts_scalar_and_map_struct_pool_cells() {
    conformance::contract_accepts_scalar_and_map_struct_pool_cells(&DefaultComposeImportPolicy);
}

#[test]
fn rejects_queue_bag_container_internals() {
    conformance::contract_rejects_queue_bag_container_internals(&DefaultComposeImportPolicy);
}

#[test]
fn rejects_raw_trans_fairness_and_non_safety_mode() {
    conformance::contract_rejects_raw_trans_fairness_and_non_safety_mode(
        &DefaultComposeImportPolicy,
    );
}

#[test]
fn validates_dotted_and_indexed_column_names() {
    conformance::contract_validates_dotted_and_indexed_column_names(&DefaultComposeImportPolicy);
}

#[test]
fn enforces_all_four_import_budgets() {
    conformance::contract_enforces_all_four_import_budgets(&DefaultComposeImportPolicy);
}

#[test]
fn validates_external_actions_and_detects_duplicates_unknowns() {
    conformance::contract_validates_external_actions_and_detects_duplicates_unknowns(
        &DefaultComposeImportPolicy,
    );
}

#[test]
fn classifies_solo_and_sync_external_steps() {
    conformance::contract_classifies_solo_and_sync_external_steps(&DefaultComposeImportPolicy);
}

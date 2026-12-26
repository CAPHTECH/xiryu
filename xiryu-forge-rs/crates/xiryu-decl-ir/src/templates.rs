//! Built-in declarative DSFL TOML templates embedded at compile time so
//! `xiryu-forge` can execute `decl-check` and `decl-gate` cleanly without Python or external files.
//! When `templates_dir` is supplied at runtime (for example by the Python Strangler-Fig bridge),
//! on-disk `.toml` files in `templates_dir` take precedence over these embedded defaults.

pub const BUILTIN_TEMPLATES: &[(&str, &str)] = &[
    (
        "cluster",
        include_str!("../../../../xiryu-forge/declarative_templates/cluster.toml"),
    ),
    (
        "config_policy",
        include_str!("../../../../xiryu-forge/declarative_templates/config_policy.toml"),
    ),
    (
        "db_migration",
        include_str!("../../../../xiryu-forge/declarative_templates/db_migration.toml"),
    ),
    (
        "protocol",
        include_str!("../../../../xiryu-forge/declarative_templates/protocol.toml"),
    ),
    (
        "security_protocol",
        include_str!("../../../../xiryu-forge/declarative_templates/security_protocol.toml"),
    ),
    (
        "state_machine",
        include_str!("../../../../xiryu-forge/declarative_templates/state_machine.toml"),
    ),
    (
        "workflow",
        include_str!("../../../../xiryu-forge/declarative_templates/workflow.toml"),
    ),
];

pub fn builtin_template(name: &str) -> Option<&'static str> {
    BUILTIN_TEMPLATES
        .iter()
        .find(|(n, _)| *n == name)
        .map(|(_, src)| *src)
}

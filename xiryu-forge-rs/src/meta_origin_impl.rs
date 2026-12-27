//! Volatile BoDD Phase B implementation for [`MetaOriginPolicy`] (Issue #421).

use std::collections::{BTreeMap, BTreeSet};

use crate::annotations::SpecAnnotations;
use crate::json::Json;
use crate::meta_origin_spec::{
    MetaFilterResult, MetaOriginError, MetaOriginPolicy, MetaOutcomeKind, MetaRole,
    MetaTargetGroup, MetaTargetOrigin, MetaTargetRecord, SpecMetaOrigin,
    EXTERNAL_FRONTEND_ASSUMPTION, EXT_FRONTEND_ORIGIN, EXT_META_GROUP, EXT_META_ROLE,
};

pub struct DefaultMetaOriginPolicy;

fn is_valid_token(value: &str) -> bool {
    let mut bytes = value.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    if !first.is_ascii_alphanumeric() {
        return false;
    }
    bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'/' | b'-'))
}

fn dedup_preserve_order(items: &[String], skip_empty: bool) -> Vec<String> {
    let mut seen = BTreeSet::new();
    let mut out = Vec::new();
    for item in items {
        if skip_empty && item.is_empty() {
            continue;
        }
        if seen.insert(item.as_str()) {
            out.push(item.clone());
        }
    }
    out
}

fn normalize_origins(origins: &[String]) -> Vec<String> {
    let mut out = origins.to_vec();
    out.sort();
    out.dedup();
    out
}

fn outcome_severity(kind: MetaOutcomeKind) -> u8 {
    match kind {
        MetaOutcomeKind::Passed => 0,
        MetaOutcomeKind::Waived => 1,
        MetaOutcomeKind::ReviewRequired => 2,
        MetaOutcomeKind::Inconclusive => 3,
        MetaOutcomeKind::Vacuous => 4,
        MetaOutcomeKind::Failed => 5,
    }
}

fn merge_outcome(
    current: Option<MetaOutcomeKind>,
    next: Option<MetaOutcomeKind>,
) -> Option<MetaOutcomeKind> {
    match (current, next) {
        (None, other) | (other, None) => other,
        (Some(a), Some(b)) => {
            if outcome_severity(b) > outcome_severity(a) {
                Some(b)
            } else {
                Some(a)
            }
        }
    }
}

impl MetaOriginPolicy for DefaultMetaOriginPolicy {
    fn parse_block_origin(
        &self,
        file: Option<&str>,
        line: usize,
        src: &[String],
        ext: &[(String, String)],
    ) -> Result<Option<MetaTargetOrigin>, MetaOriginError> {
        let mut role: Option<MetaRole> = None;
        let mut group: Option<String> = None;
        let mut frontend_origin: Option<String> = None;
        let owned_file = || file.map(str::to_owned);

        for (key, value) in ext {
            if key == EXT_META_ROLE {
                if role.is_some() {
                    return Err(MetaOriginError::DuplicateKey {
                        key: key.clone(),
                        file: owned_file(),
                        line,
                    });
                }
                role = Some(match value.as_str() {
                    "user" => MetaRole::User,
                    "synthetic" => MetaRole::Synthetic,
                    _ => {
                        return Err(MetaOriginError::InvalidRole {
                            value: value.clone(),
                            file: owned_file(),
                            line,
                        });
                    }
                });
            } else if key == EXT_META_GROUP {
                if group.is_some() {
                    return Err(MetaOriginError::DuplicateKey {
                        key: key.clone(),
                        file: owned_file(),
                        line,
                    });
                }
                if !is_valid_token(value) {
                    return Err(MetaOriginError::InvalidGroup {
                        value: value.clone(),
                        file: owned_file(),
                        line,
                    });
                }
                group = Some(value.clone());
            } else if key == EXT_FRONTEND_ORIGIN {
                if frontend_origin.is_some() {
                    return Err(MetaOriginError::DuplicateKey {
                        key: key.clone(),
                        file: owned_file(),
                        line,
                    });
                }
                if !is_valid_token(value) {
                    return Err(MetaOriginError::InvalidFrontendOrigin {
                        value: value.clone(),
                        file: owned_file(),
                        line,
                    });
                }
                frontend_origin = Some(value.clone());
            }
        }

        if role.is_none() && group.is_none() && frontend_origin.is_none() {
            return Ok(None);
        }

        Ok(Some(MetaTargetOrigin {
            role: role.unwrap_or(MetaRole::User),
            group,
            frontend_origin,
            src: dedup_preserve_order(src, false),
        }))
    }

    fn extract_spec_origin(
        &self,
        anns: &SpecAnnotations,
    ) -> Result<SpecMetaOrigin, MetaOriginError> {
        let mut by_loc = BTreeMap::new();
        let mut origins = BTreeSet::new();

        let mut entries: Vec<_> = anns.by_loc.iter().collect();
        entries.sort_by(|((file_a, line_a), _), ((file_b, line_b), _)| {
            (file_a, line_a).cmp(&(file_b, line_b))
        });

        for ((file, line), ann) in entries {
            if let Some(origin) =
                self.parse_block_origin(file.as_deref(), *line, &ann.src, &ann.ext)?
            {
                if let Some(frontend_origin) = &origin.frontend_origin {
                    origins.insert(frontend_origin.clone());
                }
                by_loc.insert((file.clone(), *line), origin);
            }
        }

        Ok(SpecMetaOrigin {
            by_loc,
            frontend_origins: origins.into_iter().collect(),
        })
    }

    fn effective_role(&self, origin: &SpecMetaOrigin, file: Option<&str>, line: usize) -> MetaRole {
        origin
            .by_loc
            .get(&(file.map(str::to_owned), line))
            .map(|entry| entry.role)
            .unwrap_or(MetaRole::User)
    }

    fn filter_targets(
        &self,
        targets: &[MetaTargetRecord],
        include_synthetic: bool,
    ) -> MetaFilterResult {
        if include_synthetic {
            return MetaFilterResult {
                active: targets.to_vec(),
                excluded_synthetic: Vec::new(),
                excluded_synthetic_count: 0,
            };
        }

        let mut active = Vec::new();
        let mut excluded_synthetic = Vec::new();
        for target in targets {
            match target.role {
                MetaRole::User => active.push(target.clone()),
                MetaRole::Synthetic => excluded_synthetic.push(target.clone()),
            }
        }
        let excluded_synthetic_count = excluded_synthetic.len();
        MetaFilterResult {
            active,
            excluded_synthetic,
            excluded_synthetic_count,
        }
    }

    fn group_targets(&self, targets: &[MetaTargetRecord]) -> Vec<MetaTargetGroup> {
        let mut groups: Vec<MetaTargetGroup> = Vec::new();
        let mut group_indices: BTreeMap<String, usize> = BTreeMap::new();
        let mut seen_src_by_group: Vec<BTreeSet<String>> = Vec::new();

        for target in targets {
            if let Some(group_id) = &target.group {
                if let Some(&idx) = group_indices.get(group_id) {
                    let group = &mut groups[idx];
                    let seen_src = &mut seen_src_by_group[idx];
                    for src in &target.src {
                        if seen_src.insert(src.clone()) {
                            group.src.push(src.clone());
                        }
                    }
                    group.members.push(target.clone());
                    group.rollup_outcome = merge_outcome(group.rollup_outcome, target.outcome);
                    continue;
                }

                let idx = groups.len();
                group_indices.insert(group_id.clone(), idx);
                let deduped_src = dedup_preserve_order(&target.src, false);
                seen_src_by_group.push(deduped_src.iter().cloned().collect());
                groups.push(MetaTargetGroup {
                    group_id: Some(group_id.clone()),
                    src: deduped_src,
                    members: vec![target.clone()],
                    rollup_outcome: target.outcome,
                });
            } else {
                let deduped_src = dedup_preserve_order(&target.src, false);
                seen_src_by_group.push(deduped_src.iter().cloned().collect());
                groups.push(MetaTargetGroup {
                    group_id: None,
                    src: deduped_src,
                    members: vec![target.clone()],
                    rollup_outcome: target.outcome,
                });
            }
        }

        groups
    }

    fn format_src_locations(&self, src: &[String]) -> Option<String> {
        let deduped = dedup_preserve_order(src, true);
        if deduped.is_empty() {
            None
        } else {
            Some(deduped.join(", "))
        }
    }

    fn apply_origin_to_assurance(&self, base_assurance: &str, origins: &[String]) -> String {
        if origins.is_empty() {
            return base_assurance.to_owned();
        }
        let norm = normalize_origins(origins);
        let note = format!(
            "external frontend origin: {} (lowering to .dsl is NOT independently translation-validated; trusted boundary)",
            norm.join(", ")
        );
        if base_assurance.is_empty() {
            note
        } else {
            format!("{base_assurance}; {note}")
        }
    }

    fn apply_origin_to_unmodeled(&self, base_unmodeled: &str, origins: &[String]) -> String {
        if origins.is_empty() {
            return base_unmodeled.to_owned();
        }
        let norm = normalize_origins(origins);
        let note = format!(
            "front-end lowering from {} to .dsl is NOT independently translation-validated (trusted boundary)",
            norm.join(", ")
        );
        if base_unmodeled.is_empty() {
            note
        } else {
            format!("{base_unmodeled}; {note}")
        }
    }

    fn attach_origin_evidence(&self, ev: &mut Json, origins: &[String]) {
        if origins.is_empty() {
            return;
        }
        let Json::Object(entries) = ev else {
            return;
        };

        let norm = normalize_origins(origins);
        let ext_value = Json::Object(vec![
            ("present".to_string(), Json::Bool(true)),
            (
                "origins".to_string(),
                Json::Array(norm.into_iter().map(Json::Str).collect()),
            ),
            ("translation_validated".to_string(), Json::Bool(false)),
            (
                "assumption".to_string(),
                Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string()),
            ),
        ]);

        if let Some((_, existing)) = entries.iter_mut().find(|(k, _)| k == "external_frontend") {
            *existing = ext_value;
        } else {
            entries.push(("external_frontend".to_string(), ext_value));
        }

        let assumption = Json::Str(EXTERNAL_FRONTEND_ASSUMPTION.to_string());
        if let Some((_, existing)) = entries.iter_mut().find(|(k, _)| k == "assumptions") {
            if let Json::Array(items) = existing {
                if !items.iter().any(|item| item == &assumption) {
                    items.push(assumption);
                }
            } else {
                *existing = Json::Array(vec![assumption]);
            }
        } else {
            entries.push(("assumptions".to_string(), Json::Array(vec![assumption])));
        }
    }
}

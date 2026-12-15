//! Pure-Rust IPv4/IPv6 CIDR set arithmetic and network classification (`zero external crates`).

use std::net::{Ipv4Addr, Ipv6Addr};

use super::yaml::Val;
use super::{py_repr, ConfigExtractError};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Ipv4Net {
    pub addr: u32,
    pub prefix: u8,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Ipv6Net {
    pub addr: u128,
    pub prefix: u8,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum IpNet {
    V4(Ipv4Net),
    V6(Ipv6Net),
}

fn v4_mask(prefix: u8) -> u32 {
    if prefix == 0 {
        0
    } else {
        u32::MAX << (32 - prefix)
    }
}

fn v6_mask(prefix: u8) -> u128 {
    if prefix == 0 {
        0
    } else {
        u128::MAX << (128 - prefix)
    }
}

impl Ipv4Net {
    pub fn new(addr: u32, prefix: u8) -> Result<Self, String> {
        if prefix > 32 {
            return Err(format!("invalid IPv4 prefix length /{prefix}"));
        }
        Ok(Self {
            addr: addr & v4_mask(prefix),
            prefix,
        })
    }

    pub fn subnet_of(self, other: Self) -> bool {
        self.prefix >= other.prefix && (self.addr & v4_mask(other.prefix)) == other.addr
    }

    pub fn num_addresses(self) -> u64 {
        1u64 << (32 - self.prefix)
    }

    pub fn address_exclude(self, other: Self) -> Vec<Self> {
        if !other.subnet_of(self) || other.prefix == self.prefix {
            return Vec::new();
        }
        let mut out = Vec::with_capacity((other.prefix - self.prefix) as usize);
        for p in (self.prefix + 1)..=other.prefix {
            let bit = 1u32 << (32 - p);
            let sib = (other.addr & v4_mask(p)) ^ bit;
            out.push(Self { addr: sib, prefix: p });
        }
        out
    }
}

impl Ipv6Net {
    pub fn new(addr: u128, prefix: u8) -> Result<Self, String> {
        if prefix > 128 {
            return Err(format!("invalid IPv6 prefix length /{prefix}"));
        }
        Ok(Self {
            addr: addr & v6_mask(prefix),
            prefix,
        })
    }

    pub fn subnet_of(self, other: Self) -> bool {
        self.prefix >= other.prefix && (self.addr & v6_mask(other.prefix)) == other.addr
    }

    pub fn address_exclude(self, other: Self) -> Vec<Self> {
        if !other.subnet_of(self) || other.prefix == self.prefix {
            return Vec::new();
        }
        let mut out = Vec::with_capacity((other.prefix - self.prefix) as usize);
        for p in (self.prefix + 1)..=other.prefix {
            let bit = 1u128 << (128 - p);
            let sib = (other.addr & v6_mask(p)) ^ bit;
            out.push(Self { addr: sib, prefix: p });
        }
        out
    }
}

pub fn parse_cidr(raw: &str, context: &str) -> Result<IpNet, ConfigExtractError> {
    if raw.contains('%') {
        return Err(ConfigExtractError::new(format!(
            "invalid {context} {}: zone ID not supported in CIDR",
            py_repr(raw)
        )));
    }
    if let Some((ip_part, pfx_part)) = raw.split_once('/') {
        if pfx_part.is_empty() || !pfx_part.bytes().all(|b| b.is_ascii_digit()) {
            return Err(ConfigExtractError::new(format!(
                "invalid {context} {}: invalid prefix length",
                py_repr(raw)
            )));
        }
        // Match Python ipaddress: leading zeros rejected except single "0"
        if pfx_part.len() > 1 && pfx_part.starts_with('0') {
            return Err(ConfigExtractError::new(format!(
                "invalid {context} {}: leading zero in prefix length",
                py_repr(raw)
            )));
        }
        if let Ok(v4) = ip_part.parse::<Ipv4Addr>() {
            let pfx = pfx_part.parse::<u8>().map_err(|_| {
                ConfigExtractError::new(format!(
                    "invalid {context} {}: prefix length out of range",
                    py_repr(raw)
                ))
            })?;
            let net = Ipv4Net::new(u32::from(v4), pfx).map_err(|e| {
                ConfigExtractError::new(format!("invalid {context} {}: {e}", py_repr(raw)))
            })?;
            return Ok(IpNet::V4(net));
        }
        if let Ok(v6) = ip_part.parse::<Ipv6Addr>() {
            let pfx = pfx_part.parse::<u8>().map_err(|_| {
                ConfigExtractError::new(format!(
                    "invalid {context} {}: prefix length out of range",
                    py_repr(raw)
                ))
            })?;
            let net = Ipv6Net::new(u128::from(v6), pfx).map_err(|e| {
                ConfigExtractError::new(format!("invalid {context} {}: {e}", py_repr(raw)))
            })?;
            return Ok(IpNet::V6(net));
        }
        // Also support Python netmask strings like 10.0.0.0/255.0.0.0 if given
        if let (Ok(v4), Ok(mask_v4)) = (ip_part.parse::<Ipv4Addr>(), pfx_part.parse::<Ipv4Addr>()) {
            let m = u32::from(mask_v4);
            let inv = !m;
            if inv == 0 || (inv & (inv + 1)) == 0 {
                let pfx = m.leading_ones() as u8;
                return Ok(IpNet::V4(Ipv4Net {
                    addr: u32::from(v4) & m,
                    prefix: pfx,
                }));
            }
        }
        Err(ConfigExtractError::new(format!(
            "invalid {context} {}: invalid IP network",
            py_repr(raw)
        )))
    } else if let Ok(v4) = raw.parse::<Ipv4Addr>() {
        Ok(IpNet::V4(Ipv4Net {
            addr: u32::from(v4),
            prefix: 32,
        }))
    } else if let Ok(v6) = raw.parse::<Ipv6Addr>() {
        Ok(IpNet::V6(Ipv6Net {
            addr: u128::from(v6),
            prefix: 128,
        }))
    } else {
        Err(ConfigExtractError::new(format!(
            "invalid {context} {}: does not appear to be an IPv4 or IPv6 network",
            py_repr(raw)
        )))
    }
}

pub fn collapse_v4(nets: &[Ipv4Net]) -> Vec<Ipv4Net> {
    if nets.is_empty() {
        return Vec::new();
    }
    let mut sorted = nets.to_vec();
    sorted.sort();
    sorted.dedup();
    let mut stack: Vec<Ipv4Net> = Vec::with_capacity(sorted.len());
    for net in sorted {
        if let Some(&prev) = stack.last() {
            if net.subnet_of(prev) {
                continue;
            }
        }
        stack.push(net);
        while stack.len() >= 2 {
            let n = stack.len();
            let a = stack[n - 2];
            let b = stack[n - 1];
            if a.prefix == b.prefix && a.prefix > 0 {
                let bit = 1u32 << (32 - a.prefix);
                if (a.addr & bit) == 0 && (a.addr ^ bit) == b.addr {
                    stack.pop();
                    stack.pop();
                    stack.push(Ipv4Net {
                        addr: a.addr,
                        prefix: a.prefix - 1,
                    });
                    continue;
                }
            }
            break;
        }
    }
    stack
}

pub fn collapse_v6(nets: &[Ipv6Net]) -> Vec<Ipv6Net> {
    if nets.is_empty() {
        return Vec::new();
    }
    let mut sorted = nets.to_vec();
    sorted.sort();
    sorted.dedup();
    let mut stack: Vec<Ipv6Net> = Vec::with_capacity(sorted.len());
    for net in sorted {
        if let Some(&prev) = stack.last() {
            if net.subnet_of(prev) {
                continue;
            }
        }
        stack.push(net);
        while stack.len() >= 2 {
            let n = stack.len();
            let a = stack[n - 2];
            let b = stack[n - 1];
            if a.prefix == b.prefix && a.prefix > 0 {
                let bit = 1u128 << (128 - a.prefix);
                if (a.addr & bit) == 0 && (a.addr ^ bit) == b.addr {
                    stack.pop();
                    stack.pop();
                    stack.push(Ipv6Net {
                        addr: a.addr,
                        prefix: a.prefix - 1,
                    });
                    continue;
                }
            }
            break;
        }
    }
    stack
}

pub fn subtract_v4(base_nets: &[Ipv4Net], exclude_nets: &[Ipv4Net]) -> Vec<Ipv4Net> {
    if base_nets.is_empty() {
        return Vec::new();
    }
    let mut remaining = collapse_v4(base_nets);
    for &exc in exclude_nets {
        let mut next = Vec::with_capacity(remaining.len());
        for net in remaining {
            if net.subnet_of(exc) {
                continue;
            }
            if exc.subnet_of(net) {
                next.extend(net.address_exclude(exc));
            } else {
                next.push(net);
            }
        }
        remaining = collapse_v4(&next);
        if remaining.is_empty() {
            break;
        }
    }
    remaining
}

pub fn subtract_v6(base_nets: &[Ipv6Net], exclude_nets: &[Ipv6Net]) -> Vec<Ipv6Net> {
    if base_nets.is_empty() {
        return Vec::new();
    }
    let mut remaining = collapse_v6(base_nets);
    for &exc in exclude_nets {
        let mut next = Vec::with_capacity(remaining.len());
        for net in remaining {
            if net.subnet_of(exc) {
                continue;
            }
            if exc.subnet_of(net) {
                next.extend(net.address_exclude(exc));
            } else {
                next.push(net);
            }
        }
        remaining = collapse_v6(&next);
        if remaining.is_empty() {
            break;
        }
    }
    remaining
}

pub fn exclude_cidr_list(
    base_net: IpNet,
    except_cidrs: &[Val],
) -> Result<(Vec<Ipv4Net>, Vec<Ipv6Net>), ConfigExtractError> {
    let mut same_v4 = Vec::new();
    let mut same_v6 = Vec::new();
    for raw_exc in except_cidrs {
        let Some(exc_s) = raw_exc.as_str() else {
            return Err(ConfigExtractError::new(format!(
                "Kubernetes NetworkPolicy `ipBlock.except` entries must be strings, got {}",
                raw_exc.py_type_name()
            )));
        };
        let s = exc_s.trim();
        if s.is_empty() {
            return Err(ConfigExtractError::new(
                "Kubernetes NetworkPolicy `ipBlock.except` entries cannot be empty",
            ));
        }
        match (base_net, parse_cidr(s, "Kubernetes NetworkPolicy ipBlock.except CIDR")?) {
            (IpNet::V4(_), IpNet::V4(ev4)) => same_v4.push(ev4),
            (IpNet::V6(_), IpNet::V6(ev6)) => same_v6.push(ev6),
            _ => {}
        }
    }
    match base_net {
        IpNet::V4(b4) => Ok((subtract_v4(&[b4], &same_v4), Vec::new())),
        IpNet::V6(b6) => Ok((Vec::new(), subtract_v6(&[b6], &same_v6))),
    }
}

fn non_external_v4_nets() -> Vec<Ipv4Net> {
    // 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8,
    // 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4
    vec![
        Ipv4Net { addr: 0x0000_0000, prefix: 8 },
        Ipv4Net { addr: 0x0A00_0000, prefix: 8 },
        Ipv4Net { addr: 0x6440_0000, prefix: 10 },
        Ipv4Net { addr: 0x7F00_0000, prefix: 8 },
        Ipv4Net { addr: 0xA9FE_0000, prefix: 16 },
        Ipv4Net { addr: 0xAC10_0000, prefix: 12 },
        Ipv4Net { addr: 0xC0A8_0000, prefix: 16 },
        Ipv4Net { addr: 0xE000_0000, prefix: 4 },
        Ipv4Net { addr: 0xF000_0000, prefix: 4 },
    ]
}

fn non_external_v6_nets() -> Vec<Ipv6Net> {
    // ::/128, ::1/128, fc00::/7, fe80::/10, ff00::/8
    vec![
        Ipv6Net { addr: 0, prefix: 128 },
        Ipv6Net { addr: 1, prefix: 128 },
        Ipv6Net { addr: 0xFC00u128 << 112, prefix: 7 },
        Ipv6Net { addr: 0xFE80u128 << 112, prefix: 10 },
        Ipv6Net { addr: 0xFF00u128 << 112, prefix: 8 },
    ]
}

pub const BROAD_PUBLIC_IPV4_THRESHOLD: u64 = 1u64 << 24;
pub const BROAD_PUBLIC_IPV6_THRESHOLD: u128 = 1u128 << 96;
pub const PUBLIC_WILDCARD_SOURCES: &[&str] = &["*", "internet", "any"];
pub const AZURE_INTERNAL_PREFIXES: &[&str] = &["virtualnetwork", "azureloadbalancer"];

pub fn is_public_wildcard_source(low: &str) -> bool {
    PUBLIC_WILDCARD_SOURCES.contains(&low)
}

pub fn is_azure_internal_prefix(low: &str) -> bool {
    AZURE_INTERNAL_PREFIXES.contains(&low)
}

pub fn is_azure_non_cidr_prefix(low: &str) -> bool {
    is_public_wildcard_source(low) || is_azure_internal_prefix(low)
}

pub fn nets_cover_all(v4_nets: &[Ipv4Net], v6_nets: &[Ipv6Net]) -> bool {
    let full_v4 = Ipv4Net { addr: 0, prefix: 0 };
    if !v4_nets.is_empty() && collapse_v4(v4_nets) == [full_v4] {
        return true;
    }
    let full_v6 = Ipv6Net { addr: 0, prefix: 0 };
    !v6_nets.is_empty() && collapse_v6(v6_nets) == [full_v6]
}

pub fn count_external_addresses(v4_nets: &[Ipv4Net], v6_nets: &[Ipv6Net]) -> (u64, u128) {
    let rem_v4 = subtract_v4(v4_nets, &non_external_v4_nets());
    let rem_v6 = subtract_v6(v6_nets, &non_external_v6_nets());
    let v4_cnt: u64 = rem_v4.iter().map(|n| n.num_addresses()).sum();
    // Every non-empty non_external_v6_nets exclusion splits `::/0`, so remaining prefix >= 1.
    let v6_cnt: u128 = rem_v6.iter().fold(0u128, |acc, n| {
        if n.prefix == 0 {
            u128::MAX
        } else {
            acc.saturating_add(1u128 << (128 - n.prefix))
        }
    });
    (v4_cnt, v6_cnt)
}

pub fn nets_are_broad_public(v4_nets: &[Ipv4Net], v6_nets: &[Ipv6Net]) -> bool {
    if nets_cover_all(v4_nets, v6_nets) {
        return true;
    }
    let (ext_v4, ext_v6) = count_external_addresses(v4_nets, v6_nets);
    ext_v4 >= BROAD_PUBLIC_IPV4_THRESHOLD || ext_v6 >= BROAD_PUBLIC_IPV6_THRESHOLD
}

pub fn nets_are_external(v4_nets: &[Ipv4Net], v6_nets: &[Ipv6Net]) -> bool {
    if nets_cover_all(v4_nets, v6_nets) {
        return true;
    }
    let (ext_v4, ext_v6) = count_external_addresses(v4_nets, v6_nets);
    ext_v4 >= 1 || ext_v6 >= 1
}

pub fn parse_cidr_entries(
    cidrs: Option<&[Val]>,
    allow_wildcards: bool,
) -> Result<(bool, Vec<Ipv4Net>, Vec<Ipv6Net>), ConfigExtractError> {
    let Some(items) = cidrs else {
        return Ok((false, Vec::new(), Vec::new()));
    };
    let mut saw_wildcard = false;
    let mut v4_nets = Vec::new();
    let mut v6_nets = Vec::new();
    for raw in items {
        let Some(rs) = raw.as_str() else {
            return Err(ConfigExtractError::new(format!(
                "CIDR entry must be a string, got {}",
                raw.py_type_name()
            )));
        };
        let s = rs.trim();
        if s.is_empty() {
            return Err(ConfigExtractError::new("CIDR entry cannot be empty"));
        }
        if allow_wildcards {
            let low = s.to_ascii_lowercase();
            if is_public_wildcard_source(&low) {
                saw_wildcard = true;
                continue;
            }
            if is_azure_internal_prefix(&low) {
                continue;
            }
        }
        match parse_cidr(s, "CIDR")? {
            IpNet::V4(n) => v4_nets.push(n),
            IpNet::V6(n) => v6_nets.push(n),
        }
    }
    Ok((saw_wildcard, v4_nets, v6_nets))
}

pub fn parse_cidr_str_entries(
    cidrs: &[String],
    allow_wildcards: bool,
) -> Result<(bool, Vec<Ipv4Net>, Vec<Ipv6Net>), ConfigExtractError> {
    let vals: Vec<Val> = cidrs.iter().map(|s| Val::Str(s.clone())).collect();
    parse_cidr_entries(Some(&vals), allow_wildcards)
}

pub fn cidr_list_is_public(cidrs: &[String], allow_wildcards: bool) -> Result<bool, ConfigExtractError> {
    let (saw_wild, v4, v6) = parse_cidr_str_entries(cidrs, allow_wildcards)?;
    Ok(saw_wild || nets_cover_all(&v4, &v6))
}

pub fn cidr_list_is_broad_public(
    cidrs: &[String],
    allow_wildcards: bool,
) -> Result<bool, ConfigExtractError> {
    let (saw_wild, v4, v6) = parse_cidr_str_entries(cidrs, allow_wildcards)?;
    Ok(saw_wild || nets_are_broad_public(&v4, &v6))
}

pub fn cidr_list_is_external(
    cidrs: &[String],
    allow_wildcards: bool,
) -> Result<bool, ConfigExtractError> {
    let (saw_wild, v4, v6) = parse_cidr_str_entries(cidrs, allow_wildcards)?;
    Ok(saw_wild || nets_are_external(&v4, &v6))
}


// Ported from the deleted Python-internal `_cidr_list_is_*` / `_count_external_addresses` / `_parse_cidr`
// tests (tests/test_config_extract.py, TerraformExtractorTest, Issue #137 P2a). Python defaults:
// `_cidr_list_is_public(allow_wildcards=False)`, `_cidr_list_is_broad_public` / `_cidr_list_is_external`
// `(allow_wildcards=True)`.
#[cfg(test)]
mod tests {
    use super::*;

    fn strs(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| s.to_string()).collect()
    }

    fn public(items: &[&str]) -> bool {
        cidr_list_is_public(&strs(items), false).unwrap()
    }

    fn broad(items: &[&str]) -> bool {
        cidr_list_is_broad_public(&strs(items), true).unwrap()
    }

    fn external(items: &[&str]) -> bool {
        cidr_list_is_external(&strs(items), true).unwrap()
    }

    const PRIVATE_CIDRS: &[&str] = &[
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    ];

    #[test]
    fn internal_and_non_unicast_blocks_are_not_exposed() {
        for c in PRIVATE_CIDRS {
            assert!(!public(&[c]), "{c}");
            assert!(!broad(&[c]), "{c}");
            assert!(!external(&[c]), "{c}");
        }
        assert!(!broad(PRIVATE_CIDRS));
        assert!(!external(PRIVATE_CIDRS));
        assert!(!external(&["VirtualNetwork", "AzureLoadBalancer"]));
        assert!(!public(&["10.0.0.0/8"]));
    }

    #[test]
    fn narrow_external_cidrs_are_external_only() {
        let cases: &[&[&str]] = &[
            &["203.0.113.10/32"],
            &["203.0.113.0/24"],
            &["192.0.2.5/32"],
            &["198.51.100.42/32"],
            &["8.8.8.8/32"],
            &["1.0.0.0/9"],       // 2^23 external IPv4 < 2^24
            &["2001:db8::1/128"],
            &["2001:db8::/33"],   // 2^95 external IPv6 < 2^96
            &["10.0.0.0/8", "203.0.113.10/32"],
        ];
        for narrow in cases {
            assert!(!public(narrow), "{narrow:?}");
            assert!(!broad(narrow), "{narrow:?}");
            assert!(external(narrow), "{narrow:?}");
        }
        let IpNet::V4(net) = parse_cidr("203.0.113.10/32", "CIDR").unwrap() else {
            panic!("expected an IPv4 network");
        };
        assert_eq!(count_external_addresses(&[net], &[]), (1, 0));
    }

    #[test]
    fn broad_public_non_full_cidrs_and_unions() {
        let cases: &[&[&str]] = &[
            &["0.0.0.0/1"],
            &["128.0.0.0/1"],
            &["0.0.0.0/7"], // 0.0.0.0/8 excluded -> exactly 2^24 external IPv4 in 1.0.0.0/8
            &["1.0.0.0/8"],
            &["1.0.0.0/9", "1.128.0.0/9"],
            &["0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/2", "192.0.0.0/3", "224.0.0.0/4"],
            &["::/1"],
            &["2000::/3"],
            &["2001:db8::/32"],
        ];
        for b in cases {
            assert!(!public(b), "{b:?}");
            assert!(broad(b), "{b:?}");
            assert!(external(b), "{b:?}");
        }
    }

    #[test]
    fn wildcards_and_full_space_are_broad_and_external() {
        for full in [["*"], ["Internet"], ["Any"], ["0.0.0.0/0"], ["::/0"]] {
            assert!(broad(&full), "{full:?}");
            assert!(external(&full), "{full:?}");
        }
    }

    #[test]
    fn invalid_empty_or_non_string_entries_fail_closed() {
        assert!(cidr_list_is_public(&strs(&["not-a-cidr"]), false).is_err());
        assert!(cidr_list_is_broad_public(&strs(&["*"]), false).is_err());
        assert!(cidr_list_is_broad_public(&strs(&["Any", "not-a-cidr"]), true).is_err());
        assert!(cidr_list_is_external(&strs(&["Any", "not-a-cidr"]), true).is_err());
        for bad in [&[""][..], &["   "][..], &["10.0.0.0/8", ""][..]] {
            assert!(cidr_list_is_public(&strs(bad), false).is_err(), "{bad:?}");
        }
        // A non-string entry (Python `[123]`); a non-list value is rejected by the callers' list checks,
        // see `config_extract::tests::non_list_cidr_field_fails_closed`.
        assert!(parse_cidr_entries(Some(&[Val::Int(123)]), false).is_err());
    }
}

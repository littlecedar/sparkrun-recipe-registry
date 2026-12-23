// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

//! Trusted-proxy matching, client IP extraction, and forwarding-header
//! sanitization for the plain request log.

use std::fmt;
use std::net::IpAddr;
use std::str::FromStr;

use http::header::HeaderMap;

pub const MAX_TRUSTED_PROXIES: usize = 64;
pub const MAX_FORWARD_HEADER_BYTES: usize = 256;
pub const MAX_FORWARD_TOTAL_BYTES: usize = 512;

/// One CIDR range. IPv4-mapped IPv6 addresses are normalized to IPv4 when
/// parsed or matched so `::ffff:192.0.2.1` and `192.0.2.1` compare equal.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IpRange {
    addr: IpAddr,
    prefix: u8,
}

impl IpRange {
    pub fn parse(spec: &str) -> Result<Self, String> {
        let trimmed = spec.trim();
        if trimmed.is_empty() {
            return Err("empty trusted-proxy entry".into());
        }
        let (addr_part, prefix_part) = match trimmed.split_once('/') {
            Some((addr, prefix)) => {
                if prefix.contains('/') {
                    return Err(format!("invalid trusted-proxy CIDR {spec:?}"));
                }
                (addr, Some(prefix))
            }
            None => (trimmed, None),
        };
        let parsed: IpAddr = addr_part
            .parse()
            .map_err(|_| format!("invalid trusted-proxy address {spec:?}"))?;
        let mapped = match parsed {
            IpAddr::V6(v6) => v6.to_ipv4_mapped().map(IpAddr::V4),
            IpAddr::V4(_) => None,
        };
        let (addr, max_bits) = match mapped {
            Some(ip) => (ip, 32u8),
            None => {
                let bits = match parsed {
                    IpAddr::V4(_) => 32,
                    IpAddr::V6(_) => 128,
                };
                (parsed, bits)
            }
        };
        let prefix = match prefix_part {
            Some(raw) => {
                if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(format!("invalid trusted-proxy prefix in {spec:?}"));
                }
                let value: u16 = raw
                    .parse()
                    .map_err(|_| format!("invalid trusted-proxy prefix in {spec:?}"))?;
                if mapped.is_some() {
                    if !(96..=128).contains(&value) {
                        return Err(format!("invalid IPv4-mapped prefix in {spec:?}"));
                    }
                    u8::try_from(value - 96).map_err(|_| format!("invalid prefix in {spec:?}"))?
                } else if value <= u16::from(max_bits) {
                    u8::try_from(value).map_err(|_| format!("invalid prefix in {spec:?}"))?
                } else {
                    return Err(format!("prefix out of range in {spec:?}"));
                }
            }
            None => max_bits,
        };
        if prefix == 0 {
            return Err(format!("trusted-proxy range /0 is not allowed: {spec:?}"));
        }
        if prefix > max_bits {
            return Err(format!("prefix out of range in {spec:?}"));
        }
        Ok(Self { addr, prefix })
    }

    pub fn contains(&self, ip: IpAddr) -> bool {
        let candidate = normalize_ip(ip);
        match (self.addr, candidate) {
            (IpAddr::V4(net), IpAddr::V4(ip)) => {
                prefix_matches(&net.octets(), &ip.octets(), self.prefix)
            }
            (IpAddr::V6(net), IpAddr::V6(ip)) => {
                prefix_matches(&net.octets(), &ip.octets(), self.prefix)
            }
            _ => false,
        }
    }
}

impl fmt::Display for IpRange {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.addr {
            IpAddr::V4(_) if self.prefix == 32 => write!(f, "{}", self.addr),
            IpAddr::V6(_) if self.prefix == 128 => write!(f, "{}", self.addr),
            _ => write!(f, "{}/{}", self.addr, self.prefix),
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct TrustedProxies {
    ranges: Vec<IpRange>,
}

impl TrustedProxies {
    pub fn parse(spec: &str) -> Result<Self, String> {
        let trimmed = spec.trim();
        if trimmed.is_empty() {
            return Ok(Self::default());
        }
        let mut ranges = Vec::new();
        for part in trimmed.split(',') {
            if ranges.len() >= MAX_TRUSTED_PROXIES {
                return Err(format!(
                    "too many trusted-proxy entries (maximum {MAX_TRUSTED_PROXIES})"
                ));
            }
            ranges.push(IpRange::parse(part)?);
        }
        Ok(Self { ranges })
    }

    pub fn contains(&self, ip: IpAddr) -> bool {
        self.ranges.iter().any(|range| range.contains(ip))
    }

    pub fn is_empty(&self) -> bool {
        self.ranges.is_empty()
    }

    pub fn len(&self) -> usize {
        self.ranges.len()
    }

    pub fn ranges(&self) -> &[IpRange] {
        &self.ranges
    }
}

impl fmt::Display for TrustedProxies {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let mut first = true;
        for range in &self.ranges {
            if !first {
                f.write_str(",")?;
            }
            first = false;
            write!(f, "{range}")?;
        }
        Ok(())
    }
}

impl FromStr for TrustedProxies {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Self::parse(s)
    }
}

pub fn parse_trusted_proxies(spec: &str) -> Result<TrustedProxies, String> {
    TrustedProxies::parse(spec)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClientIpSource {
    Peer,
    Forwarded,
    XRealIp,
    XClientIp,
    XForwardedFor,
}

impl ClientIpSource {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Peer => "peer",
            Self::Forwarded => "forwarded",
            Self::XRealIp => "x-real-ip",
            Self::XClientIp => "x-client-ip",
            Self::XForwardedFor => "x-forwarded-for",
        }
    }
}

impl fmt::Display for ClientIpSource {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ResolvedClientIp {
    pub peer: IpAddr,
    pub client: IpAddr,
    pub source: ClientIpSource,
    pub trusted_peer: bool,
}

fn normalize_ip(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => match v6.to_ipv4_mapped() {
            Some(v4) => IpAddr::V4(v4),
            None => IpAddr::V6(v6),
        },
        other => other,
    }
}

fn prefix_matches(net: &[u8], ip: &[u8], prefix: u8) -> bool {
    let whole = usize::from(prefix / 8);
    let rem = prefix % 8;
    if whole > net.len() || whole > ip.len() {
        return false;
    }
    if net[..whole] != ip[..whole] {
        return false;
    }
    if rem == 0 {
        return true;
    }
    let mask = 0xffu8 << (8 - rem);
    (net[whole] & mask) == (ip[whole] & mask)
}

/// Resolves the client IP with literal header precedence:
/// `Forwarded` > `X-Real-IP` > `X-Client-IP` > `X-Forwarded-For`. Forwarding
/// headers are only trusted when the direct TCP peer is a configured trusted
/// proxy; otherwise the peer is the client.
pub fn resolve_client_ip(
    peer: IpAddr,
    headers: &HeaderMap,
    trusted: &TrustedProxies,
) -> ResolvedClientIp {
    let peer = normalize_ip(peer);
    let trusted_peer = trusted.contains(peer);
    if !trusted_peer {
        return ResolvedClientIp {
            peer,
            client: peer,
            source: ClientIpSource::Peer,
            trusted_peer: false,
        };
    }
    if let Some(client) = forwarded_client_ip(headers, trusted) {
        return ResolvedClientIp {
            peer,
            client,
            source: ClientIpSource::Forwarded,
            trusted_peer: true,
        };
    }
    if let Some(client) = single_header_client_ip(headers, "x-real-ip") {
        return ResolvedClientIp {
            peer,
            client,
            source: ClientIpSource::XRealIp,
            trusted_peer: true,
        };
    }
    if let Some(client) = single_header_client_ip(headers, "x-client-ip") {
        return ResolvedClientIp {
            peer,
            client,
            source: ClientIpSource::XClientIp,
            trusted_peer: true,
        };
    }
    if let Some(client) = forwarded_for_client_ip(headers, trusted) {
        return ResolvedClientIp {
            peer,
            client,
            source: ClientIpSource::XForwardedFor,
            trusted_peer: true,
        };
    }
    ResolvedClientIp {
        peer,
        client: peer,
        source: ClientIpSource::Peer,
        trusted_peer: true,
    }
}

fn parse_node_ip(raw: &str) -> Result<IpAddr, ()> {
    let value = raw.trim();
    if value.is_empty()
        || value.eq_ignore_ascii_case("unknown")
        || value.starts_with('_')
        || value.contains(char::is_whitespace)
    {
        return Err(());
    }
    if let Some(rest) = value.strip_prefix('[') {
        let Some((addr_part, tail)) = rest.split_once(']') else {
            return Err(());
        };
        let addr: IpAddr = addr_part.parse().map_err(|_| ())?;
        if !tail.is_empty() {
            let port = tail.strip_prefix(':').ok_or(())?;
            parse_port(port)?;
        }
        return Ok(normalize_ip(addr));
    }
    if let Ok(addr) = value.parse::<IpAddr>() {
        return Ok(normalize_ip(addr));
    }
    if value.matches(':').count() == 1 {
        let (host, port) = value.split_once(':').ok_or(())?;
        parse_port(port)?;
        let addr: IpAddr = host.parse().map_err(|_| ())?;
        if matches!(addr, IpAddr::V4(_)) {
            return Ok(addr);
        }
    }
    Err(())
}

fn parse_port(raw: &str) -> Result<(), ()> {
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return Err(());
    }
    raw.parse::<u16>().map(|_| ()).map_err(|_| ())
}

fn split_outside_quotes(input: &str, sep: char) -> Result<Vec<String>, ()> {
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut in_quotes = false;
    let mut escaped = false;
    for ch in input.chars() {
        if escaped {
            current.push(ch);
            escaped = false;
            continue;
        }
        if in_quotes {
            match ch {
                '\\' => {
                    current.push(ch);
                    escaped = true;
                }
                '"' => {
                    current.push(ch);
                    in_quotes = false;
                }
                _ => current.push(ch),
            }
            continue;
        }
        match ch {
            '"' => {
                in_quotes = true;
                current.push(ch);
            }
            c if c == sep => {
                parts.push(std::mem::take(&mut current));
            }
            _ => current.push(ch),
        }
    }
    if in_quotes || escaped {
        return Err(());
    }
    parts.push(current);
    Ok(parts)
}

fn parse_forwarded_value(raw: &str) -> Result<String, ()> {
    let trimmed = raw.trim();
    if !trimmed.starts_with('"') {
        if trimmed.contains('"') {
            return Err(());
        }
        return Ok(trimmed.to_owned());
    }
    if trimmed.len() < 2 || !trimmed.ends_with('"') {
        return Err(());
    }
    let inner = &trimmed[1..trimmed.len() - 1];
    let mut out = String::with_capacity(inner.len());
    let mut chars = inner.chars();
    while let Some(ch) = chars.next() {
        match ch {
            '\\' => out.push(chars.next().ok_or(())?),
            '"' => return Err(()),
            _ => out.push(ch),
        }
    }
    Ok(out)
}

fn parse_forwarded_element(element: &str) -> Result<IpAddr, ()> {
    let params = split_outside_quotes(element, ';')?;
    let mut found: Option<IpAddr> = None;
    for param in params {
        let trimmed = param.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Some((name, value)) = trimmed.split_once('=') else {
            return Err(());
        };
        if !name.trim().eq_ignore_ascii_case("for") {
            continue;
        }
        if found.is_some() {
            return Err(());
        }
        let decoded = parse_forwarded_value(value)?;
        found = Some(parse_node_ip(&decoded)?);
    }
    found.ok_or(())
}

fn forwarded_client_ip(headers: &HeaderMap, trusted: &TrustedProxies) -> Option<IpAddr> {
    let mut elements = Vec::new();
    let mut saw_header = false;
    for value in headers.get_all("forwarded") {
        saw_header = true;
        let text = value.to_str().ok()?;
        let split = split_outside_quotes(text, ',').ok()?;
        elements.extend(split);
    }
    if !saw_header || elements.is_empty() {
        return None;
    }
    for element in elements.iter().rev() {
        let ip = parse_forwarded_element(element).ok()?;
        if trusted.contains(ip) {
            continue;
        }
        return Some(ip);
    }
    None
}

fn single_header_client_ip(headers: &HeaderMap, name: &'static str) -> Option<IpAddr> {
    let mut tokens = Vec::new();
    for value in headers.get_all(name) {
        let text = value.to_str().ok()?;
        for part in text.split(',') {
            tokens.push(part.trim());
        }
    }
    if tokens.len() != 1 {
        return None;
    }
    parse_node_ip(tokens[0]).ok()
}

fn forwarded_for_client_ip(headers: &HeaderMap, trusted: &TrustedProxies) -> Option<IpAddr> {
    let mut tokens: Vec<&str> = Vec::new();
    let mut saw_header = false;
    for value in headers.get_all("x-forwarded-for") {
        saw_header = true;
        let text = value.to_str().ok()?;
        tokens.extend(text.split(',').map(str::trim));
    }
    if !saw_header || tokens.is_empty() {
        return None;
    }
    for token in tokens.iter().rev() {
        let ip = parse_node_ip(token).ok()?;
        if trusted.contains(ip) {
            continue;
        }
        return Some(ip);
    }
    None
}

/// Sanitizes the four forwarding headers for the log line: lowercase names in
/// precedence order, observed headers only, repeated values comma-joined,
/// printable ASCII with `"`/`\` escaped and other bytes replaced by `?`.
/// Caps are 256 bytes per header and 512 bytes total.
pub fn sanitize_forwarding_headers(headers: &HeaderMap) -> String {
    const NAMES: [(&str, &str); 4] = [
        ("forwarded", "forwarded"),
        ("x-real-ip", "x-real-ip"),
        ("x-client-ip", "x-client-ip"),
        ("x-forwarded-for", "x-forwarded-for"),
    ];
    let mut entries: Vec<String> = Vec::new();
    for (label, header) in NAMES {
        let mut values = Vec::new();
        for value in headers.get_all(header) {
            values.push(escape_printable(value.as_bytes()));
        }
        if values.is_empty() {
            continue;
        }
        let mut joined = values.join(",");
        truncate_ascii(&mut joined, MAX_FORWARD_HEADER_BYTES);
        entries.push(format!("{label}: {joined}"));
    }
    let mut summary = entries.join("; ");
    truncate_ascii(&mut summary, MAX_FORWARD_TOTAL_BYTES);
    summary
}

fn escape_printable(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len());
    for &b in bytes {
        match b {
            b'"' => out.push_str("\\\""),
            b'\\' => out.push_str("\\\\"),
            0x20..=0x7e => out.push(b as char),
            _ => out.push('?'),
        }
    }
    out
}

fn truncate_ascii(value: &mut String, max_bytes: usize) {
    if value.len() > max_bytes {
        let mut cut = max_bytes;
        while cut > 0 && !value.is_char_boundary(cut) {
            cut -= 1;
        }
        value.truncate(cut);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use http::HeaderValue;

    fn headers(pairs: &[(&str, &str)]) -> HeaderMap {
        let mut map = HeaderMap::new();
        for (name, value) in pairs {
            map.append(
                http::HeaderName::from_bytes(name.as_bytes()).unwrap(),
                HeaderValue::from_str(value).unwrap(),
            );
        }
        map
    }

    fn trusted(spec: &str) -> TrustedProxies {
        TrustedProxies::parse(spec).unwrap()
    }

    fn peer_ip(spec: &str) -> IpAddr {
        spec.parse().unwrap()
    }

    #[test]
    fn parses_bare_ips_cidrs_and_normalizes_mapped_addresses() {
        let proxies = trusted("192.0.2.10, 198.51.100.0/24, 2001:db8::/32, ::ffff:203.0.113.0/120");
        assert_eq!(proxies.len(), 4);
        assert!(proxies.contains(peer_ip("192.0.2.10")));
        assert!(!proxies.contains(peer_ip("192.0.2.11")));
        assert!(proxies.contains(peer_ip("198.51.100.77")));
        assert!(proxies.contains(peer_ip("2001:db8::5")));
        assert!(proxies.contains(peer_ip("::ffff:192.0.2.10")));
        assert!(proxies.contains(peer_ip("203.0.113.5")));
        assert!(!proxies.contains(peer_ip("203.0.114.5")));
        assert_eq!(
            proxies.to_string(),
            "192.0.2.10,198.51.100.0/24,2001:db8::/32,203.0.113.0/24"
        );
        assert_eq!(
            TrustedProxies::parse(&trusted("192.0.2.10/32").ranges()[0].to_string()).unwrap(),
            trusted("192.0.2.10")
        );
    }

    #[test]
    fn rejects_invalid_trusted_proxy_specs() {
        assert_eq!(
            TrustedProxies::parse("").unwrap(),
            TrustedProxies::default()
        );
        assert!(TrustedProxies::parse("  ").unwrap().is_empty());
        for bad in [
            "nope",
            "192.0.2.1/33",
            "192.0.2.1/-1",
            "192.0.2.1/",
            "192.0.2.0/0",
            "2001:db8::/0",
            "2001:db8::/129",
            "192.0.2.1/24/1",
            "::ffff:192.0.2.0/95",
            "192.0.2.1,",
        ] {
            assert!(TrustedProxies::parse(bad).is_err(), "accepted {bad:?}");
        }
        let too_many = (0..65)
            .map(|i| format!("192.0.2.{}", i + 1))
            .collect::<Vec<_>>()
            .join(",");
        assert!(
            TrustedProxies::parse(&too_many)
                .unwrap_err()
                .contains("too many")
        );
    }

    #[test]
    fn untrusted_peer_ignores_forwarding_headers() {
        let headers = headers(&[
            ("Forwarded", "for=203.0.113.9"),
            ("X-Real-IP", "203.0.113.10"),
            ("X-Client-IP", "203.0.113.11"),
            ("X-Forwarded-For", "203.0.113.12"),
        ]);
        let resolved = resolve_client_ip(peer_ip("192.0.2.20"), &headers, &trusted("192.0.2.10"));
        assert_eq!(resolved.peer, peer_ip("192.0.2.20"));
        assert_eq!(resolved.client, peer_ip("192.0.2.20"));
        assert_eq!(resolved.source, ClientIpSource::Peer);
        assert!(!resolved.trusted_peer);
        let summary = sanitize_forwarding_headers(&headers);
        assert_eq!(
            summary,
            "forwarded: for=203.0.113.9; x-real-ip: 203.0.113.10; x-client-ip: 203.0.113.11; x-forwarded-for: 203.0.113.12"
        );
    }

    #[test]
    fn trusted_peer_literal_precedence() {
        let trusted = trusted("192.0.2.10");
        let peer = peer_ip("192.0.2.10");
        let resolved = resolve_client_ip(
            peer,
            &headers(&[
                ("Forwarded", "for=203.0.113.9"),
                ("X-Real-IP", "203.0.113.10"),
                ("X-Client-IP", "203.0.113.11"),
                ("X-Forwarded-For", "203.0.113.12"),
            ]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.9"));
        assert_eq!(resolved.source, ClientIpSource::Forwarded);
        assert!(resolved.trusted_peer);

        let resolved = resolve_client_ip(
            peer,
            &headers(&[
                ("X-Real-IP", "203.0.113.10"),
                ("X-Client-IP", "203.0.113.11"),
                ("X-Forwarded-For", "203.0.113.12"),
            ]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.10"));
        assert_eq!(resolved.source, ClientIpSource::XRealIp);

        let resolved = resolve_client_ip(
            peer,
            &headers(&[
                ("X-Client-IP", "203.0.113.11"),
                ("X-Forwarded-For", "203.0.113.12"),
            ]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.11"));
        assert_eq!(resolved.source, ClientIpSource::XClientIp);

        let resolved = resolve_client_ip(
            peer,
            &headers(&[("X-Forwarded-For", "203.0.113.12")]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.12"));
        assert_eq!(resolved.source, ClientIpSource::XForwardedFor);

        let resolved = resolve_client_ip(peer, &headers(&[]), &trusted);
        assert_eq!(resolved.client, peer);
        assert_eq!(resolved.source, ClientIpSource::Peer);
        assert!(resolved.trusted_peer);
    }

    #[test]
    fn forwarded_right_to_left_skips_trusted_and_rejects_bad_values() {
        let trusted = trusted("192.0.2.10, 198.51.100.0/24");
        let peer = peer_ip("192.0.2.10");
        let resolved = resolve_client_ip(
            peer,
            &headers(&[(
                "Forwarded",
                "for=203.0.113.5;proto=https, for=198.51.100.9, for=192.0.2.10:443",
            )]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.5"));
        assert_eq!(resolved.source, ClientIpSource::Forwarded);

        // All hops trusted, malformed before untrusted, unknown/obfuscated.
        for bad in [
            "for=192.0.2.10, for=198.51.100.4",
            "for=203.0.113.5, for=not-an-ip",
            "for=unknown",
            "for=_obfuscated",
            "for=maybe",
            "proto=https",
            "for=203.0.113.5, for=unknown",
        ] {
            let resolved = resolve_client_ip(peer, &headers(&[("Forwarded", bad)]), &trusted);
            assert_eq!(resolved.client, peer, "bad Forwarded accepted: {bad}");
            assert_eq!(resolved.source, ClientIpSource::Peer, "bad {bad}");
        }
        // Malformed left of an untrusted rightmost entry is not scanned.
        let resolved = resolve_client_ip(
            peer,
            &headers(&[("Forwarded", "for=garbage, for=203.0.113.5")]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.5"));
    }

    #[test]
    fn forwarded_parses_quotes_brackets_and_ipv6() {
        let trusted = trusted("192.0.2.10");
        let peer = peer_ip("192.0.2.10");
        for (value, expected) in [
            ("for=\"[2001:db8::1]:443\";proto=https", "2001:db8::1"),
            ("for=192.0.2.55:8080", "192.0.2.55"),
            ("for=\"[192.0.2.56]\"", "192.0.2.56"),
            ("for=2001:db8::2", "2001:db8::2"),
            ("for=\"::ffff:203.0.113.8\"", "203.0.113.8"),
            ("FOR=\"203.0.113.9\"", "203.0.113.9"),
        ] {
            let resolved = resolve_client_ip(peer, &headers(&[("Forwarded", value)]), &trusted);
            assert_eq!(resolved.client, peer_ip(expected), "value {value}");
            assert_eq!(resolved.source, ClientIpSource::Forwarded);
        }
        for bad in [
            "for=\"203.0.113.9",
            "for=\"[2001:db8::1\"",
            "for=\"[2001:db8::1]:bad\"",
            "for=203.0.113.9:99999",
            "for=203.0.113.9 extra",
        ] {
            let resolved = resolve_client_ip(peer, &headers(&[("Forwarded", bad)]), &trusted);
            assert_eq!(resolved.source, ClientIpSource::Peer, "bad {bad}");
        }
    }

    #[test]
    fn real_ip_and_client_ip_require_exactly_one_valid_value() {
        let trusted = trusted("192.0.2.10");
        let peer = peer_ip("192.0.2.10");
        for header in ["X-Real-IP", "X-Client-IP"] {
            let resolved =
                resolve_client_ip(peer, &headers(&[(header, "203.0.113.10:8443")]), &trusted);
            assert_eq!(resolved.client, peer_ip("203.0.113.10"), "header {header}");
            assert_eq!(resolved.source.as_str(), header.to_ascii_lowercase());
            for bad in [
                "203.0.113.10, 203.0.113.11",
                "unknown",
                "203.0.113.10:bad",
                "",
            ] {
                let resolved = resolve_client_ip(peer, &headers(&[(header, bad)]), &trusted);
                assert_eq!(resolved.client, peer, "{header}={bad:?}");
                assert_eq!(resolved.source, ClientIpSource::Peer);
            }
            // Repeated header values count as multiple.
            let resolved = resolve_client_ip(
                peer,
                &headers(&[(header, "203.0.113.10"), (header, "203.0.113.11")]),
                &trusted,
            );
            assert_eq!(resolved.source, ClientIpSource::Peer, "repeated {header}");
        }
        // A malformed higher-precedence header falls through to the next.
        let resolved = resolve_client_ip(
            peer,
            &headers(&[("X-Real-IP", "bad"), ("X-Client-IP", "203.0.113.11")]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.11"));
        assert_eq!(resolved.source, ClientIpSource::XClientIp);
    }

    #[test]
    fn forwarded_for_walks_right_to_left_without_scanning_left_attackers() {
        let trusted = trusted("192.0.2.10, 198.51.100.0/24");
        let peer = peer_ip("192.0.2.10");
        let resolved = resolve_client_ip(
            peer,
            &headers(&[("X-Forwarded-For", "203.0.113.5, 198.51.100.8, 192.0.2.10")]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.5"));
        assert_eq!(resolved.source, ClientIpSource::XForwardedFor);

        // Repeated header values combine in order.
        let resolved = resolve_client_ip(
            peer,
            &headers(&[
                ("X-Forwarded-For", "203.0.113.20"),
                ("X-Forwarded-For", "198.51.100.8"),
            ]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.20"));

        // Malformed left entries are not scanned once an untrusted right hop wins.
        let resolved = resolve_client_ip(
            peer,
            &headers(&[("X-Forwarded-For", "garbage, 203.0.113.7, 192.0.2.10")]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("203.0.113.7"));

        // Malformed rightmost or all-trusted chains are unusable.
        for bad in [
            "203.0.113.7, garbage",
            "192.0.2.10, 198.51.100.8",
            "203.0.113.7, unknown",
            "",
            "203.0.113.7,",
        ] {
            let resolved = resolve_client_ip(peer, &headers(&[("X-Forwarded-For", bad)]), &trusted);
            assert_eq!(resolved.client, peer, "bad XFF {bad:?}");
            assert_eq!(resolved.source, ClientIpSource::Peer);
        }
        // Bracketed IPv6 with port.
        let resolved = resolve_client_ip(
            peer,
            &headers(&[("X-Forwarded-For", "\"[2001:db8::7]:443\"")]),
            &trusted,
        );
        // Quotes are not part of the XFF grammar; the valid IPv6 entry works bare.
        assert_eq!(resolved.source, ClientIpSource::Peer);
        let resolved = resolve_client_ip(
            peer,
            &headers(&[("X-Forwarded-For", "[2001:db8::7]:443")]),
            &trusted,
        );
        assert_eq!(resolved.client, peer_ip("2001:db8::7"));
    }

    #[test]
    fn sanitizes_forwarding_headers_with_escaping_and_caps() {
        let request_headers = headers(&[
            ("Forwarded", "for=203.0.113.1;note=\"a\\b\"\t"),
            ("X-Real-IP", "203.0.113.2"),
            ("X-Real-IP", "203.0.113.3"),
            ("X-Forwarded-For", "203.0.113.4"),
            ("Authorization", "Bearer secret"),
            ("Cookie", "session=secret"),
        ]);
        let summary = sanitize_forwarding_headers(&request_headers);
        assert_eq!(
            summary,
            "forwarded: for=203.0.113.1;note=\\\"a\\\\b\\\"?; x-real-ip: 203.0.113.2,203.0.113.3; x-forwarded-for: 203.0.113.4"
        );
        assert!(!summary.contains("secret"));
        assert!(!summary.contains("authorization"));
        assert!(!summary.contains("cookie"));

        let long_value = "a".repeat(400);
        let bounded = sanitize_forwarding_headers(&headers(&[
            ("Forwarded", &long_value),
            ("X-Real-IP", &long_value),
            ("X-Client-IP", &long_value),
            ("X-Forwarded-For", &long_value),
        ]));
        assert!(bounded.len() <= MAX_FORWARD_TOTAL_BYTES);
        assert!(bounded.contains("forwarded: "));
        assert_eq!(sanitize_forwarding_headers(&HeaderMap::new()), "");
    }
}

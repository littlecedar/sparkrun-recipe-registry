// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

#![forbid(unsafe_code)]

pub mod client_ip;
pub mod json_rewrite;
pub mod proxy;
pub mod request_log;
pub mod ws;

pub use client_ip::{TrustedProxies, parse_trusted_proxies};
pub use proxy::{Config, Proxy, ProxyBody, ProxyError, parse_duration};
pub use request_log::{LogBuffer, RequestLogger};

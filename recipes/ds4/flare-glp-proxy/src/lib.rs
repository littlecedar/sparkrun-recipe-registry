// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

#![forbid(unsafe_code)]

pub mod json_rewrite;
pub mod proxy;
pub mod ws;

pub use proxy::{Config, Proxy, ProxyBody, ProxyError, parse_duration};

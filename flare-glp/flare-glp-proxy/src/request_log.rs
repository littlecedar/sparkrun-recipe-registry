// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

//! Plain single-line stderr request logging for the GLP proxy.
//!
//! Two lines are emitted per request: a landing line with request metadata and
//! body size, and a completion line when the response body ends, errors, or is
//! dropped. No bodies, query strings, or sensitive headers are ever logged.

use std::fmt;
use std::io::Write;
use std::net::IpAddr;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use bytes::Bytes;
use http::header::CONTENT_TYPE;
use http::{HeaderMap, Request, Version};
use http_body::{Body, Frame};
use http_body_util::BodyExt;
use http_body_util::combinators::BoxBody;

use crate::client_ip::{
    ClientIpSource, TrustedProxies, resolve_client_ip, sanitize_forwarding_headers,
};
use crate::json_rewrite::RequestMeta;

const LOG_PREFIX: &str = "flare-glp-proxy:";
const MAX_PATH_BYTES: usize = 256;
const MAX_MODEL_BYTES: usize = 256;
const MAX_RID_BYTES: usize = 128;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RidSource {
    Client,
    Generated,
}

impl RidSource {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Client => "client",
            Self::Generated => "generated",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Outcome {
    Completed,
    Streamed,
    ClientDisconnected,
    UpstreamError,
}

impl Outcome {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Completed => "completed",
            Self::Streamed => "streamed",
            Self::ClientDisconnected => "client_disconnected",
            Self::UpstreamError => "upstream_error",
        }
    }
}

/// Closed set of proxy failure codes; dynamic error text is never logged.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorCode {
    InvalidUri,
    InvalidContentEncoding,
    BodyTooLarge,
    DecodedBodyTooLarge,
    InvalidCompressedBody,
    DecompressionInterrupted,
    InvalidRequestBody,
    UpstreamUnavailable,
    UpstreamBodyTooLarge,
    UpstreamBodyReadFailed,
    UpstreamResponseBuildFailed,
    SseLineTooLarge,
    WsMissingKey,
    WsUpstreamUnavailable,
    WsUpstreamRejected,
    WsHandshakeFailed,
    WsUpgradeFailed,
    InternalError,
}

impl ErrorCode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::InvalidUri => "invalid_uri",
            Self::InvalidContentEncoding => "invalid_content_encoding",
            Self::BodyTooLarge => "body_too_large",
            Self::DecodedBodyTooLarge => "decoded_body_too_large",
            Self::InvalidCompressedBody => "invalid_compressed_body",
            Self::DecompressionInterrupted => "decompression_interrupted",
            Self::InvalidRequestBody => "invalid_request_body",
            Self::UpstreamUnavailable => "upstream_unavailable",
            Self::UpstreamBodyTooLarge => "upstream_body_too_large",
            Self::UpstreamBodyReadFailed => "upstream_body_read_failed",
            Self::UpstreamResponseBuildFailed => "upstream_response_build_failed",
            Self::SseLineTooLarge => "sse_line_too_large",
            Self::WsMissingKey => "ws_missing_key",
            Self::WsUpstreamUnavailable => "ws_upstream_unavailable",
            Self::WsUpstreamRejected => "ws_upstream_rejected",
            Self::WsHandshakeFailed => "ws_handshake_failed",
            Self::WsUpgradeFailed => "ws_upgrade_failed",
            Self::InternalError => "internal_error",
        }
    }
}

impl fmt::Display for ErrorCode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Clone)]
pub struct RequestLogger {
    enabled: bool,
    sink: Arc<dyn Fn(&str) + Send + Sync>,
}

impl fmt::Debug for RequestLogger {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RequestLogger")
            .field("enabled", &self.enabled)
            .finish()
    }
}

#[derive(Clone, Default)]
pub struct LogBuffer {
    lines: Arc<Mutex<Vec<String>>>,
}

impl fmt::Debug for LogBuffer {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LogBuffer").finish()
    }
}

impl LogBuffer {
    pub fn lines(&self) -> Vec<String> {
        self.lines.lock().expect("log buffer poisoned").clone()
    }

    pub fn clear(&self) {
        self.lines.lock().expect("log buffer poisoned").clear();
    }
}

impl RequestLogger {
    pub fn stderr() -> Self {
        Self {
            enabled: true,
            sink: Arc::new(|line| {
                let mut stderr = std::io::stderr().lock();
                let _ = writeln!(stderr, "{line}");
            }),
        }
    }

    pub fn disabled() -> Self {
        Self {
            enabled: false,
            sink: Arc::new(|_| {}),
        }
    }

    pub fn to_buffer() -> (Self, LogBuffer) {
        let buffer = LogBuffer::default();
        let sink_buffer = buffer.clone();
        let logger = Self {
            enabled: true,
            sink: Arc::new(move |line| {
                sink_buffer
                    .lines
                    .lock()
                    .expect("log buffer poisoned")
                    .push(line.to_owned());
            }),
        };
        (logger, buffer)
    }

    pub fn enabled(&self) -> bool {
        self.enabled
    }

    pub fn log(&self, line: &str) {
        if self.enabled {
            (self.sink)(line);
        }
    }
}

static NEXT_RID_COUNTER: AtomicU64 = AtomicU64::new(1);

fn is_valid_rid(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= MAX_RID_BYTES
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'-'))
}

/// Accepts a single incoming `X-Request-Id` matching the safe token grammar;
/// otherwise generates a log-only `fgp-<pid>-<counter>` ID.
pub fn resolve_request_id(headers: &HeaderMap) -> (String, RidSource) {
    let mut values = headers.get_all("x-request-id").iter();
    if let Some(first) = values.next()
        && values.next().is_none()
        && let Ok(text) = first.to_str()
        && is_valid_rid(text)
    {
        return (text.to_owned(), RidSource::Client);
    }
    let counter = NEXT_RID_COUNTER.fetch_add(1, Ordering::Relaxed);
    (
        format!("fgp-{}-{counter}", std::process::id()),
        RidSource::Generated,
    )
}

/// Escapes quotes/backslashes, replaces control/non-printable characters with
/// `?`, and caps the sanitized value at `max_bytes` UTF-8 bytes.
pub fn sanitize_quoted(input: &str, max_bytes: usize) -> String {
    let mut out = String::with_capacity(input.len().min(max_bytes));
    for ch in input.chars() {
        let piece: &str = match ch {
            '"' => "\\\"",
            '\\' => "\\\\",
            '\u{20}'..='\u{7e}' => {
                if out.len() + 1 > max_bytes {
                    break;
                }
                out.push(ch);
                continue;
            }
            _ => "?",
        };
        if out.len() + piece.len() > max_bytes {
            break;
        }
        out.push_str(piece);
    }
    out
}

/// Formats a UTC timestamp as `YYYY-MM-DDTHH:MM:SS.mmmZ`.
pub fn format_timestamp(time: SystemTime) -> String {
    let duration = time.duration_since(UNIX_EPOCH).unwrap_or(Duration::ZERO);
    let total_ms = u64::try_from(duration.as_millis()).unwrap_or(u64::MAX);
    let millis = total_ms % 1000;
    let total_seconds = total_ms / 1000;
    let days = (total_seconds / 86_400) as i64;
    let seconds_of_day = total_seconds % 86_400;
    let hour = seconds_of_day / 3600;
    let minute = (seconds_of_day % 3600) / 60;
    let second = seconds_of_day % 60;
    let (year, month, day) = civil_from_days(days);
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{millis:03}Z")
}

/// Howard Hinnant's civil-from-days algorithm for days since 1970-01-01.
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    if month <= 2 {
        year += 1;
    }
    (year, month as u32, day as u32)
}

#[derive(Debug, Clone)]
struct ContextMeta {
    model: String,
    steered: bool,
    steering_scale: String,
    request_bytes: Option<usize>,
    error: Option<ErrorCode>,
}

impl Default for ContextMeta {
    fn default() -> Self {
        Self {
            model: "-".into(),
            steered: false,
            steering_scale: "-".into(),
            request_bytes: None,
            error: None,
        }
    }
}

pub struct RequestLogContext {
    logger: RequestLogger,
    start: Instant,
    rid: String,
    rid_source: RidSource,
    peer: IpAddr,
    client: IpAddr,
    client_source: ClientIpSource,
    trusted_peer: bool,
    forwarded_headers: String,
    request_line: String,
    turn: Option<u64>,
    meta: Mutex<ContextMeta>,
    landing_emitted: AtomicBool,
    completion_emitted: AtomicBool,
}

impl fmt::Debug for RequestLogContext {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RequestLogContext")
            .field("rid", &self.rid)
            .field("rid_source", &self.rid_source)
            .field("turn", &self.turn)
            .finish()
    }
}

impl RequestLogContext {
    pub fn from_request<B>(
        logger: &RequestLogger,
        req: &Request<B>,
        peer: std::net::SocketAddr,
        trusted: &TrustedProxies,
    ) -> Self {
        Self::from_request_parts(
            logger,
            req.method().as_str(),
            req.uri().path(),
            req.version(),
            req.headers(),
            peer,
            trusted,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn from_request_parts(
        logger: &RequestLogger,
        method: &str,
        path: &str,
        version: Version,
        headers: &HeaderMap,
        peer: std::net::SocketAddr,
        trusted: &TrustedProxies,
    ) -> Self {
        let resolved = resolve_client_ip(peer.ip(), headers, trusted);
        let (rid, rid_source) = resolve_request_id(headers);
        let forwarded_headers = sanitize_forwarding_headers(headers);
        let path = sanitize_quoted(path, MAX_PATH_BYTES);
        let version = match version {
            Version::HTTP_10 => "HTTP/1.0",
            Version::HTTP_2 => "HTTP/2",
            Version::HTTP_3 => "HTTP/3",
            _ => "HTTP/1.1",
        };
        let request_line = format!("{method} {path} {version}");
        Self {
            logger: logger.clone(),
            start: Instant::now(),
            rid,
            rid_source,
            peer: resolved.peer,
            client: resolved.client,
            client_source: resolved.source,
            trusted_peer: resolved.trusted_peer,
            forwarded_headers,
            request_line,
            turn: None,
            meta: Mutex::new(ContextMeta::default()),
            landing_emitted: AtomicBool::new(false),
            completion_emitted: AtomicBool::new(false),
        }
    }

    pub fn disabled() -> Self {
        Self {
            logger: RequestLogger::disabled(),
            start: Instant::now(),
            rid: String::new(),
            rid_source: RidSource::Generated,
            peer: IpAddr::from([0, 0, 0, 0]),
            client: IpAddr::from([0, 0, 0, 0]),
            client_source: ClientIpSource::Peer,
            trusted_peer: false,
            forwarded_headers: String::new(),
            request_line: String::new(),
            turn: None,
            meta: Mutex::new(ContextMeta::default()),
            landing_emitted: AtomicBool::new(false),
            completion_emitted: AtomicBool::new(false),
        }
    }

    pub fn logger(&self) -> &RequestLogger {
        &self.logger
    }

    pub fn enabled(&self) -> bool {
        self.logger.enabled()
    }

    pub fn rid(&self) -> &str {
        &self.rid
    }

    pub fn rid_source(&self) -> RidSource {
        self.rid_source
    }

    pub fn clone_for_turn(&self, turn: u64, start: Instant) -> Self {
        Self {
            logger: self.logger.clone(),
            start,
            rid: self.rid.clone(),
            rid_source: self.rid_source,
            peer: self.peer,
            client: self.client,
            client_source: self.client_source,
            trusted_peer: self.trusted_peer,
            forwarded_headers: self.forwarded_headers.clone(),
            request_line: self.request_line.clone(),
            turn: Some(turn),
            meta: Mutex::new(ContextMeta::default()),
            landing_emitted: AtomicBool::new(false),
            completion_emitted: AtomicBool::new(false),
        }
    }

    pub fn set_meta(&self, meta: &RequestMeta, steered: bool) {
        if !self.enabled() {
            return;
        }
        let mut guard = self.meta.lock().expect("log context poisoned");
        guard.model = sanitize_quoted(
            meta.requested_model.as_deref().unwrap_or("-"),
            MAX_MODEL_BYTES,
        );
        guard.steered = steered;
        guard.steering_scale = meta.steering.scale_string().unwrap_or_else(|| "-".into());
    }

    pub fn set_request_bytes(&self, bytes: Option<usize>) {
        if !self.enabled() {
            return;
        }
        self.meta
            .lock()
            .expect("log context poisoned")
            .request_bytes = bytes;
    }

    pub fn set_error(&self, code: ErrorCode) {
        if !self.enabled() {
            return;
        }
        let mut guard = self.meta.lock().expect("log context poisoned");
        if guard.error.is_none() {
            guard.error = Some(code);
        }
    }

    pub fn error_code(&self) -> Option<ErrorCode> {
        if !self.enabled() {
            return None;
        }
        self.meta.lock().expect("log context poisoned").error
    }

    pub fn is_completed(&self) -> bool {
        self.completion_emitted.load(Ordering::Acquire)
    }

    pub fn emit_landing(&self) {
        if !self.enabled() {
            return;
        }
        if self
            .landing_emitted
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
        {
            return;
        }
        let meta = self.meta.lock().expect("log context poisoned").clone();
        let line = format_landing_line(
            &format_timestamp(SystemTime::now()),
            &self.rid,
            self.rid_source,
            self.turn,
            self.peer,
            self.client,
            self.client_source,
            self.trusted_peer,
            &self.forwarded_headers,
            &self.request_line,
            &meta.model,
            meta.steered,
            &meta.steering_scale,
            meta.request_bytes,
        );
        self.logger.log(&line);
    }

    pub fn complete(
        &self,
        status: u16,
        outcome: Outcome,
        streaming: bool,
        reply_bytes: u64,
        explicit_error: Option<ErrorCode>,
    ) {
        if !self.enabled() {
            return;
        }
        if self
            .completion_emitted
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
        {
            return;
        }
        let error =
            explicit_error.or_else(|| self.meta.lock().expect("log context poisoned").error);
        let duration_ms = u64::try_from(self.start.elapsed().as_millis()).unwrap_or(u64::MAX);
        let line = format_response_line(
            &format_timestamp(SystemTime::now()),
            &self.rid,
            self.rid_source,
            self.turn,
            status,
            outcome,
            streaming,
            reply_bytes,
            duration_ms,
            error,
        );
        self.logger.log(&line);
    }
}

#[allow(clippy::too_many_arguments)]
fn format_landing_line(
    timestamp: &str,
    rid: &str,
    rid_source: RidSource,
    turn: Option<u64>,
    peer: IpAddr,
    client: IpAddr,
    client_source: ClientIpSource,
    trusted_peer: bool,
    forwarded_headers: &str,
    request_line: &str,
    model: &str,
    steered: bool,
    steering_scale: &str,
    request_bytes: Option<usize>,
) -> String {
    let mut line = format!(
        "{timestamp} {LOG_PREFIX} request rid={rid} rid_source={}",
        rid_source.as_str()
    );
    if let Some(turn) = turn {
        line.push_str(&format!(" turn={turn}"));
    }
    let forwarded = if forwarded_headers.is_empty() {
        "-"
    } else {
        forwarded_headers
    };
    let request_bytes = match request_bytes {
        Some(bytes) => bytes.to_string(),
        None => "-".into(),
    };
    line.push_str(&format!(
        " peer={peer} client={client} client_source={} trusted_peer={trusted_peer} forwarded_headers=\"{forwarded}\" \"{request_line}\" model=\"{model}\" steered={steered} steering_scale={steering_scale} request_bytes={request_bytes}",
        client_source.as_str()
    ));
    line
}

#[allow(clippy::too_many_arguments)]
fn format_response_line(
    timestamp: &str,
    rid: &str,
    rid_source: RidSource,
    turn: Option<u64>,
    status: u16,
    outcome: Outcome,
    streaming: bool,
    reply_bytes: u64,
    duration_ms: u64,
    error: Option<ErrorCode>,
) -> String {
    let mut line = format!(
        "{timestamp} {LOG_PREFIX} response rid={rid} rid_source={}",
        rid_source.as_str()
    );
    if let Some(turn) = turn {
        line.push_str(&format!(" turn={turn}"));
    }
    line.push_str(&format!(
        " status={status} outcome={} streaming={streaming} reply_bytes={reply_bytes} duration_ms={duration_ms}",
        outcome.as_str()
    ));
    if let Some(code) = error {
        line.push_str(&format!(" error={}", code.as_str()));
    }
    line
}

/// Wraps a response body to count yielded data bytes and emit exactly one
/// completion line on end, error frame, or drop.
pub struct LoggedBody {
    inner: BoxBody<Bytes, std::io::Error>,
    ctx: Arc<RequestLogContext>,
    status: u16,
    streaming: bool,
    expected_len: Option<u64>,
    reply_bytes: u64,
    finished: bool,
}

impl LoggedBody {
    pub fn new(
        inner: BoxBody<Bytes, std::io::Error>,
        ctx: Arc<RequestLogContext>,
        status: u16,
        streaming: bool,
        expected_len: Option<u64>,
    ) -> Self {
        Self {
            inner,
            ctx,
            status,
            streaming,
            expected_len,
            reply_bytes: 0,
            finished: false,
        }
    }

    fn complete_outcome(&self) -> Outcome {
        if self.streaming {
            Outcome::Streamed
        } else {
            Outcome::Completed
        }
    }

    fn finish(&mut self, outcome: Outcome, error: Option<ErrorCode>) {
        if self.finished {
            return;
        }
        self.finished = true;
        self.ctx.emit_landing();
        self.ctx.complete(
            self.status,
            outcome,
            self.streaming,
            self.reply_bytes,
            error,
        );
    }
}

impl Body for LoggedBody {
    type Data = Bytes;
    type Error = std::io::Error;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Self::Data>, Self::Error>>> {
        match Pin::new(&mut self.inner).poll_frame(cx) {
            Poll::Pending => Poll::Pending,
            Poll::Ready(None) => {
                let outcome = if self.streaming {
                    Outcome::Streamed
                } else {
                    Outcome::Completed
                };
                self.finish(outcome, None);
                Poll::Ready(None)
            }
            Poll::Ready(Some(Ok(frame))) => {
                if let Some(data) = frame.data_ref() {
                    self.reply_bytes = self.reply_bytes.saturating_add(data.len() as u64);
                    if self.expected_len == Some(self.reply_bytes) {
                        let outcome = self.complete_outcome();
                        self.finish(outcome, None);
                    }
                }
                Poll::Ready(Some(Ok(frame)))
            }
            Poll::Ready(Some(Err(err))) => {
                let code = self
                    .ctx
                    .error_code()
                    .unwrap_or(ErrorCode::UpstreamBodyReadFailed);
                self.finish(Outcome::UpstreamError, Some(code));
                Poll::Ready(Some(Err(err)))
            }
        }
    }
}

impl Drop for LoggedBody {
    fn drop(&mut self) {
        if self.finished {
            return;
        }
        // Hyper's HTTP/1 server stops polling a body once Content-Length bytes
        // were written and drops it without awaiting the final `None`.
        if self.expected_len == Some(self.reply_bytes) {
            let outcome = self.complete_outcome();
            self.finish(outcome, None);
        } else {
            self.finish(Outcome::ClientDisconnected, None);
        }
    }
}

/// Wraps a response in `LoggedBody`, deriving `streaming` from an SSE
/// content type. Responses whose context has already completed (WebSocket
/// upgrade handshakes) pass through unchanged.
pub fn wrap_logged_response(
    ctx: Arc<RequestLogContext>,
    resp: http::Response<BoxBody<Bytes, std::io::Error>>,
) -> http::Response<BoxBody<Bytes, std::io::Error>> {
    if !ctx.enabled() || ctx.is_completed() {
        return resp;
    }
    let status = resp.status().as_u16();
    let streaming = resp
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .map(|ct| {
            ct.trim_start()
                .to_ascii_lowercase()
                .starts_with("text/event-stream")
        })
        .unwrap_or(false);
    let expected_len = resp
        .headers()
        .get(http::header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.trim().parse::<u64>().ok());
    let (parts, body) = resp.into_parts();
    let logged = LoggedBody::new(body, ctx, status, streaming, expected_len).boxed();
    http::Response::from_parts(parts, logged)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn ts(ms: u64) -> String {
        format_timestamp(UNIX_EPOCH + Duration::from_millis(ms))
    }

    #[test]
    fn formats_utc_timestamps_with_milliseconds() {
        assert_eq!(ts(0), "1970-01-01T00:00:00.000Z");
        assert_eq!(ts(1_700_000_000_123), "2023-11-14T22:13:20.123Z");
        // 2026-12-22T12:34:56.789Z
        assert_eq!(ts(1_797_942_896_789), "2026-12-22T12:34:56.789Z");
        assert_eq!(
            format_timestamp(UNIX_EPOCH + Duration::from_millis(951_782_400_000)),
            "2000-02-29T00:00:00.000Z"
        );
    }

    #[test]
    fn formats_exact_landing_and_completion_lines() {
        let landing = format_landing_line(
            "2026-12-22T12:34:56.789Z",
            "fgp-4242-7",
            RidSource::Generated,
            Some(2),
            "192.0.2.20".parse().unwrap(),
            "203.0.113.12".parse().unwrap(),
            ClientIpSource::XRealIp,
            true,
            "forwarded: for=203.0.113.12; x-real-ip: 203.0.113.12",
            "POST /v1/chat/completions HTTP/1.1",
            "deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless",
            true,
            "1.0",
            Some(12345),
        );
        assert_eq!(
            landing,
            "2026-12-22T12:34:56.789Z flare-glp-proxy: request rid=fgp-4242-7 rid_source=generated turn=2 peer=192.0.2.20 client=203.0.113.12 client_source=x-real-ip trusted_peer=true forwarded_headers=\"forwarded: for=203.0.113.12; x-real-ip: 203.0.113.12\" \"POST /v1/chat/completions HTTP/1.1\" model=\"deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless\" steered=true steering_scale=1.0 request_bytes=12345"
        );

        let response = format_response_line(
            "2026-12-22T12:34:58.123Z",
            "fgp-4242-7",
            RidSource::Generated,
            None,
            200,
            Outcome::Streamed,
            true,
            5432,
            2334,
            Some(ErrorCode::SseLineTooLarge),
        );
        assert_eq!(
            response,
            "2026-12-22T12:34:58.123Z flare-glp-proxy: response rid=fgp-4242-7 rid_source=generated status=200 outcome=streamed streaming=true reply_bytes=5432 duration_ms=2334 error=sse_line_too_large"
        );

        let absent = format_landing_line(
            "2026-12-22T12:34:56.789Z",
            "rid-1",
            RidSource::Client,
            None,
            "127.0.0.1".parse().unwrap(),
            "127.0.0.1".parse().unwrap(),
            ClientIpSource::Peer,
            false,
            "",
            "GET /v1/models HTTP/1.1",
            "-",
            false,
            "-",
            Some(0),
        );
        assert!(absent.contains("forwarded_headers=\"-\""));
        assert!(absent.contains("model=\"-\" steered=false steering_scale=- request_bytes=0"));
    }

    #[test]
    fn escapes_control_characters_quotes_and_caps_values() {
        assert_eq!(sanitize_quoted("a\"b\\c\nd\u{1b}", 64), "a\\\"b\\\\c?d?");
        let capped = sanitize_quoted(&"x".repeat(500), MAX_MODEL_BYTES);
        assert_eq!(capped.len(), MAX_MODEL_BYTES);
        let escaped_cap = sanitize_quoted(&"\"".repeat(300), 10);
        assert!(escaped_cap.len() <= 10);
        assert_eq!(sanitize_quoted("hé", 64), "h?");
    }

    #[test]
    fn request_id_accepts_safe_client_values_and_generates_otherwise() {
        let mut headers = HeaderMap::new();
        headers.insert("x-request-id", "abc.DEF_1:2-3".parse().unwrap());
        let (rid, source) = resolve_request_id(&headers);
        assert_eq!(rid, "abc.DEF_1:2-3");
        assert_eq!(source, RidSource::Client);

        for bad in ["", "has space", "bad/char", &"a".repeat(129)] {
            let mut headers = HeaderMap::new();
            headers.insert("x-request-id", bad.parse().unwrap());
            let (rid, source) = resolve_request_id(&headers);
            assert_eq!(source, RidSource::Generated, "accepted {bad:?}");
            let prefix = format!("fgp-{}-", std::process::id());
            assert!(rid.starts_with(&prefix), "{rid}");
            assert!(rid[prefix.len()..].parse::<u64>().is_ok());
        }

        let mut headers = HeaderMap::new();
        headers.append("x-request-id", "one".parse().unwrap());
        headers.append("x-request-id", "two".parse().unwrap());
        let (_, source) = resolve_request_id(&headers);
        assert_eq!(source, RidSource::Generated);
    }

    #[test]
    fn closed_error_codes_cover_every_proxy_failure() {
        let codes = [
            ErrorCode::InvalidUri,
            ErrorCode::InvalidContentEncoding,
            ErrorCode::BodyTooLarge,
            ErrorCode::DecodedBodyTooLarge,
            ErrorCode::InvalidCompressedBody,
            ErrorCode::DecompressionInterrupted,
            ErrorCode::InvalidRequestBody,
            ErrorCode::UpstreamUnavailable,
            ErrorCode::UpstreamBodyTooLarge,
            ErrorCode::UpstreamBodyReadFailed,
            ErrorCode::UpstreamResponseBuildFailed,
            ErrorCode::SseLineTooLarge,
            ErrorCode::WsMissingKey,
            ErrorCode::WsUpstreamUnavailable,
            ErrorCode::WsUpstreamRejected,
            ErrorCode::WsHandshakeFailed,
            ErrorCode::WsUpgradeFailed,
            ErrorCode::InternalError,
        ];
        let mut names: Vec<&str> = codes.iter().map(|code| code.as_str()).collect();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), codes.len());
        for name in names {
            assert!(
                name.bytes().all(|b| b.is_ascii_lowercase() || b == b'_'),
                "{name}"
            );
        }
    }

    #[test]
    fn completion_guard_emits_once_and_meta_is_context_local() {
        let (logger, buffer) = RequestLogger::to_buffer();
        let req = Request::builder()
            .method("POST")
            .uri("http://example.test/v1/chat/completions?secret=1")
            .header("x-request-id", "rid-123")
            .body(())
            .unwrap();
        let ctx = RequestLogContext::from_request(
            &logger,
            &req,
            "127.0.0.1:50000".parse().unwrap(),
            &TrustedProxies::default(),
        );
        ctx.set_meta(
            &RequestMeta {
                requested_model: Some("model\"x\n".into()),
                stream: true,
                steering: crate::json_rewrite::SteeringAudit::Caller(2.5),
            },
            true,
        );
        ctx.set_request_bytes(Some(12));
        ctx.emit_landing();
        ctx.emit_landing();
        ctx.complete(200, Outcome::Completed, false, 5, None);
        ctx.complete(500, Outcome::UpstreamError, true, 9, None);

        let lines = buffer.lines();
        assert_eq!(lines.len(), 2);
        assert!(lines[0].contains("rid=rid-123 rid_source=client peer=127.0.0.1"));
        assert!(lines[0].contains("\"POST /v1/chat/completions HTTP/1.1\""));
        assert!(lines[0].contains("model=\"model\\\"x?\" steered=true steering_scale=2.5"));
        assert!(lines[0].contains("request_bytes=12"));
        assert!(!lines[0].contains("secret"));
        assert!(lines[1].contains("status=200 outcome=completed streaming=false reply_bytes=5"));
        assert!(!lines[1].contains("error="));

        let turn = ctx.clone_for_turn(3, Instant::now());
        turn.set_request_bytes(Some(7));
        turn.emit_landing();
        turn.complete(101, Outcome::Streamed, true, 8, None);
        let lines = buffer.lines();
        assert_eq!(lines.len(), 4);
        assert!(lines[2].contains("rid=rid-123 rid_source=client turn=3"));
        assert!(lines[3].contains("rid=rid-123 rid_source=client turn=3 status=101"));
    }

    #[test]
    fn dropped_body_logs_client_disconnected_and_full_content_length_completes() {
        use http_body_util::Full;

        let (logger, buffer) = RequestLogger::to_buffer();
        let req = Request::builder()
            .method("GET")
            .uri("/v1/models")
            .body(())
            .unwrap();
        let ctx = Arc::new(RequestLogContext::from_request(
            &logger,
            &req,
            "127.0.0.1:50000".parse().unwrap(),
            &TrustedProxies::default(),
        ));
        ctx.set_request_bytes(Some(0));
        let body = LoggedBody::new(
            Full::new(Bytes::new())
                .map_err(|never| match never {})
                .boxed(),
            Arc::clone(&ctx),
            200,
            true,
            Some(100),
        );
        drop(body);
        let lines = buffer.lines();
        assert_eq!(lines.len(), 2);
        assert!(lines[0].contains("flare-glp-proxy: request rid="));
        assert!(
            lines[1]
                .contains("status=200 outcome=client_disconnected streaming=true reply_bytes=0")
        );

        let ctx_ok = Arc::new(RequestLogContext::from_request(
            &logger,
            &req,
            "127.0.0.1:50001".parse().unwrap(),
            &TrustedProxies::default(),
        ));
        ctx_ok.set_request_bytes(Some(0));
        let body = LoggedBody::new(
            Full::new(Bytes::new())
                .map_err(|never| match never {})
                .boxed(),
            Arc::clone(&ctx_ok),
            204,
            false,
            Some(0),
        );
        drop(body);
        let lines = buffer.lines();
        assert_eq!(lines.len(), 4);
        assert!(lines[3].contains("status=204 outcome=completed streaming=false reply_bytes=0"));
    }

    #[test]
    fn disabled_logger_emits_nothing() {
        let ctx = RequestLogContext::disabled();
        assert!(!ctx.enabled());
        ctx.set_request_bytes(Some(4));
        ctx.emit_landing();
        ctx.complete(200, Outcome::Completed, false, 4, None);
        assert!(!ctx.is_completed());
    }
}

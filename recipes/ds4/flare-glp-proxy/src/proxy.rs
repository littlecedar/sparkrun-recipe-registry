// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

//! Fail-closed HTTP/1.1 + SSE reverse proxy exposing both the primary unsteered
//! model and a GLP-steered alias backed by Helios's per-request FP32
//! `core_parameters`. Chat Completions requests also normalize legacy
//! `thinking` aliases to `enable_thinking`; other protocols pass unchanged.

use std::borrow::Cow;
use std::fmt;
use std::io::Read;
use std::net::SocketAddr;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use bytes::Bytes;
use futures_util::Stream;
use http::header::{
    ACCEPT_ENCODING, AUTHORIZATION, CONNECTION, CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE,
    HeaderName, HeaderValue,
};
use http::{HeaderMap, Method, Request, Response, StatusCode, Uri};
use http_body::Frame;
use http_body_util::combinators::BoxBody;
use http_body_util::{BodyExt, Full, StreamBody};
use hyper::body::Incoming;
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::TokioExecutor;
use percent_encoding::percent_decode_str;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::sync::mpsc;

use crate::client_ip::TrustedProxies;
use crate::json_rewrite::{rewrite_request_body, rewrite_response_model};
use crate::request_log::{ErrorCode, RequestLogContext, RequestLogger, wrap_logged_response};
use crate::ws::{handle_responses_websocket, is_websocket_upgrade};

pub type ProxyBody = BoxBody<Bytes, std::io::Error>;

const DEFAULT_MAX_BODY_BYTES: usize = 128 << 20;
const METADATA_BODY_LIMIT: usize = 16 << 20;

#[derive(Debug, Clone)]
pub struct Config {
    pub upstream: String,
    pub primary_model: String,
    pub steered_model: String,
    pub param_name: String,
    pub steered_alpha: f64,
    pub allow_alpha_override: bool,
    pub max_body_bytes: usize,
    pub startup_api_key: Option<String>,
    /// Plain stderr request/response log lines (default true in the CLI).
    pub request_log: bool,
    /// Exact URL paths whose request and response log lines are suppressed.
    pub no_log_path: Vec<String>,
    /// Direct peers allowed to supply client-IP forwarding headers.
    pub trusted_proxies: TrustedProxies,
}

#[derive(Debug)]
pub struct ProxyError(pub String);

impl fmt::Display for ProxyError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ProxyError {}

/// Local failure with a closed log code; client status and body stay identical
/// to the pre-logging proxy responses.
#[derive(Debug, Clone)]
pub struct Rejection {
    pub status: StatusCode,
    pub code: ErrorCode,
    pub message: String,
}

impl Rejection {
    pub fn new(status: StatusCode, code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            status,
            code,
            message: message.into(),
        }
    }

    fn openai_response(self) -> Response<ProxyBody> {
        openai_error(self.status, &self.message)
    }
}

pub struct Proxy {
    upstream_scheme: String,
    upstream_authority: String,
    upstream_socket_addr: String,
    primary_model: String,
    steered_model: String,
    param_name: String,
    steered_alpha: f64,
    allow_alpha_override: bool,
    max_body_bytes: usize,
    startup_api_key: Option<String>,
    request_log: bool,
    no_log_path: Vec<String>,
    trusted_proxies: TrustedProxies,
    logger: RequestLogger,
    client: Client<HttpConnector, ProxyBody>,
}

impl Proxy {
    pub fn new(cfg: Config) -> Result<Self, ProxyError> {
        let upstream_raw = cfg.upstream.trim();
        if upstream_raw.is_empty() {
            return Err(ProxyError("upstream URL is required".into()));
        }
        let uri: Uri = upstream_raw
            .parse()
            .map_err(|e| ProxyError(format!("invalid upstream URL {upstream_raw:?}: {e}")))?;
        let scheme = uri
            .scheme_str()
            .ok_or_else(|| ProxyError(format!("upstream URL {upstream_raw:?} missing scheme")))?;
        if scheme != "http" {
            return Err(ProxyError(format!(
                "unsupported upstream scheme {scheme:?}: loopback Helios serves plain http://"
            )));
        }
        let authority = uri
            .authority()
            .ok_or_else(|| ProxyError(format!("upstream URL {upstream_raw:?} missing host")))?;
        let host = authority.host();
        let port = authority.port_u16().unwrap_or(80);
        let socket_addr = if host.contains(':') && !host.starts_with('[') {
            format!("[{host}]:{port}")
        } else {
            format!("{host}:{port}")
        };

        if cfg.primary_model.trim().is_empty() {
            return Err(ProxyError("primary model name is required".into()));
        }
        if cfg.steered_model.trim().is_empty() {
            return Err(ProxyError("steered model name is required".into()));
        }
        if cfg.primary_model == cfg.steered_model {
            return Err(ProxyError(
                "steered model name must differ from primary model name".into(),
            ));
        }
        if cfg.param_name.trim().is_empty() {
            return Err(ProxyError("core parameter name is required".into()));
        }
        if !cfg.steered_alpha.is_finite() || cfg.steered_alpha <= 0.0 {
            return Err(ProxyError(format!(
                "steered alpha must be finite and positive, got {}",
                cfg.steered_alpha
            )));
        }

        let max_body_bytes = if cfg.max_body_bytes == 0 {
            DEFAULT_MAX_BODY_BYTES
        } else {
            cfg.max_body_bytes
        };

        let mut connector = HttpConnector::new();
        connector.enforce_http(true);
        connector.set_nodelay(true);
        connector.set_keepalive(Some(Duration::from_secs(30)));
        connector.set_connect_timeout(Some(Duration::from_secs(10)));

        let client = Client::builder(TokioExecutor::new())
            .pool_max_idle_per_host(256)
            .pool_idle_timeout(Duration::from_secs(90))
            .http1_title_case_headers(false)
            .build(connector);

        let startup_api_key = cfg
            .startup_api_key
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty());

        let request_log = cfg.request_log;
        let logger = if request_log {
            RequestLogger::stderr()
        } else {
            RequestLogger::disabled()
        };

        Ok(Self {
            upstream_scheme: scheme.to_owned(),
            upstream_authority: authority.as_str().to_owned(),
            upstream_socket_addr: socket_addr,
            primary_model: cfg.primary_model,
            steered_model: cfg.steered_model,
            param_name: cfg.param_name,
            steered_alpha: cfg.steered_alpha,
            allow_alpha_override: cfg.allow_alpha_override,
            max_body_bytes,
            startup_api_key,
            request_log,
            no_log_path: cfg.no_log_path,
            trusted_proxies: cfg.trusted_proxies,
            logger,
            client,
        })
    }

    /// Replaces the log sink (used by tests to capture buffer lines).
    pub fn with_logger(mut self, logger: RequestLogger) -> Self {
        self.logger = if self.request_log {
            logger
        } else {
            RequestLogger::disabled()
        };
        self
    }

    pub fn request_log_enabled(&self) -> bool {
        self.request_log
    }

    fn request_log_suppressed(&self, path: &str) -> bool {
        self.no_log_path.iter().any(|configured| configured == path)
    }

    pub fn trusted_proxies(&self) -> &TrustedProxies {
        &self.trusted_proxies
    }

    pub fn upstream_authority(&self) -> &str {
        &self.upstream_authority
    }

    pub fn upstream_socket_addr(&self) -> &str {
        &self.upstream_socket_addr
    }

    pub fn primary_model(&self) -> &str {
        &self.primary_model
    }

    pub fn steered_model(&self) -> &str {
        &self.steered_model
    }

    pub fn param_name(&self) -> &str {
        &self.param_name
    }

    pub fn steered_alpha(&self) -> f64 {
        self.steered_alpha
    }

    pub fn allow_alpha_override(&self) -> bool {
        self.allow_alpha_override
    }

    pub fn max_body_bytes(&self) -> usize {
        self.max_body_bytes
    }

    /// Probes upstream `GET /v1/models` and refuses startup unless the loaded
    /// Flare core declares `param_name` and its allowed range covers
    /// `steered_alpha`. Transient startup states (connection refused, 502, 503)
    /// retry until `timeout`; a 200 card missing the parameter fails immediately.
    pub async fn verify_upstream_steering(&self, timeout: Duration) -> Result<(), ProxyError> {
        let deadline = Instant::now() + timeout;
        loop {
            match self.probe_upstream_steering().await {
                Ok(()) => return Ok(()),
                Err((err, fatal)) => {
                    if fatal || Instant::now() >= deadline {
                        return Err(err);
                    }
                    tokio::time::sleep(Duration::from_millis(250)).await;
                }
            }
        }
    }

    async fn probe_upstream_steering(&self) -> Result<(), (ProxyError, bool)> {
        let uri = self
            .upstream_uri("/v1/models", None)
            .map_err(|e| (e, true))?;
        let mut req_builder = Request::builder().method(Method::GET).uri(uri);
        if let Some(ref key) = self.startup_api_key {
            let val = HeaderValue::from_str(&format!("Bearer {key}"))
                .map_err(|e| (ProxyError(format!("invalid API key header: {e}")), true))?;
            req_builder = req_builder.header(AUTHORIZATION, val);
        }
        let req = req_builder
            .body(full_body(Bytes::new()))
            .map_err(|e| (ProxyError(format!("probe request build failed: {e}")), true))?;

        let resp = self.client.request(req).await.map_err(|e| {
            (
                ProxyError(format!("upstream /v1/models probe failed: {e}")),
                false,
            )
        })?;

        let status = resp.status();
        let body = read_bounded_body(resp.into_body(), 4 << 20)
            .await
            .map_err(|e| {
                (
                    ProxyError(format!("failed reading upstream /v1/models: {e}")),
                    false,
                )
            })?;

        if status == StatusCode::SERVICE_UNAVAILABLE || status == StatusCode::BAD_GATEWAY {
            return Err((
                ProxyError(format!("upstream /v1/models returned {}", status.as_u16())),
                false,
            ));
        }
        if status != StatusCode::OK {
            let text = String::from_utf8_lossy(&body);
            return Err((
                ProxyError(format!(
                    "upstream /v1/models returned unexpected status {}: {}",
                    status.as_u16(),
                    text.trim()
                )),
                true,
            ));
        }

        let parsed: ModelListProbe = serde_json::from_slice(&body).map_err(|e| {
            (
                ProxyError(format!("upstream /v1/models returned invalid JSON: {e}")),
                true,
            )
        })?;
        let Some(first) = parsed.data.first() else {
            return Err((
                ProxyError("upstream /v1/models returned no model cards".into()),
                true,
            ));
        };

        for param in &first.flare.core_parameters {
            if param.name != self.param_name {
                continue;
            }
            if let Some(ref range) = param.range
                && (self.steered_alpha < range.min || self.steered_alpha > range.max)
            {
                return Err((
                    ProxyError(format!(
                        "refusing to start: configured steered alpha {} is outside upstream core parameter {:?} range [{}, {}]",
                        self.steered_alpha, self.param_name, range.min, range.max
                    )),
                    true,
                ));
            }
            return Ok(());
        }

        Err((
            ProxyError(format!(
                "refusing to start: upstream model {:?} does not declare core parameter {:?} (loaded core was not exported with GLP steering)",
                first.id, self.param_name
            )),
            true,
        ))
    }

    pub async fn handle(
        self: Arc<Self>,
        req: Request<Incoming>,
        peer: SocketAddr,
    ) -> Response<ProxyBody> {
        let ctx = if self.request_log_enabled() && !self.request_log_suppressed(req.uri().path()) {
            Arc::new(RequestLogContext::from_request(
                &self.logger,
                &req,
                peer,
                &self.trusted_proxies,
            ))
        } else {
            Arc::new(RequestLogContext::disabled())
        };
        let resp = self.dispatch(req, Arc::clone(&ctx)).await;
        ctx.emit_landing();
        if !ctx.enabled() {
            return resp;
        }
        wrap_logged_response(ctx, resp)
    }

    async fn dispatch(
        self: Arc<Self>,
        req: Request<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        let method = req.method().clone();
        let path = req.uri().path().to_owned();

        match (method, path.as_str()) {
            (Method::GET, "/v1/models") => self.handle_models_list(req, ctx).await,
            (Method::GET, p) if p.starts_with("/v1/models/") => {
                self.handle_model_retrieve(req, ctx).await
            }
            (Method::GET, "/v1/model/info" | "/model/info") => {
                self.handle_model_info(req, ctx).await
            }
            (Method::GET, "/api/tags") => self.handle_ollama_tags(req, ctx).await,
            (Method::POST, "/api/show") => self.handle_ollama_show(req, ctx).await,
            (Method::POST, "/tokenize" | "/v1/messages/count_tokens") => {
                self.handle_json_rewrite(req, false, false, ctx).await
            }
            (Method::GET, "/v1/responses") if is_websocket_upgrade(req.method(), req.headers()) => {
                handle_responses_websocket(self, req, ctx).await
            }
            (
                Method::POST,
                "/v1/chat/completions" | "/v1/completions" | "/v1/responses" | "/v1/messages",
            ) => self.handle_json_rewrite(req, true, true, ctx).await,
            _ => self.handle_passthrough(req, ctx).await,
        }
    }

    fn upstream_uri(&self, path: &str, query: Option<&str>) -> Result<Uri, ProxyError> {
        let path_and_query = match query {
            Some(q) if !q.is_empty() => format!("{path}?{q}"),
            _ => path.to_owned(),
        };
        Uri::builder()
            .scheme(self.upstream_scheme.as_str())
            .authority(self.upstream_authority.as_str())
            .path_and_query(path_and_query)
            .build()
            .map_err(|e| ProxyError(format!("failed constructing upstream URI: {e}")))
    }

    async fn send_upstream_bytes(
        &self,
        method: Method,
        path: &str,
        query: Option<&str>,
        src_headers: &HeaderMap,
        body: Option<Bytes>,
        strip_encoding: bool,
    ) -> Result<Response<Incoming>, ProxyError> {
        let uri = self.upstream_uri(path, query)?;
        let mut req_builder = Request::builder().method(method).uri(uri);
        if let Some(dst_headers) = req_builder.headers_mut() {
            copy_request_headers(dst_headers, src_headers, strip_encoding, true);
            if let Some(ref b) = body
                && let Ok(len) = HeaderValue::from_str(&b.len().to_string())
            {
                dst_headers.insert(CONTENT_LENGTH, len);
            }
        }
        let body_out = match body {
            Some(b) => full_body(b),
            None => full_body(Bytes::new()),
        };
        let req = req_builder
            .body(body_out)
            .map_err(|e| ProxyError(format!("upstream request build error: {e}")))?;
        self.client
            .request(req)
            .await
            .map_err(|e| ProxyError(format!("upstream request failed: {e}")))
    }

    async fn handle_passthrough(
        &self,
        req: Request<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        let (parts, body) = req.into_parts();
        let streaming_request = parts.headers.contains_key(CONTENT_LENGTH)
            || parts.headers.contains_key(http::header::TRANSFER_ENCODING);
        ctx.set_request_bytes(if streaming_request { None } else { Some(0) });
        ctx.emit_landing();
        let path = parts.uri.path();
        let query = parts.uri.query();
        let Ok(uri) = self.upstream_uri(path, query) else {
            return plain_failure(
                &ctx,
                StatusCode::BAD_REQUEST,
                ErrorCode::InvalidUri,
                "invalid request URI",
            );
        };
        let mut req_builder = Request::builder().method(parts.method).uri(uri);
        if let Some(dst_headers) = req_builder.headers_mut() {
            copy_request_headers(dst_headers, &parts.headers, false, false);
            if let Some(cl) = parts.headers.get(CONTENT_LENGTH) {
                dst_headers.insert(CONTENT_LENGTH, cl.clone());
            }
        }
        let stream_body: ProxyBody = body.map_err(std::io::Error::other).boxed();
        let Ok(up_req) = req_builder.body(stream_body) else {
            return plain_failure(
                &ctx,
                StatusCode::BAD_GATEWAY,
                ErrorCode::InternalError,
                "failed forwarding request",
            );
        };
        match self.client.request(up_req).await {
            Ok(resp) => stream_raw_response(Arc::clone(&ctx), resp),
            Err(_) => plain_failure(
                &ctx,
                StatusCode::BAD_GATEWAY,
                ErrorCode::UpstreamUnavailable,
                "upstream unavailable",
            ),
        }
    }

    async fn handle_models_list(
        &self,
        req: Request<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        ctx.set_request_bytes(Some(0));
        ctx.emit_landing();
        let query = req.uri().query().map(str::to_owned);
        let resp = match self
            .send_upstream_bytes(
                Method::GET,
                "/v1/models",
                query.as_deref(),
                req.headers(),
                None,
                false,
            )
            .await
        {
            Ok(r) => r,
            Err(_) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamUnavailable,
                    "upstream unavailable",
                );
            }
        };

        let status = resp.status();
        let headers = resp.headers().clone();
        let raw = match read_bounded_body(resp.into_body(), METADATA_BODY_LIMIT).await {
            Ok(raw) => raw,
            Err(err) => return upstream_read_failure(&ctx, err),
        };
        if status != StatusCode::OK {
            return bytes_response(&ctx, status, &headers, raw, false);
        }

        let Ok(mut doc) = serde_json::from_slice::<Value>(&raw) else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let Some(data) = doc.get_mut("data").and_then(Value::as_array_mut) else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let Some(primary_card) = data.first().cloned() else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let steered_card = self.clone_steered_card(primary_card);
        data.push(steered_card);

        match serde_json::to_vec(&doc) {
            Ok(encoded) => bytes_response(&ctx, status, &headers, Bytes::from(encoded), true),
            Err(_) => bytes_response(&ctx, status, &headers, raw, false),
        }
    }

    async fn handle_model_retrieve(
        &self,
        req: Request<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        ctx.set_request_bytes(Some(0));
        ctx.emit_landing();
        let suffix = req
            .uri()
            .path()
            .strip_prefix("/v1/models/")
            .unwrap_or_default();
        let decoded = percent_decode_str(suffix).decode_utf8_lossy();
        if decoded.as_ref() != self.steered_model {
            return self.handle_passthrough(req, ctx).await;
        }

        let query = req.uri().query().map(str::to_owned);
        let upstream_path = format!("/v1/models/{}", self.primary_model);
        let resp = match self
            .send_upstream_bytes(
                Method::GET,
                &upstream_path,
                query.as_deref(),
                req.headers(),
                None,
                false,
            )
            .await
        {
            Ok(r) => r,
            Err(_) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamUnavailable,
                    "upstream unavailable",
                );
            }
        };

        let status = resp.status();
        let headers = resp.headers().clone();
        let raw = match read_bounded_body(resp.into_body(), METADATA_BODY_LIMIT).await {
            Ok(raw) => raw,
            Err(err) => return upstream_read_failure(&ctx, err),
        };
        if status != StatusCode::OK {
            return bytes_response(&ctx, status, &headers, raw, false);
        }

        let Ok(card) = serde_json::from_slice::<Value>(&raw) else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let steered_card = self.clone_steered_card(card);
        match serde_json::to_vec(&steered_card) {
            Ok(encoded) => bytes_response(&ctx, status, &headers, Bytes::from(encoded), true),
            Err(_) => bytes_response(&ctx, status, &headers, raw, false),
        }
    }

    fn clone_steered_card(&self, mut card: Value) -> Value {
        if let Some(obj) = card.as_object_mut() {
            obj.insert("id".into(), Value::String(self.steered_model.clone()));
            if let Some(params) = obj
                .get_mut("flare")
                .and_then(Value::as_object_mut)
                .and_then(|f| f.get_mut("core_parameters"))
                .and_then(Value::as_array_mut)
            {
                for item in params {
                    if let Some(map) = item.as_object_mut()
                        && map.get("name").and_then(Value::as_str) == Some(self.param_name.as_str())
                    {
                        map.insert("default".into(), json!(self.steered_alpha));
                    }
                }
            }
        }
        card
    }

    async fn handle_model_info(
        &self,
        req: Request<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        ctx.set_request_bytes(Some(0));
        ctx.emit_landing();
        let path = req.uri().path().to_owned();
        let query = req.uri().query().map(str::to_owned);
        let resp = match self
            .send_upstream_bytes(
                Method::GET,
                &path,
                query.as_deref(),
                req.headers(),
                None,
                false,
            )
            .await
        {
            Ok(r) => r,
            Err(_) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamUnavailable,
                    "upstream unavailable",
                );
            }
        };

        let status = resp.status();
        let headers = resp.headers().clone();
        let raw = match read_bounded_body(resp.into_body(), METADATA_BODY_LIMIT).await {
            Ok(raw) => raw,
            Err(err) => return upstream_read_failure(&ctx, err),
        };
        if status != StatusCode::OK {
            return bytes_response(&ctx, status, &headers, raw, false);
        }

        let Ok(mut doc) = serde_json::from_slice::<Value>(&raw) else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let Some(data) = doc.get_mut("data").and_then(Value::as_array_mut) else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let Some(mut steered) = data.first().cloned() else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        if let Some(obj) = steered.as_object_mut() {
            obj.insert(
                "model_name".into(),
                Value::String(self.steered_model.clone()),
            );
        }
        data.push(steered);

        match serde_json::to_vec(&doc) {
            Ok(encoded) => bytes_response(&ctx, status, &headers, Bytes::from(encoded), true),
            Err(_) => bytes_response(&ctx, status, &headers, raw, false),
        }
    }

    async fn handle_ollama_tags(
        &self,
        req: Request<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        ctx.set_request_bytes(Some(0));
        ctx.emit_landing();
        let query = req.uri().query().map(str::to_owned);
        let resp = match self
            .send_upstream_bytes(
                Method::GET,
                "/api/tags",
                query.as_deref(),
                req.headers(),
                None,
                false,
            )
            .await
        {
            Ok(r) => r,
            Err(_) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamUnavailable,
                    "upstream unavailable",
                );
            }
        };

        let status = resp.status();
        let headers = resp.headers().clone();
        let raw = match read_bounded_body(resp.into_body(), METADATA_BODY_LIMIT).await {
            Ok(raw) => raw,
            Err(err) => return upstream_read_failure(&ctx, err),
        };
        if status != StatusCode::OK {
            return bytes_response(&ctx, status, &headers, raw, false);
        }

        let Ok(mut doc) = serde_json::from_slice::<Value>(&raw) else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let Some(models) = doc.get_mut("models").and_then(Value::as_array_mut) else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        let Some(mut steered) = models.first().cloned() else {
            return bytes_response(&ctx, status, &headers, raw, false);
        };
        if let Some(obj) = steered.as_object_mut() {
            let orig_digest = obj
                .get("digest")
                .and_then(Value::as_str)
                .unwrap_or_default();
            let mut hasher = Sha256::new();
            hasher.update(orig_digest.as_bytes());
            hasher.update([0u8]);
            hasher.update(self.steered_model.as_bytes());
            let digest_hex = hex_lower(&hasher.finalize());
            obj.insert("name".into(), Value::String(self.steered_model.clone()));
            obj.insert("model".into(), Value::String(self.steered_model.clone()));
            obj.insert("digest".into(), Value::String(digest_hex));
        }
        models.push(steered);

        match serde_json::to_vec(&doc) {
            Ok(encoded) => bytes_response(&ctx, status, &headers, Bytes::from(encoded), true),
            Err(_) => bytes_response(&ctx, status, &headers, raw, false),
        }
    }

    async fn handle_ollama_show(
        &self,
        req: Request<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        let query = req.uri().query().map(str::to_owned);
        let headers = req.headers().clone();
        let (body, decompressed, raw_len) = match self.read_and_decode_request_body(req, &ctx).await
        {
            Ok(value) => value,
            Err(rejection) => {
                ctx.set_error(rejection.code);
                ctx.emit_landing();
                return rejection.openai_response();
            }
        };

        let result = rewrite_request_body(
            &body,
            &self.primary_model,
            &self.steered_model,
            &self.param_name,
            self.steered_alpha,
            false,
            false,
            false,
        );
        let crate::json_rewrite::RewriteResult {
            body: rewritten,
            steered,
            meta,
        } = result;
        let out_bytes = match rewritten {
            Cow::Borrowed(_) => body,
            Cow::Owned(vec) => Bytes::from(vec),
        };
        ctx.set_meta(&meta, steered);
        ctx.set_request_bytes(Some(raw_len));
        ctx.emit_landing();

        let resp = match self
            .send_upstream_bytes(
                Method::POST,
                "/api/show",
                query.as_deref(),
                &headers,
                Some(out_bytes),
                decompressed,
            )
            .await
        {
            Ok(r) => r,
            Err(_) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamUnavailable,
                    "upstream unavailable",
                );
            }
        };

        let status = resp.status();
        let resp_headers = resp.headers().clone();
        let raw = match read_bounded_body(resp.into_body(), METADATA_BODY_LIMIT).await {
            Ok(raw) => raw,
            Err(err) => return upstream_read_failure(&ctx, err),
        };
        if !steered || status != StatusCode::OK {
            return bytes_response(&ctx, status, &resp_headers, raw, false);
        }

        let Ok(mut doc) = serde_json::from_slice::<Value>(&raw) else {
            return bytes_response(&ctx, status, &resp_headers, raw, false);
        };
        if let Some(info) = doc.get_mut("model_info").and_then(Value::as_object_mut) {
            info.insert(
                "general.name".into(),
                Value::String(self.steered_model.clone()),
            );
        }
        match serde_json::to_vec(&doc) {
            Ok(encoded) => bytes_response(&ctx, status, &resp_headers, Bytes::from(encoded), true),
            Err(_) => bytes_response(&ctx, status, &resp_headers, raw, false),
        }
    }

    async fn handle_json_rewrite(
        self: Arc<Self>,
        req: Request<Incoming>,
        inject_param: bool,
        rewrite_response: bool,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        let method = req.method().clone();
        let path = req.uri().path().to_owned();
        let query = req.uri().query().map(str::to_owned);
        let headers = req.headers().clone();

        let (body, decompressed, raw_len) = match self.read_and_decode_request_body(req, &ctx).await
        {
            Ok(value) => value,
            Err(rejection) => {
                ctx.set_error(rejection.code);
                ctx.emit_landing();
                return rejection.openai_response();
            }
        };

        let result = rewrite_request_body(
            &body,
            &self.primary_model,
            &self.steered_model,
            &self.param_name,
            self.steered_alpha,
            inject_param,
            self.allow_alpha_override,
            path == "/v1/chat/completions",
        );
        let crate::json_rewrite::RewriteResult {
            body: rewritten,
            steered,
            meta,
        } = result;
        let out_bytes = match rewritten {
            Cow::Borrowed(_) => body,
            Cow::Owned(vec) => Bytes::from(vec),
        };
        ctx.set_meta(&meta, steered);
        ctx.set_request_bytes(Some(raw_len));
        ctx.emit_landing();

        let resp = match self
            .send_upstream_bytes(
                method,
                &path,
                query.as_deref(),
                &headers,
                Some(out_bytes),
                decompressed,
            )
            .await
        {
            Ok(r) => r,
            Err(_) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamUnavailable,
                    "upstream unavailable",
                );
            }
        };

        let status = resp.status();
        // Fast pass-through for unsteered requests, non-2xx responses, or routes
        // whose response carries no model field (/tokenize, count_tokens).
        if !steered || !rewrite_response || !status.is_success() {
            return stream_raw_response(Arc::clone(&ctx), resp);
        }

        let is_sse = resp
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .map(|ct| {
                ct.trim_start()
                    .to_ascii_lowercase()
                    .starts_with("text/event-stream")
            })
            .unwrap_or(false);

        if is_sse {
            return self.stream_rewritten_sse(resp, ctx);
        }

        let resp_headers = resp.headers().clone();
        let raw = match read_bounded_body(resp.into_body(), self.max_body_bytes).await {
            Ok(bytes) => bytes,
            Err(BodyReadError::TooLarge { .. }) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamBodyTooLarge,
                    "upstream response exceeds limit",
                );
            }
            Err(BodyReadError::Io { .. }) => {
                return plain_failure(
                    &ctx,
                    StatusCode::BAD_GATEWAY,
                    ErrorCode::UpstreamBodyReadFailed,
                    "failed reading upstream response",
                );
            }
        };

        let rewritten = match rewrite_response_model(&raw, &self.primary_model, &self.steered_model)
        {
            Cow::Borrowed(_) => raw,
            Cow::Owned(vec) => Bytes::from(vec),
        };
        bytes_response(&ctx, status, &resp_headers, rewritten, true)
    }

    fn stream_rewritten_sse(
        self: Arc<Self>,
        resp: Response<Incoming>,
        ctx: Arc<RequestLogContext>,
    ) -> Response<ProxyBody> {
        let (parts, mut incoming) = resp.into_parts();
        let (tx, rx) = mpsc::channel::<Result<Frame<Bytes>, std::io::Error>>(32);
        let max_line_bytes = self.max_body_bytes;
        let proxy = Arc::clone(&self);
        let stream_ctx = Arc::clone(&ctx);

        tokio::spawn(async move {
            let mut pending: Vec<u8> = Vec::with_capacity(4096);
            while let Some(frame_res) = incoming.frame().await {
                let frame = match frame_res {
                    Ok(f) => f,
                    Err(e) => {
                        stream_ctx.set_error(ErrorCode::UpstreamBodyReadFailed);
                        let _ = tx.send(Err(std::io::Error::other(e))).await;
                        return;
                    }
                };
                let Ok(data) = frame.into_data() else {
                    continue;
                };
                if data.is_empty() {
                    continue;
                }
                pending.extend_from_slice(&data);

                let mut out: Vec<u8> = Vec::new();
                let mut consumed = 0usize;
                while let Some(rel_nl) = pending[consumed..].iter().position(|&b| b == b'\n') {
                    let line_end = consumed + rel_nl + 1;
                    let line = &pending[consumed..line_end];
                    if line.starts_with(b"data:") {
                        let rewritten = proxy.rewrite_sse_data_line(line);
                        out.extend_from_slice(&rewritten);
                    } else {
                        out.extend_from_slice(line);
                    }
                    consumed = line_end;
                }
                if consumed > 0 {
                    pending.drain(..consumed);
                }
                if pending.len() > max_line_bytes {
                    stream_ctx.set_error(ErrorCode::SseLineTooLarge);
                    let _ = tx
                        .send(Err(std::io::Error::other("SSE line exceeds body limit")))
                        .await;
                    return;
                }
                if !out.is_empty() && tx.send(Ok(Frame::data(Bytes::from(out)))).await.is_err() {
                    return;
                }
            }

            if !pending.is_empty() {
                let final_bytes = if pending.starts_with(b"data:") {
                    Bytes::from(proxy.rewrite_sse_data_line(&pending).into_owned())
                } else {
                    Bytes::from(pending)
                };
                let _ = tx.send(Ok(Frame::data(final_bytes))).await;
            }
        });

        let body: ProxyBody = StreamBody::new(ChannelStream(rx)).boxed();
        let mut builder = Response::builder().status(parts.status);
        if let Some(dst_headers) = builder.headers_mut() {
            copy_response_headers(dst_headers, &parts.headers);
            dst_headers.remove(CONTENT_LENGTH);
        }
        builder.body(body).unwrap_or_else(|_| {
            plain_failure(
                &ctx,
                StatusCode::BAD_GATEWAY,
                ErrorCode::UpstreamResponseBuildFailed,
                "SSE response build error",
            )
        })
    }

    fn rewrite_sse_data_line<'a>(&self, line: &'a [u8]) -> Cow<'a, [u8]> {
        let (trimmed, eol): (&[u8], &[u8]) = if let Some(s) = line.strip_suffix(b"\r\n") {
            (s, b"\r\n")
        } else if let Some(s) = line.strip_suffix(b"\n") {
            (s, b"\n")
        } else {
            (line, b"")
        };

        let Some(after_colon) = trimmed.strip_prefix(b"data:") else {
            return Cow::Borrowed(line);
        };
        let (prefix, rest): (&[u8], &[u8]) = if let Some(s) = after_colon.strip_prefix(b" ") {
            (b"data: ", s)
        } else {
            (b"data:", after_colon)
        };
        let payload = trim_ws(rest);
        if payload.is_empty() || payload == b"[DONE]" {
            return Cow::Borrowed(line);
        }
        match rewrite_response_model(payload, &self.primary_model, &self.steered_model) {
            Cow::Borrowed(_) => Cow::Borrowed(line),
            Cow::Owned(rewritten) => {
                let mut out = Vec::with_capacity(prefix.len() + rewritten.len() + eol.len());
                out.extend_from_slice(prefix);
                out.extend_from_slice(&rewritten);
                out.extend_from_slice(eol);
                Cow::Owned(out)
            }
        }
    }

    async fn read_and_decode_request_body(
        &self,
        req: Request<Incoming>,
        ctx: &RequestLogContext,
    ) -> Result<(Bytes, bool, usize), Rejection> {
        let encoding = parse_content_encoding(req.headers())?;
        let raw = match read_bounded_body(req.into_body(), self.max_body_bytes).await {
            Ok(b) => b,
            Err(BodyReadError::TooLarge { bytes }) => {
                ctx.set_request_bytes(Some(bytes));
                return Err(Rejection::new(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    ErrorCode::BodyTooLarge,
                    "request body exceeds limit",
                ));
            }
            Err(BodyReadError::Io { bytes }) => {
                ctx.set_request_bytes(Some(bytes));
                return Err(Rejection::new(
                    StatusCode::BAD_REQUEST,
                    ErrorCode::InvalidRequestBody,
                    "failed reading request body",
                ));
            }
        };

        let raw_len = raw.len();
        let Some(codec) = encoding else {
            return Ok((raw, false, raw_len));
        };

        let limit = self.max_body_bytes;
        let decoded =
            match tokio::task::spawn_blocking(move || decompress_body(&raw, codec, limit)).await {
                Ok(Ok(decoded)) => decoded,
                Ok(Err(rejection)) => {
                    ctx.set_request_bytes(Some(raw_len));
                    return Err(rejection);
                }
                Err(_) => {
                    ctx.set_request_bytes(Some(raw_len));
                    return Err(Rejection::new(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        ErrorCode::DecompressionInterrupted,
                        "decompression worker interrupted",
                    ));
                }
            };
        Ok((Bytes::from(decoded), true, raw_len))
    }
}

#[derive(Debug, Clone, Copy)]
enum ContentCodec {
    Gzip,
    Deflate,
    Brotli,
    Zstd,
}

/// Parses `Content-Encoding` with exact Helios codec parity (`identity`, `gzip`,
/// `deflate`, `br`, `zstd`) and fails closed with `415 Unsupported Media Type`
/// on unknown or stacked encodings so a steered request can never bypass model
/// inspection.
fn parse_content_encoding(headers: &HeaderMap) -> Result<Option<ContentCodec>, Rejection> {
    let mut encodings: Vec<String> = Vec::new();
    for val in headers.get_all(CONTENT_ENCODING) {
        let Ok(s) = val.to_str() else {
            return Err(Rejection::new(
                StatusCode::UNSUPPORTED_MEDIA_TYPE,
                ErrorCode::InvalidContentEncoding,
                "unsupported Content-Encoding",
            ));
        };
        for part in s.split(',') {
            let trimmed = part.trim();
            if !trimmed.is_empty() {
                encodings.push(trimmed.to_ascii_lowercase());
            }
        }
    }
    if encodings.is_empty() {
        return Ok(None);
    }
    if encodings.len() > 1 {
        return Err(Rejection::new(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            ErrorCode::InvalidContentEncoding,
            "stacked Content-Encoding values are unsupported",
        ));
    }
    match encodings[0].as_str() {
        "identity" => Ok(None),
        "gzip" => Ok(Some(ContentCodec::Gzip)),
        "deflate" => Ok(Some(ContentCodec::Deflate)),
        "br" => Ok(Some(ContentCodec::Brotli)),
        "zstd" => Ok(Some(ContentCodec::Zstd)),
        other => Err(Rejection::new(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            ErrorCode::InvalidContentEncoding,
            format!("unsupported Content-Encoding {other:?}"),
        )),
    }
}

/// Matches `helios/src/server/http.rs::decode_json_body` decompression codecs
/// and `window_log_max(25)` zstd guard.
fn decompress_body(bytes: &[u8], codec: ContentCodec, limit: usize) -> Result<Vec<u8>, Rejection> {
    let invalid = |e: std::io::Error| {
        Rejection::new(
            StatusCode::BAD_REQUEST,
            ErrorCode::InvalidCompressedBody,
            format!("invalid compressed request: {e}"),
        )
    };
    let reader: Box<dyn Read + '_> = match codec {
        ContentCodec::Gzip => Box::new(flate2::read::MultiGzDecoder::new(bytes)),
        ContentCodec::Deflate => Box::new(flate2::read::ZlibDecoder::new(bytes)),
        ContentCodec::Brotli => Box::new(brotli::Decompressor::new(bytes, 4096)),
        ContentCodec::Zstd => {
            let mut dec = zstd::stream::read::Decoder::new(bytes).map_err(invalid)?;
            dec.window_log_max(25).map_err(invalid)?;
            Box::new(dec)
        }
    };

    let mut out = Vec::with_capacity(bytes.len().min(limit));
    reader
        .take((limit as u64).saturating_add(1))
        .read_to_end(&mut out)
        .map_err(invalid)?;
    if out.len() > limit {
        return Err(Rejection::new(
            StatusCode::PAYLOAD_TOO_LARGE,
            ErrorCode::DecodedBodyTooLarge,
            "decoded request exceeds body limit",
        ));
    }
    Ok(out)
}

#[derive(Debug)]
enum BodyReadError {
    TooLarge { bytes: usize },
    Io { bytes: usize },
}

impl fmt::Display for BodyReadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::TooLarge { .. } => f.write_str("body exceeds size limit"),
            Self::Io { .. } => f.write_str("body stream read error"),
        }
    }
}

async fn read_bounded_body(mut body: Incoming, limit: usize) -> Result<Bytes, BodyReadError> {
    let mut out = Vec::new();
    while let Some(frame_res) = body.frame().await {
        let frame = match frame_res {
            Ok(frame) => frame,
            Err(_) => {
                return Err(BodyReadError::Io { bytes: out.len() });
            }
        };
        if let Ok(data) = frame.into_data() {
            let bytes = out.len().saturating_add(data.len());
            if bytes > limit {
                return Err(BodyReadError::TooLarge { bytes });
            }
            out.extend_from_slice(&data);
        }
    }
    Ok(Bytes::from(out))
}

#[derive(Debug, Deserialize)]
struct ModelListProbe {
    #[serde(default)]
    data: Vec<ModelCardProbe>,
}

#[derive(Debug, Deserialize)]
struct ModelCardProbe {
    #[serde(default)]
    id: String,
    #[serde(default)]
    flare: FlareCardMeta,
}

#[derive(Debug, Default, Deserialize)]
struct FlareCardMeta {
    #[serde(default)]
    core_parameters: Vec<CoreParameterMeta>,
}

#[derive(Debug, Deserialize)]
struct CoreParameterMeta {
    name: String,
    #[serde(default)]
    range: Option<CoreParameterRange>,
}

#[derive(Debug, Deserialize)]
struct CoreParameterRange {
    min: f64,
    max: f64,
}

struct ChannelStream(mpsc::Receiver<Result<Frame<Bytes>, std::io::Error>>);

impl Stream for ChannelStream {
    type Item = Result<Frame<Bytes>, std::io::Error>;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        self.0.poll_recv(cx)
    }
}

pub fn full_body(bytes: Bytes) -> ProxyBody {
    Full::new(bytes).map_err(|never| match never {}).boxed()
}

fn plain_failure(
    ctx: &RequestLogContext,
    status: StatusCode,
    code: ErrorCode,
    message: &str,
) -> Response<ProxyBody> {
    ctx.set_error(code);
    plain_error(status, message)
}

fn upstream_read_failure(ctx: &RequestLogContext, err: BodyReadError) -> Response<ProxyBody> {
    let code = match err {
        BodyReadError::TooLarge { .. } => ErrorCode::UpstreamBodyTooLarge,
        BodyReadError::Io { .. } => ErrorCode::UpstreamBodyReadFailed,
    };
    plain_failure(
        ctx,
        StatusCode::BAD_GATEWAY,
        code,
        "failed reading upstream response",
    )
}

fn stream_raw_response(
    ctx: Arc<RequestLogContext>,
    resp: Response<Incoming>,
) -> Response<ProxyBody> {
    let (parts, body) = resp.into_parts();
    let mut builder = Response::builder().status(parts.status);
    if let Some(dst) = builder.headers_mut() {
        copy_response_headers(dst, &parts.headers);
    }
    let body_ctx = Arc::clone(&ctx);
    builder
        .body(
            body.map_err(move |e| {
                body_ctx.set_error(ErrorCode::UpstreamBodyReadFailed);
                std::io::Error::other(e)
            })
            .boxed(),
        )
        .unwrap_or_else(|_| {
            plain_failure(
                &ctx,
                StatusCode::BAD_GATEWAY,
                ErrorCode::UpstreamResponseBuildFailed,
                "response forward error",
            )
        })
}

fn bytes_response(
    ctx: &RequestLogContext,
    status: StatusCode,
    src_headers: &HeaderMap,
    body: Bytes,
    force_json: bool,
) -> Response<ProxyBody> {
    let mut builder = Response::builder().status(status);
    if let Some(dst) = builder.headers_mut() {
        copy_response_headers(dst, src_headers);
        if force_json {
            dst.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        }
        if let Ok(len) = HeaderValue::from_str(&body.len().to_string()) {
            dst.insert(CONTENT_LENGTH, len);
        }
    }
    builder.body(full_body(body)).unwrap_or_else(|_| {
        plain_failure(
            ctx,
            StatusCode::INTERNAL_SERVER_ERROR,
            ErrorCode::InternalError,
            "response build error",
        )
    })
}

pub fn plain_error(status: StatusCode, message: &str) -> Response<ProxyBody> {
    let body = Bytes::from(format!("{message}\n"));
    let mut builder = Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "text/plain; charset=utf-8");
    if let Ok(len) = HeaderValue::from_str(&body.len().to_string()) {
        builder = builder.header(CONTENT_LENGTH, len);
    }
    builder.body(full_body(body)).unwrap()
}

fn openai_error(status: StatusCode, message: &str) -> Response<ProxyBody> {
    let payload = serde_json::to_vec(&json!({
        "error": {
            "message": message,
            "type": "invalid_request_error",
        }
    }))
    .unwrap_or_else(|_| b"{}".to_vec());
    let len = payload.len().to_string();
    Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json")
        .header(CONTENT_LENGTH, len)
        .body(full_body(Bytes::from(payload)))
        .unwrap()
}

fn connection_header_tokens(headers: &HeaderMap) -> Vec<String> {
    headers
        .get_all(CONNECTION)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|s| s.split(','))
        .map(|part| part.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect()
}

fn is_hop_by_hop(name: &HeaderName, extra_conn_tokens: &[String]) -> bool {
    let lower = name.as_str();
    matches!(
        lower,
        "connection"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailer"
            | "transfer-encoding"
            | "upgrade"
    ) || extra_conn_tokens.iter().any(|t| t == lower)
}

fn copy_request_headers(
    dst: &mut HeaderMap,
    src: &HeaderMap,
    strip_encoding: bool,
    strip_accept_encoding: bool,
) {
    let extra = connection_header_tokens(src);
    for (name, val) in src {
        if is_hop_by_hop(name, &extra) || name == CONTENT_LENGTH || name == http::header::HOST {
            continue;
        }
        if strip_accept_encoding && name == ACCEPT_ENCODING {
            continue;
        }
        if strip_encoding && name == CONTENT_ENCODING {
            continue;
        }
        dst.append(name.clone(), val.clone());
    }
}

pub fn copy_response_headers(dst: &mut HeaderMap, src: &HeaderMap) {
    let extra = connection_header_tokens(src);
    for (name, val) in src {
        if is_hop_by_hop(name, &extra) {
            continue;
        }
        dst.append(name.clone(), val.clone());
    }
}

fn hex_lower(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

fn trim_ws(mut bytes: &[u8]) -> &[u8] {
    while let Some((&b, rest)) = bytes.split_first() {
        if b.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    while let Some((&b, rest)) = bytes.split_last() {
        if b.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    bytes
}

/// Parses human-readable durations (`500ms`, `30s`, `5m`, `1h`) or bare integer
/// seconds (`30`).
pub fn parse_duration(spec: &str) -> Result<Duration, String> {
    let s = spec.trim();
    if s.is_empty() {
        return Err("duration must not be empty".into());
    }
    if let Some(ms) = s.strip_suffix("ms") {
        let n: u64 = ms
            .parse()
            .map_err(|_| format!("invalid duration {spec:?}"))?;
        return Ok(Duration::from_millis(n));
    }
    if let Some(secs) = s.strip_suffix('s') {
        let n: u64 = secs
            .parse()
            .map_err(|_| format!("invalid duration {spec:?}"))?;
        return Ok(Duration::from_secs(n));
    }
    if let Some(mins) = s.strip_suffix('m') {
        let n: u64 = mins
            .parse()
            .map_err(|_| format!("invalid duration {spec:?}"))?;
        return Ok(Duration::from_secs(n.saturating_mul(60)));
    }
    if let Some(hours) = s.strip_suffix('h') {
        let n: u64 = hours
            .parse()
            .map_err(|_| format!("invalid duration {spec:?}"))?;
        return Ok(Duration::from_secs(n.saturating_mul(3600)));
    }
    let n: u64 = s
        .parse()
        .map_err(|_| format!("invalid duration {spec:?}"))?;
    Ok(Duration::from_secs(n))
}

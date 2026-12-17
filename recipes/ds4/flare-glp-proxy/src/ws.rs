// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

//! Stateful WebSocket proxy for `GET /v1/responses`.
//!
//! Performs the upstream RFC 6455 handshake before accepting the client's
//! upgrade so upstream HTTP rejections (such as `401 Unauthorized` or
//! `400 Bad Request`) relay verbatim rather than failing after a `101`.
//! `tokio-tungstenite` handles frame masking, continuation reassembly, and
//! control-frame handling on both sides while per-turn steering state tracks
//! each `response.create` frame.

use std::borrow::Cow;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use http::header::{
    CONNECTION, HOST, HeaderName, HeaderValue, SEC_WEBSOCKET_ACCEPT, SEC_WEBSOCKET_KEY,
    SEC_WEBSOCKET_PROTOCOL, SEC_WEBSOCKET_VERSION, UPGRADE,
};
use http::{HeaderMap, Method, Request, Response, StatusCode};
use hyper::body::Incoming;
use hyper_util::rt::TokioIo;
use tokio::net::TcpStream;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::handshake::client::generate_key;
use tokio_tungstenite::tungstenite::handshake::derive_accept_key;
use tokio_tungstenite::tungstenite::protocol::{Role, WebSocketConfig};
use tokio_tungstenite::{WebSocketStream, client_async_with_config};

use crate::json_rewrite::{rewrite_response_model, rewrite_ws_client_frame};
use crate::proxy::{
    Proxy, ProxyBody, copy_response_headers, full_body, plain_error,
};

const FORWARD_WS_HEADERS: &[&str] = &[
    "authorization",
    "x-api-key",
    "x-request-id",
    "sec-websocket-protocol",
    "origin",
    "user-agent",
];

pub fn is_websocket_upgrade(method: &Method, headers: &HeaderMap) -> bool {
    if method != Method::GET {
        return false;
    }
    header_contains_token(headers, CONNECTION, "upgrade")
        && header_contains_token(headers, UPGRADE, "websocket")
}

fn header_contains_token(headers: &HeaderMap, name: HeaderName, token: &str) -> bool {
    headers
        .get_all(name)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|s| s.split(','))
        .any(|part| part.trim().eq_ignore_ascii_case(token))
}

pub async fn handle_responses_websocket(
    proxy: Arc<Proxy>,
    req: Request<Incoming>,
) -> Response<ProxyBody> {
    let client_key = match req
        .headers()
        .get(SEC_WEBSOCKET_KEY)
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(k) => k.to_owned(),
        None => return plain_error(StatusCode::BAD_REQUEST, "missing Sec-WebSocket-Key"),
    };

    let upstream_addr = proxy.upstream_socket_addr();
    let up_stream = match tokio::time::timeout(
        Duration::from_secs(10),
        TcpStream::connect(&upstream_addr),
    )
    .await
    {
        Ok(Ok(stream)) => {
            let _ = stream.set_nodelay(true);
            stream
        }
        _ => {
            return plain_error(
                StatusCode::BAD_GATEWAY,
                "upstream websocket unavailable",
            );
        }
    };

    let path_and_query = req
        .uri()
        .path_and_query()
        .map(|pq| pq.as_str())
        .unwrap_or("/v1/responses");
    let ws_uri = format!("ws://{}{}", proxy.upstream_authority(), path_and_query);

    let mut ws_req_builder = Request::builder()
        .method(Method::GET)
        .uri(&ws_uri)
        .header(HOST, proxy.upstream_authority())
        .header(UPGRADE, "websocket")
        .header(CONNECTION, "Upgrade")
        .header(SEC_WEBSOCKET_KEY, generate_key())
        .header(
            SEC_WEBSOCKET_VERSION,
            req.headers()
                .get(SEC_WEBSOCKET_VERSION)
                .and_then(|v| v.to_str().ok())
                .filter(|s| !s.trim().is_empty())
                .unwrap_or("13"),
        );

    for &hdr_name in FORWARD_WS_HEADERS {
        let name = HeaderName::from_static(hdr_name);
        for val in req.headers().get_all(&name) {
            ws_req_builder = ws_req_builder.header(name.clone(), val.clone());
        }
    }

    let ws_req = match ws_req_builder.body(()) {
        Ok(r) => r,
        Err(_) => {
            return plain_error(
                StatusCode::BAD_REQUEST,
                "invalid websocket request headers",
            );
        }
    };

    let mut ws_cfg = WebSocketConfig::default();
    ws_cfg.max_message_size = Some(proxy.max_body_bytes());
    ws_cfg.max_frame_size = Some(proxy.max_body_bytes());

    let (up_ws, up_resp) = match client_async_with_config(ws_req, up_stream, Some(ws_cfg)).await {
        Ok(pair) => pair,
        Err(tokio_tungstenite::tungstenite::Error::Http(resp)) => {
            // Relay upstream handshake rejection (for example 401/400) verbatim.
            let status = resp.status();
            let headers = resp.headers().clone();
            let body = resp.into_body().unwrap_or_default();
            let mut out = Response::builder().status(status);
            if let Some(out_headers) = out.headers_mut() {
                copy_response_headers(out_headers, &headers);
                if let Ok(len) = HeaderValue::from_str(&body.len().to_string()) {
                    out_headers.insert(http::header::CONTENT_LENGTH, len);
                }
            }
            return out
                .body(full_body(Bytes::from(body)))
                .unwrap_or_else(|_| plain_error(StatusCode::BAD_GATEWAY, "response build error"));
        }
        Err(_) => {
            return plain_error(
                StatusCode::BAD_GATEWAY,
                "upstream websocket handshake failed",
            );
        }
    };

    let accept_key = derive_accept_key(client_key.as_bytes());
    let negotiated_proto = up_resp.headers().get(SEC_WEBSOCKET_PROTOCOL).cloned();

    let on_upgrade = hyper::upgrade::on(req);
    let proxy_clone = Arc::clone(&proxy);
    tokio::spawn(async move {
        let Ok(upgraded) = on_upgrade.await else {
            return;
        };
        let client_ws =
            WebSocketStream::from_raw_socket(TokioIo::new(upgraded), Role::Server, Some(ws_cfg))
                .await;
        bridge_websockets(proxy_clone, client_ws, up_ws).await;
    });

    let mut resp_builder = Response::builder()
        .status(StatusCode::SWITCHING_PROTOCOLS)
        .header(UPGRADE, "websocket")
        .header(CONNECTION, "Upgrade")
        .header(SEC_WEBSOCKET_ACCEPT, accept_key);
    if let Some(proto) = negotiated_proto {
        resp_builder = resp_builder.header(SEC_WEBSOCKET_PROTOCOL, proto);
    }
    resp_builder
        .body(full_body(Bytes::new()))
        .unwrap_or_else(|_| plain_error(StatusCode::INTERNAL_SERVER_ERROR, "upgrade response error"))
}

async fn bridge_websockets(
    proxy: Arc<Proxy>,
    client_ws: WebSocketStream<TokioIo<hyper::upgrade::Upgraded>>,
    up_ws: WebSocketStream<TcpStream>,
) {
    let (mut client_tx, mut client_rx) = client_ws.split();
    let (mut up_tx, mut up_rx) = up_ws.split();
    let active_steered = Arc::new(AtomicBool::new(false));

    let c2u_steered = Arc::clone(&active_steered);
    let c2u_proxy = Arc::clone(&proxy);
    let c2u = async move {
        while let Some(item) = client_rx.next().await {
            let msg = match item {
                Ok(m) => m,
                Err(_) => break,
            };
            match msg {
                Message::Text(text) => {
                    let (rewritten, is_create, steered) = rewrite_ws_client_frame(
                        text.as_bytes(),
                        c2u_proxy.primary_model(),
                        c2u_proxy.steered_model(),
                        c2u_proxy.param_name(),
                        c2u_proxy.steered_alpha(),
                        c2u_proxy.allow_alpha_override(),
                    );
                    if is_create {
                        c2u_steered.store(steered, Ordering::Release);
                    }
                    let out_msg = match rewritten {
                        Cow::Borrowed(_) => Message::Text(text),
                        Cow::Owned(bytes) => match String::from_utf8(bytes) {
                            Ok(s) => Message::Text(s.into()),
                            Err(_) => break,
                        },
                    };
                    if up_tx.send(out_msg).await.is_err() {
                        break;
                    }
                }
                Message::Binary(bin) => {
                    if up_tx.send(Message::Binary(bin)).await.is_err() {
                        break;
                    }
                }
                // tokio-tungstenite automatically replies with Pong on incoming
                // Ping frames per RFC 6455; forwarding Ping upstream would emit
                // a duplicate Pong when upstream replies.
                Message::Ping(_) | Message::Pong(_) | Message::Frame(_) => {}
                Message::Close(frame) => {
                    let _ = up_tx.send(Message::Close(frame)).await;
                    break;
                }
            }
        }
    };

    let u2c_steered = Arc::clone(&active_steered);
    let u2c_proxy = Arc::clone(&proxy);
    let u2c = async move {
        while let Some(item) = up_rx.next().await {
            let msg = match item {
                Ok(m) => m,
                Err(_) => break,
            };
            match msg {
                Message::Text(text) => {
                    let out_msg = if u2c_steered.load(Ordering::Acquire) {
                        match rewrite_response_model(
                            text.as_bytes(),
                            u2c_proxy.primary_model(),
                            u2c_proxy.steered_model(),
                        ) {
                            Cow::Borrowed(_) => Message::Text(text),
                            Cow::Owned(bytes) => match String::from_utf8(bytes) {
                                Ok(s) => Message::Text(s.into()),
                                Err(_) => break,
                            },
                        }
                    } else {
                        Message::Text(text)
                    };
                    if client_tx.send(out_msg).await.is_err() {
                        break;
                    }
                }
                Message::Binary(bin) => {
                    if client_tx.send(Message::Binary(bin)).await.is_err() {
                        break;
                    }
                }
                Message::Ping(_) | Message::Pong(_) | Message::Frame(_) => {}
                Message::Close(frame) => {
                    let _ = client_tx.send(Message::Close(frame)).await;
                    break;
                }
            }
        }
    };

    tokio::select! {
        _ = c2u => {}
        _ = u2c => {}
    }
}

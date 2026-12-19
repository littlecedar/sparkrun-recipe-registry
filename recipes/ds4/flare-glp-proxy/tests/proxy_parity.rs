// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

use std::io::Write;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use http::header::{
    AUTHORIZATION, CONNECTION, CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE, HeaderMap,
    SEC_WEBSOCKET_ACCEPT, SEC_WEBSOCKET_KEY, UPGRADE,
};
use http::{Method, Request, Response, StatusCode};
use http_body_util::{BodyExt, Full};
use hyper::body::Incoming;
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::{TokioExecutor, TokioIo};
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::task::JoinHandle;
use tokio_tungstenite::WebSocketStream;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::handshake::derive_accept_key;
use tokio_tungstenite::tungstenite::protocol::Role;

use flare_glp_proxy::json_rewrite::rewrite_request_body;
use flare_glp_proxy::proxy::{ProxyBody, full_body};
use flare_glp_proxy::ws::is_websocket_upgrade;
use flare_glp_proxy::{Config, Proxy};

const TEST_PRIMARY: &str = "deepseek-ai/DeepSeek-V4.1-Flash-1214";
const TEST_STEERED: &str = "deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless";

#[derive(Debug, Clone)]
struct RecordedReq {
    path: String,
    headers: HeaderMap,
    body: Vec<u8>,
}

struct MockHelios {
    include_steering: bool,
    steering_range_max: f64,
    required_api_key: Option<String>,
    requests: Mutex<Vec<RecordedReq>>,
    ws_frames: Mutex<Vec<Vec<u8>>>,
}

impl MockHelios {
    fn new(include_steering: bool, steering_range_max: f64, required_api_key: Option<&str>) -> Arc<Self> {
        Arc::new(Self {
            include_steering,
            steering_range_max,
            required_api_key: required_api_key.map(str::to_owned),
            requests: Mutex::new(Vec::new()),
            ws_frames: Mutex::new(Vec::new()),
        })
    }

    fn record(&self, path: &str, headers: &HeaderMap, body: &[u8]) {
        self.requests.lock().unwrap().push(RecordedReq {
            path: path.to_owned(),
            headers: headers.clone(),
            body: body.to_vec(),
        });
    }

    fn last(&self) -> RecordedReq {
        self.requests.lock().unwrap().last().cloned().unwrap()
    }

    fn card(&self) -> Value {
        let mut params = Vec::new();
        if self.include_steering {
            let max_val = if self.steering_range_max == 0.0 {
                4.0
            } else {
                self.steering_range_max
            };
            params.push(json!({
                "name": "steering_scale",
                "default": 0.0,
                "range": { "min": 0.0, "max": max_val }
            }));
        }
        json!({
            "id": TEST_PRIMARY,
            "object": "model",
            "owned_by": "local",
            "max_model_len": 1048576,
            "flare": {
                "vocab_size": 129280,
                "max_concurrency": 32,
                "core_parameters": params,
            }
        })
    }

    async fn handle(self: Arc<Self>, req: Request<Incoming>) -> Response<ProxyBody> {
        let path = req.uri().path().to_owned();
        let method = req.method().clone();
        let headers = req.headers().clone();

        if let Some(ref key) = self.required_api_key
            && path != "/health"
            && path != "/metrics"
        {
            let auth_ok = headers
                .get(AUTHORIZATION)
                .and_then(|v| v.to_str().ok())
                .map(|v| v == format!("Bearer {key}"))
                .unwrap_or(false)
                || headers
                    .get("x-api-key")
                    .and_then(|v| v.to_str().ok())
                    .map(|v| v == key)
                    .unwrap_or(false);
            if !auth_ok {
                return json_resp(
                    StatusCode::UNAUTHORIZED,
                    json!({"error":{"type":"authentication_error","message":"unauthorized"}}),
                );
            }
        }

        match (method, path.as_str()) {
            (Method::GET, "/health") => json_resp(StatusCode::OK, json!({"status": "ok"})),
            (Method::GET, "/metrics") => Response::builder()
                .status(StatusCode::OK)
                .header(CONTENT_TYPE, "text/plain")
                .body(full_body(Bytes::from_static(b"flare_requests_total 7\n")))
                .unwrap(),
            (Method::GET, "/v1/models") => json_resp(
                StatusCode::OK,
                json!({
                    "object": "list",
                    "data": [self.card()],
                }),
            ),
            (Method::GET, p) if p.starts_with("/v1/models/") => {
                let name = p.strip_prefix("/v1/models/").unwrap();
                if name == TEST_PRIMARY {
                    json_resp(StatusCode::OK, self.card())
                } else {
                    json_resp(
                        StatusCode::NOT_FOUND,
                        json!({"error": {"code": "model_not_found"}}),
                    )
                }
            }
            (Method::GET, "/v1/model/info" | "/model/info") => json_resp(
                StatusCode::OK,
                json!({
                    "data": [{
                        "model_name": TEST_PRIMARY,
                        "model_info": {"mode": "chat"}
                    }]
                }),
            ),
            (Method::GET, "/api/tags") => json_resp(
                StatusCode::OK,
                json!({
                    "models": [{
                        "name": TEST_PRIMARY,
                        "model": TEST_PRIMARY,
                        "digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                    }]
                }),
            ),
            (Method::POST, "/api/show") => {
                let body = req.into_body().collect().await.unwrap().to_bytes();
                self.record(&path, &headers, &body);
                let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
                if parsed["model"] == TEST_PRIMARY {
                    json_resp(
                        StatusCode::OK,
                        json!({
                            "details": {"format": "flare"},
                            "model_info": {"general.name": TEST_PRIMARY}
                        }),
                    )
                } else {
                    json_resp(StatusCode::NOT_FOUND, json!({"error": "model not found"}))
                }
            }
            (Method::POST, "/tokenize") => {
                let body = req.into_body().collect().await.unwrap().to_bytes();
                self.record(&path, &headers, &body);
                let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
                if parsed.get("core_parameters").is_some() {
                    return json_resp(
                        StatusCode::BAD_REQUEST,
                        json!({"error": {"message": "unsupported prompt field: core_parameters"}}),
                    );
                }
                if parsed["model"] != TEST_PRIMARY {
                    return json_resp(
                        StatusCode::NOT_FOUND,
                        json!({"error": {"code": "model_not_found"}}),
                    );
                }
                json_resp(
                    StatusCode::OK,
                    json!({"count": 3, "max_model_len": 1048576, "tokens": [1, 2, 3], "token_strs": null}),
                )
            }
            (Method::POST, "/v1/messages/count_tokens") => {
                let body = req.into_body().collect().await.unwrap().to_bytes();
                self.record(&path, &headers, &body);
                json_resp(StatusCode::OK, json!({"input_tokens": 42}))
            }
            (Method::POST, "/v1/tokenize") => {
                let body = req.into_body().collect().await.unwrap().to_bytes();
                self.record(&path, &headers, &body);
                Response::builder()
                    .status(StatusCode::NOT_FOUND)
                    .body(full_body(Bytes::from_static(b"not found")))
                    .unwrap()
            }
            (Method::GET, "/v1/responses") => {
                if !is_websocket_upgrade(&Method::GET, &headers) {
                    return json_resp(
                        StatusCode::BAD_REQUEST,
                        json!({"error": {"message": "WebSocket upgrade required"}}),
                    );
                }
                let key = headers
                    .get(SEC_WEBSOCKET_KEY)
                    .unwrap()
                    .to_str()
                    .unwrap()
                    .to_owned();
                let accept = derive_accept_key(key.as_bytes());
                let on_upgrade = hyper::upgrade::on(req);
                let mock = Arc::clone(&self);
                tokio::spawn(async move {
                    let Ok(upgraded) = on_upgrade.await else {
                        return;
                    };
                    let mut ws =
                        WebSocketStream::from_raw_socket(TokioIo::new(upgraded), Role::Server, None)
                            .await;
                    let mut turn = 0usize;
                    while let Some(Ok(msg)) = ws.next().await {
                        match msg {
                            Message::Text(text) => {
                                mock.ws_frames
                                    .lock()
                                    .unwrap()
                                    .push(text.as_bytes().to_vec());
                                let ev: Value =
                                    serde_json::from_str(&text).unwrap_or(Value::Null);
                                if ev["type"] == "response.create" {
                                    turn += 1;
                                    let id = format!("resp_{turn}");
                                    let _ = ws
                                        .send(Message::Text(
                                            json!({
                                                "type": "response.created",
                                                "sequence_number": 0,
                                                "response": {
                                                    "id": id,
                                                    "object": "response",
                                                    "model": TEST_PRIMARY,
                                                    "status": "in_progress"
                                                }
                                            })
                                            .to_string()
                                            .into(),
                                        ))
                                        .await;
                                    let _ = ws
                                        .send(Message::Text(
                                            json!({
                                                "type": "response.output_text.delta",
                                                "sequence_number": 1,
                                                "delta": "chunk"
                                            })
                                            .to_string()
                                            .into(),
                                        ))
                                        .await;
                                    let _ = ws
                                        .send(Message::Text(
                                            json!({
                                                "type": "response.completed",
                                                "sequence_number": 2,
                                                "response": {
                                                    "id": format!("resp_{turn}"),
                                                    "object": "response",
                                                    "model": TEST_PRIMARY,
                                                    "status": "completed"
                                                }
                                            })
                                            .to_string()
                                            .into(),
                                        ))
                                        .await;
                                }
                            }
                            Message::Close(_) => {
                                let _ = ws.send(Message::Close(None)).await;
                                break;
                            }
                            _ => {}
                        }
                    }
                });
                Response::builder()
                    .status(StatusCode::SWITCHING_PROTOCOLS)
                    .header(UPGRADE, "websocket")
                    .header(CONNECTION, "Upgrade")
                    .header(SEC_WEBSOCKET_ACCEPT, accept)
                    .body(full_body(Bytes::new()))
                    .unwrap()
            }
            (
                Method::POST,
                "/v1/chat/completions" | "/v1/completions" | "/v1/responses" | "/v1/messages",
            ) => {
                let body = req.into_body().collect().await.unwrap().to_bytes();
                self.record(&path, &headers, &body);
                let parsed: Value = match serde_json::from_slice(&body) {
                    Ok(v) => v,
                    Err(_) => {
                        return json_resp(
                            StatusCode::BAD_REQUEST,
                            json!({"error": {"message": "invalid json"}}),
                        );
                    }
                };
                if let Some(cp) = parsed.get("core_parameters")
                    && !cp.is_null()
                    && !cp.is_object()
                {
                    return json_resp(
                        StatusCode::BAD_REQUEST,
                        json!({"error": {"message": "core_parameters must be a JSON object"}}),
                    );
                }
                let stream = parsed["stream"].as_bool().unwrap_or(false);
                generation_response(&path, stream)
            }
            _ => Response::builder()
                .status(StatusCode::NOT_FOUND)
                .body(full_body(Bytes::from_static(b"not found")))
                .unwrap(),
        }
    }
}

fn json_resp(status: StatusCode, val: Value) -> Response<ProxyBody> {
    let bytes = serde_json::to_vec(&val).unwrap();
    Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json")
        .header(CONTENT_LENGTH, bytes.len().to_string())
        .body(full_body(Bytes::from(bytes)))
        .unwrap()
}

fn generation_response(path: &str, stream: bool) -> Response<ProxyBody> {
    if stream {
        let sse = match path {
            "/v1/chat/completions" => format!(
                "data: {{\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"model\":\"{TEST_PRIMARY}\",\"choices\":[{{\"index\":0,\"delta\":{{\"role\":\"assistant\",\"content\":\"hi \"}},\"finish_reason\":null}}]}}\n\n\
                 data: {{\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"model\":\"{TEST_PRIMARY}\",\"choices\":[{{\"index\":0,\"delta\":{{\"content\":\"{{\\\"model\\\":\\\"{TEST_PRIMARY}\\\"}}\"}},\"finish_reason\":\"stop\"}}]}}\n\n\
                 data: [DONE]\n\n"
            ),
            "/v1/completions" => format!(
                "data: {{\"id\":\"cmpl-1\",\"object\":\"text_completion\",\"model\":\"{TEST_PRIMARY}\",\"choices\":[{{\"index\":0,\"text\":\"ok\",\"finish_reason\":\"stop\"}}]}}\n\n\
                 data: [DONE]\n\n"
            ),
            "/v1/messages" => format!(
                "event: message_start\ndata: {{\"type\":\"message_start\",\"message\":{{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"{TEST_PRIMARY}\",\"content\":[]}}}}\n\n\
                 event: content_block_delta\ndata: {{\"type\":\"content_block_delta\",\"index\":0,\"delta\":{{\"type\":\"text_delta\",\"text\":\"hello\"}}}}\n\n\
                 event: message_stop\ndata: {{\"type\":\"message_stop\"}}\n\n"
            ),
            "/v1/responses" => format!(
                "event: response.created\ndata: {{\"type\":\"response.created\",\"sequence_number\":0,\"response\":{{\"id\":\"resp_1\",\"object\":\"response\",\"model\":\"{TEST_PRIMARY}\",\"status\":\"in_progress\"}}}}\n\n\
                 event: response.output_text.delta\ndata: {{\"type\":\"response.output_text.delta\",\"sequence_number\":1,\"delta\":\"hello\"}}\n\n\
                 event: response.completed\ndata: {{\"type\":\"response.completed\",\"sequence_number\":2,\"response\":{{\"id\":\"resp_1\",\"object\":\"response\",\"model\":\"{TEST_PRIMARY}\",\"status\":\"completed\"}}}}\n\n"
            ),
            _ => unreachable!(),
        };
        return Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "text/event-stream")
            .body(full_body(Bytes::from(sse)))
            .unwrap();
    }

    let doc = match path {
        "/v1/chat/completions" => json!({
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "model": TEST_PRIMARY,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": format!("literal {{\"model\":\"{TEST_PRIMARY}\"}}")
                }
            }]
        }),
        "/v1/completions" => json!({
            "id": "cmpl-1",
            "object": "text_completion",
            "model": TEST_PRIMARY
        }),
        "/v1/messages" => json!({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": TEST_PRIMARY
        }),
        "/v1/responses" => json!({
            "id": "resp_1",
            "object": "response",
            "model": TEST_PRIMARY,
            "status": "completed"
        }),
        _ => unreachable!(),
    };
    json_resp(StatusCode::OK, doc)
}

struct TestStack {
    proxy: Arc<Proxy>,
    proxy_addr: SocketAddr,
    _mock_task: JoinHandle<()>,
    _proxy_task: JoinHandle<()>,
}

impl TestStack {
    fn base_url(&self) -> String {
        format!("http://{}", self.proxy_addr)
    }
}

async fn start_test_stack(
    mock: Arc<MockHelios>,
    allow_override: bool,
    max_body_bytes: usize,
) -> TestStack {
    let mock_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mock_addr = mock_listener.local_addr().unwrap();
    let mock_for_srv = Arc::clone(&mock);
    let mock_task = tokio::spawn(async move {
        loop {
            let Ok((stream, _)) = mock_listener.accept().await else {
                break;
            };
            let mock = Arc::clone(&mock_for_srv);
            tokio::spawn(async move {
                let svc = service_fn(move |req| {
                    let mock = Arc::clone(&mock);
                    async move { Ok::<_, std::convert::Infallible>(mock.handle(req).await) }
                });
                let _ = http1::Builder::new()
                    .serve_connection(TokioIo::new(stream), svc)
                    .with_upgrades()
                    .await;
            });
        }
    });

    let proxy = Arc::new(
        Proxy::new(Config {
            upstream: format!("http://{mock_addr}"),
            primary_model: TEST_PRIMARY.into(),
            steered_model: TEST_STEERED.into(),
            param_name: "steering_scale".into(),
            steered_alpha: 1.0,
            allow_alpha_override: allow_override,
            max_body_bytes,
            startup_api_key: mock.required_api_key.clone(),
        })
        .unwrap(),
    );

    let proxy_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let proxy_addr = proxy_listener.local_addr().unwrap();
    let proxy_for_srv = Arc::clone(&proxy);
    let proxy_task = tokio::spawn(async move {
        loop {
            let Ok((stream, _)) = proxy_listener.accept().await else {
                break;
            };
            let proxy = Arc::clone(&proxy_for_srv);
            tokio::spawn(async move {
                let svc = service_fn(move |req| {
                    let proxy = Arc::clone(&proxy);
                    async move { Ok::<_, std::convert::Infallible>(proxy.handle(req).await) }
                });
                let _ = http1::Builder::new()
                    .serve_connection(TokioIo::new(stream), svc)
                    .with_upgrades()
                    .await;
            });
        }
    });

    TestStack {
        proxy,
        proxy_addr,
        _mock_task: mock_task,
        _proxy_task: proxy_task,
    }
}

fn http_client() -> Client<HttpConnector, Full<Bytes>> {
    Client::builder(TokioExecutor::new()).build(HttpConnector::new())
}

async fn send_req(
    client: &Client<HttpConnector, Full<Bytes>>,
    req: Request<Full<Bytes>>,
) -> (StatusCode, HeaderMap, Bytes) {
    let resp = client.request(req).await.unwrap();
    let status = resp.status();
    let headers = resp.headers().clone();
    let body = resp.into_body().collect().await.unwrap().to_bytes();
    (status, headers, body)
}

async fn post_json(
    client: &Client<HttpConnector, Full<Bytes>>,
    url: String,
    body: &str,
) -> (StatusCode, HeaderMap, Bytes) {
    send_req(
        client,
        Request::builder()
            .method(Method::POST)
            .uri(url)
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from(body.to_owned())))
            .unwrap(),
    )
    .await
}

fn has_key_recursive(value: &Value, key: &str) -> bool {
    match value {
        Value::Object(map) => {
            map.contains_key(key) || map.values().any(|v| has_key_recursive(v, key))
        }
        Value::Array(items) => items.iter().any(|v| has_key_recursive(v, key)),
        _ => false,
    }
}

#[tokio::test]
async fn test_verify_upstream_steering_fail_closed() {
    // 1. Accepts GLP core with Bearer auth.
    let mock = MockHelios::new(true, 4.0, Some("secret-key"));
    let stack = start_test_stack(mock, true, 0).await;
    stack
        .proxy
        .verify_upstream_steering(Duration::from_secs(2))
        .await
        .expect("GLP core verification should succeed");

    // 2. Refuses stock core without steering_scale.
    let mock_no_glp = MockHelios::new(false, 4.0, None);
    let stack_no_glp = start_test_stack(mock_no_glp, true, 0).await;
    let err = stack_no_glp
        .proxy
        .verify_upstream_steering(Duration::from_secs(2))
        .await
        .unwrap_err();
    assert!(
        err.to_string().contains("does not declare core parameter"),
        "unexpected error: {err}"
    );

    // 3. Refuses steered alpha above upstream max.
    let mock_low_max = MockHelios::new(true, 0.5, None);
    let stack_low_max = start_test_stack(mock_low_max, true, 0).await;
    let err = stack_low_max
        .proxy
        .verify_upstream_steering(Duration::from_secs(2))
        .await
        .unwrap_err();
    assert!(
        err.to_string().contains("outside upstream core parameter"),
        "unexpected error: {err}"
    );
}

#[tokio::test]
async fn test_discovery_endpoints() {
    let mock = MockHelios::new(true, 4.0, Some("tok-1"));
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    // Unauthenticated /v1/models relays 401.
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/v1/models"))
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::UNAUTHORIZED);

    // Authenticated /v1/models returns both primary (default 0.0) and steered (default 1.0).
    let (status, _, body) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/v1/models"))
            .header(AUTHORIZATION, "Bearer tok-1")
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let list: Value = serde_json::from_slice(&body).unwrap();
    let data = list["data"].as_array().unwrap();
    assert_eq!(data.len(), 2);
    assert_eq!(data[0]["id"], TEST_PRIMARY);
    assert_eq!(data[1]["id"], TEST_STEERED);
    assert_eq!(data[0]["flare"]["core_parameters"][0]["default"], 0.0);
    assert_eq!(data[1]["flare"]["core_parameters"][0]["default"], 1.0);

    // GET /v1/models/{*model} with raw slash and %2F percent encoding.
    for path in [
        format!("/v1/models/{TEST_STEERED}"),
        "/v1/models/deepseek-ai%2FDeepSeek-V4.1-Flash-1214-Weightless".to_owned(),
    ] {
        let (st, _, b) = send_req(
            &client,
            Request::builder()
                .method(Method::GET)
                .uri(format!("{base}{path}"))
                .header(AUTHORIZATION, "Bearer tok-1")
                .body(Full::new(Bytes::new()))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        let card: Value = serde_json::from_slice(&b).unwrap();
        assert_eq!(card["id"], TEST_STEERED);
    }

    // Unknown model passes through to 404.
    let (st, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/v1/models/nonexistent"))
            .header(AUTHORIZATION, "Bearer tok-1")
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::NOT_FOUND);

    // GET /v1/model/info and /model/info both include steered entry.
    for path in ["/v1/model/info", "/model/info"] {
        let (st, _, b) = send_req(
            &client,
            Request::builder()
                .method(Method::GET)
                .uri(format!("{base}{path}"))
                .header(AUTHORIZATION, "Bearer tok-1")
                .body(Full::new(Bytes::new()))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        let info: Value = serde_json::from_slice(&b).unwrap();
        assert_eq!(info["data"].as_array().unwrap().len(), 2);
        assert_eq!(info["data"][1]["model_name"], TEST_STEERED);
    }

    // GET /api/tags returns distinct digests.
    let (st, _, b) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/api/tags"))
            .header(AUTHORIZATION, "Bearer tok-1")
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let tags: Value = serde_json::from_slice(&b).unwrap();
    let models = tags["models"].as_array().unwrap();
    assert_eq!(models.len(), 2);
    assert_eq!(models[1]["name"], TEST_STEERED);
    assert_ne!(models[0]["digest"], models[1]["digest"]);

    // POST /api/show rewrites request model and general.name response.
    let (st, _, b) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/api/show"))
            .header(AUTHORIZATION, "Bearer tok-1")
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from(
                json!({"model": TEST_STEERED}).to_string(),
            )))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let show: Value = serde_json::from_slice(&b).unwrap();
    assert_eq!(show["model_info"]["general.name"], TEST_STEERED);
}

#[tokio::test]
async fn test_tokenize_and_count_tokens() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    // POST /tokenize rewrites model and NEVER injects core_parameters.
    let (st, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/tokenize"))
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from(
                json!({"model": TEST_STEERED, "prompt": "hello"}).to_string(),
            )))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let sent = String::from_utf8(mock.last().body).unwrap();
    assert!(!sent.contains("core_parameters"), "unexpected injection: {sent}");

    // POST /v1/messages/count_tokens rewrites model without core_parameters.
    let (st, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/messages/count_tokens"))
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from(
                json!({"model": TEST_STEERED, "messages": [{"role": "user", "content": "hi"}]})
                    .to_string(),
            )))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let sent = String::from_utf8(mock.last().body).unwrap();
    assert!(!sent.contains("core_parameters"), "unexpected injection: {sent}");
}

#[tokio::test]
async fn test_generation_non_streaming_and_strict_tool_preservation() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    let strict_tool = r#"{"type":"function","function":{"name":"run","strict":true,"parameters":{"type":"object","properties":{"z":{"type":"string"},"a":{"type":"integer"}},"required":["z","a"]}}}"#;

    // 1. Unsteered request passes through verbatim.
    let unsteered_req = format!(
        r#"{{"model":"{TEST_PRIMARY}","messages":[{{"role":"user","content":"hi"}}],"tools":[{strict_tool}]}}"#
    );
    let (st, _, body) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions"))
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from(unsteered_req.clone())))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(mock.last().body, unsteered_req.as_bytes());
    let resp: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(resp["model"], TEST_PRIMARY);

    // 2. Steered requests across all four protocols.
    let cases = [
        (
            "/v1/chat/completions",
            format!(
                r#"{{"model":"{TEST_STEERED}","messages":[{{"role":"user","content":"hi"}}],"tools":[{strict_tool}]}}"#
            ),
        ),
        (
            "/v1/completions",
            format!(r#"{{"model":"{TEST_STEERED}","prompt":"hi"}}"#),
        ),
        (
            "/v1/messages",
            format!(
                r#"{{"model":"{TEST_STEERED}","max_tokens":16,"messages":[{{"role":"user","content":"hi"}}]}}"#
            ),
        ),
        (
            "/v1/responses",
            format!(r#"{{"model":"{TEST_STEERED}","input":"hi"}}"#),
        ),
    ];

    for (path, payload) in cases {
        let (st, _, body) = send_req(
            &client,
            Request::builder()
                .method(Method::POST)
                .uri(format!("{base}{path}"))
                .header(CONTENT_TYPE, "application/json")
                .body(Full::new(Bytes::from(payload)))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::OK, "path {path}");
        let last = mock.last();
        assert_eq!(last.path, path);
        let sent_str = String::from_utf8(last.body.clone()).unwrap();
        let sent: Value = serde_json::from_slice(&last.body).unwrap();
        assert_eq!(sent["model"], TEST_PRIMARY);
        assert_eq!(sent["core_parameters"]["steering_scale"], 1.0);
        if path == "/v1/chat/completions" {
            assert!(
                sent_str.contains(strict_tool),
                "strict tool fragment altered: {sent_str}"
            );
        }
        let resp: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(resp["model"], TEST_STEERED);
        if path == "/v1/chat/completions" {
            let content = resp["choices"][0]["message"]["content"].as_str().unwrap();
            assert!(
                content.contains(TEST_PRIMARY),
                "assistant content unexpectedly rewritten: {content}"
            );
        }
    }
}

#[tokio::test]
async fn test_chat_thinking_alias_normalization_and_scope() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    // 1. Primary Chat: top-level thinking remaps without injection or response alias.
    let primary_body = format!(
        r#"{{"model":"{TEST_PRIMARY}","thinking":false,"messages":[{{"role":"user","content":"hi"}}]}}"#
    );
    let (st, _, body) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &primary_body,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
    assert_eq!(sent["model"], TEST_PRIMARY);
    assert_eq!(sent["enable_thinking"], false);
    assert!(sent.get("core_parameters").is_none());
    assert!(!has_key_recursive(&sent, "thinking"));
    let resp: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(resp["model"], TEST_PRIMARY);

    // 2. Steered Chat: nested thinking remaps while model/core injection and response alias remain.
    let steered_body = format!(
        r#"{{"model":"{TEST_STEERED}","chat_template_kwargs":{{"thinking":true,"other":1}},"messages":[]}}"#
    );
    let (st, _, body) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &steered_body,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
    assert_eq!(sent["model"], TEST_PRIMARY);
    assert_eq!(sent["core_parameters"]["steering_scale"], 1.0);
    assert_eq!(sent["chat_template_kwargs"]["enable_thinking"], true);
    assert_eq!(sent["chat_template_kwargs"]["other"], 1);
    assert!(!has_key_recursive(&sent, "thinking"));
    let resp: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(resp["model"], TEST_STEERED);

    // 3. enable_thinking wins across levels and removes every thinking key.
    let conflict_body = format!(
        r#"{{"model":"{TEST_PRIMARY}","enable_thinking":false,"thinking":true,"chat_template_kwargs":{{"thinking":"yes","keep":1}}}}"#
    );
    let (st, _, _) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &conflict_body,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
    assert_eq!(sent["enable_thinking"], false);
    assert_eq!(sent["chat_template_kwargs"]["keep"], 1);
    assert!(!has_key_recursive(&sent, "thinking"));

    // 4. Both levels remap when no enable_thinking exists; nested still wins.
    let nested_body = format!(
        r#"{{"model":"{TEST_PRIMARY}","thinking":true,"chat_template_kwargs":{{"thinking":false}}}}"#
    );
    let (st, _, _) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &nested_body,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
    assert_eq!(sent["enable_thinking"], true);
    assert_eq!(sent["chat_template_kwargs"]["enable_thinking"], false);
    assert!(!has_key_recursive(&sent, "thinking"));

    // 5. Streaming uses the same rewrite and preserves response model behavior.
    for (model, expected_response_model, expect_core) in [
        (TEST_PRIMARY, TEST_PRIMARY, false),
        (TEST_STEERED, TEST_STEERED, true),
    ] {
        let payload = format!(
            r#"{{"model":"{model}","stream":true,"thinking":true,"messages":[]}}"#
        );
        let (st, _, body) = post_json(&client, format!("{base}/v1/chat/completions"), &payload).await;
        assert_eq!(st, StatusCode::OK);
        let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
        assert_eq!(sent["model"], TEST_PRIMARY);
        assert_eq!(sent["enable_thinking"], true);
        assert!(!has_key_recursive(&sent, "thinking"));
        if expect_core {
            assert_eq!(sent["core_parameters"]["steering_scale"], 1.0);
        } else {
            assert!(sent.get("core_parameters").is_none());
        }
        let text = String::from_utf8(body.to_vec()).unwrap();
        assert!(
            text.contains(&format!(r#""model":"{expected_response_model}""#)),
            "streaming model missing for {model}:\n{text}"
        );
        if model == TEST_STEERED {
            assert!(
                text.contains(&format!(r#"\"model\":\"{TEST_PRIMARY}\""#)),
                "streaming content string was corrupted:\n{text}"
            );
        }
    }

    // 6. Non-Chat paths keep thinking fields untouched.
    let msg_body = format!(
        r#"{{"model":"{TEST_PRIMARY}","max_tokens":16,"thinking":{{"type":"disabled"}},"chat_template_kwargs":{{"thinking":true}},"messages":[{{"role":"user","content":"hi"}}]}}"#
    );
    let (st, _, _) = post_json(&client, format!("{base}/v1/messages"), &msg_body).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(mock.last().body, msg_body.as_bytes());

    let resp_body = format!(
        r#"{{"model":"{TEST_PRIMARY}","thinking":true,"chat_template_kwargs":{{"thinking":false}},"input":"hi"}}"#
    );
    let (st, _, _) = post_json(&client, format!("{base}/v1/responses"), &resp_body).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(mock.last().body, resp_body.as_bytes());

    let comp_body = format!(r#"{{"model":"{TEST_PRIMARY}","thinking":true}}"#);
    let (st, _, _) = post_json(&client, format!("{base}/v1/completions"), &comp_body).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(mock.last().body, comp_body.as_bytes());

    let tok_body = format!(
        r#"{{"model":"{TEST_STEERED}","thinking":true,"chat_template_kwargs":{{"thinking":false}}}}"#
    );
    let (st, _, _) = post_json(&client, format!("{base}/tokenize"), &tok_body).await;
    assert_eq!(st, StatusCode::OK);
    let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
    assert_eq!(sent["model"], TEST_PRIMARY);
    assert!(sent.get("core_parameters").is_none());
    assert_eq!(sent["thinking"], true);
    assert_eq!(sent["chat_template_kwargs"]["thinking"], false);
    assert!(!sent.to_string().contains("enable_thinking"));

    let count_body = format!(
        r#"{{"model":"{TEST_PRIMARY}","thinking":true,"messages":[{{"role":"user","content":"hi"}}]}}"#
    );
    let (st, _, _) = post_json(
        &client,
        format!("{base}/v1/messages/count_tokens"),
        &count_body,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(mock.last().body, count_body.as_bytes());

    let v1_tok_body = format!(r#"{{"model":"{TEST_PRIMARY}","thinking":true}}"#);
    let (st, _, _) = post_json(&client, format!("{base}/v1/tokenize"), &v1_tok_body).await;
    assert_eq!(st, StatusCode::NOT_FOUND);
    assert_eq!(mock.last().path, "/v1/tokenize");
    assert_eq!(mock.last().body, v1_tok_body.as_bytes());
}

#[tokio::test]
async fn test_generation_sse_streaming() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    for path in [
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/messages",
        "/v1/responses",
    ] {
        let payload = json!({
            "model": TEST_STEERED,
            "stream": true,
            "messages": [{"role": "user", "content": "hi"}]
        })
        .to_string();
        let (st, _, body) = send_req(
            &client,
            Request::builder()
                .method(Method::POST)
                .uri(format!("{base}{path}"))
                .header(CONTENT_TYPE, "application/json")
                .body(Full::new(Bytes::from(payload)))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::OK, "SSE {path}");
        let text = String::from_utf8(body.to_vec()).unwrap();
        assert!(text.contains(TEST_STEERED), "SSE {path} missing steered model:\n{text}");
        if path == "/v1/chat/completions" {
            assert!(
                text.contains(&format!(r#"\"model\":\"{TEST_PRIMARY}\""#)),
                "SSE chat content string was corrupted:\n{text}"
            );
        }
    }
}

#[tokio::test]
async fn test_core_parameters_merging_and_override() {
    // allow_override = true
    {
        let mock = MockHelios::new(true, 4.0, None);
        let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
        let client = http_client();
        let base = stack.base_url();

        let cases = [
            (
                format!(r#"{{"model":"{TEST_STEERED}","core_parameters":null}}"#),
                1.0,
                false,
            ),
            (
                format!(r#"{{"model":"{TEST_STEERED}","core_parameters":{{"other":0.25}}}}"#),
                1.0,
                true,
            ),
            (
                format!(r#"{{"model":"{TEST_STEERED}","core_parameters":{{"steering_scale":2.5}}}}"#),
                2.5,
                false,
            ),
        ];
        for (body, want, want_other) in cases {
            let (st, _, _) = send_req(
                &client,
                Request::builder()
                    .method(Method::POST)
                    .uri(format!("{base}/v1/chat/completions"))
                    .header(CONTENT_TYPE, "application/json")
                    .body(Full::new(Bytes::from(body)))
                    .unwrap(),
            )
            .await;
            assert_eq!(st, StatusCode::OK);
            let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
            assert_eq!(sent["core_parameters"]["steering_scale"], want);
            if want_other {
                assert_eq!(sent["core_parameters"]["other"], 0.25);
            }
        }

        // Malformed non-object core_parameters passes through to upstream 400.
        let (st, _, _) = send_req(
            &client,
            Request::builder()
                .method(Method::POST)
                .uri(format!("{base}/v1/chat/completions"))
                .header(CONTENT_TYPE, "application/json")
                .body(Full::new(Bytes::from(format!(
                    r#"{{"model":"{TEST_STEERED}","core_parameters":[]}}"#
                ))))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
    }

    // allow_override = false forces configured alpha.
    {
        let mock = MockHelios::new(true, 4.0, None);
        let stack = start_test_stack(Arc::clone(&mock), false, 0).await;
        let client = http_client();
        let base = stack.base_url();

        let (st, _, _) = send_req(
            &client,
            Request::builder()
                .method(Method::POST)
                .uri(format!("{base}/v1/chat/completions"))
                .header(CONTENT_TYPE, "application/json")
                .body(Full::new(Bytes::from(format!(
                    r#"{{"model":"{TEST_STEERED}","core_parameters":{{"steering_scale":2.5}}}}"#
                ))))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
        assert_eq!(sent["core_parameters"]["steering_scale"], 1.0);
    }
}

#[tokio::test]
async fn test_compressed_request_bodies_full_helios_parity() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 64 * 1024).await;
    let client = http_client();
    let base = stack.base_url();

    let plain = json!({
        "model": TEST_STEERED,
        "messages": [{"role": "user", "content": "hi"}]
    })
    .to_string();

    // 1. gzip
    let mut gz = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    gz.write_all(plain.as_bytes()).unwrap();
    let gz_bytes = gz.finish().unwrap();

    // 2. deflate (zlib)
    let mut zl = flate2::write::ZlibEncoder::new(Vec::new(), flate2::Compression::default());
    zl.write_all(plain.as_bytes()).unwrap();
    let zl_bytes = zl.finish().unwrap();

    // 3. brotli (br)
    let mut br_bytes = Vec::new();
    {
        let mut bw = brotli::CompressorWriter::new(&mut br_bytes, 4096, 4, 22);
        bw.write_all(plain.as_bytes()).unwrap();
        bw.flush().unwrap();
    }

    // 4. zstd
    let zstd_bytes = zstd::stream::encode_all(plain.as_bytes(), 3).unwrap();

    for (enc, body) in [
        ("gzip", gz_bytes),
        ("deflate", zl_bytes),
        ("br", br_bytes),
        ("zstd", zstd_bytes),
    ] {
        let (st, _, resp_body) = send_req(
            &client,
            Request::builder()
                .method(Method::POST)
                .uri(format!("{base}/v1/chat/completions"))
                .header(CONTENT_TYPE, "application/json")
                .header(CONTENT_ENCODING, enc)
                .body(Full::new(Bytes::from(body)))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::OK, "codec {enc} failed");
        let last = mock.last();
        assert!(
            last.headers.get(CONTENT_ENCODING).is_none(),
            "codec {enc} leaked Content-Encoding upstream"
        );
        let sent: Value = serde_json::from_slice(&last.body).unwrap();
        assert_eq!(sent["model"], TEST_PRIMARY);
        assert_eq!(sent["core_parameters"]["steering_scale"], 1.0);
        let resp: Value = serde_json::from_slice(&resp_body).unwrap();
        assert_eq!(resp["model"], TEST_STEERED);
    }

    // 5. Unknown and stacked encodings fail closed with 415.
    for bad_enc in ["lz4", "gzip, br"] {
        let (st, _, _) = send_req(
            &client,
            Request::builder()
                .method(Method::POST)
                .uri(format!("{base}/v1/chat/completions"))
                .header(CONTENT_TYPE, "application/json")
                .header(CONTENT_ENCODING, bad_enc)
                .body(Full::new(Bytes::from(plain.clone())))
                .unwrap(),
        )
        .await;
        assert_eq!(
            st,
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "encoding {bad_enc} did not fail closed with 415"
        );
    }

    // 6. Decompression bomb exceeding max_body_bytes fails closed with 413.
    let huge = vec![b'a'; 128 * 1024];
    let zstd_huge = zstd::stream::encode_all(huge.as_slice(), 3).unwrap();
    assert!(zstd_huge.len() < 4096);
    let (st, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions"))
            .header(CONTENT_TYPE, "application/json")
            .header(CONTENT_ENCODING, "zstd")
            .body(Full::new(Bytes::from(zstd_huge)))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::PAYLOAD_TOO_LARGE);
}

#[tokio::test]
async fn test_responses_websocket_parity() {
    let mock = MockHelios::new(true, 4.0, Some("ws-secret"));
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    // Non-upgrade GET /v1/responses passes through to upstream 400.
    let (st, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/v1/responses"))
            .header(AUTHORIZATION, "Bearer ws-secret")
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    // Unauthorized WS upgrade relays upstream 401 before 101.
    let (status_line, _) = raw_ws_handshake(stack.proxy_addr, None).await;
    assert!(
        status_line.contains("401"),
        "expected 401 on unauthorized WS handshake, got {status_line:?}"
    );

    // Authenticated multi-turn session mixing unsteered, fragmented steered, and interleaved Ping.
    let (status_line, mut stream) = raw_ws_handshake(stack.proxy_addr, Some("ws-secret")).await;
    assert!(
        status_line.contains("101"),
        "expected 101 on authorized WS handshake, got {status_line:?}"
    );

    // Turn 1: Unsteered.
    let t1 = json!({
        "type": "response.create",
        "model": TEST_PRIMARY,
        "input": "turn1"
    })
    .to_string();
    write_client_ws_frame(&mut stream, true, 0x1, t1.as_bytes()).await;

    for i in 0..3 {
        let (op, payload) = read_server_ws_frame(&mut stream).await;
        assert_eq!(op, 0x1);
        if i == 2 {
            let ev: Value = serde_json::from_slice(&payload).unwrap();
            assert_eq!(ev["response"]["model"], TEST_PRIMARY);
        }
    }

    // Turn 2: Steered, fragmented across two frames with an interleaved Ping("hb")!
    let t2 = json!({
        "type": "response.create",
        "model": TEST_STEERED,
        "previous_response_id": "resp_1",
        "input": "turn2"
    })
    .to_string();
    let (part_a, part_b) = t2.as_bytes().split_at(25);
    write_client_ws_frame(&mut stream, false, 0x1, part_a).await;
    write_client_ws_frame(&mut stream, true, 0x9, b"hb").await; // Ping
    write_client_ws_frame(&mut stream, true, 0x0, part_b).await; // Continuation

    let mut pong_count = 0usize;
    let mut got_completed = false;
    while !got_completed || pong_count == 0 {
        let (op, payload) = read_server_ws_frame(&mut stream).await;
        match op {
            0xA => {
                assert_eq!(payload, b"hb");
                pong_count += 1;
            }
            0x1 => {
                let ev: Value = serde_json::from_slice(&payload).unwrap();
                if ev["type"] == "response.completed" {
                    assert_eq!(ev["response"]["model"], TEST_STEERED);
                    got_completed = true;
                }
            }
            other => panic!("unexpected WS opcode {other:#x}"),
        }
    }
    assert_eq!(pong_count, 1, "expected exactly one Pong reply");

    // Close cleanly.
    write_client_ws_frame(&mut stream, true, 0x8, &[]).await;
    drop(stream);

    // Verify upstream received frames.
    let frames = mock.ws_frames.lock().unwrap().clone();
    assert_eq!(frames.len(), 2);
    let f0 = String::from_utf8(frames[0].clone()).unwrap();
    assert!(!f0.contains("core_parameters"), "turn 1 leaked core_parameters: {f0}");
    let f1: Value = serde_json::from_slice(&frames[1]).unwrap();
    assert_eq!(f1["model"], TEST_PRIMARY);
    assert_eq!(f1["core_parameters"]["steering_scale"], 1.0);
}

#[tokio::test]
async fn test_passthrough_and_concurrency() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    for path in ["/health", "/metrics"] {
        let (st, _, _) = send_req(
            &client,
            Request::builder()
                .method(Method::GET)
                .uri(format!("{base}{path}"))
                .body(Full::new(Bytes::new()))
                .unwrap(),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
    }

    let mut handles = Vec::new();
    for i in 0..32 {
        let client = client.clone();
        let base = base.clone();
        let steered = i % 2 == 1;
        handles.push(tokio::spawn(async move {
            let model = if steered { TEST_STEERED } else { TEST_PRIMARY };
            let body = json!({
                "model": model,
                "stream": true,
                "messages": [{"role": "user", "content": "ping"}]
            })
            .to_string();
            let (st, _, raw) = send_req(
                &client,
                Request::builder()
                    .method(Method::POST)
                    .uri(format!("{base}/v1/chat/completions"))
                    .header(CONTENT_TYPE, "application/json")
                    .body(Full::new(Bytes::from(body)))
                    .unwrap(),
            )
            .await;
            assert_eq!(st, StatusCode::OK);
            let text = String::from_utf8(raw.to_vec()).unwrap();
            if steered {
                assert!(text.contains(TEST_STEERED));
            } else {
                assert!(!text.contains(TEST_STEERED));
            }
        }));
    }
    for h in handles {
        h.await.unwrap();
    }
}

#[test]
fn test_1mb_rewrite_latency_smoke() {
    let big = "a".repeat(1 << 20);
    let unsteered = format!(
        r#"{{"model":"{TEST_PRIMARY}","messages":[{{"role":"user","content":"{big}"}}]}}"#
    );
    let steered = format!(
        r#"{{"model":"{TEST_STEERED}","messages":[{{"role":"user","content":"{big}"}}]}}"#
    );

    let iters = 20;
    let t0 = Instant::now();
    for _ in 0..iters {
        let (out, flag) = rewrite_request_body(
            unsteered.as_bytes(),
            TEST_PRIMARY,
            TEST_STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            true,
        );
        assert!(!flag);
        assert!(matches!(out, std::borrow::Cow::Borrowed(_)));
        assert_eq!(out.len(), unsteered.len());
    }
    let unsteered_us = t0.elapsed().as_micros() / iters;

    let t1 = Instant::now();
    for _ in 0..iters {
        let (out, flag) = rewrite_request_body(
            steered.as_bytes(),
            TEST_PRIMARY,
            TEST_STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            true,
        );
        assert!(flag);
        assert!(out.len() > unsteered.len());
    }
    let steered_us = t1.elapsed().as_micros() / iters;
    eprintln!(
        "1 MiB rewrite mean latency: unsteered={unsteered_us} us, steered={steered_us} us"
    );
}

async fn raw_ws_handshake(
    addr: SocketAddr,
    auth: Option<&str>,
) -> (String, BufReader<TcpStream>) {
    let mut stream = TcpStream::connect(addr).await.unwrap();
    let key = "dGhlIHNhbXBsZSBub25jZQ==";
    let mut req = format!(
        "GET /v1/responses HTTP/1.1\r\nHost: {addr}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
    );
    if let Some(tok) = auth {
        req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
    }
    req.push_str("\r\n");
    stream.write_all(req.as_bytes()).await.unwrap();

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    reader.read_line(&mut status_line).await.unwrap();
    let expected_accept = derive_accept_key(key.as_bytes());
    let mut saw_accept = false;
    loop {
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        if line == "\r\n" || line.is_empty() {
            break;
        }
        if let Some((k, v)) = line.split_once(':')
            && k.trim().eq_ignore_ascii_case("sec-websocket-accept")
        {
            assert_eq!(v.trim(), expected_accept);
            saw_accept = true;
        }
    }
    if status_line.contains("101") {
        assert!(saw_accept, "missing Sec-WebSocket-Accept on 101");
    }
    (status_line, reader)
}

async fn write_client_ws_frame(
    stream: &mut BufReader<TcpStream>,
    fin: bool,
    opcode: u8,
    payload: &[u8],
) {
    let mask = [0x11u8, 0x22, 0x33, 0x44];
    let mut frame = Vec::with_capacity(14 + payload.len());
    frame.push(if fin { 0x80 | opcode } else { opcode });
    let len = payload.len();
    if len < 126 {
        frame.push(0x80 | (len as u8));
    } else if len <= 0xFFFF {
        frame.push(0x80 | 126);
        frame.extend_from_slice(&(len as u16).to_be_bytes());
    } else {
        frame.push(0x80 | 127);
        frame.extend_from_slice(&(len as u64).to_be_bytes());
    }
    frame.extend_from_slice(&mask);
    for (i, &b) in payload.iter().enumerate() {
        frame.push(b ^ mask[i & 3]);
    }
    stream.get_mut().write_all(&frame).await.unwrap();
    stream.get_mut().flush().await.unwrap();
}

async fn read_server_ws_frame(stream: &mut BufReader<TcpStream>) -> (u8, Vec<u8>) {
    let mut hdr = [0u8; 2];
    stream.read_exact(&mut hdr).await.unwrap();
    let opcode = hdr[0] & 0x0F;
    let masked = (hdr[1] & 0x80) != 0;
    assert!(!masked, "server WS frames must not be masked");
    let mut len = (hdr[1] & 0x7F) as usize;
    if len == 126 {
        let mut ext = [0u8; 2];
        stream.read_exact(&mut ext).await.unwrap();
        len = u16::from_be_bytes(ext) as usize;
    } else if len == 127 {
        let mut ext = [0u8; 8];
        stream.read_exact(&mut ext).await.unwrap();
        len = u64::from_be_bytes(ext) as usize;
    }
    let mut payload = vec![0u8; len];
    stream.read_exact(&mut payload).await.unwrap();
    (opcode, payload)
}

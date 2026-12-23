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
use flare_glp_proxy::{
    Config, LogBuffer, Proxy, RequestLogger, TrustedProxies, parse_trusted_proxies,
};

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
    fn new(
        include_steering: bool,
        steering_range_max: f64,
        required_api_key: Option<&str>,
    ) -> Arc<Self> {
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
                    let mut ws = WebSocketStream::from_raw_socket(
                        TokioIo::new(upgraded),
                        Role::Server,
                        None,
                    )
                    .await;
                    let mut turn = 0usize;
                    while let Some(Ok(msg)) = ws.next().await {
                        match msg {
                            Message::Text(text) => {
                                mock.ws_frames
                                    .lock()
                                    .unwrap()
                                    .push(text.as_bytes().to_vec());
                                let ev: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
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
                if parsed
                    .get("__test_huge_sse")
                    .and_then(Value::as_bool)
                    .unwrap_or(false)
                {
                    let body = format!("data: {}", "a".repeat(64 * 1024));
                    return Response::builder()
                        .status(StatusCode::OK)
                        .header(CONTENT_TYPE, "text/event-stream")
                        .body(full_body(Bytes::from(body)))
                        .unwrap();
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
    logs: LogBuffer,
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
    start_test_stack_with(
        mock,
        allow_override,
        max_body_bytes,
        true,
        Vec::new(),
        TrustedProxies::default(),
    )
    .await
}

async fn start_test_stack_with(
    mock: Arc<MockHelios>,
    allow_override: bool,
    max_body_bytes: usize,
    request_log: bool,
    no_log_path: Vec<String>,
    trusted_proxies: TrustedProxies,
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

    let (logger, logs) = RequestLogger::to_buffer();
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
            request_log,
            no_log_path,
            trusted_proxies,
        })
        .unwrap()
        .with_logger(logger),
    );

    let proxy_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let proxy_addr = proxy_listener.local_addr().unwrap();
    let proxy_for_srv = Arc::clone(&proxy);
    let proxy_task = tokio::spawn(async move {
        loop {
            let Ok((stream, peer)) = proxy_listener.accept().await else {
                break;
            };
            let proxy = Arc::clone(&proxy_for_srv);
            tokio::spawn(async move {
                let svc = service_fn(move |req| {
                    let proxy = Arc::clone(&proxy);
                    async move { Ok::<_, std::convert::Infallible>(proxy.handle(req, peer).await) }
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
        logs,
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

fn log_lines(stack: &TestStack) -> Vec<String> {
    stack.logs.lines()
}

fn latest_landing(stack: &TestStack) -> String {
    log_lines(stack)
        .into_iter()
        .rev()
        .find(|line| line.contains(" flare-glp-proxy: request "))
        .expect("landing line present")
}

fn latest_completion(stack: &TestStack) -> String {
    log_lines(stack)
        .into_iter()
        .rev()
        .find(|line| line.contains(" flare-glp-proxy: response "))
        .expect("completion line present")
}

async fn wait_for_log_lines(stack: &TestStack, count: usize) {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        if stack.logs.lines().len() >= count {
            return;
        }
        if Instant::now() >= deadline {
            panic!(
                "timed out waiting for {count} log lines; got {}: {:?}",
                stack.logs.lines().len(),
                stack.logs.lines()
            );
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

fn assert_timestamp_prefix(line: &str) {
    let stamp = line.split(' ').next().unwrap();
    assert_eq!(stamp.len(), 24, "bad timestamp in {line}");
    assert!(stamp.ends_with('Z'), "bad timestamp in {line}");
    assert_eq!(&stamp[4..5], "-");
    assert_eq!(&stamp[10..11], "T");
    assert_eq!(&stamp[19..20], ".");
}

async fn send_req_tolerant(
    client: &Client<HttpConnector, Full<Bytes>>,
    req: Request<Full<Bytes>>,
) -> (StatusCode, HeaderMap) {
    let resp = client.request(req).await.unwrap();
    let status = resp.status();
    let headers = resp.headers().clone();
    let mut body = resp.into_body();
    while let Some(frame) = body.frame().await {
        if frame.is_err() {
            break;
        }
    }
    (status, headers)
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
    assert!(
        !sent.contains("core_parameters"),
        "unexpected injection: {sent}"
    );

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
    assert!(
        !sent.contains("core_parameters"),
        "unexpected injection: {sent}"
    );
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
    let (st, _, _) = post_json(&client, format!("{base}/v1/chat/completions"), &nested_body).await;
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
        let payload =
            format!(r#"{{"model":"{model}","stream":true,"thinking":true,"messages":[]}}"#);
        let (st, _, body) =
            post_json(&client, format!("{base}/v1/chat/completions"), &payload).await;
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
        assert!(
            text.contains(TEST_STEERED),
            "SSE {path} missing steered model:\n{text}"
        );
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
                format!(
                    r#"{{"model":"{TEST_STEERED}","core_parameters":{{"steering_scale":2.5}}}}"#
                ),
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
    assert!(
        !f0.contains("core_parameters"),
        "turn 1 leaked core_parameters: {f0}"
    );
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
    let unsteered =
        format!(r#"{{"model":"{TEST_PRIMARY}","messages":[{{"role":"user","content":"{big}"}}]}}"#);
    let steered =
        format!(r#"{{"model":"{TEST_STEERED}","messages":[{{"role":"user","content":"{big}"}}]}}"#);

    let iters = 20;
    let t0 = Instant::now();
    for _ in 0..iters {
        let result = rewrite_request_body(
            unsteered.as_bytes(),
            TEST_PRIMARY,
            TEST_STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            true,
        );
        assert!(!result.steered);
        assert!(matches!(result.body, std::borrow::Cow::Borrowed(_)));
        assert_eq!(result.body.len(), unsteered.len());
    }
    let unsteered_us = t0.elapsed().as_micros() / iters;

    let t1 = Instant::now();
    for _ in 0..iters {
        let result = rewrite_request_body(
            steered.as_bytes(),
            TEST_PRIMARY,
            TEST_STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            true,
        );
        assert!(result.steered);
        assert!(result.body.len() > unsteered.len());
    }
    let steered_us = t1.elapsed().as_micros() / iters;
    eprintln!("1 MiB rewrite mean latency: unsteered={unsteered_us} us, steered={steered_us} us");
}

fn line_rid(line: &str) -> &str {
    line.split(" rid=")
        .nth(1)
        .expect("rid field")
        .split(' ')
        .next()
        .expect("rid token")
}

fn log_payload(line: &str) -> &str {
    line.split_once(" flare-glp-proxy: ")
        .expect("proxy log prefix")
        .1
}

async fn send_get_with_headers(
    client: &Client<HttpConnector, Full<Bytes>>,
    url: String,
    headers: &[(&str, &str)],
) -> (StatusCode, HeaderMap, Bytes) {
    let mut builder = Request::builder().method(Method::GET).uri(url);
    for (name, value) in headers {
        builder = builder.header(
            http::HeaderName::from_bytes(name.as_bytes()).unwrap(),
            http::HeaderValue::from_str(value).unwrap(),
        );
    }
    send_req(client, builder.body(Full::new(Bytes::new())).unwrap()).await
}

#[tokio::test]
async fn test_request_log_landing_completion_and_request_ids() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();
    let body = json!({
        "model": TEST_STEERED,
        "messages": [{"role": "user", "content": "hi"}]
    })
    .to_string();

    let (status, resp_headers, resp_body) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions"))
            .header(CONTENT_TYPE, "application/json")
            .header("x-request-id", "client-rid-42")
            .body(Full::new(Bytes::from(body.clone())))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(resp_headers.get("x-request-id").is_none());
    assert_eq!(
        mock.last()
            .headers
            .get("x-request-id")
            .and_then(|v| v.to_str().ok()),
        Some("client-rid-42")
    );
    let lines = log_lines(&stack);
    assert_eq!(lines.len(), 2, "{lines:?}");
    assert_timestamp_prefix(&lines[0]);
    assert_timestamp_prefix(&lines[1]);
    assert_eq!(
        log_payload(&lines[0]),
        format!(
            "request rid=client-rid-42 rid_source=client peer=127.0.0.1 client=127.0.0.1 client_source=peer trusted_peer=false forwarded_headers=\"-\" \"POST /v1/chat/completions HTTP/1.1\" model=\"{TEST_STEERED}\" steered=true steering_scale=1.0 request_bytes={}",
            body.len()
        )
    );
    let completion = log_payload(&lines[1]);
    assert!(
        completion.starts_with(
            "response rid=client-rid-42 rid_source=client status=200 outcome=completed streaming=false reply_bytes="
        ),
        "{completion}"
    );
    assert!(
        completion.contains(&format!("reply_bytes={} duration_ms=", resp_body.len())),
        "{completion}"
    );
    assert!(!completion.contains("error="));

    // Generated IDs are log-only: absent upstream and from response headers.
    stack.logs.clear();
    let body2 = json!({
        "model": TEST_PRIMARY,
        "messages": [{"role": "user", "content": "second"}]
    })
    .to_string();
    let (status, resp_headers, resp_body) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions"))
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from(body2.clone())))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(resp_headers.get("x-request-id").is_none());
    assert!(mock.last().headers.get("x-request-id").is_none());
    let lines = log_lines(&stack);
    assert_eq!(lines.len(), 2, "{lines:?}");
    let landing = log_payload(&lines[0]);
    let rid = line_rid(&lines[0]).to_owned();
    assert!(
        rid.starts_with(&format!("fgp-{}-", std::process::id())),
        "{rid}"
    );
    assert!(landing.contains(&format!("rid={rid} rid_source=generated")));
    assert!(landing.contains(&format!("request_bytes={}", body2.len())));
    let completion = log_payload(&lines[1]);
    assert!(completion.contains(&format!(
        "rid={rid} rid_source=generated status=200 outcome=completed"
    )));
    assert!(completion.contains(&format!("reply_bytes={} duration_ms=", resp_body.len())));

    // Invalid incoming ID falls back to generated; client value still forwards.
    stack.logs.clear();
    let (status, resp_headers, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions"))
            .header(CONTENT_TYPE, "application/json")
            .header("x-request-id", "has space")
            .body(Full::new(Bytes::from(body2)))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(resp_headers.get("x-request-id").is_none());
    assert_eq!(
        mock.last()
            .headers
            .get("x-request-id")
            .and_then(|v| v.to_str().ok()),
        Some("has space")
    );
    let lines = log_lines(&stack);
    assert_eq!(lines.len(), 2);
    let generated = line_rid(&lines[0]).to_owned();
    assert_ne!(generated, "has space");
    assert!(lines[0].contains(&format!("rid={generated} rid_source=generated")));
    assert!(!lines[0].contains("has space"));
    assert!(lines[1].contains(&format!("rid={generated} rid_source=generated")));

    // Opt-out disables logging entirely.
    let mock_off = MockHelios::new(true, 4.0, None);
    let stack_off = start_test_stack_with(
        mock_off,
        true,
        0,
        false,
        Vec::new(),
        TrustedProxies::default(),
    )
    .await;
    let (status, _, _) = post_json(
        &client,
        format!("{}/v1/chat/completions", stack_off.base_url()),
        &json!({"model": TEST_PRIMARY, "messages": []}).to_string(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(log_lines(&stack_off).is_empty());
}

#[tokio::test]
async fn test_request_log_no_log_path_defaults_and_custom_paths() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack_with(
        Arc::clone(&mock),
        true,
        0,
        true,
        vec!["/metrics".into(), "/health".into(), "/v1/models".into()],
        TrustedProxies::default(),
    )
    .await;
    let client = http_client();
    let base = stack.base_url();

    for path in ["/metrics", "/health", "/v1/models"] {
        let (status, _, _) = send_req(
            &client,
            Request::builder()
                .method(Method::GET)
                .uri(format!("{base}{path}?probe=1"))
                .body(Full::new(Bytes::new()))
                .unwrap(),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{path}");
    }
    assert!(log_lines(&stack).is_empty(), "{:?}", log_lines(&stack));

    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/v1/model/info"))
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let lines = log_lines(&stack);
    assert_eq!(lines.len(), 2, "{lines:?}");
    assert!(
        lines[0].contains("\"GET /v1/model/info HTTP/1.1\""),
        "{lines:?}"
    );
    assert!(
        lines[1].contains("status=200 outcome=completed"),
        "{lines:?}"
    );
}

#[tokio::test]
async fn test_request_log_no_log_path_custom_path() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack_with(
        Arc::clone(&mock),
        true,
        0,
        true,
        vec!["/v1/model/info".into()],
        TrustedProxies::default(),
    )
    .await;
    let client = http_client();
    let base = stack.base_url();

    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/v1/model/info?probe=1"))
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(log_lines(&stack).is_empty(), "{:?}", log_lines(&stack));

    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/health"))
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(log_lines(&stack).len(), 2);
}

#[tokio::test]
async fn test_request_log_direct_peer_and_forwarding_precedence() {
    let mock = MockHelios::new(true, 4.0, None);
    let untrusted = start_test_stack_with(
        Arc::clone(&mock),
        true,
        0,
        true,
        Vec::new(),
        TrustedProxies::default(),
    )
    .await;
    let client = http_client();
    let (status, _, _) = send_get_with_headers(
        &client,
        format!("{}/v1/models", untrusted.base_url()),
        &[
            ("Forwarded", "for=203.0.113.9"),
            ("X-Real-IP", "203.0.113.10"),
            ("X-Client-IP", "203.0.113.11"),
            ("X-Forwarded-For", "203.0.113.12"),
        ],
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let landing = latest_landing(&untrusted);
    assert!(
        landing.contains(
            "peer=127.0.0.1 client=127.0.0.1 client_source=peer trusted_peer=false forwarded_headers=\"forwarded: for=203.0.113.9; x-real-ip: 203.0.113.10; x-client-ip: 203.0.113.11; x-forwarded-for: 203.0.113.12\" \"GET /v1/models HTTP/1.1\" model=\"-\" steered=false steering_scale=- request_bytes=0"
        ),
        "{landing}"
    );
    assert!(
        latest_completion(&untrusted).contains("status=200 outcome=completed streaming=false"),
        "{:?}",
        latest_completion(&untrusted)
    );

    let trusted_stack = start_test_stack_with(
        Arc::clone(&mock),
        true,
        0,
        true,
        Vec::new(),
        parse_trusted_proxies("127.0.0.1,198.51.100.0/24").unwrap(),
    )
    .await;
    let url = format!("{}/v1/models", trusted_stack.base_url());
    type HeaderCase = (
        &'static [(&'static str, &'static str)],
        &'static str,
        &'static str,
    );
    let cases: [HeaderCase; 4] = [
        (
            &[
                ("Forwarded", "for=203.0.113.9;proto=https"),
                ("X-Real-IP", "203.0.113.10"),
                ("X-Client-IP", "203.0.113.11"),
                ("X-Forwarded-For", "203.0.113.12"),
            ],
            "client=203.0.113.9 client_source=forwarded trusted_peer=true",
            "forwarded_headers=\"forwarded: for=203.0.113.9;proto=https; x-real-ip: 203.0.113.10; x-client-ip: 203.0.113.11; x-forwarded-for: 203.0.113.12\"",
        ),
        (
            &[
                ("Forwarded", "for=unknown"),
                ("X-Real-IP", "203.0.113.10:8443"),
                ("X-Forwarded-For", "203.0.113.12"),
            ],
            "client=203.0.113.10 client_source=x-real-ip trusted_peer=true",
            "forwarded_headers=\"forwarded: for=unknown; x-real-ip: 203.0.113.10:8443; x-forwarded-for: 203.0.113.12\"",
        ),
        (
            &[
                ("X-Real-IP", "203.0.113.10"),
                ("X-Real-IP", "203.0.113.20"),
                ("X-Client-IP", "[2001:db8::11]:443"),
                ("X-Forwarded-For", "203.0.113.12"),
            ],
            "client=2001:db8::11 client_source=x-client-ip trusted_peer=true",
            "forwarded_headers=\"x-real-ip: 203.0.113.10,203.0.113.20; x-client-ip: [2001:db8::11]:443; x-forwarded-for: 203.0.113.12\"",
        ),
        (
            &[("X-Forwarded-For", "203.0.113.7, 198.51.100.9")],
            "client=203.0.113.7 client_source=x-forwarded-for trusted_peer=true",
            "forwarded_headers=\"x-forwarded-for: 203.0.113.7, 198.51.100.9\"",
        ),
    ];
    for (headers, client_field, forwarded_field) in cases {
        let (status, _, _) = send_get_with_headers(&client, url.clone(), headers).await;
        assert_eq!(status, StatusCode::OK);
        let landing = latest_landing(&trusted_stack);
        assert!(landing.contains(client_field), "{landing}");
        assert!(landing.contains(forwarded_field), "{landing}");
    }

    // Malformed rightmost XFF or all unusable headers fall back to the peer.
    let (_, _, _) = send_get_with_headers(
        &client,
        url.clone(),
        &[("X-Forwarded-For", "203.0.113.7, garbage")],
    )
    .await;
    let landing = latest_landing(&trusted_stack);
    assert!(
        landing.contains("client=127.0.0.1 client_source=peer trusted_peer=true"),
        "{landing}"
    );

    // Repeated forwarding headers are comma-joined and quote/backslash-escaped.
    let (_, _, _) = send_get_with_headers(
        &client,
        url,
        &[
            ("Forwarded", "for=203.0.113.9"),
            ("Forwarded", "note=\"a\\b\""),
        ],
    )
    .await;
    let landing = latest_landing(&trusted_stack);
    assert!(
        landing.contains("forwarded_headers=\"forwarded: for=203.0.113.9,note=\\\"a\\\\b\\\"\""),
        "{landing}"
    );
}

#[tokio::test]
async fn test_request_log_model_steering_and_outcomes() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    let steered_body = json!({
        "model": TEST_STEERED,
        "messages": [{"role": "user", "content": "hi"}]
    })
    .to_string();
    let (status, _, resp_body) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &steered_body,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains(&format!(
            "model=\"{TEST_STEERED}\" steered=true steering_scale=1.0 request_bytes={}",
            steered_body.len()
        )),
        "{landing}"
    );
    let completion = latest_completion(&stack);
    assert!(
        completion.contains(&format!(
            "status=200 outcome=completed streaming=false reply_bytes={} duration_ms=",
            resp_body.len()
        )),
        "{completion}"
    );

    // Caller numeric override is honored and surfaced.
    stack.logs.clear();
    let override_body = json!({
        "model": TEST_STEERED,
        "core_parameters": {"steering_scale": 2.5},
        "messages": []
    })
    .to_string();
    let (status, _, _) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &override_body,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(latest_landing(&stack).contains("steered=true steering_scale=2.5"));
    let sent: Value = serde_json::from_slice(&mock.last().body).unwrap();
    assert_eq!(sent["core_parameters"]["steering_scale"], 2.5);

    // Non-numeric caller override logs `-` without leaking the raw value.
    stack.logs.clear();
    let non_numeric_body = json!({
        "model": TEST_STEERED,
        "core_parameters": {"steering_scale": "SECRET_SCALE_TEXT"},
        "messages": []
    })
    .to_string();
    let (status, _, _) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &non_numeric_body,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains("steered=true steering_scale=-"),
        "{landing}"
    );
    assert!(!landing.contains("SECRET_SCALE_TEXT"));

    // Unsteered request and alias-only tokenize route.
    stack.logs.clear();
    let primary_body = json!({
        "model": TEST_PRIMARY,
        "messages": []
    })
    .to_string();
    let (status, _, _) = post_json(
        &client,
        format!("{base}/v1/chat/completions"),
        &primary_body,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(latest_landing(&stack).contains(&format!(
        "model=\"{TEST_PRIMARY}\" steered=false steering_scale=-"
    )));
    stack.logs.clear();
    let tokenize_body = json!({"model": TEST_STEERED, "prompt": "hi"}).to_string();
    let (status, _, _) = post_json(&client, format!("{base}/tokenize"), &tokenize_body).await;
    assert_eq!(status, StatusCode::OK);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains(&format!(
            "model=\"{TEST_STEERED}\" steered=true steering_scale=- request_bytes={}",
            tokenize_body.len()
        )),
        "{landing}"
    );

    // Streaming response marks streaming=true and outcome=streamed.
    stack.logs.clear();
    let stream_body = json!({
        "model": TEST_STEERED,
        "stream": true,
        "messages": []
    })
    .to_string();
    let (status, _, resp_body) =
        post_json(&client, format!("{base}/v1/chat/completions"), &stream_body).await;
    assert_eq!(status, StatusCode::OK);
    let completion = latest_completion(&stack);
    assert!(
        completion.contains(&format!(
            "outcome=streamed streaming=true reply_bytes={} duration_ms=",
            resp_body.len()
        )),
        "{completion}"
    );

    // Malformed JSON body logs model `-` and unparsed steering.
    stack.logs.clear();
    let malformed = "{not json";
    let (status, _, _) = post_json(&client, format!("{base}/v1/chat/completions"), malformed).await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains(&format!(
            "model=\"-\" steered=false steering_scale=- request_bytes={}",
            malformed.len()
        )),
        "{landing}"
    );
    let completion = latest_completion(&stack);
    assert!(completion.contains("status=400 outcome=completed streaming=false"));
    assert!(!completion.contains("error="));

    // /api/show is alias-only steering.
    stack.logs.clear();
    let show_body = json!({"model": TEST_STEERED}).to_string();
    let (status, _, _) = post_json(&client, format!("{base}/api/show"), &show_body).await;
    assert_eq!(status, StatusCode::OK);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains(&format!(
            "model=\"{TEST_STEERED}\" steered=true steering_scale=-"
        )),
        "{landing}"
    );

    // allow_alpha_override=false ignores the caller value and logs configured alpha.
    let mock_forced = MockHelios::new(true, 4.0, None);
    let stack_forced = start_test_stack(Arc::clone(&mock_forced), false, 0).await;
    let (status, _, _) = post_json(
        &client,
        format!("{}/v1/chat/completions", stack_forced.base_url()),
        &override_body,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert!(latest_landing(&stack_forced).contains("steered=true steering_scale=1.0"));
    let sent: Value = serde_json::from_slice(&mock_forced.last().body).unwrap();
    assert_eq!(sent["core_parameters"]["steering_scale"], 1.0);
}

#[tokio::test]
async fn test_request_log_error_codes_and_bounded_bodies() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();
    let plain = json!({"model": TEST_STEERED, "messages": []}).to_string();

    // Unknown Content-Encoding rejects before reading the body.
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions"))
            .header(CONTENT_TYPE, "application/json")
            .header(CONTENT_ENCODING, "lz4")
            .body(Full::new(Bytes::from(plain.clone())))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::UNSUPPORTED_MEDIA_TYPE);
    let landing = latest_landing(&stack);
    assert!(landing.contains("request_bytes=-"), "{landing}");
    let completion = latest_completion(&stack);
    assert!(
        completion.contains("status=415 outcome=completed"),
        "{completion}"
    );
    assert!(
        completion.contains("error=invalid_content_encoding"),
        "{completion}"
    );

    // Invalid compressed payload records raw length and invalid_compressed_body.
    stack.logs.clear();
    let bad_gzip = b"not-gzip";
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions"))
            .header(CONTENT_TYPE, "application/json")
            .header(CONTENT_ENCODING, "gzip")
            .body(Full::new(Bytes::from_static(bad_gzip)))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    assert!(
        latest_landing(&stack).contains(&format!("request_bytes={}", bad_gzip.len())),
        "{}",
        latest_landing(&stack)
    );
    assert!(
        latest_completion(&stack).contains("status=400 outcome=completed"),
        "{}",
        latest_completion(&stack)
    );
    assert!(
        latest_completion(&stack).contains("error=invalid_compressed_body"),
        "{}",
        latest_completion(&stack)
    );

    // Encoded body too large.
    let small_mock = MockHelios::new(true, 4.0, None);
    let small_stack = start_test_stack(Arc::clone(&small_mock), true, 16).await;
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{}/v1/chat/completions", small_stack.base_url()))
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from("x".repeat(64))))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE);
    let landing = latest_landing(&small_stack);
    assert!(landing.contains("request_bytes=64"), "{landing}");
    assert!(
        latest_completion(&small_stack).contains("error=body_too_large"),
        "{}",
        latest_completion(&small_stack)
    );

    // Decoded body too large.
    let bomb_mock = MockHelios::new(true, 4.0, None);
    let bomb_stack = start_test_stack(Arc::clone(&bomb_mock), true, 64).await;
    let bomb = zstd::stream::encode_all(vec![b'a'; 1024].as_slice(), 3).unwrap();
    assert!(bomb.len() <= 64);
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{}/v1/chat/completions", bomb_stack.base_url()))
            .header(CONTENT_TYPE, "application/json")
            .header(CONTENT_ENCODING, "zstd")
            .body(Full::new(Bytes::from(bomb.clone())))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE);
    assert!(
        latest_landing(&bomb_stack).contains(&format!("request_bytes={}", bomb.len())),
        "{}",
        latest_landing(&bomb_stack)
    );
    assert!(
        latest_completion(&bomb_stack).contains("error=decoded_body_too_large"),
        "{}",
        latest_completion(&bomb_stack)
    );

    // Upstream unavailable.
    let dead_mock = MockHelios::new(true, 4.0, None);
    let dead_stack = start_test_stack(Arc::clone(&dead_mock), true, 0).await;
    dead_stack._mock_task.abort();
    tokio::time::sleep(Duration::from_millis(20)).await;
    let (status, _, _) = post_json(
        &client,
        format!("{}/v1/chat/completions", dead_stack.base_url()),
        &plain,
    )
    .await;
    assert_eq!(status, StatusCode::BAD_GATEWAY);
    assert!(
        latest_landing(&dead_stack).contains(&format!("request_bytes={}", plain.len())),
        "{}",
        latest_landing(&dead_stack)
    );
    let completion = latest_completion(&dead_stack);
    assert!(
        completion.contains("status=502 outcome=completed"),
        "{completion}"
    );
    assert!(
        completion.contains("error=upstream_unavailable"),
        "{completion}"
    );

    // Oversized SSE line surfaces as upstream_error/sse_line_too_large.
    let sse_mock = MockHelios::new(true, 4.0, None);
    let sse_stack = start_test_stack(Arc::clone(&sse_mock), true, 1024).await;
    let sse_body = json!({
        "model": TEST_STEERED,
        "stream": true,
        "__test_huge_sse": true
    })
    .to_string();
    let (status, headers) = send_req_tolerant(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{}/v1/chat/completions", sse_stack.base_url()))
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from(sse_body)))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        headers.get(CONTENT_TYPE).and_then(|v| v.to_str().ok()),
        Some("text/event-stream")
    );
    wait_for_log_lines(&sse_stack, 2).await;
    let completion = latest_completion(&sse_stack);
    assert!(
        completion.contains("status=200 outcome=upstream_error streaming=true reply_bytes=0"),
        "{completion}"
    );
    assert!(
        completion.contains("error=sse_line_too_large"),
        "{completion}"
    );
}

#[tokio::test]
async fn test_request_log_no_body_query_or_sensitive_header_leakage() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();
    let body = json!({
        "model": TEST_STEERED,
        "messages": [{"role": "user", "content": "PROMPT_SECRET"}]
    })
    .to_string();
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/v1/chat/completions?token=QUERY_SECRET&x=1"))
            .header(CONTENT_TYPE, "application/json")
            .header(AUTHORIZATION, "Bearer AUTH_SECRET")
            .header("x-api-key", "APIKEY_SECRET")
            .header("cookie", "session=COOKIE_SECRET")
            .header("x-custom", "CUSTOM_SECRET")
            .header("x-forwarded-for", "203.0.113.12, 198.51.100.55")
            .body(Full::new(Bytes::from(body)))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let logs = log_lines(&stack).join("\n");
    assert!(
        logs.contains("\"POST /v1/chat/completions HTTP/1.1\""),
        "{logs}"
    );
    assert!(
        logs.contains("forwarded_headers=\"x-forwarded-for: 203.0.113.12, 198.51.100.55\""),
        "{logs}"
    );
    for secret in [
        "PROMPT_SECRET",
        "QUERY_SECRET",
        "AUTH_SECRET",
        "APIKEY_SECRET",
        "COOKIE_SECRET",
        "CUSTOM_SECRET",
    ] {
        assert!(
            !logs.contains(secret),
            "a sensitive value leaked into the request log"
        );
    }
    for header in ["authorization", "x-api-key", "cookie", "x-custom"] {
        assert!(!logs.contains(header), "leaked header {header}: {logs}");
    }

    // Passthrough route strips query and streams bodies unbuffered (`-`).
    stack.logs.clear();
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::POST)
            .uri(format!("{base}/custom-endpoint?token=QUERY_SECRET"))
            .header(CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from_static(b"BODY_SECRET")))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains("\"POST /custom-endpoint HTTP/1.1\" model=\"-\" steered=false steering_scale=- request_bytes=-"),
        "{landing}"
    );
    let completion = latest_completion(&stack);
    assert!(completion.contains("status=404 outcome=completed streaming=false"));
    let logs = log_lines(&stack).join("\n");
    assert!(!logs.contains("QUERY_SECRET"), "{logs}");
    assert!(!logs.contains("BODY_SECRET"), "{logs}");

    stack.logs.clear();
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/health?token=QUERY_SECRET"))
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains(
            "\"GET /health HTTP/1.1\" model=\"-\" steered=false steering_scale=- request_bytes=0"
        ),
        "{landing}"
    );
    assert!(!log_lines(&stack).join("\n").contains("QUERY_SECRET"));
}

#[tokio::test]
async fn test_responses_websocket_request_log_lines() {
    let mock = MockHelios::new(true, 4.0, Some("ws-secret"));
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();

    // Unauthorized handshake relays upstream 401 and logs a rejection completion.
    let (status_line, _, headers) = raw_ws_handshake_with(stack.proxy_addr, None, &[]).await;
    assert!(status_line.contains("401"), "{status_line}");
    assert!(headers.get("x-request-id").is_none());
    wait_for_log_lines(&stack, 2).await;
    let lines = log_lines(&stack);
    assert_eq!(lines.len(), 2, "{lines:?}");
    let landing = log_payload(&lines[0]);
    let rid = line_rid(&lines[0]);
    assert!(
        landing.contains(&format!(
            "request rid={rid} rid_source=generated peer=127.0.0.1 client=127.0.0.1 client_source=peer trusted_peer=false forwarded_headers=\"-\" \"GET /v1/responses HTTP/1.1\" model=\"-\" steered=false steering_scale=- request_bytes=0"
        )),
        "{landing}"
    );
    let completion = log_payload(&lines[1]);
    assert!(
        completion.contains(&format!(
            "response rid={rid} rid_source=generated status=401 outcome=completed streaming=false reply_bytes="
        )),
        "{completion}"
    );
    assert!(
        completion.contains("error=ws_upstream_rejected"),
        "{completion}"
    );

    // Missing Sec-WebSocket-Key rejects with ws_missing_key.
    stack.logs.clear();
    let mut stream = TcpStream::connect(stack.proxy_addr).await.unwrap();
    let request = format!(
        "GET /v1/responses HTTP/1.1\r\nHost: {}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n\r\n",
        stack.proxy_addr
    );
    stream.write_all(request.as_bytes()).await.unwrap();
    let mut reader = BufReader::new(stream);
    let mut status = String::new();
    reader.read_line(&mut status).await.unwrap();
    assert!(status.contains("400"), "{status}");
    let mut content_length = 0usize;
    loop {
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        if line == "\r\n" || line.is_empty() {
            break;
        }
        if let Some((k, v)) = line.split_once(':')
            && k.trim().eq_ignore_ascii_case("content-length")
        {
            content_length = v.trim().parse().unwrap_or(0);
        }
    }
    if content_length > 0 {
        let mut body = vec![0u8; content_length];
        reader.read_exact(&mut body).await.unwrap();
    }
    wait_for_log_lines(&stack, 2).await;
    let completion = latest_completion(&stack);
    assert!(
        completion.contains("status=400 outcome=completed"),
        "{completion}"
    );
    assert!(completion.contains("error=ws_missing_key"), "{completion}");

    // Authorized multi-turn session emits handshake + per-turn pairs with one rid.
    stack.logs.clear();
    let (status_line, mut stream, headers) = raw_ws_handshake_with(
        stack.proxy_addr,
        Some("ws-secret"),
        &[("X-Request-Id", "ws-rid-1")],
    )
    .await;
    assert!(status_line.contains("101"), "{status_line}");
    assert!(headers.get("x-request-id").is_none());
    wait_for_log_lines(&stack, 2).await;

    let t1 = json!({
        "type": "response.create",
        "model": TEST_PRIMARY,
        "input": "turn1"
    })
    .to_string();
    write_client_ws_frame(&mut stream, true, 0x1, t1.as_bytes()).await;
    let mut turn1_reply_bytes = 0usize;
    for i in 0..3 {
        let (op, payload) = read_server_ws_frame(&mut stream).await;
        assert_eq!(op, 0x1);
        turn1_reply_bytes += payload.len();
        if i == 2 {
            let ev: Value = serde_json::from_slice(&payload).unwrap();
            assert_eq!(ev["response"]["model"], TEST_PRIMARY);
        }
    }
    wait_for_log_lines(&stack, 4).await;

    let t2 = json!({
        "type": "response.create",
        "model": TEST_STEERED,
        "input": "turn2"
    })
    .to_string();
    let (part_a, part_b) = t2.as_bytes().split_at(25);
    write_client_ws_frame(&mut stream, false, 0x1, part_a).await;
    write_client_ws_frame(&mut stream, true, 0x9, b"hb").await;
    write_client_ws_frame(&mut stream, true, 0x0, part_b).await;
    let mut pong_count = 0usize;
    let mut got_completed = false;
    let mut turn2_reply_bytes = 0usize;
    while !got_completed || pong_count == 0 {
        let (op, payload) = read_server_ws_frame(&mut stream).await;
        match op {
            0xA => {
                assert_eq!(payload, b"hb");
                pong_count += 1;
            }
            0x1 => {
                turn2_reply_bytes += payload.len();
                let ev: Value = serde_json::from_slice(&payload).unwrap();
                if ev["type"] == "response.completed" {
                    assert_eq!(ev["response"]["model"], TEST_STEERED);
                    got_completed = true;
                }
            }
            other => panic!("unexpected WS opcode {other:#x}"),
        }
    }
    write_client_ws_frame(&mut stream, true, 0x8, &[]).await;
    drop(stream);
    wait_for_log_lines(&stack, 6).await;
    let lines = log_lines(&stack);
    assert_eq!(lines.len(), 6, "{lines:?}");
    for line in &lines {
        assert!(line.contains("rid=ws-rid-1 rid_source=client"), "{line}");
        assert_timestamp_prefix(line);
    }
    let handshake_landing = log_payload(&lines[0]);
    assert!(
        handshake_landing.contains(
            "\"GET /v1/responses HTTP/1.1\" model=\"-\" steered=false steering_scale=- request_bytes=0"
        ),
        "{handshake_landing}"
    );
    assert!(
        handshake_landing
            .contains("peer=127.0.0.1 client=127.0.0.1 client_source=peer trusted_peer=false")
    );
    let handshake_response = log_payload(&lines[1]);
    assert!(
        handshake_response
            .contains("status=101 outcome=completed streaming=true reply_bytes=0 duration_ms="),
        "{handshake_response}"
    );

    let turn1_landing = log_payload(&lines[2]);
    assert!(
        turn1_landing.contains("request rid=ws-rid-1 rid_source=client turn=1 peer=127.0.0.1"),
        "{turn1_landing}"
    );
    assert!(
        turn1_landing.contains(&format!(
            "model=\"{TEST_PRIMARY}\" steered=false steering_scale=- request_bytes={}",
            t1.len()
        )),
        "{turn1_landing}"
    );
    let turn1_response = log_payload(&lines[3]);
    assert!(
        turn1_response.contains(&format!(
            "response rid=ws-rid-1 rid_source=client turn=1 status=101 outcome=streamed streaming=true reply_bytes={turn1_reply_bytes} duration_ms="
        )),
        "{turn1_response}"
    );

    let turn2_landing = log_payload(&lines[4]);
    assert!(
        turn2_landing.contains("request rid=ws-rid-1 rid_source=client turn=2 peer=127.0.0.1"),
        "{turn2_landing}"
    );
    assert!(
        turn2_landing.contains(&format!(
            "model=\"{TEST_STEERED}\" steered=true steering_scale=1.0 request_bytes={}",
            t2.len()
        )),
        "{turn2_landing}"
    );
    let turn2_response = log_payload(&lines[5]);
    assert!(
        turn2_response.contains(&format!(
            "response rid=ws-rid-1 rid_source=client turn=2 status=101 outcome=streamed streaming=true reply_bytes={turn2_reply_bytes} duration_ms="
        )),
        "{turn2_response}"
    );
    let joined = lines.join("\n");
    assert!(!joined.contains("turn1"), "{joined}");
    assert!(!joined.contains("turn2"), "{joined}");
    assert!(!joined.contains("ws-secret"), "{joined}");

    // Non-upgrade GET /v1/responses logs a normal passthrough pair.
    stack.logs.clear();
    let (status, _, _) = send_req(
        &client,
        Request::builder()
            .method(Method::GET)
            .uri(format!("{base}/v1/responses"))
            .header(AUTHORIZATION, "Bearer ws-secret")
            .body(Full::new(Bytes::new()))
            .unwrap(),
    )
    .await;
    assert_eq!(status, StatusCode::BAD_REQUEST);
    let landing = latest_landing(&stack);
    assert!(
        landing.contains("\"GET /v1/responses HTTP/1.1\" model=\"-\" steered=false steering_scale=- request_bytes=0"),
        "{landing}"
    );
    assert!(latest_completion(&stack).contains("status=400 outcome=completed"));
    assert!(!log_lines(&stack).join("\n").contains("ws-secret"));
}

#[tokio::test]
async fn test_request_log_concurrent_lines_intact() {
    let mock = MockHelios::new(true, 4.0, None);
    let stack = start_test_stack(Arc::clone(&mock), true, 0).await;
    let client = http_client();
    let base = stack.base_url();
    let mut handles = Vec::new();
    for i in 0..24 {
        let client = client.clone();
        let base = base.clone();
        handles.push(tokio::spawn(async move {
            let model = if i % 2 == 1 {
                TEST_STEERED
            } else {
                TEST_PRIMARY
            };
            let body = json!({
                "model": model,
                "stream": i % 3 == 0,
                "messages": [{"role": "user", "content": format!("concurrent-{i}")}]
            })
            .to_string();
            let (status, _, _) = send_req(
                &client,
                Request::builder()
                    .method(Method::POST)
                    .uri(format!("{base}/v1/chat/completions"))
                    .header(CONTENT_TYPE, "application/json")
                    .header("x-request-id", format!("conc-{i}"))
                    .body(Full::new(Bytes::from(body)))
                    .unwrap(),
            )
            .await;
            assert_eq!(status, StatusCode::OK);
        }));
    }
    for handle in handles {
        handle.await.unwrap();
    }
    wait_for_log_lines(&stack, 48).await;
    let lines = log_lines(&stack);
    assert_eq!(lines.len(), 48);
    for line in &lines {
        assert!(!line.contains('\n'), "line contains newline: {line}");
        assert_eq!(line.matches(" flare-glp-proxy: ").count(), 1, "{line}");
        assert_timestamp_prefix(line);
    }
    for i in 0..24 {
        let rid = format!("conc-{i}");
        let marker = format!("rid={rid} ");
        let matching: Vec<&String> = lines.iter().filter(|line| line.contains(&marker)).collect();
        assert_eq!(matching.len(), 2, "rid {rid}: {matching:?}");
        assert!(matching[0].contains(" request "), "{}", matching[0]);
        assert!(matching[1].contains(" response "), "{}", matching[1]);
        for line in matching {
            if line.contains(" request ") {
                assert!(line.contains("request_bytes="));
            }
            if line.contains(" response ") {
                assert!(line.contains("reply_bytes="));
                assert!(line.contains("duration_ms="));
            }
        }
    }
}

async fn raw_ws_handshake(addr: SocketAddr, auth: Option<&str>) -> (String, BufReader<TcpStream>) {
    let (status, reader, _) = raw_ws_handshake_with(addr, auth, &[]).await;
    (status, reader)
}

async fn raw_ws_handshake_with(
    addr: SocketAddr,
    auth: Option<&str>,
    extra_headers: &[(&str, &str)],
) -> (String, BufReader<TcpStream>, HeaderMap) {
    let mut stream = TcpStream::connect(addr).await.unwrap();
    let key = "dGhlIHNhbXBsZSBub25jZQ==";
    let mut req = format!(
        "GET /v1/responses HTTP/1.1\r\nHost: {addr}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
    );
    if let Some(tok) = auth {
        req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
    }
    for (name, value) in extra_headers {
        req.push_str(&format!("{name}: {value}\r\n"));
    }
    req.push_str("\r\n");
    stream.write_all(req.as_bytes()).await.unwrap();

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    reader.read_line(&mut status_line).await.unwrap();
    let expected_accept = derive_accept_key(key.as_bytes());
    let mut saw_accept = false;
    let mut headers = HeaderMap::new();
    let mut content_length = 0usize;
    loop {
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        if line == "\r\n" || line.is_empty() {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            let name = http::HeaderName::from_bytes(k.trim().as_bytes()).unwrap();
            let value = http::HeaderValue::from_str(v.trim()).unwrap();
            if name == "sec-websocket-accept" {
                assert_eq!(v.trim(), expected_accept);
                saw_accept = true;
            }
            if name == "content-length" {
                content_length = v.trim().parse().unwrap_or(0);
            }
            headers.append(name, value);
        }
    }
    if status_line.contains("101") {
        assert!(saw_accept, "missing Sec-WebSocket-Accept on 101");
    } else if content_length > 0 {
        let mut body = vec![0u8; content_length];
        reader.read_exact(&mut body).await.unwrap();
    }
    (status_line, reader, headers)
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

// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

#![forbid(unsafe_code)]

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use clap::Parser;
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper_util::rt::TokioIo;
use tokio::net::TcpListener;
use tokio::sync::watch;

use flare_glp_proxy::{Config, Proxy, TrustedProxies, parse_duration, parse_trusted_proxies};

#[derive(Debug, Parser)]
#[command(
    name = "flare-glp-proxy",
    version,
    about = "Fail-closed HTTP/SSE/WebSocket model-alias proxy injecting Helios core_parameters for GLP steering"
)]
struct Args {
    /// Socket address to listen on.
    #[arg(long, default_value = "0.0.0.0:8000")]
    listen: String,

    /// Upstream Helios/Flare HTTP base URL.
    #[arg(long, default_value = "http://127.0.0.1:18000")]
    upstream: String,

    /// Primary unsteered served model name.
    #[arg(long)]
    primary_model: String,

    /// Steered model alias name.
    #[arg(long)]
    steered_model: String,

    /// Helios core_parameters key controlling steering scale.
    #[arg(long, default_value = "steering_scale")]
    param_name: String,

    /// Default steering scale injected for steered model requests.
    #[arg(long, default_value_t = 1.0)]
    steered_alpha: f64,

    /// Honor explicit caller core_parameters.<param-name> on steered requests.
    #[arg(long, default_value_t = true, action = clap::ArgAction::Set)]
    allow_alpha_override: bool,

    /// Maximum HTTP/WebSocket payload size in bytes.
    #[arg(long, default_value_t = 128 << 20)]
    max_body_bytes: usize,

    /// Optional API key file for startup /v1/models verification.
    #[arg(long)]
    api_key_file: Option<PathBuf>,

    /// Maximum time to wait for upstream /v1/models verification (for example 30s, 30m).
    #[arg(long, default_value = "30s", value_parser = parse_duration)]
    startup_timeout: Duration,

    /// Disable plain stderr request/response logging.
    #[arg(long)]
    no_request_log: bool,

    /// Exact request paths whose landing and completion log lines are suppressed.
    #[arg(
        long = "no-log-path",
        default_value = "/metrics,/health,/v1/models",
        value_delimiter = ','
    )]
    no_log_path: Vec<String>,

    /// Comma-separated trusted proxy IPs/CIDRs whose forwarding headers are honored.
    #[arg(long, default_value = "", value_parser = parse_trusted_proxies)]
    trusted_proxies: TrustedProxies,
}

#[tokio::main]
async fn main() -> ExitCode {
    let args = Args::parse();

    let startup_api_key = match args.api_key_file {
        Some(ref path) => match std::fs::read_to_string(path) {
            Ok(raw) => Some(raw.trim().to_owned()),
            Err(e) => {
                eprintln!(
                    "flare-glp-proxy: failed reading --api-key-file {:?}: {e}",
                    path
                );
                return ExitCode::from(2);
            }
        },
        None => None,
    };

    let request_log = !args.no_request_log;
    let proxy = match Proxy::new(Config {
        upstream: args.upstream.clone(),
        primary_model: args.primary_model.clone(),
        steered_model: args.steered_model.clone(),
        param_name: args.param_name.clone(),
        steered_alpha: args.steered_alpha,
        allow_alpha_override: args.allow_alpha_override,
        max_body_bytes: args.max_body_bytes,
        startup_api_key,
        request_log,
        no_log_path: args.no_log_path,
        trusted_proxies: args.trusted_proxies.clone(),
    }) {
        Ok(p) => Arc::new(p),
        Err(e) => {
            eprintln!("flare-glp-proxy: invalid configuration: {e}");
            return ExitCode::from(2);
        }
    };

    if let Err(e) = proxy.verify_upstream_steering(args.startup_timeout).await {
        eprintln!("flare-glp-proxy: {e}");
        return ExitCode::from(2);
    }

    let listener = match TcpListener::bind(&args.listen).await {
        Ok(l) => l,
        Err(e) => {
            eprintln!("flare-glp-proxy: listen {} failed: {e}", args.listen);
            return ExitCode::from(2);
        }
    };
    let bound_addr = listener
        .local_addr()
        .map(|a| a.to_string())
        .unwrap_or_else(|_| args.listen.clone());

    eprintln!(
        "flare-glp-proxy: listening on {bound_addr} -> {} (primary={:?}, steered={:?}, {}={}, allow_override={}, request_log={})",
        args.upstream,
        args.primary_model,
        args.steered_model,
        args.param_name,
        args.steered_alpha,
        args.allow_alpha_override,
        request_log
    );

    let (shutdown_tx, shutdown_rx) = watch::channel(false);
    let mut active_tasks = tokio::task::JoinSet::new();

    loop {
        tokio::select! {
            _ = shutdown_signal() => {
                eprintln!("flare-glp-proxy: shutting down gracefully");
                let _ = shutdown_tx.send(true);
                break;
            }
            accepted = listener.accept() => {
                while active_tasks.try_join_next().is_some() {}
                let (stream, peer) = match accepted {
                    Ok(pair) => pair,
                    Err(e) => {
                        eprintln!("flare-glp-proxy: accept error: {e}");
                        continue;
                    }
                };
                let _ = stream.set_nodelay(true);
                let proxy = Arc::clone(&proxy);
                let mut rx = shutdown_rx.clone();
                active_tasks.spawn(async move {
                    let io = TokioIo::new(stream);
                    let svc = service_fn(move |req| {
                        let proxy = Arc::clone(&proxy);
                        async move { Ok::<_, std::convert::Infallible>(proxy.handle(req, peer).await) }
                    });
                    let conn = http1::Builder::new()
                        .keep_alive(true)
                        .serve_connection(io, svc)
                        .with_upgrades();
                    tokio::pin!(conn);
                    tokio::select! {
                        res = &mut conn => {
                            let _ = res;
                        }
                        _ = rx.changed() => {
                            conn.as_mut().graceful_shutdown();
                            let _ = tokio::time::timeout(Duration::from_secs(10), conn).await;
                        }
                    }
                });
            }
        }
    }

    let drain = async { while active_tasks.join_next().await.is_some() {} };
    let _ = tokio::time::timeout(Duration::from_secs(10), drain).await;
    ExitCode::SUCCESS
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {}
        _ = terminate => {}
    }
}

#[cfg(test)]
mod tests {
    use super::Args;
    use clap::Parser;

    fn parse(extra: &[&str]) -> Args {
        Args::try_parse_from(
            [
                "flare-glp-proxy",
                "--primary-model",
                "primary",
                "--steered-model",
                "steered",
            ]
            .into_iter()
            .chain(extra.iter().copied()),
        )
        .unwrap()
    }

    #[test]
    fn no_log_path_defaults_and_custom_values() {
        assert_eq!(
            parse(&[]).no_log_path,
            ["/metrics", "/health", "/v1/models"]
        );
        assert_eq!(
            parse(&["--no-log-path", "/internal/status,/v1/models"]).no_log_path,
            ["/internal/status", "/v1/models"]
        );
    }
}

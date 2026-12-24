//! The tokio HTTP/1.1 server: one task per connection, no shared locks.
//! Callers wanting N workers create N listeners on the same SO_REUSEPORT
//! port and call `serve` once each; the kernel load-balances accepts.

use std::collections::HashMap;
use std::io;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use tokio::io::AsyncWriteExt;
use tokio::net::{TcpListener, TcpStream};
use tokio::time::timeout;

use crate::http1::{self, HeadLimits};
use crate::router::{Resolution, Router};
use crate::types::{Request, Response};
use crate::ws::{self, WebSocket};

#[derive(Clone)]
pub struct ServerConfig {
    pub max_body: usize,
    pub header_timeout: Duration,
    pub idle_timeout: Duration,
    pub max_connections: usize,
    /// Load shedding: when the busy count reaches this fraction of
    /// max_connections, new connections get 503 immediately (tier 1).
    pub shed_at: f64,
}

impl Default for ServerConfig {
    fn default() -> Self {
        ServerConfig {
            max_body: 16 * 1024 * 1024,
            header_timeout: Duration::from_secs(10),
            idle_timeout: Duration::from_secs(65),
            max_connections: 100_000,
            shed_at: 0.95,
        }
    }
}

pub async fn serve(
    listener: TcpListener,
    router: Arc<Router>,
    config: ServerConfig,
) -> io::Result<()> {
    let busy = Arc::new(AtomicUsize::new(0));
    let limits = HeadLimits {
        max_line: 16 * 1024,
        max_headers: 128,
        max_body: config.max_body,
    };
    loop {
        let (stream, _peer) = listener.accept().await?;
        let current = busy.load(Ordering::Relaxed);
        let shedding = current as f64 >= config.max_connections as f64 * config.shed_at
            || current >= config.max_connections;
        if shedding {
            let mut stream = stream;
            let _ = stream
                .write_all(
                    b"HTTP/1.1 503 Service Unavailable\r\nconnection: close\r\ncontent-length: 0\r\n\r\n",
                )
                .await;
            continue;
        }
        busy.fetch_add(1, Ordering::Relaxed);
        let router = router.clone();
        let config = config.clone();
        let limits = limits.clone();
        let busy = busy.clone();
        tokio::spawn(async move {
            let _ = handle_connection(stream, router, config, limits).await;
            busy.fetch_sub(1, Ordering::Relaxed);
        });
    }
}

async fn handle_connection(
    stream: TcpStream,
    router: Arc<Router>,
    config: ServerConfig,
    limits: HeadLimits,
) -> io::Result<()> {
    stream.set_nodelay(true).ok();
    let (reader, mut writer) = stream.into_split();
    // One buffered reader for the connection's life: leftover bytes from a
    // head read feed the body / next pipelined request / websocket upgrade.
    let mut reader = http1::ConnReader::new(reader);
    let mut first = true;
    loop {
        let t = if first { config.header_timeout } else { config.idle_timeout };
        first = false;
        let head = match timeout(t, http1::read_head(&mut reader, &limits)).await {
            Err(_) => return Ok(()),
            Ok(Err(e)) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(()),
            Ok(Err(e)) => {
                let _ = quick_error(&mut writer, 400, &e.to_string()).await;
                return Ok(());
            }
            Ok(Ok(None)) => return Ok(()),
            Ok(Ok(Some(head))) => head,
        };

        let keep_alive = wants_keep_alive(&head);
        let head_only = head.method.eq_ignore_ascii_case("HEAD");
        let (path, raw_query) = split_target(&head.target);
        let decoded_path = http1::percent_decode(&path);
        let query = http1::parse_query(&raw_query);

        match router.resolve(&head.method, decoded_path.clone()) {
            Resolution::NotFound => {
                let mut response = Response::new(404).json("{\"error\":\"Not Found\"}");
                http1::write_response(&mut writer, &mut response, false, head_only).await?;
                return Ok(());
            }
            Resolution::MethodNotAllowed(allowed) => {
                let allow = allowed.join(", ");
                if head.method.eq_ignore_ascii_case("OPTIONS") {
                    let mut response = Response::new(200).with_header("allow", &allow);
                    http1::write_response(&mut writer, &mut response, false, false).await?;
                    return Ok(());
                } else {
                    let mut response = Response::new(405)
                        .with_header("allow", &allow)
                        .json("{\"error\":\"Method Not Allowed\"}");
                    http1::write_response(&mut writer, &mut response, false, head_only).await?;
                    return Ok(());
                }
            }
            Resolution::MatchWs(ws_handler, params) => {
                if !ws::is_upgrade(&head.headers) {
                    let mut response =
                        Response::new(400).json("{\"error\":\"expected websocket upgrade\"}");
                    http1::write_response(&mut writer, &mut response, false, false).await?;
                    return Ok(());
                }
                let request = build_request(head, decoded_path, raw_query, query, Vec::new(), params);
                let (reader, pending) = reader.into_parts();
                let ws = WebSocket::with_pending(reader, writer, pending);
                if let Ok(ws) = ws.accept(&request).await {
                    ws_handler(request, ws).await;
                }
                return Ok(());
            }
            Resolution::Match(handler, params) => {
                if head
                    .headers
                    .iter()
                    .any(|(k, v)| k.eq_ignore_ascii_case("expect") && v.eq_ignore_ascii_case("100-continue"))
                {
                    writer.write_all(b"HTTP/1.1 100 Continue\r\n\r\n").await?;
                }
                let body = match timeout(t, http1::read_body(&mut reader, &head, &limits)).await {
                    Err(_) => {
                        let _ = quick_error(&mut writer, 408, "timed out reading body").await;
                        return Ok(());
                    }
                    Ok(Err(e)) if e.kind() == io::ErrorKind::InvalidData => {
                        let _ = quick_error(&mut writer, 413, "body too large or malformed").await;
                        return Ok(());
                    }
                    Ok(Err(_)) => return Ok(()),
                    Ok(Ok(body)) => body,
                };
                let request = build_request(head, decoded_path, raw_query, query, body, params);
                let mut response = handler(request).await;
                let close_after = matches!(&response.body, crate::types::Body::Stream(_))
                    && !head_only
                    && !matches!(response.status, 100..=199 | 204 | 304);
                http1::write_response(&mut writer, &mut response, keep_alive, head_only).await?;
                if !keep_alive || close_after {
                    return Ok(());
                }
            }
        }
    }
}

fn build_request(
    head: http1::Head,
    decoded_path: String,
    raw_query: String,
    query: HashMap<String, String>,
    body: Vec<u8>,
    params: Vec<(String, String)>,
) -> Request {
    Request {
        method: head.method,
        path: decoded_path,
        raw_query,
        query,
        headers: head.headers,
        params,
        body,
        version: head.version,
    }
}

fn split_target(target: &str) -> (String, String) {
    match target.split_once('?') {
        Some((p, q)) => (p.to_string(), q.to_string()),
        None => (target.to_string(), String::new()),
    }
}

fn wants_keep_alive(head: &http1::Head) -> bool {
    let connection = head
        .headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case("connection"))
        .map(|(_, v)| v.to_ascii_lowercase())
        .unwrap_or_default();
    if head.version == (1, 0) {
        connection.contains("keep-alive")
    } else {
        !connection.contains("close")
    }
}

async fn quick_error<W: tokio::io::AsyncWrite + Unpin>(
    writer: &mut W,
    status: u16,
    message: &str,
) -> io::Result<()> {
    let body = format!("{{\"error\":\"{}\"}}", message.replace('"', "'"));
    let text = format!(
        "HTTP/1.1 {status} \r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
        body.len()
    );
    writer.write_all(text.as_bytes()).await?;
    writer.flush().await
}

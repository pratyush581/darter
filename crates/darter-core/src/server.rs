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
    /// Hard limit: at or above this busy count, new connections get an
    /// immediate 503 (tier 2, minimal).
    pub max_connections: usize,
    /// Soft limit: at or above this busy count, the server is degraded
    /// (tier 1) and new connections wait in the admission queue.
    pub soft_limit: usize,
    /// How long a connection may wait in the admission queue for a slot
    /// before it is shed with 503.
    pub queue_ttl: Duration,
}

impl Default for ServerConfig {
    fn default() -> Self {
        ServerConfig {
            max_body: 16 * 1024 * 1024,
            header_timeout: Duration::from_secs(10),
            idle_timeout: Duration::from_secs(65),
            max_connections: 100_000,
            soft_limit: 50_000,
            queue_ttl: Duration::from_secs(2),
        }
    }
}

/// The shedding tier for a given busy count: 0 full, 1 degraded, 2 minimal.
fn load_level_of(busy: &AtomicUsize, config: &ServerConfig) -> u8 {
    let current = busy.load(Ordering::Relaxed);
    if current >= config.max_connections {
        2
    } else if current >= config.soft_limit {
        1
    } else {
        0
    }
}

/// Admission gate.
///
/// - below the soft limit: admitted immediately (tier 0)
/// - between soft and hard: the connection waits in a short TTL queue for a
///   slot to free up (tier 1); if the TTL expires it is shed with 503
/// - at the hard limit: shed with 503 immediately (tier 2)
async fn admit_connection(busy: &AtomicUsize, config: &ServerConfig) -> bool {
    let mut current = busy.load(Ordering::Relaxed);
    if current >= config.max_connections {
        return false; // tier 2: immediate 503
    }
    if current < config.soft_limit && try_admit(busy, config.max_connections) {
        return true; // tier 0: admitted
    }
    // tier 1: TTL admission queue
    let deadline = tokio::time::Instant::now() + config.queue_ttl;
    loop {
        if try_admit(busy, config.max_connections) {
            return true;
        }
        if tokio::time::Instant::now() >= deadline {
            return false;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

fn try_admit(busy: &AtomicUsize, hard_limit: usize) -> bool {
    loop {
        let current = busy.load(Ordering::Relaxed);
        if current >= hard_limit {
            return false;
        }
        match busy.compare_exchange(
            current,
            current + 1,
            Ordering::Relaxed,
            Ordering::Relaxed,
        ) {
            Ok(_) => return true,
            Err(_) => continue,
        }
    }
}

async fn reject_503(mut stream: TcpStream) {
    let _ = stream
        .write_all(
            b"HTTP/1.1 503 Service Unavailable\r\nconnection: close\r\ncontent-length: 0\r\n\r\n",
        )
        .await;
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
        let router = router.clone();
        let config = config.clone();
        let limits = limits.clone();
        let busy = busy.clone();
        tokio::spawn(async move {
            // admission happens inside the task so the accept loop never
            // blocks behind the TTL queue
            if !admit_connection(&busy, &config).await {
                reject_503(stream).await;
                return;
            }
            let _ = handle_connection(stream, router, config, limits, busy.clone()).await;
            busy.fetch_sub(1, Ordering::Relaxed);
        });
    }
}

async fn handle_connection(
    stream: TcpStream,
    router: Arc<Router>,
    config: ServerConfig,
    limits: HeadLimits,
    busy: Arc<AtomicUsize>,
) -> io::Result<()> {
    stream.set_nodelay(true).ok();
    let (mut reader, mut writer) = stream.into_split();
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
        let level = load_level_of(&busy, &config);

        match router.resolve(&head.method, decoded_path.clone()) {
            Resolution::NotFound => {
                let mut response = Response::new(404).json("{\"error\":\"Not Found\"}".into());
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
                        .json("{\"error\":\"Method Not Allowed\"}".into());
                    http1::write_response(&mut writer, &mut response, false, head_only).await?;
                    return Ok(());
                }
            }
            Resolution::MatchWs(ws_handler, params) => {
                if !ws::is_upgrade(&head.headers) {
                    let mut response =
                        Response::new(400).json("{\"error\":\"expected websocket upgrade\"}".into());
                    http1::write_response(&mut writer, &mut response, false, false).await?;
                    return Ok(());
                }
                let request =
                    build_request(head, decoded_path, raw_query, query, Vec::new(), params, level);
                let ws = WebSocket::new(reader, writer);
                match ws.accept(&request).await {
                    Ok(ws) => ws_handler(request, ws).await,
                    Err(_) => {}
                }
                return Ok(());
            }
            Resolution::MatchStream(handler, params, route_cap) => {
                // Streaming route: the body is pumped from the socket chunk
                // by chunk into a bounded channel while the handler runs, so
                // a guard can reject an oversized upload mid-flight instead
                // of after the whole body was buffered. The connection is
                // not reused afterwards.
                let cap = route_cap.unwrap_or(0).max(config.max_body);
                return handle_streaming_request(
                    head, reader, writer, handler, params, decoded_path, raw_query,
                    query, cap, level,
                )
                .await;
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
                let request =
                    build_request(head, decoded_path, raw_query, query, body, params, level);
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
    load_level: u8,
) -> Request {
    Request {
        method: head.method,
        path: decoded_path,
        raw_query,
        query,
        headers: head.headers,
        params,
        body,
        body_stream_rx: None,
        load_level,
        version: head.version,
    }
}

/// Streaming request path: spawns a pump that reads the body off the socket
/// into a bounded channel (Content-Length or chunked framing, capped), hands
/// the channel to the handler, writes the response, and closes — the
/// connection is not reused.
#[allow(clippy::too_many_arguments)]
async fn handle_streaming_request(
    head: http1::Head,
    mut reader: tokio::net::tcp::OwnedReadHalf,
    writer: &mut tokio::net::tcp::OwnedWriteHalf,
    handler: crate::router::BoxedHandler,
    params: Vec<(String, String)>,
    decoded_path: String,
    raw_query: String,
    query: HashMap<String, String>,
    cap: usize,
    load_level: u8,
) -> io::Result<()> {
    if head
        .headers
        .iter()
        .any(|(k, v)| k.eq_ignore_ascii_case("expect") && v.eq_ignore_ascii_case("100-continue"))
    {
        writer.write_all(b"HTTP/1.1 100 Continue\r\n\r\n").await?;
    }
    let (tx, rx) = tokio::sync::mpsc::channel::<crate::types::BodyChunk>(8);
    let chunked = head
        .headers
        .iter()
        .any(|(k, v)| k.eq_ignore_ascii_case("transfer-encoding") && v.to_ascii_lowercase().contains("chunked"));
    let content_length: Option<usize> = head
        .headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case("content-length"))
        .and_then(|(_, v)| v.trim().parse().ok());
    let pump = tokio::spawn(pump_request_body(reader, chunked, content_length, cap, tx));

    let request = Request {
        method: head.method,
        path: decoded_path,
        raw_query,
        query,
        headers: head.headers,
        params,
        body: Vec::new(),
        body_stream_rx: Some(std::sync::Arc::new(tokio::sync::Mutex::new(rx))),
        load_level,
        version: head.version,
    };
    let mut response = handler(request).await;
    let _ = pump.abort(); // handler done (or gave up early): stop reading
    http1::write_response(writer, &mut response, false, false).await
}

/// Reads the request body from the socket and sends chunks into `tx`.
/// Enforces `cap` (total bytes) — on overflow it sends an Err("payload too
/// large") chunk and stops; the connection is closed right after the
/// response, so leftover bytes need no draining.
async fn pump_request_body(
    mut reader: tokio::net::tcp::OwnedReadHalf,
    chunked: bool,
    content_length: Option<usize>,
    cap: usize,
    tx: tokio::sync::mpsc::Sender<crate::types::BodyChunk>,
) {
    let _ = pump_inner(&mut reader, chunked, content_length, cap, &tx).await;
}

async fn pump_inner(
    reader: &mut tokio::net::tcp::OwnedReadHalf,
    chunked: bool,
    content_length: Option<usize>,
    cap: usize,
    tx: &tokio::sync::mpsc::Sender<crate::types::BodyChunk>,
) -> io::Result<()> {
    let too_large = || {
        io::Error::new(io::ErrorKind::InvalidData, "payload too large")
    };
    let mut total = 0usize;
    if !chunked {
        let remaining = content_length.unwrap_or(0);
        let mut left = remaining;
        while left > 0 {
            let want = left.min(64 * 1024);
            let mut chunk = vec![0u8; want];
            reader.read_exact(&mut chunk).await?;
            left -= want;
            total += want;
            if total > cap {
                let _ = tx.send(Err(too_large())).await;
                return Ok(());
            }
            if tx.send(Ok(chunk)).await.is_err() {
                return Ok(()); // consumer went away
            }
        }
        return Ok(());
    }
    // chunked framing
    loop {
        let line = http1::read_crlf_line(reader, 1024).await?;
        let Some(line) = line else { return Ok(()) };
        let text = String::from_utf8_lossy(&line);
        let size = usize::from_str_radix(text.split(';').next().unwrap_or("").trim(), 16)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "bad chunk size"))?;
        if size == 0 {
            // trailers until the empty line
            loop {
                match http1::read_crlf_line(reader, 1024).await? {
                    None => break,
                    Some(t) if t.is_empty() || t == b"\r" => break,
                    Some(_) => continue,
                }
            }
            return Ok(());
        }
        let mut left = size;
        while left > 0 {
            let want = left.min(64 * 1024);
            let mut piece = vec![0u8; want];
            reader.read_exact(&mut piece).await?;
            left -= want;
            total += want;
            if total > cap {
                let _ = tx.send(Err(too_large())).await;
                return Ok(());
            }
            if tx.send(Ok(piece)).await.is_err() {
                return Ok(());
            }
        }
        let mut terminator = [0u8; 2];
        reader.read_exact(&mut terminator).await?;
        if &terminator != b"\r\n" {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "bad chunk terminator"));
        }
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

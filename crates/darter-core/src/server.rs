//! The tokio HTTP/1.1 server: one task per connection, no shared locks.
//! For multi-worker serving, create one listener per worker with
//! [`reuseport_listener`] on the same address and call `serve` once per
//! worker (process or thread); the kernel load-balances accepts via
//! SO_REUSEPORT. `serve_with_shutdown` stops accepting when the shutdown
//! future resolves, closes idle keep-alive connections, lets in-flight
//! requests finish (streamed responses end cleanly), and force-closes
//! whatever is left after `shutdown_timeout`.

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
    /// Load shedding tiers, by live connection count:
    ///   busy <  shed_at * max_connections  -> admit immediately
    ///   shed_at*max <= busy < max          -> queue up to queue_timeout
    ///                                         for busy to drop below the
    ///                                         soft limit (TTL queue);
    ///                                         max_connections therefore
    ///                                         caps admitted + queued
    ///   busy >= max, or queue TTL expires  -> 503 + Retry-After
    /// Degrade instead of dying; queued connections hold no handler,
    /// no buffers beyond the socket itself.
    pub shed_at: f64,
    pub queue_timeout: Duration,
    /// Graceful-shutdown drain deadline: in-flight connections get
    /// this long to finish before being force-closed.
    pub shutdown_timeout: Duration,
    /// RFC 7807 problem+json bodies for core-generated errors
    /// (404/405/413/400/503); false restores legacy {"error": ...}.
    pub problem_details: bool,
}

impl Default for ServerConfig {
    fn default() -> Self {
        ServerConfig {
            max_body: 16 * 1024 * 1024,
            header_timeout: Duration::from_secs(10),
            idle_timeout: Duration::from_secs(65),
            max_connections: 100_000,
            shed_at: 0.95,
            queue_timeout: Duration::from_secs(2),
            shutdown_timeout: Duration::from_secs(10),
            problem_details: true,
        }
    }
}

/// Listen backlog for every listener darter binds. tokio's
/// `TcpListener::bind` uses 1024 and asyncio's default is 100; a burst
/// of new connections beyond the backlog drops SYNs and the client
/// retransmits after ~1s, which is a pure tail-latency cliff. The
/// kernel caps this at net.core.somaxconn.
pub const LISTEN_BACKLOG: u32 = 4096;

/// Bind a TCP listener with SO_REUSEPORT (Unix) so N worker processes /
/// threads can share one port; the kernel load-balances accepts. On
/// non-Unix this is a plain bind (second bind will fail with AddrInUse).
pub fn reuseport_listener(addr: std::net::SocketAddr) -> io::Result<TcpListener> {
    bind_listener(addr, true)
}

/// Bind a TCP listener with the shared backlog (and SO_REUSEPORT when
/// `reuse_port`), instead of tokio's default-backlog `bind`.
pub fn bind_listener(addr: std::net::SocketAddr, reuse_port: bool) -> io::Result<TcpListener> {
    let socket = if addr.is_ipv6() {
        tokio::net::TcpSocket::new_v6()?
    } else {
        tokio::net::TcpSocket::new_v4()?
    };
    socket.set_reuseaddr(true)?;
    #[cfg(unix)]
    if reuse_port {
        socket.set_reuseport(true)?;
    }
    #[cfg(not(unix))]
    let _ = reuse_port;
    socket.bind(addr)?;
    socket.listen(LISTEN_BACKLOG)
}

pub async fn serve(
    listener: TcpListener,
    router: Arc<Router>,
    config: ServerConfig,
) -> io::Result<()> {
    serve_with_shutdown(listener, router, config, std::future::pending()).await
}

/// Like [`serve`], but stops accepting when `shutdown` resolves,
/// then drains: idle keep-alive connections close immediately,
/// in-flight requests finish their current response, streamed
/// responses terminate cleanly, and anything still running after
/// `config.shutdown_timeout` is force-closed (task abort).
pub async fn serve_with_shutdown<F>(
    listener: TcpListener,
    router: Arc<Router>,
    config: ServerConfig,
    shutdown: F,
) -> io::Result<()>
where
    F: std::future::Future<Output = ()> + Send,
{
    tokio::pin!(shutdown);
    let admission = Arc::new(Admission::new(&config));
    let limits = HeadLimits {
        max_line: 16 * 1024,
        max_headers: 128,
        max_body: config.max_body,
    };
    let (shutdown_tx, shutdown_rx) = tokio::sync::watch::channel(false);
    let mut connections = tokio::task::JoinSet::new();
    loop {
        // Reap finished connection tasks so the set stays bounded.
        while connections.try_join_next().is_some() {}
        let (stream, _peer) = tokio::select! {
            accepted = listener.accept() => accepted?,
            _ = &mut shutdown => break,
        };
        // Admission runs in the connection task: queueing one connection
        // must never block accepting (and shedding) the next.
        let router = router.clone();
        let config = config.clone();
        let limits = limits.clone();
        let admission = admission.clone();
        let shutdown_rx = shutdown_rx.clone();
        connections.spawn(async move {
            let mut stream = stream;
            match admission.acquire(config.queue_timeout).await {
                AdmissionOutcome::Admitted => {
                    let _ = handle_connection(
                        stream, router, config, limits, shutdown_rx,
                    )
                    .await;
                    admission.release();
                }
                AdmissionOutcome::Shed => {
                    let body = error_body(
                        config.problem_details, 503, "Service Unavailable",
                        None,
                    );
                    let content_type = error_content_type(config.problem_details);
                    stream.set_nodelay(true).ok();
                    let _ = stream
                        .write_all(
                            format!(
                                "HTTP/1.1 503 Service Unavailable\r\nretry-after: 1\r\nconnection: close\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\n\r\n{body}",
                                body.len()
                            )
                            .as_bytes(),
                        )
                        .await;
                }
            }
        });
    }
    // Stop accepting (listener drops here) and signal connections:
    // idle ones close, busy ones finish the current response.
    drop(listener);
    let _ = shutdown_tx.send(true);
    let drain = async {
        while connections.join_next().await.is_some() {}
    };
    if tokio::time::timeout(config.shutdown_timeout, drain)
        .await
        .is_err()
    {
        connections.abort_all();
        while connections.join_next().await.is_some() {}
    }
    Ok(())
}

/// RFC 7807 body (or the legacy {"error": ...} body when disabled).
/// The `error` member mirrors detail for legacy clients, matching the
/// Python layer.
pub fn error_body(
    problem_details: bool,
    status: u16,
    detail: &str,
    instance: Option<&str>,
) -> String {
    if !problem_details {
        return format!("{{\"error\":\"{}\"}}", json_escape(detail));
    }
    let title = match status {
        400 => "Bad Request",
        404 => "Not Found",
        405 => "Method Not Allowed",
        408 => "Request Timeout",
        413 => "Payload Too Large",
        500 => "Internal Server Error",
        503 => "Service Unavailable",
        _ => "Error",
    };
    let mut body = format!(
        "{{\"type\":\"about:blank\",\"title\":\"{title}\",\"status\":{status},\"detail\":\"{}\",\"error\":\"{}\"",
        json_escape(detail),
        json_escape(detail)
    );
    if let Some(instance) = instance {
        body.push_str(&format!(",\"instance\":\"{}\"", json_escape(instance)));
    }
    body.push('}');
    body
}

pub fn error_content_type(problem_details: bool) -> &'static str {
    if problem_details {
        "application/problem+json"
    } else {
        "application/json"
    }
}

fn json_escape(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            ch if (ch as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", ch as u32))
            }
            ch => out.push(ch),
        }
    }
    out
}

fn error_response(
    config: &ServerConfig,
    status: u16,
    detail: &str,
    instance: Option<&str>,
) -> Response {
    Response::new(status).with_bytes(
        error_content_type(config.problem_details),
        error_body(config.problem_details, status, detail, instance).into_bytes(),
    )
}

async fn handle_connection(
    stream: TcpStream,
    router: Arc<Router>,
    config: ServerConfig,
    limits: HeadLimits,
    mut shutdown_rx: tokio::sync::watch::Receiver<bool>,
) -> io::Result<()> {
    stream.set_nodelay(true).ok();
    let peer = stream.peer_addr().ok();
    let (reader, mut writer) = stream.into_split();
    // One buffered reader for the connection's life: leftover bytes from a
    // head read feed the body / next pipelined request / websocket upgrade.
    let mut reader = http1::ConnReader::new(reader);
    // Scratch buffers reused across keep-alive requests on this
    // connection instead of allocating a line/head String per request.
    let mut line_buf: Vec<u8> = Vec::with_capacity(128);
    let mut head_buf = String::with_capacity(256);
    let mut first = true;
    loop {
        if *shutdown_rx.borrow() && !first {
            return Ok(()); // drained: no new request on this connection
        }
        let t = if first { config.header_timeout } else { config.idle_timeout };
        first = false;
        let head_result = {
            let head_read = timeout(
                t,
                http1::read_head_into(&mut reader, &limits, &mut line_buf),
            );
            tokio::pin!(head_read);
            tokio::select! {
                result = &mut head_read => result,
                _ = shutdown_rx.changed() => {
                    match timeout(Duration::from_millis(250), &mut head_read).await {
                        Ok(result) => result,
                        Err(_) => return Ok(()),
                    }
                }
            }
        };
        let head = match head_result {
            Err(_) => return Ok(()),
            Ok(Err(e)) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(()),
            Ok(Err(e)) => {
                let _ = quick_error(&mut writer, &config, 400, &e.to_string()).await;
                return Ok(());
            }
            Ok(Ok(None)) => return Ok(()),
            Ok(Ok(Some(head))) => head,
        };

        let keep_alive = wants_keep_alive(&head);
        let head_only = head.method.eq_ignore_ascii_case("HEAD");
        let (path, raw_query) = split_target(&head.target);
        let decoded_path = http1::percent_decode(&path);
        // Query parsing is deferred until a handler route matches: the
        // static fast path and 404/405 never pay for it.

        match router.resolve(&head.method, &decoded_path) {
            Resolution::NotFound => {
                let mut response =
                    error_response(&config, 404, "Not Found", Some(&decoded_path));
                http1::write_response_into(&mut writer, &mut response, false, head_only, &mut head_buf).await?;
                return Ok(());
            }
            Resolution::MethodNotAllowed(allowed) => {
                let allow = allowed.join(", ");
                if head.method.eq_ignore_ascii_case("OPTIONS") {
                    let mut response = Response::new(200).with_header("allow", &allow);
                    http1::write_response_into(&mut writer, &mut response, false, false, &mut head_buf).await?;
                    return Ok(());
                } else {
                    let mut response =
                        error_response(&config, 405, "Method Not Allowed", Some(&decoded_path))
                            .with_header("allow", &allow);
                    http1::write_response_into(&mut writer, &mut response, false, head_only, &mut head_buf).await?;
                    return Ok(());
                }
            }
            Resolution::MatchWs(route_id, ws_handler, params) => {
                if !ws::is_upgrade(&head.headers) {
                    let mut response = error_response(
                        &config, 400, "expected websocket upgrade",
                        Some(&decoded_path),
                    );
                    http1::write_response_into(&mut writer, &mut response, false, false, &mut head_buf).await?;
                    return Ok(());
                }
                let query = http1::parse_query(&raw_query);
                let request = build_request(
                    head, route_id, decoded_path, raw_query, query, Vec::new(), params,
                    peer,
                );
                let (reader, pending) = reader.into_parts();
                let ws = WebSocket::with_pending(reader, writer, pending);
                if let Ok(ws) = ws.accept(&request).await {
                    ws_handler(request, ws).await;
                }
                return Ok(());
            }
            Resolution::Static(_route_id, static_response, _params) => {
                // Fast path: no handler call, no query parse. A request
                // body, if any, is drained so keep-alive stays framed.
                if head
                    .headers
                    .iter()
                    .any(|(k, v)| k.eq_ignore_ascii_case("expect") && v.eq_ignore_ascii_case("100-continue"))
                {
                    writer.write_all(b"HTTP/1.1 100 Continue\r\n\r\n").await?;
                }
                match timeout(t, http1::read_body(&mut reader, &head, &limits)).await {
                    Ok(Ok(_drained)) => {}
                    _ => return Ok(()),
                }
                let mut response = static_response.to_response();
                http1::write_response_into(&mut writer, &mut response, keep_alive, head_only, &mut head_buf).await?;
                if !keep_alive {
                    return Ok(());
                }
            }
            Resolution::Match(route_id, handler, params) => {
                if head
                    .headers
                    .iter()
                    .any(|(k, v)| k.eq_ignore_ascii_case("expect") && v.eq_ignore_ascii_case("100-continue"))
                {
                    writer.write_all(b"HTTP/1.1 100 Continue\r\n\r\n").await?;
                }
                let body = match timeout(t, http1::read_body(&mut reader, &head, &limits)).await {
                    Err(_) => {
                        let _ = quick_error(
                            &mut writer, &config, 408, "timed out reading body",
                        )
                        .await;
                        return Ok(());
                    }
                    Ok(Err(e)) if e.kind() == io::ErrorKind::InvalidData => {
                        let _ = quick_error(
                            &mut writer, &config, 413,
                            "body too large or malformed",
                        )
                        .await;
                        return Ok(());
                    }
                    Ok(Err(_)) => return Ok(()),
                    Ok(Ok(body)) => body,
                };
                let query = http1::parse_query(&raw_query);
                let request = build_request(
                    head, route_id, decoded_path, raw_query, query, body, params, peer,
                );
                let mut response = handler(request).await;
                let close_after = matches!(&response.body, crate::types::Body::Stream(_))
                    && !head_only
                    && !matches!(response.status, 100..=199 | 204 | 304);
                http1::write_response_with_shutdown(
                    &mut writer, &mut response, keep_alive, head_only,
                    Some(&mut shutdown_rx), &mut head_buf,
                )
                .await?;
                if !keep_alive || close_after {
                    return Ok(());
                }
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn build_request(
    head: http1::Head,
    route_id: usize,
    decoded_path: String,
    raw_query: String,
    query: HashMap<String, String>,
    body: Vec<u8>,
    params: Vec<(String, String)>,
    client_addr: Option<std::net::SocketAddr>,
) -> Request {
    Request {
        route_id: Some(route_id),
        method: head.method,
        path: decoded_path,
        raw_query,
        query,
        headers: head.headers,
        params,
        body,
        version: head.version,
        client_addr,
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
    config: &ServerConfig,
    status: u16,
    message: &str,
) -> io::Result<()> {
    let body = error_body(config.problem_details, status, message, None);
    let text = format!(
        "HTTP/1.1 {status} \r\ncontent-type: {}\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
        error_content_type(config.problem_details),
        body.len()
    );
    writer.write_all(text.as_bytes()).await?;
    writer.flush().await
}

/// Connection admission: admit / TTL-queue / shed (see ServerConfig).
pub struct Admission {
    busy: AtomicUsize,
    soft_limit: usize,
    hard_limit: usize,
    freed: tokio::sync::Notify,
}

#[derive(Debug, PartialEq, Eq)]
pub enum AdmissionOutcome {
    Admitted,
    Shed,
}

impl Admission {
    pub fn new(config: &ServerConfig) -> Self {
        Admission {
            busy: AtomicUsize::new(0),
            soft_limit: (config.max_connections as f64 * config.shed_at) as usize,
            hard_limit: config.max_connections,
            freed: tokio::sync::Notify::new(),
        }
    }

    pub fn busy(&self) -> usize {
        self.busy.load(Ordering::Relaxed)
    }

    /// 0 = full service, 1 = queueing tier, 2 = shedding tier.
    pub fn level(&self) -> u8 {
        let busy = self.busy();
        if busy >= self.hard_limit {
            2
        } else if busy >= self.soft_limit {
            1
        } else {
            0
        }
    }

    fn try_admit(&self) -> bool {
        // CAS so concurrent tasks cannot overshoot the hard limit.
        let mut current = self.busy.load(Ordering::Relaxed);
        loop {
            if current >= self.hard_limit {
                return false;
            }
            match self.busy.compare_exchange_weak(
                current,
                current + 1,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => return true,
                Err(actual) => current = actual,
            }
        }
    }

    pub async fn acquire(&self, queue_timeout: Duration) -> AdmissionOutcome {
        if self.busy() < self.soft_limit && self.try_admit() {
            return AdmissionOutcome::Admitted;
        }
        if self.busy() >= self.hard_limit {
            return AdmissionOutcome::Shed;
        }
        // Queue tier: count ourselves against the hard cap while waiting
        // for busy to drop below the soft limit, bounded by the TTL.
        if !self.try_admit() {
            return AdmissionOutcome::Shed;
        }
        let deadline = tokio::time::Instant::now() + queue_timeout;
        loop {
            if self.busy() <= self.soft_limit {
                return AdmissionOutcome::Admitted;
            }
            let notified = self.freed.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            if self.busy() <= self.soft_limit {
                return AdmissionOutcome::Admitted;
            }
            if tokio::time::timeout_at(deadline, notified).await.is_err() {
                self.release();
                return AdmissionOutcome::Shed;
            }
        }
    }

    pub fn release(&self) {
        self.busy.fetch_sub(1, Ordering::Relaxed);
        self.freed.notify_waiters();
    }
}

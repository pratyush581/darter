//! The tokio HTTP/1.1 server: one task per connection, no shared locks.
//! For multi-worker serving, create one listener per worker with
//! [`reuseport_listener`] on the same address and call `serve` once per
//! worker (process or thread); the kernel load-balances accepts via
//! SO_REUSEPORT. `serve_with_shutdown` stops accepting on a signal future
//! and lets in-flight connections finish their current request.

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
        }
    }
}

/// Bind a TCP listener with SO_REUSEPORT (Unix) so N worker processes /
/// threads can share one port; the kernel load-balances accepts. On
/// non-Unix this is a plain bind (second bind will fail with AddrInUse).
pub fn reuseport_listener(addr: std::net::SocketAddr) -> io::Result<TcpListener> {
    let socket = if addr.is_ipv6() {
        tokio::net::TcpSocket::new_v6()?
    } else {
        tokio::net::TcpSocket::new_v4()?
    };
    socket.set_reuseaddr(true)?;
    #[cfg(unix)]
    socket.set_reuseport(true)?;
    socket.bind(addr)?;
    socket.listen(4096)
}

pub async fn serve(
    listener: TcpListener,
    router: Arc<Router>,
    config: ServerConfig,
) -> io::Result<()> {
    serve_with_shutdown(listener, router, config, std::future::pending()).await
}

/// Like [`serve`], but stops accepting when `shutdown` resolves.
/// Already-accepted connections keep running to completion of their
/// current request (their tasks are detached).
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
    loop {
        let (stream, _peer) = tokio::select! {
            accepted = listener.accept() => accepted?,
            _ = &mut shutdown => return Ok(()),
        };
        // Admission runs in the connection task: queueing one connection
        // must never block accepting (and shedding) the next.
        let router = router.clone();
        let config = config.clone();
        let limits = limits.clone();
        let admission = admission.clone();
        tokio::spawn(async move {
            let mut stream = stream;
            match admission.acquire(config.queue_timeout).await {
                AdmissionOutcome::Admitted => {
                    let _ = handle_connection(stream, router, config, limits).await;
                    admission.release();
                }
                AdmissionOutcome::Shed => {
                    let _ = stream
                        .write_all(
                            b"HTTP/1.1 503 Service Unavailable\r\nretry-after: 1\r\nconnection: close\r\ncontent-length: 0\r\n\r\n",
                        )
                        .await;
                }
            }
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
        // Query parsing is deferred until a handler route matches: the
        // static fast path and 404/405 never pay for it.

        match router.resolve(&head.method, &decoded_path) {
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
            Resolution::MatchWs(route_id, ws_handler, params) => {
                if !ws::is_upgrade(&head.headers) {
                    let mut response =
                        Response::new(400).json("{\"error\":\"expected websocket upgrade\"}");
                    http1::write_response(&mut writer, &mut response, false, false).await?;
                    return Ok(());
                }
                let query = http1::parse_query(&raw_query);
                let request = build_request(
                    head, route_id, decoded_path, raw_query, query, Vec::new(), params,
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
                http1::write_response(&mut writer, &mut response, keep_alive, head_only).await?;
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
                let query = http1::parse_query(&raw_query);
                let request =
                    build_request(head, route_id, decoded_path, raw_query, query, body, params);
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
    route_id: usize,
    decoded_path: String,
    raw_query: String,
    query: HashMap<String, String>,
    body: Vec<u8>,
    params: Vec<(String, String)>,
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

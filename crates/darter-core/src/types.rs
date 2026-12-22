//! Request / Response types shared by the server and the bindings.

use std::collections::HashMap;

use futures_core::Stream;

pub type HeaderList = Vec<(String, String)>;

/// One streamed request-body chunk (or an error, e.g. body too large).
pub type BodyChunk = std::io::Result<Vec<u8>>;

/// Shared receiver end of a streaming request body. Rust reads the socket
/// and pumps chunks into the channel; the consumer (the PyO3 bridge or a
/// native handler) pulls them out at its own pace — backpressure is real,
/// the channel is bounded.
pub type SharedBodyRx =
    std::sync::Arc<tokio::sync::Mutex<tokio::sync::mpsc::Receiver<BodyChunk>>>;

/// A parsed request. `body` holds the buffered body; for routes registered
/// as streaming (`Router::add_streaming`), `body_stream_rx` carries the
/// live chunk stream instead and `body` is empty. `load_level` is the
/// server's shedding tier when this request was dispatched: 0 full,
/// 1 degraded (over the soft limit), 2 minimal (at the hard limit).
#[derive(Debug, Clone)]
pub struct Request {
    pub method: String,
    pub path: String,
    pub raw_query: String,
    pub query: HashMap<String, String>,
    pub headers: HeaderList,
    pub params: Vec<(String, String)>,
    pub body: Vec<u8>,
    pub body_stream_rx: Option<SharedBodyRx>,
    pub load_level: u8,
    pub version: (u8, u8),
}

impl Request {
    pub fn header(&self, name: &str) -> Option<&str> {
        let lower = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(k, _)| k.to_ascii_lowercase() == lower)
            .map(|(_, v)| v.as_str())
    }

    pub fn cookie(&self, name: &str) -> Option<String> {
        let raw = self.header("cookie")?;
        for part in raw.split(';') {
            let part = part.trim();
            if let Some((k, v)) = part.split_once('=') {
                if k.trim() == name {
                    return Some(v.trim().to_string());
                }
            }
        }
        None
    }

    pub fn last_event_id(&self) -> Option<String> {
        self.header("last-event-id").map(|s| s.to_string())
    }

    pub fn wants_keep_alive(&self) -> bool {
        let connection = self.header("connection").unwrap_or("").to_ascii_lowercase();
        if self.version.0 == 1 && self.version.1 == 0 {
            connection.contains("keep-alive")
        } else {
            !connection.contains("close")
        }
    }
}

/// A source of response body chunks. Implemented for any
/// `futures_core::Stream<Item = io::Result<Vec<u8>>> + Unpin`.
pub trait ChunkSource: Send {
    fn next_chunk(
        &mut self,
    ) -> std::pin::Pin<
        Box<dyn std::future::Future<Output = Option<std::io::Result<Vec<u8>>>> + Send + '_>,
    >;
}

impl<S> ChunkSource for S
where
    S: Stream<Item = std::io::Result<Vec<u8>>> + Send + Unpin,
{
    fn next_chunk(
        &mut self,
    ) -> std::pin::Pin<
        Box<dyn std::future::Future<Output = Option<std::io::Result<Vec<u8>>>> + Send + '_>,
    > {
        let this = self;
        Box::pin(std::future::poll_fn(move |cx| {
            std::pin::Pin::new(&mut *this).poll_next(cx)
        }))
    }
}

/// Response body: bytes, an async byte stream (chunked out), or empty.
pub enum Body {
    Empty,
    Bytes(Vec<u8>),
    Stream(Box<dyn ChunkSource>),
}

/// An HTTP response.
pub struct Response {
    pub status: u16,
    pub headers: HeaderList,
    pub body: Body,
}

impl Response {
    pub fn new(status: u16) -> Self {
        Response { status, headers: Vec::new(), body: Body::Empty }
    }

    pub fn with_header(mut self, name: &str, value: &str) -> Self {
        self.headers.push((name.to_string(), value.to_string()));
        self
    }

    pub fn with_bytes(mut self, content_type: &str, bytes: Vec<u8>) -> Self {
        self.headers.push(("content-type".into(), content_type.into()));
        self.body = Body::Bytes(bytes);
        self
    }

    pub fn text(self, value: impl Into<String>) -> Self {
        self.with_bytes("text/plain; charset=utf-8", value.into().into_bytes())
    }

    pub fn json(self, value: impl Into<String>) -> Self {
        self.with_bytes("application/json", value.into().into_bytes())
    }

    pub fn html(self, value: impl Into<String>) -> Self {
        self.with_bytes("text/html; charset=utf-8", value.into().into_bytes())
    }

    pub fn stream<S>(mut self, stream: S) -> Self
    where
        S: futures_core::Stream<Item = std::io::Result<Vec<u8>>> + Send + Unpin + 'static,
    {
        self.body = Body::Stream(Box::new(stream));
        self
    }

    pub fn header(&self, name: &str) -> Option<&str> {
        let lower = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(k, _)| k.to_ascii_lowercase() == lower)
            .map(|(_, v)| v.as_str())
    }
}

impl std::fmt::Debug for Response {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Response({}, {} hdrs)", self.status, self.headers.len())
    }
}

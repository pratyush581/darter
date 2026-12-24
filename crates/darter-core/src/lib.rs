//! darter-core: the Darter web framework's Rust core.
//!
//! HTTP/1.1 server, routing, websocket framing, SSE formatting and multipart
//! parsing. No Python here: this crate is usable standalone and is the hot
//! path that `darter-py` drives from Python.

pub mod http1;
pub mod kernel;
pub mod multipart;
pub mod router;
pub mod server;
pub mod sse;
pub mod types;
pub mod ws;

pub use kernel::{
    BeginOutcome, CacheLookup, Decision, FlightRegistry, IdempotencyStore, LruCache,
    StoredResponse, TokenBucketLimiter,
};
pub use multipart::{parse_multipart, Part};
pub use router::{Router, StaticResponse};
pub use server::{serve, ServerConfig};
pub use sse::SseEvent;
pub use types::{Body, Request, Response};
pub use ws::{WebSocket, WsError};

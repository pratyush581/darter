//! darter-core: the Darter web framework's Rust core.
//!
//! HTTP/1.1 server, routing, websocket framing, SSE formatting and multipart
//! parsing. No Python here: this crate is usable standalone and is the hot
//! path that `darter-py` drives from Python.

pub mod http1;
pub mod multipart;
pub mod router;
pub mod server;
pub mod sse;
pub mod types;
pub mod ws;

pub use multipart::{parse_multipart, Part};
pub use router::Router;
pub use server::{bind_reuseport, serve, serve_with_shutdown, ServerConfig};
pub use sse::SseEvent;
pub use types::{Body, Request, Response};
pub use ws::{WebSocket, WsError};

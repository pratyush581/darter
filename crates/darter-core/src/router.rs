//! Routing with `{param}` captures and a final `{name:path}` catch-all
//! (captures the remaining path, possibly empty; literal and
//! single-segment param routes beat it for the same path).
//!
//! Lookup is not a linear scan:
//! - literal-only routes live in a hash map keyed by `(method, path)`;
//! - param routes live in a segment trie (literal child first, param child
//!   as fallback, with backtracking), so cost is O(path segments), not
//!   O(routes).
//!
//! Every route gets a stable `route_id` (registration order). Resolution
//! returns it with the captured params, so callers (the PyO3 bridge) never
//! re-route. HEAD falls back to GET; an explicitly registered OPTIONS
//! handler wins over the automatic OPTIONS response. When a literal route
//! and a param route both match, the literal route wins.

use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

use crate::types::{HeaderList, Request, Response};
use crate::ws::WebSocket;

pub type HandlerFuture = Pin<Box<dyn Future<Output = Response> + Send>>;
pub type BoxedHandler = Arc<dyn Fn(Request) -> HandlerFuture + Send + Sync>;

pub type OwnedWs = WebSocket<tokio::net::tcp::OwnedReadHalf, tokio::net::tcp::OwnedWriteHalf>;
pub type WsHandlerFuture = Pin<Box<dyn Future<Output = ()> + Send>>;
pub type BoxedWsHandler = Arc<dyn Fn(Request, OwnedWs) -> WsHandlerFuture + Send + Sync>;

/// A response served entirely by Rust, with no handler call (and, through
/// the PyO3 bridge, no Python crossing). The body is shared, never copied
/// per request.
#[derive(Debug, Clone)]
pub struct StaticResponse {
    pub status: u16,
    pub headers: HeaderList,
    pub body: Arc<[u8]>,
}

impl StaticResponse {
    pub fn new(status: u16, headers: HeaderList, body: Vec<u8>) -> Self {
        StaticResponse { status, headers, body: Arc::from(body.into_boxed_slice()) }
    }

    pub fn to_response(&self) -> Response {
        let mut response = Response::new(self.status);
        response.headers = self.headers.clone();
        response.body = crate::types::Body::Shared(self.body.clone());
        response
    }
}

#[derive(Debug, Clone)]
pub enum Seg {
    Lit(String),
    Param(String),
    CatchAll(String),
}

enum RouteKind {
    Http(BoxedHandler),
    Ws(BoxedWsHandler),
    Static(Arc<StaticResponse>),
}

pub struct Route {
    pub id: usize,
    pub method: String,
    pub path: String,
    pub segments: Vec<Seg>,
    param_names: Vec<String>,
    kind: RouteKind,
}

impl Route {
    pub fn is_websocket(&self) -> bool {
        matches!(self.kind, RouteKind::Ws(_))
    }
    pub fn is_static(&self) -> bool {
        matches!(self.kind, RouteKind::Static(_))
    }
}

pub enum Resolution {
    /// (route_id, handler, captured params)
    Match(usize, BoxedHandler, Vec<(String, String)>),
    /// (route_id, websocket handler, captured params)
    MatchWs(usize, BoxedWsHandler, Vec<(String, String)>),
    /// (route_id, prebuilt response, captured params) — serve without
    /// calling any handler.
    Static(usize, Arc<StaticResponse>, Vec<(String, String)>),
    NotFound,
    MethodNotAllowed(Vec<String>),
}

impl std::fmt::Debug for Resolution {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Resolution::Match(id, _, params) => {
                f.debug_tuple("Match").field(id).field(params).finish()
            }
            Resolution::MatchWs(id, _, params) => {
                f.debug_tuple("MatchWs").field(id).field(params).finish()
            }
            Resolution::Static(id, _, params) => {
                f.debug_tuple("Static").field(id).field(params).finish()
            }
            Resolution::NotFound => f.write_str("NotFound"),
            Resolution::MethodNotAllowed(methods) => {
                f.debug_tuple("MethodNotAllowed").field(methods).finish()
            }
        }
    }
}

/// One trie node. Param captures are positional while walking; names come
/// from the matched route, so different routes may name the same position
/// differently.
#[derive(Default)]
struct Node {
    literal: HashMap<String, Node>,
    param: Option<Box<Node>>,
    terminal: Vec<usize>,
    catchall: Vec<usize>,
}

impl Node {
    fn insert(&mut self, segments: &[Seg], route_id: usize) {
        if segments.is_empty() {
            self.terminal.push(route_id);
            return;
        }
        match &segments[0] {
            Seg::Lit(lit) => self
                .literal
                .entry(lit.clone())
                .or_default()
                .insert(&segments[1..], route_id),
            Seg::Param(_) => self
                .param
                .get_or_insert_with(|| Box::new(Node::default()))
                .insert(&segments[1..], route_id),
            Seg::CatchAll(_) => self.catchall.push(route_id),
        }
    }

    fn collect(
        &self,
        parts: &[&str],
        captures: &mut Vec<String>,
        out: &mut Vec<(usize, Vec<String>)>,
    ) {
        if parts.is_empty() {
            for &id in &self.terminal {
                out.push((id, captures.clone()));
            }
            for &id in &self.catchall {
                let mut captured = captures.clone();
                captured.push(String::new());
                out.push((id, captured));
            }
            return;
        }
        if let Some(child) = self.literal.get(parts[0]) {
            child.collect(&parts[1..], captures, out);
        }
        if !parts[0].is_empty() {
            if let Some(child) = &self.param {
                captures.push(parts[0].to_string());
                child.collect(&parts[1..], captures, out);
                captures.pop();
            }
        }
        // Catch-all last: literal/param matches deeper in the trie win.
        for &id in &self.catchall {
            let mut captured = captures.clone();
            captured.push(parts.join("/"));
            out.push((id, captured));
        }
    }
}

#[derive(Default)]
pub struct Router {
    routes: Vec<Route>,
    static_map: HashMap<(String, String), usize>,
    static_by_path: HashMap<String, Vec<usize>>,
    trie: Node,
}

impl Router {
    pub fn new() -> Self {
        Router::default()
    }

    pub fn len(&self) -> usize {
        self.routes.len()
    }

    pub fn is_empty(&self) -> bool {
        self.routes.is_empty()
    }

    fn push(&mut self, method: &str, path: &str, kind: RouteKind) -> usize {
        let id = self.routes.len();
        let segments = compile_path(path);
        let param_names = segments
            .iter()
            .filter_map(|seg| match seg {
                Seg::Param(name) | Seg::CatchAll(name) => Some(name.clone()),
                Seg::Lit(_) => None,
            })
            .collect::<Vec<_>>();
        let route = Route {
            id,
            method: method.to_ascii_uppercase(),
            path: path.to_string(),
            segments,
            param_names,
            kind,
        };
        if route.param_names.is_empty() {
            self.static_map
                .entry((route.method.clone(), route.path.clone()))
                .or_insert(id);
            self.static_by_path.entry(route.path.clone()).or_default().push(id);
        } else {
            let segments = route.segments.clone();
            self.trie.insert(&segments, id);
        }
        self.routes.push(route);
        id
    }

    pub fn add<F, Fut>(&mut self, method: &str, path: &str, handler: F) -> usize
    where
        F: Fn(Request) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Response> + Send + 'static,
    {
        self.push(method, path, RouteKind::Http(Arc::new(move |req| Box::pin(handler(req)))))
    }

    pub fn add_ws<F, Fut>(&mut self, path: &str, handler: F) -> usize
    where
        F: Fn(Request, OwnedWs) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = ()> + Send + 'static,
    {
        self.push("GET", path, RouteKind::Ws(Arc::new(move |req, ws| Box::pin(handler(req, ws)))))
    }

    pub fn add_raw(&mut self, method: &str, path: &str, handler: BoxedHandler) -> usize {
        self.push(method, path, RouteKind::Http(handler))
    }

    pub fn add_ws_raw(&mut self, path: &str, handler: BoxedWsHandler) -> usize {
        self.push("GET", path, RouteKind::Ws(handler))
    }

    /// Register a prebuilt response served without any handler call.
    pub fn add_static(&mut self, method: &str, path: &str, response: StaticResponse) -> usize {
        self.push(method, path, RouteKind::Static(Arc::new(response)))
    }

    fn resolution_for(&self, id: usize, captures: Vec<String>) -> Resolution {
        let route = &self.routes[id];
        let params: Vec<(String, String)> =
            route.param_names.iter().cloned().zip(captures).collect();
        match &route.kind {
            RouteKind::Http(handler) => Resolution::Match(id, handler.clone(), params),
            RouteKind::Ws(handler) => Resolution::MatchWs(id, handler.clone(), params),
            RouteKind::Static(response) => Resolution::Static(id, response.clone(), params),
        }
    }

    pub fn resolve(&self, method: &str, path: &str) -> Resolution {
        let wanted = method.to_ascii_uppercase();
        let mut candidates: Vec<(usize, Vec<String>)> = Vec::new();
        if let Some(&id) = self.static_map.get(&(wanted.clone(), path.to_string())) {
            candidates.push((id, Vec::new()));
        }
        if wanted == "HEAD" {
            if let Some(&id) = self.static_map.get(&("GET".to_string(), path.to_string())) {
                candidates.push((id, Vec::new()));
            }
        }
        let parts: Vec<&str> = path.split('/').collect();
        let mut trie_hits: Vec<(usize, Vec<String>)> = Vec::new();
        self.trie.collect(&parts, &mut Vec::new(), &mut trie_hits);

        for (id, captures) in candidates.iter().chain(trie_hits.iter()) {
            let route = &self.routes[*id];
            if route.method == wanted {
                if matches!(route.kind, RouteKind::Ws(_)) && wanted != "GET" {
                    continue;
                }
                return self.resolution_for(*id, captures.clone());
            }
        }
        if wanted == "HEAD" {
            for (id, captures) in candidates.iter().chain(trie_hits.iter()) {
                let route = &self.routes[*id];
                if route.method == "GET" && !matches!(route.kind, RouteKind::Ws(_)) {
                    return self.resolution_for(*id, captures.clone());
                }
            }
        }

        let mut allowed: Vec<String> = Vec::new();
        if let Some(ids) = self.static_by_path.get(path) {
            for &id in ids {
                let method = &self.routes[id].method;
                if !allowed.contains(method) {
                    allowed.push(method.clone());
                }
            }
        }
        for (id, _) in &trie_hits {
            let method = &self.routes[*id].method;
            if !allowed.contains(method) {
                allowed.push(method.clone());
            }
        }
        if allowed.is_empty() {
            Resolution::NotFound
        } else {
            Resolution::MethodNotAllowed(allowed)
        }
    }
}

fn compile_path(path: &str) -> Vec<Seg> {
    let parts: Vec<&str> = path.split('/').collect();
    let mut segments = Vec::new();
    for (index, part) in parts.iter().enumerate() {
        let trimmed = part.trim_matches(|c| c == '{' || c == '}');
        let is_param = part.starts_with('{')
            && part.ends_with('}')
            && part.len() > 2
            && !trimmed.contains('{')
            && !trimmed.contains('}');
        if is_param && index == parts.len() - 1 {
            if let Some(name) = trimmed.strip_suffix(":path") {
                if !name.is_empty() && !name.contains(':') {
                    segments.push(Seg::CatchAll(name.to_string()));
                    continue;
                }
            }
        }
        if is_param && !trimmed.contains(':') {
            segments.push(Seg::Param(trimmed.to_string()));
        } else {
            // Unknown converters / non-final catch-alls are literal
            // segments here; the Python layer rejects them at
            // registration, so App users never reach this.
            segments.push(Seg::Lit(part.to_string()));
        }
    }
    segments
}

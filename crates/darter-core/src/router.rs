//! Routing with `{param}` captures. Resolution returns the handler or the
//! set of allowed methods for 405 responses. HEAD falls back to GET.

use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

use crate::types::{Request, Response};
use crate::ws::WebSocket;

pub type HandlerFuture = Pin<Box<dyn Future<Output = Response> + Send>>;
pub type BoxedHandler = Arc<dyn Fn(Request) -> HandlerFuture + Send + Sync>;

pub type OwnedWs = WebSocket<tokio::net::tcp::OwnedReadHalf, tokio::net::tcp::OwnedWriteHalf>;
pub type WsHandlerFuture = Pin<Box<dyn Future<Output = ()> + Send>>;
pub type BoxedWsHandler = Arc<dyn Fn(Request, OwnedWs) -> WsHandlerFuture + Send + Sync>;

#[derive(Debug, Clone)]
pub enum Seg {
    Lit(String),
    Param(String),
}

pub struct Route {
    pub method: String,
    pub segments: Vec<Seg>,
    pub handler: Option<BoxedHandler>,
    pub ws_handler: Option<BoxedWsHandler>,
}

pub enum Resolution {
    /// (handler, captured params)
    Match(BoxedHandler, Vec<(String, String)>),
    /// websocket route matched and the request is an upgrade
    MatchWs(BoxedWsHandler, Vec<(String, String)>),
    NotFound,
    MethodNotAllowed(Vec<String>),
}

impl std::fmt::Debug for Resolution {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Resolution::Match(_, params) => f.debug_tuple("Match").field(params).finish(),
            Resolution::MatchWs(_, params) => f.debug_tuple("MatchWs").field(params).finish(),
            Resolution::NotFound => f.write_str("NotFound"),
            Resolution::MethodNotAllowed(methods) => {
                f.debug_tuple("MethodNotAllowed").field(methods).finish()
            }
        }
    }
}

#[derive(Default)]
pub struct Router {
    routes: Vec<Route>,
}

impl Router {
    pub fn new() -> Self {
        Router { routes: Vec::new() }
    }

    pub fn add<F, Fut>(&mut self, method: &str, path: &str, handler: F)
    where
        F: Fn(Request) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Response> + Send + 'static,
    {
        self.routes.push(Route {
            method: method.to_ascii_uppercase(),
            segments: compile_path(path),
            handler: Some(Arc::new(move |req| Box::pin(handler(req)))),
            ws_handler: None,
        });
    }

    pub fn add_ws<F, Fut>(&mut self, path: &str, handler: F)
    where
        F: Fn(Request, OwnedWs) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = ()> + Send + 'static,
    {
        self.routes.push(Route {
            method: "GET".to_string(),
            segments: compile_path(path),
            handler: None,
            ws_handler: Some(Arc::new(move |req, ws| Box::pin(handler(req, ws)))),
        });
    }

    pub fn add_raw(&mut self, method: &str, path: &str, handler: BoxedHandler) {
        self.routes.push(Route {
            method: method.to_ascii_uppercase(),
            segments: compile_path(path),
            handler: Some(handler),
            ws_handler: None,
        });
    }

    pub fn add_ws_raw(&mut self, path: &str, handler: BoxedWsHandler) {
        self.routes.push(Route {
            method: "GET".to_string(),
            segments: compile_path(path),
            handler: None,
            ws_handler: Some(handler),
        });
    }

    pub fn resolve(&self, method: &str, path: String) -> Resolution {
        let wanted = method.to_ascii_uppercase();
        let mut head_fallback: Option<(usize, Vec<(String, String)>)> = None;
        let mut allowed: Vec<String> = Vec::new();
        let mut seen: Vec<String> = Vec::new();
        for (index, route) in self.routes.iter().enumerate() {
            let Some(params) = match_path(&route.segments, &path) else {
                continue;
            };
            if !seen.contains(&route.method) {
                seen.push(route.method.clone());
                allowed.push(route.method.clone());
            }
            if wanted == "OPTIONS" {
                continue;
            }
            if route.method == wanted {
                if let Some(ws) = &route.ws_handler {
                    if wanted == "GET" {
                        return Resolution::MatchWs(ws.clone(), params);
                    }
                }
                if let Some(handler) = &route.handler {
                    return Resolution::Match(handler.clone(), params);
                }
            }
            if wanted == "HEAD" && route.method == "GET" && head_fallback.is_none() {
                head_fallback = Some((index, params));
            }
        }
        if wanted == "HEAD" {
            if let Some((index, params)) = head_fallback {
                if let Some(handler) = &self.routes[index].handler {
                    return Resolution::Match(handler.clone(), params);
                }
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
    let mut segments = Vec::new();
    for part in path.split('/') {
        let trimmed = part.trim_matches(|c| c == '{' || c == '}');
        if part.starts_with('{') && part.ends_with('}') && !trimmed.contains('{') {
            segments.push(Seg::Param(trimmed.to_string()));
        } else {
            segments.push(Seg::Lit(part.to_string()));
        }
    }
    segments
}

fn match_path(segments: &[Seg], path: &str) -> Option<Vec<(String, String)>> {
    let parts: Vec<&str> = path.split('/').collect();
    if parts.len() != segments.len() {
        return None;
    }
    let mut captured = Vec::new();
    for (seg, part) in segments.iter().zip(parts.iter()) {
        match seg {
            Seg::Lit(lit) => {
                if lit != part {
                    return None;
                }
            }
            Seg::Param(name) => {
                if part.is_empty() {
                    return None;
                }
                captured.push((name.clone(), part.to_string()));
            }
        }
    }
    Some(captured)
}

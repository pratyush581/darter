//! `darter._core`: PyO3 bindings. The Rust HTTP server runs the event loop
//! and calls Python async handlers; streaming responses are iterated chunk
//! by chunk, no whole-response buffering.

use std::sync::{Arc, OnceLock};

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyModule, PyString, PyTuple};

use darter_core::http1;
use darter_core::multipart::parse_multipart;
use darter_core::router::{BoxedHandler, BoxedWsHandler, Router, StaticResponse};
use darter_core::server::ServerConfig;
use darter_core::sse::SseEvent;
use darter_core::types::{Body, ChunkFuture, ChunkSource, Request, Response};
use darter_core::ws::Message;
use darter_core::ws;

/// The asyncio loops Python handlers run on. `into_future` needs a
/// running loop; the Rust server threads have none, so serve() is handed
/// the app's background loop(s) and every coroutine is scheduled onto
/// one via TaskLocals (call_soon_threadsafe under the hood).
///
/// One loop per worker was the Phase-2 bottleneck: every request paid a
/// cross-thread wakeup into the same loop, and one slow callback stalled
/// all handlers. With N handler loops (N threads), requests round-robin
/// across them. Honest limit: the GIL still serializes Python bytecode,
/// so this helps wakeup latency and IO-bound handlers, not CPU-bound
/// ones — workers=N processes remain the CPU scaling axis.
static TASK_LOCALS: OnceLock<Vec<pyo3_async_runtimes::TaskLocals>> = OnceLock::new();
static NEXT_LOOP: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

fn pick_loop() -> usize {
    let count = TASK_LOCALS.get().map(|v| v.len()).unwrap_or(1);
    NEXT_LOOP.fetch_add(1, std::sync::atomic::Ordering::Relaxed) % count
}

fn into_future_on(
    index: usize,
    awaitable: Bound<'_, PyAny>,
) -> PyResult<impl std::future::Future<Output = PyResult<Py<PyAny>>> + Send> {
    let locals = TASK_LOCALS
        .get()
        .and_then(|v| v.get(index % v.len()))
        .ok_or_else(|| PyRuntimeError::new_err("serve(event_loop=...) not called"))?;
    pyo3_async_runtimes::into_future_with_locals(locals, awaitable)
}

type WsReaderHalf = ws::WsReader<
    tokio::net::tcp::OwnedReadHalf,
    tokio::net::tcp::OwnedWriteHalf,
>;
type WsWriterHalf = ws::WsWriter<tokio::net::tcp::OwnedWriteHalf>;

// ---------------------------------------------------------------------------
// Python-facing request/response objects
// ---------------------------------------------------------------------------

#[pyclass(skip_from_py_object)]
pub struct PyRequest {
    inner: std::sync::Mutex<Request>,
    cached_body: std::sync::Mutex<Option<Py<PyBytes>>>,
    cached_headers: std::sync::Mutex<Option<Py<PyAny>>>,
    cached_query: std::sync::Mutex<Option<Py<PyAny>>>,
    cached_params: std::sync::Mutex<Option<Py<PyAny>>>,
}

impl PyRequest {
    fn new(inner: Request) -> Self {
        PyRequest {
            inner: std::sync::Mutex::new(inner),
            cached_body: std::sync::Mutex::new(None),
            cached_headers: std::sync::Mutex::new(None),
            cached_query: std::sync::Mutex::new(None),
            cached_params: std::sync::Mutex::new(None),
        }
    }
}

#[pymethods]
impl PyRequest {
    /// Id of the route Rust matched (registration order). Python dispatch
    /// uses this directly; it never re-routes on the Rust engine.
    #[getter]
    fn route_id(&self) -> Option<usize> {
        self.inner.lock().unwrap().route_id
    }

    /// Peer (ip, port) of the connection, or None.
    #[getter]
    fn client_addr(&self) -> Option<(String, u16)> {
        self.inner
            .lock()
            .unwrap()
            .client_addr
            .map(|addr| (addr.ip().to_string(), addr.port()))
    }

    #[getter]
    fn version(&self) -> String {
        let (major, minor) = self.inner.lock().unwrap().version;
        format!("HTTP/{major}.{minor}")
    }

    /// (route_id, method, path, raw_query) in one lock acquisition,
    /// built from borrowed strings: dispatch reads all four on every
    /// request, and four separate getters paid four locks + clones.
    fn meta<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        let inner = self.inner.lock().unwrap();
        PyTuple::new(py, [
            inner.route_id.into_pyobject(py)?.into_any(),
            PyString::new(py, &inner.method).into_any(),
            PyString::new(py, &inner.path).into_any(),
            PyString::new(py, &inner.raw_query).into_any(),
        ])
    }

    #[getter]
    fn method<'py>(&self, py: Python<'py>) -> Bound<'py, PyString> {
        PyString::new(py, &self.inner.lock().unwrap().method)
    }

    #[getter]
    fn path<'py>(&self, py: Python<'py>) -> Bound<'py, PyString> {
        PyString::new(py, &self.inner.lock().unwrap().path)
    }

    #[getter]
    fn raw_query<'py>(&self, py: Python<'py>) -> Bound<'py, PyString> {
        PyString::new(py, &self.inner.lock().unwrap().raw_query)
    }

    #[getter]
    fn query<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(cached) = &*self.cached_query.lock().unwrap() {
            return Ok(cached.bind(py).clone());
        }
        // Build the dict from borrowed entries; cloning the HashMap
        // first was a full extra copy per request that reads query.
        let dict = PyDict::new(py);
        for (key, val) in &self.inner.lock().unwrap().query {
            dict.set_item(key, val)?;
        }
        let value = dict.into_any().unbind();
        *self.cached_query.lock().unwrap() = Some(value.clone_ref(py));
        Ok(value.bind(py).clone())
    }

    #[getter]
    fn headers<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(cached) = &*self.cached_headers.lock().unwrap() {
            return Ok(cached.bind(py).clone());
        }
        let inner = self.inner.lock().unwrap();
        let items: Vec<Bound<'_, PyTuple>> = inner
            .headers
            .iter()
            .map(|(key, val)| {
                PyTuple::new(py, [
                    PyString::new(py, key).into_any(),
                    PyString::new(py, val).into_any(),
                ])
            })
            .collect::<PyResult<_>>()?;
        drop(inner);
        let value = PyList::new(py, items)?.into_any().unbind();
        *self.cached_headers.lock().unwrap() = Some(value.clone_ref(py));
        Ok(value.bind(py).clone())
    }

    #[getter]
    fn params<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(cached) = &*self.cached_params.lock().unwrap() {
            return Ok(cached.bind(py).clone());
        }
        let dict = PyDict::new(py);
        for (key, val) in &self.inner.lock().unwrap().params {
            dict.set_item(key, val)?;
        }
        let value = dict.into_any().unbind();
        *self.cached_params.lock().unwrap() = Some(value.clone_ref(py));
        Ok(value.bind(py).clone())
    }

    /// The body bytes, moved out of the Rust request on first access
    /// (one Rust->Python copy total) and cached afterwards.
    #[getter]
    fn body<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        if let Some(cached) = &*self.cached_body.lock().unwrap() {
            return cached.bind(py).clone();
        }
        let bytes = std::mem::take(&mut self.inner.lock().unwrap().body);
        let value = PyBytes::new(py, &bytes).unbind();
        *self.cached_body.lock().unwrap() = Some(value.clone_ref(py));
        value.bind(py).clone()
    }

    fn header(&self, name: &str) -> Option<String> {
        self.inner.lock().unwrap().header(name).map(|v| v.to_string())
    }

    fn cookie(&self, name: &str) -> Option<String> {
        self.inner.lock().unwrap().cookie(name)
    }

    fn last_event_id(&self) -> Option<String> {
        self.inner.lock().unwrap().last_event_id()
    }

    fn multipart(&self, py: Python<'_>) -> PyResult<Vec<PyPart>> {
        // Ensure the body is materialized (and cached) first.
        let body = self.body(py);
        let content_type = self
            .inner
            .lock().unwrap()
            .header("content-type")
            .unwrap_or_default()
            .to_string();
        let parts = parse_multipart(body.as_bytes(), &content_type)
            .map_err(|e| PyValueError::new_err(format!("{e}")))?;
        Ok(parts
            .into_iter()
            .map(|part| PyPart {
                name: part.name,
                filename: part.filename,
                content_type: part.content_type,
                data: PyBytes::new(py, &part.data).unbind(),
            })
            .collect())
    }
}

#[pyclass]
pub struct PyPart {
    #[pyo3(get)]
    pub name: String,
    #[pyo3(get)]
    pub filename: Option<String>,
    #[pyo3(get)]
    pub content_type: Option<String>,
    #[pyo3(get)]
    pub data: Py<PyBytes>,
}

/// The response Python hands back to Rust.
#[pyclass]
pub struct PyResponse {
    #[pyo3(get, set)]
    pub status: u16,
    #[pyo3(get, set)]
    pub headers: Vec<(String, String)>,
    #[pyo3(get, set)]
    pub body: Option<Vec<u8>>,
    #[pyo3(get, set)]
    pub stream: Option<Py<PyAny>>,
}

#[pymethods]
impl PyResponse {
    #[new]
    #[pyo3(signature = (status=200, headers=None, body=None, stream=None))]
    fn new(
        status: u16,
        headers: Option<Vec<(String, String)>>,
        body: Option<Vec<u8>>,
        stream: Option<Py<PyAny>>,
    ) -> Self {
        PyResponse {
            status,
            headers: headers.unwrap_or_default(),
            body,
            stream,
        }
    }
}

// ---------------------------------------------------------------------------
// Python-facing websocket object
// ---------------------------------------------------------------------------

#[pyclass]
pub struct PyWebSocket {
    // Split halves: recv() holds only the reader mutex, so concurrent
    // send/pause/close never stall behind a blocking receive.
    reader: Arc<tokio::sync::Mutex<WsReaderHalf>>,
    writer: WsWriterHalf,
}

#[pymethods]
impl PyWebSocket {
    fn send_text<'py>(&self, py: Python<'py>, text: String) -> PyResult<Bound<'py, PyAny>> {
        let writer = self.writer.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            writer.send_text(&text).await.map_err(py_err)?;
            Ok(Python::attach(|py| py.None()))
        })
    }

    fn send_json<'py>(&self, py: Python<'py>, text: String) -> PyResult<Bound<'py, PyAny>> {
        self.send_text(py, text)
    }

    fn send_binary<'py>(&self, py: Python<'py>, data: Vec<u8>) -> PyResult<Bound<'py, PyAny>> {
        let writer = self.writer.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            writer.send_binary(&data).await.map_err(py_err)?;
            Ok(Python::attach(|py| py.None()))
        })
    }

    fn recv<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let reader = self.reader.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let mut guard = reader.lock().await;
            let message = guard.recv().await.map_err(py_err)?;
            Ok(Python::attach(|py| message_to_py(py, message)))
        })
    }

    fn pause<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let writer = self.writer.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            writer.pause();
            Ok(Python::attach(|py| py.None()))
        })
    }

    fn unpause<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let writer = self.writer.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            writer.unpause();
            Ok(Python::attach(|py| py.None()))
        })
    }

    #[pyo3(signature = (code=1000, reason=String::new()))]
    fn close<'py>(
        &self,
        py: Python<'py>,
        code: u16,
        reason: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        let writer = self.writer.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            writer.close(code, &reason).await.map_err(py_err)?;
            Ok(Python::attach(|py| py.None()))
        })
    }
}

fn message_to_py(py: Python<'_>, message: Message) -> Py<PyAny> {
    use pyo3::types::PyString;
    match message {
        Message::Text(text) => PyString::new(py, &text).into_any().unbind(),
        Message::Binary(data) => PyBytes::new(py, &data).into_any().unbind(),
        Message::Ping(data) => PyTuple::new(py, &[
            PyString::new(py, "ping").into_any(),
            PyBytes::new(py, &data).into_any(),
        ])
        .expect("tuple")
        .unbind()
        .into(),
        Message::Pong(data) => PyTuple::new(py, &[
            PyString::new(py, "pong").into_any(),
            PyBytes::new(py, &data).into_any(),
        ])
        .expect("tuple")
        .unbind()
        .into(),
        Message::Close(code, reason) => PyTuple::new(py, &[
            PyString::new(py, "close").into_any(),
            code.into_pyobject(py).expect("int").into_any(),
            PyString::new(py, &reason).into_any(),
        ])
        .expect("tuple")
        .unbind()
        .into(),
    }
}

fn py_err(error: ws::WsError) -> PyErr {
    PyRuntimeError::new_err(error.to_string())
}

// ---------------------------------------------------------------------------
// Bridging: Python async generator -> ChunkSource
// ---------------------------------------------------------------------------

struct PyChunkSource {
    source: Py<PyAny>,
    // The async generator was created on this handler loop; __anext__
    // must be scheduled back onto the same one.
    loop_index: usize,
}

impl ChunkSource for PyChunkSource {
    fn next_chunk(&mut self) -> ChunkFuture<'_> {
        Box::pin(async move {
            let fut = Python::attach(|py| -> PyResult<Option<_>> {
                let coroutine = self.source.bind(py).call_method0("__anext__")?;
                let future = into_future_on(self.loop_index, coroutine)?;
                Ok(Some(future))
            });
            let Ok(Some(future)) = fut else {
                return None;
            };
            match future.await {
                Ok(chunk) => {
                    let bytes = Python::attach(|py| -> PyResult<Vec<u8>> {
                        chunk.bind(py).extract::<Vec<u8>>()
                    });
                    match bytes {
                        Ok(bytes) => Some(Ok(bytes)),
                        Err(_) => None,
                    }
                }
                // StopAsyncIteration is the generator's clean end.
                Err(_) => None,
            }
        })
    }
}

// ---------------------------------------------------------------------------
// The server object Python drives
// ---------------------------------------------------------------------------

// (method, path, kind, static payload) — kind: 0 http, 1 websocket,
// 2 static fast-path with (status, headers, body). Plain tuples keep
// pyo3's pyclass field conversion happy.
type RouteTuple = (
    String,
    String,
    u8,
    Option<(u16, Vec<(String, String)>, Vec<u8>)>,
);

/// Interior mutability throughout: serve() blocks for the process
/// lifetime, and stop() must be callable from a signal-watcher thread
/// meanwhile — PyO3's borrow checker forbids that with &mut self.
#[pyclass]
pub struct CoreServer {
    routes: std::sync::Mutex<Vec<RouteTuple>>,
    http_entry: std::sync::Mutex<Option<Py<PyAny>>>,
    ws_entry: std::sync::Mutex<Option<Py<PyAny>>>,
    config: std::sync::Mutex<ServerConfig>,
    /// Graceful-shutdown trigger, shared with serve(): stop() (callable
    /// from any thread, e.g. a signal-watcher thread) flips it and the
    /// core stops accepting and drains in-flight connections.
    shutdown_tx: std::sync::Arc<tokio::sync::watch::Sender<bool>>,
    shutdown_rx: tokio::sync::watch::Receiver<bool>,
}

#[pymethods]
impl CoreServer {
    #[new]
    fn new() -> Self {
        let (shutdown_tx, shutdown_rx) = tokio::sync::watch::channel(false);
        CoreServer {
            routes: std::sync::Mutex::new(Vec::new()),
            http_entry: std::sync::Mutex::new(None),
            ws_entry: std::sync::Mutex::new(None),
            config: std::sync::Mutex::new(ServerConfig::default()),
            shutdown_tx: std::sync::Arc::new(shutdown_tx),
            shutdown_rx,
        }
    }

    /// Begin graceful shutdown: stop accepting, drain in-flight
    /// connections for the configured shutdown_timeout, then serve()
    /// returns. Safe to call from any thread; idempotent.
    fn stop(&self) {
        let _ = self.shutdown_tx.send(true);
    }

    /// Register an HTTP route; returns its route_id (registration order,
    /// matching the order routes were added).
    fn add_route(&self, method: &str, path: &str) -> usize {
        let mut routes = self.routes.lock().unwrap();
        routes.push((method.to_string(), path.to_string(), 0, None));
        routes.len() - 1
    }

    fn add_ws_route(&self, path: &str) -> usize {
        let mut routes = self.routes.lock().unwrap();
        routes.push(("GET".to_string(), path.to_string(), 1, None));
        routes.len() - 1
    }

    /// Register a response served entirely in Rust: requests to it never
    /// cross into Python. Returns its route_id.
    #[pyo3(signature = (method, path, status, headers, body))]
    fn add_static_route(
        &self,
        method: &str,
        path: &str,
        status: u16,
        headers: Vec<(String, String)>,
        body: Vec<u8>,
    ) -> usize {
        let mut routes = self.routes.lock().unwrap();
        routes.push((
            method.to_string(),
            path.to_string(),
            2,
            Some((status, headers, body)),
        ));
        routes.len() - 1
    }

    fn set_http_entry(&self, entry: Py<PyAny>) {
        *self.http_entry.lock().unwrap() = Some(entry);
    }

    fn set_ws_entry(&self, entry: Py<PyAny>) {
        *self.ws_entry.lock().unwrap() = Some(entry);
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (max_body=None, max_connections=None, idle_timeout=None, shed_at=None, queue_timeout=None, shutdown_timeout=None, problem_details=None))]
    fn configure(
        &self,
        max_body: Option<usize>,
        max_connections: Option<usize>,
        idle_timeout: Option<f64>,
        shed_at: Option<f64>,
        queue_timeout: Option<f64>,
        shutdown_timeout: Option<f64>,
        problem_details: Option<bool>,
    ) {
        let mut config = self.config.lock().unwrap();
        if let Some(v) = max_body {
            config.max_body = v;
        }
        if let Some(v) = max_connections {
            config.max_connections = v;
        }
        if let Some(v) = idle_timeout {
            config.idle_timeout = std::time::Duration::from_secs_f64(v.max(0.0));
        }
        if let Some(v) = shed_at {
            config.shed_at = v.clamp(0.0, 1.0);
        }
        if let Some(v) = queue_timeout {
            config.queue_timeout = std::time::Duration::from_secs_f64(v.max(0.0));
        }
        if let Some(v) = shutdown_timeout {
            config.shutdown_timeout =
                std::time::Duration::from_secs_f64(v.max(0.0));
        }
        if let Some(v) = problem_details {
            config.problem_details = v;
        }
    }

    /// Blocking serve. Call from the app's entry point; the Rust event loop
    /// owns everything from here. The GIL is released while serving, so
    /// Python handlers run normally on the tokio runtime's threads.
    #[pyo3(signature = (host, port, event_loop=None, reuse_port=false, event_loops=None))]
    fn serve(
        &self,
        py: Python<'_>,
        host: &str,
        port: u16,
        event_loop: Option<Bound<'_, PyAny>>,
        reuse_port: bool,
        event_loops: Option<Vec<Bound<'_, PyAny>>>,
    ) -> PyResult<()> {
        let loops: Vec<Bound<'_, PyAny>> = match (event_loops, event_loop) {
            (Some(loops), _) if !loops.is_empty() => loops,
            (_, Some(single)) => vec![single],
            _ => Vec::new(),
        };
        if !loops.is_empty() {
            let _ = TASK_LOCALS.set(
                loops
                    .into_iter()
                    .map(pyo3_async_runtimes::TaskLocals::new)
                    .collect(),
            );
        }
        // Clone everything we need; `detach` forbids holding pyclass
        // borrows across the release.
        let routes = std::mem::take(&mut *self.routes.lock().unwrap());
        let http_entry = self
            .http_entry
            .lock()
            .unwrap()
            .as_ref()
            .map(|entry| entry.clone_ref(py))
            .ok_or_else(|| PyRuntimeError::new_err("set_http_entry first"))?;
        let ws_entry = self
            .ws_entry
            .lock()
            .unwrap()
            .as_ref()
            .map(|entry| entry.clone_ref(py));
        let config = self.config.lock().unwrap().clone();
        let problem_details = config.problem_details;
        let mut shutdown_rx = self.shutdown_rx.clone();
        let mut builder = tokio::runtime::Builder::new_multi_thread();
        // Handler execution is GIL-serialized Python; many tokio threads
        // only thrash the GIL. Default 1 per worker process (measured
        // 24.9k vs 13.0k req/s at 4 threads, hello-JSON); workers=N
        // processes are the scaling axis, one GIL each. Tunable via
        // DARTER_TOKIO_WORKERS.
        let tokio_workers = std::env::var("DARTER_TOKIO_WORKERS")
            .ok()
            .and_then(|v| v.parse::<usize>().ok())
            .filter(|v| *v >= 1)
            .unwrap_or(1);
        builder.worker_threads(tokio_workers);
        builder.enable_all();
        py.detach(move || -> PyResult<()> {
            pyo3_async_runtimes::tokio::init(builder);
            let router = Arc::new(build_router(
                routes, http_entry, ws_entry, problem_details,
            )?);
            let address = format!("{host}:{port}");
            pyo3_async_runtimes::tokio::get_runtime().block_on(async move {
                // One bind path: shared listen backlog (4096) with or
                // without SO_REUSEPORT. A hostname (not an IP literal)
                // falls back to tokio's bind, which resolves it, at
                // tokio's default backlog.
                let listener = match address.parse::<std::net::SocketAddr>() {
                    Ok(addr) => darter_core::server::bind_listener(addr, reuse_port)
                        .map_err(|e| {
                            PyRuntimeError::new_err(format!("bind {address}: {e}"))
                        })?,
                    Err(_) if reuse_port => {
                        return Err(PyRuntimeError::new_err(format!(
                            "addr {address}: SO_REUSEPORT workers need an IP literal"
                        )));
                    }
                    Err(_) => tokio::net::TcpListener::bind(&address)
                        .await
                        .map_err(|e| {
                            PyRuntimeError::new_err(format!("bind {address}: {e}"))
                        })?,
                };
                darter_core::server::serve_with_shutdown(
                    listener, router, config,
                    async move {
                        if !*shutdown_rx.borrow() {
                            let _ = shutdown_rx.changed().await;
                        }
                    },
                )
                .await
                .map_err(|e| PyRuntimeError::new_err(e.to_string()))
            })
        })
    }

}

// ---------------------------------------------------------------------------
// Bridging helpers (free functions so they can run with the GIL released)
// ---------------------------------------------------------------------------

fn build_router(
    routes: Vec<RouteTuple>,
    http_entry: Py<PyAny>,
    ws_entry: Option<Py<PyAny>>,
    problem_details: bool,
) -> PyResult<Router> {
    let mut router = Router::new();
    let http_handler: BoxedHandler = Arc::new(move |request: Request| {
        let entry = Python::attach(|py| http_entry.clone_ref(py));
        Box::pin(async move {
            match call_http_entry(entry, request).await {
                Ok(response) => response,
                Err(err) => {
                    Python::attach(|py| err.print(py));
                    Response::new(500).with_bytes(
                        darter_core::server::error_content_type(problem_details),
                        darter_core::server::error_body(
                            problem_details, 500, "Internal Server Error", None,
                        )
                        .into_bytes(),
                    )
                }
            }
        })
    });
    for (method, path, kind, payload) in routes {
        match kind {
            2 => {
                let (status, headers, body) = payload.expect("static payload");
                router.add_static(
                    &method,
                    &path,
                    StaticResponse::new(status, headers, body),
                );
            }
            1 => {
            let ws_entry = Python::attach(|py| {
                ws_entry.as_ref().map(|entry| entry.clone_ref(py))
            })
            .ok_or_else(|| PyRuntimeError::new_err("set_ws_entry for websocket routes"))?;
            let handler: BoxedWsHandler = Arc::new(move |request: Request, socket| {
                let entry = Python::attach(|py| ws_entry.clone_ref(py));
                Box::pin(async move {
                    let _ = call_ws_entry(entry, request, socket).await;
                })
            });
                router.add_ws_raw(&path, handler);
            }
            _ => {
                router.add_raw(&method, &path, http_handler.clone());
            }
        }
    }
    Ok(router)
}

async fn call_http_entry(entry: Py<PyAny>, request: Request) -> PyResult<Response> {
    let loop_index = pick_loop();
    // Fast-sync routes return a PyResponse directly from the entry call
    // (handler driven synchronously on this tokio thread, no handler
    // loop wakeup); other routes return a coroutine to schedule.
    enum EntryResult {
        Done(Py<PyAny>),
        Pending(
            std::pin::Pin<
                Box<dyn std::future::Future<Output = PyResult<Py<PyAny>>> + Send>,
            >,
        ),
    }
    let result = Python::attach(|py| -> PyResult<EntryResult> {
        let py_request = Py::new(py, PyRequest::new(request))?;
        let value = entry.bind(py).call1((py_request,))?;
        if value.hasattr("__await__")? {
            Ok(EntryResult::Pending(Box::pin(into_future_on(
                loop_index, value,
            )?)))
        } else {
            Ok(EntryResult::Done(value.unbind()))
        }
    })?;
    let value = match result {
        EntryResult::Done(value) => value,
        EntryResult::Pending(future) => future.await?,
    };
    Python::attach(|py| -> PyResult<Response> {
        let mut py_response: PyRefMut<PyResponse> = value.bind(py).extract()?;
        Ok(py_response_to_core(py, &mut py_response, loop_index))
    })
}

fn py_response_to_core(py: Python<'_>, py_response: &mut PyRefMut<'_, PyResponse>, loop_index: usize) -> Response {
    // Move, don't clone: the PyResponse is discarded after this.
    let mut response = Response::new(py_response.status);
    response.headers = std::mem::take(&mut py_response.headers);
    response.body = match py_response.stream.take() {
        Some(source) => Body::Stream(Box::new(PyChunkSource { source, loop_index })),
        None => match py_response.body.take() {
            Some(bytes) => Body::Bytes(bytes),
            None => Body::Empty,
        },
    };
    let _ = py;
    response
}

async fn call_ws_entry(entry: Py<PyAny>, request: Request, socket: darter_core::router::OwnedWs) {
    let loop_index = pick_loop();
    let (reader, writer) = socket.split();
    let future = Python::attach(|py| -> PyResult<_> {
        let py_request = Py::new(py, PyRequest::new(request))?;
        let py_socket = Py::new(
            py,
            PyWebSocket {
                reader: Arc::new(tokio::sync::Mutex::new(reader)),
                writer,
            },
        )?;
        let coroutine = entry.bind(py).call1((py_request, py_socket))?;
        into_future_on(loop_index, coroutine)
    });
    if let Ok(future) = future {
        let _ = future.await;
    }
}

// ---------------------------------------------------------------------------
// Utility functions
// ---------------------------------------------------------------------------

#[pyfunction]
fn sse_format(data: &str, event: Option<&str>, id: Option<&str>, retry: Option<u64>) -> String {
    let mut sse = SseEvent::data(data);
    if let Some(name) = event {
        sse.event = Some(name.to_string());
    }
    if let Some(id) = id {
        sse.id = Some(id.to_string());
    }
    if let Some(retry) = retry {
        sse.retry = Some(retry);
    }
    sse.format()
}

/// Parse a buffered multipart body in Rust (same parser the upload
/// guard uses on the Rust engine). Returns PyPart objects.
#[pyfunction]
fn parse_multipart_parts(py: Python<'_>, body: &[u8], content_type: &str) -> PyResult<Vec<PyPart>> {
    let parts = parse_multipart(body, content_type)
        .map_err(|e| PyValueError::new_err(format!("{e}")))?;
    Ok(parts
        .into_iter()
        .map(|part| PyPart {
            name: part.name,
            filename: part.filename,
            content_type: part.content_type,
            data: PyBytes::new(py, &part.data).unbind(),
        })
        .collect())
}

#[pyfunction]
fn websocket_accept_key(client_key: &str) -> PyResult<String> {
    Ok(ws::accept_key(client_key))
}

#[pyfunction]
fn parse_query(raw: &str) -> std::collections::HashMap<String, String> {
    http1::parse_query(raw)
}

#[pyfunction]
fn percent_decode(text: &str) -> String {
    http1::percent_decode(text)
}

#[pyfunction]
fn http_date() -> String {
    http1::http_date()
}

// ---------------------------------------------------------------------------
// Kernel primitives (darter.kernel): sharded token bucket, idempotency
// store, LRU cache. Per-process state; see darter-core::kernel docs.
// ---------------------------------------------------------------------------

use darter_core::kernel::{
    BeginOutcome, CacheLookup, IdempotencyStore, LruCache, StoredResponse, TokenBucketLimiter,
};

fn elapsed(base: std::time::Instant) -> f64 {
    base.elapsed().as_secs_f64()
}

#[pyclass]
pub struct KernelRateLimiter {
    inner: TokenBucketLimiter,
    base: std::time::Instant,
}

#[pymethods]
impl KernelRateLimiter {
    #[new]
    #[pyo3(signature = (capacity, refill_per_sec, max_keys=10_000, shards=16))]
    fn new(capacity: f64, refill_per_sec: f64, max_keys: usize, shards: usize) -> PyResult<Self> {
        if capacity < 1.0 || refill_per_sec <= 0.0 {
            return Err(PyValueError::new_err(
                "capacity >= 1 and refill_per_sec > 0 required",
            ));
        }
        Ok(KernelRateLimiter {
            inner: TokenBucketLimiter::new(capacity, refill_per_sec, max_keys, shards),
            base: std::time::Instant::now(),
        })
    }

    /// (allowed, remaining, retry_after, reset_after)
    #[pyo3(signature = (key, cost=1.0))]
    fn try_acquire(&self, key: &str, cost: f64) -> (bool, u64, f64, f64) {
        let d = self.inner.try_acquire_at(key, cost, elapsed(self.base));
        (d.allowed, d.remaining, d.retry_after, d.reset_after)
    }

    fn metrics<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let m = self.inner.metrics();
        let dict = PyDict::new(py);
        dict.set_item("allowed", m.allowed)?;
        dict.set_item("rejected", m.rejected)?;
        dict.set_item("evicted", m.evicted)?;
        dict.set_item("keys", m.keys)?;
        Ok(dict)
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }
}

#[pyclass]
pub struct KernelIdempotencyStore {
    inner: IdempotencyStore,
    base: std::time::Instant,
}

#[pymethods]
impl KernelIdempotencyStore {
    #[new]
    #[pyo3(signature = (ttl=86_400.0, in_flight_ttl=60.0, max_entries=10_000, max_body_bytes=1_048_576))]
    fn new(
        ttl: f64,
        in_flight_ttl: f64,
        max_entries: usize,
        max_body_bytes: usize,
    ) -> PyResult<Self> {
        if ttl <= 0.0 || in_flight_ttl <= 0.0 || max_entries < 1 {
            return Err(PyValueError::new_err(
                "ttl/in_flight_ttl > 0 and max_entries >= 1 required",
            ));
        }
        Ok(KernelIdempotencyStore {
            inner: IdempotencyStore::new(ttl, in_flight_ttl, max_entries, max_body_bytes),
            base: std::time::Instant::now(),
        })
    }

    /// ("leader"|"in_flight"|"mismatch", None) or
    /// ("replay", (status, headers, body))
    #[allow(clippy::type_complexity)]
    fn begin<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        fingerprint: &str,
    ) -> PyResult<(String, Option<(u16, Vec<(String, String)>, Bound<'py, PyBytes>)>)> {
        Ok(match self.inner.begin_at(key, fingerprint, elapsed(self.base)) {
            BeginOutcome::Leader => ("leader".into(), None),
            BeginOutcome::InFlight => ("in_flight".into(), None),
            BeginOutcome::Mismatch => ("mismatch".into(), None),
            BeginOutcome::Replay(stored) => (
                "replay".into(),
                Some((stored.status, stored.headers, PyBytes::new(py, &stored.body))),
            ),
        })
    }

    #[pyo3(signature = (key, fingerprint, status, headers, body))]
    fn complete(
        &self,
        key: &str,
        fingerprint: &str,
        status: u16,
        headers: Vec<(String, String)>,
        body: Vec<u8>,
    ) -> bool {
        self.inner.complete_at(
            key,
            fingerprint,
            StoredResponse {
                status,
                headers,
                body,
            },
            elapsed(self.base),
        )
    }

    fn abort(&self, key: &str, fingerprint: &str) {
        self.inner.abort(key, fingerprint);
    }

    fn metrics<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let m = self.inner.metrics();
        let dict = PyDict::new(py);
        dict.set_item("leader", m.leader)?;
        dict.set_item("replayed", m.replayed)?;
        dict.set_item("in_flight", m.in_flight)?;
        dict.set_item("mismatch", m.mismatch)?;
        dict.set_item("stored", m.stored)?;
        dict.set_item("not_stored", m.not_stored)?;
        dict.set_item("expired", m.expired)?;
        dict.set_item("evicted", m.evicted)?;
        dict.set_item("entries", m.entries)?;
        Ok(dict)
    }
}

#[pyclass]
pub struct KernelCache {
    inner: LruCache<Vec<u8>>,
    base: std::time::Instant,
}

#[pymethods]
impl KernelCache {
    #[new]
    #[pyo3(signature = (max_entries=1024))]
    fn new(max_entries: usize) -> PyResult<Self> {
        if max_entries < 1 {
            return Err(PyValueError::new_err("max_entries >= 1 required"));
        }
        Ok(KernelCache {
            inner: LruCache::new(max_entries),
            base: std::time::Instant::now(),
        })
    }

    /// ("fresh", value, age, remaining) | ("stale", value, age, 0.0) |
    /// ("miss", None, 0.0, 0.0)
    fn get<'py>(
        &self,
        py: Python<'py>,
        key: &str,
    ) -> (String, Option<Bound<'py, PyBytes>>, f64, f64) {
        match self.inner.get_at(key, elapsed(self.base)) {
            CacheLookup::Fresh {
                value,
                age,
                remaining,
            } => ("fresh".into(), Some(PyBytes::new(py, &value)), age, remaining),
            CacheLookup::Stale { value, age } => {
                ("stale".into(), Some(PyBytes::new(py, &value)), age, 0.0)
            }
            CacheLookup::Miss => ("miss".into(), None, 0.0, 0.0),
        }
    }

    #[pyo3(signature = (key, value, ttl, swr=0.0))]
    fn put(&self, key: &str, value: Vec<u8>, ttl: f64, swr: f64) {
        self.inner.put_at(key, value, ttl, swr, elapsed(self.base));
    }

    fn invalidate(&self, key: &str) -> bool {
        self.inner.invalidate(key)
    }

    fn clear(&self) {
        self.inner.clear();
    }

    fn metrics<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let m = self.inner.metrics();
        let dict = PyDict::new(py);
        dict.set_item("hits", m.hits)?;
        dict.set_item("stale_hits", m.stale_hits)?;
        dict.set_item("misses", m.misses)?;
        dict.set_item("puts", m.puts)?;
        dict.set_item("evicted", m.evicted)?;
        dict.set_item("expired", m.expired)?;
        dict.set_item("entries", m.entries)?;
        Ok(dict)
    }
}

#[pymodule]
fn _core(_py: Python<'_>, module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<KernelRateLimiter>()?;
    module.add_class::<KernelIdempotencyStore>()?;
    module.add_class::<KernelCache>()?;
    module.add_class::<CoreServer>()?;
    module.add_class::<PyRequest>()?;
    module.add_class::<PyResponse>()?;
    module.add_class::<PyWebSocket>()?;
    module.add_function(wrap_pyfunction!(sse_format, module)?)?;
    module.add_function(wrap_pyfunction!(parse_multipart_parts, module)?)?;
    module.add_function(wrap_pyfunction!(websocket_accept_key, module)?)?;
    module.add_function(wrap_pyfunction!(parse_query, module)?)?;
    module.add_function(wrap_pyfunction!(percent_decode, module)?)?;
    module.add_function(wrap_pyfunction!(http_date, module)?)?;
    Ok(())
}

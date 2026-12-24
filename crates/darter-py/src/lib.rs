//! `darter._core`: PyO3 bindings. The Rust HTTP server runs the event loop
//! and calls Python async handlers; streaming responses are iterated chunk
//! by chunk, no whole-response buffering.

use std::sync::{Arc, OnceLock};

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyModule, PyTuple};

use darter_core::http1;
use darter_core::multipart::parse_multipart;
use darter_core::router::{BoxedHandler, BoxedWsHandler, Router, StaticResponse};
use darter_core::server::ServerConfig;
use darter_core::sse::SseEvent;
use darter_core::types::{Body, ChunkFuture, ChunkSource, Request, Response};
use darter_core::ws::Message;
use darter_core::ws;

/// The asyncio loop Python handlers run on. `into_future` needs a running
/// loop; the Rust server threads have none, so serve() is handed the
/// app's background loop and every coroutine is scheduled onto it via
/// TaskLocals (call_soon_threadsafe under the hood).
static TASK_LOCALS: OnceLock<pyo3_async_runtimes::TaskLocals> = OnceLock::new();

fn into_future(
    awaitable: Bound<'_, PyAny>,
) -> PyResult<impl std::future::Future<Output = PyResult<Py<PyAny>>> + Send> {
    let locals = TASK_LOCALS
        .get()
        .ok_or_else(|| PyRuntimeError::new_err("serve(event_loop=...) not called"))?;
    pyo3_async_runtimes::into_future_with_locals(locals, awaitable)
}

type SharedWs = Arc<tokio::sync::Mutex<ws::WebSocket<
    tokio::net::tcp::OwnedReadHalf,
    tokio::net::tcp::OwnedWriteHalf,
>>>;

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

    #[getter]
    fn method(&self) -> String {
        self.inner.lock().unwrap().method.clone()
    }

    #[getter]
    fn path(&self) -> String {
        self.inner.lock().unwrap().path.clone()
    }

    #[getter]
    fn raw_query(&self) -> String {
        self.inner.lock().unwrap().raw_query.clone()
    }

    #[getter]
    fn query<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(cached) = &*self.cached_query.lock().unwrap() {
            return Ok(cached.bind(py).clone());
        }
        let value = self
            .inner
            .lock().unwrap()
            .query
            .clone()
            .into_pyobject(py)?
            .into_any()
            .unbind();
        *self.cached_query.lock().unwrap() = Some(value.clone_ref(py));
        Ok(value.bind(py).clone())
    }

    #[getter]
    fn headers<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(cached) = &*self.cached_headers.lock().unwrap() {
            return Ok(cached.bind(py).clone());
        }
        let value = self
            .inner
            .lock().unwrap()
            .headers
            .clone()
            .into_pyobject(py)?
            .into_any()
            .unbind();
        *self.cached_headers.lock().unwrap() = Some(value.clone_ref(py));
        Ok(value.bind(py).clone())
    }

    #[getter]
    fn params<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(cached) = &*self.cached_params.lock().unwrap() {
            return Ok(cached.bind(py).clone());
        }
        let value = self
            .inner
            .lock().unwrap()
            .params
            .clone()
            .into_pyobject(py)?
            .into_any()
            .unbind();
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
    ws: SharedWs,
}

#[pymethods]
impl PyWebSocket {
    fn send_text<'py>(&self, py: Python<'py>, text: String) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.send_text(&text).await.map_err(py_err)?;
            Ok(Python::attach(|py| py.None()))
        })
    }

    fn send_json<'py>(&self, py: Python<'py>, text: String) -> PyResult<Bound<'py, PyAny>> {
        self.send_text(py, text)
    }

    fn send_binary<'py>(&self, py: Python<'py>, data: Vec<u8>) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.send_binary(&data).await.map_err(py_err)?;
            Ok(Python::attach(|py| py.None()))
        })
    }

    fn recv<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let mut guard = ws.lock().await;
            let message = guard.recv().await.map_err(py_err)?;
            Ok(Python::attach(|py| message_to_py(py, message)))
        })
    }

    fn pause<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.pause();
            Ok(Python::attach(|py| py.None()))
        })
    }

    fn unpause<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.unpause();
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
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.close(code, &reason).await.map_err(py_err)?;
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
}

impl ChunkSource for PyChunkSource {
    fn next_chunk(&mut self) -> ChunkFuture<'_> {
        Box::pin(async move {
            let fut = Python::attach(|py| -> PyResult<Option<_>> {
                let coroutine = self.source.bind(py).call_method0("__anext__")?;
                let future = into_future(coroutine)?;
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

#[pyclass]
pub struct CoreServer {
    routes: Vec<RouteTuple>,
    http_entry: Option<Py<PyAny>>,
    ws_entry: Option<Py<PyAny>>,
    config: ServerConfig,
}

#[pymethods]
impl CoreServer {
    #[new]
    fn new() -> Self {
        CoreServer {
            routes: Vec::new(),
            http_entry: None,
            ws_entry: None,
            config: ServerConfig::default(),
        }
    }

    /// Register an HTTP route; returns its route_id (registration order,
    /// matching the order routes were added).
    fn add_route(&mut self, method: &str, path: &str) -> usize {
        self.routes
            .push((method.to_string(), path.to_string(), 0, None));
        self.routes.len() - 1
    }

    fn add_ws_route(&mut self, path: &str) -> usize {
        self.routes.push(("GET".to_string(), path.to_string(), 1, None));
        self.routes.len() - 1
    }

    /// Register a response served entirely in Rust: requests to it never
    /// cross into Python. Returns its route_id.
    #[pyo3(signature = (method, path, status, headers, body))]
    fn add_static_route(
        &mut self,
        method: &str,
        path: &str,
        status: u16,
        headers: Vec<(String, String)>,
        body: Vec<u8>,
    ) -> usize {
        self.routes.push((
            method.to_string(),
            path.to_string(),
            2,
            Some((status, headers, body)),
        ));
        self.routes.len() - 1
    }

    fn set_http_entry(&mut self, entry: Py<PyAny>) {
        self.http_entry = Some(entry);
    }

    fn set_ws_entry(&mut self, entry: Py<PyAny>) {
        self.ws_entry = Some(entry);
    }

    #[pyo3(signature = (max_body=None, max_connections=None, idle_timeout=None))]
    fn configure(
        &mut self,
        max_body: Option<usize>,
        max_connections: Option<usize>,
        idle_timeout: Option<f64>,
    ) {
        if let Some(v) = max_body {
            self.config.max_body = v;
        }
        if let Some(v) = max_connections {
            self.config.max_connections = v;
        }
        if let Some(v) = idle_timeout {
            self.config.idle_timeout = std::time::Duration::from_secs_f64(v.max(0.0));
        }
    }

    /// Blocking serve. Call from the app's entry point; the Rust event loop
    /// owns everything from here. The GIL is released while serving, so
    /// Python handlers run normally on the tokio runtime's threads.
    #[pyo3(signature = (host, port, event_loop=None, reuse_port=false))]
    fn serve(
        &mut self,
        py: Python<'_>,
        host: &str,
        port: u16,
        event_loop: Option<Bound<'_, PyAny>>,
        reuse_port: bool,
    ) -> PyResult<()> {
        if let Some(event_loop) = event_loop {
            let _ = TASK_LOCALS.set(pyo3_async_runtimes::TaskLocals::new(event_loop));
        }
        // Clone everything we need; `detach` forbids holding pyclass
        // borrows across the release.
        let routes = std::mem::take(&mut self.routes);
        let http_entry = self
            .http_entry
            .as_ref()
            .map(|entry| entry.clone_ref(py))
            .ok_or_else(|| PyRuntimeError::new_err("set_http_entry first"))?;
        let ws_entry = self.ws_entry.as_ref().map(|entry| entry.clone_ref(py));
        let config = self.config.clone();
        let mut builder = tokio::runtime::Builder::new_multi_thread();
        builder.enable_all();
        py.detach(move || -> PyResult<()> {
            pyo3_async_runtimes::tokio::init(builder);
            let router = Arc::new(build_router(routes, http_entry, ws_entry)?);
            let address = format!("{host}:{port}");
            pyo3_async_runtimes::tokio::get_runtime().block_on(async move {
                let listener = if reuse_port {
                    let addr: std::net::SocketAddr = address
                        .parse()
                        .map_err(|e| PyRuntimeError::new_err(format!("addr {address}: {e}")))?;
                    darter_core::server::reuseport_listener(addr)
                        .map_err(|e| PyRuntimeError::new_err(format!("bind {address}: {e}")))?
                } else {
                    tokio::net::TcpListener::bind(&address)
                        .await
                        .map_err(|e| PyRuntimeError::new_err(format!("bind {address}: {e}")))?
                };
                darter_core::server::serve(listener, router, config)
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
) -> PyResult<Router> {
    let mut router = Router::new();
    let http_handler: BoxedHandler = Arc::new(move |request: Request| {
        let entry = Python::attach(|py| http_entry.clone_ref(py));
        Box::pin(async move {
            match call_http_entry(entry, request).await {
                Ok(response) => response,
                Err(err) => {
                    Python::attach(|py| err.print(py));
                    Response::new(500).json("{\"error\":\"Internal Server Error\"}")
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
    let future = Python::attach(|py| -> PyResult<_> {
        let py_request = Py::new(py, PyRequest::new(request))?;
        let coroutine = entry.bind(py).call1((py_request,))?;
        into_future(coroutine)
    })?;
    let value = future.await?;
    Python::attach(|py| -> PyResult<Response> {
        let mut py_response: PyRefMut<PyResponse> = value.bind(py).extract()?;
        Ok(py_response_to_core(py, &mut py_response))
    })
}

fn py_response_to_core(py: Python<'_>, py_response: &mut PyRefMut<'_, PyResponse>) -> Response {
    // Move, don't clone: the PyResponse is discarded after this.
    let mut response = Response::new(py_response.status);
    response.headers = std::mem::take(&mut py_response.headers);
    response.body = match py_response.stream.take() {
        Some(source) => Body::Stream(Box::new(PyChunkSource { source })),
        None => match py_response.body.take() {
            Some(bytes) => Body::Bytes(bytes),
            None => Body::Empty,
        },
    };
    let _ = py;
    response
}

async fn call_ws_entry(entry: Py<PyAny>, request: Request, socket: darter_core::router::OwnedWs) {
    let future = Python::attach(|py| -> PyResult<_> {
        let py_request = Py::new(py, PyRequest::new(request))?;
        let py_socket = Py::new(
            py,
            PyWebSocket { ws: Arc::new(tokio::sync::Mutex::new(socket)) },
        )?;
        let coroutine = entry.bind(py).call1((py_request, py_socket))?;
        into_future(coroutine)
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

#[pymodule]
fn _core(_py: Python<'_>, module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<CoreServer>()?;
    module.add_class::<PyRequest>()?;
    module.add_class::<PyResponse>()?;
    module.add_class::<PyWebSocket>()?;
    module.add_function(wrap_pyfunction!(sse_format, module)?)?;
    module.add_function(wrap_pyfunction!(websocket_accept_key, module)?)?;
    module.add_function(wrap_pyfunction!(parse_query, module)?)?;
    module.add_function(wrap_pyfunction!(percent_decode, module)?)?;
    module.add_function(wrap_pyfunction!(http_date, module)?)?;
    Ok(())
}

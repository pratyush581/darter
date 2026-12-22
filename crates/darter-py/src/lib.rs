//! `darter._core`: PyO3 bindings. The Rust HTTP server runs the event loop
//! and calls Python async handlers; streaming responses are iterated chunk
//! by chunk, no whole-response buffering.

use std::future::Future;
use std::io;
use std::pin::Pin;
use std::sync::Arc;

use pyo3::exceptions::{PyRuntimeError, PyStopAsyncIteration, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyModule, PyTuple};

use darter_core::http1;
use darter_core::multipart::parse_multipart;
use darter_core::router::{BoxedHandler, BoxedWsHandler, Router};
use darter_core::server::ServerConfig;
use darter_core::sse::SseEvent;
use darter_core::types::{Body, ChunkSource, Request, Response};
use darter_core::ws::Message;
use darter_core::ws;

type SharedWs = Arc<tokio::sync::Mutex<ws::WebSocket<
    tokio::net::tcp::OwnedReadHalf,
    tokio::net::tcp::OwnedWriteHalf,
>>>;

// ---------------------------------------------------------------------------
// Python-facing request/response objects
// ---------------------------------------------------------------------------

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct PyRequest {
    pub inner: Request,
}

#[pymethods]
impl PyRequest {
    #[getter]
    fn method(&self) -> String {
        self.inner.method.clone()
    }

    #[getter]
    fn path(&self) -> String {
        self.inner.path.clone()
    }

    #[getter]
    fn raw_query(&self) -> String {
        self.inner.raw_query.clone()
    }

    #[getter]
    fn query(&self) -> std::collections::HashMap<String, String> {
        self.inner.query.clone()
    }

    #[getter]
    fn headers(&self) -> Vec<(String, String)> {
        self.inner.headers.clone()
    }

    #[getter]
    fn params(&self) -> Vec<(String, String)> {
        self.inner.params.clone()
    }

    #[getter]
    fn load_level(&self) -> u8 {
        self.inner.load_level
    }

    #[getter]
    fn body<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        Ok(PyBytes::new(py, &self.inner.body))
    }

    #[getter]
    fn has_body_stream(&self) -> bool {
        self.inner.body_stream_rx.is_some()
    }

    /// The request body as a Python async iterator of `bytes` chunks. Reads
    /// straight from the socket pump, so an upload guard can reject an
    /// oversized upload partway through instead of after buffering.
    fn body_stream(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        match &self.inner.body_stream_rx {
            Some(rx) => {
                let stream = Py::new(py, PyBodyStream { rx: rx.clone() })?;
                Ok(stream.into_any())
            }
            None => {
                // buffered request: yield the whole body once
                let buffered = self.inner.body.clone();
                let stream = Py::new(
                    py,
                    PyBufferedBody { chunks: std::sync::Mutex::new(buffered) },
                )?;
                Ok(stream.into_any())
            }
        }
    }

    fn header(&self, name: &str) -> Option<String> {
        self.inner.header(name).map(|v| v.to_string())
    }

    fn cookie(&self, name: &str) -> Option<String> {
        self.inner.cookie(name)
    }

    fn last_event_id(&self) -> Option<String> {
        self.inner.last_event_id()
    }

    fn multipart(&self, py: Python<'_>) -> PyResult<Vec<PyPart>> {
        let content_type = self
            .inner
            .header("content-type")
            .unwrap_or_default()
            .to_string();
        let parts = parse_multipart(&self.inner.body, &content_type)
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

/// Async iterator over a streaming request body: `__anext__` awaits the
/// socket pump through the shared bounded channel.
#[pyclass]
pub struct PyBodyStream {
    rx: darter_core::types::SharedBodyRx,
}

#[pymethods]
impl PyBodyStream {
    fn __aiter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __anext__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let rx = self.rx.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let chunk = {
                let mut guard = rx.lock().await;
                guard.recv().await
            };
            match chunk {
                Some(Ok(bytes)) => {
                    Ok(Python::attach(|py| PyBytes::new(py, &bytes).into_any().unbind()))
                }
                Some(Err(err)) => Err(PyRuntimeError::new_err(err.to_string())),
                None => Err(PyStopAsyncIteration::new_err("end of request body")),
            }
        })
    }
}

/// Async iterator over a buffered request body (single chunk). Same
/// protocol, so handlers never need to know which engine is running.
#[pyclass]
pub struct PyBufferedBody {
    chunks: std::sync::Mutex<Vec<u8>>,
}

#[pymethods]
impl PyBufferedBody {
    fn __aiter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __anext__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let chunk = {
            let mut guard = self.chunks.lock().expect("body mutex");
            if guard.is_empty() {
                return Err(PyStopAsyncIteration::new_err("end of request body"));
            }
            std::mem::take(&mut *guard)
        };
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            Ok(Python::attach(|py| PyBytes::new(py, &chunk).into_any().unbind()))
        })
    }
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
            Ok(())
        })
    }

    fn send_json<'py>(&self, py: Python<'py>, text: String) -> PyResult<Bound<'py, PyAny>> {
        self.send_text(py, text)
    }

    fn send_binary<'py>(&self, py: Python<'py>, data: Vec<u8>) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.send_binary(&data).await.map_err(py_err)?;
            Ok(())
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
            Ok(())
        })
    }

    fn unpause<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.unpause();
            Ok(())
        })
    }

    #[pyo3(signature = (code=1000, reason=""))]
    fn close<'py>(
        &self,
        py: Python<'py>,
        code: u16,
        reason: &str,
    ) -> PyResult<Bound<'py, PyAny>> {
        let ws = self.ws.clone();
        let reason = reason.to_string();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            ws.lock().await.close(code, &reason).await.map_err(py_err)?;
            Ok(())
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
        .into_any()
        .unbind(),
        Message::Pong(data) => PyTuple::new(py, &[
            PyString::new(py, "pong").into_any(),
            PyBytes::new(py, &data).into_any(),
        ])
        .expect("tuple")
        .into_any()
        .unbind(),
        Message::Close(code, reason) => PyTuple::new(py, &[
            PyString::new(py, "close").into_any(),
            code.into_pyobject(py).expect("int").into_any(),
            PyString::new(py, &reason).into_any(),
        ])
        .expect("tuple")
        .into_any()
        .unbind(),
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
    fn next_chunk(
        &mut self,
    ) -> Pin<Box<dyn Future<Output = Option<io::Result<Vec<u8>>>> + Send + '_>> {
        Box::pin(async move {
            let fut = Python::attach(|py| -> PyResult<Option<_>> {
                let coroutine = self.source.bind(py).call_method0("__anext__")?;
                let future = pyo3_async_runtimes::tokio::into_future(coroutine)?;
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

#[pyclass]
pub struct CoreServer {
    // (method, path, is_websocket, stream_body)
    routes: Vec<(String, String, bool, bool)>,
    http_entry: Option<Arc<Py<PyAny>>>,
    ws_entry: Option<Arc<Py<PyAny>>>,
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

    #[pyo3(signature = (method, path, stream_body=false))]
    fn add_route(&mut self, method: &str, path: &str, stream_body: bool) {
        self.routes
            .push((method.to_string(), path.to_string(), false, stream_body));
    }

    fn add_ws_route(&mut self, path: &str) {
        self.routes
            .push(("GET".to_string(), path.to_string(), true, false));
    }

    fn set_http_entry(&mut self, entry: Py<PyAny>) {
        self.http_entry = Some(Arc::new(entry));
    }

    fn set_ws_entry(&mut self, entry: Py<PyAny>) {
        self.ws_entry = Some(Arc::new(entry));
    }

    #[pyo3(signature = (max_body=None, max_connections=None, idle_timeout=None,
                        soft_limit=None, queue_ttl=None))]
    fn configure(
        &mut self,
        max_body: Option<usize>,
        max_connections: Option<usize>,
        idle_timeout: Option<f64>,
        soft_limit: Option<usize>,
        queue_ttl: Option<f64>,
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
        if let Some(v) = soft_limit {
            self.config.soft_limit = v;
        }
        if let Some(v) = queue_ttl {
            self.config.queue_ttl = std::time::Duration::from_secs_f64(v.max(0.0));
        }
    }

    /// Blocking serve. Call from the app's entry point; the Rust event loop
    /// owns everything from here. The GIL is released while serving, so
    /// Python handlers run normally on the tokio runtime's threads.
    /// With `reuse_port`, the listener binds with SO_REUSEPORT so several
    /// worker processes can share the port; SIGTERM drains in-flight
    /// connections and exits. With `io_uring`, accepts are batched on an
    /// io_uring ring when the wheel was built with the feature and the
    /// kernel supports it; tokio's epoll reactor is the fallback.
    #[pyo3(signature = (host, port, reuse_port=false, drain_grace=None, io_uring=false))]
    fn serve(
        &self,
        py: Python<'_>,
        host: &str,
        port: u16,
        reuse_port: bool,
        drain_grace: Option<f64>,
        io_uring: bool,
    ) -> PyResult<()> {
        // Clone everything we need; `allow_threads` forbids holding pyclass
        // borrows across the release.
        let routes = self.routes.clone();
        let http_entry = self
            .http_entry
            .clone()
            .ok_or_else(|| PyRuntimeError::new_err("set_http_entry first"))?;
        let ws_entry = self.ws_entry.clone();
        let mut config = self.config.clone();
        if let Some(grace) = drain_grace {
            config.drain_grace = std::time::Duration::from_secs_f64(grace.max(0.0));
        }
        let std_listener = if reuse_port || io_uring {
            let bound = if reuse_port {
                darter_core::server::bind_reuseport(host, port)
            } else {
                darter_core::server::bind_plain(host, port)
            };
            Some(bound.map_err(|e| {
                PyRuntimeError::new_err(format!("bind {host}:{port}: {e}"))
            })?)
        } else {
            None
        };
        py.detach(move || -> PyResult<()> {
            let mut runtime_builder = tokio::runtime::Builder::new_multi_thread();
            runtime_builder.enable_all();
            pyo3_async_runtimes::tokio::init(runtime_builder);
            let router = Arc::new(build_router(routes, http_entry, ws_entry)?);
            let address = format!("{host}:{port}");
            pyo3_async_runtimes::tokio::get_runtime().block_on(async move {
                let result = match std_listener {
                    // io_uring flag: runtime accept-path selection with an
                    // epoll fallback when the feature/kernel is unavailable
                    Some(std_listener) if io_uring => {
                        darter_core::server::serve_std_auto(
                            std_listener, router, config, None,
                        )
                        .await
                    }
                    Some(std_listener) => {
                        let listener = tokio::net::TcpListener::from_std(std_listener)
                            .map_err(|e| {
                                PyRuntimeError::new_err(format!("listen {address}: {e}"))
                            })?;
                        darter_core::server::serve(listener, router, config).await
                    }
                    None => {
                        let listener = tokio::net::TcpListener::bind(&address)
                            .await
                            .map_err(|e| {
                                PyRuntimeError::new_err(format!("bind {address}: {e}"))
                            })?;
                        darter_core::server::serve(listener, router, config).await
                    }
                };
                result.map_err(|e| PyRuntimeError::new_err(e.to_string()))
            })
        })
    }

}

// ---------------------------------------------------------------------------
// Bridging helpers (free functions so they can run with the GIL released)
// ---------------------------------------------------------------------------

fn build_router(
    routes: Vec<(String, String, bool, bool)>,
    http_entry: Arc<Py<PyAny>>,
    ws_entry: Option<Arc<Py<PyAny>>>,
) -> PyResult<Router> {
    let mut router = Router::new();
    let http_handler: BoxedHandler = Arc::new(move |request: Request| {
        let entry = http_entry.clone();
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
    for (method, path, is_ws, stream_body) in routes {
        if is_ws {
            let ws_entry = ws_entry
                .clone()
                .ok_or_else(|| PyRuntimeError::new_err("set_ws_entry for websocket routes"))?;
            let handler: BoxedWsHandler = Arc::new(move |request: Request, socket| {
                let entry = ws_entry.clone();
                Box::pin(async move {
                    let _ = call_ws_entry(entry, request, socket).await;
                })
            });
            router.add_ws_raw(&path, handler);
        } else if stream_body {
            router.add_streaming_raw(&method, &path, http_handler.clone(), None);
        } else {
            router.add_raw(&method, &path, http_handler.clone());
        }
    }
    Ok(router)
}

async fn call_http_entry(entry: Arc<Py<PyAny>>, request: Request) -> PyResult<Response> {
    let future = Python::attach(|py| -> PyResult<_> {
        let py_request = Py::new(py, PyRequest { inner: request })?;
        let coroutine = entry.bind(py).call1((py_request,))?;
        pyo3_async_runtimes::tokio::into_future(coroutine)
    })?;
    let value = future.await?;
    Python::attach(|py| -> PyResult<Response> {
        let py_response: PyRef<PyResponse> = value.bind(py).extract()?;
        Ok(py_response_to_core(py, &py_response))
    })
}

fn py_response_to_core(py: Python<'_>, py_response: &PyRef<'_, PyResponse>) -> Response {
    let mut response = Response::new(py_response.status);
    for (name, value) in &py_response.headers {
        response.headers.push((name.clone(), value.clone()));
    }
    response.body = match &py_response.stream {
        Some(source) => {
            Body::Stream(Box::new(PyChunkSource { source: source.clone_ref(py) }))
        }
        None => match &py_response.body {
            Some(bytes) => Body::Bytes(bytes.clone()),
            None => Body::Empty,
        },
    };
    response
}

async fn call_ws_entry(
    entry: Arc<Py<PyAny>>,
    request: Request,
    socket: darter_core::router::OwnedWs,
) {
    let future = Python::attach(|py| -> PyResult<_> {
        let py_request = Py::new(py, PyRequest { inner: request })?;
        let py_socket = Py::new(
            py,
            PyWebSocket { ws: Arc::new(tokio::sync::Mutex::new(socket)) },
        )?;
        let coroutine = entry.bind(py).call1((py_request, py_socket))?;
        pyo3_async_runtimes::tokio::into_future(coroutine)
    });
    if let Ok(future) = future {
        let _ = future.await;
    }
}

// ---------------------------------------------------------------------------
// Utility functions
// ---------------------------------------------------------------------------

#[pyfunction]
#[pyo3(signature = (data, event=None, id=None, retry=None))]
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

#[pyfunction]
fn io_uring_available() -> bool {
    #[cfg(all(target_os = "linux", feature = "io-uring"))]
    {
        darter_core::uring::io_uring_available()
    }
    #[cfg(not(all(target_os = "linux", feature = "io-uring")))]
    {
        false
    }
}

#[pymodule]
#[pyo3(name = "darter._core")]
fn darter_core_module(_py: Python<'_>, module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<CoreServer>()?;
    module.add_class::<PyRequest>()?;
    module.add_class::<PyResponse>()?;
    module.add_class::<PyWebSocket>()?;
    module.add_class::<PyBodyStream>()?;
    module.add_class::<PyBufferedBody>()?;
    module.add_function(wrap_pyfunction!(sse_format, module)?)?;
    module.add_function(wrap_pyfunction!(websocket_accept_key, module)?)?;
    module.add_function(wrap_pyfunction!(parse_query, module)?)?;
    module.add_function(wrap_pyfunction!(percent_decode, module)?)?;
    module.add_function(wrap_pyfunction!(http_date, module)?)?;
    module.add_function(wrap_pyfunction!(io_uring_available, module)?)?;
    Ok(())
}

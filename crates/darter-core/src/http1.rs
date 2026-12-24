//! HTTP/1.1 message parsing and serialization.

use std::collections::HashMap;
use std::io;

use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

use crate::types::{Body, HeaderList, Response};

#[derive(Debug, Clone)]
pub struct HeadLimits {
    pub max_line: usize,
    pub max_headers: usize,
    pub max_body: usize,
}

impl Default for HeadLimits {
    fn default() -> Self {
        HeadLimits { max_line: 16 * 1024, max_headers: 128, max_body: 16 * 1024 * 1024 }
    }
}

pub struct Head {
    pub method: String,
    pub target: String,
    pub version: (u8, u8),
    pub headers: HeaderList,
}

/// Reads one request head. Returns `Ok(None)` on a clean EOF before any bytes.
///
/// The reader is buffered per connection: one socket read typically brings
/// in the whole head (and often the body / next pipelined request), which is
/// parsed in-buffer. Bytes past the head stay in the reader and feed
/// `read_body`, the next keep-alive request, or — via
/// [`ConnReader::into_parts`] — a websocket upgrade.
pub async fn read_head<R: AsyncRead + Unpin>(
    reader: &mut ConnReader<R>,
    limits: &HeadLimits,
) -> io::Result<Option<Head>> {
    read_head_into(reader, limits, &mut Vec::with_capacity(128)).await
}

/// `read_head` with a caller-owned line scratch buffer, reused across
/// keep-alive requests on one connection.
pub async fn read_head_into<R: AsyncRead + Unpin>(
    reader: &mut ConnReader<R>,
    limits: &HeadLimits,
    line: &mut Vec<u8>,
) -> io::Result<Option<Head>> {
    if !reader.read_line_into(limits.max_line, line).await? {
        return Ok(None);
    }
    let (method, target, version) = {
        let text = String::from_utf8_lossy(line);
        let mut parts = text.trim().split(' ');
        match (parts.next(), parts.next(), parts.next(), parts.next()) {
            (Some(method), Some(target), Some(version), None) => {
                (method.to_string(), target.to_string(), parse_version(version)?)
            }
            _ => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "malformed request line",
                ))
            }
        }
    };
    let mut headers = HeaderList::new();
    let mut terminated = false;
    for _ in 0..=limits.max_headers {
        if !reader.read_line_into(limits.max_line, line).await? {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof in headers"));
        }
        if line.is_empty() || line == b"\r" {
            terminated = true;
            break;
        }
        let text = String::from_utf8_lossy(line);
        match text.split_once(':') {
            Some((name, value)) if !name.trim().is_empty() => {
                headers.push((name.trim().to_string(), value.trim().to_string()))
            }
            _ => return Err(io::Error::new(io::ErrorKind::InvalidData, "bad header line")),
        }
    }
    if !terminated {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "too many headers"));
    }
    Ok(Some(Head { method, target, version, headers }))
}

fn parse_version(text: &str) -> io::Result<(u8, u8)> {
    match text {
        "HTTP/1.1" => Ok((1, 1)),
        "HTTP/1.0" => Ok((1, 0)),
        other => Err(io::Error::new(io::ErrorKind::InvalidData, format!("bad version {other}"))),
    }
}

/// Per-connection buffered reader. Retain one instance for the life of a
/// connection and pass it to every `read_head` / `read_body` call so bytes
/// read past a head (body, pipelined requests, websocket frames) are never
/// lost. Not cancel-safe: dropping a read future mid-flight (e.g. on
/// timeout) may lose bytes already pulled from the socket, so the
/// connection must be closed afterwards — which the server does.
pub struct ConnReader<R> {
    inner: R,
    buf: Vec<u8>,
    pos: usize,
    eof: bool,
}

/// Socket read size. A typical head fits in one fill.
const READ_CHUNK: usize = 8 * 1024;

impl<R: AsyncRead + Unpin> ConnReader<R> {
    pub fn new(inner: R) -> Self {
        ConnReader { inner, buf: Vec::new(), pos: 0, eof: false }
    }

    /// Splits into the raw reader and any buffered-but-unconsumed bytes
    /// (e.g. websocket frames that arrived with the upgrade head).
    pub fn into_parts(self) -> (R, Vec<u8>) {
        let leftover = self.buf[self.pos..].to_vec();
        (self.inner, leftover)
    }

    fn available(&self) -> &[u8] {
        &self.buf[self.pos..]
    }

    /// One socket read into the buffer's spare capacity.
    async fn fill(&mut self) -> io::Result<()> {
        if self.eof {
            return Ok(());
        }
        if self.pos == self.buf.len() {
            self.buf.clear();
            self.pos = 0;
        } else if self.pos >= READ_CHUNK {
            self.buf.drain(..self.pos);
            self.pos = 0;
        }
        if self.buf.capacity() - self.buf.len() < READ_CHUNK {
            self.buf.reserve(READ_CHUNK);
        }
        let mut read_buf = tokio::io::ReadBuf::uninit(self.buf.spare_capacity_mut());
        self.inner.read_buf(&mut read_buf).await?;
        let filled = read_buf.filled().len();
        if filled == 0 {
            self.eof = true;
        } else {
            // SAFETY: `read_buf` initialized the first `filled` bytes of the
            // spare capacity, so extending the length over them is sound.
            unsafe { self.buf.set_len(self.buf.len() + filled) };
        }
        Ok(())
    }

    /// Reads one CRLF- (or LF-) terminated line into `out`, without the
    /// terminator. `Ok(false)` means the peer closed cleanly before sending
    /// anything. `max` bounds the raw line including its terminator, as the
    /// old byte-at-a-time reader did.
    async fn read_line_into(&mut self, max: usize, out: &mut Vec<u8>) -> io::Result<bool> {
        loop {
            if let Some(rel) = self.available().iter().position(|&b| b == b'\n') {
                if rel + 1 > max {
                    return Err(io::Error::new(io::ErrorKind::InvalidData, "line too long"));
                }
                let mut end = self.pos + rel;
                if end > self.pos && self.buf[end - 1] == b'\r' {
                    end -= 1;
                }
                out.clear();
                out.extend_from_slice(&self.buf[self.pos..end]);
                self.pos += rel + 1;
                if self.pos == self.buf.len() {
                    self.buf.clear();
                    self.pos = 0;
                }
                return Ok(true);
            }
            if self.eof {
                return if self.available().is_empty() {
                    Ok(false)
                } else {
                    Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof mid-line"))
                };
            }
            if max > 0 && self.available().len() >= max {
                // No terminator yet and any completion would exceed `max`.
                return Err(io::Error::new(io::ErrorKind::InvalidData, "line too long"));
            }
            self.fill().await?;
        }
    }

    /// Fills `out` exactly, draining the buffer first. Large remainders read
    /// straight from the socket into `out` (`read_exact` never over-reads,
    /// so nothing is lost); small ones go through the buffer so a following
    /// pipelined message arriving in the same segment is retained.
    async fn read_exact_into(&mut self, out: &mut [u8]) -> io::Result<()> {
        let mut filled = 0;
        while filled < out.len() {
            let avail = self.available().len();
            if avail > 0 {
                let n = avail.min(out.len() - filled);
                out[filled..filled + n].copy_from_slice(&self.buf[self.pos..self.pos + n]);
                self.pos += n;
                filled += n;
                if self.pos == self.buf.len() {
                    self.buf.clear();
                    self.pos = 0;
                }
            } else if out.len() - filled >= READ_CHUNK {
                self.inner.read_exact(&mut out[filled..]).await?;
                filled = out.len();
            } else if self.eof {
                return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof in body"));
            } else {
                self.fill().await?;
            }
        }
        Ok(())
    }
}

/// Reads the request body (Content-Length or chunked), capped.
pub async fn read_body<R: AsyncRead + Unpin>(
    reader: &mut ConnReader<R>,
    head: &Head,
    limits: &HeadLimits,
) -> io::Result<Vec<u8>> {
    let transfer_encodings: Vec<_> = head
        .headers
        .iter()
        .filter(|(name, _)| name.eq_ignore_ascii_case("transfer-encoding"))
        .map(|(_, value)| value.as_str())
        .collect();
    let content_lengths: Vec<_> = head
        .headers
        .iter()
        .filter(|(name, _)| name.eq_ignore_ascii_case("content-length"))
        .map(|(_, value)| value.as_str())
        .collect();
    if transfer_encodings.len() > 1 || content_lengths.len() > 1 {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "duplicate body framing header"));
    }
    if !transfer_encodings.is_empty() && !content_lengths.is_empty() {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "conflicting body framing headers"));
    }
    if let Some(encoding) = transfer_encodings.first() {
        if encoding.trim().eq_ignore_ascii_case("chunked") {
            return read_chunked_body(reader, limits.max_body).await;
        }
        return Err(io::Error::new(io::ErrorKind::InvalidData, "unsupported transfer-encoding"));
    }
    let length: usize = match content_lengths.first() {
        Some(v) => v.trim().parse().map_err(|_| {
            io::Error::new(io::ErrorKind::InvalidData, "bad content-length")
        })?,
        None => 0,
    };
    if length > limits.max_body {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "body too large"));
    }
    let mut body = vec![0u8; length];
    reader.read_exact_into(&mut body).await?;
    Ok(body)
}

async fn read_chunked_body<R: AsyncRead + Unpin>(
    reader: &mut ConnReader<R>,
    max: usize,
) -> io::Result<Vec<u8>> {
    let mut body = Vec::new();
    let mut line: Vec<u8> = Vec::with_capacity(64);
    loop {
        if !reader.read_line_into(1024, &mut line).await? {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof in chunked body"));
        }
        let text = String::from_utf8_lossy(&line);
        let size_text = text.split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(size_text, 16)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "bad chunk size"))?;
        if size == 0 {
            // trailers until empty line
            loop {
                if !reader.read_line_into(1024, &mut line).await? {
                    break;
                }
                if line.is_empty() || line == b"\r" {
                    break;
                }
            }
            return Ok(body);
        }
        if size > max - body.len() {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "chunked body too large"));
        }
        let start = body.len();
        body.resize(start + size, 0);
        reader.read_exact_into(&mut body[start..]).await?;
        let mut crlf = [0u8; 2];
        reader.read_exact_into(&mut crlf).await?;
        if crlf != *b"\r\n" {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "missing chunk terminator"));
        }
    }
}

fn reason(status: u16) -> &'static str {
    match status {
        100 => "Continue", 101 => "Switching Protocols", 200 => "OK", 201 => "Created",
        202 => "Accepted", 204 => "No Content", 206 => "Partial Content",
        301 => "Moved Permanently", 302 => "Found", 303 => "See Other",
        304 => "Not Modified", 307 => "Temporary Redirect", 308 => "Permanent Redirect",
        400 => "Bad Request", 401 => "Unauthorized", 403 => "Forbidden",
        404 => "Not Found", 405 => "Method Not Allowed", 408 => "Request Timeout",
        409 => "Conflict", 413 => "Payload Too Large", 415 => "Unsupported Media Type",
        416 => "Range Not Satisfiable", 422 => "Unprocessable Entity",
        429 => "Too Many Requests", 500 => "Internal Server Error",
        501 => "Not Implemented", 502 => "Bad Gateway", 503 => "Service Unavailable",
        504 => "Gateway Timeout", _ => "",
    }
}

/// Serializes a response. Stream bodies go out chunked over HTTP/1.1 and
/// close-terminated over HTTP/1.0.
pub async fn write_response<W: AsyncWrite + Unpin>(
    writer: &mut W,
    response: &mut Response,
    keep_alive: bool,
    head_only: bool,
) -> io::Result<()> {
    write_response_with_shutdown(
        writer, response, keep_alive, head_only, None,
        &mut String::with_capacity(256),
    )
    .await
}

/// `write_response` with a caller-owned head scratch buffer, reused
/// across keep-alive requests on one connection.
pub async fn write_response_into<W: AsyncWrite + Unpin>(
    writer: &mut W,
    response: &mut Response,
    keep_alive: bool,
    head_only: bool,
    head: &mut String,
) -> io::Result<()> {
    write_response_with_shutdown(
        writer, response, keep_alive, head_only, None, head,
    )
    .await
}

/// Like [`write_response`]; when the shutdown watch flips while a
/// streamed body is being written, the stream is terminated cleanly
/// (final 0-chunk) instead of being cut mid-frame, so SSE clients see
/// a clean end during graceful shutdown.
pub async fn write_response_with_shutdown<W: AsyncWrite + Unpin>(
    writer: &mut W,
    response: &mut Response,
    keep_alive: bool,
    head_only: bool,
    mut shutdown_rx: Option<&mut tokio::sync::watch::Receiver<bool>>,
    head: &mut String,
) -> io::Result<()> {
    use std::fmt::Write as _;
    head.clear();
    let _ = write!(head, "HTTP/1.1 {} {}\r\n", response.status,
                   reason(response.status));
    head.push_str("server: darter\r\ndate: ");
    push_http_date(head);
    head.push_str("\r\n");

    let has_header = |name: &str| {
        response
            .headers
            .iter()
            .any(|(k, _)| k.eq_ignore_ascii_case(name))
    };
    let no_body_status = matches!(response.status, 100..=199 | 204 | 304);
    let no_body = head_only || no_body_status;
    let mut chunked = false;
    let mut close_after = false;
    match &mut response.body {
        Body::Stream(_) => {
            chunked = !no_body;
            if chunked && !has_header("transfer-encoding") {
                head.push_str("transfer-encoding: chunked\r\n");
            }
            close_after = !no_body; // streamed responses do not reuse the connection
        }
        Body::Bytes(bytes) => {
            if !no_body_status && !has_header("content-length") {
                let _ = write!(head, "content-length: {}\r\n", bytes.len());
            }
        }
        Body::Shared(bytes) => {
            if !no_body_status && !has_header("content-length") {
                let _ = write!(head, "content-length: {}\r\n", bytes.len());
            }
        }
        Body::Empty => {
            if !no_body_status && !has_header("content-length") {
                head.push_str("content-length: 0\r\n");
            }
        }
    }
    for (name, value) in &response.headers {
        head.push_str(name);
        head.push_str(": ");
        head.push_str(value);
        head.push_str("\r\n");
    }
    if !has_header("connection") {
        if keep_alive && !close_after {
            head.push_str("connection: keep-alive\r\n");
        } else {
            head.push_str("connection: close\r\n");
        }
    }
    head.push_str("\r\n");

    if no_body {
        writer.write_all(head.as_bytes()).await?;
        return writer.flush().await;
    }
    // Fixed bodies go out with the head in one vectored write (one
    // syscall in the common case) instead of head-then-body writes.
    match &response.body {
        Body::Bytes(bytes) => {
            write_vectored_all(writer, &[head.as_bytes(), bytes.as_slice()]).await?;
            return writer.flush().await;
        }
        Body::Shared(bytes) => {
            write_vectored_all(writer, &[head.as_bytes(), bytes.as_ref()]).await?;
            return writer.flush().await;
        }
        Body::Empty => {
            writer.write_all(head.as_bytes()).await?;
            return writer.flush().await;
        }
        Body::Stream(_) => {
            writer.write_all(head.as_bytes()).await?;
        }
    }
    match &mut response.body {
        Body::Stream(source) => {
            loop {
                let next = source.next_chunk();
                tokio::pin!(next);
                let item = match shutdown_rx.as_deref_mut() {
                    Some(rx) if !*rx.borrow() => {
                        tokio::select! {
                            item = &mut next => item,
                            _ = rx.changed() => None,
                        }
                    }
                    Some(_) => None, // shutdown already signalled
                    None => next.await,
                };
                let Some(item) = item else { break };
                let chunk = item?;
                if chunk.is_empty() {
                    continue;
                }
                write_chunk(writer, &chunk).await?;
            }
            if chunked {
                writer.write_all(b"0\r\n\r\n").await?;
            }
            writer.flush().await
        }
        // Fixed bodies were already written with the head above.
        Body::Bytes(_) | Body::Shared(_) | Body::Empty => writer.flush().await,
    }
}

/// Write all slices, handling partial vectored writes.
async fn write_vectored_all<W: AsyncWrite + Unpin>(
    writer: &mut W,
    slices: &[&[u8]],
) -> io::Result<()> {
    let mut bufs: Vec<io::IoSlice<'_>> =
        slices.iter().map(|s| io::IoSlice::new(s)).collect();
    let mut view: &mut [io::IoSlice<'_>] = &mut bufs;
    while view.iter().any(|b| !b.is_empty()) {
        let written = writer.write_vectored(view).await?;
        if written == 0 {
            return Err(io::Error::new(io::ErrorKind::WriteZero, "vectored write returned 0"));
        }
        io::IoSlice::advance_slices(&mut view, written);
    }
    Ok(())
}

async fn write_chunk<W: AsyncWrite + Unpin>(
    writer: &mut W,
    chunk: &[u8],
) -> io::Result<()> {
    let size_line = format!("{:x}\r\n", chunk.len());
    write_vectored_all(writer, &[size_line.as_bytes(), chunk, b"\r\n"]).await?;
    writer.flush().await
}

thread_local! {
    /// RFC 7231 date cached at 1s granularity, per thread: formatting
    /// civil-from-days per response is wasted work when the header
    /// only changes once a second, and a thread-local avoids the
    /// mutex + String clone a shared cache paid per response.
    static DATE_CACHE: std::cell::RefCell<(u64, String)> =
        const { std::cell::RefCell::new((0, String::new())) };
}

fn with_http_date<R>(f: impl FnOnce(&str) -> R) -> R {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    DATE_CACHE.with(|cache| {
        let mut cache = cache.borrow_mut();
        if cache.0 != now || cache.1.is_empty() {
            cache.0 = now;
            cache.1 = format_http_date(now);
        }
        f(&cache.1)
    })
}

pub fn http_date() -> String {
    with_http_date(|date| date.to_string())
}

/// Append the cached Date value to `out` without cloning it.
pub fn push_http_date(out: &mut String) {
    with_http_date(|date| out.push_str(date))
}

fn format_http_date(now: u64) -> String {
    let days = now / 86_400;
    let secs = now % 86_400;
    let (year, month, day) = civil_from_days(days as i64);
    let wd = (days + 4) % 7; // 1970-01-01 was a Thursday
    const WDAYS: [&str; 7] = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
    const MONTHS: [&str; 12] = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    format!(
        "{}, {:02} {} {:04} {:02}:{:02}:{:02} GMT",
        WDAYS[wd as usize],
        day,
        MONTHS[(month - 1) as usize],
        year,
        secs / 3600,
        (secs % 3600) / 60,
        secs % 60
    )
}

/// Howard Hinnant's civil-from-days algorithm.
fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m, d)
}

pub fn parse_query(raw: &str) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for pair in raw.split('&') {
        if pair.is_empty() {
            continue;
        }
        let (k, v) = match pair.split_once('=') {
            Some((k, v)) => (k, v),
            None => (pair, ""),
        };
        out.insert(percent_decode(k), percent_decode(v));
    }
    out
}

pub fn percent_decode(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'%' if i + 2 < bytes.len() => {
                let hex = std::str::from_utf8(&bytes[i + 1..i + 3]).unwrap_or("");
                match u8::from_str_radix(hex, 16) {
                    Ok(v) => {
                        out.push(v);
                        i += 3;
                    }
                    Err(_) => {
                        out.push(bytes[i]);
                        i += 1;
                    }
                }
            }
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b => {
                out.push(b);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

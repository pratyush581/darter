//! HTTP/1.1 message parsing and serialization.

use std::collections::HashMap;
use std::io;

use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

use crate::types::{Body, HeaderList, Request, Response};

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
pub async fn read_head<R: AsyncRead + Unpin>(
    reader: &mut R,
    limits: &HeadLimits,
) -> io::Result<Option<Head>> {
    let line = match read_crlf_line(reader, limits.max_line).await? {
        None => return Ok(None),
        Some(l) => l,
    };
    let text = String::from_utf8_lossy(&line).into_owned();
    let parts: Vec<&str> = text.trim().split(' ').collect();
    if parts.len() != 3 {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "malformed request line"));
    }
    let version = parse_version(parts[2])?;
    let mut headers = HeaderList::new();
    let mut terminated = false;
    for _ in 0..=limits.max_headers {
        let hline = read_crlf_line(reader, limits.max_line)
            .await?
            .ok_or_else(|| io::Error::new(io::ErrorKind::UnexpectedEof, "eof in headers"))?;
        if hline.is_empty() || hline == b"\r" {
            terminated = true;
            break;
        }
        let text = String::from_utf8_lossy(&hline).into_owned();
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
    Ok(Some(Head { method: parts[0].to_string(), target: parts[1].to_string(), version, headers }))
}

fn parse_version(text: &str) -> io::Result<(u8, u8)> {
    match text {
        "HTTP/1.1" => Ok((1, 1)),
        "HTTP/1.0" => Ok((1, 0)),
        other => Err(io::Error::new(io::ErrorKind::InvalidData, format!("bad version {other}"))),
    }
}

/// Reads one CRLF-terminated line (returns the line WITHOUT the terminator).
/// `Ok(None)` means the peer closed cleanly before sending anything.
pub async fn read_crlf_line<R: AsyncRead + Unpin>(
    reader: &mut R,
    max: usize,
) -> io::Result<Option<Vec<u8>>> {
    let mut buf: Vec<u8> = Vec::with_capacity(128);
    let mut byte = [0u8; 1];
    loop {
        let n = reader.read(&mut byte).await?;
        if n == 0 {
            return if buf.is_empty() {
                Ok(None)
            } else {
                Err(io::Error::new(io::ErrorKind::UnexpectedEof, "eof mid-line"))
            };
        }
        buf.push(byte[0]);
        if buf.len() > max {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "line too long"));
        }
        if byte[0] == b'\n' {
            if buf.ends_with(b"\r\n") {
                buf.pop();
                buf.pop();
            } else {
                buf.pop();
            }
            return Ok(Some(buf));
        }
    }
}

/// Reads the request body (Content-Length or chunked), capped.
pub async fn read_body<R: AsyncRead + Unpin>(
    reader: &mut R,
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
    reader.read_exact(&mut body).await?;
    Ok(body)
}

async fn read_chunked_body<R: AsyncRead + Unpin>(
    reader: &mut R,
    max: usize,
) -> io::Result<Vec<u8>> {
    let mut body = Vec::new();
    loop {
        let line = read_crlf_line(reader, 1024).await?.ok_or_else(|| {
            io::Error::new(io::ErrorKind::UnexpectedEof, "eof in chunked body")
        })?;
        let text = String::from_utf8_lossy(&line);
        let size_text = text.split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(size_text, 16)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "bad chunk size"))?;
        if size == 0 {
            // trailers until empty line
            loop {
                match read_crlf_line(reader, 1024).await? {
                    None => break,
                    Some(l) if l.is_empty() || l == b"\r" => break,
                    Some(_) => continue,
                }
            }
            return Ok(body);
        }
        if body.len() + size > max {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "chunked body too large"));
        }
        let mut chunk = vec![0u8; size];
        reader.read_exact(&mut chunk).await?;
        body.extend_from_slice(&chunk);
        let mut crlf = [0u8; 2];
        reader.read_exact(&mut crlf).await?;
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
    let mut head = format!("HTTP/1.1 {} {}\r\n", response.status, reason(response.status));
    head.push_str("server: darter\r\n");
    head.push_str(&format!("date: {}\r\n", http_date()));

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
                head.push_str(&format!("content-length: {}\r\n", bytes.len()));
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

    // Batched writes: one write syscall for header + fixed body, and stream
    // chunks coalesced into ~32KB batches instead of one syscall per chunk.
    let mut frame = Vec::with_capacity(head.len() + 128);
    frame.extend_from_slice(head.as_bytes());

    if no_body {
        writer.write_all(&frame).await?;
        return writer.flush().await;
    }
    match &mut response.body {
        Body::Stream(source) => {
            let mut batch = frame; // header bytes go out with the first batch
            while let Some(item) = source.next_chunk().await {
                let chunk = item?;
                if chunk.is_empty() {
                    continue;
                }
                if chunked {
                    batch.extend_from_slice(format!("{:x}\r\n", chunk.len()).as_bytes());
                    batch.extend_from_slice(&chunk);
                    batch.extend_from_slice(b"\r\n");
                } else {
                    batch.extend_from_slice(&chunk);
                }
                if batch.len() >= 32 * 1024 {
                    writer.write_all(&batch).await?;
                    writer.flush().await?;
                    batch.clear();
                }
            }
            if !batch.is_empty() {
                writer.write_all(&batch).await?;
                writer.flush().await?;
            }
            if chunked {
                writer.write_all(b"0\r\n\r\n").await?;
            }
            writer.flush().await
        }
        Body::Bytes(bytes) => {
            if !head_only && response.status != 204 && response.status != 304 {
                frame.extend_from_slice(bytes);
            }
            writer.write_all(&frame).await?;
            writer.flush().await
        }
        Body::Empty => {
            writer.write_all(&frame).await?;
            writer.flush().await
        }
    }
}

fn http_date() -> String {
    // RFC 7231 date without pulling chrono: seconds-precision UTC from the
    // unix epoch is enough for a Date header.
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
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

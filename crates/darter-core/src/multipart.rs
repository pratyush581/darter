//! Multipart/form-data parsing (RFC 7578).

#[derive(Debug, Clone)]
pub struct Part {
    pub name: String,
    pub filename: Option<String>,
    pub content_type: Option<String>,
    pub data: Vec<u8>,
}

#[derive(Debug)]
pub enum MultipartError {
    NotMultipart,
    NoBoundary,
    Malformed(&'static str),
}

impl std::fmt::Display for MultipartError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            MultipartError::NotMultipart => write!(f, "content-type is not multipart/form-data"),
            MultipartError::NoBoundary => write!(f, "missing multipart boundary"),
            MultipartError::Malformed(m) => write!(f, "malformed multipart body: {m}"),
        }
    }
}

pub fn boundary_from_content_type(content_type: &str) -> Result<String, MultipartError> {
    let lower = content_type.to_ascii_lowercase();
    if !lower.starts_with("multipart/form-data") && !lower.starts_with("multipart/mixed") {
        return Err(MultipartError::NotMultipart);
    }
    for param in content_type.split(';').skip(1) {
        let param = param.trim();
        if let Some((k, v)) = param.split_once('=') {
            if k.trim().eq_ignore_ascii_case("boundary") {
                let value = v.trim().trim_matches('"');
                if !value.is_empty() {
                    return Ok(value.to_string());
                }
            }
        }
    }
    Err(MultipartError::NoBoundary)
}

/// Parses a fully-buffered multipart body with the same semantics as
/// the Python MultipartParser (parity-tested): preamble/epilogue are
/// ignored, a boundary look-alike inside a part body only ends the part
/// when followed by `--`, CRLF, or transport padding + CRLF (RFC 2046),
/// headerless parts and bare-LF line endings are tolerated.
pub fn parse_multipart(body: &[u8], content_type: &str) -> Result<Vec<Part>, MultipartError> {
    let boundary = boundary_from_content_type(content_type)?;
    let mut delimiter = Vec::with_capacity(boundary.len() + 2);
    delimiter.extend_from_slice(b"--");
    delimiter.extend_from_slice(boundary.as_bytes());
    let mut search = Vec::with_capacity(delimiter.len() + 2);
    search.extend_from_slice(b"\r\n");
    search.extend_from_slice(&delimiter);

    // First real delimiter (preamble before it is ignored).
    let mut cursor = 0usize;
    loop {
        let Some(found) = find(&body[cursor..], &delimiter) else {
            return Err(MultipartError::Malformed("boundary not found"));
        };
        let after = cursor + found + delimiter.len();
        if delimiter_verdict(body, after) {
            cursor = after;
            break;
        }
        cursor += found + 1;
    }

    let mut parts = Vec::new();
    loop {
        // Just past "--boundary": padding, then "--" (close) or EOL.
        let mut index = cursor;
        while index < body.len() && (body[index] == b' ' || body[index] == b'\t') {
            index += 1;
        }
        if body[index..].starts_with(b"--") {
            break; // closing delimiter; epilogue ignored
        }
        if body[index..].starts_with(b"\r\n") {
            cursor = index + 2;
        } else if body[index..].starts_with(b"\n") {
            cursor = index + 1;
        } else {
            return Err(MultipartError::Malformed("truncated part"));
        }

        // Headers end at a blank line; a part may have no headers.
        let (name, filename, part_type);
        if body[cursor..].starts_with(b"\r\n") {
            cursor += 2;
            name = String::new();
            filename = None;
            part_type = None;
        } else if body[cursor..].starts_with(b"\n") {
            cursor += 1;
            name = String::new();
            filename = None;
            part_type = None;
        } else {
            let Some(header_end) = find(&body[cursor..], b"\r\n\r\n") else {
                return Err(MultipartError::Malformed("missing part headers end"));
            };
            let header_text =
                String::from_utf8_lossy(&body[cursor..cursor + header_end]).into_owned();
            cursor += header_end + 4;
            let parsed = parse_part_headers(&header_text);
            name = parsed.0;
            filename = parsed.1;
            part_type = parsed.2;
        }

        // Body ends at the next *real* CRLF + delimiter.
        let mut offset = cursor;
        let next = loop {
            let Some(found) = find(&body[offset..], &search) else {
                return Err(MultipartError::Malformed("unterminated part"));
            };
            let candidate = offset + found;
            if delimiter_verdict(body, candidate + search.len()) {
                break candidate;
            }
            offset = candidate + 1; // look-alike; body data
        };
        parts.push(Part {
            name,
            filename,
            content_type: part_type,
            data: body[cursor..next].to_vec(),
        });
        cursor = next + search.len();
    }
    Ok(parts)
}

/// True when bytes after a "--boundary" candidate make it a real
/// delimiter: optional transport padding, then "--", CRLF, or LF.
fn delimiter_verdict(body: &[u8], start: usize) -> bool {
    let mut index = start;
    while index < body.len() && (body[index] == b' ' || body[index] == b'\t') {
        index += 1;
    }
    body[index..].starts_with(b"--")
        || body[index..].starts_with(b"\r\n")
        || body[index..].starts_with(b"\n")
}

fn parse_part_headers(text: &str) -> (String, Option<String>, Option<String>) {
    let mut name = String::new();
    let mut filename = None;
    let mut content_type = None;
    for line in text.split("\r\n") {
        let lower = line.to_ascii_lowercase();
        if lower.starts_with("content-disposition:") {
            for param in split_params(&line[20..]) {
                let param = param.trim();
                if let Some((k, v)) = split_disposition(param) {
                    match k.as_str() {
                        "name" => name = v,
                        "filename" => filename = Some(v),
                        _ => {}
                    }
                }
            }
        } else if lower.starts_with("content-type:") {
            content_type = Some(line[13..].trim().to_string());
        }
    }
    (name, filename, content_type)
}

fn split_disposition(param: &str) -> Option<(String, String)> {
    let (k, v) = param.split_once('=')?;
    let value = v.trim().trim_matches('"').replace("\\\"", "\"");
    Some((k.trim().to_ascii_lowercase(), value))
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || haystack.len() < needle.len() {
        return None;
    }
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

/// Split disposition params on ';' outside quoted strings, so a filename
/// like "a;b.png" survives.
fn split_params(text: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut start = 0;
    let mut quoted = false;
    for (index, ch) in text.char_indices() {
        match ch {
            '"' => quoted = !quoted,
            ';' if !quoted => {
                parts.push(&text[start..index]);
                start = index + 1;
            }
            _ => {}
        }
    }
    parts.push(&text[start..]);
    parts
}

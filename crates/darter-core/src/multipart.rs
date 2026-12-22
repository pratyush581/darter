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

/// Parses a fully-buffered multipart body. (Streaming multipart over the
/// socket is the next step; the parser API below is built to move there.)
pub fn parse_multipart(body: &[u8], content_type: &str) -> Result<Vec<Part>, MultipartError> {
    let boundary = boundary_from_content_type(content_type)?;
    let mut delimiter = Vec::with_capacity(boundary.len() + 4);
    delimiter.extend_from_slice(b"--");
    delimiter.extend_from_slice(boundary.as_bytes());

    let mut parts = Vec::new();
    let mut cursor = 0usize;

    // first delimiter
    let Some(first) = find(&body[cursor..], &delimiter) else {
        return Err(MultipartError::Malformed("boundary not found"));
    };
    cursor += first + delimiter.len();

    loop {
        if body[cursor..].starts_with(b"--") {
            break; // closing delimiter
        }
        // optional CRLF after delimiter
        if body[cursor..].starts_with(b"\r\n") {
            cursor += 2;
        } else if cursor >= body.len() {
            return Err(MultipartError::Malformed("truncated part"));
        }

        // headers end at CRLFCRLF
        let Some(header_end) = find(&body[cursor..], b"\r\n\r\n") else {
            return Err(MultipartError::Malformed("missing part headers end"));
        };
        let header_text = String::from_utf8_lossy(&body[cursor..cursor + header_end]).into_owned();
        cursor += header_end + 4;

        let (name, filename, part_type) = parse_part_headers(&header_text);

        // body ends at CRLF + delimiter
        let mut search = Vec::with_capacity(delimiter.len() + 2);
        search.extend_from_slice(b"\r\n");
        search.extend_from_slice(&delimiter);
        let Some(next) = find(&body[cursor..], &search) else {
            return Err(MultipartError::Malformed("unterminated part"));
        };
        parts.push(Part {
            name,
            filename,
            content_type: part_type,
            data: body[cursor..cursor + next].to_vec(),
        });
        cursor += next + search.len();
    }
    Ok(parts)
}

fn parse_part_headers(text: &str) -> (String, Option<String>, Option<String>) {
    let mut name = String::new();
    let mut filename = None;
    let mut content_type = None;
    for line in text.split("\r\n") {
        let lower = line.to_ascii_lowercase();
        if lower.starts_with("content-disposition:") {
            for param in line[20..].split(';') {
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

use std::collections::HashMap;
use std::io::Result;
use std::sync::Arc;

use futures_util::stream;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use darter_core::http1;
use darter_core::http1::HeadLimits;
use darter_core::multipart::parse_multipart;
use darter_core::router::{Resolution, Router};
use darter_core::sse::SseEvent;
use darter_core::types::{Request, Response};
use darter_core::ws::Message;
use darter_core::{serve, ServerConfig};

fn request(method: &str, path: &str, body: &[u8]) -> Request {
    Request {
        method: method.into(),
        path: path.into(),
        raw_query: String::new(),
        query: HashMap::new(),
        headers: Vec::new(),
        params: Vec::new(),
        body: body.to_vec(),
        body_stream_rx: None,
        load_level: 0,
        version: (1, 1),
    }
}

#[test]
fn router_matches_params_and_methods() {
    let mut router = Router::new();
    router.add("GET", "/users/{user_id}/posts/{post_id}", |req| async move {
        Response::new(200).text(req.path.clone())
    });
    router.add("POST", "/users", |_| async move {
        Response::new(201).text("created")
    });

    match router.resolve("GET", "/users/42/posts/7".into()) {
        Resolution::Match(_, params) => {
            assert_eq!(params, vec![("user_id".into(), "42".into()), ("post_id".into(), "7".into())]);
        }
        other => panic!("expected match, got {other:?}"),
    }
    match router.resolve("DELETE", "/users/42/posts/7".into()) {
        Resolution::MethodNotAllowed(allowed) => {
            assert!(allowed.iter().any(|m| m == "GET"));
        }
        other => panic!("expected 405, got {other:?}"),
    }
    assert!(matches!(router.resolve("GET", "/nope".into()), Resolution::NotFound));
}

#[test]
fn sse_event_format() {
    let event = SseEvent::typed("token", "hello")
        .with_id("12")
        .with_retry(3000);
    assert_eq!(event.format(), "retry: 3000\nevent: token\nid: 12\ndata: hello\n\n");

    let multiline = SseEvent::data("a\nb");
    assert_eq!(multiline.format(), "data: a\ndata: b\n\n");
}

#[test]
fn multipart_parses_parts() {
    let body = b"--X\r\n\
content-disposition: form-data; name=\"note\"\r\n\r\n\
hello world\r\n\
--X\r\n\
content-disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n\
content-type: image/png\r\n\r\n\
\x89PNG\r\n\
--X--\r\n";
    let parts = parse_multipart(body, "multipart/form-data; boundary=X").unwrap();
    assert_eq!(parts.len(), 2);
    assert_eq!(parts[0].name, "note");
    assert_eq!(parts[0].data, b"hello world");
    assert_eq!(parts[1].filename.as_deref(), Some("a.png"));
    assert_eq!(parts[1].content_type.as_deref(), Some("image/png"));
    assert_eq!(parts[1].data, b"\x89PNG");
}

#[tokio::test]
async fn server_end_to_end() -> Result<()> {
    let mut router = Router::new();
    router.add("GET", "/hello/{name}", |req| async move {
        let name = req
            .params
            .iter()
            .find(|(k, _)| k == "name")
            .map(|(_, v)| v.clone())
            .unwrap_or_default();
        Response::new(200).text(format!("hi {name}"))
    });
    router.add("GET", "/stream", |_| async move {
        let chunks = vec![Ok::<_, std::io::Error>(b"one".to_vec()), Ok(b"two".to_vec())];
        Response::new(200)
            .with_header("content-type", "text/plain")
            .stream(Box::pin(stream::iter(chunks)))
    });
    router.add("POST", "/echo", |req| async move {
        Response::new(200).with_bytes("application/octet-stream", req.body)
    });
    router.add_ws("/ws", |mut _req, mut ws| async move {
        while let Ok(message) = ws.recv().await {
            match message {
                Message::Text(text) => {
                    if ws.send_text(&format!("echo: {text}")).await.is_err() {
                        break;
                    }
                }
                Message::Close(..) => break,
                _ => {}
            }
        }
    });

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let port = listener.local_addr()?.port();
    tokio::spawn(serve(
        listener,
        Arc::new(router),
        ServerConfig { idle_timeout: std::time::Duration::from_secs(5), ..Default::default() },
    ));

    // plain request
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(b"GET /hello/darter HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.starts_with("HTTP/1.1 200 OK"), "{text}");
    assert!(text.ends_with("hi darter"), "{text}");

    // chunked stream
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(b"GET /stream HTTP/1.1\r\nhost: x\r\n\r\n").await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.contains("transfer-encoding: chunked"), "{text}");
    assert!(text.ends_with("3\r\none\r\n3\r\ntwo\r\n0\r\n\r\n"), "{text}");

    // echo body
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"POST /echo HTTP/1.1\r\nhost: x\r\ncontent-length: 5\r\nconnection: close\r\n\r\nhello",
    )
    .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    assert!(String::from_utf8_lossy(&buf).ends_with("hello"));

    // websocket: handshake + echo
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"GET /ws HTTP/1.1\r\nhost: x\r\nupgrade: websocket\r\nconnection: Upgrade\r\nsec-websocket-key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n",
    )
    .await?;
    let mut head = Vec::new();
    let mut byte = [0u8; 1];
    while !head.ends_with(b"\r\n\r\n") {
        sock.read_exact(&mut byte).await?;
        head.push(byte[0]);
    }
    let head_text = String::from_utf8_lossy(&head);
    assert!(head_text.contains("101 Switching Protocols"), "{head_text}");
    assert!(
        head_text.contains("s3pPLMBiTxaQ9kYGzzhZRbK+xOo="),
        "accept key wrong: {head_text}"
    );
    // client text frame (masked, as required)
    let payload = b"ping";
    let mut frame = vec![0x81u8, 0x80 | payload.len() as u8, 0, 0, 0, 0];
    for (i, b) in payload.iter().enumerate() {
        frame.push(b ^ [0u8, 0, 0, 0][i % 4]);
    }
    sock.write_all(&frame).await?;
    // read echo response
    let mut resp = vec![0u8; 64];
    let n = sock.read(&mut resp).await?;
    // 81 04 e-c-h-o... (server frames are unmasked)
    assert_eq!(&resp[..2], &[0x81, 0x05]);
    assert_eq!(&resp[2..2 + 5], b"echo:");

    Ok(())
}

#[tokio::test]
async fn streaming_request_body_pumps_chunks() -> Result<()> {
    use darter_core::types::Request as Req;

    let mut router = Router::new();
    // native streaming handler: consume the channel directly
    let handler: darter_core::router::BoxedHandler = Arc::new(|req: Req| {
        Box::pin(async move {
            let mut chunks = 0usize;
            let mut total = 0usize;
            if let Some(rx) = &req.body_stream_rx {
                let mut guard = rx.lock().await;
                while let Some(item) = guard.recv().await {
                    match item {
                        Ok(chunk) => {
                            chunks += 1;
                            total += chunk.len();
                        }
                        Err(_) => break,
                    }
                }
            }
            Response::new(200).text(format!("{chunks}/{total}"))
        })
    });
    router.add_streaming_raw("POST", "/upload-count", handler, None);

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let port = listener.local_addr()?.port();
    tokio::spawn(serve(listener, Arc::new(router), ServerConfig::default()));

    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    let body = vec![0xABu8; 300_000];
    let head = format!(
        "POST /upload-count HTTP/1.1\r\nhost: x\r\ncontent-length: {}\r\nconnection: close\r\n\r\n",
        body.len()
    );
    sock.write_all(head.as_bytes()).await?;
    sock.write_all(&body).await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    // 300_000 bytes arrive as ~5 bounded chunks, not one buffer
    assert!(text.contains("5/300000"), "{text}");
    Ok(())
}

#[tokio::test]
async fn streaming_request_body_enforces_cap() -> Result<()> {
    use darter_core::types::Request as Req;

    let mut router = Router::new();
    let handler: darter_core::router::BoxedHandler = Arc::new(|req: Req| {
        Box::pin(async move {
            let mut total = 0usize;
            let mut err = String::new();
            if let Some(rx) = &req.body_stream_rx {
                let mut guard = rx.lock().await;
                while let Some(item) = guard.recv().await {
                    match item {
                        Ok(chunk) => total += chunk.len(),
                        Err(e) => {
                            err = e.to_string();
                            break;
                        }
                    }
                }
            }
            Response::new(200).text(format!("{total}:{err}"))
        })
    });
    // cap far below the body the client sends
    router.add_streaming_raw("POST", "/capped", handler, Some(64 * 1024));

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let port = listener.local_addr()?.port();
    tokio::spawn(serve(listener, Arc::new(router), ServerConfig::default()));

    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    let body = vec![0u8; 200_000];
    let head = format!(
        "POST /capped HTTP/1.1\r\nhost: x\r\ncontent-length: {}\r\nconnection: close\r\n\r\n",
        body.len()
    );
    sock.write_all(head.as_bytes()).await?;
    // the server stops reading mid-body and closes; ignore write errors
    let _ = sock.write_all(&body).await;
    let mut buf = Vec::new();
    let _ = sock.read_to_end(&mut buf).await;
    let text = String::from_utf8_lossy(&buf);
    // rejected partway: the pump read two 64KB chunks (131072 > cap) before
    // the error arrived — not after buffering the whole body
    assert!(text.contains("131072:payload too large"), "{text}");
    Ok(())
}

// ---------------------------------------------------------------------------
// Load shedding: tiers, TTL admission queue, storms
// ---------------------------------------------------------------------------

async fn start_shedding_server(
    soft: usize,
    hard: usize,
    ttl_ms: u64,
) -> Result<u16> {
    let mut router = Router::new();
    router.add("GET", "/ok", |req| async move {
        Response::new(200).text(format!("level={}", req.load_level))
    });
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let port = listener.local_addr()?.port();
    tokio::spawn(serve(
        listener,
        Arc::new(router),
        ServerConfig {
            soft_limit: soft,
            max_connections: hard,
            queue_ttl: std::time::Duration::from_millis(ttl_ms),
            ..Default::default()
        },
    ));
    Ok(port)
}

async fn open_idle(port: u16) -> Result<tokio::net::TcpStream> {
    tokio::net::TcpStream::connect(("127.0.0.1", port)).await
}

/// Sends one GET on a fresh connection (or on an already-open queued one).
/// Write errors are tolerated: a shed connection is closed by the server
/// before we write.
async fn send_get_on(sock: &mut tokio::net::TcpStream) -> Result<String> {
    let _ = sock
        .write_all(b"GET /ok HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        .await;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    Ok(String::from_utf8_lossy(&buf).into_owned())
}

#[tokio::test]
async fn hard_limit_serves_503_immediately() -> Result<()> {
    let port = start_shedding_server(4, 4, 200).await?;
    let mut held = Vec::new();
    for _ in 0..4 {
        held.push(open_idle(port).await?);
    }
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let mut sock = open_idle(port).await?;
    let response = send_get_on(&mut sock).await?;
    assert!(response.starts_with("HTTP/1.1 503"), "{response}");
    Ok(())
}

#[tokio::test]
async fn ttl_queue_admits_when_a_slot_frees() -> Result<()> {
    let port = start_shedding_server(4, 4, 2000).await?;
    let mut held = Vec::new();
    for _ in 0..4 {
        held.push(open_idle(port).await?);
    }
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    // 5th connection enters the TTL queue (over soft, under hard)
    let mut queued = open_idle(port).await?;
    // a slot frees
    held.remove(0);
    tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    let response = send_get_on(&mut queued).await?;
    assert!(response.starts_with("HTTP/1.1 200"), "{response}");
    // all 4 slots busy at dispatch -> minimal tier reported to the handler
    assert!(response.contains("level=2"), "{response}");
    Ok(())
}

#[tokio::test]
async fn ttl_queue_sheds_on_expiry() -> Result<()> {
    let port = start_shedding_server(4, 4, 150).await?;
    let mut held = Vec::new();
    for _ in 0..4 {
        held.push(open_idle(port).await?);
    }
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let mut queued = open_idle(port).await?;
    // no slot frees within the TTL
    tokio::time::sleep(std::time::Duration::from_millis(400)).await;
    let response = send_get_on(&mut queued).await?;
    assert!(response.starts_with("HTTP/1.1 503"), "{response}");
    Ok(())
}

#[tokio::test]
async fn connection_storm_sheds_and_survives() -> Result<()> {
    let port = start_shedding_server(5, 10, 200).await?;
    let mut handles = Vec::new();
    for _ in 0..20 {
        handles.push(tokio::spawn(async move {
            let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port))
                .await
                .unwrap();
            send_get_on(&mut sock).await.unwrap()
        }));
    }
    let mut ok = 0;
    let mut shed = 0;
    let mut other = 0;
    for handle in handles {
        let response = handle.await?;
        if response.starts_with("HTTP/1.1 200") {
            ok += 1;
        } else if response.starts_with("HTTP/1.1 503") {
            shed += 1;
        } else {
            other += 1;
        }
    }
    // every connection got a verdict; the server never hung or dropped one
    assert_eq!(ok + shed, 20, "unexpected responses: {other}");
    assert_eq!(other, 0);
    // once the storm drains, the server is fully available again
    tokio::time::sleep(std::time::Duration::from_millis(150)).await;
    let mut sock = open_idle(port).await?;
    let response = send_get_on(&mut sock).await?;
    assert!(response.starts_with("HTTP/1.1 200"), "{response}");
    assert!(response.contains("level=0"), "{response}");
    Ok(())
}

#[test]
fn parse_request_head() {
    let raw = b"GET /a?b=c HTTP/1.1\r\nhost: example\r\n\r\n";
    let mut cursor = &raw[..];
    let head = tokio::runtime::Runtime::new()
        .unwrap()
        .block_on(async { http1::read_head(&mut cursor, &http1::HeadLimits::default()).await });
    let head = head.unwrap().unwrap();
    assert_eq!(head.method, "GET");
    assert_eq!(head.target, "/a?b=c");
    assert_eq!(head.headers[0].0.to_ascii_lowercase(), "host");
    let _ = cursor;
}

#[tokio::test]
async fn response_framing_handles_empty_and_head_bodies() -> Result<()> {
    let (mut writer, mut reader) = tokio::io::duplex(512);
    let mut response = Response::new(200);
    http1::write_response(&mut writer, &mut response, true, false).await?;
    drop(writer);
    let mut bytes = Vec::new();
    reader.read_to_end(&mut bytes).await?;
    assert!(String::from_utf8_lossy(&bytes).contains("content-length: 0\r\n"));

    // HEAD: headers only, no content-length (body would not follow)
    let (mut writer, mut reader) = tokio::io::duplex(512);
    let mut response = Response::new(200).with_bytes("text/plain", b"hello".to_vec());
    http1::write_response(&mut writer, &mut response, true, true).await?;
    drop(writer);
    let mut bytes = Vec::new();
    reader.read_to_end(&mut bytes).await?;
    let text = String::from_utf8_lossy(&bytes);
    assert!(!text.contains("content-length"));
    assert!(text.ends_with("\r\n\r\n"));
    Ok(())
}

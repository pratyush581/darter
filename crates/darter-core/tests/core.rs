use std::io::Result;
use std::sync::Arc;

use futures_util::stream;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use darter_core::http1;
use darter_core::http1::HeadLimits;
use darter_core::multipart::parse_multipart;
use darter_core::router::{Resolution, Router};
use darter_core::sse::SseEvent;
use darter_core::types::Response;
use darter_core::ws::Message;
use darter_core::{serve, ServerConfig};

#[test]
fn router_matches_params_and_methods() {
    let mut router = Router::new();
    router.add("GET", "/users/{user_id}/posts/{post_id}", |req| async move {
        Response::new(200).text(req.path.clone())
    });
    router.add("POST", "/users", |_| async move {
        Response::new(201).text("created")
    });

    match router.resolve("GET", "/users/42/posts/7") {
        Resolution::Match(_, _, params) => {
            assert_eq!(params, vec![("user_id".into(), "42".into()), ("post_id".into(), "7".into())]);
        }
        other => panic!("expected match, got {other:?}"),
    }
    match router.resolve("DELETE", "/users/42/posts/7") {
        Resolution::MethodNotAllowed(allowed) => {
            assert!(allowed.iter().any(|m| m == "GET"));
        }
        other => panic!("expected 405, got {other:?}"),
    }
    assert!(matches!(router.resolve("GET", "/nope"), Resolution::NotFound));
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
    assert!(n >= 12, "short ws echo: {n} bytes");
    // server frames are unmasked; payload is "echo: ping" (10 bytes)
    assert_eq!(&resp[..2], &[0x81, 0x0a]);
    assert_eq!(&resp[2..12], b"echo: ping");

    Ok(())
}

#[test]
fn parse_request_head() {
    let raw = b"GET /a?b=c HTTP/1.1\r\nhost: example\r\n\r\n";
    let mut reader = http1::ConnReader::new(&raw[..]);
    let head = tokio::runtime::Runtime::new()
        .unwrap()
        .block_on(async { http1::read_head(&mut reader, &HeadLimits::default()).await });
    let head = head.unwrap().unwrap();
    assert_eq!(head.method, "GET");
    assert_eq!(head.target, "/a?b=c");
    assert_eq!(head.headers[0].0.to_ascii_lowercase(), "host");
    let (_, leftover) = reader.into_parts();
    assert!(leftover.is_empty());
}

#[tokio::test]
async fn buffered_reader_keeps_leftover_bytes() {
    // Head + chunked body (with trailer) + next pipelined head, all in one
    // buffer: nothing past the first head may be lost.
    let raw = b"POST /echo HTTP/1.1\r\nhost: x\r\ntransfer-encoding: chunked\r\n\r\n\
5\r\nhello\r\n0\r\nx-trailer: y\r\n\r\n\
GET /next HTTP/1.1\r\nhost: x\r\n\r\n";
    let mut reader = http1::ConnReader::new(&raw[..]);
    let limits = HeadLimits::default();
    let head = http1::read_head(&mut reader, &limits).await.unwrap().unwrap();
    assert_eq!(head.method, "POST");
    let body = http1::read_body(&mut reader, &head, &limits).await.unwrap();
    assert_eq!(body, b"hello");
    let head = http1::read_head(&mut reader, &limits).await.unwrap().unwrap();
    assert_eq!(head.target, "/next");
    // Clean EOF after the last head.
    assert!(http1::read_head(&mut reader, &limits).await.unwrap().is_none());
}

#[tokio::test]
async fn buffered_reader_large_body_and_pipelined_head() {
    // Body larger than the read chunk exercises the direct-read path; the
    // pipelined head after it must still be intact.
    let mut raw = Vec::new();
    raw.extend_from_slice(b"POST /echo HTTP/1.1\r\nhost: x\r\ncontent-length: 20000\r\n\r\n");
    raw.extend_from_slice(&[b'x'; 20000]);
    raw.extend_from_slice(b"GET /after HTTP/1.1\r\nhost: x\r\n\r\n");
    let mut reader = http1::ConnReader::new(&raw[..]);
    let limits = HeadLimits::default();
    let head = http1::read_head(&mut reader, &limits).await.unwrap().unwrap();
    let body = http1::read_body(&mut reader, &head, &limits).await.unwrap();
    assert_eq!(body, vec![b'x'; 20000]);
    let head = http1::read_head(&mut reader, &limits).await.unwrap().unwrap();
    assert_eq!(head.target, "/after");
}

#[tokio::test]
async fn buffered_reader_head_split_across_reads() {
    let (mut writer, reader) = tokio::io::duplex(64);
    tokio::spawn(async move {
        for piece in [&b"GET /a HTTP/1.1\r"[..], b"\nhost: x\r", b"\n\r\n"] {
            writer.write_all(piece).await.unwrap();
            tokio::task::yield_now().await;
        }
    });
    let mut reader = http1::ConnReader::new(reader);
    let head = http1::read_head(&mut reader, &HeadLimits::default())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(head.target, "/a");
    assert_eq!(head.headers.len(), 1);
}

#[tokio::test]
async fn buffered_pipelining_end_to_end() -> Result<()> {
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

    // Two pipelined requests in a single write.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"GET /hello/one HTTP/1.1\r\nhost: x\r\n\r\n\
GET /hello/two HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n",
    )
    .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    let one = text.find("hi one").expect(&text);
    let two = text.find("hi two").expect(&text);
    assert!(one < two, "{text}");

    // Content-Length body + pipelined request in a single write.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"POST /echo HTTP/1.1\r\nhost: x\r\ncontent-length: 5\r\n\r\nhello\
GET /hello/after HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n",
    )
    .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.contains("hello"), "{text}");
    assert!(text.ends_with("hi after"), "{text}");

    // Chunked body + pipelined request in a single write.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"POST /echo HTTP/1.1\r\nhost: x\r\ntransfer-encoding: chunked\r\n\r\n\
5\r\nhello\r\n0\r\n\r\n\
GET /hello/chunked HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n",
    )
    .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.contains("hello"), "{text}");
    assert!(text.ends_with("hi chunked"), "{text}");

    // 100-continue: head first, body after the interim response.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"POST /echo HTTP/1.1\r\nhost: x\r\ncontent-length: 5\r\nexpect: 100-continue\r\nconnection: close\r\n\r\n",
    )
    .await?;
    let mut interim = [0u8; 25];
    sock.read_exact(&mut interim).await?;
    assert_eq!(&interim, b"HTTP/1.1 100 Continue\r\n\r\n");
    sock.write_all(b"hello").await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    assert!(String::from_utf8_lossy(&buf).ends_with("hello"));

    // 100-continue with the body already sent alongside the head.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"POST /echo HTTP/1.1\r\nhost: x\r\ncontent-length: 5\r\nexpect: 100-continue\r\nconnection: close\r\n\r\nhello",
    )
    .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.starts_with("HTTP/1.1 100 Continue"), "{text}");
    assert!(text.ends_with("hello"), "{text}");

    // Large body + pipelined request in a single write.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    let mut payload =
        b"POST /echo HTTP/1.1\r\nhost: x\r\ncontent-length: 65536\r\n\r\n".to_vec();
    payload.extend_from_slice(&[b'x'; 65536]);
    payload.extend_from_slice(
        b"GET /hello/large HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n",
    );
    sock.write_all(&payload).await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.contains(&"x".repeat(65536)), "echo body truncated");
    assert!(text.ends_with("hi large"), "pipelined response missing");

    // Websocket frame sent in the same write as the upgrade head.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    let mut upgrade = b"GET /ws HTTP/1.1\r\nhost: x\r\nupgrade: websocket\r\nconnection: Upgrade\r\nsec-websocket-key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".to_vec();
    let payload = b"ping";
    upgrade.extend_from_slice(&[0x81u8, 0x80 | payload.len() as u8, 0, 0, 0, 0]);
    upgrade.extend_from_slice(payload);
    sock.write_all(&upgrade).await?;
    let mut head = Vec::new();
    let mut byte = [0u8; 1];
    while !head.ends_with(b"\r\n\r\n") {
        sock.read_exact(&mut byte).await?;
        head.push(byte[0]);
    }
    assert!(String::from_utf8_lossy(&head).contains("101 Switching Protocols"));
    let mut resp = vec![0u8; 64];
    let n = sock.read(&mut resp).await?;
    assert!(n >= 12, "short ws echo: {n} bytes");
    assert_eq!(&resp[..2], &[0x81, 0x0a]);
    assert_eq!(&resp[2..12], b"echo: ping");

    Ok(())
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

    // HEAD: headers only; content-length is the would-be GET length
    let (mut writer, mut reader) = tokio::io::duplex(512);
    let mut response = Response::new(200).with_bytes("text/plain", b"hello".to_vec());
    http1::write_response(&mut writer, &mut response, true, true).await?;
    drop(writer);
    let mut bytes = Vec::new();
    reader.read_to_end(&mut bytes).await?;
    let text = String::from_utf8_lossy(&bytes);
    assert!(text.contains("content-length: 5\r\n"), "{text}");
    assert!(text.ends_with("\r\n\r\n"));
    Ok(())
}

#[test]
fn router_route_ids_static_and_trie_precedence() {
    let mut router = Router::new();
    let param_id = router.add("GET", "/users/{user_id}", |_| async move {
        Response::new(200).text("param")
    });
    let literal_id = router.add("GET", "/users/me", |_| async move {
        Response::new(200).text("me")
    });
    let static_id = router.add_static(
        "GET",
        "/healthz",
        darter_core::StaticResponse::new(
            200,
            vec![("content-type".into(), "application/json".into())],
            br#"{"status":"ok"}"#.to_vec(),
        ),
    );
    let options_id = router.add("OPTIONS", "/users/me", |_| async move {
        Response::new(200).text("custom options")
    });

    // Literal beats param, and the id is the registration order.
    match router.resolve("GET", "/users/me") {
        Resolution::Match(id, _, params) => {
            assert_eq!(id, literal_id);
            assert!(params.is_empty());
        }
        other => panic!("expected literal match, got {other:?}"),
    }
    match router.resolve("GET", "/users/42") {
        Resolution::Match(id, _, params) => {
            assert_eq!(id, param_id);
            assert_eq!(params, vec![("user_id".into(), "42".into())]);
        }
        other => panic!("expected param match, got {other:?}"),
    }
    // HEAD falls back to the GET static route.
    match router.resolve("HEAD", "/healthz") {
        Resolution::Static(id, response, _) => {
            assert_eq!(id, static_id);
            assert_eq!(&*response.body, br#"{"status":"ok"}"#);
        }
        other => panic!("expected static, got {other:?}"),
    }
    // Registered OPTIONS wins over automatic OPTIONS (405+Allow).
    match router.resolve("OPTIONS", "/users/me") {
        Resolution::Match(id, _, _) => assert_eq!(id, options_id),
        other => panic!("expected options handler, got {other:?}"),
    }
    // 405 lists methods from both literal and trie candidates.
    match router.resolve("DELETE", "/users/me") {
        Resolution::MethodNotAllowed(allowed) => {
            assert!(allowed.iter().any(|m| m == "GET"), "{allowed:?}");
            assert!(allowed.iter().any(|m| m == "OPTIONS"), "{allowed:?}");
        }
        other => panic!("expected 405, got {other:?}"),
    }
    // Trie backtracking: literal branch dead-ends, param branch matches.
    let mut router = Router::new();
    router.add("GET", "/a/b/c", |_| async move { Response::new(200) });
    router.add("GET", "/a/{x}/d", |_| async move { Response::new(200) });
    match router.resolve("GET", "/a/b/d") {
        Resolution::Match(_, _, params) => {
            assert_eq!(params, vec![("x".into(), "b".into())]);
        }
        other => panic!("expected backtracked param match, got {other:?}"),
    }
}

#[test]
fn router_catchall_precedence() {
    let mut router = Router::new();
    let catchall_id = router.add("GET", "/static/{file_path:path}", |_| async move {
        Response::new(200).text("catchall")
    });
    let param_id = router.add("GET", "/static/{name}", |_| async move {
        Response::new(200).text("param")
    });
    let literal_id = router.add("GET", "/static/logo.png", |_| async move {
        Response::new(200).text("literal")
    });
    // Nested path and mount root hit the catch-all.
    for (path, captured) in [
        ("/static/css/site.css", "css/site.css"),
        ("/static", ""),
        ("/static/", ""),
    ] {
        match router.resolve("GET", path) {
            Resolution::Match(id, _, params) => {
                assert_eq!(id, catchall_id, "{path}");
                assert_eq!(
                    params,
                    vec![("file_path".into(), captured.into())],
                    "{path}"
                );
            }
            other => panic!("expected catchall for {path}, got {other:?}"),
        }
    }
    // Param and literal beat the catch-all.
    match router.resolve("GET", "/static/readme") {
        Resolution::Match(id, _, _) => assert_eq!(id, param_id),
        other => panic!("expected param, got {other:?}"),
    }
    match router.resolve("GET", "/static/logo.png") {
        Resolution::Match(id, _, _) => assert_eq!(id, literal_id),
        other => panic!("expected literal, got {other:?}"),
    }
    // HEAD falls back to the GET catch-all; POST is a 405.
    assert!(matches!(
        router.resolve("HEAD", "/static/a/b"),
        Resolution::Match(id, _, _) if id == catchall_id
    ));
    assert!(matches!(
        router.resolve("POST", "/static/a/b"),
        Resolution::MethodNotAllowed(_)
    ));
}

#[tokio::test]
async fn static_route_and_reuseport_workers() -> Result<()> {
    // Two SO_REUSEPORT listeners on one port, each serving: the kernel
    // distributes connections; every request must succeed either way.
    let make_router = || {
        let mut router = Router::new();
        router.add_static(
            "GET",
            "/healthz",
            darter_core::StaticResponse::new(
                200,
                vec![("content-type".into(), "application/json".into())],
                br#"{"status":"ok"}"#.to_vec(),
            ),
        );
        router.add("GET", "/hello/{name}", |req| async move {
            assert!(req.route_id.is_some());
            Response::new(200).text("hi")
        });
        Arc::new(router)
    };
    let probe = std::net::TcpListener::bind("127.0.0.1:0")?;
    let port = probe.local_addr()?.port();
    drop(probe);
    let addr: std::net::SocketAddr = format!("127.0.0.1:{port}").parse().unwrap();
    for _ in 0..2 {
        let listener = darter_core::server::reuseport_listener(addr)?;
        tokio::spawn(serve(
            listener,
            make_router(),
            ServerConfig {
                idle_timeout: std::time::Duration::from_secs(5),
                ..Default::default()
            },
        ));
    }
    for _ in 0..10 {
        let mut sock = tokio::net::TcpStream::connect(addr).await?;
        sock.write_all(
            b"GET /healthz HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n",
        )
        .await?;
        let mut buf = Vec::new();
        sock.read_to_end(&mut buf).await?;
        let text = String::from_utf8_lossy(&buf);
        assert!(text.starts_with("HTTP/1.1 200 OK"), "{text}");
        assert!(text.ends_with(r#"{"status":"ok"}"#), "{text}");
        assert!(text.contains("date: "), "{text}");
    }
    Ok(())
}

#[tokio::test]
async fn problem_details_and_graceful_drain() -> Result<()> {
    let mut router = Router::new();
    router.add("GET", "/slow", |_| async move {
        tokio::time::sleep(std::time::Duration::from_millis(400)).await;
        Response::new(200).text("done")
    });
    router.add("POST", "/echo", |req| async move {
        Response::new(200).with_bytes("application/octet-stream", req.body)
    });
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let port = listener.local_addr()?.port();
    let (shutdown_tx, shutdown_rx) = tokio::sync::oneshot::channel::<()>();
    let server = tokio::spawn(darter_core::server::serve_with_shutdown(
        listener,
        Arc::new(router),
        ServerConfig {
            max_body: 8,
            shutdown_timeout: std::time::Duration::from_secs(5),
            ..Default::default()
        },
        async move {
            let _ = shutdown_rx.await;
        },
    ));

    // Core-generated errors are RFC 7807 problem details.
    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(b"GET /missing HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.starts_with("HTTP/1.1 404"), "{text}");
    assert!(text.contains("content-type: application/problem+json"), "{text}");
    assert!(text.contains(r#""title":"Not Found""#), "{text}");
    assert!(text.contains(r#""instance":"/missing""#), "{text}");

    let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    sock.write_all(
        b"POST /echo HTTP/1.1\r\nhost: x\r\ncontent-length: 20\r\nconnection: close\r\n\r\n01234567890123456789",
    )
    .await?;
    let mut buf = Vec::new();
    sock.read_to_end(&mut buf).await?;
    let text = String::from_utf8_lossy(&buf);
    assert!(text.starts_with("HTTP/1.1 413"), "{text}");
    assert!(text.contains(r#""title":"Payload Too Large""#), "{text}");

    // Idle keep-alive connection: must not block the drain.
    let mut idle = tokio::net::TcpStream::connect(("127.0.0.1", port)).await?;
    idle.write_all(b"GET /slow HTTP/1.1\r\nhost: x\r\n\r\n").await?;
    // In-flight slow request on another connection.
    let slow = tokio::spawn(async move {
        let mut sock = tokio::net::TcpStream::connect(("127.0.0.1", port))
            .await
            .unwrap();
        sock.write_all(b"GET /slow HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
            .await
            .unwrap();
        let mut buf = Vec::new();
        sock.read_to_end(&mut buf).await.unwrap();
        String::from_utf8_lossy(&buf).into_owned()
    });
    tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    let started = std::time::Instant::now();
    shutdown_tx.send(()).unwrap();
    let slow_text = slow.await.unwrap();
    assert!(slow_text.starts_with("HTTP/1.1 200"), "{slow_text}");
    assert!(slow_text.ends_with("done"), "{slow_text}");
    // The idle connection also had a slow request in flight; it drains too.
    let mut buf = Vec::new();
    idle.read_to_end(&mut buf).await?;
    assert!(String::from_utf8_lossy(&buf).contains("done"));
    tokio::time::timeout(std::time::Duration::from_secs(3), server)
        .await
        .expect("server drained promptly")
        .unwrap()?;
    assert!(started.elapsed() < std::time::Duration::from_secs(3));
    // Listener is closed.
    assert!(tokio::net::TcpStream::connect(("127.0.0.1", port)).await.is_err());
    Ok(())
}

#[tokio::test]
async fn bind_listener_backlog_and_serve() -> Result<()> {
    // Both bind paths share the 4096 backlog (tokio bind defaults to
    // 1024, asyncio to 100; a burst past the backlog drops SYNs).
    assert_eq!(darter_core::server::LISTEN_BACKLOG, 4096);
    let probe = std::net::TcpListener::bind("127.0.0.1:0")?;
    let addr = probe.local_addr()?;
    drop(probe);
    let listener = darter_core::server::bind_listener(addr, false)?;
    // Pending handshakes queue in the backlog before any accept:
    // 256 connects complete against the listening socket alone.
    let mut pending = Vec::new();
    for _ in 0..256 {
        pending.push(tokio::net::TcpStream::connect(addr).await?);
    }
    drop(pending);
    drop(listener);
    Ok(())
}

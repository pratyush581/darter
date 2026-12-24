//! Server-side RFC 6455 websockets over any tokio reader/writer pair.

use std::io;

use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

use crate::types::{HeaderList, Request};

pub const GUID: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

pub const OP_CONT: u8 = 0x0;
pub const OP_TEXT: u8 = 0x1;
pub const OP_BINARY: u8 = 0x2;
pub const OP_CLOSE: u8 = 0x8;
pub const OP_PING: u8 = 0x9;
pub const OP_PONG: u8 = 0xA;

pub const NORMAL_CLOSE: u16 = 1000;
pub const GOING_AWAY: u16 = 1001;
pub const PROTOCOL_ERROR: u16 = 1002;
pub const MESSAGE_TOO_BIG: u16 = 1009;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Message {
    Text(String),
    Binary(Vec<u8>),
    Ping(Vec<u8>),
    Pong(Vec<u8>),
    Close(u16, String),
}

#[derive(Debug)]
pub enum WsError {
    Io(io::Error),
    Protocol(&'static str),
    Closed,
}

impl From<io::Error> for WsError {
    fn from(e: io::Error) -> Self {
        WsError::Io(e)
    }
}

impl std::fmt::Display for WsError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            WsError::Io(e) => write!(f, "io error: {e}"),
            WsError::Protocol(m) => write!(f, "protocol error: {m}"),
            WsError::Closed => write!(f, "closed"),
        }
    }
}

pub fn is_upgrade(headers: &HeaderList) -> bool {
    let has_upgrade = headers
        .iter()
        .any(|(k, v)| k.eq_ignore_ascii_case("upgrade") && v.eq_ignore_ascii_case("websocket"));
    let has_connection = headers
        .iter()
        .any(|(k, v)| k.eq_ignore_ascii_case("connection") && v.to_ascii_lowercase().contains("upgrade"));
    has_upgrade && has_connection
}

pub fn accept_key(client_key: &str) -> String {
    use sha1_compat::Sha1;
    let mut hasher = Sha1::new();
    hasher.update(client_key.as_bytes());
    hasher.update(GUID.as_bytes());
    b64(&hasher.finalize())
}

fn b64(data: &[u8]) -> String {
    const TABLE: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::new();
    for chunk in data.chunks(3) {
        let b = [
            chunk[0],
            chunk.get(1).copied().unwrap_or(0),
            chunk.get(2).copied().unwrap_or(0),
        ];
        let n = ((b[0] as u32) << 16) | ((b[1] as u32) << 8) | b[2] as u32;
        out.push(TABLE[(n >> 18) as usize & 63] as char);
        out.push(TABLE[(n >> 12) as usize & 63] as char);
        out.push(if chunk.len() > 1 { TABLE[(n >> 6) as usize & 63] as char } else { '=' });
        out.push(if chunk.len() > 2 { TABLE[n as usize & 63] as char } else { '=' });
    }
    out
}

// SHA-1 without a dependency (FIPS 180-1). The websocket GUID makes it a
// handshake token only; it is not used for anything security-critical.
mod sha1_compat {
    pub struct Sha1 {
        state: [u32; 5],
        buffer: Vec<u8>,
        length: u64,
    }

    impl Sha1 {
        pub fn new() -> Self {
            Sha1 {
                state: [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0],
                buffer: Vec::new(),
                length: 0,
            }
        }

        pub fn update(&mut self, data: &[u8]) {
            self.buffer.extend_from_slice(data);
            self.length += data.len() as u64;
            while self.buffer.len() >= 64 {
                let block: [u8; 64] = self.buffer[..64].try_into().unwrap();
                self.process(&block);
                self.buffer.drain(..64);
            }
        }

        pub fn finalize(mut self) -> [u8; 20] {
            let bit_length = self.length * 8;
            self.buffer.push(0x80);
            while self.buffer.len() % 64 != 56 {
                self.buffer.push(0);
            }
            self.buffer.extend_from_slice(&bit_length.to_be_bytes());
            let mut offset = 0;
            while offset < self.buffer.len() {
                let block: [u8; 64] = self.buffer[offset..offset + 64].try_into().unwrap();
                self.process(&block);
                offset += 64;
            }
            let mut out = [0u8; 20];
            for (i, word) in self.state.iter().enumerate() {
                out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
            }
            out
        }

        fn process(&mut self, block: &[u8; 64]) {
            let mut w = [0u32; 80];
            for i in 0..16 {
                w[i] = u32::from_be_bytes(block[i * 4..i * 4 + 4].try_into().unwrap());
            }
            for i in 16..80 {
                w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
            }
            let (mut a, mut b, mut c, mut d, mut e) =
                (self.state[0], self.state[1], self.state[2], self.state[3], self.state[4]);
            for (i, &wi) in w.iter().enumerate() {
                let (f, k) = match i {
                    0..=19 => ((b & c) | ((!b) & d), 0x5A827999u32),
                    20..=39 => (b ^ c ^ d, 0x6ED9EBA1),
                    40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1BBCDC),
                    _ => (b ^ c ^ d, 0xCA62C1D6),
                };
                let temp = a
                    .rotate_left(5)
                    .wrapping_add(f)
                    .wrapping_add(e)
                    .wrapping_add(k)
                    .wrapping_add(wi);
                e = d;
                d = c;
                c = b.rotate_left(30);
                b = a;
                a = temp;
            }
            self.state[0] = self.state[0].wrapping_add(a);
            self.state[1] = self.state[1].wrapping_add(b);
            self.state[2] = self.state[2].wrapping_add(c);
            self.state[3] = self.state[3].wrapping_add(d);
            self.state[4] = self.state[4].wrapping_add(e);
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum WsState {
    Open,
    Closed,
}

pub struct WebSocket<R, W> {
    reader: R,
    writer: W,
    /// Bytes already read from the socket before the upgrade (frames that
    /// arrived in the same segment as the HTTP head), consumed before any
    /// further socket reads.
    pending: Vec<u8>,
    pending_pos: usize,
    pub state: WsState,
    pub close_code: Option<u16>,
    pub max_message: usize,
    /// Flow control: while false, recv() blocks and nothing is read from the
    /// socket, so the client's TCP stack backs up. send() still works.
    readable_tx: tokio::sync::watch::Sender<bool>,
    readable_rx: tokio::sync::watch::Receiver<bool>,
}

impl<R: AsyncRead + Unpin, W: AsyncWrite + Unpin> WebSocket<R, W> {
    pub fn new(reader: R, writer: W) -> Self {
        Self::with_pending(reader, writer, Vec::new())
    }

    /// Like `new`, but `pending` holds bytes already read past the upgrade
    /// head; they are consumed before reading from `reader` again.
    pub fn with_pending(reader: R, writer: W, pending: Vec<u8>) -> Self {
        let (readable_tx, readable_rx) = tokio::sync::watch::channel(true);
        WebSocket {
            reader,
            writer,
            pending,
            pending_pos: 0,
            state: WsState::Closed,
            close_code: None,
            max_message: 16 * 1024 * 1024,
            readable_tx,
            readable_rx,
        }
    }

    /// Performs the 101 handshake using the request's headers.
    pub async fn accept(mut self, request: &Request) -> Result<Self, WsError> {
        let key = request
            .header("sec-websocket-key")
            .ok_or(WsError::Protocol("missing Sec-WebSocket-Key"))?;
        let accept = accept_key(key);
        let mut response = format!(
            "HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\nconnection: upgrade\r\nsec-websocket-accept: {accept}\r\n"
        );
        // echo a chosen subprotocol if offered
        if let Some((_, protocols)) = request
            .headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case("sec-websocket-protocol"))
        {
            if let Some(first) = protocols.split(',').next() {
                let chosen = first.trim();
                if !chosen.is_empty() {
                    response.push_str(&format!("sec-websocket-protocol: {chosen}\r\n"));
                }
            }
        }
        response.push_str("\r\n");
        self.writer.write_all(response.as_bytes()).await?;
        self.writer.flush().await?;
        self.state = WsState::Open;
        Ok(self)
    }

    pub fn pause(&mut self) {
        let _ = self.readable_tx.send(false);
    }

    pub fn unpause(&mut self) {
        let _ = self.readable_tx.send(true);
    }

    pub async fn send_text(&mut self, text: &str) -> Result<(), WsError> {
        self.send_frame(OP_TEXT, text.as_bytes()).await
    }

    pub async fn send_binary(&mut self, data: &[u8]) -> Result<(), WsError> {
        self.send_frame(OP_BINARY, data).await
    }

    pub async fn send_json(&mut self, value: &str) -> Result<(), WsError> {
        self.send_frame(OP_TEXT, value.as_bytes()).await
    }

    pub async fn send_ping(&mut self, data: &[u8]) -> Result<(), WsError> {
        self.send_frame(OP_PING, data).await
    }

    pub async fn send_pong(&mut self, data: &[u8]) -> Result<(), WsError> {
        self.send_frame(OP_PONG, data).await
    }

    pub async fn close(&mut self, code: u16, reason: &str) -> Result<(), WsError> {
        if self.state == WsState::Closed {
            return Ok(());
        }
        let mut payload = Vec::with_capacity(2 + reason.len());
        payload.extend_from_slice(&code.to_be_bytes());
        payload.extend_from_slice(reason.as_bytes());
        self.send_frame(OP_CLOSE, &payload).await?;
        self.state = WsState::Closed;
        self.close_code = Some(code);
        Ok(())
    }

    /// Next message. Pings are answered automatically and never returned.
    /// Blocks while paused.
    pub async fn recv(&mut self) -> Result<Message, WsError> {
        let mut buffer: Vec<u8> = Vec::new();
        let mut opcode = 0u8;
        let mut started = false;
        loop {
            while !*self.readable_rx.borrow_and_update() {
                if self.readable_rx.changed().await.is_err() {
                    return Err(WsError::Closed);
                }
            }
            let (fin, frame_op, payload) = self.read_frame().await?;
            match frame_op {
                OP_TEXT | OP_BINARY => {
                    if started {
                        self.close(PROTOCOL_ERROR, "unexpected new frame").await?;
                        return Err(WsError::Protocol("unexpected new frame"));
                    }
                    opcode = frame_op;
                    started = true;
                }
                OP_CONT => {
                    if !started {
                        self.close(PROTOCOL_ERROR, "continuation without start").await?;
                        return Err(WsError::Protocol("continuation without start"));
                    }
                }
                OP_PING => {
                    self.send_pong(&payload).await?;
                    continue;
                }
                OP_PONG => return Ok(Message::Pong(payload)),
                OP_CLOSE => {
                    let (code, reason) = parse_close(&payload);
                    if self.state != WsState::Closed {
                        let mut echo = Vec::with_capacity(2);
                        echo.extend_from_slice(&code.to_be_bytes());
                        let _ = self.send_frame(OP_CLOSE, &echo).await;
                    }
                    self.state = WsState::Closed;
                    self.close_code = Some(code);
                    return Ok(Message::Close(code, reason));
                }
                _ => {
                    self.close(PROTOCOL_ERROR, "unknown opcode").await?;
                    return Err(WsError::Protocol("unknown opcode"));
                }
            }
            if buffer.len() + payload.len() > self.max_message {
                self.close(MESSAGE_TOO_BIG, "message too big").await?;
                return Err(WsError::Protocol("message too big"));
            }
            buffer.extend_from_slice(&payload);
            if fin {
                return match opcode {
                    OP_TEXT => match String::from_utf8(buffer) {
                        Ok(text) => Ok(Message::Text(text)),
                        Err(_) => {
                            self.close(PROTOCOL_ERROR, "invalid utf-8").await?;
                            Err(WsError::Protocol("invalid utf-8"))
                        }
                    },
                    _ => Ok(Message::Binary(buffer)),
                };
            }
        }
    }

    async fn send_frame(&mut self, opcode: u8, payload: &[u8]) -> Result<(), WsError> {
        if self.state != WsState::Open && opcode != OP_CLOSE {
            return Err(WsError::Closed);
        }
        let mut header = Vec::with_capacity(10);
        header.push(0x80 | opcode);
        let length = payload.len();
        if length < 126 {
            header.push(length as u8);
        } else if length < 65536 {
            header.push(126);
            header.extend_from_slice(&(length as u16).to_be_bytes());
        } else {
            header.push(127);
            header.extend_from_slice(&(length as u64).to_be_bytes());
        }
        self.writer.write_all(&header).await?;
        if !payload.is_empty() {
            self.writer.write_all(payload).await?;
        }
        self.writer.flush().await?;
        Ok(())
    }

    async fn read_frame(&mut self) -> Result<(bool, u8, Vec<u8>), WsError> {
        let mut head = [0u8; 2];
        self.read_exact_buf(&mut head).await?;
        let fin = head[0] & 0x80 != 0;
        let rsv = head[0] & 0x70;
        if rsv != 0 {
            return Err(WsError::Protocol("reserved bits set"));
        }
        let opcode = head[0] & 0x0F;
        let masked = head[1] & 0x80 != 0;
        let mut length = (head[1] & 0x7F) as usize;
        if length == 126 {
            let mut buf = [0u8; 2];
            self.read_exact_buf(&mut buf).await?;
            length = u16::from_be_bytes(buf) as usize;
        } else if length == 127 {
            let mut buf = [0u8; 8];
            self.read_exact_buf(&mut buf).await?;
            length = u64::from_be_bytes(buf) as usize;
        }
        if length > self.max_message {
            return Err(WsError::Protocol("frame too big"));
        }
        let mut mask = [0u8; 4];
        if masked {
            self.read_exact_buf(&mut mask).await?;
        }
        let mut payload = vec![0u8; length];
        if length > 0 {
            self.read_exact_buf(&mut payload).await?;
        }
        if masked {
            for i in 0..payload.len() {
                payload[i] ^= mask[i % 4];
            }
        }
        Ok((fin, opcode, payload))
    }

    /// Fills `out` exactly, draining any pending pre-upgrade bytes first.
    async fn read_exact_buf(&mut self, out: &mut [u8]) -> io::Result<()> {
        let mut filled = 0;
        if self.pending_pos < self.pending.len() && !out.is_empty() {
            let n = (self.pending.len() - self.pending_pos).min(out.len());
            out[..n].copy_from_slice(&self.pending[self.pending_pos..self.pending_pos + n]);
            self.pending_pos += n;
            filled = n;
            if self.pending_pos == self.pending.len() {
                self.pending.clear();
                self.pending_pos = 0;
            }
        }
        if filled < out.len() {
            self.reader.read_exact(&mut out[filled..]).await?;
        }
        Ok(())
    }
}

fn parse_close(payload: &[u8]) -> (u16, String) {
    if payload.len() >= 2 {
        let code = u16::from_be_bytes([payload[0], payload[1]]);
        let reason = String::from_utf8_lossy(&payload[2..]).into_owned();
        (code, reason)
    } else {
        (NORMAL_CLOSE, String::new())
    }
}

//! Server-Sent Events: typed events, ids, retry hints.

/// One SSE event. `format` renders the wire format; a stream of these (plus
/// keep-alive comments) is a chunked response body with
/// `content-type: text/event-stream`.
#[derive(Debug, Clone, Default)]
pub struct SseEvent {
    pub data: String,
    pub event: Option<String>,
    pub id: Option<String>,
    pub retry: Option<u64>,
}

impl SseEvent {
    pub fn data(data: impl Into<String>) -> Self {
        SseEvent { data: data.into(), ..SseEvent::default() }
    }

    pub fn typed(event: impl Into<String>, data: impl Into<String>) -> Self {
        SseEvent { event: Some(event.into()), data: data.into(), ..SseEvent::default() }
    }

    pub fn with_id(mut self, id: impl Into<String>) -> Self {
        self.id = Some(id.into());
        self
    }

    pub fn with_retry(mut self, milliseconds: u64) -> Self {
        self.retry = Some(milliseconds);
        self
    }

    pub fn format(&self) -> String {
        let mut out = String::new();
        if let Some(retry) = self.retry {
            out.push_str(&format!("retry: {retry}\n"));
        }
        if let Some(event) = &self.event {
            out.push_str(&format!("event: {event}\n"));
        }
        if let Some(id) = &self.id {
            out.push_str(&format!("id: {id}\n"));
        }
        for line in self.data.split('\n') {
            out.push_str("data: ");
            out.push_str(line);
            out.push('\n');
        }
        out.push('\n');
        out
    }
}

/// A keep-alive comment line (ignored by EventSource clients).
pub fn keep_alive() -> String {
    ": keep-alive\n\n".to_string()
}

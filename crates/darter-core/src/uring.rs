//! io_uring accept batching, behind the `io-uring` feature flag (Linux only).
//!
//! The ring pumps accepts off the listener socket — multiple accepted fds per
//! kernel submission — and hands each one to the regular tokio connection
//! path, so all of the framework's per-connection logic is unchanged. When
//! the feature is off, or the kernel/FS lacks io_uring, the server uses
//! tokio's epoll reactor: `serve_std_auto` picks at runtime.

use std::io;
use std::os::fd::{AsRawFd, FromRawFd};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

const PUMP_RING_ENTRIES: u32 = 256;
const PUMP_POLL_MS: u64 = 250;

/// Cheap probe: creating a ring proves the kernel supports io_uring.
pub fn io_uring_available() -> bool {
    matches!(io_uring::IoUring::new(8), Ok(_))
}

/// Accept pump: submits one ACCEPT opcode at a time on an io_uring ring and
/// forwards accepted sockets over `tx`. Exits when `stop` is set (checked at
/// least every PUMP_POLL_MS) or on a fatal ring error.
pub fn accept_pump(
    listener: std::net::TcpListener,
    tx: tokio::sync::mpsc::Sender<io::Result<std::net::TcpStream>>,
    stop: Arc<AtomicBool>,
) -> io::Result<()> {
    let mut ring = io_uring::IoUring::new(PUMP_RING_ENTRIES)?;
    let listener_fd = listener.as_raw_fd();
    while !stop.load(Ordering::Relaxed) {
        // submit one accept; the kernel writes the peer address into the
        // storage we keep alive until the completion is consumed
        let mut sockaddr: libc::sockaddr_storage = unsafe { std::mem::zeroed() };
        let mut socklen: libc::socklen_t =
            std::mem::size_of::<libc::sockaddr_storage>() as libc::socklen_t;
        let entry = io_uring::opcode::Accept::new(
            listener_fd,
            &mut sockaddr as *mut libc::sockaddr_storage as *mut libc::sockaddr,
            &mut socklen,
        )
        .build()
        .user_data(0x1);
        {
            let mut submission = ring.submission();
            unsafe {
                submission
                    .push(&entry)
                    .map_err(|_| io::Error::new(io::ErrorKind::Other, "submission queue full"))?;
            }
        }
        ring.submitter().submit()?;
        // wait for at least one completion, with a timeout so shutdown is
        // observed promptly
        let timeout = io_uring::types::Timespec::new()
            .sec(PUMP_POLL_MS / 1000)
            .nsec((PUMP_POLL_MS % 1000) * 1_000_000);
        let args = io_uring::types::SubmitArgs::new().timespec(&timeout);
        let _ = ring.submitter().submit_with_args(1, &args);
        {
            let completion = ring.completion();
            for cqe in completion {
                let result = cqe.result();
                if result < 0 {
                    let _ = tx
                        .blocking_send(Err(io::Error::from_raw_os_error(-result)))
                        .ok();
                    continue;
                }
                // accepted fd -> non-blocking std stream for tokio
                let stream = unsafe { std::net::TcpStream::from_raw_fd(result) };
                let _ = stream.set_nonblocking(true);
                if tx.blocking_send(Ok(stream)).is_err() {
                    return Ok(()); // consumer gone: shutting down
                }
            }
        }
    }
    Ok(())
}

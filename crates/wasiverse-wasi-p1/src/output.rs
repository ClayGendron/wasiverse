#![forbid(unsafe_code)]
//! Bounded stdout/stderr capture with head or tail retention and streaming chunk emission.

use serde::{Deserialize, Serialize};
use std::collections::VecDeque;

/// Default per-stream output capture limit (16 MiB).
pub const DEFAULT_OUTPUT_BYTES: usize = 16 * 1024 * 1024;

/// Retention policy when a stream exceeds its byte limit.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub enum OutputKeep {
    #[default]
    Head,
    Tail,
}

/// Bounded buffer capturing one guest output stream (stdout or stderr).
#[derive(Debug, Clone)]
pub struct OutputBuffer {
    limit: Option<usize>,
    keep: OutputKeep,
    head: Vec<u8>,
    tail: VecDeque<u8>,
    dropped_bytes: u64,
    total_bytes: u64,
    stream_to_host: bool,
}

impl OutputBuffer {
    pub fn new(limit: Option<usize>, keep: OutputKeep, stream_to_host: bool) -> Self {
        Self {
            limit,
            keep,
            head: Vec::new(),
            tail: VecDeque::new(),
            dropped_bytes: 0,
            total_bytes: 0,
            stream_to_host,
        }
    }

    pub fn should_stream(&self) -> bool {
        self.stream_to_host
    }

    pub fn truncated(&self) -> bool {
        self.dropped_bytes > 0
    }

    pub fn dropped_bytes(&self) -> u64 {
        self.dropped_bytes
    }

    pub fn total_bytes(&self) -> u64 {
        self.total_bytes
    }

    /// Push guest-written bytes into the capture buffer.
    pub fn push(&mut self, data: &[u8]) {
        self.total_bytes = self.total_bytes.saturating_add(data.len() as u64);
        let Some(limit) = self.limit else {
            self.head.extend_from_slice(data);
            return;
        };
        if limit == 0 {
            self.dropped_bytes = self.dropped_bytes.saturating_add(data.len() as u64);
            return;
        }
        match self.keep {
            OutputKeep::Head => {
                let room = limit.saturating_sub(self.head.len());
                let take = room.min(data.len());
                self.head.extend_from_slice(&data[..take]);
                let cut = data.len() - take;
                self.dropped_bytes = self.dropped_bytes.saturating_add(cut as u64);
            }
            OutputKeep::Tail => {
                if data.len() >= limit {
                    let drop_existing = self.tail.len() as u64;
                    let skip = data.len() - limit;
                    self.tail.clear();
                    self.tail.extend(&data[skip..]);
                    self.dropped_bytes = self
                        .dropped_bytes
                        .saturating_add(drop_existing)
                        .saturating_add(skip as u64);
                } else {
                    let overflow = (self.tail.len() + data.len()).saturating_sub(limit);
                    if overflow > 0 {
                        self.tail.drain(..overflow);
                        self.dropped_bytes = self.dropped_bytes.saturating_add(overflow as u64);
                    }
                    self.tail.extend(data);
                }
            }
        }
    }

    /// Finalize captured bytes (without mutating internal state).
    pub fn captured(&self) -> Vec<u8> {
        match self.keep {
            OutputKeep::Head => self.head.clone(),
            OutputKeep::Tail => {
                if self.limit.is_none() {
                    self.head.clone()
                } else {
                    let mut out = Vec::with_capacity(self.tail.len());
                    let (a, b) = self.tail.as_slices();
                    out.extend_from_slice(a);
                    out.extend_from_slice(b);
                    if self.dropped_bytes > 0 {
                        let cut = self.total_bytes.saturating_sub(out.len() as u64);
                        let marker = format!("[{cut} bytes cut]\n");
                        if marker.len() <= out.len() {
                            out[..marker.len()].copy_from_slice(marker.as_bytes());
                        }
                    }
                    out
                }
            }
        }
    }

    /// Reset captured contents (for a new session turn).
    pub fn clear(&mut self) {
        self.head.clear();
        self.tail.clear();
        self.dropped_bytes = 0;
        self.total_bytes = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn head_and_tail_truncation_track_dropped_bytes() {
        let mut head = OutputBuffer::new(Some(5), OutputKeep::Head, false);
        head.push(b"abc");
        head.push(b"defgh");
        assert_eq!(head.captured(), b"abcde");
        assert!(head.truncated());
        assert_eq!(head.dropped_bytes(), 3);

        // Cap shorter than marker "[3 bytes cut]\n" retains the raw tail bytes intact.
        let mut tail_short = OutputBuffer::new(Some(5), OutputKeep::Tail, false);
        tail_short.push(b"abc");
        tail_short.push(b"defgh");
        assert_eq!(tail_short.captured(), b"defgh");
        assert!(tail_short.truncated());
        assert_eq!(tail_short.dropped_bytes(), 3);

        // Cap large enough for the marker replaces the leading bytes in place within the cap.
        let mut tail = OutputBuffer::new(Some(32), OutputKeep::Tail, false);
        let payload: Vec<u8> = (0u8..100).map(|i| b'a' + (i % 26)).collect();
        tail.push(&payload);
        let snap = tail.captured();
        assert_eq!(snap.len(), 32);
        let expected_marker = b"[68 bytes cut]\n";
        assert_eq!(&snap[..expected_marker.len()], expected_marker);
        assert_eq!(
            &snap[expected_marker.len()..],
            &payload[68 + expected_marker.len()..]
        );
        assert!(tail.truncated());
        assert_eq!(tail.dropped_bytes(), 68);
        assert_eq!(tail.total_bytes(), 100);
    }
}

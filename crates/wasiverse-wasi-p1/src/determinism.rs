#![forbid(unsafe_code)]
//! WASI-boundary determinism controls for randomness, clocks, directory ordering, and metadata.

use chacha20::ChaCha20;
use chacha20::cipher::{KeyIvInit, StreamCipher};
use serde::{Deserialize, Serialize};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

/// Randomness source exposed through `random_get`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum RandomMode {
    /// Draw OS entropy via host randomness.
    #[default]
    Host,
    /// Deterministic ChaCha20 keystream seeded from a 32-byte key.
    Seeded([u8; 32]),
    /// Yield `WasiHostRequest::RandomGet` to the step-machine driver.
    YieldToHost,
}

/// Clock source exposed through `clock_time_get` and `poll_oneoff`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum ClockMode {
    /// Use the host OS realtime and monotonic clocks.
    #[default]
    Host,
    /// Deterministic virtual clocks advancing by fixed ticks and sleeps.
    Virtual {
        realtime_start_ns: u64,
        monotonic_start_ns: u64,
        tick_per_call_ns: u64,
        advance_on_poll_sleep: bool,
    },
    /// Yield `WasiHostRequest::ClockTimeGet` to the step-machine driver.
    YieldToHost,
}

/// Complete WASI-boundary determinism configuration.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Determinism {
    pub random: RandomMode,
    pub clocks: ClockMode,
    pub sort_readdir: bool,
    pub normalize_filestat: bool,
}

/// Where the fixed preset starts its realtime clock: 2026-01-01 00:00:00 UTC.
pub const FIXED_REALTIME_START_NS: u64 = 1_767_225_600_000_000_000;

impl Determinism {
    /// Preset for fully deterministic replay runs with a 32-byte seed and fixed virtual clock.
    pub fn deterministic(seed: [u8; 32]) -> Self {
        Self {
            random: RandomMode::Seeded(seed),
            clocks: ClockMode::Virtual {
                realtime_start_ns: FIXED_REALTIME_START_NS,
                monotonic_start_ns: 0,
                tick_per_call_ns: 1_000,
                advance_on_poll_sleep: true,
            },
            sort_readdir: true,
            normalize_filestat: true,
        }
    }
}

/// Bytes emitted from one ChaCha20 key/nonce pair before deriving a fresh key.
/// Kept well below ChaCha20's 256 GiB (`u32::MAX * 64`) block-counter ceiling.
const CHACHA_REKEY_INTERVAL_BYTES: u64 = 1u64 << 30;

/// ChaCha20 stream generator that transparently rekeys before the 32-bit block counter wraps.
struct RekeyingChaCha20 {
    cipher: ChaCha20,
    bytes_in_epoch: u64,
    rekey_interval: u64,
    epoch: u64,
}

impl RekeyingChaCha20 {
    fn new(seed: [u8; 32]) -> Self {
        Self::with_rekey_interval(seed, CHACHA_REKEY_INTERVAL_BYTES)
    }

    fn with_rekey_interval(seed: [u8; 32], rekey_interval: u64) -> Self {
        Self {
            cipher: ChaCha20::new(&seed.into(), &[0u8; 12].into()),
            bytes_in_epoch: 0,
            rekey_interval: rekey_interval.max(64),
            epoch: 0,
        }
    }

    fn rekey(&mut self) {
        let mut next_key = [0u8; 32];
        self.cipher.apply_keystream(&mut next_key);
        self.epoch = self.epoch.wrapping_add(1);
        let mut nonce = [0u8; 12];
        nonce[..8].copy_from_slice(&self.epoch.to_le_bytes());
        self.cipher = ChaCha20::new(&next_key.into(), &nonce.into());
        self.bytes_in_epoch = 0;
    }

    fn fill(&mut self, mut buf: &mut [u8]) {
        while !buf.is_empty() {
            if self.bytes_in_epoch >= self.rekey_interval {
                self.rekey();
            }
            let remaining = (self.rekey_interval - self.bytes_in_epoch) as usize;
            let take = buf.len().min(remaining);
            let (head, tail) = buf.split_at_mut(take);
            head.fill(0);
            self.cipher.apply_keystream(head);
            self.bytes_in_epoch += take as u64;
            buf = tail;
        }
    }
}

/// Runtime state implementing `Determinism` for a single guest store.
pub struct DeterminismState {
    config: Determinism,
    rng: Option<RekeyingChaCha20>,
    monotonic_origin: Instant,
    virtual_realtime_ns: u64,
    virtual_monotonic_ns: u64,
    tick_per_call_ns: u64,
    advance_on_poll_sleep: bool,
}

impl DeterminismState {
    pub fn new(config: Determinism) -> Self {
        let rng = match config.random {
            RandomMode::Seeded(seed) => Some(RekeyingChaCha20::new(seed)),
            _ => None,
        };
        let (virtual_realtime_ns, virtual_monotonic_ns, tick_per_call_ns, advance_on_poll_sleep) =
            match config.clocks {
                ClockMode::Virtual {
                    realtime_start_ns,
                    monotonic_start_ns,
                    tick_per_call_ns,
                    advance_on_poll_sleep,
                } => (
                    realtime_start_ns,
                    monotonic_start_ns,
                    tick_per_call_ns,
                    advance_on_poll_sleep,
                ),
                _ => (0, 0, 0, false),
            };
        Self {
            config,
            rng,
            monotonic_origin: Instant::now(),
            virtual_realtime_ns,
            virtual_monotonic_ns,
            tick_per_call_ns,
            advance_on_poll_sleep,
        }
    }

    pub fn config(&self) -> &Determinism {
        &self.config
    }

    pub fn sort_readdir(&self) -> bool {
        self.config.sort_readdir
    }

    pub fn normalize_filestat(&self) -> bool {
        self.config.normalize_filestat
    }

    /// The one time every file reports when file details are normalized: where a virtual clock
    /// starts, or where the fixed preset starts its clock when the clock is not virtual. A
    /// program then reads a file's time as no earlier than its clock, and never as 1970, a date
    /// an archive format that starts at 1980 cannot hold.
    pub fn normalized_file_time_ns(&self) -> u64 {
        match self.config.clocks {
            ClockMode::Virtual {
                realtime_start_ns, ..
            } => realtime_start_ns,
            _ => FIXED_REALTIME_START_NS,
        }
    }

    /// Fill `buf` synchronously if `RandomMode` is `Host` or `Seeded`; return `false` if
    /// `YieldToHost` or OS entropy is unavailable.
    pub fn try_fill_random(&mut self, buf: &mut [u8]) -> bool {
        match self.config.random {
            RandomMode::YieldToHost => false,
            RandomMode::Seeded(_) => {
                if let Some(ref mut rng) = self.rng {
                    rng.fill(buf);
                }
                true
            }
            RandomMode::Host => getrandom::fill(buf).is_ok(),
        }
    }

    /// Read realtime clock in nanoseconds if not `YieldToHost`.
    pub fn try_realtime_ns(&mut self) -> Option<u64> {
        match self.config.clocks {
            ClockMode::YieldToHost => None,
            ClockMode::Virtual { .. } => {
                let now = self.virtual_realtime_ns;
                self.virtual_realtime_ns = self
                    .virtual_realtime_ns
                    .saturating_add(self.tick_per_call_ns);
                Some(now)
            }
            ClockMode::Host => {
                let dur = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap_or_default();
                Some(dur.as_nanos().min(u128::from(u64::MAX)) as u64)
            }
        }
    }

    /// Read monotonic clock in nanoseconds if not `YieldToHost`.
    pub fn try_monotonic_ns(&mut self) -> Option<u64> {
        match self.config.clocks {
            ClockMode::YieldToHost => None,
            ClockMode::Virtual { .. } => {
                let now = self.virtual_monotonic_ns;
                self.virtual_monotonic_ns = self
                    .virtual_monotonic_ns
                    .saturating_add(self.tick_per_call_ns);
                Some(now)
            }
            ClockMode::Host => {
                let elapsed = self.monotonic_origin.elapsed();
                Some(elapsed.as_nanos().min(u128::from(u64::MAX)) as u64)
            }
        }
    }

    /// Peek virtual monotonic clock without ticking.
    pub fn peek_monotonic_ns(&self) -> Option<u64> {
        match self.config.clocks {
            ClockMode::YieldToHost => None,
            ClockMode::Virtual { .. } => Some(self.virtual_monotonic_ns),
            ClockMode::Host => {
                let elapsed = self.monotonic_origin.elapsed();
                Some(elapsed.as_nanos().min(u128::from(u64::MAX)) as u64)
            }
        }
    }

    /// Peek virtual realtime clock without ticking.
    pub fn peek_realtime_ns(&self) -> Option<u64> {
        match self.config.clocks {
            ClockMode::YieldToHost => None,
            ClockMode::Virtual { .. } => Some(self.virtual_realtime_ns),
            ClockMode::Host => {
                let dur = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap_or_default();
                Some(dur.as_nanos().min(u128::from(u64::MAX)) as u64)
            }
        }
    }

    /// Advance virtual clocks on a `poll_oneoff` sleep without yielding to the OS clock.
    /// Returns `true` if handled virtually (no host sleep needed).
    pub fn handle_virtual_sleep(&mut self, duration_ns: u64) -> bool {
        if matches!(self.config.clocks, ClockMode::Virtual { .. }) {
            if self.advance_on_poll_sleep {
                self.virtual_monotonic_ns = self.virtual_monotonic_ns.saturating_add(duration_ns);
                self.virtual_realtime_ns = self.virtual_realtime_ns.saturating_add(duration_ns);
            }
            true
        } else {
            false
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rekeying_chacha20_is_deterministic_across_epoch_boundaries() {
        let seed = [0x5Au8; 32];
        let mut a = RekeyingChaCha20::with_rekey_interval(seed, 128);
        let mut b = RekeyingChaCha20::with_rekey_interval(seed, 128);
        let mut buf_a = vec![0u8; 640];
        a.fill(&mut buf_a);

        // Fill in irregular chunk sizes crossing multiple rekey boundaries.
        let mut buf_b = Vec::new();
        for chunk_len in [17, 111, 1, 200, 311] {
            let mut part = vec![0u8; chunk_len];
            b.fill(&mut part);
            buf_b.extend_from_slice(&part);
        }
        assert_eq!(buf_a, buf_b);
        assert!(a.epoch >= 4);
    }

    #[test]
    fn host_random_uses_os_entropy() {
        let mut st = DeterminismState::new(Determinism::default());
        let mut a = [0u8; 32];
        let mut b = [0u8; 32];
        assert!(st.try_fill_random(&mut a));
        assert!(st.try_fill_random(&mut b));
        assert_ne!(a, b);
    }
}

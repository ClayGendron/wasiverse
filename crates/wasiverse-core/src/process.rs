#![forbid(unsafe_code)]
//! Single owner of process-wide mutable state, atomic observability counters, lock ordering,
//! lock-free warning delivery, fork-after-engine detection, and the sessions' timer.
//!
//! Documented lock acquisition order (never acquire out of order):
//! 1. a lock the front door keeps for one session, its turn slot, before that session's own;
//!    it records what the session is doing and which thread does it
//! 2. a session's machine (`SharedMachine`)
//! 3. the session timer's queue (`expiry`), or `live_dirs` (active writable grant and snapshot
//!    folder identities); never one inside the other
//! 4. `cache` (in-memory compiled module and cache registries), after `live_dirs`
//! 5. `ticker` (epoch ticker weak engine list)
//!
//! A session's count of ends not yet freed is a lock of its own, taken last and held for the count
//! alone.
//!
//! The timer's thread holds the queue's lock alone or one session's lock alone, never both, and
//! only tries a session's lock. It frees a session it ended with neither held. No lock here, and
//! no turn slot, is held while the program's code or a caller's code runs: a turn's step, a
//! snapshot's `checkpoint`, and a shutdown each move the store out of the machine under its lock,
//! run with no lock in a phase of their own, and move it back under the lock. A warning that the
//! timer could not start is given once every lock is let go.
//!
//! Atomic counters (`Stats`) and the warning sink are read without holding any of the above locks.

use crate::error::CoreError;
use crate::expiry::Expiry;
use crate::platform::{FileIdentity, TrapHandler, current_pid, trap_signal_handlers};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, RwLock};

/// Structured warning emitted without holding internal locks so an embedder callback cannot deadlock.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Warning {
    pub category: &'static str,
    pub message: String,
}

/// Callback signature for non-blocking process warnings.
pub type WarningSink = Arc<dyn Fn(Warning) + Send + Sync>;

/// Snapshot of process-wide observability counters.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct StatsSnapshot {
    pub compiled: u64,
    pub loaded: u64,
    pub written: u64,
    pub snapshots_made: u64,
    pub snapshot_starts: u64,
    pub sessions_open: u64,
    pub tool_threads_running: u64,
    /// Tool calls answered without waiting for them that have not ended yet.
    pub tool_calls_left_running: u64,
}

/// Atomic process-wide counters.
#[derive(Default)]
pub struct AtomicStats {
    pub compiled: AtomicU64,
    pub loaded: AtomicU64,
    pub written: AtomicU64,
    pub snapshots_made: AtomicU64,
    pub snapshot_starts: AtomicU64,
    pub sessions_open: AtomicU64,
    pub tool_threads_running: AtomicU64,
    pub tool_calls_left_running: AtomicU64,
}

impl AtomicStats {
    pub fn snapshot(&self) -> StatsSnapshot {
        StatsSnapshot {
            compiled: self.compiled.load(Ordering::Relaxed),
            loaded: self.loaded.load(Ordering::Relaxed),
            written: self.written.load(Ordering::Relaxed),
            snapshots_made: self.snapshots_made.load(Ordering::Relaxed),
            snapshot_starts: self.snapshot_starts.load(Ordering::Relaxed),
            sessions_open: self.sessions_open.load(Ordering::Relaxed),
            tool_threads_running: self.tool_threads_running.load(Ordering::Relaxed),
            tool_calls_left_running: self.tool_calls_left_running.load(Ordering::Acquire),
        }
    }

    /// Count one tool call answered without waiting for it and left running.
    pub fn add_call_left_running(&self) {
        self.tool_calls_left_running.fetch_add(1, Ordering::AcqRel);
    }

    /// Take `n` ended calls off the count of calls left running, which stops at zero.
    pub fn take_calls_left_running(&self, n: u64) {
        // A loop of compare-and-swap holds on every toolchain the crates build with.
        let counter = &self.tool_calls_left_running;
        let mut now = counter.load(Ordering::Acquire);
        while now > 0 {
            let next = now.saturating_sub(n);
            match counter.compare_exchange_weak(now, next, Ordering::AcqRel, Ordering::Acquire) {
                Ok(_) => return,
                Err(seen) => now = seen,
            }
        }
    }

    /// Zero the counters that only observe. The open sessions, the tool threads running and the
    /// calls left running are live state: each is taken off as its session, thread or call ends,
    /// and the bound on calls left running reads its count. Zeroing one under a live session or
    /// call would let that count wrap below zero when it ends, so all three are left as they are.
    pub fn reset(&self) {
        self.compiled.store(0, Ordering::Relaxed);
        self.loaded.store(0, Ordering::Relaxed);
        self.written.store(0, Ordering::Relaxed);
        self.snapshots_made.store(0, Ordering::Relaxed);
        self.snapshot_starts.store(0, Ordering::Relaxed);
    }
}

/// Tracks active writable host directories and active snapshot directories (with full ancestor
/// identity chains) by OS file identity.
#[derive(Default)]
pub struct LiveDirRegistry {
    writable_grants: BTreeMap<FileIdentity, usize>,
    snapshot_dirs: BTreeMap<FileIdentity, (usize, Vec<FileIdentity>)>,
}

impl LiveDirRegistry {
    pub fn register_writable(&mut self, id: FileIdentity) {
        *self.writable_grants.entry(id).or_insert(0) += 1;
    }

    pub fn unregister_writable(&mut self, id: FileIdentity) {
        if let Some(count) = self.writable_grants.get_mut(&id) {
            if *count <= 1 {
                self.writable_grants.remove(&id);
            } else {
                *count -= 1;
            }
        }
    }

    pub fn register_snapshot_dir(&mut self, id: FileIdentity, chain: Vec<FileIdentity>) {
        self.snapshot_dirs
            .entry(id)
            .and_modify(|(count, _)| *count += 1)
            .or_insert((1, chain));
    }

    pub fn unregister_snapshot_dir(&mut self, id: FileIdentity) {
        if let Some((count, _)) = self.snapshot_dirs.get_mut(&id) {
            if *count <= 1 {
                self.snapshot_dirs.remove(&id);
            } else {
                *count -= 1;
            }
        }
    }

    pub fn is_writable_active(&self, id: &FileIdentity) -> bool {
        self.writable_grants.contains_key(id)
    }

    pub fn is_snapshot_active(&self, id: &FileIdentity) -> bool {
        self.snapshot_dirs.contains_key(id)
    }

    pub fn active_snapshot_ids(&self) -> Vec<FileIdentity> {
        self.snapshot_dirs.keys().copied().collect()
    }

    pub fn active_snapshot_chains(&self) -> Vec<(FileIdentity, Vec<FileIdentity>)> {
        self.snapshot_dirs
            .iter()
            .map(|(id, (_, chain))| (*id, chain.clone()))
            .collect()
    }

    pub fn active_writable_ids(&self) -> Vec<FileIdentity> {
        self.writable_grants.keys().copied().collect()
    }
}

/// Process-wide singleton state container.
pub struct ProcessState {
    engine_created: AtomicBool,
    engine_pid: AtomicU32,
    temp_counter: AtomicU64,
    pub stats: AtomicStats,
    pub live_dirs: Mutex<LiveDirRegistry>,
    warning_sink: RwLock<Option<WarningSink>>,
    /// The one queue of sessions the process's timer ends at their idle time or lifetime.
    pub(crate) expiry: Arc<Expiry>,
    /// Each signal Wasmtime catches a program's faults with, and the handler it had once the
    /// first engine started, which is Wasmtime's own.
    trap_handlers: OnceLock<Vec<(&'static str, TrapHandler)>>,
}

impl ProcessState {
    fn new() -> Self {
        Self {
            engine_created: AtomicBool::new(false),
            engine_pid: AtomicU32::new(0),
            temp_counter: AtomicU64::new(1),
            stats: AtomicStats::default(),
            live_dirs: Mutex::new(LiveDirRegistry::default()),
            warning_sink: RwLock::new(None),
            expiry: Expiry::for_process(),
            trap_handlers: OnceLock::new(),
        }
    }

    /// Allocate a process-unique monotonic identifier for atomic temporary filenames.
    pub fn next_temp_id(&self) -> u64 {
        self.temp_counter.fetch_add(1, Ordering::Relaxed)
    }

    /// Record engine creation and verify the current process has not forked since an earlier engine
    /// was initialized. Uses only lock-free atomics and `getpid`.
    pub fn mark_or_check_engine_pid(&self) -> Result<(), CoreError> {
        let pid = current_pid();
        if self.engine_created.load(Ordering::Acquire) {
            let original = self.engine_pid.load(Ordering::Acquire);
            if original != 0 && original != pid {
                return Err(CoreError::ForkAfterEngine);
            }
            return Ok(());
        }
        let _ = self
            .engine_pid
            .compare_exchange(0, pid, Ordering::AcqRel, Ordering::Acquire);
        self.engine_created.store(true, Ordering::Release);
        let original = self.engine_pid.load(Ordering::Acquire);
        if original != pid {
            return Err(CoreError::ForkAfterEngine);
        }
        Ok(())
    }

    /// Check whether this process is a forked child of a process that already created an engine.
    pub fn check_not_forked(&self) -> Result<(), CoreError> {
        if self.engine_created.load(Ordering::Acquire) {
            let original = self.engine_pid.load(Ordering::Acquire);
            if original != 0 && original != current_pid() {
                return Err(CoreError::ForkAfterEngine);
            }
        }
        Ok(())
    }

    /// Record the handler of each signal Wasmtime catches a program's faults with, once, when the
    /// first engine has started. Starting it installed Wasmtime's handlers, in front of any the
    /// process had, which Wasmtime passes a fault that is not a program's on to.
    pub fn record_trap_handlers(&self) {
        self.trap_handlers.get_or_init(trap_signal_handlers);
    }

    /// Refuse to run a program's code when a signal it faults with has a handler other than the
    /// one recorded. Any code may install a handler, as Python's faulthandler does, and it need
    /// not pass the signal on. A program's fault would reach it, not Wasmtime, and end or hang
    /// the process. Checked each time the program's code is about to run, since a tool the
    /// program calls may install one.
    pub fn check_trap_handlers(&self) -> Result<(), CoreError> {
        let Some(recorded) = self.trap_handlers.get() else {
            return Ok(());
        };
        let now = trap_signal_handlers();
        let replaced = recorded
            .iter()
            .zip(&now)
            .find(|((_, then), (_, current))| then != current);
        match replaced {
            None => Ok(()),
            Some(((signal, _), _)) => Err(CoreError::TrapHandlerReplaced {
                signal: (*signal).to_string(),
                signals: either_of(&recorded.iter().map(|(name, _)| *name).collect::<Vec<_>>()),
            }),
        }
    }

    /// Install or clear the process warning callback.
    pub fn set_warning_sink(&self, sink: Option<WarningSink>) {
        if let Ok(mut guard) = self.warning_sink.write() {
            *guard = sink;
        }
    }

    /// Emit a warning after cloning the callback handle so no internal lock is held while it runs.
    pub fn emit_warning(&self, category: &'static str, message: impl Into<String>) {
        let sink = self.warning_sink.read().ok().and_then(|g| g.clone());
        let warning = Warning {
            category,
            message: message.into(),
        };
        if let Some(cb) = sink {
            cb(warning);
        }
    }
}

static PROCESS: OnceLock<ProcessState> = OnceLock::new();

/// Access the single process-wide state owner.
pub fn process() -> &'static ProcessState {
    PROCESS.get_or_init(ProcessState::new)
}

/// The names as one choice: "A", "A or B", or "A, B, or C".
fn either_of(names: &[&str]) -> String {
    match names {
        [] => String::new(),
        [one] => (*one).to_string(),
        [first, second] => format!("{first} or {second}"),
        [rest @ .., last] => format!("{}, or {last}", rest.join(", ")),
    }
}

/// Snapshot current process counters.
pub fn stats() -> StatsSnapshot {
    process().stats.snapshot()
}

/// Register a custom warning sink (replaces any prior sink).
pub fn set_warning_sink(sink: Option<WarningSink>) {
    process().set_warning_sink(sink);
}

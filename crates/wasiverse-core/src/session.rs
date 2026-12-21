#![forbid(unsafe_code)]
//! Persistent reactor `SessionMachine` with an explicit lifecycle table, zero idle fiber stacks,
//! per-turn fuel/output/stdin isolation, `0..=511` `quit` exit decoding, and guarded `checkpoint()`.
//!
//! # The contract a program keeps to have sessions
//!
//! Nothing in a session's opening, turns or close names a language: any reactor module that keeps
//! this contract is driven the same way.
//!
//! - It exports `memory`, `host_alloc(len) -> ptr` and `turn(ptr, len) -> status`. A session
//!   refuses to open without `turn`; a turn fails without `host_alloc`.
//! - `_initialize`, if exported, runs once at the opening.
//! - Each turn's code is copied into a buffer from `host_alloc`, which `turn` owns and frees. A
//!   null pointer with a length above zero means the host had no memory for the bytes: the guest
//!   reports it as its own out-of-memory error.
//! - The turn's standard input is descriptor 0 for that turn alone, read from its start. A guest
//!   whose own reader buffers across turns may export `turn_input(ptr, len) -> i32`, which takes
//!   the same bytes the way `turn` takes its code, just before `turn`.
//! - `turn` returns the turn's exit status, `0..=255`, and the session stays open; or 256 plus
//!   the status (`QUIT_STATUSES`), and the session ends as `quit` and runs `shutdown`. Any other
//!   value is read by its low byte, so a guest's refusal, `-1`, reads as 255. A trap, a limit, or
//!   a `proc_exit` ends the session at once, without `shutdown`.
//! - The first turn enters the working directory the call names. A guest that cannot enter it
//!   quits with status 125 and one line on standard error, and the session ends with that line.
//! - `shutdown() -> i32` (or `shutdown()`), if exported, runs once at a clean close or a quit,
//!   bounded by the session's shutdown timeout.
//! - `checkpoint(i32) -> i32`, and `prepare(ptr, len) -> i32` in [`prepare_snapshot`], make
//!   starting images. The `SnapshotOrigin` they record names the program, its module, and its
//!   library, and a start from the image is refused for any other. Only a program whose catalog
//!   entry says it has snapshots calls them.

use crate::config::{OutputConfig, SessionConfig};
use crate::door::DoorState;
pub use crate::ending::SessionEnd;
use crate::ending::{AfterClose, Ending};
use crate::epoch::{EpochTicker, TickerRegistration};
use crate::error::{CoreError, Termination};
use crate::expiry::Expiry;
use crate::grants::ActiveGrantGuard;
use crate::limiter::WasiverseLimiter;
use crate::process::process;
use crate::snapshot::{Snapshot, SnapshotProvenance};
use crate::step::{
    AwaitStepReply, CancelHandle, HostReply, HostRequest, RunOutput, SETUP_FUEL_BUDGET,
    SharedStepSlot, StepPhase, StoreState, arm_guest_fuel, arm_store_epoch, classify_error,
    end_open_files, is_pool_exhausted_error, leave_open_files, restore_memory_image,
};
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::task::{Context, Poll, Waker};
use std::time::{Duration, Instant};
use wasiverse_wasi_p1::{FileRecord, WasiConfig, WasiState};
use wasmtime::{Engine, Instance, InstancePre, Store};

/// The statuses of a turn that ends its session as `quit`: 256 plus the exit status, `0..=255`.
pub const QUIT_STATUSES: std::ops::RangeInclusive<i32> = 256..=511;

/// Explicit session lifecycle phases.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SessionPhase {
    Open,
    InTurn,
    /// A snapshot is being made: the program's `checkpoint` runs with the store out of the
    /// machine and no lock held.
    Snapshotting,
    /// The program's `shutdown` runs with the store out of the machine and no lock held; the
    /// reason the session will end with is known.
    Stopping,
    Ended,
}

/// Configuration for a single session turn.
#[derive(Debug, Clone)]
pub struct TurnConfig {
    pub code: Vec<u8>,
    pub stdin: Vec<u8>,
    pub max_fuel: Option<u64>,
    pub fuel_slice: u64,
    pub deadline: Option<Duration>,
    pub output: OutputConfig,
    /// When true, `max_fuel == None` explicitly disables the fuel limit for this turn instead of
    /// inheriting the session's `default_fuel_limit`.
    pub override_fuel: bool,
    /// When true, `deadline == None` explicitly disables the per-turn deadline (still bounded by
    /// session `lifetime`) instead of inheriting `default_deadline`.
    pub override_deadline: bool,
    /// When true, `output.limit_bytes == None` explicitly disables output truncation for this turn
    /// instead of inheriting `default_output.limit_bytes`.
    pub override_output: bool,
}

impl Default for TurnConfig {
    fn default() -> Self {
        Self {
            code: Vec::new(),
            stdin: Vec::new(),
            max_fuel: None,
            fuel_slice: crate::config::DEFAULT_FUEL_SLICE,
            deadline: None,
            output: OutputConfig::default(),
            override_fuel: false,
            override_deadline: false,
            override_output: false,
        }
    }
}

/// Output of one completed session turn.
#[derive(Debug, Clone)]
pub struct TurnOutput {
    pub termination: Termination,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    pub stdout_truncated: bool,
    pub stderr_truncated: bool,
    pub stdout_dropped_bytes: u64,
    pub stderr_dropped_bytes: u64,
    pub fuel_used: Option<u64>,
    pub peak_memory_bytes: usize,
    pub file_record: FileRecord,
    /// True if the turn called `quit`/`exit` (`turn()` returned `256..=511`), ending the session.
    pub ended_session: bool,
    /// True if the program could not enter its working directory at its first turn: no code
    /// ran, and the session ended with the program's one line as its reason.
    pub cwd_not_entered: bool,
}

/// Outcome of running a session's guest `shutdown` export.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ShutdownOutcome {
    Clean,
    Trapped(String),
    Skipped,
}

struct LiveInstance {
    store: Store<StoreState>,
    instance: Instance,
}

/// Persistent reactor session keeping one interpreter alive across turns while returning
/// `(Store, Instance)` between turns so an idle session holds **zero** fiber stacks.
pub struct SessionMachine {
    phase: SessionPhase,
    ended_reason: Option<SessionEnd>,
    shutdown_outcome: Option<ShutdownOutcome>,
    engine: Arc<Engine>,
    ticker_reg: Arc<TickerRegistration>,
    slot: SharedStepSlot,
    cancel: CancelHandle,
    door_max_request_bytes: Arc<AtomicUsize>,
    live: Option<LiveInstance>,
    memory_limit: Option<usize>,
    default_fuel_limit: Option<u64>,
    fuel_slice: u64,
    default_deadline: Option<Duration>,
    default_output: OutputConfig,
    idle_timeout: Option<Duration>,
    lifetime: Option<Duration>,
    shutdown_timeout: Duration,
    opened_at: Instant,
    last_activity: Instant,
    counted_open: bool,
    /// A close asked for during a turn or a snapshot, done when it returns.
    close_requested: bool,
    /// The caller gave up the event it held for the turn under way, shared with the store, whose
    /// open files go by [`Ending::Stopped`] from then on.
    abandoned: Arc<AtomicBool>,
    /// The reason the session ends with once the shutdown under way returns.
    stopping_reason: Option<SessionEnd>,
    /// The session has an entry in its timer's queue, or the timer holds it to look at.
    queued: bool,
    grant_guard: Option<ActiveGrantGuard>,
    /// The directory the session names, until its first turn finishes: that turn's setup enters
    /// it, and a failure there ends the session with the guest's line.
    entering_cwd: Option<String>,
    /// The turn under way has the session's lifetime as its deadline, not a time of its own.
    turn_ends_at_lifetime: bool,
}

impl SessionMachine {
    /// Instantiate a reactor module and open a persistent session.
    #[allow(clippy::too_many_arguments)]
    pub fn open<F>(
        engine: Arc<Engine>,
        pre: InstancePre<StoreState>,
        ticker: EpochTicker,
        ticker_reg: Arc<TickerRegistration>,
        max_table_elements: usize,
        is_start_free: bool,
        mut config: SessionConfig,
        mut host_handler: F,
    ) -> Result<Self, CoreError>
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        crate::cwd::apply_cwd(config.cwd.as_deref(), &mut config.env, &config.mounts)?;
        let entering_cwd = config.cwd.clone();
        let cancel = CancelHandle::new(Arc::clone(&engine));
        let slot: SharedStepSlot = Arc::default();
        let max_staged = config.max_memory_bytes.unwrap_or(4 * 1024 * 1024 * 1024);

        let wasi_cfg = WasiConfig {
            args: config.args,
            env: config.env,
            stdin: Vec::new(),
            stdout_limit: config.default_output.limit_bytes,
            stderr_limit: config.default_output.limit_bytes,
            output_keep: config.default_output.keep,
            stream_output: config.default_output.stream_to_host,
            max_open_files: config.max_open_files,
            max_file_calls: config.max_file_calls,
            max_staged_bytes: max_staged,
            determinism: config.determinism,
            mounts: config.mounts,
        };
        let wasi = WasiState::new(wasi_cfg).map_err(CoreError::WasiSetup)?;
        let door = DoorState::with_oversize(
            config.host_door_enabled,
            config.max_host_call_bytes,
            config.yield_oversize_door,
        );
        let door_max_request_bytes = door.cap_handle();
        let limiter = WasiverseLimiter::new(config.max_memory_bytes, max_table_elements);
        let state = StoreState::new(
            wasi,
            door,
            limiter,
            Arc::clone(&slot),
            &cancel,
            ticker.clone(),
        );
        let abandoned = Arc::clone(&state.abandoned);
        let mut store = Store::new(&engine, state);
        store.limiter(|s| &mut s.limiter);
        arm_store_epoch(&mut store, config.default_deadline);

        let memory_limit = config.max_memory_bytes;
        let snapshot_image = config.snapshot_image;
        let init_fuel_limit = config.default_fuel_limit;
        let init_fuel_slice = config.fuel_slice;
        let slot_for_poll = Arc::clone(&slot);

        let live = poll_sync_future(
            &slot_for_poll,
            Box::pin(async move {
                if is_start_free {
                    store.set_fuel(SETUP_FUEL_BUDGET).map_err(|e| {
                        CoreError::Wasmtime(format!("set_fuel(setup) failed: {e:#}"))
                    })?;
                } else {
                    let _ = arm_guest_fuel(&mut store, init_fuel_limit, init_fuel_slice)?;
                }
                let instance = pre.instantiate_async(&mut store).await.map_err(|e| {
                    if is_pool_exhausted_error(&e) {
                        CoreError::PoolExhausted
                    } else {
                        CoreError::Wasmtime(format!("session instantiate failed: {e:#}"))
                    }
                })?;
                if let Some(mem) = instance.get_memory(&mut store, "memory") {
                    let sz = mem.data_size(&store);
                    store.data_mut().limiter.record_initial_memory(sz);
                }
                if let Some(ref img) = snapshot_image {
                    restore_memory_image(&mut store, &instance, img, memory_limit)?;
                    process()
                        .stats
                        .snapshot_starts
                        .fetch_add(1, Ordering::Relaxed);
                }
                if is_start_free {
                    let _ = arm_guest_fuel(&mut store, init_fuel_limit, init_fuel_slice)?;
                }
                if let Ok(init) = instance.get_typed_func::<(), ()>(&mut store, "_initialize") {
                    init.call_async(&mut store, ()).await.map_err(|e| {
                        CoreError::Wasmtime(format!("session _initialize failed: {e:#}"))
                    })?;
                }
                // Verify required `turn` export exists before opening.
                let _ = instance
                    .get_typed_func::<(i32, i32), i32>(&mut store, "turn")
                    .map_err(|_| CoreError::MissingExport("turn".to_string()))?;
                Ok(LiveInstance { store, instance })
            }),
            &mut host_handler,
        )?;

        process()
            .stats
            .sessions_open
            .fetch_add(1, Ordering::Relaxed);
        let now = Instant::now();
        Ok(Self {
            phase: SessionPhase::Open,
            ended_reason: None,
            shutdown_outcome: None,
            engine,
            ticker_reg,
            slot,
            cancel,
            door_max_request_bytes,
            live: Some(live),
            memory_limit,
            default_fuel_limit: config.default_fuel_limit,
            fuel_slice: config.fuel_slice,
            default_deadline: config.default_deadline,
            default_output: config.default_output,
            idle_timeout: config.idle_timeout,
            lifetime: config.lifetime,
            shutdown_timeout: config.shutdown_timeout,
            opened_at: now,
            last_activity: now,
            counted_open: true,
            entering_cwd,
            turn_ends_at_lifetime: false,
            close_requested: false,
            abandoned,
            stopping_reason: None,
            queued: false,
            grant_guard: None,
        })
    }

    pub fn phase(&self) -> SessionPhase {
        self.phase
    }

    pub fn is_open(&self) -> bool {
        self.phase == SessionPhase::Open
    }

    pub fn ended(&self) -> Option<&SessionEnd> {
        self.ended_reason.as_ref()
    }

    pub fn shutdown_outcome(&self) -> Option<&ShutdownOutcome> {
        self.shutdown_outcome.as_ref()
    }

    /// The reason the session ends with once the shutdown under way returns; `None` unless the
    /// session is stopping.
    pub fn stopping_reason(&self) -> Option<&SessionEnd> {
        match self.phase {
            SessionPhase::Stopping => self.stopping_reason.as_ref(),
            _ => None,
        }
    }

    /// Whether a close was asked for during the turn or the snapshot under way.
    pub fn close_requested(&self) -> bool {
        self.close_requested
    }

    pub fn cancel_handle(&self) -> CancelHandle {
        self.cancel.clone()
    }

    /// When the session's lifetime runs out, or `None` with no lifetime. A turn's deadline is cut
    /// to this, so whoever waits on the host's side for a turn can stop at the same moment.
    pub fn lifetime_ends_at(&self) -> Option<Instant> {
        self.lifetime
            .and_then(|life| self.opened_at.checked_add(life))
    }

    /// When the session is due to end by its lifetime or its idle time, whichever is first, or
    /// `None` once it has ended or when it has neither. A turn's end and a snapshot move the
    /// idle time later.
    pub fn due_at(&self) -> Option<Instant> {
        if self.phase == SessionPhase::Ended {
            return None;
        }
        let idle_ends = self
            .idle_timeout
            .and_then(|idle| self.last_activity.checked_add(idle));
        match (self.lifetime_ends_at(), idle_ends) {
            (Some(life), Some(idle)) => Some(life.min(idle)),
            (life, idle) => life.or(idle),
        }
    }

    /// End the session at `now` if its lifetime or its idle time has run out by then, the
    /// lifetime first, with its program's shutdown skipped, and hand back what it held so the
    /// caller frees it once it has let the session's lock go. A session in a turn is never
    /// ended here, a turn waiting on the host included: its lifetime ends the turn instead.
    pub fn expire_if_due(&mut self, now: Instant) -> Expired {
        self.queued = false;
        if self.phase != SessionPhase::Open {
            return Expired::Off;
        }
        let Some(due) = self.due_at() else {
            return Expired::Off;
        };
        if now < due {
            self.queued = true;
            return Expired::NotYet(due);
        }
        let lifetime_over = self.lifetime_ends_at().is_some_and(|end| now >= end);
        let reason = if lifetime_over {
            SessionEnd::Lifetime
        } else {
            SessionEnd::Idle
        };
        Expired::Ended(self.mark_ended(reason, ShutdownOutcome::Skipped))
    }

    /// Check idle and lifetime bounds before starting a turn or checkpoint. Only an open session
    /// is ended here: a turn, a snapshot, or a shutdown under way keeps the store out of the
    /// machine, and its own end decides.
    pub fn check_bounds(&mut self) -> Result<(), CoreError> {
        if let Some(ref reason) = self.ended_reason {
            return Err(CoreError::SessionEnded {
                reason: reason.to_string(),
            });
        }
        if self.phase != SessionPhase::Open {
            return Ok(());
        }
        let now = Instant::now();
        if let Some(life) = self.lifetime
            && now.duration_since(self.opened_at) >= life
        {
            self.mark_ended_and_drop(SessionEnd::Lifetime, ShutdownOutcome::Skipped);
            return Err(CoreError::SessionEnded {
                reason: SessionEnd::Lifetime.to_string(),
            });
        }
        if let Some(idle) = self.idle_timeout
            && now.duration_since(self.last_activity) >= idle
        {
            self.mark_ended_and_drop(SessionEnd::Idle, ShutdownOutcome::Skipped);
            return Err(CoreError::SessionEnded {
                reason: SessionEnd::Idle.to_string(),
            });
        }
        Ok(())
    }

    /// Execute one turn synchronously by driving `TurnStepMachine` and re-attaching
    /// `(Store, Instance)` before returning so the idle session holds zero fiber stacks.
    pub fn run_turn<F>(
        &mut self,
        turn: TurnConfig,
        mut host_handler: F,
    ) -> Result<TurnOutput, CoreError>
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        let mut step_machine = self.start_turn_step(turn)?;
        let mut reply: Option<HostReply> = None;
        let finished = loop {
            match step_machine.step(reply.take()) {
                Ok(TurnStep::NeedsHost { seq, request, .. }) => {
                    reply = Some(host_handler(seq, request));
                }
                Ok(TurnStep::Yielded) => {}
                Ok(TurnStep::Done(fin)) => break fin,
                Err(e) => {
                    drop(step_machine);
                    self.abort_in_flight_turn(SessionEnd::Error);
                    return Err(e);
                }
            }
        };
        Ok(self.finish_turn_step_with_handler(finished, &mut host_handler))
    }

    /// Capture a checkpoint `Snapshot` of this live session's memory: [`Self::begin_checkpoint`],
    /// the program's work, and [`Self::end_checkpoint`] in one call, for an owner that holds the
    /// session alone. A close asked for meanwhile runs its shutdown with no host.
    pub fn checkpoint(&mut self, provenance: SnapshotProvenance) -> Result<Snapshot, CoreError> {
        process().check_not_forked()?;
        self.check_bounds()?;
        let work = self.begin_checkpoint()?;
        let (made, shutdown) = self.end_checkpoint(work.run(), provenance);
        if let Some(shutdown) = shutdown {
            let mut noop = |seq: u64, req: HostRequest| default_noop_reply(seq, req);
            let done = shutdown.run(&mut noop);
            self.end_shutdown(done);
        }
        made
    }

    /// Begin a snapshot: refuse one with a guest file or directory left open
    /// (`SnapshotFailed { reason: "open file" }`), keep the session open when the module lacks a
    /// `checkpoint` export, and otherwise move the store out into [`CheckpointWork`] and the
    /// session into [`SessionPhase::Snapshotting`]. The work runs with no lock held, and
    /// [`Self::end_checkpoint`] takes what it hands back.
    pub fn begin_checkpoint(&mut self) -> Result<CheckpointWork, CoreError> {
        process().check_not_forked()?;
        if self.phase != SessionPhase::Open {
            return Err(CoreError::SessionEnded {
                reason: self
                    .ended_reason
                    .as_ref()
                    .map_or_else(|| "session is not open".to_string(), ToString::to_string),
            });
        }
        let live = self.live.as_mut().ok_or_else(|| CoreError::SessionEnded {
            reason: SessionEnd::Closed.to_string(),
        })?;
        let open_fds = live.store.data().wasi.open_guest_fds();
        if open_fds > 0 {
            let noun = if open_fds == 1 { "file" } else { "files" };
            return Err(CoreError::SnapshotFailed {
                reason: "open file".to_string(),
                message: format!(
                    "cannot snapshot the session: left {open_fds} {noun} open; close them first"
                ),
                output: None,
            });
        }
        // A missing export leaves the session open and usable.
        let _ = live
            .instance
            .get_typed_func::<i32, i32>(&mut live.store, "checkpoint")
            .map_err(|_| CoreError::MissingExport("checkpoint".to_string()))?;
        // A fresh deadline, and no cancel left from between turns, so a snapshot works after
        // any idle gap.
        self.cancel.clear();
        let mut live = self.live.take().expect("the store was just read");
        arm_store_epoch(&mut live.store, self.default_deadline);
        self.phase = SessionPhase::Snapshotting;
        Ok(CheckpointWork {
            live,
            slot: Arc::clone(&self.slot),
            fuel: self.default_fuel_limit,
            slice: self.fuel_slice,
        })
    }

    /// End a snapshot with what its work handed back: the store returns and the session is open
    /// again, or it ends when the program was stopped while it got ready. A close asked for
    /// meanwhile is begun here, and its shutdown handed back to run with no lock held.
    pub fn end_checkpoint(
        &mut self,
        ran: CheckpointRan,
        provenance: SnapshotProvenance,
    ) -> (Result<Snapshot, CoreError>, Option<ShutdownWork>) {
        let (live, captured) = match ran.0 {
            Ok(pair) => pair,
            Err(e) => {
                self.mark_ended_and_drop(SessionEnd::SnapshotError, ShutdownOutcome::Skipped);
                return (Err(e), None);
            }
        };
        self.live = Some(live);
        self.phase = SessionPhase::Open;
        self.last_activity = Instant::now();
        let made = captured.and_then(|image| {
            let origin = provenance.checkpoint_origin(&image);
            Snapshot::made(image, origin)
        });
        let shutdown = self
            .close_requested
            .then(|| self.begin_shutdown(SessionEnd::Closed));
        (made, shutdown)
    }

    /// Dynamically update the host door's pre-copy request size ceiling without taking any lock.
    pub fn set_max_host_request_bytes(&self, cap: Option<usize>) {
        self.door_max_request_bytes
            .store(cap.unwrap_or(usize::MAX), Ordering::Release);
    }

    /// Close the session cleanly, invoking the guest `shutdown` export within `shutdown_timeout`.
    pub fn close(&mut self) {
        let mut noop = |seq: u64, req: HostRequest| default_noop_reply(seq, req);
        self.close_with_handler(&mut noop);
    }

    /// Close the session cleanly while forwarding any shutdown host requests to `host_handler`:
    /// [`Self::begin_close`], the shutdown, and [`Self::end_shutdown`] in one call, for an owner
    /// that holds the session alone.
    pub fn close_with_handler<F>(&mut self, host_handler: &mut F)
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        if let Closing::Shutdown(work) = self.begin_close() {
            let done = work.run(host_handler);
            self.end_shutdown(done);
        }
    }

    /// Begin a close. An open session moves to [`SessionPhase::Stopping`] and hands back its
    /// shutdown, to run with no lock held and give to [`Self::end_shutdown`]. During a turn the
    /// close is recorded and the turn cancelled; during a snapshot it is recorded alone; the
    /// turn's or the snapshot's end does it. A forked child's copy ends with nothing run.
    pub fn begin_close(&mut self) -> Closing {
        match self.phase {
            SessionPhase::Ended => Closing::Ended,
            _ if process().check_not_forked().is_err() => {
                self.mark_ended_and_drop(SessionEnd::Forked, ShutdownOutcome::Skipped);
                Closing::Ended
            }
            SessionPhase::InTurn => {
                self.close_requested = true;
                self.cancel.stop_for_close();
                Closing::Recorded
            }
            SessionPhase::Snapshotting => {
                self.close_requested = true;
                Closing::Recorded
            }
            SessionPhase::Stopping => Closing::Recorded,
            SessionPhase::Open => Closing::Shutdown(self.begin_shutdown(SessionEnd::Closed)),
        }
    }

    /// Begin a close for a caller that gives up the event it holds for the turn under way, and
    /// will answer no more. From here the turn's open files go by [`Ending::Stopped`]: what the
    /// caller answered before is kept, and every file still open is closed without its writes.
    /// The turn's end runs no shutdown. With no turn under way this is [`Self::begin_close`].
    pub fn begin_abandon(&mut self) -> Closing {
        if self.phase == SessionPhase::InTurn {
            self.abandoned.store(true, Ordering::Release);
        }
        self.begin_close()
    }

    /// Begin a close for a caller that leaves at a moment it did not choose, with the turn it
    /// was driving under way or just ended. During a turn this is [`Self::begin_abandon`]. An
    /// open session ends `closed` with its shutdown skipped: the turn that ended handed its
    /// files over before the caller left, and the shutdown would write after it. Each file the
    /// program holds open on a served mount is still closed, uncommitted.
    pub fn begin_leave(&mut self) -> Closing {
        if self.phase == SessionPhase::Open && process().check_not_forked().is_ok() {
            let mut work = self.begin_shutdown(SessionEnd::Closed);
            work.unrun = Some(Ending::Stopped);
            return Closing::Shutdown(work);
        }
        self.begin_abandon()
    }

    /// Move the session to [`SessionPhase::Stopping`], to end as `reason`, and hand back its
    /// shutdown with the store.
    fn begin_shutdown(&mut self, reason: SessionEnd) -> ShutdownWork {
        self.phase = SessionPhase::Stopping;
        self.stopping_reason = Some(reason.clone());
        self.cancel.clear();
        ShutdownWork {
            live: self.live.take(),
            reason,
            slot: Arc::clone(&self.slot),
            timeout: self.shutdown_timeout,
            fuel: self.default_fuel_limit,
            slice: self.fuel_slice,
            cancel: self.cancel.clone(),
            unrun: None,
        }
    }

    /// End the session once its shutdown has returned.
    pub fn end_shutdown(&mut self, done: ShutdownDone) {
        if self.phase == SessionPhase::Ended {
            return;
        }
        self.mark_ended_and_drop(done.reason, done.outcome);
    }

    fn mark_ended_and_drop(&mut self, reason: SessionEnd, outcome: ShutdownOutcome) {
        drop(self.mark_ended(reason, outcome));
    }

    /// End the session and hand back the memory and the grants it held, to drop.
    fn mark_ended(&mut self, reason: SessionEnd, outcome: ShutdownOutcome) -> Released {
        let mut live = self.live.take();
        if let Some(live) = live.as_mut() {
            // Whatever is still open here no other ending dealt with: the session ended with
            // none of its program running.
            leave_open_files(&mut live.store, Ending::Lapsed);
        }
        let grant_guard = self.grant_guard.take();
        self.ended_reason = Some(reason);
        self.shutdown_outcome = Some(outcome);
        self.phase = SessionPhase::Ended;
        if self.counted_open {
            self.counted_open = false;
            process()
                .stats
                .sessions_open
                .fetch_sub(1, Ordering::Relaxed);
        }
        let _ = &self.engine;
        let _ = self.memory_limit;
        Released {
            _live: live,
            _grant_guard: grant_guard,
        }
    }

    /// Attach a validated `ActiveGrantGuard` so writable host grants stay registered until this
    /// session ends or is dropped.
    pub fn with_grant_guard(mut self, guard: ActiveGrantGuard) -> Self {
        self.grant_guard = Some(guard);
        self
    }

    /// Start a suspendable, steppable session turn (`TurnStepMachine`) for async host drivers
    /// (Python `Session.run_async`, Node/Bun `Session.runAsync`). When the turn finishes, pass the
    /// returned `TurnStepFinished` back to [`SessionMachine::finish_turn_step`] so `(Store, Instance)`
    /// returns to the session and idle sessions hold zero fiber stacks.
    pub fn start_turn_step(&mut self, turn: TurnConfig) -> Result<TurnStepMachine, CoreError> {
        process().check_not_forked()?;
        self.check_bounds()?;
        if self.phase != SessionPhase::Open {
            return Err(CoreError::SessionEnded {
                reason: self
                    .ended_reason
                    .as_ref()
                    .map_or_else(|| "busy".to_string(), ToString::to_string),
            });
        }
        if turn.code.len() > i32::MAX as usize || turn.stdin.len() > i32::MAX as usize {
            return Err(CoreError::ProtocolViolation(
                "turn code or stdin exceeds i32::MAX bytes".to_string(),
            ));
        }
        // Clear any cancel signal that arrived while the session was idle between turns so
        // between-turn cancellation is never sticky.
        self.cancel.clear();
        self.phase = SessionPhase::InTurn;
        let mut live = self.live.take().ok_or_else(|| CoreError::SessionEnded {
            reason: SessionEnd::Closed.to_string(),
        })?;

        let max_fuel = if turn.override_fuel {
            turn.max_fuel
        } else {
            turn.max_fuel.or(self.default_fuel_limit)
        };
        let fuel_slice = if turn.fuel_slice > 0 {
            turn.fuel_slice
        } else {
            self.fuel_slice
        };
        let mut deadline = if turn.override_deadline {
            turn.deadline
        } else {
            turn.deadline.or(self.default_deadline)
        };
        self.turn_ends_at_lifetime = false;
        if let Some(life) = self.lifetime {
            let rem = life.saturating_sub(self.opened_at.elapsed());
            // Remembered for the turn's end: stopped for time, the session ended at its lifetime.
            self.turn_ends_at_lifetime = deadline.is_none_or(|d| rem <= d);
            deadline = Some(match deadline {
                Some(d) => d.min(rem),
                None => rem,
            });
        }
        let output_limit = if turn.override_output {
            turn.output.limit_bytes
        } else {
            turn.output.limit_bytes.or(self.default_output.limit_bytes)
        };

        live.store.data_mut().wasi.reset_turn_io(
            turn.stdin.clone(),
            output_limit,
            output_limit,
            turn.output.keep,
            turn.output.stream_to_host,
        );
        live.store.data_mut().limiter.reset_turn_hit();
        arm_store_epoch(&mut live.store, deadline);

        let slot = Arc::clone(&self.slot);
        let cancel = self.cancel.clone();
        let ticker_reg = Arc::clone(&self.ticker_reg);
        let code = turn.code;
        let stdin_bytes = turn.stdin;

        let fut = Box::pin(async move {
            if max_fuel == Some(0) {
                // A turn with no fuel is stopped at its limit before its code runs, and the
                // files an earlier turn left open go as at any stop.
                end_open_files(&mut live.store, Ending::Stopped).await;
                let out = TurnOutput {
                    termination: Termination::OutOfFuel,
                    stdout: Vec::new(),
                    stderr: Vec::new(),
                    stdout_truncated: false,
                    stderr_truncated: false,
                    stdout_dropped_bytes: 0,
                    stderr_dropped_bytes: 0,
                    fuel_used: Some(0),
                    peak_memory_bytes: live.store.data().limiter.peak_memory_bytes(),
                    file_record: live.store.data_mut().wasi.take_file_record(),
                    ended_session: true,
                    cwd_not_entered: false,
                };
                return Ok(TurnStepFinished {
                    live,
                    output: out,
                    fatal_reason: Some(SessionEnd::Stopped(Termination::OutOfFuel)),
                    ending: Ending::Stopped,
                });
            }

            // Arm the turn's real fuel limit and yield interval BEFORE calling ANY guest export
            // (`host_alloc`, `turn_input`, or `turn`) so guest helpers cannot bypass `max_fuel`.
            let budget = arm_guest_fuel(&mut live.store, max_fuel, fuel_slice)?;

            let host_alloc = live
                .instance
                .get_typed_func::<i32, i32>(&mut live.store, "host_alloc")
                .map_err(|_| CoreError::MissingExport("host_alloc".to_string()))?;
            let turn_fn = live
                .instance
                .get_typed_func::<(i32, i32), i32>(&mut live.store, "turn")
                .map_err(|_| CoreError::MissingExport("turn".to_string()))?;
            let turn_input_fn = live
                .instance
                .get_typed_func::<(i32, i32), i32>(&mut live.store, "turn_input")
                .ok();

            let raw_res: Result<i32, TurnGuestError> = async {
                if let Some(turn_input) = turn_input_fn {
                    let in_ptr = alloc_guest_input_raw(
                        &mut live.store,
                        &live.instance,
                        &host_alloc,
                        &stdin_bytes,
                    )
                    .await?;
                    turn_input
                        .call_async(&mut live.store, (in_ptr, stdin_bytes.len() as i32))
                        .await
                        .map_err(TurnGuestError::Wasm)?;
                }
                let code_ptr =
                    alloc_guest_input_raw(&mut live.store, &live.instance, &host_alloc, &code)
                        .await?;
                turn_fn
                    .call_async(&mut live.store, (code_ptr, code.len() as i32))
                    .await
                    .map_err(TurnGuestError::Wasm)
            }
            .await;

            let rem = live.store.get_fuel().unwrap_or(0);
            let used = budget.saturating_sub(rem);

            let (term, fuel_opt, ended_reason, ending) = match raw_res {
                Ok(status) => {
                    if QUIT_STATUSES.contains(&status) {
                        let code = (status - QUIT_STATUSES.start()) as u8;
                        (
                            Termination::Exited(code),
                            Some(used),
                            Some(SessionEnd::Quit),
                            Ending::Quit,
                        )
                    } else {
                        let code = (status & 0xff) as u8;
                        (
                            Termination::Exited(code),
                            Some(used),
                            None,
                            Ending::Returned,
                        )
                    }
                }
                Err(TurnGuestError::Core(err)) => return Err(err),
                Err(TurnGuestError::Wasm(e)) => {
                    let mem_hit = live.store.data().limiter.memory_limit_hit();
                    let (term, fuel_opt) = classify_error(&e, mem_hit, used);
                    let ending = match term {
                        Termination::Exited(_) => Ending::Exited,
                        _ => Ending::Stopped,
                    };
                    let reason = SessionEnd::of_turn(&term);
                    (term, fuel_opt, Some(reason), ending)
                }
            };

            // A turn that returns, or quits, hands its open files' writes over here and leaves
            // the files open, so the turn's own writes never wait on a shutdown that may not
            // reach the mount, and its record names any that fail.
            end_open_files(&mut live.store, ending).await;

            // A cancel of the caller's that came after the program ended itself, during the
            // hand-over or before the turn's result is made, cut the hand-over short. The turn
            // is stopped `cancelled`, as one cancelled while its program ran, and so is the
            // session: what the caller answered stays answered, and each file still open is
            // closed with no commit, so none is left open with writes it never handed over.
            let (term, fuel_opt, ended_reason, ending) =
                if ending != Ending::Stopped && live.store.data().cancel_ends_it() {
                    end_open_files(&mut live.store, Ending::Stopped).await;
                    (
                        Termination::Cancelled,
                        None,
                        Some(SessionEnd::Stopped(Termination::Cancelled)),
                        Ending::Stopped,
                    )
                } else {
                    (term, fuel_opt, ended_reason, ending)
                };

            let output = TurnOutput {
                termination: term,
                stdout: live.store.data().wasi.stdout_bytes(),
                stderr: live.store.data().wasi.stderr_bytes(),
                stdout_truncated: live.store.data().wasi.stdout_truncated(),
                stderr_truncated: live.store.data().wasi.stderr_truncated(),
                stdout_dropped_bytes: live.store.data().wasi.stdout_dropped_bytes(),
                stderr_dropped_bytes: live.store.data().wasi.stderr_dropped_bytes(),
                fuel_used: fuel_opt,
                peak_memory_bytes: live.store.data().limiter.peak_memory_bytes(),
                file_record: live.store.data_mut().wasi.take_file_record(),
                ended_session: ended_reason.is_some(),
                cwd_not_entered: false,
            };
            Ok(TurnStepFinished {
                live,
                output,
                fatal_reason: ended_reason,
                ending,
            })
        });

        Ok(TurnStepMachine {
            phase: StepPhase::Ready,
            slot,
            cancel,
            _ticker_reg: ticker_reg,
            door_max_request_bytes: Arc::clone(&self.door_max_request_bytes),
            fut: Some(fut),
        })
    }

    /// Re-attach the returned `(Store, Instance)` from a completed [`TurnStepMachine`], releasing
    /// the turn's fiber stack and transitioning the session back to `Open` (or `Ended` on quit/trap).
    pub fn finish_turn_step(&mut self, finished: TurnStepFinished) -> TurnOutput {
        let mut noop = |seq: u64, req: HostRequest| default_noop_reply(seq, req);
        self.finish_turn_step_with_handler(finished, &mut noop)
    }

    /// Re-attach the returned `(Store, Instance)` while forwarding any shutdown host calls.
    pub fn finish_turn_step_with_handler<F>(
        &mut self,
        finished: TurnStepFinished,
        host_handler: &mut F,
    ) -> TurnOutput
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        let (mut output, shutdown) = self.return_turn(finished);
        if let Some(work) = shutdown {
            let done = work.run(host_handler);
            self.end_shutdown(done);
            cancelled_in_shutdown(self.ended(), &mut output);
        }
        output
    }

    /// Take back the store a finished turn returns. The session is open again; or it ends at
    /// once, its shutdown skipped, after a trap or a close that stopped the turn; or, after a
    /// quit, it moves to [`SessionPhase::Stopping`] and hands back its shutdown, to run with no
    /// lock held and give to [`Self::end_shutdown`]. A close asked for once the program had
    /// already run its turn to its end is answered as a close of the open session that follows
    /// it: the program's shutdown is handed back to run. One asked for once the program had
    /// quit or exited leaves the session to end as that ending ends it. The turn's ending
    /// decides which, by the same rule that sent its open files.
    pub fn return_turn(
        &mut self,
        finished: TurnStepFinished,
    ) -> (TurnOutput, Option<ShutdownWork>) {
        let entering_cwd = std::mem::take(&mut self.entering_cwd);
        if self.phase == SessionPhase::Ended {
            drop(finished.live);
            return (finished.output, None);
        }
        self.last_activity = Instant::now();
        self.live = Some(finished.live);
        if self.abandoned.load(Ordering::Acquire) {
            // The caller gave the turn up. The session ends as a close would end it after this
            // turn, an exit or a quit as itself, but the shutdown never runs, and the files the
            // turn left open are closed by the abandon's own row.
            let reason = match finished.ending.after_close() {
                AfterClose::AsTheTurnEnded => finished.fatal_reason.unwrap_or(SessionEnd::Closed),
                AfterClose::Shutdown | AfterClose::EndNow => SessionEnd::Closed,
            };
            let mut work = self.begin_shutdown(reason);
            work.unrun = Some(Ending::Stopped);
            return (finished.output, Some(work));
        }
        if self.close_requested {
            match finished.ending.after_close() {
                AfterClose::Shutdown => {
                    return (
                        finished.output,
                        Some(self.begin_shutdown(SessionEnd::Closed)),
                    );
                }
                AfterClose::AsTheTurnEnded => {}
                AfterClose::EndNow => {
                    self.mark_ended_and_drop(SessionEnd::Closed, ShutdownOutcome::Skipped);
                    return (finished.output, None);
                }
            }
        }
        let mut output = finished.output;
        match finished.fatal_reason {
            Some(SessionEnd::Quit) => {
                output.cwd_not_entered = entering_cwd.as_deref().is_some_and(|dir| {
                    crate::cwd::is_cannot_enter(
                        dir,
                        output.termination.exit_code(),
                        &output.stdout,
                        &output.stderr,
                    )
                });
                let reason = if output.cwd_not_entered {
                    let line = String::from_utf8_lossy(&output.stderr);
                    SessionEnd::CwdNotEntered(line.trim_end().to_string())
                } else {
                    SessionEnd::Quit
                };
                let shutdown = self.begin_shutdown(reason);
                (output, Some(shutdown))
            }
            Some(reason) => {
                // A turn's time is cut to the session's lifetime. A turn stopped at that cut
                // ended the session at its lifetime, the bound its caller set, and the
                // session says so. The turn's own result still says `timeout`.
                let reason = match reason {
                    SessionEnd::Stopped(Termination::Deadline) if self.turn_ends_at_lifetime => {
                        SessionEnd::Lifetime
                    }
                    reason => reason,
                };
                self.mark_ended_and_drop(reason, ShutdownOutcome::Skipped);
                (output, None)
            }
            None => {
                self.phase = SessionPhase::Open;
                (output, None)
            }
        }
    }

    /// Mark the session ended after an aborted/dropped `TurnStepMachine` that did not return its store.
    pub fn abort_in_flight_turn(&mut self, reason: SessionEnd) {
        self.mark_ended_and_drop(reason, ShutdownOutcome::Skipped);
    }
}

/// What [`SessionMachine::expire_if_due`] found.
pub enum Expired {
    /// The session ended now; what it held is freed when this is dropped.
    Ended(Released),
    /// The session is due at this moment.
    NotYet(Instant),
    /// The session is not the timer's: it is in a turn, ending, ended, or has no bound.
    Off,
}

/// The memory and the grants of a session that ended, freed when this is dropped. The timer
/// drops it once it has let the session's lock go, so a read of the session's reason can see it
/// ended a moment before its memory is back; [`SharedMachine::wait_ended`] returns only after.
pub struct Released {
    _live: Option<LiveInstance>,
    _grant_guard: Option<ActiveGrantGuard>,
}

/// What [`SessionMachine::begin_close`] did.
pub enum Closing {
    /// The session had ended already, or a forked child's copy ended with nothing run.
    Ended,
    /// A turn, a snapshot, or a shutdown is under way; its end closes the session.
    Recorded,
    /// The session is stopping: run this shutdown with no lock held, then give its result to
    /// [`SessionMachine::end_shutdown`].
    Shutdown(ShutdownWork),
}

/// A session's shutdown, out of the machine: the program's `shutdown` export, run within the
/// session's shutdown timeout once no lock is held.
pub struct ShutdownWork {
    live: Option<LiveInstance>,
    reason: SessionEnd,
    slot: SharedStepSlot,
    timeout: Duration,
    fuel: Option<u64>,
    slice: u64,
    cancel: CancelHandle,
    /// The ending the open files go by when the program's shutdown is not to run at all.
    unrun: Option<Ending>,
}

/// How a shutdown went, for [`SessionMachine::end_shutdown`].
pub struct ShutdownDone {
    /// The reason the session ends with.
    pub reason: SessionEnd,
    pub outcome: ShutdownOutcome,
}

impl ShutdownWork {
    /// The reason the session ends with once this shutdown returns.
    pub fn reason(&self) -> &SessionEnd {
        &self.reason
    }

    /// Whether this shutdown runs any of the program, and not only closes its open files.
    pub fn runs_the_program(&self) -> bool {
        self.live.is_some() && self.unrun.is_none() && !self.timeout.is_zero()
    }

    /// Run the program's shutdown, forwarding its host requests to `host_handler`, and free the
    /// session's store after it.
    pub fn run<F>(self, host_handler: &mut F) -> ShutdownDone
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        let unrun = match self.unrun {
            Some(ending) => Some(ending),
            None => self.timeout.is_zero().then_some(Ending::ClosedUnrun),
        };
        // A quit's shutdown runs before its turn's result is made, so the caller's own cancel
        // there stops the turn as a cancel anywhere else in it does.
        let quit_cancel = (self.reason == SessionEnd::Quit).then(|| self.cancel.clone());
        let outcome = match (self.live, unrun) {
            (None, _) => ShutdownOutcome::Skipped,
            (Some(live), Some(ending)) => {
                // The program has no time to shut down, or its caller gave its turn up, but
                // each handle it holds on a served mount is still closed, uncommitted, as at
                // any other end.
                close_open_handles(live, &self.slot, host_handler, ending);
                ShutdownOutcome::Skipped
            }
            (Some(live), None) => {
                // A sleep in the shutdown is a real wait, cut at the shutdown's own bound or by
                // a cancel, whatever the handler does with the requests it is handed.
                let until = Instant::now().checked_add(self.timeout);
                let cancel = self.cancel;
                let mut waiting = |seq: u64, request: HostRequest| match request {
                    HostRequest::Sleep { duration_ns } => {
                        crate::step::sleep_bounded(duration_ns, until, &cancel);
                        HostReply::Slept { seq }
                    }
                    other => host_handler(seq, other),
                };
                let outcome = run_shutdown(
                    live,
                    &self.slot,
                    self.timeout,
                    (self.fuel, self.slice),
                    &mut waiting,
                );
                // The files not yet handed over when the cancel came were closed with no
                // commit, so the shutdown was cut short, and the session ends `cancelled`.
                if quit_cancel.is_some_and(|c| c.callers_cancel()) {
                    return ShutdownDone {
                        reason: SessionEnd::Stopped(Termination::Cancelled),
                        outcome: ShutdownOutcome::Trapped("cancelled".to_string()),
                    };
                }
                outcome
            }
        };
        ShutdownDone {
            reason: self.reason,
            outcome,
        }
    }
}

/// Close every handle `live` holds as `ending` says, uncommitted, without running any of the
/// program, and drop the store after.
fn close_open_handles<F>(
    mut live: LiveInstance,
    slot: &SharedStepSlot,
    host_handler: &mut F,
    ending: Ending,
) where
    F: FnMut(u64, HostRequest) -> HostReply,
{
    let _ = poll_sync_future(
        slot,
        Box::pin(async move {
            end_open_files(&mut live.store, ending).await;
            Ok(())
        }),
        host_handler,
    );
}

/// Stop `output`, a quit's turn, `cancelled` when the caller's cancel came in its shutdown and
/// the session `ended` so, since the turn's result is made only once the shutdown has run.
pub fn cancelled_in_shutdown(ended: Option<&SessionEnd>, output: &mut TurnOutput) {
    if ended == Some(&SessionEnd::Stopped(Termination::Cancelled))
        && output.termination != Termination::Cancelled
    {
        output.termination = Termination::Cancelled;
        output.fuel_used = None;
    }
}

/// Whether `err` is the program's own exit, by `proc_exit`, and not a stop.
fn is_program_exit(err: &wasmtime::Error) -> bool {
    matches!(
        err.downcast_ref::<wasiverse_wasi_p1::WasiExit>(),
        Some(wasiverse_wasi_p1::WasiExit::ProcExit(_))
    )
}

/// Run `shutdown` in `live` within `timeout` and its fuel, and drop the store after.
fn run_shutdown<F>(
    mut live: LiveInstance,
    slot: &SharedStepSlot,
    timeout: Duration,
    (fuel, slice): (Option<u64>, u64),
    host_handler: &mut F,
) -> ShutdownOutcome
where
    F: FnMut(u64, HostRequest) -> HostReply,
{
    arm_store_epoch(&mut live.store, Some(timeout));
    let res = poll_sync_future(
        slot,
        Box::pin(async move {
            if fuel == Some(0) {
                end_open_files(&mut live.store, Ending::Stopped).await;
                return Ok(ShutdownOutcome::Trapped("out of fuel".to_string()));
            }
            let _ = arm_guest_fuel(&mut live.store, fuel, slice)?;
            // A shutdown that ends with an exit of the program's own, as an exit handler may,
            // has finished, as one that returns has, and hands the open files' writes over. A
            // shutdown stopped at its limit or by a trap throws them away.
            let ended = |e: wasmtime::Error| {
                if is_program_exit(&e) {
                    ShutdownOutcome::Clean
                } else {
                    ShutdownOutcome::Trapped(format!("{e:#}"))
                }
            };
            let outcome = if let Ok(f) = live
                .instance
                .get_typed_func::<(), i32>(&mut live.store, "shutdown")
            {
                match f.call_async(&mut live.store, ()).await {
                    // -1 is the program's refusal: it ran none of its shutdown.
                    Ok(-1) => ShutdownOutcome::Skipped,
                    Ok(_) => ShutdownOutcome::Clean,
                    Err(e) => ended(e),
                }
            } else if let Ok(f) = live
                .instance
                .get_typed_func::<(), ()>(&mut live.store, "shutdown")
            {
                match f.call_async(&mut live.store, ()).await {
                    Ok(()) => ShutdownOutcome::Clean,
                    Err(e) => ended(e),
                }
            } else {
                ShutdownOutcome::Skipped
            };
            let ending = match outcome {
                ShutdownOutcome::Clean => Ending::Exited,
                ShutdownOutcome::Trapped(_) => Ending::Stopped,
                ShutdownOutcome::Skipped => Ending::ClosedUnrun,
            };
            end_open_files(&mut live.store, ending).await;
            Ok(outcome)
        }),
        host_handler,
    );
    res.unwrap_or_else(|e| ShutdownOutcome::Trapped(e.to_string()))
}

/// A snapshot's work, out of the machine: the program's `checkpoint(1)`, the copy of its
/// memory, and its `checkpoint(0)`, run once no lock is held.
pub struct CheckpointWork {
    live: LiveInstance,
    slot: SharedStepSlot,
    fuel: Option<u64>,
    slice: u64,
}

/// What a snapshot's work handed back, for [`SessionMachine::end_checkpoint`]: the store and
/// the memory, or the program's refusal with the store; or the failure that lost the store.
pub struct CheckpointRan(Result<(LiveInstance, Result<Vec<u8>, CoreError>), CoreError>);

impl CheckpointWork {
    /// Run the program's `checkpoint` with a host that answers nothing, and copy its memory.
    /// `checkpoint(0)` runs even when the copy fails.
    pub fn run(self) -> CheckpointRan {
        let CheckpointWork {
            mut live,
            slot,
            fuel,
            slice,
        } = self;
        let mut noop_host = |seq: u64, req: HostRequest| default_noop_reply(seq, req);
        CheckpointRan(poll_sync_future(
            &slot,
            Box::pin(async move {
                let _ = arm_guest_fuel(&mut live.store, fuel, slice)?;
                let checkpoint_fn = live
                    .instance
                    .get_typed_func::<i32, i32>(&mut live.store, "checkpoint")
                    .map_err(|_| CoreError::MissingExport("checkpoint".to_string()))?;
                let rc = checkpoint_fn
                    .call_async(&mut live.store, 1)
                    .await
                    .map_err(|e| {
                        stopped(format!("the program was stopped as it got ready: {e:#}"))
                    })?;
                if rc != 0 {
                    // Restore checkpoint mode before refusing, so the session stays usable.
                    let _ = checkpoint_fn.call_async(&mut live.store, 0).await;
                    let refused = CoreError::SnapshotFailed {
                        reason: "exit".to_string(),
                        message: format!(
                            "cannot snapshot the session: the program could not get ready (status {rc})"
                        ),
                        output: None,
                    };
                    return Ok((live, Err(refused)));
                }
                let captured = live
                    .instance
                    .get_memory(&mut live.store, "memory")
                    .ok_or_else(|| CoreError::MissingExport("memory".to_string()))
                    .map(|mem| mem.data(&live.store).to_vec());
                checkpoint_fn
                    .call_async(&mut live.store, 0)
                    .await
                    .map_err(|e| {
                        stopped(format!("the program was stopped as it resumed: {e:#}"))
                    })?;
                Ok((live, captured))
            }),
            &mut noop_host,
        ))
    }
}

/// A snapshot the program was stopped during, with `why`.
fn stopped(why: String) -> CoreError {
    CoreError::SnapshotFailed {
        reason: "stopped".to_string(),
        message: format!("cannot snapshot the session: {why}"),
        output: None,
    }
}

/// Give the warning that a session's timer could not start; call it with no lock held.
pub fn warn(warning: String) {
    process().emit_warning("session", warning);
}

/// A session shared between its owner and the process's timer, which ends it at its idle time
/// or its lifetime with no call. Each use takes the session's lock for the use alone.
#[derive(Clone)]
pub struct SharedMachine {
    inner: Arc<SharedSession>,
}

/// The lock a session's owner and its timer share, and the signal of each change.
pub(crate) struct SharedSession {
    pub(crate) machine: Mutex<SessionMachine>,
    pub(crate) changed: Condvar,
    /// How many ends by the timer have not yet freed what they held. A lock of its own, taken
    /// last and for the count alone.
    releasing: Mutex<usize>,
    freed: Condvar,
    number: u64,
    expiry: Arc<Expiry>,
}

impl SharedSession {
    /// The timer's look at the session, under its lock: an end is counted as not yet freed
    /// before the lock is let go, so a waiter that sees the end also waits for the freeing.
    pub(crate) fn expire(&self, machine: &mut SessionMachine, now: Instant) -> Expired {
        let expired = machine.expire_if_due(now);
        if matches!(expired, Expired::Ended(_)) {
            *self
                .releasing
                .lock()
                .unwrap_or_else(PoisonError::into_inner) += 1;
        }
        expired
    }

    /// Free what an end by the timer held, with no lock of the session's held, then wake every
    /// waiter.
    pub(crate) fn free(&self, released: Released) {
        drop(released);
        let mut releasing = self
            .releasing
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        *releasing = releasing.saturating_sub(1);
        drop(releasing);
        self.freed.notify_all();
        self.changed.notify_all();
    }
}

impl Drop for SharedSession {
    /// A session dropped by its last owner takes its entry off the timer's queue at once. No
    /// lock of the session's is held here, only the queue's.
    fn drop(&mut self) {
        self.expiry.dequeue(self.number);
    }
}

/// Wait on `signal` until `done` holds of what `lock` guards, or until `until` passes; `false`
/// when it passed first.
fn wait_for<T>(
    lock: &Mutex<T>,
    signal: &Condvar,
    until: Option<Instant>,
    mut done: impl FnMut(&T) -> bool,
) -> bool {
    let mut guard = lock.lock().unwrap_or_else(PoisonError::into_inner);
    loop {
        if done(&guard) {
            return true;
        }
        guard = match until {
            Some(until) => {
                let left = until.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    return false;
                }
                signal
                    .wait_timeout(guard, left)
                    .unwrap_or_else(PoisonError::into_inner)
                    .0
            }
            None => signal.wait(guard).unwrap_or_else(PoisonError::into_inner),
        };
    }
}

impl SharedMachine {
    /// Share `machine` with the process's timer.
    pub fn new(machine: SessionMachine) -> Self {
        Self::queued_on(machine, Arc::clone(&process().expiry))
    }

    /// Share `machine` with the timer of `expiry`.
    pub fn queued_on(machine: SessionMachine, expiry: Arc<Expiry>) -> Self {
        let shared = Self {
            inner: Arc::new(SharedSession {
                machine: Mutex::new(machine),
                changed: Condvar::new(),
                releasing: Mutex::new(0),
                freed: Condvar::new(),
                number: expiry.next_number(),
                expiry,
            }),
        };
        shared.with(|_| ());
        shared
    }

    /// The session's number in its timer's queue.
    pub fn number(&self) -> u64 {
        self.inner.number
    }

    fn lock(&self) -> MutexGuard<'_, SessionMachine> {
        self.inner
            .machine
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
    }

    /// Use the session under its lock. Its entry in the timer's queue then follows its phase,
    /// under the session's lock and then the queue's: an open session is queued at its due
    /// time, an ended one taken off. A warning that the timer could not start is given once
    /// the lock is let go.
    pub fn with<R>(&self, f: impl FnOnce(&mut SessionMachine) -> R) -> R {
        let (out, warning) = self.with_warning(f);
        if let Some(warning) = warning {
            warn(warning);
        }
        out
    }

    /// Use the session under its lock as [`SharedMachine::with`] does, and hand back the
    /// warning that the timer could not start, for a caller that still holds a lock of its own
    /// to give with [`warn`] once it has let that go.
    pub fn with_warning<R>(&self, f: impl FnOnce(&mut SessionMachine) -> R) -> (R, Option<String>) {
        let mut machine = self.lock();
        let out = f(&mut machine);
        let queued = self.follow(&mut machine);
        drop(machine);
        self.inner.changed.notify_all();
        (out, queued.err())
    }

    fn follow(&self, machine: &mut SessionMachine) -> Result<(), String> {
        let expiry = &self.inner.expiry;
        match machine.phase {
            SessionPhase::Ended if machine.queued => {
                machine.queued = false;
                expiry.dequeue(self.inner.number);
            }
            SessionPhase::Open if !machine.queued => {
                if let Some(due) = machine.due_at() {
                    machine.queued = true;
                    return expiry.queue(self.inner.number, due, Arc::downgrade(&self.inner));
                }
            }
            _ => {}
        }
        Ok(())
    }

    /// Wait until the session has ended, and what an end by the timer held is freed, and
    /// return why it ended, or `None` once `backstop` has passed. It applies no bound itself:
    /// the timer or a call ends the session.
    pub fn wait_ended(&self, backstop: Duration) -> Option<SessionEnd> {
        let until = Instant::now().checked_add(backstop);
        let inner = &self.inner;
        let mut reason = None;
        let ended = wait_for(&inner.machine, &inner.changed, until, |m| {
            reason = m.ended().cloned();
            reason.is_some()
        });
        let freed = ended && wait_for(&inner.releasing, &inner.freed, until, |n| *n == 0);
        reason.filter(|_| freed)
    }
}

enum TurnGuestError {
    Wasm(wasmtime::Error),
    Core(CoreError),
}

/// Completed payload returned by `TurnStep::Done` and handed back to `SessionMachine::finish_turn_step`.
pub struct TurnStepFinished {
    live: LiveInstance,
    pub output: TurnOutput,
    fatal_reason: Option<SessionEnd>,
    /// How the turn ended, as the rule for its open files saw it.
    ending: Ending,
}

/// One step outcome from a suspendable session turn.
pub enum TurnStep {
    NeedsHost {
        seq: u64,
        request: HostRequest,
        stdout_bytes_written: u64,
        stderr_bytes_written: u64,
    },
    Yielded,
    Done(TurnStepFinished),
}

type TurnStepFuture = Pin<Box<dyn Future<Output = Result<TurnStepFinished, CoreError>> + Send>>;

/// Suspendable, `Send` fiber step machine for a single `SessionMachine` turn.
pub struct TurnStepMachine {
    phase: StepPhase,
    slot: SharedStepSlot,
    cancel: CancelHandle,
    _ticker_reg: Arc<TickerRegistration>,
    door_max_request_bytes: Arc<AtomicUsize>,
    fut: Option<TurnStepFuture>,
}

impl TurnStepMachine {
    pub fn phase(&self) -> StepPhase {
        self.phase
    }

    pub fn cancel_handle(&self) -> CancelHandle {
        self.cancel.clone()
    }

    /// Dynamically update the host door's pre-copy request size ceiling without taking any lock.
    pub fn set_max_host_request_bytes(&self, cap: Option<usize>) {
        self.door_max_request_bytes
            .store(cap.unwrap_or(usize::MAX), Ordering::Release);
    }

    pub fn step(&mut self, reply: Option<HostReply>) -> Result<TurnStep, CoreError> {
        process().check_not_forked()?;
        process().check_trap_handlers()?;
        match (self.phase, reply) {
            (StepPhase::Done, _) => {
                return Err(CoreError::ProtocolViolation(
                    "cannot step TurnStepMachine after Done".to_string(),
                ));
            }
            (StepPhase::Ready, Some(_)) | (StepPhase::Running, Some(_)) => {
                return Err(CoreError::ProtocolViolation(
                    "unexpected HostReply when TurnStepMachine is not awaiting host".to_string(),
                ));
            }
            (StepPhase::AwaitingHost { .. }, None) => {
                return Err(CoreError::ProtocolViolation(
                    "TurnStepMachine is awaiting HostReply but step(None) was called".to_string(),
                ));
            }
            (StepPhase::AwaitingHost { seq, expected }, Some(rep)) => {
                if rep.seq() != seq {
                    return Err(CoreError::ProtocolViolation(format!(
                        "HostReply sequence mismatch: expected {seq}, got {}",
                        rep.seq()
                    )));
                }
                if rep.kind() != expected {
                    return Err(CoreError::ProtocolViolation(format!(
                        "HostReply variant mismatch: expected {expected:?}, got {:?}",
                        rep.kind()
                    )));
                }
                self.slot.lock().unwrap().reply = Some(rep);
                self.phase = StepPhase::Running;
            }
            (StepPhase::Ready, None) | (StepPhase::Running, None) => {
                self.phase = StepPhase::Running;
            }
        }

        let Some(ref mut fut) = self.fut else {
            self.phase = StepPhase::Done;
            return Err(CoreError::ProtocolViolation(
                "missing turn execution future".to_string(),
            ));
        };

        let mut cx = Context::from_waker(Waker::noop());
        match fut.as_mut().poll(&mut cx) {
            Poll::Ready(Ok(fin)) => {
                self.fut = None;
                self.phase = StepPhase::Done;
                Ok(TurnStep::Done(fin))
            }
            Poll::Ready(Err(e)) => {
                self.fut = None;
                self.phase = StepPhase::Done;
                Err(e)
            }
            Poll::Pending => {
                let pending = self.slot.lock().unwrap().pending_request.take();
                match pending {
                    Some((seq, request, stdout_bytes_written, stderr_bytes_written)) => {
                        self.phase = StepPhase::AwaitingHost {
                            seq,
                            expected: request.expected_reply_kind(),
                        };
                        Ok(TurnStep::NeedsHost {
                            seq,
                            request,
                            stdout_bytes_written,
                            stderr_bytes_written,
                        })
                    }
                    None => Ok(TurnStep::Yielded),
                }
            }
        }
    }
}

impl Drop for SessionMachine {
    fn drop(&mut self) {
        if self.phase != SessionPhase::Ended {
            self.mark_ended_and_drop(SessionEnd::Closed, ShutdownOutcome::Skipped);
        }
    }
}

/// Run a reactor module's `prepare(ptr, len) -> i32` export once and capture its linear memory as a
/// validated `Snapshot`.
#[allow(clippy::too_many_arguments)]
pub fn prepare_snapshot<F>(
    engine: Arc<Engine>,
    pre: InstancePre<StoreState>,
    ticker: EpochTicker,
    ticker_reg: Arc<TickerRegistration>,
    max_table_elements: usize,
    is_start_free: bool,
    config: SessionConfig,
    prelude_code: &str,
    provenance: SnapshotProvenance,
    host_handler: F,
) -> Result<Snapshot, CoreError>
where
    F: FnMut(u64, HostRequest) -> HostReply,
{
    let cancel = CancelHandle::new(Arc::clone(&engine));
    prepare_snapshot_with_cancel(
        engine,
        pre,
        ticker,
        ticker_reg,
        max_table_elements,
        is_start_free,
        config,
        prelude_code,
        provenance,
        cancel,
        host_handler,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn prepare_snapshot_with_cancel<F>(
    engine: Arc<Engine>,
    pre: InstancePre<StoreState>,
    ticker: EpochTicker,
    ticker_reg: Arc<TickerRegistration>,
    max_table_elements: usize,
    is_start_free: bool,
    config: SessionConfig,
    prelude_code: &str,
    provenance: SnapshotProvenance,
    cancel: CancelHandle,
    mut host_handler: F,
) -> Result<Snapshot, CoreError>
where
    F: FnMut(u64, HostRequest) -> HostReply,
{
    let _keep_ticker = ticker_reg;
    if config.cwd.is_some() {
        return Err(CoreError::InvalidCwd(
            "a snapshot is made with no cwd: it carries no working directory of a run".to_string(),
        ));
    }
    crate::cwd::check_env_without_pwd(&config.env)?;
    if cancel.is_cancelled() {
        return Err(CoreError::SnapshotFailed {
            reason: "stopped".to_string(),
            message: "the snapshot was cancelled".to_string(),
            output: None,
        });
    }
    let slot: SharedStepSlot = Arc::default();
    let max_staged = config.max_memory_bytes.unwrap_or(4 * 1024 * 1024 * 1024);

    let wasi_cfg = WasiConfig {
        args: config.args,
        env: config.env,
        stdin: Vec::new(),
        stdout_limit: config.default_output.limit_bytes,
        stderr_limit: config.default_output.limit_bytes,
        output_keep: config.default_output.keep,
        stream_output: false,
        max_open_files: config.max_open_files,
        max_file_calls: config.max_file_calls,
        max_staged_bytes: max_staged,
        determinism: config.determinism,
        mounts: config.mounts,
    };
    let wasi = WasiState::new(wasi_cfg).map_err(CoreError::WasiSetup)?;
    let door = DoorState::new(config.host_door_enabled, config.max_host_call_bytes);
    let limiter = WasiverseLimiter::new(config.max_memory_bytes, max_table_elements);
    let state = StoreState::new(wasi, door, limiter, Arc::clone(&slot), &cancel, ticker);
    let mut store = Store::new(&engine, state);
    store.limiter(|s| &mut s.limiter);
    arm_store_epoch(&mut store, config.default_deadline);
    if cancel.is_cancelled() {
        return Err(CoreError::SnapshotFailed {
            reason: "stopped".to_string(),
            message: "the snapshot was cancelled".to_string(),
            output: None,
        });
    }

    let prelude_bytes = prelude_code.as_bytes().to_vec();
    let max_fuel = config.default_fuel_limit;
    let fuel_slice = config.fuel_slice;

    let cancel_for_host = cancel.clone();
    let mut guarded_handler = |seq: u64, req: HostRequest| -> HostReply {
        if cancel_for_host.is_cancelled()
            && matches!(
                req,
                HostRequest::ToolCall { .. }
                    | HostRequest::ToolCallOversize { .. }
                    | HostRequest::Sleep { .. }
            )
        {
            return default_noop_reply(seq, req);
        }
        host_handler(seq, req)
    };

    let (image, used_fuel) = poll_sync_future(
        &slot,
        Box::pin(async move {
            let pre_budget = if is_start_free {
                store
                    .set_fuel(SETUP_FUEL_BUDGET)
                    .map_err(|e| CoreError::Wasmtime(format!("set_fuel(setup) failed: {e:#}")))?;
                None
            } else {
                Some(arm_guest_fuel(&mut store, max_fuel, fuel_slice)?)
            };
            let capture_out =
                |store: &mut Store<StoreState>, term: Termination, fuel_opt: Option<u64>| {
                    Box::new(RunOutput {
                        termination: term,
                        stdout: store.data().wasi.stdout_bytes(),
                        stderr: store.data().wasi.stderr_bytes(),
                        stdout_truncated: store.data().wasi.stdout_truncated(),
                        stderr_truncated: store.data().wasi.stderr_truncated(),
                        stdout_dropped_bytes: store.data().wasi.stdout_dropped_bytes(),
                        stderr_dropped_bytes: store.data().wasi.stderr_dropped_bytes(),
                        fuel_used: fuel_opt,
                        peak_memory_bytes: store.data().limiter.peak_memory_bytes(),
                        file_record: store.data_mut().wasi.take_file_record(),
                    })
                };
            let instance = pre.instantiate_async(&mut store).await.map_err(|e| {
                if is_pool_exhausted_error(&e) {
                    CoreError::PoolExhausted
                } else {
                    let mem_hit = store.data().limiter.memory_limit_hit();
                    let used = if let Some(b) = pre_budget {
                        let rem = store.get_fuel().unwrap_or(0);
                        b.saturating_sub(rem)
                    } else {
                        0
                    };
                    let (term, fuel_opt) = classify_error(&e, mem_hit, used);
                    let reason = term
                        .trapped_string()
                        .unwrap_or_else(|| "stopped".to_string());
                    let output = Some(capture_out(&mut store, term, fuel_opt));
                    CoreError::SnapshotFailed {
                        reason,
                        message: format!("the program could not start to run the code: {e:#}"),
                        output,
                    }
                }
            })?;
            let budget = match pre_budget {
                Some(b) => b,
                None => arm_guest_fuel(&mut store, max_fuel, fuel_slice)?,
            };
            let host_alloc = instance
                .get_typed_func::<i32, i32>(&mut store, "host_alloc")
                .map_err(|_| CoreError::MissingExport("host_alloc".to_string()))?;
            let prepare_fn = instance
                .get_typed_func::<(i32, i32), i32>(&mut store, "prepare")
                .map_err(|_| CoreError::MissingExport("prepare".to_string()))?;

            let ptr = if prelude_bytes.is_empty() {
                0i32
            } else {
                let p = host_alloc
                    .call_async(&mut store, prelude_bytes.len() as i32)
                    .await
                    .map_err(|e| {
                        let mem_hit = store.data().limiter.memory_limit_hit();
                        let rem = store.get_fuel().unwrap_or(0);
                        let used = budget.saturating_sub(rem);
                        let (term, fuel_opt) = classify_error(&e, mem_hit, used);
                        let reason = term
                            .trapped_string()
                            .unwrap_or_else(|| "stopped".to_string());
                        let output = Some(capture_out(&mut store, term, fuel_opt));
                        CoreError::SnapshotFailed {
                            reason,
                            message: format!("the program could not take the code: {e:#}"),
                            output,
                        }
                    })?;
                if p == 0 {
                    let output = Some(capture_out(
                        &mut store,
                        Termination::MemoryLimitExceeded,
                        None,
                    ));
                    return Err(CoreError::SnapshotFailed {
                        reason: "memory".to_string(),
                        message: "the program's host_alloc returned null for the snapshot's code"
                            .to_string(),
                        output,
                    });
                }
                write_guest_bytes(&mut store, &instance, p as u32, &prelude_bytes)?;
                p
            };

            let rc = prepare_fn
                .call_async(&mut store, (ptr, prelude_bytes.len() as i32))
                .await
                .map_err(|e| {
                    let mem_hit = store.data().limiter.memory_limit_hit();
                    let rem = store.get_fuel().unwrap_or(0);
                    let used = budget.saturating_sub(rem);
                    let (term, fuel_opt) = classify_error(&e, mem_hit, used);
                    let err_bytes = store.data().wasi.stderr_bytes();
                    let detail = String::from_utf8_lossy(&err_bytes);
                    let last_line = detail
                        .lines()
                        .rev()
                        .find(|l| !l.trim().is_empty())
                        .unwrap_or("")
                        .trim()
                        .to_string();
                    // Code that ends the program outright was not stopped at a limit: it exited,
                    // and the refusal says so in the words of code that returned a failure.
                    let (reason, msg) = match term.trapped_string() {
                        None => {
                            let code = term.exit_code().unwrap_or(1);
                            let msg = if last_line.is_empty() {
                                format!("the code exited with status {code}")
                            } else {
                                format!("the code exited with status {code}: {last_line}")
                            };
                            ("exit".to_string(), msg)
                        }
                        Some(reason) => {
                            let msg = if last_line.is_empty() {
                                format!("the code was stopped ({reason}): {e:#}")
                            } else {
                                format!("the code was stopped ({reason}): {last_line}")
                            };
                            (reason, msg)
                        }
                    };
                    let output = Some(capture_out(&mut store, term, fuel_opt));
                    CoreError::SnapshotFailed {
                        reason,
                        message: msg,
                        output,
                    }
                })?;
            let rem = store.get_fuel().unwrap_or(0);
            let used = budget.saturating_sub(rem);

            if rc != 0 {
                let err_bytes = store.data().wasi.stderr_bytes();
                let detail = String::from_utf8_lossy(&err_bytes);
                let last_line = detail
                    .lines()
                    .rev()
                    .find(|l| !l.trim().is_empty())
                    .unwrap_or("")
                    .trim()
                    .to_string();
                let msg = if last_line.is_empty() {
                    format!("the code exited with status {rc}")
                } else {
                    format!("the code exited with status {rc}: {last_line}")
                };
                let output = Some(capture_out(
                    &mut store,
                    Termination::Exited((rc & 0xff) as u8),
                    Some(used),
                ));
                return Err(CoreError::SnapshotFailed {
                    reason: "exit".to_string(),
                    message: msg,
                    output,
                });
            }
            let open_fds = store.data().wasi.open_guest_fds();
            if open_fds > 0 {
                let noun = if open_fds == 1 { "file" } else { "files" };
                let output = Some(capture_out(&mut store, Termination::Exited(0), Some(used)));
                return Err(CoreError::SnapshotFailed {
                    reason: "open file".to_string(),
                    message: format!("prepare left {open_fds} {noun} open"),
                    output,
                });
            }
            let mem = instance
                .get_memory(&mut store, "memory")
                .ok_or_else(|| CoreError::MissingExport("memory".to_string()))?;
            Ok((mem.data(&store).to_vec(), used))
        }),
        &mut guarded_handler,
    )?;

    let origin = provenance.prelude_origin(&image, prelude_code, Some(used_fuel));
    Snapshot::made(image, origin)
}

async fn alloc_guest_input_raw(
    store: &mut Store<StoreState>,
    instance: &Instance,
    host_alloc: &wasmtime::TypedFunc<i32, i32>,
    bytes: &[u8],
) -> Result<i32, TurnGuestError> {
    if bytes.is_empty() {
        return Ok(0);
    }
    let p = host_alloc
        .call_async(&mut *store, bytes.len() as i32)
        .await
        .map_err(TurnGuestError::Wasm)?;
    if p == 0 {
        // Return null pointer without overwriting guest address 0 so the guest raises MemoryError.
        return Ok(0);
    }
    write_guest_bytes(store, instance, p as u32, bytes).map_err(TurnGuestError::Core)?;
    Ok(p)
}

fn write_guest_bytes(
    store: &mut Store<StoreState>,
    instance: &Instance,
    ptr: u32,
    bytes: &[u8],
) -> Result<(), CoreError> {
    let mem = instance
        .get_memory(&mut *store, "memory")
        .ok_or_else(|| CoreError::MissingExport("memory".to_string()))?;
    let start = ptr as usize;
    let end = start
        .checked_add(bytes.len())
        .ok_or_else(|| CoreError::Wasmtime("program buffer pointer overflow".to_string()))?;
    let data = mem.data_mut(&mut *store);
    if end > data.len() {
        return Err(CoreError::Wasmtime(
            "the program's host_alloc pointer is outside its memory".to_string(),
        ));
    }
    data[start..end].copy_from_slice(bytes);
    Ok(())
}

fn poll_sync_future<T, F>(
    slot: &SharedStepSlot,
    mut fut: Pin<Box<dyn Future<Output = Result<T, CoreError>> + Send>>,
    host_handler: &mut F,
) -> Result<T, CoreError>
where
    F: FnMut(u64, HostRequest) -> HostReply,
{
    let mut cx = Context::from_waker(Waker::noop());
    loop {
        // Before the program's code runs, and again after each answer of the host's.
        process().check_trap_handlers()?;
        match fut.as_mut().poll(&mut cx) {
            Poll::Ready(res) => return res,
            Poll::Pending => {
                let pending = slot.lock().unwrap().pending_request.take();
                if let Some((seq, req, _, _)) = pending {
                    let reply = host_handler(seq, req);
                    slot.lock().unwrap().reply = Some(reply);
                }
            }
        }
    }
}

/// The reply of a host that answers nothing: no file, no tool, no clock, no randomness.
pub fn noop_reply(seq: u64, req: HostRequest) -> HostReply {
    default_noop_reply(seq, req)
}

pub(crate) fn default_noop_reply(seq: u64, req: HostRequest) -> HostReply {
    match req {
        HostRequest::Fs(_) => HostReply::Fs {
            seq,
            result: Err(wasiverse_wasi_p1::FsError::errno(
                wasiverse_wasi_p1::Errno::NoSys,
            )),
        },
        HostRequest::ToolCall { .. } | HostRequest::ToolCallOversize { .. } => {
            HostReply::ToolCall {
                seq,
                response: None,
            }
        }
        HostRequest::OutputFlush { .. } => HostReply::OutputFlushed {
            seq,
            broken_pipe: false,
        },
        HostRequest::Sleep { .. } => HostReply::Slept { seq },
        HostRequest::ClockTimeGet { .. } => HostReply::ClockTime {
            seq,
            result: Err(wasiverse_wasi_p1::Errno::NoSys),
        },
        HostRequest::RandomGet { .. } => HostReply::RandomBytes {
            seq,
            result: Err(wasiverse_wasi_p1::Errno::NoSys),
        },
    }
}

// Keep AwaitStepReply referenced for module cohesion.
#[allow(dead_code)]
fn _assert_await_send(_: &AwaitStepReply) {}

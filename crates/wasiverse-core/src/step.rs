#![forbid(unsafe_code)]
//! Zero-`unsafe` fiber-backed `StepMachine` unifying synchronous Rust/CLI drivers, async Python
//! and Node/Bun event loops, and custom host schedulers over a single Wasmtime core.

use crate::config::{Entrypoint, RunConfig};
use crate::door::{DoorHostAccess, DoorState};
use crate::ending::{Ending, FileAction};
use crate::epoch::{EpochTicker, TickerRegistration};
use crate::error::{CoreError, Termination};
use crate::first_writes::{KnownStart, Looks, StartOf};
use crate::grants::ActiveGrantGuard;
use crate::limiter::{Refused, WasiverseLimiter};
use crate::snapshot_memory::{SnapshotMemory, pools};
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll, Waker};
use std::time::{Duration, Instant};
use thiserror::Error;
use wasiverse_wasi_p1::{
    FileRecord, FsError, FsReply, FsRequest, OutputStream, WasiConfig, WasiExit, WasiHostAccess,
    WasiHostReply, WasiHostRequest, WasiState,
};
use wasmtime::{Engine, Instance, InstancePre, Store, Trap, UpdateDeadline};

/// Internal fuel budget used exclusively for non-turn host-managed shutdown/checkpoint hooks
/// when no explicit guest fuel limit is configured.
pub(crate) const SETUP_FUEL_BUDGET: u64 = u64::MAX / 4;

/// Default unthrottled guest fuel budget when `max_fuel` is `None`.
pub(crate) const UNLIMITED_FUEL_BUDGET: u64 = u64::MAX / 4;

/// Sentinel error returned by `epoch_deadline_callback` to distinguish deadline vs cancellation.
#[derive(Debug, Error)]
pub(crate) enum EpochStop {
    #[error("timeout")]
    Deadline,
    #[error("cancelled")]
    Cancelled,
}

/// Handle allowing another thread or async task to cancel a running `StepMachine` or turn.
#[derive(Clone)]
pub struct CancelHandle {
    cancelled: Arc<AtomicBool>,
    /// The stop is a session's close, which lets a turn that ran to its end hand its files over.
    closing: Arc<AtomicBool>,
    /// The stop is for a caller that leaves, whose session ends as a leave ends it.
    leaving: Arc<AtomicBool>,
    /// The caller gave up the event it held and will answer no more. It is never cleared: the
    /// run, or the session, ends with it.
    given_up: Arc<AtomicBool>,
    /// How many events the caller gave up with no answer.
    unanswered: Arc<AtomicU64>,
    /// The time ran out on the caller's own code, as it answered an event.
    timed_out: Arc<AtomicBool>,
    engine: Arc<Engine>,
}

impl CancelHandle {
    pub(crate) fn new(engine: Arc<Engine>) -> Self {
        Self {
            cancelled: Arc::new(AtomicBool::new(false)),
            closing: Arc::new(AtomicBool::new(false)),
            leaving: Arc::new(AtomicBool::new(false)),
            given_up: Arc::new(AtomicBool::new(false)),
            unanswered: Arc::new(AtomicU64::new(0)),
            timed_out: Arc::new(AtomicBool::new(false)),
            engine,
        }
    }

    /// The caller's cancel. It stops the program, and a turn's hand-over of its open files too:
    /// from here each file still open is closed with no commit, and the run or the turn ends
    /// `cancelled`, whatever ending the program had made.
    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::Release);
        self.engine.increment_epoch();
    }

    /// Stop the program for a caller that leaves, by an interrupt or a cancelled task, and
    /// that ends its session as a leave does once the step under way returns. It is
    /// [`Self::cancel`], except that a turn whose program had already ended keeps its own
    /// ending, for the leave to end the session with.
    pub fn leave(&self) {
        self.leaving.store(true, Ordering::Release);
        self.cancel();
    }

    /// Stop the program for a caller that gives up the event it holds and will answer no more.
    /// From here the open files go by [`Ending::Stopped`]: each still open is closed with no
    /// commit, and a close the caller was inside is sent again, to commit nothing. `unanswered`
    /// says that an event waited for the caller's answer.
    pub fn give_up(&self, unanswered: bool) {
        if unanswered {
            self.unanswered.fetch_add(1, Ordering::Release);
        }
        self.given_up.store(true, Ordering::Release);
        self.cancel();
    }

    /// Stop the program as its time limit does. A caller that waits for its own code stops the
    /// wait a little before the limit, so that its answer is in time, and the program must not
    /// go on for what is left.
    pub fn time_out(&self) {
        self.timed_out.store(true, Ordering::Release);
        self.engine.increment_epoch();
    }

    /// Stop the program for a close of its session.
    pub(crate) fn stop_for_close(&self) {
        self.closing.store(true, Ordering::Release);
        self.cancel();
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::Acquire)
    }

    /// Whether the caller's own cancel came: not a close's, not one for a caller that leaves,
    /// and not a give-up.
    pub(crate) fn callers_cancel(&self) -> bool {
        self.cancelled.load(Ordering::Acquire)
            && !self.closing.load(Ordering::Acquire)
            && !self.leaving.load(Ordering::Acquire)
            && !self.given_up.load(Ordering::Acquire)
    }

    pub(crate) fn clear(&self) {
        self.cancelled.store(false, Ordering::Release);
        self.closing.store(false, Ordering::Release);
        self.leaving.store(false, Ordering::Release);
        self.timed_out.store(false, Ordering::Release);
    }
}

/// Request yielded by a suspended guest waiting for a host action.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HostRequest {
    Fs(FsRequest),
    ToolCall {
        frame: Vec<u8>,
    },
    ToolCallOversize {
        len: usize,
    },
    OutputFlush {
        stream: OutputStream,
        bytes: Vec<u8>,
    },
    Sleep {
        duration_ns: u64,
    },
    ClockTimeGet {
        clock_id: u32,
        precision: u64,
    },
    RandomGet {
        len: usize,
    },
}

/// Expected reply kind tracked in `StepPhase::AwaitingHost` to catch protocol mismatches.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExpectedReplyKind {
    Fs,
    ToolCall,
    OutputFlush,
    Sleep,
    ClockTime,
    Random,
}

impl HostRequest {
    pub fn expected_reply_kind(&self) -> ExpectedReplyKind {
        match self {
            Self::Fs(_) => ExpectedReplyKind::Fs,
            Self::ToolCall { .. } | Self::ToolCallOversize { .. } => ExpectedReplyKind::ToolCall,
            Self::OutputFlush { .. } => ExpectedReplyKind::OutputFlush,
            Self::Sleep { .. } => ExpectedReplyKind::Sleep,
            Self::ClockTimeGet { .. } => ExpectedReplyKind::ClockTime,
            Self::RandomGet { .. } => ExpectedReplyKind::Random,
        }
    }
}

/// Reply passed back into `StepMachine::step` to resume a suspended host call.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HostReply {
    Fs {
        seq: u64,
        result: Result<FsReply, FsError>,
    },
    ToolCall {
        seq: u64,
        response: Option<Vec<u8>>,
    },
    OutputFlushed {
        seq: u64,
        broken_pipe: bool,
    },
    Slept {
        seq: u64,
    },
    ClockTime {
        seq: u64,
        result: Result<u64, wasiverse_wasi_p1::Errno>,
    },
    RandomBytes {
        seq: u64,
        result: Result<Vec<u8>, wasiverse_wasi_p1::Errno>,
    },
}

impl HostReply {
    pub fn seq(&self) -> u64 {
        match self {
            Self::Fs { seq, .. }
            | Self::ToolCall { seq, .. }
            | Self::OutputFlushed { seq, .. }
            | Self::Slept { seq }
            | Self::ClockTime { seq, .. }
            | Self::RandomBytes { seq, .. } => *seq,
        }
    }

    pub fn kind(&self) -> ExpectedReplyKind {
        match self {
            Self::Fs { .. } => ExpectedReplyKind::Fs,
            Self::ToolCall { .. } => ExpectedReplyKind::ToolCall,
            Self::OutputFlushed { .. } => ExpectedReplyKind::OutputFlush,
            Self::Slept { .. } => ExpectedReplyKind::Sleep,
            Self::ClockTime { .. } => ExpectedReplyKind::ClockTime,
            Self::RandomBytes { .. } => ExpectedReplyKind::Random,
        }
    }
}

/// Final result produced when a `StepMachine` reaches `Step::Done`.
#[derive(Debug, Clone)]
pub struct RunOutput {
    pub termination: Termination,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    pub stdout_truncated: bool,
    pub stderr_truncated: bool,
    pub stdout_dropped_bytes: u64,
    pub stderr_dropped_bytes: u64,
    /// Guest instructions consumed, or `None` when stopped mid-slice by an epoch interrupt.
    pub fuel_used: Option<u64>,
    pub peak_memory_bytes: usize,
    pub file_record: FileRecord,
}

impl RunOutput {
    /// The output of a run that was cancelled before it started.
    pub fn cancelled_before_it_started() -> Self {
        Self {
            termination: Termination::Cancelled,
            stdout: Vec::new(),
            stderr: Vec::new(),
            stdout_truncated: false,
            stderr_truncated: false,
            stdout_dropped_bytes: 0,
            stderr_dropped_bytes: 0,
            fuel_used: None,
            peak_memory_bytes: 0,
            file_record: FileRecord::default(),
        }
    }
}

/// Value returned by each `StepMachine::step` call.
#[derive(Debug)]
pub enum Step {
    NeedsHost {
        seq: u64,
        request: HostRequest,
        fuel_used: u64,
        stdout_bytes_written: u64,
        stderr_bytes_written: u64,
    },
    Yielded {
        fuel_used: u64,
    },
    Done(RunOutput),
}

/// Explicit lifecycle state machine for `StepMachine`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StepPhase {
    Ready,
    Running,
    AwaitingHost {
        seq: u64,
        expected: ExpectedReplyKind,
    },
    Done,
}

#[derive(Default)]
pub(crate) struct StepSlot {
    pub pending_request: Option<(u64, HostRequest, u64, u64)>,
    pub reply: Option<HostReply>,
}

pub(crate) type SharedStepSlot = Arc<Mutex<StepSlot>>;

pub(crate) struct AwaitStepReply {
    slot: SharedStepSlot,
}

impl Future for AwaitStepReply {
    type Output = HostReply;

    fn poll(self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<Self::Output> {
        let mut guard = self.slot.lock().unwrap();
        match guard.reply.take() {
            Some(r) => Poll::Ready(r),
            None => Poll::Pending,
        }
    }
}

/// Per-store runtime state embedded inside every Wasmtime `Store`.
pub struct StoreState {
    pub(crate) wasi: WasiState,
    pub(crate) door: DoorState,
    pub(crate) limiter: WasiverseLimiter,
    pub(crate) slot: SharedStepSlot,
    pub(crate) next_seq: Arc<AtomicU64>,
    pub(crate) cancelled: Arc<AtomicBool>,
    /// The cancel is a close's, as [`CancelHandle`] keeps it.
    closing: Arc<AtomicBool>,
    /// The cancel is for a caller that leaves, as [`CancelHandle`] keeps it.
    leaving: Arc<AtomicBool>,
    /// The time ran out on the caller's code, as [`CancelHandle`] keeps it.
    timed_out: Arc<AtomicBool>,
    pub(crate) ticker: EpochTicker,
    pub(crate) deadline_tick: Option<u64>,
    pub(crate) deadline_instant: Option<Instant>,
    pub(crate) fuel_budget: Arc<AtomicU64>,
    pub(crate) fuel_remaining: Arc<AtomicU64>,
    /// The looks at the pages this run, or this session's turns, write.
    looks: Looks,
    /// The caller gave up the event it held for the turn under way, shared with the session.
    pub(crate) abandoned: Arc<AtomicBool>,
    unanswered: Arc<AtomicU64>,
}

impl StoreState {
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn new(
        wasi: WasiState,
        door: DoorState,
        limiter: WasiverseLimiter,
        slot: SharedStepSlot,
        cancel: &CancelHandle,
        ticker: EpochTicker,
    ) -> Self {
        Self {
            wasi,
            door,
            limiter,
            slot,
            next_seq: Arc::new(AtomicU64::new(1)),
            cancelled: Arc::clone(&cancel.cancelled),
            closing: Arc::clone(&cancel.closing),
            leaving: Arc::clone(&cancel.leaving),
            timed_out: Arc::clone(&cancel.timed_out),
            ticker,
            deadline_tick: None,
            deadline_instant: None,
            fuel_budget: Arc::new(AtomicU64::new(0)),
            fuel_remaining: Arc::new(AtomicU64::new(0)),
            looks: Looks::default(),
            abandoned: Arc::clone(&cancel.given_up),
            unanswered: Arc::clone(&cancel.unanswered),
        }
    }

    /// Whether the caller gave up the event it held for the turn under way.
    pub(crate) fn event_given_up(&self) -> bool {
        self.abandoned.load(Ordering::Acquire)
    }

    /// How often the caller has given up what it was asked: by the give-up that ends the turn,
    /// and by each event it left with no answer.
    fn times_given_up(&self) -> u64 {
        u64::from(self.event_given_up()) + self.unanswered.load(Ordering::Acquire)
    }

    /// The ending the program's open files go by now: `ending`, until the caller gives up the
    /// turn's event or cancels, and [`Ending::Stopped`] from then on, since what the caller
    /// never answered was never handed over. A close's cancel changes nothing here: a program
    /// that ran to its end before the close still hands its files over.
    pub(crate) fn files_go_by(&self, ending: Ending) -> Ending {
        let cancelled =
            self.cancelled.load(Ordering::Acquire) && !self.closing.load(Ordering::Acquire);
        if self.event_given_up() || cancelled {
            Ending::Stopped
        } else {
            ending
        }
    }

    /// Whether a file on a mount the caller serves is still handed over by `ending`. It is not
    /// once [`Self::files_go_by`] says so, nor once the time is out: a mount that answers slowly
    /// holds the hand-over up, so the time limit bounds that as it bounds the program.
    fn hands_over(&self, ending: Ending) -> bool {
        self.files_go_by(ending) == ending && !self.out_of_time()
    }

    /// Whether the time the program was given, for its run, its turn, or its shutdown, is out.
    pub(crate) fn out_of_time(&self) -> bool {
        self.timed_out.load(Ordering::Acquire)
            || self
                .deadline_tick
                .is_some_and(|target| self.ticker.current_tick() >= target)
            || self.deadline_instant.is_some_and(|at| Instant::now() >= at)
    }

    /// The stop that a program which ended itself ends by all the same, because it came during
    /// the hand-over of its files: the caller's cancel, or the time limit when it cut the
    /// hand-over short, as `cut` says. A caller that left ends the turn in its own way.
    pub(crate) fn stop_in_hand_over(&self, ending: Ending, cut: bool) -> Option<Termination> {
        if ending == Ending::Stopped {
            None
        } else if self.cancel_ends_it() {
            Some(Termination::Cancelled)
        } else {
            (cut && self.files_go_by(ending) == ending && self.out_of_time())
                .then_some(Termination::Deadline)
        }
    }

    /// Whether the caller's own cancel came: not a close's, and not one for a caller that
    /// leaves. Such a cancel ends the run or the turn `cancelled` even after the program ended
    /// itself, since it may have cut the hand-over of its files short.
    pub(crate) fn cancel_ends_it(&self) -> bool {
        self.cancelled.load(Ordering::Acquire)
            && !self.closing.load(Ordering::Acquire)
            && !self.leaving.load(Ordering::Acquire)
            && !self.event_given_up()
    }

    pub(crate) fn yield_raw(
        &self,
        request: HostRequest,
    ) -> Pin<Box<dyn Future<Output = HostReply> + Send>> {
        let seq = self.next_seq.fetch_add(1, Ordering::Relaxed);
        let stdout_at = self.wasi.stdout_total_bytes();
        let stderr_at = self.wasi.stderr_total_bytes();
        {
            let mut guard = self.slot.lock().unwrap();
            guard.pending_request = Some((seq, request, stdout_at, stderr_at));
        }
        Box::pin(AwaitStepReply {
            slot: Arc::clone(&self.slot),
        })
    }
}

impl WasiHostAccess for StoreState {
    fn wasi(&self) -> &WasiState {
        &self.wasi
    }

    fn wasi_mut(&mut self) -> &mut WasiState {
        &mut self.wasi
    }

    fn record_fuel_remaining(&self, remaining: u64) {
        self.fuel_remaining.store(remaining, Ordering::Release);
    }

    fn yield_host(
        &self,
        req: WasiHostRequest,
    ) -> Pin<Box<dyn Future<Output = WasiHostReply> + Send>> {
        let wrapped = match req {
            WasiHostRequest::Fs(fs) => HostRequest::Fs(fs),
            WasiHostRequest::OutputFlush { stream, bytes } => {
                HostRequest::OutputFlush { stream, bytes }
            }
            WasiHostRequest::Sleep { duration_ns } => {
                let clamped_ns = if let Some(at) = self.deadline_instant {
                    let rem_ns = at
                        .saturating_duration_since(Instant::now())
                        .as_nanos()
                        .min(u64::MAX as u128) as u64;
                    // Add a 2 ms margin past `deadline_instant` so waking hits
                    // `check_interrupted()` deterministically across all host timer granularities.
                    duration_ns.min(rem_ns.saturating_add(2_000_000))
                } else {
                    duration_ns
                };
                HostRequest::Sleep {
                    duration_ns: clamped_ns,
                }
            }
            WasiHostRequest::ClockTimeGet {
                clock_id,
                precision,
            } => HostRequest::ClockTimeGet {
                clock_id,
                precision,
            },
            WasiHostRequest::RandomGet { len } => HostRequest::RandomGet { len },
        };
        let fut = self.yield_raw(wrapped);
        Box::pin(async move {
            match fut.await {
                HostReply::Fs { result, .. } => WasiHostReply::Fs(result),
                HostReply::OutputFlushed { broken_pipe, .. } => {
                    WasiHostReply::OutputFlushed { broken_pipe }
                }
                HostReply::Slept { .. } => WasiHostReply::Slept,
                HostReply::ClockTime { result, .. } => WasiHostReply::ClockTime(result),
                HostReply::RandomBytes { result, .. } => WasiHostReply::RandomBytes(result),
                HostReply::ToolCall { .. } => {
                    WasiHostReply::Fs(Err(FsError::errno(wasiverse_wasi_p1::Errno::Inval)))
                }
            }
        })
    }

    fn check_interrupted(&self) -> wasmtime::Result<()> {
        if self.cancelled.load(Ordering::Acquire) {
            return Err(wasmtime::Error::new(EpochStop::Cancelled));
        }
        if self.out_of_time() {
            return Err(wasmtime::Error::new(EpochStop::Deadline));
        }
        Ok(())
    }

    fn times_given_up(&self) -> u64 {
        StoreState::times_given_up(self)
    }
}

impl DoorHostAccess for StoreState {
    fn door(&self) -> &DoorState {
        &self.door
    }

    fn door_mut(&mut self) -> &mut DoorState {
        &mut self.door
    }

    fn record_fuel_remaining(&self, remaining: u64) {
        self.fuel_remaining.store(remaining, Ordering::Release);
    }

    fn yield_door(&self, frame: Vec<u8>) -> Pin<Box<dyn Future<Output = Option<Vec<u8>>> + Send>> {
        let fut = self.yield_raw(HostRequest::ToolCall { frame });
        Box::pin(async move {
            match fut.await {
                HostReply::ToolCall { response, .. } => response,
                _ => None,
            }
        })
    }

    fn yield_door_oversize(
        &self,
        len: usize,
    ) -> Pin<Box<dyn Future<Output = Option<Vec<u8>>> + Send>> {
        let fut = self.yield_raw(HostRequest::ToolCallOversize { len });
        Box::pin(async move {
            match fut.await {
                HostReply::ToolCall { response, .. } => response,
                _ => None,
            }
        })
    }

    fn check_interrupted(&self) -> wasmtime::Result<()> {
        WasiHostAccess::check_interrupted(self)
    }
}

/// Sleep for `duration_ns` on a synchronous host driver, stopping early when `cancel` is
/// triggered. The engine asks for no more than its own time limit leaves, and a little over, so
/// the driver sleeps all it is asked. Cut any sooner, the program would wake with time left and
/// run on as if it had slept in full.
pub fn sleep_bounded(duration_ns: u64, cancel: &CancelHandle) {
    if duration_ns == 0 || cancel.is_cancelled() {
        return;
    }
    let requested = Duration::from_nanos(duration_ns);
    let now = Instant::now();
    let target = now
        .checked_add(requested)
        .unwrap_or(now + Duration::from_secs(3600));
    const SLICE: Duration = Duration::from_millis(20);
    while !cancel.is_cancelled() {
        let cur = Instant::now();
        if cur >= target {
            break;
        }
        std::thread::sleep((target - cur).min(SLICE));
    }
}

/// Configure `store`'s epoch callback and initial deadline so cancellation and deadlines
/// interrupt only this store cleanly.
pub(crate) fn arm_store_epoch(store: &mut Store<StoreState>, deadline: Option<Duration>) {
    let ticker = store.data().ticker.clone();
    if !ticker.is_manual() {
        ticker.ensure_thread_running();
    }
    let deadline_tick = deadline.map(|d| {
        ticker
            .current_tick()
            .saturating_add(ticker.ticks_for_duration(d))
    });
    let deadline_instant = if ticker.is_manual() {
        None
    } else {
        deadline.and_then(|d| Instant::now().checked_add(d))
    };
    store.data_mut().deadline_tick = deadline_tick;
    store.data_mut().deadline_instant = deadline_instant;
    store.set_epoch_deadline(1);
    store.epoch_deadline_callback(|store| {
        WasiHostAccess::check_interrupted(store.data())?;
        Ok(UpdateDeadline::Continue(1))
    });
    // A cancel before now moved the clock before the deadline was set by it, so the first look at
    // the clock is made to call back. One from now on moves the clock past the deadline.
    if store.data().cancelled.load(Ordering::Acquire) {
        store.set_epoch_deadline(0);
    }
}

/// Configure store fuel and `fuel_async_yield_interval` cleanly for guest execution.
pub(crate) fn arm_guest_fuel(
    store: &mut Store<StoreState>,
    max_fuel: Option<u64>,
    fuel_slice: u64,
) -> Result<u64, CoreError> {
    let budget = max_fuel.unwrap_or(UNLIMITED_FUEL_BUDGET);
    store
        .set_fuel(budget)
        .map_err(|e| CoreError::Wasmtime(format!("set_fuel failed: {e:#}")))?;
    store.data().fuel_budget.store(budget, Ordering::Release);
    store.data().fuel_remaining.store(budget, Ordering::Release);
    let interval = if fuel_slice == 0 || budget <= fuel_slice {
        None
    } else {
        Some(fuel_slice)
    };
    store
        .fuel_async_yield_interval(interval)
        .map_err(|e| CoreError::Wasmtime(format!("fuel_async_yield_interval failed: {e:#}")))?;
    Ok(budget)
}

/// Count a new instance's memory, and restore the starting image over it when there is one. The
/// image is let go of here, so a program that runs on keeps no snapshot its caller dropped. Then
/// the pages such a start writes first are copied ahead: those of the image, or with none those
/// `known` says of the program's own memory.
pub(crate) fn start_memory(
    store: &mut Store<StoreState>,
    instance: &Instance,
    image: Option<Arc<SnapshotMemory>>,
    start_of: StartOf,
    memory_limit: Option<usize>,
    known: KnownStart,
) -> Result<(), CoreError> {
    let memory = instance.get_memory(&mut *store, "memory");
    if let Some(mem) = memory {
        let size = mem.data_size(&*store);
        store.data_mut().limiter.record_initial_memory(size);
    }
    let mut writes = known.writes;
    if let Some(image) = image {
        let shared = restore_memory_image(store, instance, &image, memory_limit, known.starts_as)?;
        writes = shared.then(|| image.writes());
        crate::process::process()
            .stats
            .snapshot_starts
            .fetch_add(1, Ordering::Relaxed);
    }
    if let (Some(memory), Some(writes)) = (memory, writes)
        && !pools(store.engine())
    {
        let looks = Looks::before_a_start(writes, start_of, memory.data_mut(&mut *store));
        store.data_mut().looks = looks;
    }
    Ok(())
}

/// Do `what` with the looks at the memory of `instance`, and with that memory.
fn with_looks(
    store: &mut Store<StoreState>,
    instance: &Instance,
    what: impl FnOnce(&mut Looks, &mut [u8]),
) {
    if let Some(memory) = instance.get_memory(&mut *store, "memory") {
        let (memory, state) = memory.data_and_store_mut(store);
        what(&mut state.looks, memory);
    }
}

/// A session's turn is about to begin.
pub(crate) fn before_a_turn(store: &mut Store<StoreState>, instance: &Instance) {
    if store.data_mut().looks.is_due_before_a_turn() {
        with_looks(store, instance, Looks::before_a_turn);
    }
}

/// Look at the memory a run, or a session's turn, leaves, if it is one to look at.
pub(crate) fn after_a_turn(store: &mut Store<StoreState>, instance: &Instance) {
    if store.data_mut().looks.is_due_after_a_turn() {
        with_looks(store, instance, |looks, memory| looks.after_a_turn(memory));
    }
}

/// Look at the memory a session's turns leave as it ends, if it is one to look at, and count
/// whether it had more than one.
pub(crate) fn after_the_last_turn(store: &mut Store<StoreState>, instance: &Instance) {
    if store.data().looks.is_due_at_the_end() {
        with_looks(store, instance, |looks, memory| looks.at_the_end(memory));
    }
}

/// Restore a validated page-aligned linear memory image into `instance` on the setup budget. The
/// answer is whether the instance shares the image's pages until it writes them.
fn restore_memory_image(
    store: &mut Store<StoreState>,
    instance: &Instance,
    image: &SnapshotMemory,
    memory_limit: Option<usize>,
    starts_as: Option<u64>,
) -> Result<bool, CoreError> {
    if !image.len().is_multiple_of(65536) {
        return Err(CoreError::SnapshotMismatch(format!(
            "snapshot memory size {} is not a multiple of 64 KiB pages",
            image.len()
        )));
    }
    if let Some(limit) = memory_limit
        && image.len() > limit
    {
        return Err(CoreError::SnapshotTooLarge(format!(
            "snapshot memory size {} exceeds the memory limit {limit}",
            image.len()
        )));
    }
    let Some(memory) = instance.get_memory(&mut *store, "memory") else {
        return Err(CoreError::MissingExport("memory".to_string()));
    };
    let current_bytes = memory.data_size(&*store);
    if image.len() > current_bytes {
        let delta_pages = ((image.len() - current_bytes) / 65536) as u64;
        memory.grow(&mut *store, delta_pages).map_err(|e| {
            CoreError::SnapshotMismatch(format!("failed growing memory for snapshot: {e:#}"))
        })?;
    }
    let data_len = memory.data_size(&*store);
    if data_len < image.len() {
        return Err(CoreError::SnapshotMismatch(
            "program memory smaller than the snapshot after grow".to_string(),
        ));
    }
    let shared = image.put_under(store, memory, current_bytes, starts_as)?;
    memory.data_mut(&mut *store)[image.len()..].fill(0);
    store.data_mut().limiter.record_initial_memory(data_len);
    Ok(shared)
}

/// Do with the files the program left open what `ending` does with them, by the one rule in
/// [`Ending::files`].
/// A caller that gives up the turn's event as the files are handed over changes the rule for
/// each file not yet handed over, and so does the time limit, so each loop reads it again for
/// every file. The answer is whether the hand-over was cut short: a file whose writes `ending`
/// would have handed over was not.
pub(crate) async fn end_open_files(store: &mut Store<StoreState>, ending: Ending) -> bool {
    match store.data().files_go_by(ending).files() {
        FileAction::Commit | FileAction::Discard => finish_open_handles(store, ending).await,
        FileAction::Sync => flush_dirty_host_handles(store, ending).await,
        FileAction::Leave => {
            leave_open_files(store, ending);
            false
        }
    }
}

/// Let go of the files of an ending that calls no mount: the engine's own handles are closed,
/// and no mount the caller serves is asked for anything.
pub(crate) fn leave_open_files(store: &mut Store<StoreState>, ending: Ending) {
    debug_assert_eq!(ending.files(), FileAction::Leave, "{ending:?}");
    store.data_mut().wasi.close_all_inline_handles(false);
}

/// Flush or discard all open descriptors in ascending descriptor order, as `ending` says for
/// each, then close each folder handle a preopen on a served mount opened for the program. The
/// answer is [`end_open_files`]'s.
async fn finish_open_handles(store: &mut Store<StoreState>, ending: Ending) -> bool {
    let keeps = ending.files() == FileAction::Commit;
    let mut cut = false;
    let handles = store.data().wasi.open_handles_in_fd_order();
    for info in handles {
        if info.is_inline {
            // The engine closes its own file at once, so the time limit has nothing to bound.
            let commit = keeps && store.data().files_go_by(ending) == ending;
            store
                .data_mut()
                .wasi
                .close_inline_fd_at_exit(info.fd, commit);
            continue;
        }
        let commit = keeps && store.data().hands_over(ending);
        let writable = store.data().wasi.is_open_to_write(info.fd);
        if !commit {
            store.data_mut().wasi.record_stopped_writes(info.fd);
        }
        let reply = close_on_host(store.data(), info.mount_id, info.handle, commit).await;
        let mut kept = commit;
        if commit
            && let HostReply::Fs {
                result: Err(err), ..
            } = reply
        {
            store.data_mut().wasi.record_exit_close(info.fd, &err);
            kept = store.data().hands_over(ending);
        }
        cut |= keeps && writable && !kept;
        store.data_mut().wasi.remove_fd_after_host_close(info.fd);
    }
    // A folder's handle holds no writes, so it is closed without committing any, as a program's
    // own close of the preopen does. It has left the table, so no ending closes it again.
    let preopens = store.data_mut().wasi.take_host_preopen_dir_handles();
    for (mount_id, handle) in preopens {
        let _ = close_on_host(store.data(), mount_id, handle, false).await;
    }
    cut
}

/// Close `handle` on its mount, keeping its writes when `commit` says so, and give the answer.
/// A caller that gives up the turn's event while this close waits on it never lets the close
/// reach the mount, so the handle is closed again, keeping nothing, until such a close gets an
/// answer, and the mount can let go of it. Those answers change nothing. A close the caller had
/// answered before it gave up reached the mount, and is not made twice.
async fn close_on_host(state: &StoreState, mount_id: u32, handle: u64, commit: bool) -> HostReply {
    let close = async |commit: bool| {
        let before = state.times_given_up();
        let req = HostRequest::Fs(FsRequest::close(mount_id, handle, commit));
        let reply = state.yield_raw(req).await;
        let given_up = state.times_given_up() != before
            && matches!(&reply, HostReply::Fs { result: Err(e), .. }
                if !e.is_fault && e.errno == wasiverse_wasi_p1::Errno::Canceled);
        (reply, given_up)
    };
    let (reply, mut given_up) = close(commit).await;
    while given_up {
        (_, given_up) = close(false).await;
    }
    reply
}

/// Flush dirty open writable host-mount handles at the end of a clean session turn while keeping
/// descriptors open across turns. Respects `max_file_calls`, recording a `limit` refusal and
/// leaving the descriptor dirty for the next turn when the per-turn file-call budget is exhausted.
/// A file `ending` no longer syncs is left open, for the session's end to close. The answer is
/// [`end_open_files`]'s.
async fn flush_dirty_host_handles(store: &mut Store<StoreState>, ending: Ending) -> bool {
    let dirty = store.data().wasi.dirty_host_handles();
    for (fd, mount_id, handle, _, _) in dirty {
        if !store.data().hands_over(ending) {
            return true;
        }
        if !store.data_mut().wasi.try_charge_file_call("sync") {
            store.data_mut().wasi.record_turn_end_limit(fd);
            continue;
        }
        let req = HostRequest::Fs(FsRequest::sync(mount_id, handle, false));
        let fut = store.data().yield_raw(req);
        match fut.await {
            HostReply::Fs { result: Ok(_), .. } => store.data_mut().wasi.mark_fd_clean(fd),
            HostReply::Fs {
                result: Err(err), ..
            } => {
                // A stop that came as the mount failed closes the file next, and that close
                // names the lost writes, so they are not named here too.
                let stopped = !store.data().hands_over(ending);
                store
                    .data_mut()
                    .wasi
                    .record_turn_end_sync(fd, &err, stopped);
                if stopped {
                    return true;
                }
            }
            _ => {}
        }
    }
    false
}

/// Classify a Wasmtime execution error into a `Termination` and optional `fuel_used`.
pub(crate) fn classify_error(
    err: &wasmtime::Error,
    refused: Refused,
    fuel_used: u64,
) -> (Termination, Option<u64>) {
    if let Some(exit) = err.downcast_ref::<WasiExit>() {
        return match exit {
            WasiExit::ProcExit(code) => (Termination::Exited(*code), Some(fuel_used)),
            WasiExit::OutOfFileCalls => (Termination::OutOfFileCalls, Some(fuel_used)),
            WasiExit::AbiViolation(msg) => (Termination::Trap(msg.clone()), Some(fuel_used)),
        };
    }
    if let Some(epoch) = err.downcast_ref::<EpochStop>() {
        return match epoch {
            EpochStop::Deadline => (Termination::Deadline, None),
            EpochStop::Cancelled => (Termination::Cancelled, None),
        };
    }
    if let Some(trap) = err.downcast_ref::<Trap>() {
        let termination = match trap {
            Trap::OutOfFuel => Termination::OutOfFuel,
            Trap::Interrupt => return (Termination::Deadline, None),
            Trap::StackOverflow => Termination::Trap("stack overflow".to_string()),
            Trap::IntegerDivisionByZero => Termination::Trap("integer divide by zero".to_string()),
            // One that reaches outside its memory was, most likely, refused that memory. But one
            // that was granted more since, or that its own maximum refused, has another fault, and
            // a higher limit would not help it.
            Trap::MemoryOutOfBounds if !refused.last => {
                Termination::Trap("out of bounds memory access".to_string())
            }
            _ if refused.any => Termination::MemoryLimitExceeded,
            Trap::UnreachableCodeReached => {
                Termination::Trap("wasm `unreachable` instruction executed".to_string())
            }
            other => Termination::Trap(format!("{other}")),
        };
        return (termination, Some(fuel_used));
    }
    if err.downcast_ref::<wasmtime::ThrownException>().is_some() {
        return (Termination::UncaughtException, Some(fuel_used));
    }
    let full = format!("{err:#}");
    if full.contains("thrown Wasm exception") {
        return (Termination::UncaughtException, Some(fuel_used));
    }
    if refused.any
        || full.contains("failed to grow memory")
        || full.contains("memory minimum size")
        || full.contains("cannot allocate memory")
    {
        return (Termination::MemoryLimitExceeded, Some(fuel_used));
    }
    let first = full.lines().next().unwrap_or("trap").to_string();
    (Termination::Trap(first), Some(fuel_used))
}

/// The error of an instance that could not be made for want of something the process has only so
/// many of, which is no fault of the program's: a place in the pool, or an open file.
pub(crate) fn has_no_room(err: &wasmtime::Error) -> Option<CoreError> {
    let is_out_of_files = |cause: &(dyn std::error::Error + 'static)| {
        cause
            .downcast_ref::<std::io::Error>()
            .is_some_and(crate::platform::is_out_of_files)
    };
    if err.chain().any(is_out_of_files) {
        let what = "the program's memory could not be made";
        return Some(CoreError::Io(crate::platform::out_of_files(what)));
    }
    is_pool_exhausted_error(err).then_some(CoreError::PoolExhausted)
}

/// Check whether an instantiation error reflects pooling allocator exhaustion.
fn is_pool_exhausted_error(err: &wasmtime::Error) -> bool {
    #[cfg(feature = "pooling")]
    if err
        .downcast_ref::<wasmtime::PoolConcurrencyLimitError>()
        .is_some()
    {
        return true;
    }
    let msg = format!("{err:#}");
    msg.contains("maximum concurrent limit") || msg.contains("pool") && msg.contains("limit")
}

/// The result of a run or a turn that ended as `termination` says, with what the program wrote
/// and did, taken from its store.
pub(crate) fn run_output(
    store: &mut Store<StoreState>,
    termination: Termination,
    fuel_used: Option<u64>,
) -> RunOutput {
    let peak_memory_bytes = store.data().limiter.peak_memory_bytes();
    let wasi = &mut store.data_mut().wasi;
    RunOutput {
        termination,
        stdout: wasi.stdout_bytes(),
        stderr: wasi.stderr_bytes(),
        stdout_truncated: wasi.stdout_truncated(),
        stderr_truncated: wasi.stderr_truncated(),
        stdout_dropped_bytes: wasi.stdout_dropped_bytes(),
        stderr_dropped_bytes: wasi.stderr_dropped_bytes(),
        fuel_used,
        peak_memory_bytes,
        file_record: wasi.take_file_record(),
    }
}

/// Call the export `name`, which gives a status or nothing; `None` when neither form of it is
/// exported.
async fn call_export(
    store: &mut Store<StoreState>,
    instance: &Instance,
    name: &str,
) -> Option<wasmtime::Result<u8>> {
    if let Ok(f) = instance.get_typed_func::<(), i32>(&mut *store, name) {
        Some(f.call_async(store, ()).await.map(|c| (c & 0xff) as u8))
    } else if let Ok(f) = instance.get_typed_func::<(), ()>(&mut *store, name) {
        Some(f.call_async(store, ()).await.map(|()| 0))
    } else {
        None
    }
}

type StepFuture = Pin<Box<dyn Future<Output = Result<RunOutput, CoreError>> + Send>>;

/// Suspendable, `Send`, zero-`unsafe` fiber step machine for one guest execution.
pub struct StepMachine {
    phase: StepPhase,
    slot: SharedStepSlot,
    cancel: CancelHandle,
    _ticker_reg: Arc<TickerRegistration>,
    door_max_request_bytes: Arc<AtomicUsize>,
    fuel_budget: Arc<AtomicU64>,
    fuel_remaining: Arc<AtomicU64>,
    fuel_slice: u64,
    estimated_fuel_used: u64,
    has_started: bool,
    grant_guard: Option<ActiveGrantGuard>,
    fut: Option<StepFuture>,
}

impl StepMachine {
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn start(
        engine: Arc<Engine>,
        pre: InstancePre<StoreState>,
        ticker: EpochTicker,
        ticker_reg: Arc<TickerRegistration>,
        max_table_elements: usize,
        known: KnownStart,
        mut config: RunConfig,
    ) -> Result<Self, CoreError> {
        crate::cwd::apply_cwd(config.cwd.as_deref(), &mut config.env, &config.mounts)?;
        let cancel = CancelHandle::new(Arc::clone(&engine));
        let slot: SharedStepSlot = Arc::default();
        let max_staged = config.max_memory_bytes.unwrap_or(4 * 1024 * 1024 * 1024);

        let wasi_cfg = WasiConfig {
            args: config.args,
            env: config.env,
            stdin: config.stdin,
            stdout_limit: config.output.limit_bytes,
            stderr_limit: config.output.limit_bytes,
            output_keep: config.output.keep,
            stream_output: config.output.stream_to_host,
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

        let state = StoreState::new(wasi, door, limiter, Arc::clone(&slot), &cancel, ticker);
        let fuel_budget = Arc::clone(&state.fuel_budget);
        let fuel_remaining = Arc::clone(&state.fuel_remaining);

        let mut store = Store::new(&engine, state);
        store.limiter(|s| &mut s.limiter);
        arm_store_epoch(&mut store, config.deadline);

        let entrypoint = config.entrypoint;
        let max_fuel = config.max_fuel;
        let fuel_slice = config.fuel_slice;
        let max_memory_bytes = config.max_memory_bytes;
        let snapshot_image = config.snapshot_image;

        let fut = Box::pin(async move {
            // Immediate max_fuel == Some(0) exits with OutOfFuel before running guest code.
            if max_fuel == Some(0) {
                end_open_files(&mut store, Ending::Stopped).await;
                return Ok(run_output(&mut store, Termination::OutOfFuel, Some(0)));
            }

            // Modules proven to lack a WebAssembly `start` section run no guest bytecode during
            // instantiation (only Wasmtime's own memory/table segment copy bounded by
            // `WasiverseLimiter`), so run instantiation on `SETUP_FUEL_BUDGET` to keep `fuel_used`
            // identical across CoW (Linux) and non-CoW (macOS/Windows) platforms. Any module with
            // a `start` section (or unknown provenance, fail-closed) pays directly from guest fuel
            // and yields every `fuel_slice` instructions during instantiation.
            let pre_budget = if known.starts_as.is_some() {
                store
                    .set_fuel(SETUP_FUEL_BUDGET)
                    .map_err(|e| CoreError::Wasmtime(format!("set_fuel(setup) failed: {e:#}")))?;
                None
            } else {
                Some(arm_guest_fuel(&mut store, max_fuel, fuel_slice)?)
            };
            let instance = match pre.instantiate_async(&mut store).await {
                Ok(inst) => inst,
                Err(e) => {
                    if let Some(refused) = has_no_room(&e) {
                        return Err(refused);
                    }
                    let used = if let Some(b) = pre_budget {
                        let rem = store.get_fuel().unwrap_or(0);
                        store.data().fuel_remaining.store(rem, Ordering::Release);
                        b.saturating_sub(rem)
                    } else {
                        0
                    };
                    let growth = store.data().limiter.refused();
                    let (term, fuel_opt) = classify_error(&e, growth, used);
                    end_open_files(&mut store, Ending::Stopped).await;
                    return Ok(run_output(&mut store, term, fuel_opt));
                }
            };
            start_memory(
                &mut store,
                &instance,
                snapshot_image,
                StartOf::Run,
                max_memory_bytes,
                known,
            )?;

            let budget = match pre_budget {
                Some(b) => b,
                None => arm_guest_fuel(&mut store, max_fuel, fuel_slice)?,
            };

            let exec_res: wasmtime::Result<u8> = match entrypoint {
                Entrypoint::Command => {
                    let start = instance
                        .get_typed_func::<(), ()>(&mut store, "_start")
                        .map_err(|_| CoreError::MissingExport("_start".to_string()))?;
                    start.call_async(&mut store, ()).await.map(|()| 0u8)
                }
                Entrypoint::ReactorRun => {
                    let init_res = if let Ok(init) =
                        instance.get_typed_func::<(), ()>(&mut store, "_initialize")
                    {
                        init.call_async(&mut store, ()).await
                    } else {
                        Ok(())
                    };
                    match init_res {
                        Err(err) => Err(err),
                        Ok(()) => call_export(&mut store, &instance, "run")
                            .await
                            .ok_or_else(|| CoreError::MissingExport("run".to_string()))?,
                    }
                }
                Entrypoint::NamedExport(ref name) => call_export(&mut store, &instance, name)
                    .await
                    .ok_or_else(|| CoreError::MissingExport(name.clone()))?,
            };

            after_a_turn(&mut store, &instance);

            let rem = store.get_fuel().unwrap_or(0);
            store.data().fuel_remaining.store(rem, Ordering::Release);
            let used = budget.saturating_sub(rem);

            let (termination, reported_fuel) = match exec_res {
                Ok(code) => (Termination::Exited(code), Some(used)),
                Err(err) => {
                    if err.downcast_ref::<CoreError>().is_some() {
                        end_open_files(&mut store, Ending::Stopped).await;
                        return Err(err.downcast::<CoreError>().unwrap());
                    }
                    let growth = store.data().limiter.refused();
                    classify_error(&err, growth, used)
                }
            };
            let ending = match termination {
                Termination::Exited(_) => Ending::Exited,
                _ => Ending::Stopped,
            };
            let cut = end_open_files(&mut store, ending).await;
            // A cancel that came after the program exited, during the hand-over of its open
            // files or before the result is made, cut the hand-over short, and so did a time
            // limit that left a file not handed over. The run is stopped `cancelled` or
            // `timeout`, as one stopped while its program ran: what the caller answered stays
            // answered, and each file still open is closed with no commit.
            let (termination, reported_fuel) = match store.data().stop_in_hand_over(ending, cut) {
                Some(stop) => {
                    end_open_files(&mut store, Ending::Stopped).await;
                    (stop, None)
                }
                None => (termination, reported_fuel),
            };

            Ok(run_output(&mut store, termination, reported_fuel))
        });

        Ok(Self {
            phase: StepPhase::Ready,
            slot,
            cancel,
            _ticker_reg: ticker_reg,
            door_max_request_bytes,
            fuel_budget,
            fuel_remaining,
            fuel_slice,
            estimated_fuel_used: 0,
            has_started: false,
            grant_guard: None,
            fut: Some(fut),
        })
    }

    /// Dynamically update the host door's pre-copy request size ceiling without taking any lock.
    pub fn set_max_host_request_bytes(&self, cap: Option<usize>) {
        self.door_max_request_bytes
            .store(cap.unwrap_or(usize::MAX), Ordering::Release);
    }

    /// Attach a validated `ActiveGrantGuard` so writable host grants stay registered for the exact
    /// lifetime of this run.
    pub fn with_grant_guard(mut self, guard: ActiveGrantGuard) -> Self {
        self.grant_guard = Some(guard);
        self
    }

    /// Current lifecycle phase of this step machine.
    pub fn phase(&self) -> StepPhase {
        self.phase
    }

    /// Obtain a cloneable handle that cancels this run from any thread.
    pub fn cancel_handle(&self) -> CancelHandle {
        self.cancel.clone()
    }

    /// Advance the guest synchronously until it needs the host, exhausts a fuel slice, or finishes.
    pub fn step(&mut self, reply: Option<HostReply>) -> Result<Step, CoreError> {
        crate::process::process().check_not_forked()?;
        crate::process::process().check_trap_handlers()?;
        match (self.phase, reply) {
            (StepPhase::Done, _) => {
                return Err(CoreError::ProtocolViolation(
                    "cannot step a StepMachine after it reached Done".to_string(),
                ));
            }
            (StepPhase::Ready, Some(_)) | (StepPhase::Running, Some(_)) => {
                return Err(CoreError::ProtocolViolation(
                    "unexpected HostReply when StepMachine is not awaiting a host response"
                        .to_string(),
                ));
            }
            (StepPhase::AwaitingHost { .. }, None) => {
                return Err(CoreError::ProtocolViolation(
                    "StepMachine is awaiting a HostReply but step(None) was called".to_string(),
                ));
            }
            (StepPhase::AwaitingHost { seq, expected }, Some(rep)) => {
                if rep.seq() != seq {
                    return Err(CoreError::ProtocolViolation(format!(
                        "HostReply sequence mismatch: expected seq {seq}, got {}",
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

        // If cancelled before the first poll, no guest code has run and no host handles are open;
        // drop the future immediately to release the pool slot without instantiating.
        if self.cancel.is_cancelled() && !self.has_started {
            self.fut = None;
            self.grant_guard = None;
            self.phase = StepPhase::Done;
            return Ok(Step::Done(RunOutput {
                termination: Termination::Cancelled,
                stdout: Vec::new(),
                stderr: Vec::new(),
                stdout_truncated: false,
                stderr_truncated: false,
                stdout_dropped_bytes: 0,
                stderr_dropped_bytes: 0,
                fuel_used: None,
                peak_memory_bytes: 0,
                file_record: FileRecord::default(),
            }));
        }
        // If cancelled after guest execution started, ensure epoch is bumped and keep polling so
        // Wasmtime unwinds via EpochStop::Cancelled, flushes Close(commit=false) on open host
        // handles, and preserves captured stdout/stderr/file_record.
        if self.cancel.is_cancelled() {
            self.cancel.cancel();
        }
        self.has_started = true;

        let Some(ref mut fut) = self.fut else {
            self.phase = StepPhase::Done;
            return Err(CoreError::ProtocolViolation(
                "missing execution future".to_string(),
            ));
        };

        let mut cx = Context::from_waker(Waker::noop());
        match fut.as_mut().poll(&mut cx) {
            Poll::Ready(out) => {
                self.fut = None;
                self.grant_guard = None;
                self.phase = StepPhase::Done;
                out.map(Step::Done)
            }
            Poll::Pending => {
                let budget = self.fuel_budget.load(Ordering::Acquire);
                let rem = self.fuel_remaining.load(Ordering::Acquire);
                let pending = self.slot.lock().unwrap().pending_request.take();
                match pending {
                    Some((seq, request, stdout_bytes_written, stderr_bytes_written)) => {
                        let exact = budget.saturating_sub(rem);
                        self.estimated_fuel_used = self.estimated_fuel_used.max(exact);
                        self.phase = StepPhase::AwaitingHost {
                            seq,
                            expected: request.expected_reply_kind(),
                        };
                        Ok(Step::NeedsHost {
                            seq,
                            request,
                            fuel_used: self.estimated_fuel_used,
                            stdout_bytes_written,
                            stderr_bytes_written,
                        })
                    }
                    None => {
                        if budget > 0 {
                            self.estimated_fuel_used = self
                                .estimated_fuel_used
                                .saturating_add(self.fuel_slice)
                                .min(budget);
                        }
                        Ok(Step::Yielded {
                            fuel_used: self.estimated_fuel_used,
                        })
                    }
                }
            }
        }
    }
}

/// Thin synchronous driver looping over `StepMachine::step` on the caller's thread with zero
/// background worker threads.
pub fn drive_sync<F>(machine: &mut StepMachine, mut handler: F) -> Result<RunOutput, CoreError>
where
    F: FnMut(u64, HostRequest) -> HostReply,
{
    let mut reply = None;
    loop {
        match machine.step(reply.take())? {
            Step::NeedsHost { seq, request, .. } => {
                reply = Some(handler(seq, request));
            }
            Step::Yielded { .. } => {}
            Step::Done(out) => return Ok(out),
        }
    }
}

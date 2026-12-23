#![forbid(unsafe_code)]
//! Sessions of catalog programs at wasiverse: one live instance a program keeps across
//! turns, its snapshots, and the sessions that start from them.

use crate::drive::{Answer, Callbacks, Event, HostSetup, HostSide, Next, Unserved, completed};
use crate::endings::{SessionEnd, ShutdownOutcome};
use crate::error::{Error, SnapshotUse};
use crate::front_door::Completed;
use crate::lower::{self, MountPanic, PythonOptions};
use crate::options::{SessionOptions, TurnOptions, invalid_state};
use crate::private_root::Scratch;
use crate::program::{self, FileCheck};
use crate::snapshot::Snapshot;
use std::collections::BTreeSet;
use std::panic::AssertUnwindSafe;
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::thread::ThreadId;
use std::time::{Duration, Instant};
use wasiverse_catalog::{CatalogManifest, ProgramEntry};
use wasiverse_core::config::{OutputConfig, SessionConfig};
use wasiverse_core::session::{
    Closing, SessionEnd as CoreEnd, SessionMachine, SessionPhase, SharedMachine, ShutdownWork,
    TurnConfig, TurnStep, TurnStepFinished, TurnStepMachine,
};
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::step::{HostReply, HostRequest};
use wasiverse_core::wasi_p1::{FileRecord, FsReply, FsRequest};

/// A catalog program kept alive across turns, opened by [`crate::Wasiverse::open_session`].
///
/// ```no_run
/// use wasiverse::{SessionOptions, TurnOptions, Wasiverse};
///
/// let wv = Wasiverse::new()?;
/// let base = wv.open_session("python", SessionOptions::default())?;
/// base.run("import json\nseen = [1]", TurnOptions::default())?;
/// let image = base.snapshot()?;
/// let mut fork = SessionOptions::default();
/// fork.snapshot = Some(image);
/// let agent = wv.open_session("python", fork)?;
/// let done = agent.run("print(json.dumps(seen))", TurnOptions::default())?;
/// assert_eq!(done.stdout, b"[1]\n");
/// # Ok::<(), wasiverse::Error>(())
/// ```
///
/// A turn can also be stepped by hand: [`Session::start`] begins it, [`Session::step`] runs it
/// to its next event or its end, and [`Session::answer`] answers an event.
///
/// A session may be shared between threads. One thing happens in it at a time: a turn, a
/// snapshot, or a close. A call that finds it doing something else is answered at once, never
/// held up by the program's code or the caller's: [`Error::SessionBusy`] while a turn runs or a
/// snapshot is made, [`Error::SessionEnded`] once a close or a quit is under way. Only
/// [`Session::close`] waits, for a step or a shutdown in flight on another thread to end.
pub struct Session {
    /// The engine's session, shared with the process's timer, which ends it at its idle time
    /// or its lifetime with no call.
    machine: SharedMachine,
    program: String,
    manifest: CatalogManifest,
    provenance: SnapshotProvenance,
    snapshot_memory_sha256: Option<String>,
    callbacks: Callbacks,
    /// Each turn's limits when the turn sets none of its own.
    turn_defaults: TurnDefaults,
    /// What the session is doing, under its own lock, which is taken before the machine's and
    /// never held while the program's code or the caller's runs.
    slot: Mutex<Slot>,
    _scratch: Option<Scratch>,
}

/// The session's turn slot.
struct Slot {
    work: Work,
    /// A turn of this session has returned, so its program is ready to be snapshotted.
    turn_returned: bool,
}

/// The turn slot under its lock. The session's machine is used through it while it is held, and
/// a warning that the timer could not start is given only once the slot is let go, so none of
/// the session's locks is held while it is written.
struct HeldSlot<'a> {
    guard: Option<MutexGuard<'a, Slot>>,
    machine: &'a SharedMachine,
    warning: Option<String>,
}

impl HeldSlot<'_> {
    /// Use the session's machine under its lock, keeping the timer's warning for later.
    fn with<R>(&mut self, f: impl FnOnce(&mut SessionMachine) -> R) -> R {
        let (out, warning) = self.machine.with_warning(f);
        if self.warning.is_none() {
            self.warning = warning;
        }
        out
    }
}

impl std::ops::Deref for HeldSlot<'_> {
    type Target = Slot;
    fn deref(&self) -> &Slot {
        self.guard
            .as_ref()
            .expect("the slot is held until the guard is dropped")
    }
}

impl std::ops::DerefMut for HeldSlot<'_> {
    fn deref_mut(&mut self) -> &mut Slot {
        self.guard
            .as_mut()
            .expect("the slot is held until the guard is dropped")
    }
}

impl Drop for HeldSlot<'_> {
    fn drop(&mut self) {
        drop(self.guard.take());
        if let Some(warning) = self.warning.take() {
            wasiverse_core::session::warn(warning);
        }
    }
}

/// What a session is doing. The thread named is the one doing it: a close from that thread,
/// from the caller's code it runs, records the close and returns.
enum Work {
    /// Nothing: the session is open between turns, or it has ended.
    Idle,
    /// A turn between steps, while its caller answers the event it handed out.
    Parked(Box<Turn>),
    /// A step runs, with the turn out of the slot.
    Stepping(ThreadId),
    /// [`Session::run`] answers an event with the caller's functions, with the turn out of the
    /// slot.
    Serving(ThreadId),
    /// A snapshot is made.
    Snapshotting(ThreadId),
    /// The program's shutdown runs.
    Stopping(ThreadId),
}

/// A turn of the session: the engine's steps and the host's side of them.
struct Turn {
    machine: TurnStepMachine,
    host: HostSide,
}

/// The calls the turn slot answers for.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Call {
    Turn,
    Step,
    Answer,
    Snapshot,
}

/// Why the slot refuses a call, before anything else is looked at.
#[derive(PartialEq, Eq, Debug)]
enum Refusal {
    Busy(&'static str),
    Invalid(&'static str),
    /// The session has no turn: it is open, or it has ended, and the machine says which.
    NoTurn,
    /// The session is ending or has ended.
    Ended,
}

const TURN_RUNNING: &str = "a turn is already running in this session";
const SNAPSHOT_MAKING: &str = "a snapshot is being made in this session";
const STEP_IN_FLIGHT: &str = "a step is in flight; wait for it";
const NO_TURN: &str = "no turn is running in this session";

impl Work {
    /// How `call` is answered while the session does this, or `None` when it goes on.
    fn refusal(&self, call: Call) -> Option<Refusal> {
        let starts = matches!(call, Call::Turn | Call::Snapshot);
        match self {
            Work::Idle if starts => None,
            Work::Idle => Some(Refusal::NoTurn),
            Work::Parked(_) if starts => Some(Refusal::Busy(TURN_RUNNING)),
            Work::Parked(_) => None,
            Work::Stepping(_) | Work::Serving(_) if starts => Some(Refusal::Busy(TURN_RUNNING)),
            Work::Stepping(_) | Work::Serving(_) => Some(Refusal::Busy(STEP_IN_FLIGHT)),
            Work::Snapshotting(_) if starts => Some(Refusal::Busy(SNAPSHOT_MAKING)),
            Work::Snapshotting(_) => Some(Refusal::Invalid(NO_TURN)),
            Work::Stopping(_) => Some(Refusal::Ended),
        }
    }

    /// The thread doing the work, when a thread is.
    fn worker(&self) -> Option<ThreadId> {
        match self {
            Work::Stepping(t) | Work::Serving(t) | Work::Snapshotting(t) | Work::Stopping(t) => {
                Some(*t)
            }
            Work::Idle | Work::Parked(_) => None,
        }
    }
}

/// The session's own limits and tools for its turns.
#[derive(Clone)]
struct TurnDefaults {
    deadline: Option<std::time::Duration>,
    max_output_bytes: Option<usize>,
    tools: Vec<crate::tools::Tool>,
    max_tool_requests: Option<u64>,
    max_tool_request_bytes: Option<usize>,
    /// The session's own bound on a request the engine copies, before results or tools.
    max_host_call_bytes: Option<usize>,
    /// The results Python sends in each turn.
    results: crate::results::Results,
    /// Tool calls left running, counted across the session's turns.
    running: crate::tools::RunningCalls,
}

impl TurnDefaults {
    /// A turn's frame host, when the session serves tools.
    fn tool_host(&self, gated: bool) -> Option<crate::tools::ToolHost> {
        (!self.tools.is_empty()).then(|| {
            crate::tools::ToolHost::new(
                self.tools.clone(),
                gated,
                self.max_tool_requests,
                self.max_tool_request_bytes,
            )
        })
    }

    /// A turn's display frames, when results are on, with the turn's output limit as their room.
    fn result_host(&self, max_output_bytes: Option<usize>) -> Option<crate::results::ResultHost> {
        self.results
            .is_on()
            .then(|| crate::results::ResultHost::new(max_output_bytes, !self.tools.is_empty()))
    }
}

/// A session's options, lowered for the engine.
struct Opened {
    cfg: SessionConfig,
    grants: Vec<wasiverse_core::config::HostGrant>,
    start: Option<Snapshot>,
    writable_home: bool,
    callbacks: Callbacks,
    turn_defaults: TurnDefaults,
    judge: wasiverse_core::grants::GrantJudgeContext,
    scratch: Option<Scratch>,
}

/// Refuse a session's opening, or a snapshot's making, that is wrong in its arguments, before
/// anything is read or made; then what the store must hold for the call's options. Returns the
/// program's catalog entry.
fn refuse(
    wv: &crate::Wasiverse,
    target: lower::Target<'_>,
    opts: &SessionOptions,
) -> Result<ProgramEntry, Error> {
    let call = lower::Call::of_session(opts);
    let entry = lower::refuse_program_call(wv.store().manifest(), target, &call)?;
    call.python.check_store(wv.store(), &entry)?;
    Ok(entry)
}

/// A session's options lowered for the engine, once [`refuse`] has passed them.
fn lower_session(wv: &crate::Wasiverse, opts: SessionOptions) -> Result<Opened, Error> {
    let python = PythonOptions {
        import_path: &opts.import_path,
        local_imports: opts.local_imports,
        results: opts.results,
    };
    let python_judge = python.judge(&opts.grants);
    let staged_bytes = opts.staged_bytes_limit();
    let turn_defaults = TurnDefaults {
        deadline: opts.timeout,
        max_output_bytes: opts.max_output_bytes,
        tools: opts.tools,
        max_tool_requests: opts.max_tool_requests,
        max_tool_request_bytes: opts.max_tool_request_bytes,
        max_host_call_bytes: opts.max_host_call_bytes,
        results: opts.results,
        running: Default::default(),
    };
    let serves_tools = !turn_defaults.tools.is_empty();
    let first_results = turn_defaults.result_host(opts.max_output_bytes);
    let (mounts, providers) = lower::mounts(&opts.mounts, staged_bytes)?;
    let writable_home = lower::root_serves_tmp(opts.root.as_ref(), &opts.grants, &opts.mounts);
    let (root_grant, scratch) = lower::root(opts.root.as_ref())?;
    let judge = wv.judge(python_judge, scratch.as_ref());
    let mut grants: Vec<_> = root_grant.into_iter().collect();
    grants.extend(lower::grants(&opts.grants));
    let cfg = SessionConfig {
        args: python.session_args(),
        env: opts.env,
        mounts,
        max_memory_bytes: opts.max_memory_bytes,
        default_fuel_limit: opts.max_fuel,
        default_deadline: turn_defaults.deadline,
        default_output: OutputConfig {
            limit_bytes: opts.max_output_bytes,
            ..OutputConfig::default()
        },
        max_file_calls: opts.max_file_calls,
        max_open_files: opts.max_open_files,
        host_door_enabled: opts.on_host_call.is_some() || serves_tools || first_results.is_some(),
        max_host_call_bytes: crate::lower::pre_copy_cap(
            first_results.as_ref(),
            turn_defaults.tool_host(false).as_ref(),
            opts.max_host_call_bytes,
        ),
        yield_oversize_door: serves_tools || first_results.is_some(),
        determinism: opts.determinism.lower(),
        idle_timeout: opts.idle_timeout,
        lifetime: opts.lifetime,
        shutdown_timeout: opts.shutdown_timeout,
        cwd: opts.cwd,
        ..SessionConfig::default()
    };
    let callbacks = Callbacks {
        host: opts.on_host_call,
        providers,
        gate: opts.gate,
        ..Callbacks::default()
    };
    Ok(Opened {
        cfg,
        grants,
        start: opts.snapshot,
        writable_home,
        callbacks,
        turn_defaults,
        judge,
        scratch,
    })
}

/// A handler for the engine's own calls into the host while a session opens or a snapshot is
/// made: what wasiverse answers, and the callbacks for the rest.
struct Direct<'a> {
    host: HostSide,
    callbacks: &'a Callbacks,
    /// The handles the caller's mounts opened and were not asked to close, each with its mount.
    open: BTreeSet<(u32, u64)>,
}

impl<'a> Direct<'a> {
    fn new(callbacks: &'a Callbacks) -> Self {
        let setup = HostSetup {
            providers: callbacks.providers.clone(),
            ..HostSetup::default()
        };
        Self {
            host: HostSide::new(setup, None),
            callbacks,
            open: BTreeSet::new(),
        }
    }

    /// The reply to `request`. A mount that panics ends the work here: every file still open is
    /// closed with no commit, and the panic unwinds to [`Direct::caught`].
    fn reply(&mut self, seq: u64, request: HostRequest) -> HostReply {
        let mount = match &request {
            HostRequest::Fs(r) => Some(r.mount_id()),
            _ => None,
        };
        if let HostRequest::Fs(FsRequest::Close {
            mount_id, handle, ..
        }) = &request
        {
            self.open.remove(&(*mount_id, *handle));
        }
        let (reply, panicked) = self.host.reply_now(seq, request, self.callbacks);
        if let Some(panic) = panicked {
            self.let_go();
            std::panic::resume_unwind(Box::new(panic));
        }
        if let (
            Some(mount),
            HostReply::Fs {
                result: Ok(FsReply::Opened(opened)),
                ..
            },
        ) = (mount, &reply)
        {
            self.open.insert((mount, opened.handle));
        }
        reply
    }

    /// Close each file still open on the caller's mounts with no commit.
    fn let_go(&mut self) {
        let providers = &self.callbacks.providers;
        for (mount, handle) in std::mem::take(&mut self.open) {
            if let Some(path) = providers.path_of(mount) {
                let _ = providers.serve_caught(path, FsRequest::close(mount, handle, false));
            }
        }
    }

    /// Do `work` of the engine's with `callbacks` answering, and give its error, or the error a
    /// mount's panic is, once no file of it is left open.
    fn caught<T>(
        callbacks: &'a Callbacks,
        work: impl FnOnce(&mut Self) -> Result<T, wasiverse_core::error::CoreError>,
    ) -> Result<T, Error> {
        let mut host = Self::new(callbacks);
        match std::panic::catch_unwind(AssertUnwindSafe(|| work(&mut host))) {
            Ok(Ok(done)) => Ok(done),
            Ok(Err(e)) => {
                host.let_go();
                Err(Error::from_core(e))
            }
            Err(payload) => match payload.downcast::<MountPanic>() {
                Ok(panic) => Err(panic.into_error()),
                Err(other) => std::panic::resume_unwind(other),
            },
        }
    }
}

impl Session {
    pub(crate) fn open(
        wv: &crate::Wasiverse,
        program_name: &str,
        opts: SessionOptions,
        check: FileCheck,
    ) -> Result<Self, Error> {
        refuse(wv, lower::Target::Session(program_name), &opts)?;
        let engine = wv.engine_for(&opts.determinism)?;
        let mut opened = lower_session(wv, opts)?;
        let prepared = program::prepare_session_judged(
            engine,
            wv.store(),
            program_name,
            &opened.grants,
            &opened.judge,
            &mut opened.cfg,
            opened.start.as_ref(),
            opened.writable_home,
            check,
        )?;
        let (pre, cfg) = (prepared.program.pre, opened.cfg);
        let machine = Direct::caught(&opened.callbacks, |host| {
            engine.open_session(pre, cfg, |seq, request| host.reply(seq, request))
        })?
        .with_grant_guard(prepared.program.grant_guard);
        Ok(Self {
            machine: SharedMachine::new(machine),
            program: program_name.to_string(),
            manifest: wv.store().manifest().clone(),
            provenance: prepared.provenance,
            snapshot_memory_sha256: opened.start.map(|s| s.origin().memory_sha256.clone()),
            callbacks: opened.callbacks,
            turn_defaults: opened.turn_defaults,
            slot: Mutex::new(Slot {
                work: Work::Idle,
                turn_returned: false,
            }),
            _scratch: opened.scratch,
        })
    }

    /// The program's name as the session was opened with it.
    pub fn program(&self) -> &str {
        &self.program
    }

    /// Why the session ended, or will end once the shutdown under way returns; `None` while it
    /// is open. A session past its idle time or its lifetime ends here, at once, as the
    /// process's timer would end it.
    pub fn ended_reason(&self) -> Option<SessionEnd> {
        self.machine.with(|m| {
            if m.phase() == SessionPhase::Open {
                let _ = m.check_bounds();
            }
            m.ended().or(m.stopping_reason()).map(SessionEnd::from)
        })
    }

    /// The engine's session, for a caller that waits for its end.
    pub(crate) fn shared_machine(&self) -> &SharedMachine {
        &self.machine
    }

    /// The private folder on the host the session sees as `/`, with `root: Some(Root::Private)`;
    /// it is removed when the session is dropped.
    pub fn private_root(&self) -> Option<&std::path::Path> {
        self._scratch.as_ref().map(Scratch::path)
    }

    /// How the program's own shutdown went once the session ended, or `None` until it has.
    pub fn shutdown_outcome(&self) -> Option<ShutdownOutcome> {
        self.machine
            .with(|m| m.shutdown_outcome().map(ShutdownOutcome::from))
    }

    fn slot(&self) -> HeldSlot<'_> {
        HeldSlot {
            guard: Some(self.slot.lock().unwrap_or_else(PoisonError::into_inner)),
            machine: &self.machine,
            warning: None,
        }
    }

    /// The error of a call on a session that has ended, or is ending, with its reason.
    fn ended_error(&self) -> Error {
        let reason = self.machine.with(|m| {
            m.ended()
                .or(m.stopping_reason())
                .map_or(CoreEnd::Closed.to_string(), CoreEnd::to_string)
        });
        Error::SessionEnded { reason }
    }

    /// The error a refusal of the slot is answered with. Once a close is asked for, the session
    /// takes no call but its own turn's, so a call it would refuse as busy is refused as the ended
    /// session it is becoming: no wait would let it in. A thread whose parked turn a close from
    /// another thread took over, and answered, is told so when it answers.
    fn refused(&self, refusal: Refusal) -> Error {
        match refusal {
            Refusal::Busy(_) if self.machine.with(|m| m.close_requested()) => self.ended_error(),
            Refusal::Busy(message) => Error::SessionBusy {
                message: message.to_string(),
            },
            Refusal::Invalid(message) => invalid_state(message),
            Refusal::NoTurn if self.machine.with(|m| m.ended().is_some()) => self.ended_error(),
            Refusal::NoTurn => invalid_state(NO_TURN),
            Refusal::Ended => self.ended_error(),
        }
    }

    /// Run `code` as one turn with this turn's input and limits, and wait for it to end,
    /// answering each event from the session's callbacks and the turn's `on_output`. A mount
    /// that panics ends the session `error`: every file still open on the caller's other mounts
    /// is closed with no commit, and the panic comes back as an error that names the mount.
    pub fn run(&self, code: &str, opts: TurnOptions) -> Result<Completed, Error> {
        let on_output = opts.on_output.clone();
        self.start(code, opts)?;
        let mut callbacks = self.callbacks.clone();
        callbacks.on_output = on_output;
        loop {
            match self.step()? {
                Next::Done(done) => return Ok(done),
                Next::Event(event) => {
                    if let Err(unserved) = self.serve(event, &callbacks) {
                        // The event is given up here, since a held event must be answered or
                        // given up, and the files still open are let go of before the caller
                        // learns that its mount failed.
                        self.close_and(None, Closer::Failed);
                        return Err(unserved.into_error());
                    }
                }
            }
        }
    }

    /// Begin a turn that runs `code`, to step by hand with [`Session::step`].
    pub fn start(&self, code: &str, opts: TurnOptions) -> Result<(), Error> {
        let limits = crate::options::Limits {
            timeout: opts.timeout.flatten(),
            ..crate::options::Limits::default()
        };
        limits.check()?;
        let mut slot = self.slot();
        if let Some(refusal) = slot.work.refusal(Call::Turn) {
            drop(slot);
            return Err(self.refused(refusal));
        }
        let (turn, setup) = self.turn_config(code, opts);
        let defaults = &self.turn_defaults;
        let machine = slot
            .with(|m| m.start_turn_step(turn))
            .map_err(Error::from_core)?;
        // Every turn sets its own cap, so none is left from the turn before; a turn without
        // results or tools has the session's own limit.
        machine.set_max_host_request_bytes(crate::lower::pre_copy_cap(
            setup.results.as_ref(),
            setup.tools.as_ref(),
            defaults.max_host_call_bytes,
        ));
        let host = HostSide::new(setup, Some(machine.cancel_handle()));
        slot.work = Work::Parked(Box::new(Turn { machine, host }));
        Ok(())
    }

    /// The engine's turn and the host's side of it for `code` with `opts`.
    fn turn_config(&self, code: &str, opts: TurnOptions) -> (TurnConfig, HostSetup) {
        let defaults = &self.turn_defaults;
        // A turn cannot outlast its session. The engine stops the program at the session's
        // lifetime; this stops a wait on a gate or a tool there too, which the engine cannot.
        let turn_ends = opts
            .timeout
            .unwrap_or(defaults.deadline)
            .and_then(|d| Instant::now().checked_add(d));
        let deadline_at = match (turn_ends, self.machine.with(|m| m.lifetime_ends_at())) {
            (Some(turn), Some(life)) => Some(turn.min(life)),
            (turn, life) => turn.or(life),
        };
        let stream_cap = opts
            .on_output
            .is_some()
            .then_some(opts.max_output_bytes.unwrap_or(defaults.max_output_bytes));
        let turn = TurnConfig {
            code: code.as_bytes().to_vec(),
            stdin: opts.stdin,
            max_fuel: opts.max_fuel.flatten(),
            deadline: opts.timeout.flatten(),
            output: OutputConfig {
                limit_bytes: opts.max_output_bytes.flatten(),
                keep: opts.output_keep,
                stream_to_host: opts.on_output.is_some(),
            },
            override_fuel: opts.max_fuel.is_some(),
            override_deadline: opts.timeout.is_some(),
            override_output: opts.max_output_bytes.is_some(),
            ..TurnConfig::default()
        };
        let setup = HostSetup {
            deadline_at,
            providers: self.callbacks.providers.clone(),
            stream_cap,
            snapshot_memory_sha256: self.snapshot_memory_sha256.clone(),
            cancel: opts.cancel,
            tools: defaults.tool_host(self.callbacks.gate.is_some()),
            results: defaults
                .result_host(opts.max_output_bytes.unwrap_or(defaults.max_output_bytes)),
            running: defaults.running.clone(),
            shutting_down: false,
        };
        (turn, setup)
    }

    /// Run the turn [`Session::start`] began until its next event or its end. A first turn whose
    /// working folder cannot be entered ran no code: it ends the session and is refused with
    /// [`Error::SessionEnded`], the program's one line as the reason.
    pub fn step(&self) -> Result<Next, Error> {
        self.step_as(false)
    }

    /// As [`Session::step`], and with `hands_out_sleeps` a sleep of the program's is an event too.
    pub(crate) fn step_as(&self, hands_out_sleeps: bool) -> Result<Next, Error> {
        let me = std::thread::current().id();
        let mut turn = {
            let mut slot = self.slot();
            if let Some(refusal) = slot.work.refusal(Call::Step) {
                drop(slot);
                return Err(self.refused(refusal));
            }
            if let Work::Parked(turn) = &mut slot.work {
                if let Some(event) = turn.host.take_event() {
                    return Ok(Next::Event(event));
                }
                // The turn stays parked until its event is answered.
                turn.host.ready_to_step()?;
                turn.host.hand_out_sleeps(hands_out_sleeps);
            }
            match std::mem::replace(&mut slot.work, Work::Stepping(me)) {
                Work::Parked(turn) => turn,
                _ => unreachable!("the slot refuses a step with no parked turn"),
            }
        };
        let mut guard = Unwinding::new(self, CoreEnd::Error);
        let stepped = step_turn(&mut turn);
        guard.disarm();
        self.after_step(turn, stepped)
    }

    /// Put a stepped turn back, or end it: the session ends `closed` when a close was asked for
    /// meanwhile, its shutdown skipped.
    fn after_step(&self, turn: Box<Turn>, stepped: Stepped) -> Result<Next, Error> {
        let me = std::thread::current().id();
        let mut slot = self.slot();
        let (finished, host) = match stepped {
            Stepped::Event(event) => {
                // A turn a close was asked for asks its caller for nothing but its mounts'
                // answers, so the turn's hand-over reaches them as the caller serves them. A
                // tool, a gate, or a host call is answered here as a closed session does.
                if slot.with(|m| m.close_requested())
                    && !matches!(event, Event::File { .. } | Event::Output(_))
                {
                    drop(slot);
                    let mut turn = turn;
                    let mut guard = Unwinding::new(self, CoreEnd::Closed);
                    let answered = turn.host.closed_answer().map(|a| turn.host.answer(a));
                    let stepped = match answered {
                        Some(Err(e)) => Stepped::Failed(e),
                        _ => step_turn(&mut turn),
                    };
                    guard.disarm();
                    return self.after_step(turn, stepped);
                }
                slot.work = Work::Parked(turn);
                return Ok(Next::Event(event));
            }
            Stepped::Failed(e) => {
                let reason = match slot.with(|m| m.close_requested()) {
                    true => CoreEnd::Closed,
                    false => CoreEnd::Error,
                };
                drop(turn);
                slot.with(|m| m.abort_in_flight_turn(reason));
                slot.work = Work::Idle;
                return Err(e);
            }
            Stepped::Done(finished) => (finished, turn.host),
        };
        let closed = slot.with(|m| m.close_requested());
        let ((mut out, shutdown), warning) = self.machine.with_warning(|m| m.return_turn(finished));
        slot.turn_returned = true;
        slot.work = match shutdown {
            Some(_) => Work::Stopping(me),
            None => Work::Idle,
        };
        drop(slot);
        if let Some(warning) = warning {
            wasiverse_core::session::warn(warning);
        }
        if let Some(work) = shutdown {
            let (record, panicked) = self.shut_down(work);
            if let Some(panic) = panicked {
                return Err(panic.into_error());
            }
            self.machine.with(|m| {
                wasiverse_core::session::finish_in_shutdown(m.ended(), &mut out, record);
            });
        }
        if closed {
            return Err(self.ended_error());
        }
        if out.cwd_not_entered {
            // The session keeps the same words as the reason it ended.
            return Err(self.ended_error());
        }
        let run = wasiverse_core::step::RunOutput {
            termination: out.termination,
            stdout: out.stdout,
            stderr: out.stderr,
            stdout_truncated: out.stdout_truncated,
            stderr_truncated: out.stderr_truncated,
            stdout_dropped_bytes: out.stdout_dropped_bytes,
            stderr_dropped_bytes: out.stderr_dropped_bytes,
            fuel_used: out.fuel_used,
            peak_memory_bytes: out.peak_memory_bytes,
            file_record: out.file_record,
        };
        let (image, tools, kept) = (
            host.snapshot_memory_sha256(),
            host.tool_record(),
            host.kept(),
        );
        Ok(Next::Done(completed(run, image, tools, kept)))
    }

    /// Answer `event` with `callbacks` for [`Session::run`], with the turn out of the slot, so
    /// no lock is held while the caller's functions run.
    fn serve(&self, event: Event, callbacks: &Callbacks) -> Result<(), Unserved> {
        let me = std::thread::current().id();
        let mut turn = {
            let mut slot = self.slot();
            if let Some(refusal) = slot.work.refusal(Call::Answer) {
                drop(slot);
                return Err(Unserved::Answer(self.refused(refusal)));
            }
            match std::mem::replace(&mut slot.work, Work::Serving(me)) {
                Work::Parked(turn) => turn,
                _ => unreachable!("the slot refuses an answer with no parked turn"),
            }
        };
        let mut guard = Unwinding::new(self, CoreEnd::Error);
        let served = callbacks.serve(event, &mut turn.host);
        guard.disarm();
        let mut slot = self.slot();
        slot.work = Work::Parked(turn);
        served
    }

    /// Run a turn a close was asked for to its end, answering `event`, or else what the turn
    /// waits on, and each event after. The close's cancel stops the program at its next check.
    /// What the turn still asks of a mount, its hand-over of the files it holds open above all,
    /// reaches the caller's provider, so a close takes no writes the program had handed over.
    /// Nothing else of the caller's is called: a tool or a gate is answered cancelled, and a
    /// host call fails.
    fn finish_closed(&self, turn: &mut Turn, mut event: Option<Event>) -> Stepped {
        // A mount that panics here is marked, and each call to it fails from then on without
        // reaching it, so a mount that panics at one file's close leaves the rest to be let go
        // of unwritten, and the panic ends neither the close nor the process.
        loop {
            let answer = match event.take().or_else(|| turn.host.take_event()) {
                Some(Event::Output(_)) => None,
                Some(Event::File { mount, request, .. }) => Some(Answer::File(
                    self.callbacks.providers.serve_caught(&mount, request),
                )),
                Some(_) | None => turn.host.closed_answer(),
            };
            if let Some(answer) = answer
                && let Err(e) = turn.host.answer(answer)
            {
                return Stepped::Failed(e);
            }
            match step_turn(turn) {
                Stepped::Event(next) => event = Some(next),
                ended => return ended,
            }
        }
    }

    /// Answer the event the last step returned.
    pub fn answer(&self, answer: Answer) -> Result<(), Error> {
        let mut slot = self.slot();
        if let Some(refusal) = slot.work.refusal(Call::Answer) {
            drop(slot);
            return Err(self.refused(refusal));
        }
        match &mut slot.work {
            Work::Parked(turn) => turn.host.answer(answer),
            _ => unreachable!("the slot refuses an answer with no parked turn"),
        }
    }

    /// The tool calls this session's turns answered without waiting for and that have not
    /// ended, counted across its turns. A caller that answers a call [`Answer::Timeout`] or
    /// [`Answer::Cancelled`] says here when it ends.
    pub fn running_calls(&self) -> crate::tools::RunningCalls {
        self.turn_defaults.running.clone()
    }

    /// How long the caller may wait on what the last step handed out, as
    /// [`crate::Run::wait_limit`] says; `None` unless a turn is parked on an event.
    pub fn wait_limit(&self) -> Option<Duration> {
        match &self.slot().work {
            Work::Parked(turn) => turn.host.wait_limit(),
            _ => None,
        }
    }

    /// Save the live session's memory between two turns as a snapshot, for a session or a run of
    /// the same program to start from. A program whose catalog entry has no snapshots is
    /// refused by name, and so is a session with a file left open, and one that has not yet
    /// finished a turn of its own, whatever it started from.
    pub fn snapshot(&self) -> Result<Snapshot, Error> {
        let me = std::thread::current().id();
        let refused =
            program::snapshot_refusal(&self.manifest, &self.program, SnapshotUse::Snapshot);
        let work = {
            let mut slot = self.slot();
            if let Some(refusal) = slot.work.refusal(Call::Snapshot) {
                drop(slot);
                return Err(self.refused(refusal));
            }
            let ready = slot.turn_returned;
            let work = slot.with(|m| -> Result<_, Error> {
                m.check_bounds().map_err(Error::from_core)?;
                if let Some(refused) = refused {
                    return Err(refused);
                }
                if !ready {
                    return Err(no_turn_yet());
                }
                m.begin_checkpoint().map_err(Error::from_core)
            })?;
            slot.work = Work::Snapshotting(me);
            work
        };
        let mut guard = Unwinding::new(self, CoreEnd::SnapshotError);
        let ran = work.run();
        guard.disarm();
        let provenance = SnapshotProvenance {
            made_at: program::utc_now(),
            ..self.provenance.clone()
        };
        let ((made, shutdown), warning) = {
            let mut slot = self.slot();
            let ended = self
                .machine
                .with_warning(|m| m.end_checkpoint(ran, provenance));
            slot.work = match ended.0.1 {
                Some(_) => Work::Stopping(me),
                None => Work::Idle,
            };
            ended
        };
        if let Some(warning) = warning {
            wasiverse_core::session::warn(warning);
        }
        if let Some(work) = shutdown
            && let (_, Some(panic)) = self.shut_down(work)
        {
            return Err(panic.into_error());
        }
        Ok(Snapshot::of(made.map_err(Error::from_core)?))
    }

    /// End the session, running the program's own shutdown within the session's bound. During
    /// a turn's step, or the caller's function [`Session::run`] answers an event with, the turn
    /// is cancelled and the session ends `closed` once it is back, its shutdown skipped. A turn
    /// between steps whose file event the caller holds ends at the caller's next step, so the
    /// caller's mount is called only from its own thread, and the close returns at once. Any
    /// other turn between steps ends here. A session dropped ends its turn at the drop, as
    /// [`Session::abandon`] does. During a
    /// snapshot the close is done at its end. This waits
    /// for a step, a snapshot, or a shutdown under way on another thread; from the thread doing
    /// it, the caller's own code, it records the close and returns, as
    /// [`Session::request_close`] does. The shutdown calls no tool, gate, or host function of the
    /// caller's, since a close may come at a drop or at the process's exit.
    pub fn close(&self) {
        self.close_and(Some(Duration::MAX), Closer::Other);
    }

    /// Close the session as [`Session::close`] does, but never wait for another thread: a step,
    /// a snapshot, or a shutdown under way ends the session when it is done. An open session's
    /// shutdown runs here.
    pub fn request_close(&self) {
        self.close_and(None, Closer::Other);
    }

    /// Give up the event the last step handed this thread, which it will never answer, and end
    /// the session with it. A caller that steps a turn by hand calls this when it leaves while it
    /// holds an event, a file call above all, that it will not answer: an error of its own, an
    /// interrupt, or a timeout. [`Session::run`] calls it when serving an event fails. A turn's
    /// event is always either answered or abandoned by the thread that holds it, and no path
    /// leaves it neither. Only the thread that holds the event may call this: from any other,
    /// the event's answer and the abandon's closes could reach a mount at once.
    ///
    /// The event is answered as a closed session answers it, and a program still running is
    /// stopped. An abandon keeps what was fully handed over before it and throws away the rest:
    /// what a mount answered before is the mount's, and every file still open, the one whose
    /// call was given up among them, is closed with no commit, even one whose close was the call
    /// given up. Nothing more is written or synced, and the program's shutdown does not run. The
    /// session ends `closed`, or as the program's own exit or quit when it had made one. Each of
    /// those closes is made here, on this thread, through the session's own mounts, and a close
    /// that fails is passed over for the next.
    ///
    /// With no turn between steps, nothing is held, and this is [`Session::request_close`]: an
    /// open session is closed here, its shutdown run, and a step, a snapshot, or a shutdown under
    /// way on another thread ends the session when it is done. It never waits.
    ///
    /// [`Session::close`] differs while the caller holds a file event: it leaves the turn to the
    /// caller, whose answer is used and whose next step ends the turn with its writes handed
    /// over, and it waits for work under way on another thread. A drop of the session during a
    /// turn is an abandon; a drop between turns is a close.
    ///
    /// ```no_run
    /// use wasiverse::{Next, SessionOptions, TurnOptions, Wasiverse};
    ///
    /// let wv = Wasiverse::new()?;
    /// let session = wv.open_session("python", SessionOptions::default())?;
    /// session.start("print('hi')", TurnOptions::default())?;
    /// if let Next::Event(_event) = session.step()? {
    ///     // The caller leaves without an answer, here at once.
    ///     session.abandon();
    /// }
    /// assert!(session.ended_reason().is_some());
    /// # Ok::<(), wasiverse::Error>(())
    /// ```
    pub fn abandon(&self) {
        self.close_and(None, Closer::Holder);
    }

    /// End the session for a caller that left its turn at a moment it did not choose: a cancel
    /// or an interrupt that landed while the turn was under way. While the turn is under way
    /// this is [`Session::abandon`]. Once the turn has ended, the caller never took its result,
    /// so the session ends `closed` with its shutdown skipped, and each file still open on a
    /// mount the caller serves is closed with no commit, here, on this thread.
    pub(crate) fn leave(&self) {
        self.close_and(None, Closer::Leaver);
    }

    /// Close the session as [`Session::close`] does, but wait for another thread's work no
    /// longer than `longest`, and give what the shutdown, if this call ran it, did on the mounts.
    pub(crate) fn close_recorded(&self, longest: Duration) -> FileRecord {
        self.close_and(Some(longest), Closer::Other)
    }

    /// Close the session for `closer`. A step, a snapshot, or a shutdown under way on another
    /// thread is waited for as long as `wait` says, or not at all. The answer is the record of
    /// the shutdown this call ran, or an empty one when it ran none.
    fn close_and(&self, wait: Option<Duration>, closer: Closer) -> FileRecord {
        let me = std::thread::current().id();
        let mut slot = self.slot();
        let worker = match &slot.work {
            Work::Idle => {
                let closing = slot.with(|m| match closer {
                    Closer::Leaver => m.begin_leave(),
                    Closer::Other | Closer::Holder | Closer::Failed => m.begin_close(),
                });
                let Closing::Shutdown(work) = closing else {
                    return FileRecord::default();
                };
                slot.work = Work::Stopping(me);
                drop(slot);
                return match self.shut_down(work) {
                    (record, None) => record,
                    // A close gives no error, so the panic goes on from here, with the session
                    // ended and no file left open.
                    (_, Some(panic)) => panic.resume(),
                };
            }
            Work::Parked(turn) if closer == Closer::Other && turn.host.holds_file_event() => {
                // The caller holds the turn's file event and may be inside its mount for it.
                // The close is recorded: the caller's answer is used, and its next step ends
                // the turn on its own thread, so a mount is never called from two at once.
                slot.with(|m| {
                    let _ = m.begin_close();
                });
                return FileRecord::default();
            }
            Work::Parked(_) => {
                // The turn waits on the caller's tool, gate, or host function, or on nothing,
                // or the thread that holds its event gives it up. This thread answers it as a
                // closed session does and runs the turn to its end. At a close the mounts get
                // the turn's hand-over; when the holder gives the turn up they get only the
                // closes that keep nothing, by the engine's rule for an abandon.
                slot.with(|m| {
                    let _ = match closer {
                        Closer::Other => m.begin_close(),
                        Closer::Holder | Closer::Leaver => m.begin_abandon(),
                        Closer::Failed => m.begin_fail(),
                    };
                });
                let Work::Parked(mut turn) = std::mem::replace(&mut slot.work, Work::Stepping(me))
                else {
                    unreachable!("the slot held a parked turn");
                };
                drop(slot);
                let mut guard = Unwinding::new(self, CoreEnd::Closed);
                let stepped = self.finish_closed(&mut turn, None);
                guard.disarm();
                let _ = self.after_step(turn, stepped);
                return FileRecord::default();
            }
            work => work.worker(),
        };
        slot.with(|m| {
            let _ = m.begin_close();
        });
        drop(slot);
        if let Some(longest) = wait
            && worker != Some(me)
        {
            let _ = self.machine.wait_ended(longest);
        }
        FileRecord::default()
    }

    /// Run the shutdown `work` with no lock held, then end the session. The slot names this
    /// thread as the one stopping it. Every shutdown, a close's and a quit's alike, is answered
    /// by [`Session::shutdown_host`]. A mount that panics in it stops the program there, and
    /// each file still open is closed with no commit, on the mounts that did not panic. The
    /// first panic comes back beside what the shutdown did on the mounts.
    fn shut_down(&self, work: ShutdownWork) -> (FileRecord, Option<MountPanic>) {
        let stop = work.cancel_handle();
        let (mut host, callbacks) = self.shutdown_host();
        let mut panicked = None;
        let mut done = work.run(&mut |seq, request| {
            let (reply, panic) = host.reply_now(seq, request, &callbacks);
            if let Some(panic) = panic {
                stop.give_up(false);
                panicked.get_or_insert(panic);
            }
            reply
        });
        let record = std::mem::take(&mut done.record);
        let mut slot = self.slot();
        slot.with(|m| m.end_shutdown(done));
        slot.work = Work::Idle;
        drop(slot);
        (record, panicked)
    }

    /// The host a shutdown runs with. A close may come at a drop, at the process's exit, or on
    /// another thread, at a time the caller did not choose. So a shutdown runs no tool, gate, or
    /// host function of the caller's. A tool call is answered `denied`, and a host call fails as
    /// a host that could not answer. The program's writes still reach the caller's mounts.
    fn shutdown_host(&self) -> (HostSide, Callbacks) {
        let defaults = &self.turn_defaults;
        let setup = HostSetup {
            providers: self.callbacks.providers.clone(),
            tools: defaults.tool_host(false),
            results: defaults.result_host(defaults.max_output_bytes),
            shutting_down: true,
            ..HostSetup::default()
        };
        let callbacks = Callbacks {
            providers: self.callbacks.providers.clone(),
            ..Callbacks::default()
        };
        (HostSide::new(setup, None), callbacks)
    }
}

/// How a step came out, with no lock held.
enum Stepped {
    Event(Event),
    Done(TurnStepFinished),
    Failed(Error),
}

/// Run `turn` to its next event or its end.
fn step_turn(turn: &mut Turn) -> Stepped {
    let Turn { machine, host } = turn;
    loop {
        let reply = match host.take_reply() {
            Ok(reply) => reply,
            Err(e) => return Stepped::Failed(e),
        };
        if let Some(cap) = host.take_door_cap() {
            machine.set_max_host_request_bytes(Some(cap));
        }
        match machine.step(reply) {
            Ok(TurnStep::NeedsHost {
                seq,
                request,
                stdout_bytes_written,
                stderr_bytes_written,
            }) => {
                host.written(stdout_bytes_written, stderr_bytes_written);
                if let Some(event) = host.on_request(seq, request) {
                    return Stepped::Event(event);
                }
            }
            Ok(TurnStep::Yielded) => {}
            Ok(TurnStep::Done(finished)) => return Stepped::Done(finished),
            Err(e) => return Stepped::Failed(Error::from_core(e)),
        }
    }
}

/// The refusal of a snapshot before the session's first turn has returned.
fn no_turn_yet() -> Error {
    Error::SnapshotFailed {
        reason: "no turn".to_string(),
        message: "a snapshot needs a turn that returned: run a turn first".to_string(),
        completed: None,
    }
}

/// Who closes a session. A close from any other thread leaves a turn whose file event the
/// caller holds to the caller, who may be inside its mount for it. The holder of the event,
/// giving it up, abandons the turn and ends it itself; so does a drop, which leaves no thread
/// to hold it. A caller that leaves is the holder, whose turn may also have just ended before
/// it could take the turn's result: then the session ends with no shutdown, since that would
/// write after the caller left.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Closer {
    Other,
    Holder,
    Leaver,
    /// The holder, whose own code failed as it answered the event: the session ends `error`.
    Failed,
}

/// Ends the session as `reason` if a step, a serve, or a snapshot unwinds with its work out of
/// the slot, so the slot is free and a close that waits is told.
struct Unwinding<'a> {
    session: &'a Session,
    reason: CoreEnd,
    armed: bool,
}

impl<'a> Unwinding<'a> {
    fn new(session: &'a Session, reason: CoreEnd) -> Self {
        Self {
            session,
            reason,
            armed: true,
        }
    }

    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for Unwinding<'_> {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        let mut slot = self.session.slot();
        let reason = self.reason.clone();
        slot.with(|m| m.abort_in_flight_turn(reason));
        slot.work = Work::Idle;
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        if std::thread::panicking() {
            // A panic unwinds through the caller, perhaps from a mount the caller serves by
            // hand. No mount is called while it unwinds, since a second panic there would end
            // the process. The session ends `error` with its shutdown skipped, as a panic in a
            // mount `run` serves ends it, and what it held is let go of unwritten.
            let mut slot = self.slot();
            if slot.with(|m| m.ended().is_none()) {
                slot.with(|m| m.abort_in_flight_turn(CoreEnd::Error));
            }
            slot.work = Work::Idle;
            return;
        }
        // No other thread holds the session now, so nothing is in flight to wait for.
        if self.machine.with(|m| m.ended().is_none()) {
            self.close_and(None, Closer::Holder);
        }
    }
}

/// Run `code` in a new session of `name` and keep its memory as a snapshot.
pub(crate) fn make_snapshot(
    wv: &crate::Wasiverse,
    name: &str,
    code: &str,
    opts: SessionOptions,
) -> Result<Snapshot, Error> {
    let entry = refuse(wv, lower::Target::Snapshot(name, Some(code)), &opts)?;
    if entry.name != "python" {
        return snapshot_after_a_turn(wv, name, code, opts);
    }
    let engine = wv.engine_for(&opts.determinism)?;
    let mut opened = lower_session(wv, opts)?;
    let prepared = program::prepare_session_judged(
        engine,
        wv.store(),
        name,
        &opened.grants,
        &opened.judge,
        &mut opened.cfg,
        opened.start.as_ref(),
        opened.writable_home,
        FileCheck::Whole,
    )?;
    let provenance = SnapshotProvenance {
        made_at: program::utc_now(),
        ..prepared.provenance
    };
    let _guard = prepared.program.grant_guard;
    let (pre, cfg) = (prepared.program.pre, opened.cfg);
    let made = Direct::caught(&opened.callbacks, |host| {
        engine.prepare_snapshot(pre, cfg, code, provenance, |seq, request| {
            host.reply(seq, request)
        })
    })?;
    drop(opened.scratch);
    Ok(Snapshot::of(made))
}

/// A program with no start step of its own for snapshots runs `code` as a session's first turn,
/// and the session is saved after it. Code that exits with a failure or traps is refused, as the
/// start step's would be.
fn snapshot_after_a_turn(
    wv: &crate::Wasiverse,
    name: &str,
    code: &str,
    opts: SessionOptions,
) -> Result<Snapshot, Error> {
    let session = Session::open(wv, name, opts, FileCheck::Whole)?;
    let done = session.run(code, TurnOptions::default())?;
    let failed = |reason: &str, message: String| Error::SnapshotFailed {
        reason: reason.to_string(),
        message,
        completed: Some(Box::new(crate::error::SnapshotOutput {
            stdout: done.stdout.clone(),
            stderr: done.stderr.clone(),
            exit_code: done.exit_code,
            stopped: done.stopped.clone(),
        })),
    };
    if let Some(trap) = &done.stopped {
        return Err(failed("stopped", format!("the code was stopped: {trap}")));
    }
    if let Some(rc) = done.exit_code.filter(|rc| *rc != 0) {
        let detail = String::from_utf8_lossy(&done.stderr);
        let last = detail.lines().rev().find(|l| !l.trim().is_empty());
        let message = match last {
            Some(line) => format!("the code exited with status {rc}: {}", line.trim()),
            None => format!("the code exited with status {rc}"),
        };
        return Err(failed("exit", message));
    }
    // The session's memory is kept, and the snapshot is still one made from this code. It says
    // so as Python's does.
    session.snapshot().map(|made| made.made_from_code(code))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Every column of the table but a parked turn's, which needs a program and is held by the
    /// session checks: a turn, a step, an answer, and a snapshot, in the order of `CALLS`.
    #[test]
    fn the_slot_answers_each_call_as_the_table_says() {
        const CALLS: [Call; 4] = [Call::Turn, Call::Step, Call::Answer, Call::Snapshot];
        let me = std::thread::current().id();
        let busy = |m| Some(Refusal::Busy(m));
        let rows = [
            (
                Work::Idle,
                [None, Some(Refusal::NoTurn), Some(Refusal::NoTurn), None],
            ),
            (
                Work::Stepping(me),
                [
                    busy(TURN_RUNNING),
                    busy(STEP_IN_FLIGHT),
                    busy(STEP_IN_FLIGHT),
                    busy(TURN_RUNNING),
                ],
            ),
            (
                Work::Serving(me),
                [
                    busy(TURN_RUNNING),
                    busy(STEP_IN_FLIGHT),
                    busy(STEP_IN_FLIGHT),
                    busy(TURN_RUNNING),
                ],
            ),
            (
                Work::Snapshotting(me),
                [
                    busy(SNAPSHOT_MAKING),
                    Some(Refusal::Invalid(NO_TURN)),
                    Some(Refusal::Invalid(NO_TURN)),
                    busy(SNAPSHOT_MAKING),
                ],
            ),
            (
                Work::Stopping(me),
                [
                    Some(Refusal::Ended),
                    Some(Refusal::Ended),
                    Some(Refusal::Ended),
                    Some(Refusal::Ended),
                ],
            ),
        ];
        for (work, answers) in rows {
            for (call, answer) in CALLS.into_iter().zip(answers) {
                assert_eq!(work.refusal(call), answer, "{call:?}");
            }
            assert_eq!(work.worker(), (!matches!(work, Work::Idle)).then_some(me));
        }
    }

    /// A session's options hold a minute for each turn and ten minutes for a snapshot unless
    /// the caller names another, and `None` is no limit, as on a run: a session opened with
    /// `timeout = None` gives the engine no time limit, not the minute it gives by default.
    #[test]
    fn a_session_opened_with_no_timeout_has_none_and_one_left_alone_a_minute() {
        let store = tempfile::TempDir::new().unwrap();
        let wv = crate::Wasiverse::with_options(crate::WasiverseOptions {
            store: Some(store.path().to_path_buf()),
            cache: crate::Cache::Off,
            ..crate::WasiverseOptions::default()
        })
        .unwrap();
        let minute = Duration::from_secs(60);
        let defaults = SessionOptions::default();
        assert_eq!(defaults.timeout, Some(minute));
        assert_eq!(defaults.snapshot_timeout, Some(Duration::from_secs(600)));
        let held = |timeout| {
            let opts = SessionOptions {
                timeout,
                ..SessionOptions::default()
            };
            let opened = lower_session(&wv, opts).unwrap();
            (opened.turn_defaults.deadline, opened.cfg.default_deadline)
        };
        assert_eq!(held(None), (None, None));
        assert_eq!(held(Some(minute)), (Some(minute), Some(minute)));
        let short = Duration::from_secs(5);
        assert_eq!(held(Some(short)), (Some(short), Some(short)));
    }
}

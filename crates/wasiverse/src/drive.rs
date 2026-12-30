#![forbid(unsafe_code)]
//! Wasiverse's loop. The engine stops a program at each request it cannot answer alone; the
//! `Wasiverse` answers what it can (sleeps within the timeout, collected output, memory and zip
//! mounts, the clocks and random bytes its determinism settings fix) and hands the caller only
//! what needs the caller's code, as an [`Event`].
//!
//! A run can be stepped by hand: [`Run::step`] runs the program until the next event or its end,
//! and [`Run::answer`] gives the answer to the event that needs one. Nothing is borrowed, so a
//! binding may step on one thread and answer on another. [`Run::finish`] answers each event from
//! the callbacks the options hold, which is what a blocking run does.

use crate::error::Error;
use crate::front_door::Completed;
use crate::lower::{MountPanic, ProviderTable};
use crate::options::{
    CancelHandle, OnHostCall, OnOutput, OutputChunk, OutputStream, invalid, invalid_state,
};
use crate::private_root::Scratch;
use crate::read_ahead::ReadAhead;
use crate::results::{Kept, ResultHost, Routed};
use crate::tools::{
    Bound, Gate, Ran, RunningCalls, Step as ToolStep, ToolCall, ToolHost, ToolRecord, Value,
};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use wasiverse_core::error::Termination;
use wasiverse_core::grants::ActiveGrantGuard;
use wasiverse_core::process::process;
use wasiverse_core::step::{
    CancelHandle as EngineCancel, HostReply, HostRequest, RunOutput, Step, StepMachine,
    sleep_bounded,
};
use wasiverse_wasi_p1::path::check_host_name_parts;
use wasiverse_wasi_p1::{Errno, FsError, FsReply, FsRequest};

/// Something the program asked for that the caller's code answers. A `match` on it keeps a
/// wildcard arm.
#[derive(Debug)]
#[non_exhaustive]
pub enum Event {
    /// The program sent a raw request. Answer with [`Answer::HostCall`], or with
    /// [`Answer::Timeout`] when the caller stopped waiting for its own code at the end of the
    /// time it has.
    #[non_exhaustive]
    HostCall { request: Vec<u8> },
    /// A tool call that passed its checks waits for the gate. Answer with [`Answer::Gate`].
    #[non_exhaustive]
    Gate { call: ToolCall },
    /// A tool call the gate allowed, or that has no gate, waits for its tool. Answer with
    /// [`Answer::Tool`], or with [`Answer::Timeout`] or [`Answer::Cancelled`] when the caller
    /// stopped waiting for it.
    #[non_exhaustive]
    Tool { call: ToolCall },
    /// A file operation under a mount the caller serves, by the mount's `sandbox_path`. Answer
    /// with [`Answer::File`], or with [`Answer::Timeout`] when the caller stopped waiting for its
    /// mount at the end of the time it has. A panic that unwinds out of the caller's code while
    /// it holds this event unanswered marks the mount: no call reaches that mount again.
    #[non_exhaustive]
    File {
        mount: String,
        request: FsRequest,
        #[doc(hidden)]
        held: HeldCall,
    },
    /// Output as it was written, when the options ask for it with `on_output`. It needs no answer.
    Output(OutputChunk),
    /// The program sleeps for so long. Only [`crate::internal`] asks for it. Answer with
    /// [`Answer::Slept`]. An answer that comes early is waited out by the next step.
    #[doc(hidden)]
    #[non_exhaustive]
    Sleep { duration: Duration },
}

/// The shortest sleep that is handed out. A shorter one takes less time than a caller's event
/// loop does to come back to it.
const SHORTEST_HANDED_OUT: Duration = Duration::from_millis(1);

/// The guard of a file event the caller holds. Dropped while a panic unwinds, with the event
/// still unanswered, it marks the event's mount, so a caller that catches the panic and keeps
/// the session never calls that mount again through it.
pub struct HeldCall {
    providers: ProviderTable,
    mount: String,
    answered: Arc<AtomicBool>,
}

impl std::fmt::Debug for HeldCall {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("HeldCall")
    }
}

impl Drop for HeldCall {
    fn drop(&mut self) {
        if std::thread::panicking() && !self.answered.load(Ordering::Acquire) {
            self.providers.mark_panicked(&self.mount);
        }
    }
}

/// The caller's answer to an [`Event`].
#[derive(Debug)]
#[non_exhaustive]
pub enum Answer {
    /// The bytes the program reads back, or `None` to tell it the host failed.
    HostCall(Option<Vec<u8>>),
    /// The result of a file operation.
    File(Result<FsReply, FsError>),
    /// The gate's verdict: `Ok(true)` allows the call, `Ok(false)` refuses it, and
    /// [`Error::ToolDenied`] or [`Error::ToolError`] refuses it with that message.
    Gate(Result<bool, Error>),
    /// The tool's result. [`Error::ToolError`] fails with its message, [`Error::ToolDenied`]
    /// refuses with it, and any other error answers "(internal error)".
    Tool(Result<Value, Error>),
    /// The call ran out of time: answered `timeout`, at the run's timeout when that has passed,
    /// else after the tool's own limit. A file operation and a raw request have no limit but the
    /// run's, so the run or the turn is stopped there, `timeout`.
    Timeout,
    /// The call was cancelled: answered `cancelled`.
    Cancelled,
    /// The call, ended by the caller with an outcome of its own: `kind`, one of the protocol's
    /// kinds of failure, the message the program reads, the fault the record keeps, and whether
    /// the tool was left running. A binding that runs the gate and the tool in its own language
    /// answers so, to keep its own words.
    Ended {
        kind: String,
        message: String,
        fault: Option<String>,
        abandoned: bool,
    },
    /// The time of an [`Event::Sleep`] has passed, or the program was stopped.
    #[doc(hidden)]
    Slept,
}

/// The kinds of failure a caller may end a call with: the protocol's own.
const ENDED_KINDS: [&str; 9] = [
    "tool_error",
    "denied",
    "timeout",
    "cancelled",
    "invalid_arguments",
    "unknown_tool",
    "too_large",
    "budget_exceeded",
    "protocol",
];

/// What a step came to: an event for the caller, or the end.
// A run ends once, so the end's size costs nothing a box would save.
#[allow(clippy::large_enum_variant)]
#[derive(Debug)]
pub enum Next {
    Event(Event),
    Done(Completed),
}

/// The callbacks a blocking run answers events with.
#[derive(Clone, Default)]
pub(crate) struct Callbacks {
    pub(crate) host: Option<OnHostCall>,
    pub(crate) on_output: Option<OnOutput>,
    pub(crate) providers: ProviderTable,
    pub(crate) gate: Option<Gate>,
    /// Set once `on_output` panics: no more output is delivered.
    pub(crate) output_failed: Arc<AtomicBool>,
}

impl Callbacks {
    /// Answer `event` from the callbacks: a tool by running it within the run's bounds. A mount
    /// that panics leaves its event unanswered, for the caller to give up.
    pub(crate) fn serve(&self, event: Event, host: &mut HostSide) -> Result<(), Unserved> {
        let answer = match event {
            Event::Output(chunk) => {
                self.deliver(&chunk);
                return Ok(());
            }
            Event::HostCall { request } => {
                Answer::HostCall(self.host.as_ref().and_then(|h| (h.0)(&request)))
            }
            Event::File { mount, request, .. } => Answer::File(
                self.providers
                    .serve(&mount, request)
                    .map_err(Unserved::Mount)?,
            ),
            Event::Gate { call } => match &self.gate {
                Some(gate) => return host.run_gate(&call, gate).map_err(Unserved::Answer),
                None => Answer::Gate(Ok(true)),
            },
            Event::Tool { call } => return host.run_tool(&call).map_err(Unserved::Answer),
            // The next step waits for what is left of it.
            Event::Sleep { .. } => Answer::Slept,
        };
        host.answer(answer).map_err(Unserved::Answer)
    }

    /// Hand `chunk` to `on_output`. A callback that panics gets no more output, and the run goes
    /// on.
    fn deliver(&self, chunk: &OutputChunk) {
        let Some(cb) = &self.on_output else {
            return;
        };
        if self.output_failed.load(Ordering::Acquire) {
            return;
        }
        let call = std::panic::AssertUnwindSafe(|| (cb.0)(chunk));
        if std::panic::catch_unwind(call).is_err() {
            self.output_failed.store(true, Ordering::Release);
        }
    }
}

/// Why an event the callbacks were asked to answer was not.
pub(crate) enum Unserved {
    /// The mount it was for panicked.
    Mount(MountPanic),
    /// The answer was refused.
    Answer(Error),
}

impl Unserved {
    /// The error the caller gets, once what the event left open is let go of.
    pub(crate) fn into_error(self) -> Error {
        match self {
            Self::Mount(panic) => panic.into_error(),
            Self::Answer(e) => e,
        }
    }
}

/// Which answer an event waits for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Waiting {
    Raw,
    File,
    Gate,
    Tool,
    Sleep,
}

/// Output delivered as it is written, cut at the stream's byte limit as the collected output is.
struct Relay {
    cap: Option<usize>,
    written: [usize; 2],
    cut: [bool; 2],
}

impl Relay {
    fn chunk(&mut self, stream: OutputStream, data: Vec<u8>) -> Option<OutputChunk> {
        let i = usize::from(stream == OutputStream::Stderr);
        let before = self.written[i];
        let after = before.saturating_add(data.len());
        self.written[i] = after;
        let Some(cap) = self.cap else {
            return (!data.is_empty()).then_some(OutputChunk {
                stream,
                data,
                truncated: false,
            });
        };
        let room = cap.saturating_sub(before);
        let cut = after > cap && !self.cut[i];
        if room == 0 && !cut {
            return None;
        }
        self.cut[i] |= cut;
        let mut data = data;
        data.truncate(room);
        Some(OutputChunk {
            stream,
            data,
            truncated: cut,
        })
    }
}

/// The part of the loop a run and a session's turn share: answering what wasiverse can,
/// and keeping the one event that waits for the caller.
pub(crate) struct HostSide {
    deadline_at: Option<Instant>,
    /// How long the program may run from its first step, until that step.
    time_limit: Option<Duration>,
    engine_cancel: Option<EngineCancel>,
    providers: ProviderTable,
    relay: Option<Relay>,
    waiting: Option<(u64, Waiting)>,
    reply: Option<HostReply>,
    snapshot_memory_sha256: Option<String>,
    cancel: Option<(CancelHandle, u64)>,
    tools: Option<ToolHost>,
    /// Python's display frames, when results are on.
    results: Option<ResultHost>,
    /// An event to hand out before the program runs on: a tool the gate allowed.
    next_event: Option<Event>,
    /// Whether the caller waits for the program's sleeps, so that no thread does.
    hands_out_sleeps: bool,
    /// When the program is to wake from the sleep handed out last.
    wakes_at: Option<Instant>,
    /// The door's new pre-copy cap, for the engine, once the tool limit moved it.
    door_cap: Option<usize>,
    running: RunningCalls,
    /// When the call that waits was handed out. Its gate and its tool share the tool's time
    /// limit, counted from here.
    call_started: Option<Instant>,
    /// The program's shutdown runs, and every tool call and host call is refused here.
    shutting_down: bool,
    /// Whether the file event the caller holds was answered, shared with its guard.
    held: Option<Arc<AtomicBool>>,
    ahead: ReadAhead,
}

/// What a [`HostSide`] starts from.
#[derive(Default)]
pub(crate) struct HostSetup {
    /// When the program is stopped, whenever its first step comes.
    pub(crate) deadline_at: Option<Instant>,
    /// How long it may run from its first step.
    pub(crate) time_limit: Option<Duration>,
    pub(crate) providers: ProviderTable,
    pub(crate) stream_cap: Option<Option<usize>>,
    pub(crate) snapshot_memory_sha256: Option<String>,
    pub(crate) cancel: Option<CancelHandle>,
    pub(crate) tools: Option<ToolHost>,
    pub(crate) results: Option<ResultHost>,
    /// The tool calls left running, counted across a session's turns.
    pub(crate) running: RunningCalls,
    /// The host answers a session's shutdown. A close may come at a drop or at the process's
    /// exit, at a time and on a thread the caller did not choose. So no tool, gate, or host
    /// function of the caller's runs then, and each such call is refused. A file call still
    /// reaches the caller's mount.
    pub(crate) shutting_down: bool,
}

impl HostSide {
    /// The loop's host side; with no `engine_cancel`, a sleep is answered at once.
    pub(crate) fn new(setup: HostSetup, engine_cancel: Option<EngineCancel>) -> Self {
        let cancel = match (setup.cancel, &engine_cancel) {
            (Some(c), Some(engine)) => {
                let id = c.attach(engine.clone());
                Some((c, id))
            }
            _ => None,
        };
        Self {
            deadline_at: setup.deadline_at,
            time_limit: setup.time_limit,
            engine_cancel,
            providers: setup.providers,
            relay: setup.stream_cap.map(|cap| Relay {
                cap,
                written: [0; 2],
                cut: [false; 2],
            }),
            waiting: None,
            reply: None,
            snapshot_memory_sha256: setup.snapshot_memory_sha256,
            cancel,
            tools: setup.tools,
            results: setup.results,
            next_event: None,
            hands_out_sleeps: false,
            wakes_at: None,
            door_cap: None,
            running: setup.running,
            call_started: None,
            shutting_down: setup.shutting_down,
            held: None,
            ahead: ReadAhead::default(),
        }
    }

    /// The record of the tool frames, when the run serves tools.
    pub(crate) fn tool_record(&self) -> Option<ToolRecord> {
        self.tools.as_ref().map(ToolHost::record)
    }

    /// The displays kept, when results are on.
    pub(crate) fn kept(&self) -> Option<Kept> {
        self.results.as_ref().map(ResultHost::kept)
    }

    /// The bytes each output stream has written, which a display sent next follows.
    pub(crate) fn written(&mut self, stdout: u64, stderr: u64) {
        if let Some(r) = self.results.as_mut() {
            r.written(stdout, stderr);
        }
    }

    /// The door's cap once the displays moved it, which outranks the tools' while results
    /// share the door.
    fn results_cap(&mut self) {
        let tool_cap = self.tools.as_ref().map(ToolHost::pre_copy_cap);
        if let Some(cap) = self.results.as_ref().and_then(|r| r.pre_copy_cap(tool_cap)) {
            self.door_cap = Some(cap);
        }
    }

    /// The event the last answer made, handed out before the program runs on.
    pub(crate) fn take_event(&mut self) -> Option<Event> {
        self.next_event.take()
    }

    /// The door's new pre-copy cap, once the tool limit moved it.
    pub(crate) fn take_door_cap(&mut self) -> Option<usize> {
        self.door_cap.take()
    }

    fn bound(&self) -> Bound {
        Bound {
            deadline_at: self.deadline_at,
            cancel: self.engine_cancel.clone(),
            running: self.running.clone(),
        }
    }

    /// The calls this run or session left running.
    pub(crate) fn running_calls(&self) -> RunningCalls {
        self.running.clone()
    }

    /// How long the caller may wait on the gate or the tool it was handed; `None` when nothing
    /// bounds it.
    pub(crate) fn wait_limit(&self) -> Option<Duration> {
        let tool = match (self.waiting, &self.next_event) {
            (Some((_, Waiting::Gate | Waiting::Tool)), _) | (_, Some(Event::Tool { .. })) => {
                self.tool_time_left()
            }
            _ => None,
        };
        self.bound().wait_limit(tool)
    }

    /// What is left of the waiting call's tool limit, counted from the call's start, so that its
    /// gate and its tool share one limit; `None` when the tool has no limit.
    fn tool_time_left(&self) -> Option<Duration> {
        let limit = self.tools.as_ref().and_then(ToolHost::waiting_limit)?;
        let spent = self.call_started.map_or(Duration::ZERO, |s| s.elapsed());
        Some(limit.saturating_sub(spent))
    }

    /// Answer the tool call that waits by running it within the run's bounds.
    pub(crate) fn run_tool(&mut self, call: &ToolCall) -> Result<(), Error> {
        let (Some((_, Waiting::Tool)), Some(_)) = (self.waiting, self.tools.as_ref()) else {
            return Err(invalid_state("no tool call waits for an answer"));
        };
        let work = call.clone();
        let (limit, from) = (call.tool.timeout(), self.call_started);
        let ran = self
            .bound()
            .run(call.tool.name(), limit, from, move || work.run());
        match ran {
            Ran::Done(result) => self.answer(Answer::Tool(result)),
            Ran::Interrupted { kind, message } => self.bound_ended(kind, message),
        }
    }

    /// Ask `gate` about the call that waits, within the run's timeout and cancel and the
    /// tool's own time limit, which the gate and the tool share.
    pub(crate) fn run_gate(&mut self, call: &ToolCall, gate: &Gate) -> Result<(), Error> {
        let (gate, work) = (gate.clone(), call.clone());
        let (limit, from) = (call.tool.timeout(), self.call_started);
        let ran = self
            .bound()
            .run(call.tool.name(), limit, from, move || (gate.0)(&work));
        match ran {
            Ran::Done(verdict) => self.answer(Answer::Gate(verdict)),
            Ran::Interrupted { kind, message } => self.bound_ended(kind, message),
        }
    }

    /// The call that waits, answered when its bound passed and left running.
    fn bound_ended(&mut self, kind: &str, message: String) -> Result<(), Error> {
        let (Some((seq, Waiting::Gate | Waiting::Tool)), Some(tools)) =
            (self.waiting, self.tools.as_mut())
        else {
            return Err(invalid_state("no tool call waits for an answer"));
        };
        let response = tools.interrupted(kind, message, true);
        self.waiting = None;
        self.reply = Some(HostReply::ToolCall {
            seq,
            response: Some(response),
        });
        Ok(())
    }

    /// The answer to a call that may not start now, or the event that hands it out.
    fn admitted(
        &mut self,
        seq: u64,
        call: ToolCall,
        gate: bool,
    ) -> (Option<HostReply>, Option<Event>) {
        if let (Some((kind, message)), Some(tools)) =
            (self.refusal(call.tool.name()), self.tools.as_mut())
        {
            let response = Some(tools.interrupted(kind, message, false));
            self.waiting = None;
            return (Some(HostReply::ToolCall { seq, response }), None);
        }
        if gate {
            self.waiting = Some((seq, Waiting::Gate));
            (None, Some(Event::Gate { call }))
        } else {
            self.waiting = Some((seq, Waiting::Tool));
            (None, Some(Event::Tool { call }))
        }
    }

    /// Why a call of the tool `name` may not start now: the kind and message it is answered with.
    fn refusal(&self, name: &str) -> Option<(&'static str, String)> {
        if self.shutting_down {
            let why = "a session that is closing calls no tool";
            return Some(("denied", format!("{name} was not called: {why}")));
        }
        self.bound().refusal(name)
    }

    /// A tool frame's step: the reply now, or the event the caller answers.
    fn tool_step(&mut self, seq: u64, step: ToolStep) -> (Option<HostReply>, Option<Event>) {
        match (&self.tools, &self.results) {
            (Some(tools), None) => self.door_cap = Some(tools.pre_copy_cap()),
            _ => self.results_cap(),
        }
        match step {
            ToolStep::Answer(response) => (
                Some(HostReply::ToolCall {
                    seq,
                    response: Some(response),
                }),
                None,
            ),
            ToolStep::Gate(call) => {
                self.call_started = Some(Instant::now());
                self.admitted(seq, call, true)
            }
            ToolStep::Tool(call) => {
                self.call_started = Some(Instant::now());
                self.admitted(seq, call, false)
            }
        }
    }

    pub(crate) fn engine_cancel(&self) -> Option<&EngineCancel> {
        self.engine_cancel.as_ref()
    }

    pub(crate) fn snapshot_memory_sha256(&self) -> Option<String> {
        self.snapshot_memory_sha256.clone()
    }

    /// Whether the caller holds a file event it has yet to answer: it may be inside its mount
    /// for it now.
    pub(crate) fn holds_file_event(&self) -> bool {
        matches!(self.waiting, Some((_, Waiting::File))) && self.next_event.is_none()
    }

    /// The answer a closed session gives the event that waits now, if one waits: a host call
    /// fails, a file operation is cancelled, and a gate or a tool is answered cancelled.
    pub(crate) fn closed_answer(&self) -> Option<Answer> {
        Some(match self.waiting?.1 {
            Waiting::Raw => Answer::HostCall(None),
            Waiting::File => Answer::File(Err(FsError::errno(Errno::Canceled))),
            Waiting::Gate | Waiting::Tool => Answer::Cancelled,
            Waiting::Sleep => Answer::Slept,
        })
    }

    /// Whether the steps from here on hand out the program's sleeps.
    pub(crate) fn hand_out_sleeps(&mut self, hands_out: bool) {
        self.hands_out_sleeps = hands_out;
    }

    /// The reply the engine resumes with. A step while an event waits for its answer is refused.
    pub(crate) fn take_reply(&mut self) -> Result<Option<HostReply>, Error> {
        self.ready_to_step()?;
        // A timer may fire a little early, and the program would then wake with time left.
        if let (Some(at), Some(cancel)) = (self.wakes_at.take(), &self.engine_cancel) {
            let left = at.saturating_duration_since(Instant::now());
            sleep_bounded(u64::try_from(left.as_nanos()).unwrap_or(u64::MAX), cancel);
        }
        Ok(self.reply.take())
    }

    /// A step begins. The time limit runs from the first.
    pub(crate) fn begin_step(&mut self) {
        if let Some(limit) = self.time_limit.take() {
            let ends = Instant::now().checked_add(limit);
            self.deadline_at = [self.deadline_at, ends].into_iter().flatten().min();
        }
    }

    /// Whether the engine may resume: refused, with nothing changed, while an event waits for
    /// its answer.
    pub(crate) fn ready_to_step(&self) -> Result<(), Error> {
        match self.waiting {
            Some(_) => Err(invalid_state("answer the last event before the next step")),
            None => Ok(()),
        }
    }

    /// Answer `request` here when wasiverse can; otherwise the event the caller answers.
    pub(crate) fn on_request(&mut self, seq: u64, request: HostRequest) -> Option<Event> {
        let (reply, event) = match request {
            HostRequest::Sleep { duration_ns } => {
                let asked = Duration::from_nanos(duration_ns);
                // The next step waits out the last moments before a time limit, where the engine
                // is stopped, so the caller is not kept past it.
                let limit = self.bound().wait_limit(None);
                let duration = limit.map_or(asked, |left| asked.min(left));
                let handed_out = self.hands_out_sleeps && duration >= SHORTEST_HANDED_OUT;
                match (&self.engine_cancel, Instant::now().checked_add(asked)) {
                    (Some(_), Some(at)) if handed_out => {
                        self.wakes_at = Some(at);
                        self.waiting = Some((seq, Waiting::Sleep));
                        (None, Some(Event::Sleep { duration }))
                    }
                    (Some(cancel), _) => {
                        sleep_bounded(duration_ns, cancel);
                        (Some(HostReply::Slept { seq }), None)
                    }
                    (None, _) => (Some(HostReply::Slept { seq }), None),
                }
            }
            HostRequest::OutputFlush { stream, bytes } => {
                let chunk = self.relay.as_mut().and_then(|r| r.chunk(stream, bytes));
                let flushed = HostReply::OutputFlushed {
                    seq,
                    broken_pipe: false,
                };
                (Some(flushed), chunk.map(Event::Output))
            }
            HostRequest::ToolCall { frame } if self.results.is_some() => {
                let routed = self.results.as_mut().map(|r| r.frame(&frame));
                match (routed, self.tools.as_mut()) {
                    (Some(Routed::Tools), Some(tools)) => {
                        let step = tools.frame(&frame);
                        self.tool_step(seq, step)
                    }
                    (Some(Routed::Answer(response)), _) => {
                        self.results_cap();
                        (
                            Some(HostReply::ToolCall {
                                seq,
                                response: Some(response),
                            }),
                            None,
                        )
                    }
                    _ => (
                        Some(HostReply::ToolCall {
                            seq,
                            response: None,
                        }),
                        None,
                    ),
                }
            }
            HostRequest::ToolCallOversize { len } if self.results.is_some() => {
                // Past the larger of the two caps: with tools, a request too large for the
                // protocol or past its limit, or a display too large for any room; the tool
                // host counts it and answers with the protocol's own kind.
                let response = match self.tools.as_mut() {
                    Some(tools) => {
                        let mut answer = tools.admit_uncopied(len);
                        if let Some(results) = self.results.as_mut() {
                            results.note_uncopied(&mut answer);
                        }
                        Some(answer)
                    }
                    None => self.results.as_mut().and_then(|r| r.admit(len)),
                };
                self.results_cap();
                (Some(HostReply::ToolCall { seq, response }), None)
            }
            HostRequest::ToolCall { frame } => match self.tools.as_mut() {
                Some(tools) => {
                    let step = tools.frame(&frame);
                    self.tool_step(seq, step)
                }
                // A host call in a shutdown fails as a host that could not answer does.
                None if self.shutting_down => (
                    Some(HostReply::ToolCall {
                        seq,
                        response: None,
                    }),
                    None,
                ),
                None => {
                    self.waiting = Some((seq, Waiting::Raw));
                    (None, Some(Event::HostCall { request: frame }))
                }
            },
            HostRequest::ToolCallOversize { len } if self.tools.is_some() => {
                let response = self.tools.as_mut().and_then(|t| t.admit(len));
                if let Some(tools) = &self.tools {
                    self.door_cap = Some(tools.pre_copy_cap());
                }
                (Some(HostReply::ToolCall { seq, response }), None)
            }
            HostRequest::ToolCallOversize { .. } => {
                let refused = HostReply::ToolCall {
                    seq,
                    response: None,
                };
                (Some(refused), None)
            }
            HostRequest::ClockTimeGet { .. } => (
                Some(HostReply::ClockTime {
                    seq,
                    result: Err(Errno::NoSys),
                }),
                None,
            ),
            HostRequest::RandomGet { .. } => (
                Some(HostReply::RandomBytes {
                    seq,
                    result: Err(Errno::NoSys),
                }),
                None,
            ),
            HostRequest::Fs(request) if names_a_path_no_provider_takes(&request) => (
                Some(HostReply::Fs {
                    seq,
                    result: Err(FsError::errno(Errno::Inval)),
                }),
                None,
            ),
            HostRequest::Fs(mut request) => match self.providers.path_of(mount_of(&request)) {
                Some(mount) if self.providers.called_no_more(mount) => (
                    Some(HostReply::Fs {
                        seq,
                        result: Err(ProviderTable::refusal(mount)),
                    }),
                    None,
                ),
                Some(mount) => {
                    if !self.providers.copies_open_files(mount_of(&request)) {
                        self.ahead.ask_nothing();
                    } else if let Some(kept) = self.ahead.answer(&request) {
                        let result = Ok(kept);
                        self.reply = Some(HostReply::Fs { seq, result });
                        return None;
                    } else {
                        self.ahead.ask(&mut request);
                    }
                    self.waiting = Some((seq, Waiting::File));
                    let answered = Arc::new(AtomicBool::new(false));
                    self.held = Some(answered.clone());
                    let held = HeldCall {
                        providers: self.providers.clone(),
                        mount: mount.to_string(),
                        answered,
                    };
                    let mount = mount.to_string();
                    (
                        None,
                        Some(Event::File {
                            mount,
                            request,
                            held,
                        }),
                    )
                }
                None => (
                    Some(HostReply::Fs {
                        seq,
                        result: Err(FsError::errno(Errno::NoSys)),
                    }),
                    None,
                ),
            },
        };
        self.reply = reply;
        event
    }

    /// The reply to `request` with no caller in between: what wasiverse answers, and what
    /// `callbacks` answer of the rest. An opening, a snapshot, and a shutdown, which the engine
    /// drives, use it. A mount that panicked in the call comes back beside the reply.
    pub(crate) fn reply_now(
        &mut self,
        seq: u64,
        request: HostRequest,
        callbacks: &Callbacks,
    ) -> (HostReply, Option<MountPanic>) {
        let mut event = self.on_request(seq, request);
        let mut panicked = None;
        while let Some(e) = event {
            match callbacks.serve(e, self) {
                Ok(()) => event = self.take_event(),
                Err(Unserved::Mount(panic)) => {
                    self.reply = Some(HostReply::Fs {
                        seq,
                        result: Err(panic.answer()),
                    });
                    panicked = Some(panic);
                    break;
                }
                Err(Unserved::Answer(_)) => break,
            }
        }
        self.waiting = None;
        let reply = self.reply.take().unwrap_or(HostReply::ToolCall {
            seq,
            response: None,
        });
        (reply, panicked)
    }

    /// Stop the program as its time limit does, before it goes on.
    fn stop_out_of_time(&self) {
        if let Some(engine) = self.engine_cancel() {
            engine.time_out();
        }
    }

    pub(crate) fn answer(&mut self, answer: Answer) -> Result<(), Error> {
        // The gate allowed a call whose tool event the next step hands out; until then nothing
        // waits for an answer.
        if self.next_event.is_some() {
            return Err(invalid_state(
                "an event waits to be handed out; step to take it",
            ));
        }
        let deadline_passed = self.bound().at_deadline();
        // A gate that allows once the tool's time is spent runs no tool: the call timed out.
        let time_spent = self.tool_time_left() == Some(Duration::ZERO);
        let tool_reply = |seq, response: Vec<u8>| HostReply::ToolCall {
            seq,
            response: Some(response),
        };
        let reply = match (self.waiting, answer, self.tools.as_mut()) {
            (Some((seq, Waiting::Raw)), Answer::HostCall(response), _) => {
                HostReply::ToolCall { seq, response }
            }
            (Some((seq, Waiting::Raw)), Answer::Timeout, _) => {
                self.stop_out_of_time();
                let response = None;
                HostReply::ToolCall { seq, response }
            }
            (Some((seq, Waiting::File)), Answer::File(result), _) => {
                if let Some(held) = self.held.take() {
                    held.store(true, Ordering::Release);
                }
                let result = self.ahead.answered(result);
                HostReply::Fs { seq, result }
            }
            (Some((seq, Waiting::File)), Answer::Timeout, _) => {
                if let Some(held) = self.held.take() {
                    held.store(true, Ordering::Release);
                }
                self.stop_out_of_time();
                let result = Err(FsError::errno(Errno::Canceled));
                HostReply::Fs { seq, result }
            }
            (Some((seq, Waiting::Gate)), Answer::Gate(verdict), Some(tools)) => {
                match tools.gate_answered(verdict) {
                    ToolStep::Tool(_) if time_spent => {
                        let message = tools.timeout_message(deadline_passed);
                        tool_reply(seq, tools.interrupted("timeout", message, false))
                    }
                    ToolStep::Tool(call) => match self.admitted(seq, call, false) {
                        (_, Some(event)) => {
                            self.next_event = Some(event);
                            return Ok(());
                        }
                        (reply, None) => {
                            self.reply = reply;
                            return Ok(());
                        }
                    },
                    ToolStep::Answer(response) => tool_reply(seq, response),
                    ToolStep::Gate(_) => return Err(invalid_state("the gate was asked twice")),
                }
            }
            (Some((seq, Waiting::Tool)), Answer::Tool(result), Some(tools)) => {
                tool_reply(seq, tools.tool_answered(result))
            }
            (Some((seq, Waiting::Gate | Waiting::Tool)), Answer::Timeout, Some(tools)) => {
                self.running.left();
                let message = tools.timeout_message(deadline_passed);
                tool_reply(seq, tools.interrupted("timeout", message, true))
            }
            (Some((seq, Waiting::Gate | Waiting::Tool)), Answer::Cancelled, Some(tools)) => {
                self.running.left();
                let message = tools.cancelled_message();
                tool_reply(seq, tools.interrupted("cancelled", message, true))
            }
            (
                Some((seq, Waiting::Gate | Waiting::Tool)),
                Answer::Ended {
                    kind,
                    message,
                    fault,
                    abandoned,
                },
                Some(tools),
            ) => {
                if !ENDED_KINDS.contains(&kind.as_str()) {
                    let kinds = ENDED_KINDS.join(", ");
                    return Err(invalid(format!(
                        "a call ends with one of {kinds}, not '{kind}'"
                    )));
                }
                if abandoned {
                    self.running.left();
                }
                tool_reply(seq, tools.ended(&kind, message, fault, abandoned))
            }
            (Some((seq, Waiting::Sleep)), Answer::Slept, _) => HostReply::Slept { seq },
            (None, _, _) => return Err(invalid_state("no event waits for an answer")),
            (Some(_), _, _) => return Err(invalid_state("the answer is not of the event's kind")),
        };
        self.waiting = None;
        self.reply = Some(reply);
        Ok(())
    }
}

impl Drop for HostSide {
    fn drop(&mut self) {
        if let Some((handle, id)) = self.cancel.take() {
            handle.detach(id);
        }
    }
}

fn mount_of(request: &FsRequest) -> u32 {
    request.mount_id()
}

/// Whether a path in `request` holds a name a Windows folder reads as something other than a
/// file of that name: a colon, a backslash, a NUL, a device such as `CON`, or a last dot or
/// space, as [`check_host_name_parts`] lists them. A provider may join the path onto a folder
/// of its own, and such a name takes the join out of that folder or onto another file. So no
/// provider the caller serves, by path or by handle, in any library, is given one, on any host.
fn names_a_path_no_provider_takes(request: &FsRequest) -> bool {
    let unsafe_name = |p: &str| check_host_name_parts(p).is_err();
    match request {
        FsRequest::Open { path, .. }
        | FsRequest::StatPath { path, .. }
        | FsRequest::Mkdir { path, .. }
        | FsRequest::Remove { path, .. }
        | FsRequest::Rmdir { path, .. }
        | FsRequest::Readlink { path, .. } => unsafe_name(path),
        FsRequest::SetTimes { path, .. } => path.as_deref().is_some_and(unsafe_name),
        FsRequest::Rename {
            old_path, new_path, ..
        }
        | FsRequest::Link {
            old_path, new_path, ..
        } => unsafe_name(old_path) || unsafe_name(new_path),
        // A link's target is text the provider keeps, and one that makes real links may join it
        // onto a folder of its own, so the target is held to the same rule as a path.
        FsRequest::Symlink {
            target, link_path, ..
        } => unsafe_name(target) || unsafe_name(link_path),
        // The rest name an open handle, and no path.
        _ => false,
    }
}

/// A run in progress, made by [`crate::Wasiverse::start`] or [`crate::Wasiverse::start_wasm`].
/// It owns all it needs, so it may move between threads.
pub struct Run {
    /// The program, or `None` when the run was cancelled before its program was made ready.
    machine: Option<StepMachine>,
    host: HostSide,
    callbacks: Callbacks,
    done: bool,
    out_of_time: bool,
    _scratch: Option<Scratch>,
}

impl Run {
    pub(crate) fn new(
        machine: StepMachine,
        grant_guard: Option<ActiveGrantGuard>,
        setup: HostSetup,
        callbacks: Callbacks,
        scratch: Option<Scratch>,
    ) -> Self {
        let machine = match grant_guard {
            Some(guard) => machine.with_grant_guard(guard),
            None => machine,
        };
        let host = HostSide::new(setup, Some(machine.cancel_handle()));
        Self {
            machine: Some(machine),
            host,
            callbacks,
            done: false,
            out_of_time: false,
            _scratch: scratch,
        }
    }

    /// A run whose caller cancelled it before its program was made ready. Nothing is compiled
    /// for it, and it ends `cancelled` in its first step.
    pub(crate) fn never_started(
        setup: HostSetup,
        callbacks: Callbacks,
        scratch: Option<Scratch>,
    ) -> Self {
        Self {
            machine: None,
            host: HostSide::new(setup, None),
            callbacks,
            done: false,
            out_of_time: false,
            _scratch: scratch,
        }
    }

    /// The result of a run that ended as `out` says.
    fn end(&mut self, out: RunOutput) -> Next {
        self.done = true;
        Next::Done(completed(
            out,
            self.host.snapshot_memory_sha256(),
            self.host.tool_record(),
            self.host.kept(),
        ))
    }

    /// The compile of a file of the caller's own took the whole time limit. The program is
    /// given no fuel, so none of it runs, and the stop it reports is the time limit's.
    pub(crate) fn out_of_time(mut self, out_of_time: bool) -> Self {
        self.out_of_time = out_of_time;
        self
    }

    /// Run the program until it asks for something the caller answers, or until it ends.
    pub fn step(&mut self) -> Result<Next, Error> {
        self.step_as(false)
    }

    /// As [`Run::step`], and with `hands_out_sleeps` a sleep of the program's is an event too.
    pub(crate) fn step_as(&mut self, hands_out_sleeps: bool) -> Result<Next, Error> {
        self.host.hand_out_sleeps(hands_out_sleeps);
        // A forked child is refused before it is handed anything: an event that waited here
        // would otherwise reach the child's caller, and its tool would run in both processes.
        process().check_not_forked().map_err(Error::from_core)?;
        if self.done {
            return Err(invalid_state("the run has ended"));
        }
        if let Some(event) = self.host.take_event() {
            return Ok(Next::Event(event));
        }
        loop {
            let Some(machine) = &mut self.machine else {
                return Ok(self.end(RunOutput::cancelled_before_it_started()));
            };
            let reply = self.host.take_reply()?;
            if let Some(cap) = self.host.take_door_cap() {
                machine.set_max_host_request_bytes(Some(cap));
            }
            let step = machine
                .step(reply)
                .inspect_err(|_| self.done = true)
                .map_err(Error::from_core)?;
            match step {
                Step::NeedsHost {
                    seq,
                    request,
                    stdout_bytes_written,
                    stderr_bytes_written,
                    ..
                } => {
                    self.host
                        .written(stdout_bytes_written, stderr_bytes_written);
                    if let Some(event) = self.host.on_request(seq, request) {
                        return Ok(Next::Event(event));
                    }
                }
                Step::Yielded { .. } => {}
                Step::Done(mut out) => {
                    // The compile took the whole time limit. The run ends as any timeout does,
                    // with no fuel figure, so a call reports the same whether its module was
                    // compiled before or in this call.
                    if self.out_of_time && out.termination == Termination::OutOfFuel {
                        out.termination = Termination::Deadline;
                        out.fuel_used = None;
                    }
                    return Ok(self.end(out));
                }
            }
        }
    }

    /// Answer the event the last step returned.
    pub fn answer(&mut self, answer: Answer) -> Result<(), Error> {
        process().check_not_forked().map_err(Error::from_core)?;
        self.host.answer(answer)
    }

    /// The tool calls this run answered without waiting for and that have not ended. A caller
    /// that answers a call [`Answer::Timeout`] or [`Answer::Cancelled`] says here when it ends.
    pub fn running_calls(&self) -> RunningCalls {
        self.host.running_calls()
    }

    /// How long the caller may wait on what the last step handed out before it answers
    /// [`Answer::Timeout`]. For a gate or a tool it is what is left of the tool's own limit,
    /// which the two share from the call's start, or the run's timeout, whichever comes first.
    /// For a file operation it is the run's timeout. `None` when nothing bounds it.
    pub fn wait_limit(&self) -> Option<Duration> {
        self.host.wait_limit()
    }

    /// A handle that stops this run from another thread.
    pub fn cancel_handle(&self) -> CancelHandle {
        let handle = CancelHandle::new();
        if let Some(engine) = self.host.engine_cancel() {
            handle.attach(engine.clone());
        }
        handle
    }

    /// Give up the event that waits for the caller, if one does, and stop the program. The event
    /// is answered as cancelled. What the caller answered before is kept, and from here on
    /// nothing is written, synced, or committed. The next steps hand out only a close with no
    /// commit for each file still open, the one whose close was given up among them.
    pub(crate) fn give_up(&mut self) {
        // A tool the gate allowed, and the next step would hand out, waits too.
        let _ = self.host.take_event();
        let answer = self.host.closed_answer();
        if let Some(engine) = self.host.engine_cancel() {
            engine.give_up(answer.is_some());
        }
        if let Some(answer) = answer {
            let _ = self.host.answer(answer);
        }
    }

    /// Leave the run for a caller whose code failed as it answered, and that will answer no
    /// more. The run is given up and stepped to its end here. No later call reaches the caller
    /// except a close, which `serve` makes with no commit.
    pub(crate) fn leave(
        &mut self,
        mut serve: impl FnMut(&str, FsRequest) -> Result<FsReply, FsError>,
    ) {
        loop {
            self.give_up();
            match self.step() {
                Ok(Next::Event(Event::File {
                    mount,
                    request:
                        FsRequest::Close {
                            mount_id, handle, ..
                        },
                    ..
                })) => {
                    let closed = serve(&mount, FsRequest::close(mount_id, handle, false));
                    if self.host.answer(Answer::File(closed)).is_err() {
                        return;
                    }
                }
                Ok(Next::Event(_)) => {}
                Ok(Next::Done(_)) | Err(_) => return,
            }
        }
    }

    /// Run to the end, answering each event from the callbacks the options held.
    pub fn finish(mut self) -> Result<Completed, Error> {
        loop {
            match self.step()? {
                Next::Done(done) => return Ok(done),
                Next::Event(event) => {
                    if let Err(unserved) = self.callbacks.serve(event, &mut self.host) {
                        // Every other file is closed with no commit before the caller learns
                        // that its mount failed.
                        let providers = self.callbacks.providers.clone();
                        self.leave(|mount, request| providers.serve_caught(mount, request));
                        return Err(unserved.into_error());
                    }
                }
            }
        }
    }
}

pub(crate) fn completed(
    out: RunOutput,
    snapshot_memory_sha256: Option<String>,
    tools: Option<ToolRecord>,
    kept: Option<Kept>,
) -> Completed {
    let kept = kept.unwrap_or_default();
    let mut truncated = Vec::new();
    if out.stdout_truncated {
        truncated.push(OutputStream::Stdout);
    }
    if out.stderr_truncated {
        truncated.push(OutputStream::Stderr);
    }
    Completed {
        exit_code: out.termination.exit_code(),
        stopped: crate::StopReason::of(&out.termination),
        stdout: out.stdout,
        stderr: out.stderr,
        fuel_used: out.fuel_used,
        truncated,
        snapshot_memory_sha256,
        tools,
        value: kept.value,
        displays: kept.displays,
        displays_truncated: kept.cut,
        files: out.file_record,
        peak_memory_bytes: out.peak_memory_bytes,
    }
}

#[cfg(test)]
mod tests {
    use crate::internal::step_handing_out_sleeps;
    use crate::{Answer, Event, Next, Run, RunOptions, StopReason, Wasiverse, WasiverseOptions};
    use std::time::{Duration, Instant};

    /// A program that sleeps ten seconds and does nothing after.
    const SLEEPS: &str = r#"(module
      (import "wasi_snapshot_preview1" "poll_oneoff"
        (func $poll (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (i32.store (i32.const 16) (i32.const 1))
        (i64.store (i32.const 24) (i64.const 10000000000))
        (drop (call $poll (i32.const 0) (i32.const 64) (i32.const 1) (i32.const 128)))))"#;

    /// A run of [`SLEEPS`] with its sleep `nanoseconds` long.
    fn sleeper(nanoseconds: u64) -> (tempfile::TempDir, Run) {
        let store = tempfile::TempDir::new().unwrap();
        let door = Wasiverse::with_options(WasiverseOptions {
            store: Some(store.path().to_path_buf()),
            ..WasiverseOptions::default()
        })
        .unwrap();
        let wasm = SLEEPS.replace("10000000000", &nanoseconds.to_string());
        let run = door.start_wasm(&wat::parse_str(wasm).unwrap(), &[], RunOptions::default());
        (store, run.unwrap())
    }

    #[test]
    fn a_sleep_is_no_event_to_a_caller_that_did_not_ask_for_it() {
        let (_store, mut run) = sleeper(50_000_000);
        let began = Instant::now();
        assert!(matches!(run.step().unwrap(), Next::Done(done) if done.exit_code == Some(0)));
        assert!(began.elapsed() >= Duration::from_millis(50));
    }

    #[test]
    fn a_sleep_answered_too_early_is_slept_to_its_end() {
        let (_store, mut run) = sleeper(200_000_000);
        let began = Instant::now();
        let next = step_handing_out_sleeps(&mut run).unwrap();
        assert!(
            matches!(next, Next::Event(Event::Sleep { duration }) if duration == Duration::from_millis(200))
        );
        assert!(began.elapsed() < Duration::from_millis(200));
        // Nothing runs until the sleep is answered.
        assert!(step_handing_out_sleeps(&mut run).is_err());
        run.answer(Answer::Slept).unwrap();
        let next = step_handing_out_sleeps(&mut run).unwrap();
        assert!(matches!(next, Next::Done(done) if done.exit_code == Some(0)));
        assert!(began.elapsed() >= Duration::from_millis(200));
    }

    #[test]
    fn a_sleep_too_short_to_hand_out_is_slept_here() {
        let (_store, mut run) = sleeper(500_000);
        let next = step_handing_out_sleeps(&mut run).unwrap();
        assert!(matches!(next, Next::Done(done) if done.exit_code == Some(0)));
    }

    #[test]
    fn a_sleep_the_time_limit_cuts_is_stopped_for_time_when_this_side_s_clock_is_early() {
        let store = tempfile::TempDir::new().unwrap();
        let door = Wasiverse::with_options(WasiverseOptions {
            store: Some(store.path().to_path_buf()),
            ..WasiverseOptions::default()
        })
        .unwrap();
        let opts = RunOptions {
            timeout: Some(Duration::from_millis(100)),
            ..RunOptions::default()
        };
        let mut run = door
            .start_wasm(&wat::parse_str(SLEEPS).unwrap(), &[], opts)
            .unwrap();
        // This side reads the clock before the engine does, and on a busy machine long before.
        run.host.deadline_at = Some(Instant::now());
        let done = run.finish().unwrap();
        assert_eq!(done.stopped, Some(StopReason::Timeout));
        assert_eq!(done.exit_code, None);
    }
}

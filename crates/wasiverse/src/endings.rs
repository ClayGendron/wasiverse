#![forbid(unsafe_code)]
//! The words that tell a caller how a run, a turn, a session, and its shutdown ended. Python
//! and Node give each case as the word [`as_str`](StopReason::as_str) gives.

use std::str::FromStr;
use wasiverse_core::error::Termination;
use wasiverse_core::session::{SessionEnd as CoreEnd, ShutdownOutcome as CoreShutdown};
use wasiverse_wasi_p1::{UnknownWord, parse_word};

/// Why the program was stopped, as [`crate::Completed::stopped`] gives it. A program that exits,
/// with any status, was not stopped.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum StopReason {
    /// `timeout`: the time limit passed, or the session's lifetime during a turn.
    Timeout,
    /// `out of fuel`: the compute limit was reached.
    OutOfFuel,
    /// `out of file calls`: the file-call limit was reached.
    OutOfFileCalls,
    /// `cancelled`: the caller cancelled the run.
    Cancelled,
    /// `memory limit exceeded`: the program could not start, or go on, within the memory limit.
    MemoryLimitExceeded,
    /// `uncaught exception`: a WebAssembly exception that nothing caught.
    UncaughtException,
    /// Any other trap, or another reason the engine stopped the program. Its word is the
    /// engine's message, such as `stack overflow`. Only the library makes one, so the case may
    /// gain a field: an arm that names it ends with `..`.
    #[non_exhaustive]
    Trap {
        /// The engine's words for the trap, which `as_str` gives.
        message: String,
    },
}

wasiverse_wasi_p1::words!(StopReason {
    Timeout => "timeout",
    OutOfFuel => "out of fuel",
    OutOfFileCalls => "out of file calls",
    Cancelled => "cancelled",
    MemoryLimitExceeded => "memory limit exceeded",
    UncaughtException => "uncaught exception",
}, StopReason::Trap { message, .. } => message);

/// Each fixed word gives back its case. A trap's text never gives back a trap, though `as_str`
/// gives it: it can be any text, and a later release may give a trap a case of its own. So an
/// `Ok` is always a fixed case, and an `Err` means text that is no fixed word, as a trap's
/// usually is. A trap whose text is itself a fixed word parses as that word's case.
impl FromStr for StopReason {
    type Err = UnknownWord;

    fn from_str(word: &str) -> Result<Self, UnknownWord> {
        parse_word("StopReason", Self::ALL, Self::as_str, word)
    }
}

impl StopReason {
    /// Why `termination` stopped the program, or `None` when the program exited.
    pub(crate) fn of(termination: &Termination) -> Option<Self> {
        Some(match termination {
            Termination::Exited(_) => return None,
            Termination::OutOfFuel => Self::OutOfFuel,
            Termination::Deadline => Self::Timeout,
            Termination::Cancelled => Self::Cancelled,
            Termination::OutOfFileCalls => Self::OutOfFileCalls,
            Termination::MemoryLimitExceeded => Self::MemoryLimitExceeded,
            Termination::UncaughtException => Self::UncaughtException,
            Termination::Trap(text) => Self::Trap {
                message: text.clone(),
            },
        })
    }
}

/// Why a session ended, as [`crate::Session::ended_reason`] gives it.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum SessionEnd {
    /// `closed`: the caller closed the session or dropped it.
    Closed,
    /// `idle`: no turn ran for the session's idle time.
    Idle,
    /// `lifetime`: the session reached its lifetime, between turns or during one.
    Lifetime,
    /// `quit`: the program ended its own session, as `exit()` in Python or `process.exit()` in
    /// JavaScript does. Its shutdown runs.
    Quit,
    /// `exit`: the program exited at once, as `os._exit()` in Python does.
    Exit,
    /// A turn was stopped, and the session ended with it. The word is the stop's.
    Stopped(StopReason),
    /// `error`: a turn failed with an error of the engine's or the host's, which its call
    /// returned, and the program could not go on. A panic in a turn's step, or in the caller's
    /// code that answers it, ends the session so too.
    Error,
    /// `forked`: the process was forked, and the forked copy's session ended with nothing run.
    Forked,
    /// `snapshot error`: the program was stopped while a snapshot was made, and could not go on.
    SnapshotError,
    /// The first turn could not enter the session's working directory, and ran no code. Its word
    /// is the program's one line. Only the library makes one, so the case may gain a field: an
    /// arm that names it ends with `..`.
    #[non_exhaustive]
    CwdNotEntered {
        /// The program's one line, which begins `wasiverse: cannot enter working directory`, and
        /// which `as_str` gives.
        line: String,
    },
}

wasiverse_wasi_p1::words!(SessionEnd {
    Closed => "closed",
    Idle => "idle",
    Lifetime => "lifetime",
    Quit => "quit",
    Exit => "exit",
    Error => "error",
    Forked => "forked",
    SnapshotError => "snapshot error",
}, SessionEnd::Stopped(stop) => stop.as_str(), SessionEnd::CwdNotEntered { line, .. } => line);

/// Each fixed word gives back its case, and so does each fixed word of [`StopReason`], as
/// `Stopped` with that stop. A trap's text and the line of a working directory not entered are
/// refused, though `as_str` gives them, for the reason [`StopReason`]'s parse gives. So an `Ok`
/// is always a fixed case, or `Stopped` with one.
impl FromStr for SessionEnd {
    type Err = UnknownWord;

    fn from_str(word: &str) -> Result<Self, UnknownWord> {
        parse_word("SessionEnd", Self::ALL, Self::as_str, word).or_else(|refused| {
            StopReason::from_str(word)
                .map(Self::Stopped)
                .map_err(|_| refused)
        })
    }
}

// A function of the crate's and not a `From` impl, so the core's type stays out of the public
// API.
impl SessionEnd {
    /// The ending a caller reads for the core's `end`.
    pub(crate) fn from(end: &CoreEnd) -> Self {
        match end {
            CoreEnd::Closed => Self::Closed,
            CoreEnd::Idle => Self::Idle,
            CoreEnd::Lifetime => Self::Lifetime,
            CoreEnd::Quit => Self::Quit,
            CoreEnd::Exit => Self::Exit,
            CoreEnd::Stopped(term) => StopReason::of(term).map_or(Self::Exit, Self::Stopped),
            CoreEnd::Error => Self::Error,
            CoreEnd::Forked => Self::Forked,
            CoreEnd::SnapshotError => Self::SnapshotError,
            CoreEnd::CwdNotEntered(line) => Self::CwdNotEntered { line: line.clone() },
        }
    }
}

/// How the program's own shutdown went once its session ended, as
/// [`crate::Session::shutdown_outcome`] gives it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum ShutdownOutcome {
    /// `finished`: the shutdown returned, or ended with the program's own exit. The writes of
    /// the files left open were handed over to their mounts.
    Finished,
    /// `stopped`: the shutdown trapped, ran past its time or its fuel, or was cut short by a
    /// cancel or a mount's panic. The writes of each file still open then were thrown away.
    Stopped,
    /// `skipped`: the shutdown did not run. The session was given no time for it, the program
    /// has none or refused it, or the session ended at a limit, a stop, or a failed snapshot.
    Skipped,
}

wasiverse_wasi_p1::words!(ShutdownOutcome {
    Finished => "finished",
    Stopped => "stopped",
    Skipped => "skipped",
});

/// Each word gives back its case, and any other text is refused.
impl FromStr for ShutdownOutcome {
    type Err = UnknownWord;

    fn from_str(word: &str) -> Result<Self, UnknownWord> {
        parse_word("ShutdownOutcome", Self::ALL, Self::as_str, word)
    }
}

// A function of the crate's for the same reason as `SessionEnd::from`.
impl ShutdownOutcome {
    /// The outcome a caller reads for the core's `outcome`.
    pub(crate) fn from(outcome: &CoreShutdown) -> Self {
        match outcome {
            CoreShutdown::Clean => Self::Finished,
            CoreShutdown::Trapped(_) => Self::Stopped,
            CoreShutdown::Skipped => Self::Skipped,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The core makes the words its errors carry, and these enums make the words a caller
    /// reads. Each core case gives the same word both ways.
    #[test]
    fn each_core_ending_gives_the_word_the_core_gives() {
        let stops = [
            Termination::OutOfFuel,
            Termination::Deadline,
            Termination::Cancelled,
            Termination::OutOfFileCalls,
            Termination::MemoryLimitExceeded,
            Termination::UncaughtException,
            Termination::Trap("stack overflow".to_string()),
        ];
        for term in &stops {
            let stop = StopReason::of(term).unwrap();
            assert_eq!(Some(stop.as_str()), term.stop_word(), "{term:?}");
        }
        assert_eq!(StopReason::of(&Termination::Exited(3)), None);
        let mut ends = vec![
            CoreEnd::Closed,
            CoreEnd::Idle,
            CoreEnd::Lifetime,
            CoreEnd::Quit,
            CoreEnd::Exit,
            CoreEnd::Error,
            CoreEnd::Forked,
            CoreEnd::SnapshotError,
            CoreEnd::CwdNotEntered("wasiverse: cannot enter working directory /x".to_string()),
        ];
        ends.extend(stops.into_iter().map(CoreEnd::Stopped));
        for end in &ends {
            assert_eq!(SessionEnd::from(end).as_str(), end.as_str(), "{end:?}");
        }
        for word in SessionEnd::ALL {
            assert!(ends.iter().any(|e| e.as_str() == word.as_str()), "{word}");
        }
    }

    #[test]
    fn a_trap_and_a_line_give_their_own_text() {
        let trap = StopReason::Trap {
            message: "stack overflow".to_string(),
        };
        assert_eq!(trap.to_string(), "stack overflow");
        let stopped = SessionEnd::Stopped(StopReason::OutOfFuel);
        assert_eq!(stopped.as_str(), "out of fuel");
        assert!(!SessionEnd::ALL.contains(&stopped));
        assert!(!StopReason::ALL.contains(&trap));
    }
}

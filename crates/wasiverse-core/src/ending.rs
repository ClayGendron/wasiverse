#![forbid(unsafe_code)]
//! How a run, a turn, or a session ended: why a session ended, as its callers read it, and
//! the ending as the rule for the program's open files sees it.

use crate::error::Termination;

/// Why a session ended. [`SessionEnd::as_str`] gives the word each binding gives a caller.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SessionEnd {
    /// `closed`: the caller closed the session or dropped it.
    Closed,
    /// `idle`: no turn ran for the session's idle time.
    Idle,
    /// `lifetime`: the session reached its lifetime, between turns or during one.
    Lifetime,
    /// `quit`: a turn quit its session. The program's shutdown runs.
    Quit,
    /// `exit`: a turn's program exited at once, by `proc_exit`.
    Exit,
    /// A turn was stopped, and the session ended with it. Never [`Termination::Exited`], which
    /// is [`SessionEnd::Exit`].
    Stopped(Termination),
    /// `error`: a turn failed with an error of the engine's or the host's.
    Error,
    /// `forked`: a forked child's copy of the session ended with nothing run.
    Forked,
    /// `snapshot error`: the program was stopped while a snapshot was made.
    SnapshotError,
    /// The first turn could not enter the session's working directory: the program's one line.
    CwdNotEntered(String),
}

impl SessionEnd {
    /// Why a session ends after a turn that ended as `term`: the program's own exit, or a stop.
    pub(crate) fn of_turn(term: &Termination) -> Self {
        match term {
            Termination::Exited(_) => Self::Exit,
            stopped => Self::Stopped(stopped.clone()),
        }
    }

    /// The word for this end, a stop's word, or the text a case carries.
    pub fn as_str(&self) -> &str {
        match self {
            Self::Closed => "closed",
            Self::Idle => "idle",
            Self::Lifetime => "lifetime",
            Self::Quit => "quit",
            Self::Exit => "exit",
            Self::Stopped(term) => term.stop_word().unwrap_or("exit"),
            Self::Error => "error",
            Self::Forked => "forked",
            Self::SnapshotError => "snapshot error",
            Self::CwdNotEntered(line) => line,
        }
    }
}

impl std::fmt::Display for SessionEnd {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

/// An ending, as the rule for the files a program leaves open sees it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Ending {
    /// A turn's code finished, raised an error, or called `sys.exit`, and the turn returned to
    /// the session. The program lives on.
    Returned,
    /// A turn quit its session, as `exit()` in Python or `process.exit()` in JavaScript does.
    /// The program's shutdown runs after.
    Quit,
    /// The program ended itself: a run's program exited or returned, a turn's program exited
    /// at once, as `os._exit` does, or a shutdown returned or exited.
    Exited,
    /// The program was stopped: at a limit, a trap, a cancel, or a close while it ran; or
    /// before its code began, or by the engine's own error. A shutdown stopped in the same
    /// ways is one too.
    Stopped,
    /// A close whose shutdown did not run: the session gave it no time, or the program has
    /// none or refused it.
    ClosedUnrun,
    /// The session ended with none of its program running and no call to make: at its idle
    /// limit, at its lifetime between turns, at a failed snapshot, or when it was dropped.
    Abandoned,
}

/// What an ending does with each file the program left open on a mount.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum FileAction {
    /// Hand each file's writes over to its mount with a close that commits them.
    Commit,
    /// Close each file without its writes, and record the writes thrown away.
    Discard,
    /// Hand the writes over with a sync, and leave each file open for the next turn.
    Sync,
    /// Call no mount. The engine lets go of its own handles alone.
    Leave,
}

impl Ending {
    /// The one rule for the files a program leaves open. A program that ends itself hands their
    /// writes over: a turn that returns or quits with a sync, since its files stay open, and an
    /// exit with a close. A stop throws them away, and so does a close whose shutdown never ran,
    /// since the program did not end itself. A session that ends with nothing running calls no
    /// mount, so the writes stay where the last turn left them.
    ///
    /// The rule is about the writes a mount has not yet been given. A host folder has each write
    /// at once, and a mount the caller serves by handle has whatever it was sent.
    pub(crate) fn files(self) -> FileAction {
        match self {
            Self::Returned | Self::Quit => FileAction::Sync,
            Self::Exited => FileAction::Commit,
            Self::Stopped | Self::ClosedUnrun => FileAction::Discard,
            Self::Abandoned => FileAction::Leave,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{Ending, FileAction};

    #[test]
    fn each_ending_does_one_thing_with_the_files_left_open() {
        let table = [
            (Ending::Returned, FileAction::Sync),
            (Ending::Quit, FileAction::Sync),
            (Ending::Exited, FileAction::Commit),
            (Ending::Stopped, FileAction::Discard),
            (Ending::ClosedUnrun, FileAction::Discard),
            (Ending::Abandoned, FileAction::Leave),
        ];
        for (ending, action) in table {
            assert_eq!(ending.files(), action, "{ending:?}");
        }
    }
}

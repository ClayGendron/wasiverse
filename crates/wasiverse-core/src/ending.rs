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
    /// ways is one too. So is a turn whose caller gave up the event it held and will answer no
    /// more, as a driver that leaves by an error does: from then on its open files go by this
    /// row, whatever the turn's own ending was.
    Stopped,
    /// A close whose shutdown did not run: the session gave it no time, or the program has
    /// none or refused it.
    ClosedUnrun,
    /// The session ended with none of its program running and no call to make: at its idle
    /// limit, at its lifetime between turns, or at a failed snapshot.
    Lapsed,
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

/// What a close asked for while a turn ran does with the session once the turn is back.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum AfterClose {
    /// The close is answered as one that came just after the turn: the shutdown runs.
    Shutdown,
    /// The session ends as the turn's own ending would have ended it.
    AsTheTurnEnded,
    /// The session ends `closed` at once, its shutdown skipped.
    EndNow,
}

impl Ending {
    /// The one rule for the files a program leaves open. A program that ends itself hands their
    /// writes over: a turn that returns or quits with a sync, since its files stay open, and an
    /// exit with a close. A stop throws them away, and so does a close whose shutdown never ran,
    /// since the program did not end itself. A session that ends with nothing running calls no
    /// mount, so the writes stay where the last turn left them. A caller that gives up the
    /// turn's event throws away what it had not answered, as a stop does.
    ///
    /// The rule is about the writes a mount has not yet been given. A host folder has each write
    /// at once, and a mount the caller serves by handle has whatever it was sent.
    pub(crate) fn files(self) -> FileAction {
        match self {
            Self::Returned | Self::Quit => FileAction::Sync,
            Self::Exited => FileAction::Commit,
            Self::Stopped | Self::ClosedUnrun => FileAction::Discard,
            Self::Lapsed => FileAction::Leave,
        }
    }

    /// What a close asked for while a turn ran does once the turn ends this way. A program that
    /// met no stop ended its turn as it would have with no close, and its files went as that
    /// ending sends them. So a turn that returned is answered as a close just after it, and a
    /// quit or an exit ends the session as it would have. A turn the close or anything else
    /// stopped threw its files' writes away, and the session ends at once. Only a turn's
    /// endings come here; the others are not a turn's, and end the session at once too.
    pub(crate) fn after_close(self) -> AfterClose {
        match self {
            Self::Returned => AfterClose::Shutdown,
            Self::Quit | Self::Exited => AfterClose::AsTheTurnEnded,
            Self::Stopped | Self::ClosedUnrun | Self::Lapsed => AfterClose::EndNow,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{AfterClose, Ending, FileAction};

    #[test]
    fn each_ending_does_one_thing_with_the_files_left_open() {
        let table = [
            (Ending::Returned, FileAction::Sync),
            (Ending::Quit, FileAction::Sync),
            (Ending::Exited, FileAction::Commit),
            (Ending::Stopped, FileAction::Discard),
            (Ending::ClosedUnrun, FileAction::Discard),
            (Ending::Lapsed, FileAction::Leave),
        ];
        for (ending, action) in table {
            assert_eq!(ending.files(), action, "{ending:?}");
        }
    }

    #[test]
    fn a_close_asked_for_during_a_turn_goes_as_the_turn_ended() {
        let table = [
            (Ending::Returned, AfterClose::Shutdown),
            (Ending::Quit, AfterClose::AsTheTurnEnded),
            (Ending::Exited, AfterClose::AsTheTurnEnded),
            (Ending::Stopped, AfterClose::EndNow),
        ];
        for (ending, after) in table {
            assert_eq!(ending.after_close(), after, "{ending:?}");
        }
    }
}

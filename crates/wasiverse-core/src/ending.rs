#![forbid(unsafe_code)]
//! How a run, a turn, or a session ended, as the rule for the program's open files sees it.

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

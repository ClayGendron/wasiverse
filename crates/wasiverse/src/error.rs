#![forbid(unsafe_code)]
//! The crate's one error type.

use std::fmt;
use std::path::PathBuf;
use wasiverse_core::error::CoreError;

/// Why the library could not run or fetch a catalog program.
///
/// Its `Debug` form is its message followed by the variant's name in brackets, so a `main` that
/// returns this error prints a sentence.
#[non_exhaustive]
pub enum Error {
    /// No program or alias of the catalog has this name, or no name was given (`name` is
    /// empty); `known` lists the names `listed` says.
    #[non_exhaustive]
    UnknownProgram {
        name: String,
        known: Vec<String>,
        listed: KnownNames,
    },
    /// The program is in the catalog and not in the store. A library call never downloads:
    /// `wasiverse download <program>`, or [`crate::Wasiverse::download`], fetches it.
    #[non_exhaustive]
    NotDownloaded { program: String },
    /// A download of the program failed for a reason other than a file that did not match its
    /// pin: its source could not be reached or read, its address was refused, or a fetched file
    /// could not be written where it goes. `reason` names the file and why, and no credential or
    /// query of the address.
    #[non_exhaustive]
    DownloadFailed { program: String, reason: String },
    /// The program has no sessions, no snapshots, or no package listing.
    #[non_exhaustive]
    NotSupported { program: String, feature: Feature },
    /// The session has ended, for the reason given (`closed`, `idle`, `lifetime`, `quit`, ...).
    #[non_exhaustive]
    SessionEnded { reason: String },
    /// The session is doing something else: a turn is running in it, a step of that turn is in
    /// flight, or a snapshot of it is being made. The message says which.
    #[non_exhaustive]
    SessionBusy { message: String },
    /// A snapshot was given to another program than the one that made it, or to a program whose
    /// files changed since.
    #[non_exhaustive]
    SnapshotMismatch { reason: String },
    /// A snapshot could not be made: a file was left open, or the code that was to make it
    /// failed. `reason` names which; `completed` is what the code wrote, and `None` when the
    /// snapshot was refused with no code run for it. Here the reason `exit` means the snapshot's
    /// code, or the program as it got ready, ended with a status other than 0, and not the
    /// session's ending [`SessionEnd::Exit`](crate::SessionEnd::Exit).
    #[non_exhaustive]
    SnapshotFailed {
        reason: String,
        message: String,
        completed: Option<Box<SnapshotOutput>>,
    },
    /// A tool failed, with the message the program reads.
    ToolError { message: String },
    /// The gate, or the tool itself, refused the call, with the message the program reads.
    ToolDenied { message: String },
    /// An argument was wrong: an option out of range, one the program cannot take, or a snapshot
    /// over a size limit.
    Invalid { message: String },
    /// A call came at the wrong moment: a step before the last event was answered, an answer
    /// when nothing waits for one, or a step of a run that has ended.
    InvalidState { message: String },
    /// A step of preparing a program that is in the store failed.
    #[non_exhaustive]
    Prepare {
        program: String,
        step: PrepareStep,
        reason: String,
    },
    /// A grant the engine judged unsafe, or a working folder no grant or mount serves.
    #[non_exhaustive]
    InvalidGrant { message: String },
    /// The store could not find, fetch or check a program's files.
    Store(StoreError),
    /// The engine failed: a module it could not start, a limit it could not set, a file it could
    /// not read.
    Engine(EngineError),
    /// A file of the caller's own could not be read or written: the error `?` makes of a
    /// [`std::io::Error`] in a function that returns this one. The library never returns it.
    Io(std::io::Error),
}

impl Error {
    /// The error's stable code: `UNKNOWN_PROGRAM`, `NOT_DOWNLOADED`,
    /// `DOWNLOAD_FAILED`, `NOT_SUPPORTED`, `SESSION_ENDED`, `SESSION_BUSY`, `SNAPSHOT_MISMATCH`,
    /// `SNAPSHOT_FAILED`, `TOOL_ERROR`, `TOOL_DENIED`, `INVALID`, `INVALID_STATE`,
    /// `INVALID_GRANT`, `DISALLOWED_IMPORT`, `POOL_EXHAUSTED`, `PROTOCOL`, or `RUNTIME` for the
    /// rest. The variant's fields carry its details. Node's error codes are these with
    /// `ERR_WASIVERSE_` before them. Python has no codes, and its exception classes name errors.
    pub fn code(&self) -> &'static str {
        match self {
            Error::UnknownProgram { .. } => "UNKNOWN_PROGRAM",
            // A file missing from the store, or there and not matching its pin, has the remedy
            // of a program never downloaded; a verified file the engine cannot load does not.
            Error::NotDownloaded { .. }
            | Error::Prepare {
                step: PrepareStep::Verify | PrepareStep::NoFile,
                ..
            } => "NOT_DOWNLOADED",
            Error::Store(StoreError(wasiverse_store::Error::Artifact(_))) => "NOT_DOWNLOADED",
            Error::DownloadFailed { .. } => "DOWNLOAD_FAILED",
            Error::NotSupported { .. } => "NOT_SUPPORTED",
            Error::SessionEnded { .. } => "SESSION_ENDED",
            Error::SessionBusy { .. } => "SESSION_BUSY",
            Error::SnapshotMismatch { .. } => "SNAPSHOT_MISMATCH",
            Error::SnapshotFailed { .. } => "SNAPSHOT_FAILED",
            Error::ToolError { .. } => "TOOL_ERROR",
            Error::ToolDenied { .. } => "TOOL_DENIED",
            Error::Invalid { .. } => "INVALID",
            Error::InvalidState { .. } => "INVALID_STATE",
            Error::InvalidGrant { .. }
            | Error::Prepare {
                step: PrepareStep::Reserved,
                ..
            } => "INVALID_GRANT",
            Error::Engine(e) => match e.kind() {
                EngineErrorKind::DisallowedImport => "DISALLOWED_IMPORT",
                EngineErrorKind::PoolExhausted => "POOL_EXHAUSTED",
                EngineErrorKind::Protocol => "PROTOCOL",
                EngineErrorKind::Io | EngineErrorKind::Config | EngineErrorKind::Other => "RUNTIME",
            },
            _ => "RUNTIME",
        }
    }
}

/// A failure of the engine that runs programs, with its message.
pub struct EngineError(CoreError);

/// What kind of engine failure an [`EngineError`] is, for a binding that gives each its own code.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub enum EngineErrorKind {
    /// The module imports a function the engine does not offer.
    DisallowedImport,
    /// Every pooled instance is in use.
    PoolExhausted,
    /// A step or an answer came out of turn.
    Protocol,
    /// The host's file system failed under the engine: a file it could not read or write.
    Io,
    /// The engine refused a setting it was given.
    Config,
    /// Any other failure.
    Other,
}

impl EngineError {
    /// What kind of failure this is.
    pub fn kind(&self) -> EngineErrorKind {
        match &self.0 {
            CoreError::DisallowedImport { .. } => EngineErrorKind::DisallowedImport,
            CoreError::PoolExhausted => EngineErrorKind::PoolExhausted,
            CoreError::ProtocolViolation(_) => EngineErrorKind::Protocol,
            CoreError::Io(_) => EngineErrorKind::Io,
            CoreError::EngineConfig(_) => EngineErrorKind::Config,
            _ => EngineErrorKind::Other,
        }
    }

    /// The failure without the words its message puts first to name its kind: the system's own
    /// message for [`EngineErrorKind::Io`], and what was refused for [`EngineErrorKind::Config`].
    /// For every other kind it is the whole message.
    pub(crate) fn detail(&self) -> String {
        match &self.0 {
            CoreError::Io(e) => e.to_string(),
            CoreError::EngineConfig(refused) => refused.clone(),
            other => other.to_string(),
        }
    }
}

impl fmt::Display for EngineError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(f)
    }
}

impl fmt::Debug for EngineError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(f)
    }
}

impl std::error::Error for EngineError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.0)
    }
}

/// Which names [`Error::UnknownProgram`] lists.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub enum KnownNames {
    /// The catalog's programs, by name.
    Programs,
    /// Every name and alias the catalog answers to.
    NamesAndAliases,
}

/// What [`Error::NotSupported`] says the program lacks, with the programs that have it.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub enum Feature {
    /// Sessions; `with` lists the programs that have them.
    #[non_exhaustive]
    Sessions { with: Vec<String> },
    /// Snapshots, wanted for `use_`; `with` lists the programs that have them.
    #[non_exhaustive]
    Snapshots {
        use_: SnapshotUse,
        with: Vec<String>,
    },
    /// A package listing; only Python keeps one.
    Packages,
}

/// What a snapshot was wanted for, in [`Feature::Snapshots`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub enum SnapshotUse {
    /// A session that starts from one.
    StartSession,
    /// A run that starts from one.
    StartRun,
    /// A snapshot of a live session.
    Snapshot,
}

/// Which step of making a program ready to run failed.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub enum PrepareStep {
    /// The program's files are in the store, and one does not match its pin.
    Verify,
    /// The catalog names no file for the program to run.
    NoFile,
    /// The program's file at this path could not be loaded or compiled.
    Load(PathBuf),
    /// The loaded module could not be prepared for a run.
    Module,
    /// The program's own library could not be mounted.
    Library,
    /// A grant, a mount or the working directory names the path the program's own library is
    /// mounted at.
    Reserved,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::UnknownProgram { name, known, .. } if name.is_empty() => {
                write!(f, "name a program; the catalog holds {}", known.join(", "))
            }
            Self::UnknownProgram {
                name,
                known,
                listed: KnownNames::Programs,
            } => write!(
                f,
                "unknown program '{name}'; the catalog holds {}",
                known.join(", ")
            ),
            Self::UnknownProgram { name, known, .. } => {
                write!(
                    f,
                    "unknown name '{name}'; known names: {}",
                    known.join(", ")
                )
            }
            Self::NotDownloaded { program } => write!(
                f,
                "{program} is not downloaded; run 'wasiverse download {program}' first"
            ),
            Self::DownloadFailed { program, reason } => {
                write!(f, "downloading {program} failed: {reason}")
            }
            Self::NotSupported { program, feature } => not_supported(f, program, feature),
            Self::SessionEnded { reason } => write!(f, "the session has ended: {reason}"),
            Self::SnapshotMismatch { reason } => write!(f, "snapshot mismatch: {reason}"),
            Self::SnapshotFailed {
                reason, message, ..
            } => write!(f, "snapshot failed ({reason}): {message}"),
            Self::ToolError { message }
            | Self::SessionBusy { message }
            | Self::ToolDenied { message }
            | Self::Invalid { message }
            | Self::InvalidState { message }
            | Self::InvalidGrant { message } => f.write_str(message),
            Self::Engine(e) => e.fmt(f),
            Self::Io(e) => e.fmt(f),
            Self::Prepare {
                program,
                step,
                reason,
            } => prepare_failed(f, program, step, reason),
            Self::Store(e) => e.fmt(f),
        }
    }
}

fn not_supported(f: &mut fmt::Formatter<'_>, program: &str, feature: &Feature) -> fmt::Result {
    match feature {
        Feature::Sessions { with } => write!(
            f,
            "'{program}' has no sessions; programs with sessions: {}",
            with.join(", ")
        ),
        Feature::Snapshots { use_, with } => {
            let what = match use_ {
                SnapshotUse::StartSession => "so a session of it cannot start from one",
                SnapshotUse::StartRun => "so a run of it cannot start from one",
                SnapshotUse::Snapshot => "so its session cannot be snapshotted",
            };
            write!(
                f,
                "'{program}' has no snapshots, {what}; programs with snapshots: {}",
                with.join(", ")
            )
        }
        Feature::Packages => write!(
            f,
            "'{program}' has no package listing; only 'python' has one today"
        ),
    }
}

fn prepare_failed(
    f: &mut fmt::Formatter<'_>,
    program: &str,
    step: &PrepareStep,
    reason: &str,
) -> fmt::Result {
    match step {
        PrepareStep::Verify => write!(
            f,
            "{program} is in the store but does not match its pins ({reason}); \
             run 'wasiverse download {program}' to fetch it again"
        ),
        PrepareStep::NoFile => write!(f, "the catalog names no file to run for '{program}'"),
        PrepareStep::Load(path) => write!(f, "loading '{}' failed: {reason}", path.display()),
        PrepareStep::Module => write!(f, "preparing the program failed: {reason}"),
        PrepareStep::Library | PrepareStep::Reserved => {
            write!(f, "mounting the library of '{program}' failed: {reason}")
        }
    }
}

impl fmt::Debug for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let variant = match self {
            Self::UnknownProgram { .. } => "UnknownProgram",
            Self::NotDownloaded { .. } => "NotDownloaded",
            Self::DownloadFailed { .. } => "DownloadFailed",
            Self::NotSupported { .. } => "NotSupported",
            Self::SessionEnded { .. } => "SessionEnded",
            Self::SessionBusy { .. } => "SessionBusy",
            Self::SnapshotMismatch { .. } => "SnapshotMismatch",
            Self::SnapshotFailed { .. } => "SnapshotFailed",
            Self::ToolError { .. } => "ToolError",
            Self::ToolDenied { .. } => "ToolDenied",
            Self::Invalid { .. } => "Invalid",
            Self::InvalidState { .. } => "InvalidState",
            Self::Prepare { .. } => "Prepare",
            Self::InvalidGrant { .. } => "InvalidGrant",
            Self::Store(_) => "Store",
            Self::Engine(_) => "Engine",
            Self::Io(_) => "Io",
        };
        write!(f, "{self} [{variant}]")
    }
}

impl std::error::Error for Error {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Store(e) => Some(e),
            Self::Engine(e) => Some(e),
            Self::Io(e) => Some(e),
            _ => None,
        }
    }
}

/// What the code that was to make a snapshot wrote before the snapshot failed.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct SnapshotOutput {
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    /// The code's exit status, when it exited.
    pub exit_code: Option<u8>,
    /// How the code was stopped, when it was.
    pub stopped: Option<crate::StopReason>,
}

impl Error {
    /// The error a caller reads for the engine's `e`.
    pub(crate) fn from_core(e: CoreError) -> Self {
        match e {
            CoreError::SessionEnded { reason } => Self::SessionEnded { reason },
            CoreError::SnapshotMismatch(reason) => Self::SnapshotMismatch { reason },
            // A snapshot over a limit is refused as any other size past its limit is.
            CoreError::SnapshotTooLarge(message) => Self::Invalid { message },
            // A file over a compile limit is refused as any other size past its limit is.
            CoreError::OverCompileLimit(message) => Self::Invalid { message },
            CoreError::SnapshotFailed {
                reason,
                message,
                output,
            } => Self::SnapshotFailed {
                reason,
                message,
                completed: output.map(|o| {
                    Box::new(SnapshotOutput {
                        exit_code: o.termination.exit_code(),
                        stopped: crate::StopReason::of(&o.termination),
                        stdout: o.stdout,
                        stderr: o.stderr,
                    })
                }),
            },
            e @ (CoreError::InvalidGrant(_) | CoreError::InvalidCwd(_)) => Self::InvalidGrant {
                message: e.to_string(),
            },
            CoreError::Artifact(m) => Self::from_store(wasiverse_store::Error::Artifact(m)),
            other => Self::Engine(EngineError(other)),
        }
    }
}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Self::Io(e)
    }
}

// A function of the crate's and not a `From` impl, so the store's type stays out of the public
// API.
impl Error {
    /// The error a caller reads for the store's `e`.
    pub(crate) fn from_store(e: wasiverse_store::Error) -> Self {
        Self::Store(StoreError(e))
    }
}

/// What went wrong in the store: a program's file missing, changed, or not fetched, a compiled
/// module refused, a catalog that could not be read, or the store's folder.
#[derive(Debug)]
pub struct StoreError(pub(crate) wasiverse_store::Error);

impl fmt::Display for StoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(f)
    }
}

impl std::error::Error for StoreError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        self.0.source()
    }
}

#[cfg(test)]
mod snapshot_failed_tests {
    use super::*;

    #[test]
    fn a_snapshot_refused_for_an_open_file_carries_no_output() {
        let refused = Error::from_core(CoreError::SnapshotFailed {
            reason: "open file".to_string(),
            message: "a file is open".to_string(),
            output: None,
        });
        match refused {
            Error::SnapshotFailed {
                reason, completed, ..
            } => {
                assert_eq!(reason, "open file");
                assert_eq!(completed, None);
            }
            other => panic!("not SnapshotFailed: {other:?}"),
        }
    }
}

#[cfg(test)]
mod snapshot_too_large_tests {
    use super::*;

    #[test]
    fn a_snapshot_over_a_limit_is_invalid_in_its_own_words() {
        let words = "snapshot memory size 131072 exceeds the memory limit 65536";
        let refused = Error::from_core(CoreError::SnapshotTooLarge(words.to_string()));
        assert_eq!(refused.code(), "INVALID");
        assert!(
            matches!(&refused, Error::Invalid { message } if message == words),
            "{refused:?}"
        );
        assert_eq!(refused.to_string(), words);
    }
}

#[cfg(test)]
mod engine_kind_tests {
    use super::*;

    fn engine(e: CoreError) -> EngineError {
        match Error::from_core(e) {
            Error::Engine(e) => e,
            other => panic!("not an engine error: {other:?}"),
        }
    }

    #[test]
    fn a_host_file_failure_is_its_own_kind_and_its_detail_is_the_systems_message() {
        let system = std::io::Error::from_raw_os_error(2);
        let said = system.to_string();
        let e = engine(CoreError::Io(system));
        assert_eq!(e.kind(), EngineErrorKind::Io);
        assert_eq!(e.detail(), said);
        assert_eq!(e.to_string(), format!("I/O error: {said}"));
        assert_eq!(Error::Engine(e).code(), "RUNTIME");
    }

    #[test]
    fn a_refused_setting_is_its_own_kind_and_its_detail_is_what_was_refused() {
        let e = engine(CoreError::EngineConfig("too small".to_string()));
        assert_eq!(e.kind(), EngineErrorKind::Config);
        assert_eq!(e.detail(), "too small");
        assert_eq!(e.to_string(), "engine configuration error: too small");
        assert_eq!(Error::Engine(e).code(), "RUNTIME");
    }

    #[test]
    fn every_other_kind_keeps_its_code_and_its_detail_is_its_whole_message() {
        let pool = engine(CoreError::PoolExhausted);
        assert_eq!(pool.kind(), EngineErrorKind::PoolExhausted);
        assert_eq!(pool.detail(), pool.to_string());
        assert_eq!(Error::Engine(pool).code(), "POOL_EXHAUSTED");
        let other = engine(CoreError::Wasmtime("trap".to_string()));
        assert_eq!(other.kind(), EngineErrorKind::Other);
        assert_eq!(other.detail(), "Wasmtime error: trap");
        assert_eq!(Error::Engine(other).code(), "RUNTIME");
    }
}

#[cfg(test)]
mod code_tests {
    use super::*;

    fn prepare(step: PrepareStep) -> Error {
        Error::Prepare {
            program: "jq".to_string(),
            step,
            reason: "why".to_string(),
        }
    }

    #[test]
    fn an_ended_session_has_its_own_code() {
        let ended = Error::SessionEnded {
            reason: "idle".into(),
        };
        assert_eq!(ended.code(), "SESSION_ENDED");
    }

    #[test]
    fn a_program_file_missing_or_off_its_pin_is_not_installed_and_one_that_will_not_load_is_not() {
        assert_eq!(prepare(PrepareStep::Verify).code(), "NOT_DOWNLOADED");
        assert_eq!(prepare(PrepareStep::NoFile).code(), "NOT_DOWNLOADED");
        assert_eq!(
            prepare(PrepareStep::Load("jq.wasm".into())).code(),
            "RUNTIME"
        );
        assert_eq!(prepare(PrepareStep::Reserved).code(), "INVALID_GRANT");
    }

    #[test]
    fn a_store_whose_files_are_missing_or_wrong_is_not_installed() {
        let artifact = wasiverse_store::Error::Artifact("SHA-256 mismatch".to_string());
        assert_eq!(Error::Store(StoreError(artifact)).code(), "NOT_DOWNLOADED");
    }
}

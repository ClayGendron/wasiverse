#![forbid(unsafe_code)]
//! What the crate's own command and bindings need beyond wasiverse: the store and the
//! engine a `Wasiverse` holds, the folder and cache a download fills, and the parts a `Wasiverse`
//! is built from. Nothing here is the library's API; it may change in any release.
//!
//! Nothing here installs into a compile cache a module that the engine did not compile and the
//! built-in catalog does not pin. The engine's cache installs only the built-in catalog's pins,
//! and it loads an entry only as the program the record beside it names, a record it writes
//! itself. A build with the feature `test-switches`, made for tests, also installs
//! another catalog's pins, into a cache folder of the caller's own. Neither build guards against
//! code that writes the cache folder's files itself: whoever may write the folder as its owner
//! may put any module there.

use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::Ordering;

use wasiverse_catalog::CatalogManifest;
use wasiverse_core::error::CoreError;

use crate::front_door::{Stats, Wasiverse};
use crate::{Catalog, EngineError, Error};

pub use crate::store::{default_store, system_cache_folder};
pub use wasiverse_core::SandboxEngine;
pub use wasiverse_core::cache::CacheConfig;
pub use wasiverse_core::config::PoolConfig;
pub use wasiverse_core::platform::{read_file_bytes, read_file_text};
pub use wasiverse_store::ArtifactStore;
/// The longest part of a name, in bytes, that a program can open: a binding's memory source
/// refuses a longer one when it is made.
pub use wasiverse_wasi_p1::MAX_NAME_BYTES;

/// Stop the runs `handle` was given for a caller that leaves its turn, by an interrupt or a
/// cancelled task, before the binding ends the session with [`leave`]. The program stops, and
/// so does the hand-over of its open files, as at a cancel; but a turn whose program had
/// already ended keeps its ending, so the leave, not the cancel, says how the session ends.
pub fn cancel_leaving(handle: &crate::CancelHandle) {
    handle.leave();
}

/// Leave `run` for a caller whose code failed as it answered, as a binding's one-shot call does
/// when its driver throws: the program is stopped and the run stepped to its end here, every
/// later call answered as cancelled without reaching the caller, except a close, which `serve`
/// makes with no commit.
pub fn leave_run(
    run: &mut crate::Run,
    serve: impl FnMut(&str, crate::FsRequest) -> Result<crate::FsReply, crate::FsError>,
) {
    run.leave(serve);
}

/// Give up the event `run` waits on, for a binding whose caller left at a moment it did not
/// choose, and that may not know what it held: an exception can take the place of the event a
/// step gave. The binding steps the run to its end from there, and makes each close it is asked
/// for. No other call is to be made.
pub fn give_up(run: &mut crate::Run) {
    run.give_up();
}

/// Step `run` as [`crate::Run::step`] does, for a binding that waits for the program's sleeps
/// itself, so that a program that sleeps holds none of its threads. Each longer sleep is an
/// [`crate::Event::Sleep`], answered with [`crate::Answer::Slept`] once its time has passed, or
/// sooner when the run was stopped.
pub fn step_handing_out_sleeps(run: &mut crate::Run) -> Result<crate::Next, Error> {
    run.step_as(true)
}

/// As [`step_handing_out_sleeps`], for the turn `session` is in.
pub fn step_turn_handing_out_sleeps(session: &crate::Session) -> Result<crate::Next, Error> {
    session.step_as(true)
}

/// The refusal of `name`, which the catalog of `wv` does not answer to, listing every name and
/// alias it does: what a binding raises for a manual of a name it does not know.
pub fn unknown_name(wv: &Wasiverse, name: &str) -> Error {
    Error::UnknownProgram {
        name: name.to_string(),
        known: store(wv)
            .manifest()
            .alias_map()
            .keys()
            .map(|k| k.to_string())
            .collect(),
        listed: crate::KnownNames::NamesAndAliases,
    }
}

/// A catalog a caller parsed itself, from the form it was given.
pub fn catalog(manifest: CatalogManifest) -> Catalog {
    Catalog::from_manifest(manifest)
}

/// The built-in catalog as the TOML the crate was built with.
pub fn built_in_catalog_toml() -> &'static str {
    wasiverse_catalog::EMBEDDED_MANIFEST_TOML
}

/// The catalog `text` writes as TOML, checked as the built-in one is, for a binding that
/// words a refusal itself: the error is why the text is refused, with no words before it.
pub fn catalog_from_toml(text: &str) -> Result<Catalog, String> {
    CatalogManifest::from_toml_str(text)
        .map(Catalog::from_manifest)
        .map_err(|e| e.to_string())
}

/// The catalog `json` writes, in the shape of the built-in one and checked as it is: it is
/// read, written again as TOML, and read as [`catalog_from_toml`] reads one. The error is why
/// it is refused, with no words before it.
pub fn catalog_from_json(json: &str) -> Result<Catalog, String> {
    let parsed: CatalogManifest = serde_json::from_str(json).map_err(|e| e.to_string())?;
    let text = toml::to_string(&parsed).map_err(|e| e.to_string())?;
    catalog_from_toml(&text)
}

/// A store in the folder `root` that reads `catalog`, to make a `Wasiverse` of with
/// [`from_parts`].
pub fn store_of(root: PathBuf, catalog: Catalog) -> ArtifactStore {
    ArtifactStore::new(root, catalog.into_manifest())
}

pub use crate::program::held_to;

/// An engine error without the words its message puts first to name its kind, for a binding
/// that names the kind with an error type of its own: the system's own message when the host's
/// file system failed, and what was refused when a setting was. For every other kind it is the
/// whole message.
pub fn engine_error_detail(e: &EngineError) -> String {
    e.detail()
}

/// A refused grant's reason without the words the engine's message puts first to name the
/// kind, for a binding that names the kind with an error type of its own; `None` for any other
/// error. A snapshot's own `load` and `save` have always been refused so in the Python library.
pub fn invalid_grant_detail(e: &Error) -> Option<&str> {
    let Error::InvalidGrant { message } = e else {
        return None;
    };
    let kind = CoreError::InvalidGrant(String::new()).to_string();
    Some(message.strip_prefix(kind.as_str()).unwrap_or(message))
}

/// Wait until `session` has ended and return why, or `None` once `backstop` has passed, for a
/// test that waits on the process's timer rather than on a clock. It applies no bound itself.
pub fn wait_ended(session: &crate::Session, backstop: std::time::Duration) -> Option<String> {
    end_watch(session).wait(backstop)
}

/// A handle that waits for a session's end without the session, for a binding that keeps the
/// session behind a lock of its own and must not hold that lock while it waits.
#[derive(Clone)]
pub struct EndWatch(wasiverse_core::session::SharedMachine);

impl EndWatch {
    /// As [`wait_ended`].
    pub fn wait(&self, backstop: std::time::Duration) -> Option<String> {
        self.0.wait_ended(backstop).map(|end| end.to_string())
    }
}

/// End `session` for a binding whose caller left its turn at a moment it did not choose, as a
/// cancelled task does. While the turn is under way this is [`crate::Session::abandon`]; once
/// the turn has ended the session ends with no shutdown, and each file still open on a served
/// mount is closed with no commit.
pub fn leave(session: &crate::Session) {
    session.leave();
}

/// Close `session` as [`crate::Session::close`] does, and give what its shutdown did on the
/// caller's mounts, for a binding that tells its caller of a mount that failed there. The record
/// is empty when this call ran no shutdown. Work under way on another thread is waited for no
/// longer than `longest`. The session may not have ended after that, and it ends as that work
/// is done.
pub fn close(session: &crate::Session, longest: std::time::Duration) -> crate::FileRecord {
    session.close_recorded(longest)
}

/// What a binding unwinds with out of a mount's call when its own caller left in it.
pub use crate::lower::CallerLeft;

/// Do `work` once the process's timer has ended `session`, at its idle time or its lifetime, for
/// a binding that holds bytes of its own for the program's open files. It is done on the timer's
/// thread, so it must be short. An end by a call does not do it.
pub fn at_timed_end(session: &crate::Session, work: impl FnOnce() + Send + 'static) {
    session.shared_machine().at_timed_end(work);
}

/// The handle that waits for `session`'s end.
pub fn end_watch(session: &crate::Session) -> EndWatch {
    EndWatch(session.shared_machine().clone())
}

/// The refusal a forked child is given, for a binding that knows by its own record that a run
/// or a session is another process's.
pub fn fork_refusal() -> Error {
    Error::from_core(wasiverse_core::error::CoreError::ForkAfterEngine)
}

/// The process's counters, as [`Wasiverse::stats`] gives them, for a binding that reads them
/// with no `Wasiverse` at hand.
pub fn stats() -> Stats {
    Stats::now()
}

/// Add `delta` to the count of threads running a tool call, and return the count after it. A
/// binding that runs tools on threads of its own counts them here, so that the process's
/// counters hold every binding's. The count stops at zero.
pub fn adjust_tool_threads(delta: i64) -> u64 {
    let counter = &wasiverse_core::process::process()
        .stats
        .tool_threads_running;
    let change = delta.unsigned_abs();
    if delta >= 0 {
        return counter.fetch_add(change, Ordering::Relaxed) + change;
    }
    let mut current = counter.load(Ordering::Relaxed);
    loop {
        let next = current.saturating_sub(change);
        match counter.compare_exchange_weak(current, next, Ordering::Relaxed, Ordering::Relaxed) {
            Ok(_) => return next,
            Err(actual) => current = actual,
        }
    }
}

/// The process's counters only grow while it lives: no call sets them back, in any build, and a
/// test counts from what it reads first.
///
/// ```compile_fail,E0425
/// wasiverse::internal::reset_stats_for_test();
/// ```
#[cfg(doctest)]
struct NoCallSetsTheCountersBack;

/// What [`on_warning`] calls with a warning's category and its message.
pub type OnWarning = Box<dyn Fn(&str, &str) + Send + Sync>;

/// Call `f` with the category and the message of each warning the engine gives, whatever its
/// category, where [`Wasiverse::on_cache_warning`] passes on the cache's alone; `None` stops
/// the calls. The process has one such function: a later call, or a call of
/// [`Wasiverse::on_cache_warning`], replaces it. No lock of the engine is held while `f` runs.
pub fn on_warning(f: Option<OnWarning>) {
    wasiverse_core::process::set_warning_sink(f.map(|f| {
        Arc::new(move |warning: wasiverse_core::process::Warning| {
            f(warning.category, &warning.message);
        }) as wasiverse_core::process::WarningSink
    }));
}

/// The package listing over a store, for the command, which reads a store without a `Wasiverse`.
pub mod listing {
    pub use crate::listing::{check_listed, packages};
}

/// Let a catalog other than the built-in one put the compiled modules it pins into `wv`'s
/// cache, for tests; the cache must be a folder of the caller's own. Only a build made for
/// tests has it.
#[cfg(feature = "test-switches")]
pub fn allow_test_catalog_modules(wv: &mut Wasiverse) -> Result<(), Error> {
    wv.allow_test_catalog_modules()
}

/// A `Wasiverse` over `store`, with an engine made from `pool` and `cache` as the command and the
/// bindings choose them; it protects the store's folder as every `Wasiverse` does.
pub fn from_parts(
    store: ArtifactStore,
    pool: PoolConfig,
    cache: CacheConfig,
) -> Result<Wasiverse, Error> {
    Wasiverse::from_parts(store, pool, cache)
}

/// The store a `Wasiverse` reads.
pub fn store(wv: &Wasiverse) -> &ArtifactStore {
    wv.store()
}

/// The engine that runs a `Wasiverse`'s programs when no determinism asks for another.
pub fn engine(wv: &Wasiverse) -> &SandboxEngine {
    wv.engine()
}

/// Whether a download by this `Wasiverse` installs precompiled modules into its engine's
/// cache: for the built-in catalog with a cache folder, or in a build made for tests for another
/// catalog the caller allowed.
#[cfg(feature = "download")]
pub fn installs_precompiled(wv: &Wasiverse) -> bool {
    wv.installs_precompiled()
}

/// How many files a download of the program `name` by this `Wasiverse` fetches, and their size
/// in bytes, counting a precompiled module only where the download would install one.
#[cfg(feature = "download")]
pub fn files_to_fetch(
    wv: &Wasiverse,
    name: &str,
    cpu_profile: &str,
) -> Result<(usize, u64), wasiverse_store::Error> {
    let cache = crate::store::EngineCache(wv.engine().module_cache());
    let cache = wv.installs_precompiled().then_some(&cache);
    wv.store()
        .files_to_fetch(name, cache.map(|c| c as _), cpu_profile)
}

#![forbid(unsafe_code)]
//! The library's `Wasiverse`: download a catalog program, run it by name or run a module of the
//! caller's own, open a session of a program, make a snapshot, and list the packages a program
//! carries.

use crate::drive::Run;
use crate::error::Error;
use crate::listing::{self, Package};
use crate::lower::{PythonOptions, Started, Target};
use crate::options::{OutputStream, RunOptions, SessionOptions};
use crate::program::{self, FileCheck};
use crate::session::Session;
#[cfg(feature = "download")]
use crate::snapshot::DownloadedFile;
use crate::snapshot::Snapshot;
use std::path::PathBuf;
use std::sync::OnceLock;
use std::time::Instant;
use wasiverse_core::SandboxEngine;
use wasiverse_core::cache::CacheConfig;
use wasiverse_core::config::{Entrypoint, PoolConfig};
use wasiverse_core::grants::GrantJudgeContext;
use wasiverse_store::ArtifactStore;
use wasiverse_wasi_p1::FileRecord;

use crate::{Catalog, Program};

/// Where a download reads the release's files.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub enum DownloadFrom<'a> {
    /// The catalog's release, or the mirror `$WASIVERSE_BASE_URL` names.
    Release,
    /// A mirror at this base URL, which must be `https://` or a loopback address.
    Mirror(&'a str),
    /// A folder that holds the release's files by their asset names. No socket is opened.
    Folder(&'a std::path::Path),
}

/// The instances a pooled `Wasiverse` keeps ready.
const POOLED_INSTANCES: u32 = 16;
/// The largest memory of a pooled instance: 1 GiB.
const POOLED_MEMORY_BYTES: usize = 1 << 30;

/// A store of downloaded programs and an engine that runs them.
///
/// ```no_run
/// use wasiverse::{RunOptions, Wasiverse};
///
/// let wv = Wasiverse::new()?;
/// wv.download(&["jq"])?;
/// let done = wv.run("jq", &["-n", "[1,2]|add"], RunOptions::default())?;
/// assert_eq!(done.stdout, b"3\n");
/// # Ok::<(), wasiverse::Error>(())
/// ```
pub struct Wasiverse {
    store: ArtifactStore,
    engine: SandboxEngine,
    /// The engine of the runs that canonicalize NaNs, made at the first one.
    nan_engine: OnceLock<SandboxEngine>,
    /// What the engines are made from.
    pool: PoolConfig,
    cache: CacheConfig,
    /// The caller's folders no writable grant may reach.
    protected: Vec<PathBuf>,
    /// Whether a catalog other than the built-in one may put compiled modules in the engine's
    /// cache, which the caller has said is a folder of its own. Only a build made for tests
    /// has it.
    #[cfg(feature = "test-switches")]
    test_catalog_cache: bool,
}

/// How a run or a turn ended and what it wrote.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Completed {
    /// The program's exit status, or `None` when it was stopped.
    pub exit_code: Option<u8>,
    /// Why the program was stopped, or `None` when it exited.
    pub stopped: Option<crate::StopReason>,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    /// Instructions the program used, or `None` when an interrupt stopped it mid-count.
    pub fuel_used: Option<u64>,
    /// The streams that reached their byte limit.
    pub truncated: Vec<OutputStream>,
    /// The hash of the snapshot the run or the session started from, or `None`.
    pub snapshot_memory_sha256: Option<String>,
    /// The file calls the run made under its mounts, the faults, and the writes refused.
    pub files: FileRecord,
    /// Every tool frame the program sent, when the run served tools.
    pub tools: Option<crate::tools::ToolRecord>,
    /// The value of Python's last expression, when results are on and it sent one.
    pub value: Option<crate::results::Display>,
    /// Each other display Python sent, in order, when results are on.
    pub displays: Vec<crate::results::Display>,
    /// Whether a display was refused for want of room, left unkept, or cut by the program.
    pub displays_truncated: bool,
    /// The most memory the program held, in bytes: its WebAssembly memories and tables at
    /// their largest, the same number on every platform, or 0 when it did not start. A turn
    /// counts from the session's start, since a program's memory never shrinks.
    pub peak_memory_bytes: usize,
}

/// Where a `Wasiverse` keeps programs and compiled modules, and how it makes instances.
#[derive(Debug, Clone, Default)]
#[non_exhaustive]
pub struct WasiverseOptions {
    /// The store's folder; `None` is `$WASIVERSE_STORE`, else the platform's folder.
    pub store: Option<PathBuf>,
    /// A catalog in place of the built-in one.
    pub catalog: Option<Catalog>,
    /// Where compiled modules are kept.
    pub cache: Cache,
    /// Load a compiled program from a cache copied from another folder or host when its bytes are
    /// the ones its record names. Off by default: a copied cache is not loaded, and each program
    /// is compiled again. A compiled program is native code, so with this on a copied cache is as
    /// trusted as a program you run: copy only a cache you made, from a place only you can write.
    pub trust_copied_cache: bool,
    /// Keep instances ready in a pool, each of at most 1 GiB, rather than make each on demand. It
    /// does nothing in a build without the crate's feature `pooling`, which is on by default.
    pub pooling: bool,
    /// Host folders no writable grant may reach, beside the store, the default store, and the
    /// compile caches, which are always kept: a binding's own folder, for one.
    pub protected: Vec<PathBuf>,
}

/// Where a `Wasiverse` keeps the modules it compiles.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
#[non_exhaustive]
pub enum Cache {
    /// `$WASIVERSE_CACHE`, else the platform's cache folder.
    #[default]
    Default,
    /// A folder of the caller's own.
    Folder(PathBuf),
    /// Nowhere: every module is compiled at its first use in the process.
    Off,
}

/// What [`Wasiverse::make_snapshot`] makes a snapshot from.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub enum SnapshotFrom {
    /// Code the program runs once.
    Code(String),
    /// Python's packages, by distribution name, imported once.
    Packages(Vec<String>),
    /// Every package Python's listing names, imported once.
    AllPackages,
}

impl From<&str> for SnapshotFrom {
    fn from(code: &str) -> Self {
        Self::Code(code.to_string())
    }
}

impl From<String> for SnapshotFrom {
    fn from(code: String) -> Self {
        Self::Code(code)
    }
}

/// The process's counters: modules compiled, loaded from the cache and written to it, snapshots
/// made and started from, sessions open now, and the tool calls running.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub struct Stats {
    pub compiled: u64,
    pub loaded_from_cache: u64,
    pub written_to_cache: u64,
    pub snapshots_made: u64,
    pub snapshot_starts: u64,
    pub sessions_open: u64,
    /// Threads running a tool call now, Python's and wasiverse's alike.
    pub tool_threads_running: u64,
    /// Tool calls answered without waiting for them, as timed out or cancelled, that have not
    /// ended yet, across every run and session. While 64 are running, every run's next call is
    /// refused as timed out. A call already started when the count reaches 64 may still be left
    /// running, so the count can pass 64 by the calls in flight. A run or session dropped
    /// without saying its calls ended stops counting them.
    pub tool_calls_left_running: u64,
}

impl Wasiverse {
    /// The default store (`$WASIVERSE_STORE`, else the platform's folder) with the built-in
    /// catalog, and an engine with the default compiled-module cache (`$WASIVERSE_CACHE`, else
    /// the platform's folder). A download reads `$WASIVERSE_BASE_URL` for a mirror.
    pub fn new() -> Result<Self, Error> {
        Self::with_options(WasiverseOptions::default())
    }

    /// The store's folder a `Wasiverse` uses when none is named: `$WASIVERSE_STORE`, else the
    /// platform's folder.
    pub fn default_store_folder() -> Result<PathBuf, Error> {
        crate::store::default_store_folder()
    }

    /// The compiled-module cache's folder a `Wasiverse` uses when none is named:
    /// `$WASIVERSE_CACHE`, else the platform's folder, or `None` where the platform has none.
    pub fn default_cache_folder() -> Option<PathBuf> {
        crate::store::default_cache_folder()
    }

    /// Call `f` with the message of each warning about the compiled-module cache, such as a cache
    /// folder others may open, which is then not used. The process has one such function; a later
    /// call replaces it.
    pub fn on_cache_warning(f: impl Fn(&str) + Send + Sync + 'static) {
        wasiverse_core::process::set_warning_sink(Some(std::sync::Arc::new(
            move |warning: wasiverse_core::process::Warning| {
                if warning.category == "cache" {
                    f(&warning.message);
                }
            },
        )));
    }

    /// A `Wasiverse` over the store, the catalog and the cache `opts` name.
    pub fn with_options(opts: WasiverseOptions) -> Result<Self, Error> {
        let store = match &opts.store {
            Some(dir) => ArtifactStore::embedded_at(dir.clone()).map_err(Error::from_store)?,
            None => crate::store::default_store()?,
        };
        let store = match opts.catalog {
            Some(catalog) => {
                ArtifactStore::new(store.root().to_path_buf(), catalog.into_manifest())
            }
            None => store,
        };
        let protected = opts.protected;
        let mut pool = if opts.pooling {
            PoolConfig::default()
        } else {
            PoolConfig::on_demand()
        };
        pool.total_core_instances = POOLED_INSTANCES;
        pool.max_memory_size = POOLED_MEMORY_BYTES;
        let default_cache = CacheConfig {
            trust_copied_cache: opts.trust_copied_cache,
            ..CacheConfig::default()
        };
        let cache = match opts.cache {
            Cache::Default => default_cache,
            Cache::Folder(dir) => CacheConfig {
                dir: Some(dir),
                ..default_cache
            },
            Cache::Off => CacheConfig {
                dir: None,
                allow_system_cache: false,
                ..default_cache
            },
        };
        let mut door = Self::from_parts(store, pool, cache)?;
        door.protected = protected;
        Ok(door)
    }

    /// A `Wasiverse` over a store, from the engine settings the command and the bindings choose.
    pub(crate) fn from_parts(
        store: ArtifactStore,
        pool: PoolConfig,
        cache: CacheConfig,
    ) -> Result<Self, Error> {
        let engine = SandboxEngine::new(pool.clone(), cache.clone()).map_err(Error::from_core)?;
        Ok(Self {
            store,
            engine,
            nan_engine: OnceLock::new(),
            pool,
            cache,
            protected: Vec::new(),
            #[cfg(feature = "test-switches")]
            test_catalog_cache: false,
        })
    }

    /// The engine a run with `determinism` uses: the one that canonicalizes NaNs when it asks.
    pub(crate) fn engine_for(
        &self,
        determinism: &crate::Determinism,
    ) -> Result<&SandboxEngine, Error> {
        if !determinism.canonicalize_nans || self.pool.canonicalize_nans {
            return Ok(&self.engine);
        }
        if let Some(engine) = self.nan_engine.get() {
            return Ok(engine);
        }
        let pool = PoolConfig {
            canonicalize_nans: true,
            ..self.pool.clone()
        };
        let made = SandboxEngine::new(pool, self.cache.clone()).map_err(Error::from_core)?;
        Ok(self.nan_engine.get_or_init(|| made))
    }

    /// The judge of a run's grants: `base`, with the store, the default store, and the caller's
    /// protected folders kept from writable grants, and other runs' private roots kept from
    /// every grant. `own` is the call's own private root.
    pub(crate) fn judge(
        &self,
        mut base: GrantJudgeContext,
        own: Option<&crate::private_root::Scratch>,
    ) -> GrantJudgeContext {
        base.private_roots = Some(crate::private_root::Scratch::place(own));
        let store = self.store.root().to_path_buf();
        let default = wasiverse_core::platform::default_artifacts_dir();
        for dir in std::iter::once(store).chain(default) {
            if !base.artifacts_dirs.contains(&dir) {
                let label = format!("the program store ({})", dir.display());
                base.extra_protected_dirs.push((label, dir));
            }
        }
        for dir in &self.protected {
            let label = format!("a folder the caller protects ({})", dir.display());
            base.extra_protected_dirs.push((label, dir.clone()));
        }
        base
    }

    /// The folder of the store.
    pub fn store_folder(&self) -> &std::path::Path {
        self.store.root()
    }

    /// Let a catalog other than the built-in one put the compiled modules it pins into the
    /// engine's cache, for tests. The cache must be a folder of the caller's own, apart from
    /// every default cache; without this, a download with such a catalog compiles nothing
    /// ahead. A cache entry does not record who put it there, and the engine loads it as native
    /// code, so only a build made for tests has this.
    #[cfg(feature = "test-switches")]
    pub(crate) fn allow_test_catalog_modules(&mut self) -> Result<(), Error> {
        let Some(dir) = self.engine.module_cache().cache_dir() else {
            return Err(crate::options::invalid(
                "allow_test_catalog_modules needs an engine with a cache folder of its own",
            ));
        };
        wasiverse_core::grants::check_test_catalog_cache_dir(dir).map_err(Error::from_core)?;
        self.test_catalog_cache = true;
        Ok(())
    }

    /// Whether a download may install compiled modules: only into a cache folder, and then the
    /// built-in catalog's always. Another catalog's only in a build made for tests, when the
    /// caller allowed it for a cache of its own.
    #[cfg(feature = "download")]
    pub(crate) fn installs_precompiled(&self) -> bool {
        if self.engine.module_cache().cache_dir().is_none() {
            return false;
        }
        let attested = self.store.has_built_in_catalog();
        #[cfg(feature = "test-switches")]
        let attested = attested || self.test_catalog_cache;
        attested
    }

    pub(crate) fn store(&self) -> &ArtifactStore {
        &self.store
    }

    pub(crate) fn engine(&self) -> &SandboxEngine {
        &self.engine
    }

    /// Fetch each named program (a name or an alias), check every file against its pin and keep
    /// it in the store. A program already in place is checked and left alone, with no request.
    /// An empty list is an error.
    #[cfg(feature = "download")]
    pub fn download(&self, names: &[&str]) -> Result<Vec<DownloadedFile>, Error> {
        self.download_with(names, DownloadFrom::Release, &mut |_, _, _| {})
    }

    /// Install each named program from `folder`, which holds the release's files by their asset
    /// names, as [`Wasiverse::download`] installs it from the release: every file is checked
    /// against its pin, and no socket is opened.
    #[cfg(feature = "download")]
    pub fn download_from(
        &self,
        names: &[&str],
        folder: &std::path::Path,
    ) -> Result<Vec<DownloadedFile>, Error> {
        self.download_with(names, DownloadFrom::Folder(folder), &mut |_, _, _| {})
    }

    /// Install each named program as [`Wasiverse::download`] does, from the release, a mirror,
    /// or a folder, as `from` says. `progress` is called as each file arrives, with the
    /// program's name, the bytes fetched, and the bytes in all.
    #[cfg(feature = "download")]
    pub fn download_with(
        &self,
        names: &[&str],
        from: DownloadFrom<'_>,
        progress: &mut dyn FnMut(&str, u64, u64),
    ) -> Result<Vec<DownloadedFile>, Error> {
        use wasiverse_store::download::DownloadSource;
        let source = match from {
            DownloadFrom::Release => DownloadSource::Url(None),
            DownloadFrom::Mirror(url) => DownloadSource::Url(Some(url)),
            DownloadFrom::Folder(folder) => DownloadSource::Folder(folder),
        };
        let manifest = self.store.manifest();
        if names.is_empty() {
            return Err(Error::UnknownProgram {
                name: String::new(),
                known: program::known_programs(manifest),
                listed: crate::error::KnownNames::Programs,
            });
        }
        let mut canonical: Vec<String> = Vec::new();
        for name in names {
            let entry = program::resolve(manifest, name)?;
            if !canonical.contains(&entry.name) {
                canonical.push(entry.name);
            }
        }
        let cache = crate::store::EngineCache(self.engine.module_cache());
        let cache = self.installs_precompiled().then_some(&cache);
        let profile = self.engine.pool_config().cpu_profile.clone();
        let mut files = Vec::new();
        for name in &canonical {
            files.extend(
                self.store
                    .download_program_from(
                        name,
                        source,
                        cache.map(|c| c as _),
                        &profile,
                        &mut |done, total| progress(name, done, total),
                    )
                    .map_err(|e| download_failed(name, e))?
                    .into_iter()
                    .map(DownloadedFile::of),
            );
        }
        Ok(files)
    }

    /// Run the catalog program `program` (a name or an alias) with `args` after its name, and
    /// wait for it to end, answering each event from the callbacks in `opts`. It never downloads:
    /// a program not in the store fails with [`Error::NotDownloaded`].
    pub fn run(&self, program: &str, args: &[&str], opts: RunOptions) -> Result<Completed, Error> {
        self.start(program, args, opts)?.finish()
    }

    /// Start the catalog program `program` as [`Wasiverse::run`] does, and hand back the run to
    /// step by hand.
    pub fn start(&self, program: &str, args: &[&str], opts: RunOptions) -> Result<Run, Error> {
        let argv: Vec<String> = args.iter().map(|a| a.to_string()).collect();
        let call = crate::lower::Call::of_run(&opts, &argv);
        let entry =
            crate::lower::refuse_program_call(self.store.manifest(), Target::Run(program), &call)?;
        // The two options that are a module's alone, refused once the program is known.
        if opts.entrypoint != crate::options::Entrypoint::Command {
            return Err(crate::options::invalid(
                "entrypoint is for a WebAssembly file of your own; a catalog program starts where \
                 its catalog says",
            ));
        }
        if opts.allow_host_call {
            return Err(crate::options::invalid(
                "allow_host_call is for a WebAssembly file of your own; a catalog program's entry \
                 says whether it may make host calls",
            ));
        }
        let python = PythonOptions {
            import_path: &opts.import_path,
            local_imports: opts.local_imports,
            results: opts.results,
        };
        python.check_store(&self.store, &entry)?;
        let limits = crate::lower::program_limits(&self.store, &opts)?;
        let mut guest_args = python.run_args();
        guest_args.extend(argv);
        let python_judge = python.judge(&opts.grants);
        let engine = self.engine_for(&opts.determinism)?;
        let mut started = Started::new(opts, guest_args)?;
        if started.is_cancelled() {
            return Ok(started.into_cancelled_run());
        }
        let judge = self.judge(python_judge, started.scratch.as_ref());
        let prepared = program::prepare_run_judged(
            engine,
            &self.store,
            program,
            &started.grants,
            &judge,
            &mut started.cfg,
            started.snapshot.as_ref(),
            started.writable_home,
            limits,
        )?;
        started.into_run(engine, prepared.pre, Some(prepared.grant_guard))
    }

    /// Run a WebAssembly module of the caller's own and wait for it to end. `args` is the whole
    /// argument list the module sees, its own name first.
    pub fn run_wasm(
        &self,
        wasm: &[u8],
        args: &[&str],
        opts: RunOptions,
    ) -> Result<Completed, Error> {
        self.start_wasm(wasm, args, opts)?.finish()
    }

    /// Start a module of the caller's own as [`Wasiverse::run_wasm`] does, and hand back the run
    /// to step by hand.
    pub fn start_wasm(&self, wasm: &[u8], args: &[&str], opts: RunOptions) -> Result<Run, Error> {
        // Nothing stops a compile once it starts, so the call's time limit runs from here.
        let began = Instant::now();
        if !opts.import_path.is_empty() || opts.local_imports {
            return Err(crate::options::invalid(
                "import_path= and local_imports= are for the Python program alone",
            ));
        }
        if opts.results.is_on() {
            return Err(crate::options::invalid(
                "results= is for the Python program alone, not a WebAssembly file of your own",
            ));
        }
        if opts.snapshot.is_some() {
            return Err(crate::options::invalid(
                "a snapshot starts a catalog program, not a WebAssembly file of your own",
            ));
        }
        let entrypoint = match &opts.entrypoint {
            crate::options::Entrypoint::Command => Entrypoint::Command,
            crate::options::Entrypoint::Reactor => Entrypoint::ReactorRun,
            crate::options::Entrypoint::Export(name) if name.is_empty() => {
                return Err(crate::options::invalid("entrypoint must not be empty"));
            }
            crate::options::Entrypoint::Export(name) => Entrypoint::NamedExport(name.clone()),
        };
        let argv: Vec<String> = args.iter().map(|a| a.to_string()).collect();
        crate::lower::refuse_module_call(&crate::lower::Call::of_run(&opts, &argv))?;
        let limits = crate::lower::compile_limits(wasm, &opts)?;
        let engine = self.engine_for(&opts.determinism)?;
        let links_door = opts.allow_host_call;
        let mut started = Started::new(opts, argv)?;
        started.cfg.entrypoint = entrypoint;
        let links_door = links_door || started.cfg.host_door_enabled;
        if started.is_cancelled() {
            return Ok(started.into_cancelled_run());
        }
        let pre = engine
            .prepare_arbitrary_wasm(wasm, links_door, Some(&limits))
            .map_err(Error::from_core)?;
        started.spend(began.elapsed());
        let judge = self.judge(GrantJudgeContext::default(), started.scratch.as_ref());
        let (mounts, guard) = engine
            .prepare_host_grants(&started.grants, &judge)
            .map_err(Error::from_core)?;
        started.cfg.mounts.extend(mounts);
        started.into_run(engine, pre, Some(guard))
    }

    /// Open a session of the catalog program `program` (a name or an alias): one live instance
    /// kept across turns. Its catalog entry must say it has sessions; the refusal lists those
    /// that do. With `opts.snapshot`, the session starts from that snapshot.
    pub fn open_session(&self, program: &str, opts: SessionOptions) -> Result<Session, Error> {
        Session::open(self, program, opts, FileCheck::Remembered)
    }

    /// Run code in a new session of `program` and keep its memory as a snapshot, for a session
    /// or a run to start from. `from` is the code, or the packages to import: a `&str` is code.
    /// Its timeout is ten minutes unless `opts` names another, since importing many packages
    /// takes longer than a turn.
    /// Code that fails is refused with [`Error::SnapshotFailed`]. Packages are Python's alone,
    /// named by distribution; a name its listing lacks that is a Python identifier is imported
    /// as itself.
    pub fn make_snapshot(
        &self,
        program: &str,
        from: impl Into<SnapshotFrom>,
        opts: SessionOptions,
    ) -> Result<Snapshot, Error> {
        let opts = with_snapshot_deadline(opts);
        let code = match from.into() {
            SnapshotFrom::Code(code) => code,
            SnapshotFrom::Packages(names) => {
                let names: Vec<&str> = names.iter().map(String::as_str).collect();
                self.package_code(program, Some(&names), &opts)?
            }
            SnapshotFrom::AllPackages => self.package_code(program, None, &opts)?,
        };
        crate::session::make_snapshot(self, program, &code, opts)
    }

    /// The code that imports the packages, read from the program's listing once the call's own
    /// refusals are made: the listing is a file of the store.
    fn package_code(
        &self,
        program: &str,
        packages: Option<&[&str]>,
        opts: &SessionOptions,
    ) -> Result<String, Error> {
        listing::check_listed(self.store.manifest(), program)?;
        listing::check_packages(packages)?;
        let call = crate::lower::Call::of_session(opts);
        let target = Target::Snapshot(program, None);
        crate::lower::refuse_program_call(self.store.manifest(), target, &call)?;
        let listed = self.packages(program)?;
        let starts = listing::snapshot_imports(&self.store)?;
        listing::package_imports(&listed, &starts, packages)
    }

    /// Check that `image` can start a session here, and a run of any program but `js` and `perl`,
    /// whose snapshots start sessions alone: the program it names is in the store with the same
    /// files that made it. A changed file is refused, as a start from it would be.
    pub fn check_snapshot(&self, image: &Snapshot) -> Result<(), Error> {
        program::check_snapshot(&self.store, image)
    }

    /// The packages the program `program` carries, by name, read without starting it. Only
    /// Python has a listing; another program and an unknown name are refused.
    pub fn packages(&self, program: &str) -> Result<Vec<Package>, Error> {
        listing::packages(&self.store, program)
    }

    /// Every catalog program, by name, and whether the store holds it.
    pub fn catalog(&self) -> Vec<Program> {
        program::catalog(&self.store)
    }

    /// The manual of any name the catalog answers to, whether or not it is installed.
    pub fn manual(&self, name: &str) -> Option<&'static str> {
        self.store.manifest().manual(name)
    }

    /// The process's counters, shared by every `Wasiverse` in it.
    pub fn stats(&self) -> Stats {
        Stats::now()
    }
}

impl Stats {
    /// The process's counters as they stand.
    pub(crate) fn now() -> Self {
        let s = wasiverse_core::process::stats();
        Self {
            compiled: s.compiled,
            loaded_from_cache: s.loaded,
            written_to_cache: s.written,
            snapshots_made: s.snapshots_made,
            snapshot_starts: s.snapshot_starts,
            sessions_open: s.sessions_open,
            tool_threads_running: s.tool_threads_running,
            tool_calls_left_running: s.tool_calls_left_running,
        }
    }
}

/// `opts` with the limit on making a snapshot in place of a turn's.
fn with_snapshot_deadline(mut opts: SessionOptions) -> SessionOptions {
    opts.timeout = opts.snapshot_timeout;
    opts
}

impl Started {
    /// Whether the caller cancelled the run already. Nothing is compiled for it then: nothing
    /// stops a compile once it starts, and the caller waits for no result of the program's.
    fn is_cancelled(&self) -> bool {
        self.setup
            .cancel
            .as_ref()
            .is_some_and(crate::CancelHandle::is_cancelled)
    }

    fn into_cancelled_run(self) -> Run {
        Run::never_started(self.setup, self.callbacks, self.scratch)
    }

    fn into_run(
        mut self,
        engine: &SandboxEngine,
        pre: wasiverse_core::wasmtime::InstancePre<wasiverse_core::step::StoreState>,
        guard: Option<wasiverse_core::grants::ActiveGrantGuard>,
    ) -> Result<Run, Error> {
        self.setup.deadline_at = self
            .cfg
            .deadline
            .and_then(|d| Instant::now().checked_add(d));
        let machine = engine
            .start_step_machine(pre, self.cfg)
            .map_err(Error::from_core)?;
        Ok(
            Run::new(machine, guard, self.setup, self.callbacks, self.scratch)
                .out_of_time(self.out_of_time),
        )
    }
}

/// Wasiverse's error for a store's failure in a download of `program`: a file that could not
/// be fetched or kept is the download's own failure; any other keeps the store's error.
#[cfg(feature = "download")]
fn download_failed(program: &str, e: wasiverse_store::Error) -> Error {
    match e {
        wasiverse_store::Error::Download(reason) => Error::DownloadFailed {
            program: program.to_string(),
            reason,
        },
        other => Error::from_store(other),
    }
}

#[cfg(all(test, feature = "download"))]
mod tests {
    use super::*;
    use wasiverse_catalog::CatalogManifest;

    fn front_door(manifest: CatalogManifest, cache_dir: Option<&std::path::Path>) -> Wasiverse {
        let store = tempfile::TempDir::new().unwrap();
        Wasiverse::with_options(WasiverseOptions {
            store: Some(store.path().to_path_buf()),
            catalog: Some(Catalog::from_manifest(manifest)),
            cache: cache_dir.map_or(Cache::Off, |d| Cache::Folder(d.to_path_buf())),
            ..WasiverseOptions::default()
        })
        .unwrap()
    }

    #[test]
    fn only_the_built_in_catalog_installs_compiled_modules_into_a_folder() {
        let embedded = CatalogManifest::embedded().unwrap();
        let cache = tempfile::TempDir::new().unwrap();
        assert!(front_door(embedded.clone(), Some(cache.path())).installs_precompiled());
        // With the cache off there is no folder to install into, whatever the catalog.
        assert!(!front_door(embedded.clone(), None).installs_precompiled());
        let mut other = embedded;
        other.release_tag = "v0.0.0-test".to_string();
        assert!(!front_door(other, Some(cache.path())).installs_precompiled());
    }

    #[cfg(feature = "test-switches")]
    #[test]
    fn a_build_made_for_tests_lets_another_catalog_install_into_a_cache_of_the_callers_own() {
        let mut other = CatalogManifest::embedded().unwrap();
        other.release_tag = "v0.0.0-test".to_string();
        let cache = tempfile::TempDir::new().unwrap();
        let mut wv = front_door(other.clone(), Some(cache.path()));
        assert!(!wv.installs_precompiled());
        wv.allow_test_catalog_modules().unwrap();
        assert!(wv.installs_precompiled());
        let mut no_cache = front_door(other, None);
        assert!(no_cache.allow_test_catalog_modules().is_err());
        assert!(!no_cache.installs_precompiled());
    }
}

#[cfg(test)]
mod snapshot_timeout {
    use super::*;
    use std::time::Duration;

    #[test]
    fn a_snapshot_waits_ten_minutes_unless_the_caller_names_a_deadline() {
        let made = with_snapshot_deadline(SessionOptions::default());
        assert_eq!(made.timeout, Some(Duration::from_secs(600)));
        for named in [
            Some(Duration::from_secs(5)),
            Some(Duration::from_secs(60)),
            None,
        ] {
            let opts = SessionOptions {
                snapshot_timeout: named,
                ..SessionOptions::default()
            };
            assert_eq!(with_snapshot_deadline(opts).timeout, named);
        }
    }
}

#![forbid(unsafe_code)]
//! How the caller's options become the engine's: grants, mounts and the caller's providers, the
//! private root folder, and Python's import path and local imports.

use crate::drive::{Callbacks, HostSetup};
use crate::error::Error;
use crate::error::SnapshotUse;
use crate::options::{
    Grant, HandleFileProvider, Limits, Mount, MountSource, OnHostCall, Root, invalid,
};
use crate::options::{RunOptions, SessionOptions};
use crate::private_root::Scratch;
use crate::results::ResultHost;
use crate::snapshot::Snapshot;
use crate::tools::ToolHost;
use crate::tools::{Gate, Tool};
use std::collections::{BTreeMap, BTreeSet};
use std::panic::AssertUnwindSafe;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use wasiverse_catalog::{CatalogManifest, ProgramEntry};
use wasiverse_core::config::HostGrant;
use wasiverse_core::config::{Entrypoint, OutputConfig, RunConfig};
use wasiverse_core::error::CoreError;
use wasiverse_core::grants::GrantJudgeContext;
use wasiverse_core::platform;
use wasiverse_core::wasm_limits::{WasmLimits, check_wasm_limits};
use wasiverse_store::ArtifactStore;
use wasiverse_wasi_p1::{
    Errno, FsError, FsReply, FsRequest, MAX_NAME_BYTES, MAX_PATH_BYTES, MemFs, MountBackend,
    MountSpec, StagedByteBudget, ZipFs,
};

/// The program's argument that turns on Python's local imports.
const LOCAL_IMPORTS_FLAG: &str = "-Xhost-local-imports";

/// The path Python's interpreter expects to live at, as its first argument.
pub(crate) const PYTHON_ARGV0: &str = "/usr/local/bin/python.wasm";

/// The caller's mounts the engine hands back as file operations, by the engine's mount number:
/// where each is mounted, and the provider that serves it.
#[derive(Default, Clone)]
pub(crate) struct ProviderTable {
    pub(crate) by_id: BTreeMap<u32, (String, Arc<dyn HandleFileProvider>)>,
    /// The providers whose call panicked, by address, shared by every copy of the table: the
    /// session's turns, its shutdown, and the events handed out. Nothing reaches one of them
    /// again, at any path it is mounted at, since a provider that panicked may hold its state
    /// half changed, and a second panic while the first unwinds would end the process.
    panicked: Arc<std::sync::Mutex<BTreeSet<usize>>>,
}

impl ProviderTable {
    pub(crate) fn path_of(&self, id: u32) -> Option<&str> {
        self.by_id.get(&id).map(|(path, _)| path.as_str())
    }

    /// Whether the open files of the mount `id` are copies that only the program changes.
    pub(crate) fn copies_open_files(&self, id: u32) -> bool {
        self.by_id
            .get(&id)
            .is_some_and(|(_, provider)| provider.copies_open_files())
    }

    fn provider_at(&self, path: &str) -> Option<&Arc<dyn HandleFileProvider>> {
        self.by_id
            .values()
            .find(|(p, _)| p == path)
            .map(|(_, provider)| provider)
    }

    fn panicked(&self) -> std::sync::MutexGuard<'_, BTreeSet<usize>> {
        self.panicked
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    /// The address that names the provider mounted at `path`.
    fn address_at(&self, path: &str) -> Option<usize> {
        self.provider_at(path)
            .map(|provider| Arc::as_ptr(provider).cast::<()>() as usize)
    }

    /// Whether the provider mounted at `path` panicked, and is called no more.
    pub(crate) fn called_no_more(&self, path: &str) -> bool {
        self.address_at(path)
            .is_some_and(|at| self.panicked().contains(&at))
    }

    /// Call the provider mounted at `path` no more, at any path.
    pub(crate) fn mark_panicked(&self, path: &str) {
        if let Some(at) = self.address_at(path) {
            self.panicked().insert(at);
        }
    }

    /// The failure of a call to the mount at `path`, whose provider panicked, made without
    /// calling it.
    pub(crate) fn refusal(path: &str) -> FsError {
        FsError::fault(
            Errno::Io,
            format!("the provider of the mount at {path} panicked, and is called no more"),
        )
    }

    /// Serve `request` with the mount at `path`. A call to a path no mount of the caller's is at
    /// fails with ENOSYS, and one to a mount that panicked fails without reaching it. A panic
    /// in this call is caught here and marks the mount.
    pub(crate) fn serve(
        &self,
        path: &str,
        request: FsRequest,
    ) -> Result<Result<FsReply, FsError>, MountPanic> {
        let Some(provider) = self.provider_at(path) else {
            return Ok(Err(FsError::errno(Errno::NoSys)));
        };
        if self.called_no_more(path) {
            return Ok(Err(Self::refusal(path)));
        }
        let keeps_nothing = matches!(request, FsRequest::Close { commit: false, .. });
        std::panic::catch_unwind(AssertUnwindSafe(|| provider.serve(request))).map_err(|payload| {
            let panic = MountPanic {
                mount: path.to_string(),
                payload,
                keeps_nothing,
            };
            if !panic.caller_left() {
                self.mark_panicked(path);
            }
            panic
        })
    }

    /// [`Self::serve`] for a caller that is letting a run or a session go, where a panic changes
    /// nothing but the call, which fails.
    pub(crate) fn serve_caught(&self, path: &str, request: FsRequest) -> Result<FsReply, FsError> {
        self.serve(path, request)
            .unwrap_or_else(|panic| Err(panic.answer()))
    }
}

/// What a binding unwinds with out of a mount's call when its own caller left in it, by an
/// interrupt, say. No code failed, so the mount is called again, to close its files, and what
/// the binding put here goes on to it.
pub struct CallerLeft(pub Box<dyn std::any::Any + Send>);

/// The panic of a mount the caller serves, caught where the mount was called, so the other
/// mounts are told to let their files go before the caller learns of it.
#[derive(Debug)]
pub(crate) struct MountPanic {
    mount: String,
    payload: Box<dyn std::any::Any + Send>,
    /// The call was a close with no commit.
    keeps_nothing: bool,
}

impl MountPanic {
    fn caller_left(&self) -> bool {
        self.payload.is::<CallerLeft>()
    }

    /// What the program's call is answered with. A caller that left never answered it, as one
    /// that gives its event up, so the file it was for is closed next with no commit. A close
    /// that was one already reached the mount, and is not made again.
    pub(crate) fn answer(&self) -> FsError {
        FsError::errno(if self.caller_left() && !self.keeps_nothing {
            Errno::Canceled
        } else {
            Errno::Io
        })
    }

    /// The error the caller of the run or the session gets, once every other file is let go
    /// of. A binding whose own caller left gets back what it unwound with.
    pub(crate) fn into_error(self) -> Error {
        if self.caller_left() {
            self.resume()
        }
        let said = match self.payload.downcast_ref::<&str>() {
            Some(text) => (*text).to_string(),
            None => match self.payload.downcast_ref::<String>() {
                Some(text) => text.clone(),
                None => "with no message".to_string(),
            },
        };
        Error::from_core(CoreError::MountPanicked {
            mount: self.mount,
            said,
        })
    }

    /// Let the panic go on, where the caller's call gives no error.
    pub(crate) fn resume(self) -> ! {
        std::panic::resume_unwind(self.payload)
    }
}

pub(crate) fn grants(grants: &[Grant]) -> Vec<HostGrant> {
    grants
        .iter()
        .map(|g| HostGrant {
            host_path: g.host_path.clone(),
            guest_path: g.sandbox_path.clone(),
            writable: g.writable,
        })
        .collect()
}

/// The engine's mounts for the caller's, and the table of those the caller serves. Their sandbox
/// paths were checked with the call's other options, before any work. A memory mount's files
/// are copied, since the options keep them.
pub(crate) fn mounts(
    mounts: &[Mount],
    staged_bytes: usize,
) -> Result<(Vec<MountSpec>, ProviderTable), Error> {
    owned_mounts(mounts.to_vec(), staged_bytes)
}

/// The error of mount `i`, whose archive `path` could not be read. A process with as many files
/// open as it may is no fault of the archive's, and passes once some are closed.
fn unopened_zip(i: usize, path: &Path, e: &FsError) -> Error {
    let mount = format!("mounts[{i}]: {}", path.display());
    match e.errno {
        Errno::Mfile | Errno::Nfile => {
            Error::from_core(CoreError::Io(platform::out_of_files(mount)))
        }
        _ => invalid(format!("{mount}: {}", e.message)),
    }
}

/// The engine's mounts, as [`mounts`] gives them, from mounts the caller no longer needs. A
/// memory mount's files move into the engine, so a run holds no second copy of them.
pub(crate) fn owned_mounts(
    mounts: Vec<Mount>,
    staged_bytes: usize,
) -> Result<(Vec<MountSpec>, ProviderTable), Error> {
    let budget = StagedByteBudget::new(staged_bytes);
    // A program's writes to a memory mount take no room from the files of an archive.
    let zip_budget = StagedByteBudget::new(staged_bytes);
    let mut specs = Vec::with_capacity(mounts.len());
    let mut table = ProviderTable::default();
    for (i, m) in mounts.into_iter().enumerate() {
        let backend = match m.source {
            MountSource::Memory(files) => {
                let mem = MemFs::with_budget(m.writable, budget.clone());
                for (path, bytes) in files {
                    match path.strip_suffix('/') {
                        Some(dir) => mem.add_dir(dir.trim_start_matches('/')),
                        None => mem.add_file_bytes(path.trim_start_matches('/'), bytes),
                    }
                }
                MountBackend::Inline(mem.into_arc())
            }
            MountSource::Zip(path) => {
                let zip = ZipFs::from_host_path(&path, zip_budget.clone())
                    .map_err(|e| unopened_zip(i, &path, &e))?;
                MountBackend::Inline(zip.into_arc())
            }
            MountSource::Provider(provider) => {
                let mount_id = u32::try_from(i + 1).unwrap_or(u32::MAX);
                table
                    .by_id
                    .insert(mount_id, (m.sandbox_path.clone(), provider));
                MountBackend::Host { mount_id }
            }
        };
        specs.push(MountSpec::new(m.sandbox_path.clone(), m.writable, backend));
    }
    Ok((specs, table))
}

/// The grant a root gives, and the private folder it made, which lives as long as the run.
pub(crate) fn root(root: Option<&Root>) -> Result<(Option<HostGrant>, Option<Scratch>), Error> {
    let at_root = |host_path: PathBuf| HostGrant {
        host_path,
        guest_path: "/".to_string(),
        writable: true,
    };
    match root {
        None => Ok((None, None)),
        Some(Root::Folder(path)) => Ok((Some(at_root(path.clone())), None)),
        Some(Root::Private) => {
            let scratch = Scratch::new()?;
            Ok((Some(at_root(scratch.path().to_path_buf())), Some(scratch)))
        }
    }
}

/// Python's own options, checked: `import_path` entries each served by a read-only grant with
/// nothing writable under them, and `local_imports` only where the Python set can take it.
pub(crate) struct PythonOptions<'a> {
    pub import_path: &'a [String],
    pub local_imports: bool,
    pub results: crate::results::Results,
}

impl PythonOptions<'_> {
    pub(crate) fn is_empty(&self) -> bool {
        self.import_path.is_empty() && !self.local_imports && !self.results.is_on()
    }

    /// The judge of the grants: no writable grant may reach a host folder an import path entry
    /// reads from, which is the longest read-only grant that serves the entry.
    pub(crate) fn judge(&self, grants: &[Grant]) -> GrantJudgeContext {
        let mut judge = GrantJudgeContext::default();
        for (i, entry) in self.import_path.iter().enumerate() {
            let mut best: Option<(usize, &Grant)> = None;
            for (j, g) in grants.iter().enumerate() {
                let longer = best.is_none_or(|(_, b)| g.sandbox_path.len() > b.sandbox_path.len());
                if !g.writable && under(entry, &g.sandbox_path) && longer {
                    best = Some((j, g));
                }
            }
            if let Some((j, g)) = best {
                let label = format!(
                    "import_path[{i}] '{entry}' (served by grants[{j}], whose folder holds it)"
                );
                judge
                    .extra_protected_dirs
                    .push((label, g.host_path.clone()));
            }
        }
        judge
    }

    /// Refuse the options for a program that is not Python, before anything is prepared.
    pub(crate) fn check_program(&self, entry: &ProgramEntry) -> Result<(), Error> {
        if entry.name == "python" || self.is_empty() {
            return Ok(());
        }
        if self.local_imports {
            return Err(invalid(
                "local_imports= is for the Python program alone: \
                 other programs reach the files beside them by their own rules",
            ));
        }
        let option = if self.import_path.is_empty() {
            "results="
        } else {
            "import_path="
        };
        Err(invalid(format!(
            "{option} is for the Python program alone, not '{}'",
            entry.name
        )))
    }

    /// Refuse the options, and Python's own flags in `argv`, from the call alone.
    fn check(
        &self,
        entry: &ProgramEntry,
        grants: &[Grant],
        mounts: &[Mount],
        has_root: bool,
        argv: &[String],
    ) -> Result<(), Error> {
        self.check_program(entry)?;
        if entry.name != "python" {
            return Ok(());
        }
        if argv.first().map(String::as_str) == Some(LOCAL_IMPORTS_FLAG) {
            return Err(invalid(format!(
                "argv may not begin with {LOCAL_IMPORTS_FLAG}: pass local_imports= instead"
            )));
        }
        crate::results::check_args(argv)?;
        check_import_path(self.import_path, grants, mounts, has_root)
    }

    /// Refuse local imports the Python set in the store cannot take. It reads the set's
    /// MANIFEST, so it comes after every refusal the call alone decides.
    pub(crate) fn check_store(
        &self,
        store: &ArtifactStore,
        entry: &ProgramEntry,
    ) -> Result<(), Error> {
        if self.local_imports && entry.name == "python" {
            require_local_imports(store, entry)?;
        }
        Ok(())
    }

    /// The arguments a run's Python takes before the caller's: the import path's start line, the
    /// results flag and the local-imports flag.
    pub(crate) fn run_args(&self) -> Vec<String> {
        let mut args = Vec::new();
        if !self.import_path.is_empty() {
            let quoted: Vec<String> = self
                .import_path
                .iter()
                .map(|e| format!("'{}'", e.replace('\\', "\\\\").replace('\'', "\\'")))
                .collect();
            args.push("-c".to_string());
            args.push(format!(
                "__import__('linecache')._interactive_cache.clear() or \
                 __import__('sys').path.extend([{}]) or \
                 __import__('sys').exit(__import__('_reactor').run(\
                 ['{PYTHON_ARGV0}', *__import__('sys').argv[1:]], dict(__import__('os').environ)))",
                quoted.join(", ")
            ));
        }
        args.extend(self.results.flag().map(str::to_string));
        if self.local_imports {
            args.push(LOCAL_IMPORTS_FLAG.to_string());
        }
        args
    }

    /// The arguments a session's Python opens with: the flags, then the import path's folders.
    pub(crate) fn session_args(&self) -> Vec<String> {
        let mut args: Vec<String> = self
            .results
            .flag()
            .map(str::to_string)
            .into_iter()
            .collect();
        if self.local_imports {
            args.push(LOCAL_IMPORTS_FLAG.to_string());
        }
        args.extend(self.import_path.iter().cloned());
        args
    }
}

/// Refuse local imports for a Python in the store whose start step cannot take them: the store's
/// files, not the caller's argument, are what fall short.
fn require_local_imports(store: &ArtifactStore, entry: &ProgramEntry) -> Result<(), Error> {
    // A set with no MANIFEST names no feature.
    let text = crate::listing::manifest_text(store, entry)?;
    let named = text.lines().any(|line| {
        let mut words = line.split_whitespace();
        words.next() == Some("x-host-features") && words.any(|w| w == "local-imports")
    });
    if named {
        return Ok(());
    }
    Err(Error::from_store(wasiverse_store::Error::Artifact(
        "the Python set's MANIFEST does not name local-imports on its x-host-features line; \
         local_imports needs a Python set built with it"
            .to_string(),
    )))
}

fn under(path: &str, folder: &str) -> bool {
    path == folder || folder == "/" || path.starts_with(&format!("{folder}/"))
}

fn check_import_path(
    entries: &[String],
    grants: &[Grant],
    mounts: &[Mount],
    has_root: bool,
) -> Result<(), Error> {
    let mut seen: Vec<&str> = Vec::new();
    for (i, entry) in entries.iter().enumerate() {
        let entry = entry.as_str();
        check_import_entry(i, entry)?;
        if seen.contains(&entry) {
            return Err(invalid(format!(
                "import_path[{i}]: duplicate import_path '{entry}'"
            )));
        }
        seen.push(entry);
        check_import_server(i, entry, grants, mounts, has_root)?;
    }
    Ok(())
}

/// The shape of one import path entry: absolute, plain, and not `/`.
fn check_import_entry(i: usize, entry: &str) -> Result<(), Error> {
    if entry.chars().any(char::is_control) {
        return Err(invalid(format!(
            "import_path[{i}]: a control character cannot be on the import path"
        )));
    }
    if !entry.starts_with('/') {
        return Err(invalid(format!(
            "import_path[{i}]: must be absolute, got '{entry}'"
        )));
    }
    if entry.len() > 1
        && entry[1..]
            .split('/')
            .any(|part| matches!(part, "" | "." | ".."))
    {
        return Err(invalid(format!("import_path[{i}]: invalid path '{entry}'")));
    }
    if entry == "/" {
        return Err(invalid(format!(
            "import_path[{i}]: / cannot be on the import path"
        )));
    }
    Ok(())
}

/// The folder that serves an import path entry: the closest one above it must be a read-only
/// grant, with nothing writable and no mount under it.
fn check_import_server(
    i: usize,
    entry: &str,
    grants: &[Grant],
    mounts: &[Mount],
    has_root: bool,
) -> Result<(), Error> {
    let mount = mounts
        .iter()
        .enumerate()
        .filter(|(_, m)| under(entry, &m.sandbox_path))
        .max_by_key(|(_, m)| m.sandbox_path.len());
    let grant = grants
        .iter()
        .enumerate()
        .filter(|(_, g)| under(entry, &g.sandbox_path))
        .max_by_key(|(_, g)| g.sandbox_path.len());
    let mount = match (mount, grant) {
        (Some((_, m)), Some((_, g))) if g.sandbox_path.len() > m.sandbox_path.len() => None,
        (m, _) => m.map(|(j, _)| j),
    };
    let refuse = |why: String| invalid(format!("import_path[{i}] '{entry}' {why}"));
    match (mount, grant) {
        (Some(j), _) => {
            return Err(refuse(format!(
                "is served by mounts[{j}]; only a read-only grant may serve it"
            )));
        }
        // With no grant or mount under the entry, the call's root serves it, and a root is
        // writable.
        (None, None) if has_root => {
            return Err(refuse(
                "is served by root, which is writable; only a read-only grant may serve it"
                    .to_string(),
            ));
        }
        (None, None) => {
            return Err(invalid(format!(
                "import_path[{i}] '{entry}': no grant serves it"
            )));
        }
        (None, Some((j, g))) if g.writable => {
            return Err(refuse(format!(
                "is served by grants[{j}], which is writable; only a read-only grant may serve it"
            )));
        }
        (None, Some(_)) => {}
    }
    let prefix = format!("{entry}/");
    if let Some(j) = grants
        .iter()
        .position(|g| g.writable && g.sandbox_path.starts_with(&prefix))
    {
        return Err(invalid(format!(
            "import_path[{i}] '{entry}': writable grants[{j}] lies under it"
        )));
    }
    if let Some(j) = mounts
        .iter()
        .position(|m| m.sandbox_path.starts_with(&prefix))
    {
        return Err(invalid(format!(
            "import_path[{i}] '{entry}': mounts[{j}] lies under it"
        )));
    }
    Ok(())
}

/// What a call of a catalog program starts, for the refusals its options alone decide.
#[derive(Clone, Copy)]
pub(crate) enum Target<'a> {
    /// A run of the program by this name.
    Run(&'a str),
    /// A session of the program by this name.
    Session(&'a str),
    /// A snapshot made of the program by this name, from the caller's code when the caller gave
    /// code.
    Snapshot(&'a str, Option<&'a str>),
}

/// A call's options as the refusals made before any work read them.
pub(crate) struct Call<'a> {
    /// The arguments after the program's name, or a module's whole argument list.
    pub(crate) args: &'a [String],
    pub(crate) env: &'a BTreeMap<String, String>,
    pub(crate) grants: &'a [Grant],
    pub(crate) mounts: &'a [Mount],
    pub(crate) root: Option<&'a Root>,
    pub(crate) cwd: Option<&'a str>,
    pub(crate) python: PythonOptions<'a>,
    pub(crate) tools: &'a [Tool],
    pub(crate) gate: Option<&'a Gate>,
    pub(crate) host: Option<&'a OnHostCall>,
    pub(crate) limits: Limits,
    /// The bytes the memory mounts may hold together, the default resolved.
    pub(crate) staged_bytes: usize,
    /// Whether the call starts from a snapshot.
    pub(crate) from_snapshot: bool,
}

impl<'a> Call<'a> {
    pub(crate) fn of_run(opts: &'a RunOptions, args: &'a [String]) -> Self {
        Self {
            args,
            env: &opts.env,
            grants: &opts.grants,
            mounts: &opts.mounts,
            root: opts.root.as_ref(),
            cwd: opts.cwd.as_deref(),
            python: PythonOptions {
                import_path: &opts.import_path,
                local_imports: opts.local_imports,
                results: opts.results,
            },
            tools: &opts.tools,
            gate: opts.gate.as_ref(),
            host: opts.on_host_call.as_ref(),
            limits: Limits::of_run(opts),
            staged_bytes: opts.staged_bytes_limit(),
            from_snapshot: opts.snapshot.is_some(),
        }
    }

    pub(crate) fn of_session(opts: &'a SessionOptions) -> Self {
        Self {
            args: &[],
            env: &opts.env,
            grants: &opts.grants,
            mounts: &opts.mounts,
            root: opts.root.as_ref(),
            cwd: opts.cwd.as_deref(),
            python: PythonOptions {
                import_path: &opts.import_path,
                local_imports: opts.local_imports,
                results: opts.results,
            },
            tools: &opts.tools,
            gate: opts.gate.as_ref(),
            host: opts.on_host_call.as_ref(),
            limits: Limits::of_session(opts),
            staged_bytes: opts.staged_bytes_limit(),
            from_snapshot: opts.snapshot.is_some(),
        }
    }
}

/// The most bytes of code, as UTF-8, a snapshot may be made from.
const MAX_SNAPSHOT_CODE_BYTES: usize = 16 << 20;

/// Refuse a call of a catalog program that is wrong in its arguments, before wasiverse
/// reads a file of the store, makes a folder, builds an engine, loads or compiles a module, or
/// walks a host path. A run, a session and a snapshot keep one order:
///
/// 1. a name the catalog does not hold;
/// 2. what the program lacks: sessions, for a session; snapshots, for a snapshot of it or a start
///    from one; then a run's start from a snapshot, for `js` and `perl`, and a program a caller's
///    own catalog gives either name follows the same rule;
/// 3. the options only Python takes, and Python's own flags among the arguments;
/// 4. tools and the gate, and results beside a raw host;
/// 5. limits that cannot hold, then code for a snapshot past 16 MiB;
/// 6. a NUL in an argument;
/// 7. env keys and values;
/// 8. the root's path, then each grant and each mount by its sandbox path, then each memory
///    mount's names and the bytes its starting files hold;
/// 9. the working directory: its spelling, `PWD` in env, and what serves it;
/// 10. for Python, a grant, a mount or a working directory at or under its library folder.
///
/// A run then refuses the two options that are a module's alone. A refusal that needs the store
/// or the host's file system comes after all of these.
pub(crate) fn refuse_program_call(
    manifest: &CatalogManifest,
    target: Target<'_>,
    call: &Call<'_>,
) -> Result<ProgramEntry, Error> {
    let (name, code) = match target {
        Target::Run(name) | Target::Session(name) => (name, None),
        Target::Snapshot(name, code) => (name, code),
    };
    let entry = crate::program::resolve(manifest, name)?;
    let lacks = match target {
        Target::Session(_) => crate::program::sessions_refusal(manifest, &entry, name),
        Target::Snapshot(..) => {
            crate::program::snapshot_refusal(manifest, name, SnapshotUse::Snapshot)
        }
        Target::Run(_) => None,
    };
    let start = match target {
        Target::Session(_) => SnapshotUse::StartSession,
        _ => SnapshotUse::StartRun,
    };
    let lacks = lacks.or_else(|| {
        call.from_snapshot
            .then(|| crate::program::snapshot_refusal(manifest, name, start))
            .flatten()
    });
    let lacks = lacks.or_else(|| {
        (call.from_snapshot && matches!(target, Target::Run(_)))
            .then(|| crate::program::run_from_snapshot_refusal(&entry, name))
            .flatten()
    });
    if let Some(refused) = lacks {
        return Err(refused);
    }
    call.python.check(
        &entry,
        call.grants,
        call.mounts,
        call.root.is_some(),
        call.args,
    )?;
    refuse_options(call, code)?;
    let paths = call.grants.iter().map(|g| g.sandbox_path.as_str());
    let paths = paths.chain(call.mounts.iter().map(|m| m.sandbox_path.as_str()));
    match crate::program::library_folder_refusal(&entry, paths.chain(call.cwd)) {
        Some(refused) => Err(refused),
        None => Ok(entry),
    }
}

/// Refuse a call of a module of the caller's own that is wrong in its arguments, before the
/// module is compiled: steps 4 to 9 of [`refuse_program_call`]'s order. Python's options and its
/// library folder are not a module's.
pub(crate) fn refuse_module_call(call: &Call<'_>) -> Result<(), Error> {
    refuse_options(call, None)
}

/// Steps 4 to 9 of [`refuse_program_call`]'s order.
fn refuse_options(call: &Call<'_>, code: Option<&str>) -> Result<(), Error> {
    crate::options::check_tools(call.tools, call.gate, call.host)?;
    crate::results::check(call.python.results, call.host.is_some())?;
    call.limits.check()?;
    if code.is_some_and(|c| c.len() > MAX_SNAPSHOT_CODE_BYTES) {
        return Err(invalid("code must be at most 16,777,216 bytes as UTF-8"));
    }
    if let Some(i) = call.args.iter().position(|a| a.contains('\0')) {
        return Err(invalid(format!(
            "args[{i}] must not contain a NUL character"
        )));
    }
    check_env(call.env)?;
    check_layout(call.root, call.grants, call.mounts)?;
    check_memory_mounts(call.mounts, call.staged_bytes)?;
    let root = call.root.map(|_| "/");
    let served = root
        .into_iter()
        .chain(call.grants.iter().map(|g| g.sandbox_path.as_str()));
    let served = served.chain(call.mounts.iter().map(|m| m.sandbox_path.as_str()));
    wasiverse_core::cwd::check_cwd(call.cwd, call.env, served).map_err(Error::from_core)
}

/// Refuse an env entry the program cannot hold: a key that is empty, holds `=` or a NUL, or begins
/// `_PYTHON_`, which names steer CPython's start and a module of the caller's own may be a
/// CPython; and a value with a NUL, where the program's string would end.
fn check_env(env: &BTreeMap<String, String>) -> Result<(), Error> {
    for (key, value) in env {
        if key.contains('\0') {
            return Err(invalid("env: a key must not contain a NUL character"));
        }
        if key.is_empty() || key.contains('=') {
            return Err(invalid(format!("invalid env key '{key}'")));
        }
        if key.starts_with("_PYTHON_") {
            return Err(invalid(format!(
                "env key '{key}' is reserved: a name that begins with _PYTHON_ steers \
                 CPython's start"
            )));
        }
        if value.contains('\0') {
            return Err(invalid(format!(
                "env['{key}'] must not contain a NUL character"
            )));
        }
    }
    Ok(())
}

/// Whether a sandbox path has no empty, `.` or `..` part after its leading `/`.
fn is_plain(path: &str) -> bool {
    path == "/"
        || !path[1..]
            .split('/')
            .any(|part| matches!(part, "" | "." | ".."))
}

/// Refuse the root's path, and each grant and mount by its sandbox path, checked together: a
/// grant is absolute, plain, not `/` (the root's), at a path no other grant holds, and of a host
/// path that is not empty; a mount is absolute, plain, at no grant's or other mount's path, and
/// not at `/` when the call has a root. Nested paths are allowed.
fn check_layout(root: Option<&Root>, grants: &[Grant], mounts: &[Mount]) -> Result<(), Error> {
    if let Some(Root::Folder(path)) = root
        && path.as_os_str().is_empty()
    {
        return Err(Error::InvalidGrant {
            message: "root: the path is empty".to_string(),
        });
    }
    for (i, g) in grants.iter().enumerate() {
        let p = g.sandbox_path.as_str();
        if !p.starts_with('/') {
            return Err(invalid(format!(
                "grants[{i}]: sandbox_path must be absolute, got '{p}'"
            )));
        }
        if p == "/" {
            return Err(invalid(format!("grants[{i}]: '/' is reserved for root")));
        }
        if !is_plain(p) {
            return Err(invalid(format!("grants[{i}]: invalid path '{p}'")));
        }
        if let Some(j) = grants[..i].iter().position(|o| o.sandbox_path == p) {
            return Err(invalid(format!(
                "grants[{i}]: '{p}' is already granted by grants[{j}]"
            )));
        }
        if g.host_path.as_os_str().is_empty() {
            return Err(Error::InvalidGrant {
                message: format!("grants[{i}]: the host path is empty"),
            });
        }
    }
    for (i, m) in mounts.iter().enumerate() {
        check_mount(i, m, &mounts[..i], grants, root.is_some())?;
    }
    Ok(())
}

fn check_mount(
    i: usize,
    m: &Mount,
    before: &[Mount],
    grants: &[Grant],
    has_root: bool,
) -> Result<(), Error> {
    let p = m.sandbox_path.as_str();
    if !p.starts_with('/') {
        return Err(invalid(format!(
            "mounts[{i}]: sandbox_path must be absolute, got '{p}'"
        )));
    }
    if !is_plain(p) {
        return Err(invalid(format!("mounts[{i}]: invalid path '{p}'")));
    }
    if m.writable && matches!(m.source, MountSource::Zip(_)) {
        return Err(invalid(format!("mounts[{i}]: a zip mount is read-only")));
    }
    if p == "/" && has_root {
        return Err(invalid(format!(
            "mounts[{i}]: a mount at '/' serves the whole filesystem and cannot be combined \
             with a root"
        )));
    }
    if let Some(j) = grants.iter().position(|g| g.sandbox_path == p) {
        return Err(invalid(format!(
            "mounts[{i}]: '{p}' is already granted by grants[{j}]"
        )));
    }
    if let Some(j) = before.iter().position(|o| o.sandbox_path == p) {
        return Err(invalid(format!(
            "mounts[{i}]: '{p}' is already mounted by mounts[{j}]"
        )));
    }
    Ok(())
}

/// Refuse a memory mount whose names would lose a file, or whose paths in the sandbox are too
/// long for a program to open, and memory mounts whose starting files hold more than
/// `staged_bytes` together. The engine holds each memory mount's files in the host's memory,
/// read-only or writable, under one limit for the run or the session, which the program's writes
/// to them share, so their starting files count against it. Taking them past it would leave a
/// writable mount no room for any write, with no word to the caller.
fn check_memory_mounts(mounts: &[Mount], staged_bytes: usize) -> Result<(), Error> {
    let mut total = 0usize;
    for (i, m) in mounts.iter().enumerate() {
        let MountSource::Memory(files) = &m.source else {
            continue;
        };
        memory_names(files).map_err(|why| invalid(format!("mounts[{i}]: memory {why}")))?;
        // A path's length depends on the mount's own, so it is checked here and not with the
        // names. A program can open no file or folder whose path is longer.
        let at = m.sandbox_path.as_str();
        for (key, bytes) in files {
            let folder = key.ends_with('/') && bytes.is_empty();
            let name = memory_name(key, folder).unwrap_or(key);
            let len = at.trim_end_matches('/').len() + 1 + name.len();
            if len > MAX_PATH_BYTES {
                let kind = if folder { "folder" } else { "file" };
                return Err(invalid(format!(
                    "mounts[{i}] at '{at}': memory {kind} {} makes a path of {len} bytes, more \
                     than the {MAX_PATH_BYTES} a path may hold",
                    quoted(key)
                )));
            }
        }
        let own = files
            .values()
            .map(Vec::len)
            .fold(0usize, usize::saturating_add);
        total = total.saturating_add(own);
        if total > staged_bytes {
            let before = if total == own {
                String::new()
            } else {
                format!(", and {total} with those of the memory mounts before it")
            };
            return Err(invalid(format!(
                "mounts[{i}] at '{}': its starting files hold {own} bytes{before}, more than the \
                 {staged_bytes} that max_staged_bytes allows",
                m.sandbox_path
            )));
        }
    }
    Ok(())
}

/// The names a memory mount keeps for its files and its folders. A key that ends in `/` and
/// holds no bytes names a folder. Each name drops its key's one leading `/`, and a folder's its
/// one trailing `/`. A key whose file or folder the mount would lose is refused, in words that
/// name it: an empty name, one with an empty, `.`, or `..` part, a file's that ends in `/`, one
/// with a NUL, a backslash, or a colon, two keys of one file, and a file that another key makes
/// a folder, and one with a part longer than a program can open. A memory source in Python and
/// Node holds to the same rules, in the same words.
pub(crate) fn memory_names(
    files: &BTreeMap<String, Vec<u8>>,
) -> Result<(BTreeSet<String>, BTreeSet<String>), String> {
    let mut keys: BTreeMap<&str, &str> = BTreeMap::new();
    let mut folders: BTreeMap<&str, &str> = BTreeMap::new();
    for (key, bytes) in files {
        let folder = key.ends_with('/') && bytes.is_empty();
        let name = memory_name(key, folder)?;
        if folder {
            folders.entry(name).or_insert(key);
        } else if let Some(first) = keys.insert(name, key) {
            return Err(format!(
                "file {} names the same file as {}",
                quoted(key),
                quoted(first)
            ));
        }
    }
    // A folder named twice loses nothing, but a file that is also a folder loses its bytes.
    let mut made_folders: BTreeMap<&str, &str> = BTreeMap::new();
    for (name, key) in keys.iter().chain(folders.iter()) {
        for (at, _) in name.match_indices('/') {
            made_folders.entry(&name[..at]).or_insert(key);
        }
    }
    for (name, key) in &keys {
        if let Some(by) = folders.get(name).or_else(|| made_folders.get(name)) {
            return Err(format!(
                "file {} is also a folder, by {}",
                quoted(key),
                quoted(by)
            ));
        }
    }
    let names = |m: BTreeMap<&str, &str>| m.into_keys().map(str::to_string).collect();
    Ok((names(keys), names(folders)))
}

/// A memory mount's name for `key`, or the words that refuse it. A program cannot reach a name
/// with a NUL or a backslash, or with a part longer than the file layer opens, and a colon is
/// refused as a mount the caller serves refuses it.
/// The rules a served mount keeps for Windows' device names and for a last dot or space are not
/// kept here: a memory mount is joined onto no host folder, and a program may make such a name
/// in one itself.
fn memory_name(key: &str, folder: bool) -> Result<&str, String> {
    let mut name = key.strip_prefix('/').unwrap_or(key);
    if folder {
        name = name.strip_suffix('/').unwrap_or(name);
    }
    let long = name.split('/').map(str::len).find(|&n| n > MAX_NAME_BYTES);
    let reason = if name.is_empty() {
        "is empty".to_string()
    } else if !folder && name.ends_with('/') {
        "ends in a slash, which names a folder".to_string()
    } else if name.contains(['\0', '\\', ':']) {
        "holds a NUL, a backslash, or a colon".to_string()
    } else if name.split('/').any(str::is_empty) {
        "has an empty part".to_string()
    } else if name.split('/').any(|part| part == "." || part == "..") {
        r#"has a "." or ".." part"#.to_string()
    } else if let Some(n) = long {
        format!("has a part of {n} bytes, more than the {MAX_NAME_BYTES} a part may hold")
    } else {
        return Ok(name);
    };
    let kind = if folder { "folder" } else { "file" };
    Err(format!("{kind} {} {reason}", quoted(key)))
}

/// A name as a memory mount's refusals give it, the same in each library: as JSON spells it.
fn quoted(name: &str) -> String {
    serde_json::to_string(name).unwrap_or_else(|_| format!("{name:?}"))
}

/// Whether a writable `/` serves `/tmp`: a root, with no grant or mount of `/tmp` of its own.
pub(crate) fn root_serves_tmp(root: Option<&Root>, grants: &[Grant], mounts: &[Mount]) -> bool {
    root.is_some()
        && !grants.iter().any(|g| under(&g.sandbox_path, "/tmp"))
        && !mounts.iter().any(|m| under(&m.sandbox_path, "/tmp"))
}

/// The largest request the engine copies out of the program before the host side reads it:
/// what results allow when they are on, else what the tools allow, else the caller's own limit.
/// The caller's own limit is for a raw host, which results never share the door with, so it
/// never bounds a display: displays with no limit have no cap, and the engine then copies only a
/// frame that lies wholly in the program's memory, which the memory limit bounds.
pub(crate) fn pre_copy_cap(
    results: Option<&ResultHost>,
    tools: Option<&ToolHost>,
    own: Option<usize>,
) -> Option<usize> {
    match (results, tools) {
        (Some(r), t) => r.pre_copy_cap(t.map(ToolHost::pre_copy_cap)),
        (None, Some(t)) => Some(t.pre_copy_cap()),
        (None, None) => own,
    }
}

/// The compile limits of `opts`, checked to be positive, for the engine to hold a file to before
/// it compiles it. The size of `wasm` is checked here, on every call, since it costs nothing.
/// The rest are checked only when the file is about to be compiled: one compiled before
/// compiles nothing.
pub(crate) fn compile_limits(wasm: &[u8], opts: &RunOptions) -> Result<WasmLimits, Error> {
    let limits = positive_limits(opts)?;
    let size = WasmLimits {
        max_function_cost: None,
        ..limits
    };
    check_wasm_limits(wasm, &size).map_err(crate::options::invalid)?;
    Ok(limits)
}

/// The compile limits of `opts` for a run of a program of `store`, which holds the programs of
/// a catalog other than the built-in one to them when it compiles one. A limit that is not
/// positive is refused for such a catalog alone: the built-in one's programs are held to none.
pub(crate) fn program_limits(
    store: &ArtifactStore,
    opts: &RunOptions,
) -> Result<WasmLimits, Error> {
    match positive_limits(opts) {
        Err(_) if store.has_built_in_catalog() => Ok(WasmLimits::default()),
        limits => limits,
    }
}

fn positive_limits(opts: &RunOptions) -> Result<WasmLimits, Error> {
    let positive = |name: &str| {
        crate::options::invalid(format!("{name} must be positive, or None for no limit"))
    };
    if opts.max_wasm_bytes == Some(0) {
        return Err(positive("max_wasm_bytes"));
    }
    if opts.max_wasm_function_cost == Some(0) {
        return Err(positive("max_wasm_function_cost"));
    }
    Ok(WasmLimits {
        max_bytes: opts.max_wasm_bytes,
        max_function_cost: opts.max_wasm_function_cost,
    })
}

/// A run's options, lowered for the engine, until the module is prepared.
pub(crate) struct Started {
    pub(crate) cfg: RunConfig,
    pub(crate) grants: Vec<wasiverse_core::config::HostGrant>,
    pub(crate) snapshot: Option<Snapshot>,
    pub(crate) writable_home: bool,
    pub(crate) setup: HostSetup,
    pub(crate) callbacks: Callbacks,
    pub(crate) scratch: Option<Scratch>,
    /// The compile took the whole time limit, so the run reports a timeout.
    pub(crate) out_of_time: bool,
}

impl Started {
    /// Take `spent` from the time limit. When none is left, the program gets no fuel, so none
    /// of it runs, and the run reports the time limit as its stop.
    pub(crate) fn spend(&mut self, spent: std::time::Duration) {
        let Some(limit) = self.cfg.deadline else {
            return;
        };
        match limit.checked_sub(spent).filter(|left| !left.is_zero()) {
            Some(left) => self.cfg.deadline = Some(left),
            None => {
                self.cfg.max_fuel = Some(0);
                self.out_of_time = true;
            }
        }
    }

    pub(crate) fn new(mut opts: RunOptions, args: Vec<String>) -> Result<Self, Error> {
        let results = opts
            .results
            .is_on()
            .then(|| ResultHost::new(opts.max_output_bytes, !opts.tools.is_empty()));
        let tools = (!opts.tools.is_empty()).then(|| {
            ToolHost::new(
                opts.tools.clone(),
                opts.gate.is_some(),
                opts.max_tool_requests,
                opts.max_tool_request_bytes,
            )
        });
        let writable_home = root_serves_tmp(opts.root.as_ref(), &opts.grants, &opts.mounts);
        let staged_bytes = opts.staged_bytes_limit();
        let (mounts, providers) =
            crate::lower::owned_mounts(std::mem::take(&mut opts.mounts), staged_bytes)?;
        let (root_grant, scratch) = crate::lower::root(opts.root.as_ref())?;
        let mut grants: Vec<_> = root_grant.into_iter().collect();
        grants.extend(crate::lower::grants(&opts.grants));
        let cfg = RunConfig {
            entrypoint: Entrypoint::Command,
            args,
            env: opts.env,
            stdin: opts.stdin,
            mounts,
            max_memory_bytes: opts.max_memory_bytes,
            deadline: opts.timeout,
            max_fuel: opts.max_fuel,
            output: OutputConfig {
                limit_bytes: opts.max_output_bytes,
                keep: opts.output_keep,
                stream_to_host: opts.on_output.is_some(),
            },
            max_file_calls: opts.max_file_calls,
            max_open_files: opts.max_open_files,
            host_door_enabled: opts.on_host_call.is_some() || tools.is_some() || results.is_some(),
            max_host_call_bytes: pre_copy_cap(
                results.as_ref(),
                tools.as_ref(),
                opts.max_host_call_bytes,
            ),
            yield_oversize_door: tools.is_some() || results.is_some(),
            determinism: opts.determinism.lower(),
            cwd: opts.cwd,
            ..RunConfig::default()
        };
        let snapshot_memory_sha256 = opts
            .snapshot
            .as_ref()
            .map(|s| s.origin().memory_sha256.clone());
        let setup = HostSetup {
            deadline_at: None,
            providers: providers.clone(),
            stream_cap: opts.on_output.is_some().then_some(opts.max_output_bytes),
            snapshot_memory_sha256,
            cancel: opts.cancel,
            tools,
            results,
            ..HostSetup::default()
        };
        let callbacks = Callbacks {
            host: opts.on_host_call,
            on_output: opts.on_output,
            providers,
            gate: opts.gate,
            ..Callbacks::default()
        };
        Ok(Self {
            cfg,
            grants,
            snapshot: opts.snapshot,
            writable_home,
            setup,
            callbacks,
            scratch,
            out_of_time: false,
        })
    }
}

#[cfg(test)]
#[path = "memory_mount_tests.rs"]
mod memory_mount_tests;

#[cfg(test)]
mod tests {
    /// A mount that counts its calls, and panics at each if `panics`.
    struct Counting {
        calls: std::sync::atomic::AtomicUsize,
        panics: bool,
    }

    impl HandleFileProvider for Counting {
        fn serve(&self, _request: FsRequest) -> Result<FsReply, FsError> {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            assert!(!self.panics, "this mount panics");
            Ok(FsReply::Unit)
        }
    }

    #[test]
    fn a_mount_that_panicked_is_called_no_more_and_the_others_are_untouched() {
        let mount = |panics| {
            Arc::new(Counting {
                calls: 0.into(),
                panics,
            })
        };
        let (bad, good) = (mount(true), mount(false));
        let mut table = ProviderTable::default();
        table.by_id.insert(1, ("/bad".into(), bad.clone()));
        table.by_id.insert(2, ("/good".into(), good.clone()));
        let copy = table.clone();
        let sync = |id| FsRequest::sync(id, 1, false);
        let caught = table.serve("/bad", sync(1)).unwrap_err();
        assert_eq!(
            caught.into_error().to_string(),
            "the provider of the mount at /bad panicked: this mount panics"
        );
        assert!(
            copy.called_no_more("/bad"),
            "every copy of the table sees the mark"
        );
        let refused = copy.serve("/bad", sync(1)).unwrap().unwrap_err();
        assert!(refused.message.contains("/bad panicked"), "{refused:?}");
        // The same provider mounted at a second path is called no more there either.
        table.by_id.insert(3, ("/again".into(), bad.clone()));
        assert!(table.called_no_more("/again"));
        assert!(
            table
                .serve_caught("/bad", FsRequest::close(1, 1, false))
                .is_err()
        );
        assert_eq!(bad.calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        assert!(!copy.called_no_more("/good"));
        assert!(matches!(
            copy.serve("/good", sync(2)),
            Ok(Ok(FsReply::Unit))
        ));
        assert_eq!(good.calls.load(std::sync::atomic::Ordering::SeqCst), 1);
    }

    #[test]
    fn the_folder_each_import_path_entry_reads_from_is_kept_from_writable_grants() {
        let grants = [
            Grant::read_only("/host/all", "/lib"),
            Grant::read_only("/host/deep", "/lib/deep"),
            Grant {
                host_path: "/host/out".into(),
                sandbox_path: "/lib/deep/out".into(),
                writable: true,
            },
        ];
        let import_path = ["/lib/deep/out".to_string(), "/lib/x".to_string()];
        let python = PythonOptions {
            import_path: &import_path,
            local_imports: false,
            results: crate::results::Results::Off,
        };
        let judge = python.judge(&grants);
        assert_eq!(
            judge.extra_protected_dirs,
            [
                (
                    "import_path[0] '/lib/deep/out' (served by grants[1], whose folder holds it)"
                        .to_string(),
                    PathBuf::from("/host/deep")
                ),
                (
                    "import_path[1] '/lib/x' (served by grants[0], whose folder holds it)"
                        .to_string(),
                    PathBuf::from("/host/all")
                ),
            ]
        );
    }

    use super::*;

    #[test]
    fn a_root_serves_tmp_only_when_nothing_else_does() {
        let mount = |path: &str| Mount {
            sandbox_path: path.to_string(),
            writable: true,
            source: MountSource::Memory(BTreeMap::new()),
        };
        let root = Some(&Root::Private);
        assert!(!root_serves_tmp(None, &[], &[]));
        assert!(root_serves_tmp(root, &[], &[]));
        assert!(root_serves_tmp(root, &[], &[mount("/tmpfiles")]));
        assert!(!root_serves_tmp(root, &[], &[mount("/tmp")]));
        assert!(!root_serves_tmp(root, &[], &[mount("/tmp/inner")]));
        let grant = Grant::writable("/somewhere", "/tmp");
        assert!(!root_serves_tmp(root, &[grant], &[]));
    }

    #[test]
    fn displays_with_no_output_limit_are_copied_whole_whatever_the_host_call_limit() {
        let own = Some(1 << 20);
        let alone = ResultHost::new(None, false);
        assert_eq!(pre_copy_cap(Some(&alone), None, own), None);
        let shared = ResultHost::new(None, true);
        let tools = ToolHost::new(Vec::new(), false, None, None);
        assert_eq!(pre_copy_cap(Some(&shared), Some(&tools), own), None);
        let roomed = ResultHost::new(Some(10), false);
        assert_eq!(
            pre_copy_cap(Some(&roomed), None, Some(1)),
            Some(6 * 10 + 1024)
        );
        assert_eq!(pre_copy_cap(None, None, own), own);
    }

    #[test]
    fn local_imports_read_the_pythons_manifest_only_as_its_pin_says() {
        let dir = tempfile::TempDir::new().unwrap();
        let pinned: &[u8] = b"x-host-features run\n";
        let on_disk: &[u8] = b"x-host-features run local-imports\n";
        let toml = format!(
            "schema_version = 1\nrelease_tag = \"t\"\nwasmtime_version = \"51.0.2\"\n\
             base_url = \"https://example.invalid\"\n\n[[programs]]\nname = \"python\"\n\
             tier = 1\nversion = \"3.15.0\"\nlicense = \"x\"\nexec_model = \"command\"\n\
             description = \"x\"\n\n[[programs.files]]\nrole = \"manifest\"\n\
             local_path = \"python/MANIFEST\"\nasset_name = \"python-MANIFEST\"\n\
             sha256 = \"{}\"\nsize_bytes = {}\n",
            wasiverse_catalog::sha256_hex(pinned),
            pinned.len()
        );
        let store = ArtifactStore::new(
            dir.path().to_path_buf(),
            CatalogManifest::from_toml_str(&toml).unwrap(),
        );
        let entry = store.manifest().resolve_program("python").unwrap().clone();
        let at = dir.path().join("t/python/MANIFEST");
        std::fs::create_dir_all(at.parent().unwrap()).unwrap();

        // A changed MANIFEST that names the feature is refused: the store's files are checked
        // against their pins before a byte of them is used.
        std::fs::write(&at, on_disk).unwrap();
        let refused = require_local_imports(&store, &entry).unwrap_err();
        assert!(
            refused.to_string().contains("SHA-256 mismatch"),
            "{refused}"
        );
        // The pinned MANIFEST is read, and it does not name the feature.
        std::fs::write(&at, pinned).unwrap();
        let refused = require_local_imports(&store, &entry).unwrap_err();
        assert!(refused.to_string().contains("x-host-features"), "{refused}");
    }
}

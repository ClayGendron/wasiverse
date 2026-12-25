#![forbid(unsafe_code)]
//! How a catalog name becomes something to run, for wasiverse's runs and sessions.
//!
//! [`prepare_run_judged`] resolves the name, checks the program's files in the store without
//! writing, loads or compiles its module against the pin, judges the grants, mounts the
//! program's own library, and sets the entry point and the program's first argument.
//! [`prepare_session_judged`] does the same for a session, and either takes a starting image,
//! which the engine checks names the same program and files. Neither ever downloads. [`catalog`]
//! lists the catalog's programs as [`Program`]s.

use crate::error::{Error, Feature, KnownNames, PrepareStep, SnapshotUse};
use crate::snapshot::Snapshot;
use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};
use wasiverse_catalog::{CatalogManifest, ExecModel, ProgramEntry};
use wasiverse_core::SandboxEngine;
use wasiverse_core::config::{Entrypoint, HostGrant, RunConfig, SessionConfig};
use wasiverse_core::error::CoreError;
use wasiverse_core::grants::{ActiveGrantGuard, GrantJudgeContext};
use wasiverse_core::platform::is_out_of_files;
use wasiverse_core::snapshot::SnapshotProvenance;
use wasiverse_core::step::StoreState;
use wasiverse_core::wasm_limits::WasmLimits;
use wasiverse_core::wasmtime::InstancePre;
use wasiverse_store::{ArtifactStore, DownloadedFile};
use wasiverse_wasi_p1::{
    DEFAULT_MAX_STAGED_BYTES, Errno, FsError, MemFs, MountBackend, MountSpec, StagedByteBudget,
    ZipFs,
};

use crate::late_archive::{LateArchive, ServedFile, kept_archive};
use crate::lower::PYTHON_ARGV0;

/// Python's home when no starting image names one: an empty, read-only folder.
const PYTHON_HOME: &str = "/tmp/.home-wasiverse";

/// The most a writable home in memory may hold.
const HOME_BYTES: usize = 64 * 1024 * 1024;

/// One catalog program, with the same fields in every library.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Program {
    pub name: String,
    pub aliases: Vec<String>,
    pub version: String,
    pub license: String,
    pub description: String,
    /// Whether every file a run of the program reads is in the store.
    pub downloaded: bool,
    /// Whether the program keeps a live instance across turns.
    pub sessions: bool,
    /// Whether a session of the program can be saved and started from.
    pub snapshots: bool,
    /// Whether the program can call the host's tools.
    pub tools: bool,
    /// Whether the program lists the packages it carries.
    pub packages: bool,
}

/// How a call checks the program's files against their pins.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FileCheck {
    /// Each file is read whole: for a caller who asks whether the files are right, and for a
    /// snapshot made from code, whose file names their digests and outlives the process. One of an
    /// open session names them as the session's own start found them.
    Whole,
    /// A file this process has read whole is read again only once it changes: for a start.
    Remembered,
}

/// A catalog program ready to run: its catalog entry, its module bound to the sandbox's
/// imports, and the guard that keeps its writable grants registered. The guard must live until
/// the run ends; [`drive`] holds it for as long as the run lasts.
pub struct PreparedProgram {
    pub entry: ProgramEntry,
    pub pre: InstancePre<StoreState>,
    pub grant_guard: ActiveGrantGuard,
}

/// Every program the catalog holds, by name, in name order.
pub fn known_programs(manifest: &CatalogManifest) -> Vec<String> {
    let mut names: Vec<String> = manifest.programs.iter().map(|p| p.name.clone()).collect();
    names.sort();
    names
}

/// Resolve a name or alias to its catalog entry.
pub fn resolve(manifest: &CatalogManifest, name: &str) -> Result<ProgramEntry, Error> {
    manifest
        .resolve_program(name)
        .cloned()
        .ok_or_else(|| Error::UnknownProgram {
            name: name.to_string(),
            known: known_programs(manifest),
            listed: KnownNames::Programs,
        })
}

/// Whether every file a run of `entry` reads is in the store: the file it loads and the program's
/// library. Presence only: a run checks each file against its pin, or finds it as this process's
/// own check left it. Notices and the other files a download keeps are not read by a run, and
/// precompiled modules live in the cache.
pub fn installed(store: &ArtifactStore, entry: &ProgramEntry) -> bool {
    let Some(guest) = entry.primary_guest_file() else {
        return false;
    };
    std::iter::once(guest)
        .chain(entry.file_by_role("stdlib"))
        .all(|f| store.local_path_for(entry, f).exists())
}

/// Every program of the store's catalog, by tier and then name, and whether the store holds it.
pub fn catalog(store: &ArtifactStore) -> Vec<Program> {
    let mut entries: Vec<&ProgramEntry> = store.manifest().programs.iter().collect();
    entries.sort_by(|a, b| (a.tier, &a.name).cmp(&(b.tier, &b.name)));
    entries
        .into_iter()
        .map(|p| Program {
            name: p.name.clone(),
            aliases: p.aliases.clone(),
            version: p.version.clone(),
            license: p.license.clone(),
            description: p.description.clone(),
            downloaded: installed(store, p),
            sessions: p.sessions,
            snapshots: p.snapshots,
            tools: p.tools,
            packages: p.name == crate::listing::LISTED,
        })
        .collect()
}

/// Prepare the catalog program `name` (a name or an alias) for a run, from the starting image
/// `start` when one is given. `cfg.args` holds the program's arguments; the program's first argument
/// is put before them. `judge` names folders the grants may not reach. A run from an image enters
/// the file a session of the program opens, at its `run` export; the engine refuses an image
/// another program made, by name.
///
/// `writable_home` gives Python a writable home in memory, as a root folder that serves `/tmp`
/// does.
#[allow(clippy::too_many_arguments)]
pub fn prepare_run_judged(
    engine: &SandboxEngine,
    store: &ArtifactStore,
    name: &str,
    grants: &[HostGrant],
    judge: &GrantJudgeContext,
    cfg: &mut RunConfig,
    start: Option<&Snapshot>,
    writable_home: bool,
    limits: WasmLimits,
) -> Result<PreparedProgram, Error> {
    let mut parts = GuestParts {
        args: &mut cfg.args,
        env: &mut cfg.env,
        mounts: &mut cfg.mounts,
        cwd: cfg.cwd.as_deref(),
        max_memory_bytes: cfg.max_memory_bytes,
        writable_home,
        check: FileCheck::Remembered,
        limits,
    };
    let use_ = start.map(|_| SnapshotUse::StartRun);
    let (prepared, guest_role, _) =
        prepare_guest(engine, store, name, grants, judge, &mut parts, start, use_)?;
    cfg.entrypoint = if start.is_some() {
        Entrypoint::ReactorRun
    } else {
        select_entrypoint(prepared.entry.exec_model, &guest_role)
    };
    if let Some(image) = start {
        cfg.snapshot_image = Some(image.shared_memory());
    }
    Ok(prepared)
}

/// A catalog program ready to open as a session: what [`PreparedProgram`] holds, and what a
/// snapshot of the session records about where it came from.
pub struct PreparedSession {
    pub program: PreparedProgram,
    /// The program, its module and library, its home, and the start it was given; a snapshot
    /// fills in the time it was taken.
    pub provenance: SnapshotProvenance,
}

/// Prepare the catalog program `name` (a name or an alias) for a session, from the starting
/// image `start` when one is given.
///
/// The program's catalog entry must say it has sessions, and, for a start from an image, that
/// it has snapshots; either is refused by name. The session opens Python's snapshot binary, or
/// another program's reactor file. `cfg.args` holds nothing on the way in: the program's first
/// argument is set here, as a run of the program sets it. `check` says how the program's files
/// are checked.
#[allow(clippy::too_many_arguments)]
pub fn prepare_session_judged(
    engine: &SandboxEngine,
    store: &ArtifactStore,
    name: &str,
    grants: &[HostGrant],
    judge: &GrantJudgeContext,
    cfg: &mut SessionConfig,
    start: Option<&Snapshot>,
    writable_home: bool,
    check: FileCheck,
) -> Result<PreparedSession, Error> {
    let entry = resolve(store.manifest(), name)?;
    if let Some(refused) = sessions_refusal(store.manifest(), &entry, name) {
        return Err(refused);
    }
    let mut parts = GuestParts {
        args: &mut cfg.args,
        env: &mut cfg.env,
        mounts: &mut cfg.mounts,
        cwd: cfg.cwd.as_deref(),
        max_memory_bytes: cfg.max_memory_bytes,
        writable_home,
        check,
        limits: WasmLimits::default(),
    };
    let use_ = Some(SnapshotUse::StartSession);
    let (prepared, _, provenance) =
        prepare_guest(engine, store, name, grants, judge, &mut parts, start, use_)?;
    if let Some(image) = start {
        cfg.snapshot_image = Some(image.shared_memory());
    }
    Ok(PreparedSession {
        program: prepared,
        provenance,
    })
}

/// Check that the program a starting image names is in the store with the files that made it,
/// without writing.
pub fn check_snapshot(store: &ArtifactStore, image: &Snapshot) -> Result<(), Error> {
    let entry = resolve(store.manifest(), &image.origin().program)?;
    if !installed(store, &entry) {
        return Err(Error::NotDownloaded {
            program: entry.name.clone(),
        });
    }
    let (guest, library) = verified_guest(store, &entry, true, FileCheck::Whole)?;
    let library_sha256 = library.map(|lib| lib.file.sha256).unwrap_or_default();
    image.check(&entry.name, &guest.sha256, &library_sha256, None)?;
    Ok(())
}

/// Every catalog program whose entry `has` says yes to, by name.
pub fn programs_with(
    manifest: &CatalogManifest,
    has: impl Fn(&ProgramEntry) -> bool,
) -> Vec<String> {
    let mut names: Vec<String> = manifest
        .programs
        .iter()
        .filter(|e| has(e))
        .map(|e| e.name.clone())
        .collect();
    names.sort();
    names
}

/// The refusal of a snapshot, a session start or a run start from an image, for a program whose
/// catalog entry has no snapshots; `None` when it has them.
pub fn snapshot_refusal(
    manifest: &CatalogManifest,
    name: &str,
    use_: SnapshotUse,
) -> Option<Error> {
    let entry = manifest.resolve_program(name)?;
    (!entry.snapshots).then(|| Error::NotSupported {
        program: name.to_string(),
        feature: Feature::Snapshots {
            use_,
            with: programs_with(manifest, |e| e.snapshots),
        },
    })
}

/// The parts of a run's or a session's configuration that preparing a program fills in.
struct GuestParts<'a> {
    args: &'a mut Vec<String>,
    env: &'a mut BTreeMap<String, String>,
    mounts: &'a mut Vec<MountSpec>,
    cwd: Option<&'a str>,
    max_memory_bytes: Option<usize>,
    writable_home: bool,
    check: FileCheck,
    /// What a program of a catalog other than the built-in one is held to before it is compiled.
    limits: WasmLimits,
}

/// What a program of `store` not compiled yet is held to: `limits`, or nothing for one of the
/// built-in catalog, whose programs were measured when they were pinned. A catalog of the
/// caller's own names programs no one has measured, and nothing stops a compile once it starts.
pub fn held_to(store: &ArtifactStore, limits: WasmLimits) -> Option<WasmLimits> {
    (!store.has_built_in_catalog()).then_some(limits)
}

/// Resolve, verify, load and mount a catalog program, for a run (`use_` is `None`) or for a
/// session or a start from an image. Returns the prepared program, the role of the file it
/// loaded, and what a snapshot would record about it.
#[allow(clippy::too_many_arguments)]
fn prepare_guest(
    engine: &SandboxEngine,
    store: &ArtifactStore,
    name: &str,
    grants: &[HostGrant],
    judge: &GrantJudgeContext,
    parts: &mut GuestParts<'_>,
    start: Option<&Snapshot>,
    use_: Option<SnapshotUse>,
) -> Result<(PreparedProgram, String, SnapshotProvenance), Error> {
    let entry = resolve(store.manifest(), name)?;
    if start.is_some()
        && let Some(refused) = snapshot_refusal(
            store.manifest(),
            name,
            use_.unwrap_or(SnapshotUse::StartRun),
        )
    {
        return Err(refused);
    }
    if !installed(store, &entry) {
        return Err(Error::NotDownloaded {
            program: entry.name.clone(),
        });
    }
    let failed = |step: PrepareStep, reason: String| Error::Prepare {
        program: entry.name.clone(),
        step,
        reason,
    };
    let (guest, library) = verified_guest(store, &entry, use_.is_some(), parts.check)?;
    let library_sha256 = library
        .as_ref()
        .map(|lib| lib.file.sha256.clone())
        .unwrap_or_default();
    if let Some(image) = start {
        image.check(
            &entry.name,
            &guest.sha256,
            &library_sha256,
            parts.max_memory_bytes,
        )?;
    }
    let limits = parts.limits;
    let (module, _) = engine
        .load_or_compile_wasm_file(&guest.path, Some(&guest.sha256), || held_to(store, limits))
        .map_err(|e| match e {
            // The caller's own limit refused it, so it reads as a refusal of the caller's own file.
            CoreError::OverCompileLimit(_) => Error::from_core(e),
            CoreError::Io(io) if is_out_of_files(&io) => Error::from_core(CoreError::Io(io)),
            e => failed(PrepareStep::Load(guest.path.clone()), e.to_string()),
        })?;
    let pre = engine
        .prepare_module(&module, entry.tools)
        .map_err(|e| failed(PrepareStep::Module, e.to_string()))?;
    let mut judge = judge.clone();
    judge.artifacts_dirs.push(store.root().to_path_buf());
    let (grant_mounts, grant_guard) = engine
        .prepare_host_grants(grants, &judge)
        .map_err(Error::from_core)?;
    let argv0 = if entry.name == "python" {
        PYTHON_ARGV0.to_string()
    } else {
        name.to_string()
    };
    parts.args.insert(0, argv0);
    if entry.name == "python"
        && let Some(reason) = python_reserved_refusal(grants, parts.mounts, parts.cwd)
    {
        return Err(failed(PrepareStep::Reserved, reason));
    }
    let home = start.map_or(PYTHON_HOME, |s| s.origin().home.as_str());
    attach_program_library(&entry, library, grants, parts, home)
        .map_err(|e| failed(PrepareStep::Library, e))?;
    parts.mounts.extend(grant_mounts);
    let provenance = provenance_of(&entry, &guest, library_sha256, parts, start);
    let prepared = PreparedProgram {
        entry,
        pre,
        grant_guard,
    };
    Ok((prepared, guest.role, provenance))
}

/// A program's library, checked against its pin, with the handle opened for the check, at the
/// file's start.
struct CheckedLibrary {
    file: DownloadedFile,
    handle: std::fs::File,
}

/// Check the files a run or a session of the program reads against their pins, without writing:
/// the file it loads (a run's or a session's) and the program's library, if it has one.
fn verified_guest(
    store: &ArtifactStore,
    entry: &ProgramEntry,
    for_session: bool,
    check: FileCheck,
) -> Result<(DownloadedFile, Option<CheckedLibrary>), Error> {
    let failed = |step: PrepareStep, reason: &str| Error::Prepare {
        program: entry.name.clone(),
        step,
        reason: reason.to_string(),
    };
    let wanted = if for_session {
        session_guest_file(entry)
    } else {
        entry.primary_guest_file()
    };
    let wanted = wanted.ok_or_else(|| match for_session {
        false => failed(PrepareStep::NoFile, "no file to run"),
        true => failed(PrepareStep::NoFile, "no session file"),
    })?;
    let open = |file| {
        match check {
            FileCheck::Whole => store.open_verified(entry, file),
            FileCheck::Remembered => store.open_checked(entry, file),
        }
        .map_err(|e| match e {
            wasiverse_store::Error::Io(e) => Error::from_core(CoreError::Io(e)),
            e => failed(PrepareStep::Verify, &e.to_string()),
        })
    };
    let (guest, _) = open(wanted)?;
    let library = entry
        .file_by_role("stdlib")
        .map(|file| open(file).map(|(file, handle)| CheckedLibrary { file, handle }))
        .transpose()?;
    Ok((guest, library))
}

/// The file a session of the program opens: Python's snapshot binary, whose `turn` export runs a
/// turn, or another program's reactor file.
fn session_guest_file(entry: &ProgramEntry) -> Option<&wasiverse_catalog::ArtifactFile> {
    if entry.name == "python" {
        entry.file_by_role("snapshot")
    } else {
        entry.file_by_role("reactor")
    }
}

/// The refusal of a run from a snapshot of a program that can only open a session from one;
/// `None` for any other. The JavaScript program has no `run` export, and Perl's stops itself once
/// a turn came first, as one has before every snapshot. A program of a caller's own catalog can
/// run from its snapshot, so the two are named.
pub(crate) fn run_from_snapshot_refusal(entry: &ProgramEntry, name: &str) -> Option<Error> {
    matches!(entry.name.as_str(), "js" | "perl").then(|| {
        crate::options::invalid(format!(
            "a run of '{name}' cannot start from a snapshot; open a session from it instead"
        ))
    })
}

fn provenance_of(
    entry: &ProgramEntry,
    guest: &DownloadedFile,
    library_sha256: String,
    parts: &GuestParts<'_>,
    start: Option<&Snapshot>,
) -> SnapshotProvenance {
    let mut sandbox_paths: Vec<String> =
        parts.mounts.iter().map(|m| m.guest_path.clone()).collect();
    sandbox_paths.sort();
    sandbox_paths.dedup();
    SnapshotProvenance {
        program: entry.name.clone(),
        binary_sha256: guest.sha256.clone(),
        library_sha256,
        home: parts.env.get("HOME").cloned().unwrap_or_default(),
        sandbox_paths,
        env_names: parts.env.keys().cloned().collect(),
        parent_memory_sha256: start.map(|s| s.origin().memory_sha256.clone()),
        made_at: String::new(),
    }
}

fn select_entrypoint(exec_model: ExecModel, guest_role: &str) -> Entrypoint {
    if exec_model == ExecModel::Reactor && matches!(guest_role, "snapshot" | "reactor") {
        Entrypoint::ReactorRun
    } else {
        Entrypoint::Command
    }
}

fn grant_overlaps_mount(grants: &[HostGrant], mount: &str) -> bool {
    let prefix = format!("{mount}/");
    grants.iter().any(|g| {
        if g.guest_path == "/" {
            return false;
        }
        g.guest_path == mount
            || g.guest_path.starts_with(&prefix)
            || mount.starts_with(&format!("{}/", g.guest_path))
    })
}

/// Whether a sandbox path is the folder a Python run mounts its standard library at, or under it:
/// neither a grant, a mount nor the working directory may name it.
fn reserved_for_python(guest_path: &str) -> bool {
    guest_path == "/usr/local/lib" || guest_path.starts_with("/usr/local/lib/")
}

/// The refusal of a Python run whose grants, mounts or working directory name the folder its
/// standard library is mounted at; `None` when none does.
fn python_reserved_refusal(
    grants: &[HostGrant],
    mounts: &[MountSpec],
    cwd: Option<&str>,
) -> Option<String> {
    let named = grants.iter().map(|g| g.guest_path.as_str());
    let mounted = mounts.iter().map(|m| m.guest_path.as_str());
    reserved_path_refusal(named.chain(mounted).chain(cwd))
}

/// Why the first of `paths` that names Python's library folder may not, if one does.
fn reserved_path_refusal<'a>(paths: impl IntoIterator<Item = &'a str>) -> Option<String> {
    let bad = paths.into_iter().find(|p| reserved_for_python(p))?;
    Some(format!(
        "sandbox path '{bad}' is reserved for Python's library (/usr/local/lib)"
    ))
}

/// The refusal of a call of the Python program that names its library folder among `paths`,
/// the sandbox paths of its grants and mounts and its working directory, made before anything
/// of the program is read; `None` for any other program, and when no path names the folder.
pub(crate) fn library_folder_refusal<'a>(
    entry: &ProgramEntry,
    paths: impl IntoIterator<Item = &'a str>,
) -> Option<Error> {
    if entry.name != "python" {
        return None;
    }
    reserved_path_refusal(paths).map(|reason| Error::Prepare {
        program: entry.name.clone(),
        step: PrepareStep::Reserved,
        reason,
    })
}

/// The refusal of a session of a program whose catalog entry has no sessions, by the name the
/// caller gave; `None` when it has them.
pub(crate) fn sessions_refusal(
    manifest: &CatalogManifest,
    entry: &ProgramEntry,
    name: &str,
) -> Option<Error> {
    (!entry.sessions).then(|| Error::NotSupported {
        program: name.to_string(),
        feature: Feature::Sessions {
            with: programs_with(manifest, |e| e.sessions),
        },
    })
}

/// Mount the program's own library zip where the program looks for it: Python's standard library
/// at `/usr/local/lib`, with a home and a temporary folder named in its environment; Perl's tree
/// at `/usr/local` and an empty `/dev/null`. Other programs have none.
fn attach_program_library(
    entry: &ProgramEntry,
    library: Option<CheckedLibrary>,
    grants: &[HostGrant],
    parts: &mut GuestParts<'_>,
    home: &str,
) -> Result<(), String> {
    let Some(stdlib) = library else {
        return Ok(());
    };
    match entry.name.as_str() {
        "python" => attach_python_library(entry, stdlib, grants, parts, home),
        "perl" => attach_perl_library(stdlib, grants, parts.mounts),
        _ => Ok(()),
    }
}

fn attach_python_library(
    entry: &ProgramEntry,
    stdlib: CheckedLibrary,
    grants: &[HostGrant],
    parts: &mut GuestParts<'_>,
    home: &str,
) -> Result<(), String> {
    let mut numbers = entry.version.split('.');
    let ver_tag = match (numbers.next(), numbers.next()) {
        (Some(maj), Some(min)) => format!("{maj}{min}"),
        _ => "315".to_string(),
    };
    let zip_name = format!("python{ver_tag}.zip");
    let library = whole_path(stdlib.file)?;
    // The library is served through the handle that was checked, never opened again by its path.
    let lib_fs = MemFs::new(false, 256 * 1024 * 1024);
    lib_fs
        .add_readonly_host_handle(&zip_name, stdlib.handle)
        .map_err(|e| e.to_string())?;
    let lib_fs = lib_fs.into_arc();
    let guest_home = if grant_overlaps_mount(grants, "/tmp") {
        "/tmp"
    } else {
        let cap = if parts.writable_home {
            parts.max_memory_bytes.unwrap_or(HOME_BYTES).min(HOME_BYTES)
        } else {
            0
        };
        let home_fs = MemFs::new(parts.writable_home, cap);
        parts.mounts.push(MountSpec::new(
            home.to_string(),
            parts.writable_home,
            MountBackend::Inline(home_fs.into_arc()),
        ));
        home
    };
    parts.mounts.push(MountSpec::builtin(
        "/usr/local/lib".to_string(),
        MountBackend::Inline(lib_fs.clone()),
    ));
    let shared_budget = StagedByteBudget::new(DEFAULT_MAX_STAGED_BYTES);
    let outer = zip_name.clone();
    let mpl_fs = LateArchive::mount(move || {
        let name = "matplotlib/mpl-data.zip";
        let kept = kept_archive(&library, name, &shared_budget, |file| {
            let outer = std::io::BufReader::with_capacity(64 * 1024, file);
            ZipFs::from_inner_member_of(outer, name, shared_budget.clone()).ok()
        });
        match kept {
            Some(archive) => Ok(archive),
            None => {
                let outer = ServedFile::open(Arc::clone(&lib_fs), &outer)?;
                ZipFs::from_inner_member_of(outer, name, shared_budget.clone())
            }
        }
    });
    parts.mounts.push(MountSpec::builtin(
        format!("/usr/local/lib/{zip_name}/matplotlib/mpl-data"),
        MountBackend::Inline(mpl_fs),
    ));
    parts
        .env
        .entry("HOME".to_string())
        .or_insert_with(|| guest_home.to_string());
    parts
        .env
        .entry("TMPDIR".to_string())
        .or_insert_with(|| "/tmp".to_string());
    parts.env.entry("PYTHONTZPATH".to_string()).or_default();
    Ok(())
}

/// `file` by its whole path, since the caller may move to another folder before it is read.
fn whole_path(mut file: DownloadedFile) -> Result<DownloadedFile, String> {
    file.path = std::path::absolute(&file.path).map_err(|e| e.to_string())?;
    Ok(file)
}

fn attach_perl_library(
    stdlib: CheckedLibrary,
    grants: &[HostGrant],
    mounts: &mut Vec<MountSpec>,
) -> Result<(), String> {
    let shared_budget = StagedByteBudget::new(DEFAULT_MAX_STAGED_BYTES);
    if !grant_overlaps_mount(grants, "/usr/local") {
        let library = whole_path(stdlib.file)?;
        let perl_fs = LateArchive::mount(move || {
            let kept = kept_archive(&library, "", &shared_budget, |mut file| {
                let mut bytes = Vec::with_capacity(usize::try_from(library.size_bytes).ok()?);
                std::io::Read::read_to_end(&mut file, &mut bytes).ok()?;
                ZipFs::from_bytes_with_budget(bytes, shared_budget.clone()).ok()
            });
            if let Some(archive) = kept {
                return Ok(archive);
            }
            let zip_bytes = wasiverse_store::read_again(&library)
                .map_err(|e| FsError::fault(Errno::Io, e.to_string()))?;
            ZipFs::from_bytes_with_budget(zip_bytes, shared_budget.clone())
        });
        mounts.push(MountSpec::builtin(
            "/usr/local".to_string(),
            MountBackend::Inline(perl_fs),
        ));
    }
    if !grant_overlaps_mount(grants, "/dev") {
        let dev_fs = MemFs::new(false, 1024);
        dev_fs.add_file_bytes("null", Vec::new());
        mounts.push(MountSpec::builtin(
            "/dev".to_string(),
            MountBackend::Inline(dev_fs.into_arc()),
        ));
    }
    Ok(())
}

/// The time now, in UTC, as a snapshot records it: `YYYY-MM-DDTHH:MM:SSZ`.
pub fn utc_now() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs());
    utc_from_unix(secs)
}

fn utc_from_unix(secs: u64) -> String {
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    // Days since 1970-01-01 to a civil date, by the proleptic Gregorian calendar.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rem / 3_600,
        rem % 3_600 / 60,
        rem % 60
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn python_refusal(
        grants: &[HostGrant],
        cwd: Option<&str>,
        mount: Option<&str>,
    ) -> Option<String> {
        let mut cfg = RunConfig {
            cwd: cwd.map(str::to_string),
            ..RunConfig::default()
        };
        if let Some(at) = mount {
            cfg.mounts.push(MountSpec::new(
                at.to_string(),
                false,
                MountBackend::Inline(MemFs::new(false, 0).into_arc()),
            ));
        }
        python_reserved_refusal(grants, &cfg.mounts, cfg.cwd.as_deref())
    }

    #[test]
    fn a_python_run_refuses_cwd_and_a_mount_where_it_refuses_a_grant() {
        let grant = |guest: &str| HostGrant {
            host_path: PathBuf::from("/tmp"),
            guest_path: guest.to_string(),
            writable: false,
        };
        for reserved in ["/usr/local/lib", "/usr/local/lib/python315.zip"] {
            let by_grant = python_refusal(&[grant(reserved)], None, None).unwrap();
            let by_cwd = python_refusal(&[grant("/")], Some(reserved), None).unwrap();
            let by_mount = python_refusal(&[], None, Some(reserved)).unwrap();
            assert_eq!(by_cwd, by_grant);
            assert_eq!(by_mount, by_grant);
        }
        for free in ["/usr/local", "/usr/local/libx"] {
            assert_eq!(python_refusal(&[grant("/")], Some(free), None), None);
            assert_eq!(python_refusal(&[], None, Some(free)), None);
        }
    }

    #[test]
    fn an_unknown_name_lists_the_catalog() {
        let catalog = CatalogManifest::embedded().unwrap();
        let Err(Error::UnknownProgram { name, known, .. }) = resolve(&catalog, "nosuch") else {
            panic!("an unknown name must be refused");
        };
        assert_eq!(name, "nosuch");
        assert!(known.iter().any(|k| k == "jq") && known.iter().any(|k| k == "python"));
        assert_eq!(resolve(&catalog, "jaq").unwrap().name, "jq");
    }

    #[test]
    fn a_checkpoint_time_is_written_in_utc() {
        assert_eq!(utc_from_unix(0), "1970-01-01T00:00:00Z");
        assert_eq!(utc_from_unix(951_782_400), "2000-02-29T00:00:00Z");
        assert_eq!(utc_from_unix(1_797_551_999), "2026-12-17T23:59:59Z");
    }

    /// A store in `dir` whose catalog pins `files`, each `(role, file name, bytes)`, as the
    /// files of a program named `name`, with those bytes on disk.
    fn store_of(dir: &std::path::Path, name: &str, files: &[(&str, &str, &[u8])]) -> ArtifactStore {
        let mut toml = format!(
            "schema_version = 1\nrelease_tag = \"t\"\nwasmtime_version = \"51.0.2\"\n\
             base_url = \"https://example.invalid\"\n\n[[programs]]\nname = \"{name}\"\n\
             tier = 1\nversion = \"3.15.0\"\nlicense = \"x\"\nexec_model = \"command\"\n\
             description = \"x\"\nsessions = true\nsnapshots = true\n"
        );
        std::fs::create_dir_all(dir.join("t").join(name)).unwrap();
        for (role, file, bytes) in files {
            std::fs::write(dir.join("t").join(name).join(file), bytes).unwrap();
            toml.push_str(&format!(
                "\n[[programs.files]]\nrole = \"{role}\"\nlocal_path = \"{name}/{file}\"\n\
                 asset_name = \"{file}\"\nsha256 = \"{}\"\nsize_bytes = {}\n",
                wasiverse_catalog::sha256_hex(bytes),
                bytes.len()
            ));
        }
        let manifest = CatalogManifest::from_toml_str(&toml).unwrap();
        ArtifactStore::new(dir.to_path_buf(), manifest)
    }

    #[test]
    fn the_library_a_run_mounts_is_the_file_whose_pin_was_checked() {
        let dir = tempfile::TempDir::new().unwrap();
        let checked: &[u8] = b"the library the catalog pins";
        let store = store_of(
            dir.path(),
            "python",
            &[
                ("plain", "python.wasm", b"\0asm"),
                ("stdlib", "lib.zip", checked),
            ],
        );
        let entry = resolve(store.manifest(), "python").unwrap();
        let (_, library) = verified_guest(&store, &entry, false, FileCheck::Remembered).unwrap();

        // Another file takes the library's name after its check and before it is mounted.
        let at = dir.path().join("t/python/lib.zip");
        std::fs::write(at.with_extension("new"), b"other bytes, put there after").unwrap();
        std::fs::rename(at.with_extension("new"), &at).unwrap();

        let (mut args, mut env, mut mounts) = (Vec::new(), BTreeMap::new(), Vec::new());
        let mut parts = GuestParts {
            args: &mut args,
            env: &mut env,
            mounts: &mut mounts,
            cwd: None,
            max_memory_bytes: None,
            writable_home: false,
            check: FileCheck::Remembered,
            limits: WasmLimits::default(),
        };
        attach_program_library(&entry, library, &[], &mut parts, "/home").unwrap();
        let lib = mounts
            .iter()
            .find(|m| m.guest_path == "/usr/local/lib")
            .unwrap();
        let MountBackend::Inline(fs) = &lib.backend else {
            panic!("the library is served inline");
        };
        let opened = fs
            .open(
                "python315.zip",
                false,
                true,
                wasiverse_wasi_p1::OpenFlags::default(),
                wasiverse_wasi_p1::AccessMode::ReadOnly,
                wasiverse_wasi_p1::FdFlags::default(),
            )
            .unwrap();
        assert_eq!(fs.read_at(opened.handle, 0, 1024).unwrap(), checked);
    }

    /// Both files a start reads, the program's and its library's, are read whole once. A check
    /// that says it reads them does.
    #[test]
    #[cfg(unix)]
    fn a_later_start_reads_neither_file_whole_and_a_whole_check_reads_both() {
        let dir = tempfile::TempDir::new().unwrap();
        let store = store_of(
            dir.path(),
            "python",
            &[
                ("snapshot", "python.wasm", b"\0asm"),
                ("stdlib", "lib.zip", b"the library"),
            ],
        );
        let entry = resolve(store.manifest(), "python").unwrap();
        let reads = |check| {
            let before = wasiverse_store::whole_reads();
            verified_guest(&store, &entry, false, check).unwrap();
            wasiverse_store::whole_reads() - before
        };
        // A file is remembered once it has been left alone for 2 seconds.
        std::thread::sleep(std::time::Duration::from_millis(2100));
        assert_eq!(reads(FileCheck::Remembered), 2);
        // A start may always read again, as it does when another holds the table, so it has a
        // few goes at reading neither.
        assert!((0..5).any(|_| reads(FileCheck::Remembered) == 0));
        for _ in 0..5 {
            assert_eq!(reads(FileCheck::Whole), 2);
        }
    }

    /// An archive of the one file `name` with the bytes `body`.
    fn archive_of(name: &str, body: &[u8]) -> Vec<u8> {
        let mut zip = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
        zip.start_file::<_, ()>(name, Default::default()).unwrap();
        std::io::Write::write_all(&mut zip, body).unwrap();
        zip.finish().unwrap().into_inner()
    }

    /// A store of `program` whose library is `library`, that library's mounts as a start makes
    /// them, and the one at `at`. `between` is called with the library's path and a handle that
    /// shares its place in the file with the checked one, before the mounts are made.
    fn library_mounted(
        dir: &std::path::Path,
        program: &str,
        library: &[u8],
        between: impl FnOnce(&std::path::Path, &std::fs::File),
    ) -> Vec<MountSpec> {
        let store = store_of(
            dir,
            program,
            &[("plain", "p.wasm", b"\0asm"), ("stdlib", "l.zip", library)],
        );
        let entry = resolve(store.manifest(), program).unwrap();
        let (_, library) = verified_guest(&store, &entry, false, FileCheck::Remembered).unwrap();
        let library = library.unwrap();
        let place = library.handle.try_clone().unwrap();
        between(&library.file.path, &place);
        let (mut args, mut env, mut mounts) = (Vec::new(), BTreeMap::new(), Vec::new());
        let mut parts = GuestParts {
            args: &mut args,
            env: &mut env,
            mounts: &mut mounts,
            cwd: None,
            max_memory_bytes: None,
            writable_home: false,
            check: FileCheck::Remembered,
            limits: WasmLimits::default(),
        };
        attach_program_library(&entry, Some(library), &[], &mut parts, "/home").unwrap();
        mounts
    }

    fn served_at<'a>(
        mounts: &'a [MountSpec],
        at: &str,
    ) -> &'a std::sync::Arc<dyn wasiverse_wasi_p1::HandleFs> {
        let mount = mounts.iter().find(|m| m.guest_path == at).unwrap();
        let MountBackend::Inline(fs) = &mount.backend else {
            panic!("the library is served inline");
        };
        fs
    }

    fn is_served(mounts: &[MountSpec], at: &str, file: &str) -> bool {
        let read = served_at(mounts, at).stat_path(file, true);
        read.is_ok_and(|stat| stat.size > 0)
    }

    /// Python's library with a font of matplotlib's in it, where that archive is mounted, and
    /// the font's path there.
    fn python_library() -> (Vec<u8>, &'static str, &'static str) {
        let data = archive_of("fonts/a.ttf", b"a font");
        let at = "/usr/local/lib/python315.zip/matplotlib/mpl-data";
        (
            archive_of("matplotlib/mpl-data.zip", &data),
            at,
            "fonts/a.ttf",
        )
    }

    /// Perl's library with one module in it, where it is mounted, and the module's path there.
    fn perl_library() -> (Vec<u8>, &'static str, &'static str) {
        let library = archive_of("lib/strict.pm", b"a module");
        (library, "/usr/local", "lib/strict.pm")
    }

    /// A start reads nothing of the library's archives, and a file in one is there once asked
    /// for. The library's file holds zeros while the mounts are made and its own bytes from then
    /// on, so a start that read an archive in it would have failed or served nothing.
    #[test]
    fn a_librarys_archive_is_read_when_the_program_first_asks_for_a_file_in_it() {
        for (program, (library, at, file)) in
            [("python", python_library()), ("perl", perl_library())]
        {
            let dir = tempfile::TempDir::new().unwrap();
            let mut path = None;
            let mounts = library_mounted(dir.path(), program, &library, |checked, _| {
                std::fs::write(checked, vec![0; library.len()]).unwrap();
                path = Some(checked.to_path_buf());
            });
            std::fs::write(path.unwrap(), &library).unwrap();
            assert!(is_served(&mounts, at, file), "{program}");
        }
    }

    /// The place in the library's file is where some other read left it, and the archive in it is
    /// read from its first byte all the same.
    #[test]
    fn a_librarys_archive_is_read_from_its_first_byte() {
        for (program, (library, at, file)) in
            [("python", python_library()), ("perl", perl_library())]
        {
            let dir = tempfile::TempDir::new().unwrap();
            let mut place = None;
            let mounts = library_mounted(dir.path(), program, &library, |_, handle| {
                place = Some(handle.try_clone().unwrap());
            });
            std::io::Seek::seek(&mut place.unwrap(), std::io::SeekFrom::End(0)).unwrap();
            assert!(is_served(&mounts, at, file), "{program}");
        }
    }

    /// Python is served its library through one handle, and the archive in it is read through the
    /// same one. Perl's library is an archive, and it has no handle until it is read.
    #[test]
    #[cfg(target_os = "linux")]
    fn a_library_not_yet_read_holds_no_file_open() {
        for (program, (library, ..), held) in
            [("python", python_library(), 1), ("perl", perl_library(), 0)]
        {
            let dir = tempfile::TempDir::new().unwrap();
            let mut path = None;
            let mounts = library_mounted(dir.path(), program, &library, |checked, _| {
                path = Some(checked.canonicalize().unwrap());
            });
            let path = path.unwrap();
            let open = std::fs::read_dir("/proc/self/fd")
                .unwrap()
                .filter_map(|fd| std::fs::read_link(fd.ok()?.path()).ok())
                .filter(|to| *to == path)
                .count();
            assert_eq!(open, held, "{program}");
            drop(mounts);
        }
    }

    /// The runs of one library are served one copy of an archive in it, each with open files of
    /// its own. A library no longer in the state it was checked in is not kept for a later run.
    #[test]
    #[cfg(unix)]
    fn an_archive_is_read_once_for_every_run_of_its_library() {
        let budget = || StagedByteBudget::new(1 << 20);
        let reads = std::cell::Cell::new(0);
        let read = |mut file: &std::fs::File| {
            reads.set(reads.get() + 1);
            let mut bytes = Vec::new();
            std::io::Read::read_to_end(&mut file, &mut bytes).ok()?;
            ZipFs::from_bytes(bytes).ok()
        };
        let dir = tempfile::TempDir::new().unwrap();
        let bytes = archive_of("kept.txt", b"kept once for every run");
        let store = store_of(
            dir.path(),
            "perl",
            &[("plain", "p.wasm", b"\0asm"), ("stdlib", "l.zip", &bytes)],
        );
        let entry = resolve(store.manifest(), "perl").unwrap();
        let checked = || {
            let check = FileCheck::Remembered;
            let (_, library) = verified_guest(&store, &entry, false, check).unwrap();
            whole_path(library.unwrap().file).unwrap()
        };
        let library = checked();
        let written = std::fs::File::options().write(true).open(&library.path);
        // A file written moments ago is not remembered, since it may be written again unseen.
        assert!(kept_archive(&library, "", &budget(), read).is_none());
        assert_eq!(reads.get(), 0);
        let long_ago = std::time::SystemTime::now() - std::time::Duration::from_secs(60);
        written.unwrap().set_modified(long_ago).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(2_100));
        let library = checked();
        let first = kept_archive(&library, "", &budget(), read).unwrap();
        let second = kept_archive(&library, "", &budget(), read).unwrap();
        assert_eq!(reads.get(), 1);
        let open = |fs: &ZipFs| {
            use wasiverse_wasi_p1::{AccessMode, FdFlags, HandleFs, OpenFlags};
            let (flags, fd) = (OpenFlags::default(), FdFlags::default());
            fs.open("kept.txt", false, true, flags, AccessMode::ReadOnly, fd)
                .unwrap()
                .handle
        };
        use wasiverse_wasi_p1::HandleFs;
        let (a, b) = (open(&first), open(&second));
        first.close(a, false).unwrap();
        assert!(first.read_at(a, 0, 4).is_err());
        assert_eq!(second.read_at(b, 0, 4).unwrap(), b"kept");
    }

    /// Perl's library is opened again when it is first read, so its bytes are checked again.
    #[test]
    fn an_archive_changed_after_the_start_is_not_served() {
        let (library, at, file) = perl_library();
        let dir = tempfile::TempDir::new().unwrap();
        let mut path = None;
        let mounts = library_mounted(dir.path(), "perl", &library, |checked, _| {
            path = Some(checked.to_path_buf());
        });
        let path = path.unwrap();
        let other = archive_of("lib/strict.pm", b"a changed module");
        std::fs::write(path.with_extension("new"), other).unwrap();
        std::fs::rename(path.with_extension("new"), &path).unwrap();
        let refused = served_at(&mounts, at).stat_path(file, true).unwrap_err();
        assert_eq!(refused.errno, Errno::Io);
        assert!(refused.message.contains("SHA-256 mismatch"), "{refused:?}");
    }

    #[test]
    fn a_run_and_a_session_are_handed_the_snapshots_own_memory() {
        let dir = tempfile::TempDir::new().unwrap();
        let module: &[u8] = b"\0asm\x01\0\0\0";
        let store = store_of(dir.path(), "toy", &[("reactor", "toy.wasm", module)]);
        let memory = vec![7; wasiverse_core::snapshot::SNAPSHOT_PAGE_BYTES];
        let made_by = SnapshotProvenance {
            program: "toy".to_string(),
            binary_sha256: wasiverse_catalog::sha256_hex(module),
            ..SnapshotProvenance::default()
        };
        let origin = made_by.checkpoint_origin(&memory);
        let image =
            Snapshot::of(wasiverse_core::snapshot::Snapshot::from_raw(memory, origin).unwrap());
        let engine = SandboxEngine::new(
            wasiverse_core::config::PoolConfig::on_demand(),
            wasiverse_core::cache::CacheConfig {
                dir: None,
                ..Default::default()
            },
        )
        .unwrap();
        let judge = GrantJudgeContext::default();
        let start = Some(&image);

        let mut run = RunConfig::default();
        let limits = WasmLimits::default();
        prepare_run_judged(
            &engine,
            &store,
            "toy",
            &[],
            &judge,
            &mut run,
            start,
            false,
            limits,
        )
        .unwrap();
        let mut session = SessionConfig::default();
        prepare_session_judged(
            &engine,
            &store,
            "toy",
            &[],
            &judge,
            &mut session,
            start,
            false,
            FileCheck::Remembered,
        )
        .unwrap();

        for handed in [run.snapshot_image, session.snapshot_image] {
            assert_eq!(handed.unwrap().as_ptr(), image.memory().as_ptr());
        }
    }
}

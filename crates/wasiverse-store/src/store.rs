#![forbid(unsafe_code)]
//! The store: a folder of programs' files, checked against their pins without writing, and
//! downloaded from a release URL, a mirror or a folder.

use crate::Error;
#[cfg(feature = "download")]
use crate::download::{
    BASE_URL_ENV, DownloadSource, Progress, STALE_TEMP_AGE, Source, effective_base_url,
    fetch_to_path, fetch_to_vec, remove_stale_temps, validate_download_url,
};
use std::cell::Cell;
use std::fs::File;
use std::path::{Path, PathBuf};
use wasiverse_catalog::{
    ArtifactFile, CatalogManifest, ProgramEntry, current_host_platform, sha256_reader,
};
#[cfg(unix)]
use {
    crate::checked::{Stamp, refusals, remember, remembers},
    std::time::SystemTime,
};

/// Where a download puts a program's precompiled module: the engine's compile cache. The store
/// fetches the module's bytes and checks them against their pin; the cache checks that they were
/// compiled for it, and keeps them.
pub trait PrecompiledCache {
    /// Whether the cache holds the module compiled from the file with this SHA-256.
    fn has_precompiled(&self, wasm_sha256: &str) -> bool;
    /// Keep `bytes`, the precompiled module of `program` for `cpu_profile`, whose source file is
    /// at `guest_path` in the store when it is there.
    fn install_precompiled(
        &self,
        program: &ProgramEntry,
        cpu_profile: &str,
        guest_path: Option<&Path>,
        bytes: Vec<u8>,
    ) -> Result<PathBuf, String>;
}

thread_local! {
    static WHOLE_READS: Cell<u64> = const { Cell::new(0) };
}

/// How many files this thread has read whole to check them against their pins. It is a count of
/// the thread's own, so a test that sees it stand still knows its own call read none.
pub fn whole_reads() -> u64 {
    WHOLE_READS.get()
}

/// Verification status for one catalog file on disk.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct DownloadedFile {
    pub program: String,
    pub role: String,
    pub path: PathBuf,
    pub sha256: String,
    pub size_bytes: u64,
}

/// Manages pinned `.wasm` / `.cwasm` / library files under a versioned local artifact directory.
#[derive(Debug, Clone)]
pub struct ArtifactStore {
    root: PathBuf,
    manifest: CatalogManifest,
}

impl ArtifactStore {
    /// Open an artifact store at `root` using the provided catalog manifest.
    pub fn new(root: PathBuf, manifest: CatalogManifest) -> Self {
        Self { root, manifest }
    }

    /// A store at `root` holding the catalog built into this crate.
    pub fn embedded_at(root: PathBuf) -> Result<Self, Error> {
        let manifest = CatalogManifest::embedded()
            .map_err(|e| Error::Artifact(format!("the built-in catalog: {e}")))?;
        Ok(Self::new(root, manifest))
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn manifest(&self) -> &CatalogManifest {
        &self.manifest
    }

    /// Whether the store's catalog is the one built in. It reads the built-in one to compare, so
    /// it is for a download or a compile, not for each start.
    pub fn has_built_in_catalog(&self) -> bool {
        CatalogManifest::embedded().is_ok_and(|built_in| built_in == self.manifest)
    }

    /// Resolve the local storage path for a program file, scoped by `<release_tag>/<local_path>`.
    pub fn local_path_for(&self, program: &ProgramEntry, file: &ArtifactFile) -> PathBuf {
        let tag = program
            .release_tag
            .as_deref()
            .unwrap_or(&self.manifest.release_tag);
        self.root.join(tag).join(&file.local_path)
    }

    /// Read-only verification fast-path: checks whether all non-precompiled files for `program`
    /// already exist on disk with matching pinned SHA-256 digests, without acquiring any write lock.
    pub fn verify_program_readonly(
        &self,
        program_name: &str,
    ) -> Result<Vec<DownloadedFile>, Error> {
        let program = self
            .manifest
            .resolve_program(program_name)
            .ok_or_else(|| Error::Artifact(format!("unknown program '{program_name}'")))?;
        if program.files.is_empty() {
            return Err(Error::Artifact(format!(
                "program '{}' has no pinned files in the catalog",
                program.name
            )));
        }
        let mut verified = Vec::new();
        for file in &program.files {
            if file.role == "cwasm" {
                continue;
            }
            verified.push(self.verify_file_readonly(program, file)?);
        }
        Ok(verified)
    }

    /// Check one file of `program` in the store against its pin, without writing.
    pub fn verify_file_readonly(
        &self,
        program: &ProgramEntry,
        file: &ArtifactFile,
    ) -> Result<DownloadedFile, Error> {
        self.open_verified(program, file)
            .map(|(checked, _)| checked)
    }

    /// Check one file of `program` in the store against its pin, and keep the handle the check
    /// read, at its start. What is read through it is the file that was checked, even when
    /// another file takes its name after the check.
    #[doc(hidden)]
    pub fn open_verified(
        &self,
        program: &ProgramEntry,
        file: &ArtifactFile,
    ) -> Result<(DownloadedFile, File), Error> {
        let path = self.local_path_for(program, file);
        let handle = open(&path)?;
        read_and_check(program, file, path, handle)
    }

    /// Check one file of `program` as [`ArtifactStore::open_verified`] does, reading it whole only
    /// when this process has not yet, when it is not in the state that read left it in, or when
    /// any check has refused it since. On
    /// Windows every call reads it: the standard library gives no time of change there, and a
    /// program that can write a file can set its other times back.
    #[doc(hidden)]
    pub fn open_checked(
        &self,
        program: &ProgramEntry,
        file: &ArtifactFile,
    ) -> Result<(DownloadedFile, File), Error> {
        #[cfg(unix)]
        return self.open_checked_at(program, file, SystemTime::now());
        #[cfg(not(unix))]
        self.open_verified(program, file)
    }

    /// [`ArtifactStore::open_checked`] at the time `now`, read before the file is opened. A write
    /// that lands while the file is read can leave coarse times as they were, so a time read
    /// after it would take the file as settled when it is not.
    ///
    /// The file is opened anew at each call, and only its state is remembered. Clones of one
    /// handle share one place in the file, so runs at the same time would move each other's.
    #[cfg(unix)]
    fn open_checked_at(
        &self,
        program: &ProgramEntry,
        file: &ArtifactFile,
        now: SystemTime,
    ) -> Result<(DownloadedFile, File), Error> {
        let path = self.local_path_for(program, file);
        let handle = open(&path)?;
        let before = Stamp::of(&handle);
        if before.is_some_and(|stamp| remembers(&path, &file.sha256, &stamp)) {
            return Ok((checked(program, file, path), handle));
        }
        let seen = refusals(&path);
        let (checked, handle) = read_and_check(program, file, path, handle)?;
        // The file is remembered only in a state it was in both before and after the read.
        if let Some(stamp) = before.filter(|stamp| stamp.settled(now))
            && Stamp::of(&handle) == before
            && let Some(seen) = seen
        {
            remember(&checked.path, &file.sha256, stamp, seen);
        }
        Ok((checked, handle))
    }

    /// The bytes of one file of `program` in the store, read once and checked against its pin.
    /// At most one byte more than the pinned size is read.
    #[doc(hidden)]
    pub fn read_verified(
        &self,
        program: &ProgramEntry,
        file: &ArtifactFile,
    ) -> Result<Vec<u8>, Error> {
        let path = self.local_path_for(program, file);
        let bytes = read_bytes(open(&path)?, &path, file.size_bytes)?;
        let actual = sha256_reader(&bytes[..], &file.asset_name)?;
        check_read(&path, &file.sha256, &actual).map(|()| bytes)
    }

    /// The files of `program_name` a download would fetch now, and their bytes on the wire: those
    /// absent from the store or of another size, and the precompiled module when `cache` lacks it.
    pub fn files_to_fetch(
        &self,
        program_name: &str,
        cache: Option<&dyn PrecompiledCache>,
        cpu_profile: &str,
    ) -> Result<(usize, u64), Error> {
        let program = self
            .manifest
            .resolve_program(program_name)
            .ok_or_else(|| Error::Artifact(format!("unknown program '{program_name}'")))?;
        let mut count = 0usize;
        let mut bytes = 0u64;
        for file in program.files.iter().filter(|f| f.role != "cwasm") {
            let path = self.local_path_for(program, file);
            let present = std::fs::metadata(&path).is_ok_and(|m| m.len() == file.size_bytes);
            if !present {
                count += 1;
                bytes += file.compressed_size_bytes.unwrap_or(file.size_bytes);
            }
        }
        if let (Some(cache_ref), Some(guest)) = (cache, program.primary_guest_file())
            && let Some(cwasm) = program.precompiled_for(current_host_platform(), cpu_profile)
            && !cache_ref.has_precompiled(&guest.sha256)
        {
            count += 1;
            bytes += cwasm.compressed_size_bytes.unwrap_or(cwasm.size_bytes);
        }
        Ok((count, bytes))
    }

    /// Download and SHA-256 verify all pinned files for `program_name` from `source` (including
    /// matching platform precompiled `.cwasm` into `cache` when present), calling
    /// `progress(done, total)` with the bytes read off the wire so far. Runs a read-only check
    /// first so read-only filesystems succeed with zero writes and zero HTTP calls when artifacts
    /// are already staged.
    #[cfg(feature = "download")]
    pub fn download_program_from(
        &self,
        program_name: &str,
        source: DownloadSource<'_>,
        cache: Option<&dyn PrecompiledCache>,
        cpu_profile: &str,
        progress: &mut dyn FnMut(u64, u64),
    ) -> Result<Vec<DownloadedFile>, Error> {
        let program = self
            .manifest
            .resolve_program(program_name)
            .ok_or_else(|| Error::Artifact(format!("unknown program '{program_name}'")))?;
        let (base, resolved) = match source {
            DownloadSource::Url(explicit) => {
                let (base, from_env) = effective_base_url(explicit, &self.manifest.base_url);
                if let Err(e) = validate_download_url(&base) {
                    let named = if from_env {
                        format!(" (from ${BASE_URL_ENV})")
                    } else {
                        String::new()
                    };
                    // Add where the URL came from to the reason, and keep the variant's prefix
                    // once.
                    let reason = match e {
                        Error::Download(reason) => reason,
                        other => other.to_string(),
                    };
                    return Err(Error::Download(format!("{reason}{named}")));
                }
                (Some(base), Source::Url)
            }
            DownloadSource::Folder(dir) => (None, Source::Folder(dir)),
        };
        let url_of = |file: &ArtifactFile| {
            base.as_deref()
                .map(|b| self.manifest.asset_url(program, file, Some(b)))
                .unwrap_or_default()
        };
        let guest_sha = program.primary_guest_file().map(|f| f.sha256.as_str());
        let needs_cwasm = match (cache, guest_sha) {
            (Some(cache_ref), Some(sha)) => {
                program
                    .precompiled_for(current_host_platform(), cpu_profile)
                    .is_some()
                    && !cache_ref.has_precompiled(sha)
            }
            _ => false,
        };
        // A download that was stopped leaves its temporary file; clear this program's old ones.
        for file in program.files.iter().filter(|f| f.role != "cwasm") {
            remove_stale_temps(&self.local_path_for(program, file), STALE_TEMP_AGE);
        }
        let (_, total) = self.files_to_fetch(program_name, cache, cpu_profile)?;
        let mut meter = Progress::new(total, progress);

        let fetch_cwasm = |meter: &mut Progress<'_>| -> Result<(), Error> {
            let Some(cache_ref) = cache else {
                return Ok(());
            };
            let Some(cwasm_file) = program.precompiled_for(current_host_platform(), cpu_profile)
            else {
                return Ok(());
            };
            let raw = fetch_to_vec(&resolved, &url_of(cwasm_file), cwasm_file, meter)?;
            let guest_path = program
                .primary_guest_file()
                .map(|g| self.local_path_for(program, g));
            cache_ref
                .install_precompiled(program, cpu_profile, guest_path.as_deref(), raw)
                .map_err(Error::Precompiled)?;
            Ok(())
        };

        if let Ok(already_ok) = self.verify_program_readonly(program_name) {
            if needs_cwasm {
                fetch_cwasm(&mut meter)?;
            }
            return Ok(already_ok);
        }

        let mut results = Vec::new();
        for file in &program.files {
            if file.role == "cwasm" {
                continue;
            }
            let dest = self.local_path_for(program, file);
            // A file another download put in place, or one left from before, is checked and used.
            if let Ok(existing) = open_named(&dest)
                && let Ok(actual) = sha256_reader(existing, &file.asset_name)
                && actual == file.sha256
            {
                results.push(DownloadedFile {
                    program: program.name.clone(),
                    role: file.role.clone(),
                    path: dest,
                    sha256: actual,
                    size_bytes: file.size_bytes,
                });
                continue;
            }
            let written = fetch_to_path(&resolved, &url_of(file), file, &dest, &mut meter)?;
            results.push(DownloadedFile {
                program: program.name.clone(),
                role: file.role.clone(),
                path: dest,
                sha256: file.sha256.clone(),
                size_bytes: written,
            });
        }

        if needs_cwasm {
            fetch_cwasm(&mut meter)?;
        }
        Ok(results)
    }
}

/// Open a path a caller named, or one below a folder a caller named. On Unix a terminal there does
/// not become this process's own.
pub(crate) fn open_named(path: &Path) -> std::io::Result<File> {
    let mut options = std::fs::OpenOptions::new();
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::custom_flags(&mut options, libc::O_NOCTTY);
    options.read(true).open(path)
}

fn open(path: &Path) -> Result<File, Error> {
    let shown = path.display();
    open_named(path).map_err(|e| match is_out_of_files(&e) {
        true => Error::Io(std::io::Error::other(format!(
            "opening '{shown}' failed: this process has as many files open as it may"
        ))),
        false => Error::Artifact(format!("missing file '{shown}': {e}")),
    })
}

/// Whether `e` says that this process, or the system, has as many files open as it may. It says
/// nothing of the file, and passes once some are closed.
fn is_out_of_files(e: &std::io::Error) -> bool {
    #[cfg(unix)]
    const CODES: [i32; 2] = [libc::EMFILE, libc::ENFILE];
    // ERROR_TOO_MANY_OPEN_FILES.
    #[cfg(not(unix))]
    const CODES: [i32; 1] = [4];
    e.raw_os_error().is_some_and(|code| CODES.contains(&code))
}

/// Read the file `handle` is open on whole, check it against its pin, and give the handle back at
/// its start.
fn read_and_check(
    program: &ProgramEntry,
    file: &ArtifactFile,
    path: PathBuf,
    mut handle: File,
) -> Result<(DownloadedFile, File), Error> {
    use std::io::{Seek, SeekFrom};
    WHOLE_READS.set(WHOLE_READS.get() + 1);
    let actual = sha256_reader(&mut handle, &file.asset_name)?;
    check_read(&path, &file.sha256, &actual)?;
    handle
        .seek(SeekFrom::Start(0))
        .map_err(|e| Error::Artifact(format!("cannot read '{}': {e}", path.display())))?;
    Ok((checked(program, file, path), handle))
}

/// The bytes of the file `handle` is open on, and at most one more than the `size` it is to have.
fn read_bytes(handle: File, path: &Path, size: u64) -> Result<Vec<u8>, Error> {
    use std::io::Read;
    let most = size.saturating_add(1);
    let there = handle.metadata().map_or(0, |meta| meta.len());
    let mut bytes = Vec::with_capacity(most.min(there.saturating_add(1)) as usize);
    handle
        .take(most)
        .read_to_end(&mut bytes)
        .map_err(|e| Error::Artifact(format!("cannot read '{}': {e}", path.display())))?;
    Ok(bytes)
}

/// The bytes of a file that a start has checked, read after it through a handle opened now, so
/// that none is held open in between. They are checked against its pin again, unless this process
/// remembers the file in the state it is in.
#[doc(hidden)]
pub fn read_again(checked: &DownloadedFile) -> Result<Vec<u8>, Error> {
    let handle = open(&checked.path)?;
    #[cfg(unix)]
    let known =
        Stamp::of(&handle).is_some_and(|now| remembers(&checked.path, &checked.sha256, &now));
    #[cfg(not(unix))]
    let known = false;
    let bytes = read_bytes(handle, &checked.path, checked.size_bytes)?;
    if !known {
        WHOLE_READS.set(WHOLE_READS.get() + 1);
        let actual = sha256_reader(&bytes[..], &checked.role)?;
        check_read(&checked.path, &checked.sha256, &actual)?;
    }
    Ok(bytes)
}

/// What `read` makes of a file that a start has checked, or `None` unless this process remembers
/// the file in the state it is in both before the read and after it. What it gives is then of
/// the pinned bytes, and may outlive the start.
#[doc(hidden)]
pub fn read_as_checked<T>(
    checked: &DownloadedFile,
    read: impl FnOnce(&File) -> Option<T>,
) -> Option<T> {
    #[cfg(unix)]
    {
        let file = open(&checked.path).ok()?;
        let same =
            || Stamp::of(&file).is_some_and(|now| remembers(&checked.path, &checked.sha256, &now));
        if !same() {
            return None;
        }
        read(&file).filter(|_| same())
    }
    #[cfg(not(unix))]
    {
        let _ = (checked, read);
        None
    }
}

/// Whether `actual`, the digest of the bytes just read from the file at `path`, is its `pin`. When
/// it is not, no start goes by an earlier check of the file again.
fn check_read(path: &Path, pin: &str, actual: &str) -> Result<(), Error> {
    if actual == pin {
        return Ok(());
    }
    #[cfg(unix)]
    crate::checked::refuse(path, pin);
    Err(Error::Artifact(format!(
        "SHA-256 mismatch for '{}': expected {pin}, got {actual}",
        path.display(),
    )))
}

/// The file of `program` at `path`, which matches the pin of `file`.
fn checked(program: &ProgramEntry, file: &ArtifactFile, path: PathBuf) -> DownloadedFile {
    DownloadedFile {
        program: program.name.clone(),
        role: file.role.clone(),
        path,
        sha256: file.sha256.clone(),
        size_bytes: file.size_bytes,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    #[cfg(unix)]
    use {
        crate::checked::{hold, hold_to_look, refuse},
        std::io::Write,
        std::os::unix::fs::MetadataExt,
        std::sync::{Mutex, MutexGuard},
        std::time::{Duration, UNIX_EPOCH},
    };

    const PINNED: &[u8] = b"the bytes the catalog pins";
    const OTHER: &[u8] = b"as many bytes, all of them";

    /// A store of one program of one file, which holds `bytes` whatever its pin says.
    struct Fixture {
        store: ArtifactStore,
        path: PathBuf,
        _dir: tempfile::TempDir,
        /// The table is the process's own, and one test keeps it from the others.
        #[cfg(unix)]
        _alone: MutexGuard<'static, ()>,
    }

    impl Fixture {
        fn holding(bytes: &[u8]) -> Self {
            #[cfg(unix)]
            static ALONE: Mutex<()> = Mutex::new(());
            let dir = tempfile::tempdir().unwrap();
            let catalog = format!(
                "schema_version = 1\nrelease_tag = \"t\"\nwasmtime_version = \"51.0.2\"\n\
                 base_url = \"https://example.invalid\"\n\n[[programs]]\nname = \"toy\"\n\
                 tier = 1\nversion = \"1\"\nlicense = \"x\"\nexec_model = \"command\"\n\
                 description = \"x\"\n\n[[programs.files]]\nrole = \"plain\"\n\
                 local_path = \"toy.wasm\"\nasset_name = \"toy.wasm\"\nsha256 = \"{}\"\n\
                 size_bytes = {}\n",
                wasiverse_catalog::sha256_hex(PINNED),
                PINNED.len()
            );
            let manifest = CatalogManifest::from_toml_str(&catalog).unwrap();
            let path = dir.path().join("t/toy.wasm");
            fs::create_dir(dir.path().join("t")).unwrap();
            fs::write(&path, bytes).unwrap();
            Self {
                store: ArtifactStore::new(dir.path().to_path_buf(), manifest),
                path,
                _dir: dir,
                #[cfg(unix)]
                _alone: ALONE.lock().unwrap_or_else(|e| e.into_inner()),
            }
        }

        fn file(&self) -> (&ProgramEntry, &ArtifactFile) {
            let program = &self.store.manifest().programs[0];
            (program, &program.files[0])
        }

        #[cfg(unix)]
        fn stamp(&self) -> Stamp {
            Stamp::of(&File::open(&self.path).unwrap()).unwrap()
        }

        /// Check the file as a call does that starts `age` after its last change: whether it was
        /// read whole, or the refusal.
        #[cfg(unix)]
        fn check_at(&self, age: Duration) -> Result<bool, String> {
            let (program, file) = self.file();
            let now = UNIX_EPOCH + Duration::from_nanos(self.stamp().changed as u64) + age;
            let before = whole_reads();
            let checked = self.store.open_checked_at(program, file, now);
            let (_, mut handle) = checked.map_err(|e| e.to_string())?;
            let mut read = Vec::new();
            std::io::Read::read_to_end(&mut handle, &mut read).unwrap();
            assert_eq!(read, PINNED, "the handle is at the file's start");
            Ok(whole_reads() > before)
        }
    }

    #[cfg(unix)]
    const NEW: Duration = Duration::from_secs(1);
    #[cfg(unix)]
    const OLD: Duration = Duration::from_secs(3);

    #[cfg(unix)]
    fn refused(said: Result<bool, String>) {
        let words = said.unwrap_err();
        assert!(words.contains("SHA-256 mismatch for "), "{words}");
    }

    #[test]
    #[cfg(unix)]
    fn a_file_is_read_whole_once_while_it_stays_the_same() {
        let toy = Fixture::holding(PINNED);
        assert_eq!(toy.check_at(OLD), Ok(true));
        assert_eq!(toy.check_at(OLD), Ok(false));
        assert_eq!(toy.check_at(OLD), Ok(false));
    }

    /// A store may be named from the working folder, and a library is read later by its whole path,
    /// since the caller may have moved by then. One file is remembered under both names.
    #[test]
    #[cfg(unix)]
    fn a_file_checked_by_a_relative_path_is_not_read_again_by_its_whole_one() {
        let mut toy = Fixture::holding(PINNED);
        let here = std::env::current_dir().unwrap();
        let up = "../".repeat(here.components().count() - 1);
        let root = Path::new(&up).join(toy.store.root().strip_prefix("/").unwrap());
        assert!(root.is_relative());
        toy.store = ArtifactStore::new(root, toy.store.manifest().clone());
        assert_eq!(toy.check_at(OLD), Ok(true));
        let (program, file) = toy.file();
        let mut library = checked(program, file, toy.store.local_path_for(program, file));
        library.path = std::path::absolute(&library.path).unwrap();
        let before = whole_reads();
        assert_eq!(read_again(&library).unwrap(), PINNED);
        assert_eq!(whole_reads(), before);
    }

    /// The time of the last write can be set back, and the time of the last change cannot.
    #[test]
    #[cfg(unix)]
    fn a_file_changed_in_place_with_its_size_and_time_kept_is_refused() {
        let toy = Fixture::holding(PINNED);
        assert_eq!(toy.check_at(OLD), Ok(true));
        let state = || {
            let meta = fs::metadata(&toy.path).unwrap();
            let changed = (meta.ctime(), meta.ctime_nsec());
            (meta.ino(), meta.len(), meta.modified().unwrap(), changed)
        };
        let before = state();
        // A write within one tick of the file system's clock leaves the time as it was.
        while state().3 == before.3 {
            let mut file = File::options().write(true).open(&toy.path).unwrap();
            file.write_all(OTHER).unwrap();
            file.set_modified(before.2).unwrap();
        }
        let after = state();
        assert_eq!(
            (after.0, after.1, after.2),
            (before.0, before.1, before.2),
            "only the time of the last change says so"
        );
        refused(toy.check_at(OLD));
    }

    #[test]
    #[cfg(unix)]
    fn a_file_renamed_into_place_is_refused() {
        let toy = Fixture::holding(PINNED);
        assert_eq!(toy.check_at(OLD), Ok(true));
        let other = toy.path.with_extension("new");
        fs::write(&other, OTHER).unwrap();
        fs::rename(&other, &toy.path).unwrap();
        refused(toy.check_at(OLD));
    }

    #[test]
    #[cfg(unix)]
    fn a_file_just_written_is_read_again() {
        let toy = Fixture::holding(PINNED);
        assert_eq!(toy.check_at(NEW), Ok(true));
        assert_eq!(toy.check_at(NEW), Ok(true));
        assert_eq!(toy.check_at(OLD), Ok(true));
        assert_eq!(toy.check_at(OLD), Ok(false));
    }

    /// The check is told a time 1 second after the file's last change, and the clock says over 2
    /// as it ends. A write in between could have left the times as they were, so the file is not
    /// taken as settled.
    #[test]
    #[cfg(unix)]
    fn a_file_new_as_its_check_starts_and_old_as_it_ends_is_read_again() {
        let toy = Fixture::holding(PINNED);
        std::thread::sleep(Duration::from_millis(2100));
        assert_eq!(toy.check_at(NEW), Ok(true));
        assert_eq!(toy.check_at(OLD), Ok(true));
    }

    #[test]
    #[cfg(unix)]
    fn a_file_that_does_not_match_is_never_remembered() {
        let toy = Fixture::holding(OTHER);
        refused(toy.check_at(OLD));
        refused(toy.check_at(OLD));
    }

    /// Two catalogs can pin other bytes for one path. A match with one is no match with the other.
    #[test]
    #[cfg(unix)]
    fn a_file_remembered_under_one_pin_is_refused_under_another() {
        let toy = Fixture::holding(PINNED);
        assert_eq!(toy.check_at(OLD), Ok(true));
        let mut manifest = toy.store.manifest().clone();
        manifest.programs[0].files[0].sha256 = wasiverse_catalog::sha256_hex(OTHER);
        let other = ArtifactStore::new(toy.store.root().to_path_buf(), manifest);
        let program = &other.manifest().programs[0];
        let now = UNIX_EPOCH + Duration::from_nanos(toy.stamp().changed as u64) + OLD;
        let said = other.open_checked_at(program, &program.files[0], now);
        refused(said.map(|_| false).map_err(|e| e.to_string()));
        assert_eq!(toy.check_at(OLD), Ok(false));
    }

    /// A table another thread holds is not waited for, as a forked process would wait for ever.
    #[test]
    #[cfg(unix)]
    fn a_file_is_read_whole_while_the_table_is_held() {
        let toy = Fixture::holding(PINNED);
        assert_eq!(toy.check_at(OLD), Ok(true));
        let held = hold();
        assert_eq!(toy.check_at(OLD), Ok(true));
        drop(held);
        assert_eq!(toy.check_at(OLD), Ok(false));
    }

    /// Starts that arrive together look their files up at one moment, and none of them reads a
    /// file again for it.
    #[test]
    #[cfg(unix)]
    fn a_file_is_not_read_again_while_another_start_looks_one_up() {
        let toy = Fixture::holding(PINNED);
        assert_eq!(toy.check_at(OLD), Ok(true));
        let _held = hold_to_look();
        assert_eq!(toy.check_at(OLD), Ok(false));
    }

    /// Give `toy` other bytes and have the table hold their state, as after a change that the
    /// file system records in none of the file's times.
    #[cfg(unix)]
    fn changed_with_no_record(toy: &Fixture) {
        assert_eq!(toy.check_at(OLD), Ok(true));
        fs::write(&toy.path, OTHER).unwrap();
        let (_, file) = toy.file();
        let seen = refusals(&toy.path).unwrap();
        remember(&toy.path, &file.sha256, toy.stamp(), seen);
        assert!(remembers(&toy.path, &file.sha256, &toy.stamp()));
    }

    /// A check that reads a file whole finds a change the file system does not record. The next
    /// start then reads the file too, and does not go by what an earlier start saw.
    #[test]
    #[cfg(unix)]
    fn a_file_a_whole_check_refused_is_read_whole_by_the_next_start() {
        let toy = Fixture::holding(PINNED);
        changed_with_no_record(&toy);
        let (program, file) = toy.file();
        assert!(toy.store.open_verified(program, file).is_err());
        refused(toy.check_at(OLD));
        // The right bytes are back, and are read once and remembered again.
        fs::write(&toy.path, PINNED).unwrap();
        assert_eq!(toy.check_at(OLD), Ok(true));
        assert_eq!(toy.check_at(OLD), Ok(false));
    }

    /// The bytes of a file read into memory are checked as a file read whole is.
    #[test]
    #[cfg(unix)]
    fn a_file_refused_as_its_bytes_are_taken_is_read_whole_by_the_next_start() {
        let toy = Fixture::holding(PINNED);
        changed_with_no_record(&toy);
        let (program, file) = toy.file();
        assert!(toy.store.read_verified(program, file).is_err());
        refused(toy.check_at(OLD));
    }

    /// The table can be held as a file is refused, in a forked process for ever. The refusal
    /// still counts, and then every file is read again once.
    #[test]
    #[cfg(unix)]
    fn a_refusal_counts_while_the_table_is_held() {
        let toy = Fixture::holding(PINNED);
        changed_with_no_record(&toy);
        let (program, file) = toy.file();
        let held = hold_to_look();
        assert!(toy.store.open_verified(program, file).is_err());
        refused(toy.check_at(OLD));
        drop(held);
        refused(toy.check_at(OLD));
    }

    /// A library read after the start that checked it goes by that check while the file stays as
    /// it was, and is checked again when it does not.
    #[test]
    #[cfg(unix)]
    fn a_file_read_again_after_its_check_is_checked_unless_it_is_remembered() {
        let toy = Fixture::holding(PINNED);
        let (program, file) = toy.file();
        let (checked, _) = toy.store.open_verified(program, file).unwrap();
        let read = || {
            let before = whole_reads();
            let bytes = read_again(&checked).map_err(|e| e.to_string())?;
            assert_eq!(bytes, PINNED);
            Ok(whole_reads() > before)
        };
        assert_eq!(read(), Ok(true));
        assert_eq!(toy.check_at(OLD), Ok(true));
        assert_eq!(read(), Ok(false));
        fs::write(toy.path.with_extension("new"), OTHER).unwrap();
        fs::rename(toy.path.with_extension("new"), &toy.path).unwrap();
        refused(read());
        fs::remove_file(&toy.path).unwrap();
        assert!(read().unwrap_err().contains("missing file "));
    }

    /// A start that began to read a file before a check refused it does not have it remembered.
    #[test]
    #[cfg(unix)]
    fn a_file_refused_while_a_start_reads_it_is_not_remembered() {
        let toy = Fixture::holding(PINNED);
        let (_, file) = toy.file();
        let before = refusals(&toy.path).unwrap();
        refuse(&toy.path, &file.sha256);
        remember(&toy.path, &file.sha256, toy.stamp(), before);
        assert_eq!(toy.check_at(OLD), Ok(true));
        assert_eq!(toy.check_at(OLD), Ok(false));
    }

    #[test]
    #[cfg(windows)]
    fn every_start_reads_the_file_whole() {
        let toy = Fixture::holding(PINNED);
        std::thread::sleep(std::time::Duration::from_millis(2100));
        let (program, file) = toy.file();
        let before = whole_reads();
        for _ in 0..3 {
            toy.store.open_checked(program, file).unwrap();
        }
        assert_eq!(whole_reads() - before, 3);
        fs::write(&toy.path, OTHER).unwrap();
        assert!(toy.store.open_checked(program, file).is_err());
    }
}

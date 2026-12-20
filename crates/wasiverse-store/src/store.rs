#![forbid(unsafe_code)]
//! The store: a folder of programs' files, checked against their pins without writing, and
//! downloaded from a release URL, a mirror or a folder.

use crate::Error;
#[cfg(feature = "download")]
use crate::download::{
    BASE_URL_ENV, DownloadSource, Progress, STALE_TEMP_AGE, Source, effective_base_url,
    fetch_to_path, fetch_to_vec, remove_stale_temps, validate_download_url,
};
use std::fs::File;
use std::path::{Path, PathBuf};
use wasiverse_catalog::{
    ArtifactFile, CatalogManifest, ProgramEntry, current_host_platform, sha256_reader,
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
        use std::io::{Seek, SeekFrom};
        let path = self.local_path_for(program, file);
        let mut f = File::open(&path)
            .map_err(|e| Error::Artifact(format!("missing file '{}': {e}", path.display())))?;
        let actual = sha256_reader(&mut f, &file.asset_name)?;
        check_pin(program, file, path, actual).and_then(|checked| {
            f.seek(SeekFrom::Start(0)).map_err(|e| {
                Error::Artifact(format!("cannot read '{}': {e}", checked.path.display()))
            })?;
            Ok((checked, f))
        })
    }

    /// The bytes of one file of `program` in the store, read once and checked against its pin.
    /// At most one byte more than the pinned size is read.
    #[doc(hidden)]
    pub fn read_verified(
        &self,
        program: &ProgramEntry,
        file: &ArtifactFile,
    ) -> Result<Vec<u8>, Error> {
        use std::io::Read;
        let path = self.local_path_for(program, file);
        let f = File::open(&path)
            .map_err(|e| Error::Artifact(format!("missing file '{}': {e}", path.display())))?;
        let mut bytes = Vec::new();
        f.take(file.size_bytes.saturating_add(1))
            .read_to_end(&mut bytes)
            .map_err(|e| Error::Artifact(format!("cannot read '{}': {e}", path.display())))?;
        let actual = sha256_reader(&bytes[..], &file.asset_name)?;
        check_pin(program, file, path, actual).map(|_| bytes)
    }

    /// Download and SHA-256 verify all pinned files for `program_name` (including matching platform
    /// precompiled `.cwasm` into `cache` when present). Runs read-only check first so read-only
    /// filesystems succeed with zero writes and zero HTTP calls when artifacts are already staged.
    /// With no `base_url_override`, `$WASIVERSE_BASE_URL` names a mirror when it is set.
    #[cfg(feature = "download")]
    pub fn download_program(
        &self,
        program_name: &str,
        base_url_override: Option<&str>,
        cache: Option<&dyn PrecompiledCache>,
        cpu_profile: &str,
    ) -> Result<Vec<DownloadedFile>, Error> {
        self.download_program_from(
            program_name,
            DownloadSource::Url(base_url_override),
            cache,
            cpu_profile,
            &mut |_, _| {},
        )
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

    /// Download `program_name` from `source`, as [`Self::download_program`] does, calling
    /// `progress(done, total)` with the bytes read off the wire so far.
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
            if let Ok(existing) = File::open(&dest)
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

/// The checked file of `program` at `path`, when `actual` is the digest `file` pins.
fn check_pin(
    program: &ProgramEntry,
    file: &ArtifactFile,
    path: PathBuf,
    actual: String,
) -> Result<DownloadedFile, Error> {
    if actual != file.sha256 {
        return Err(Error::Artifact(format!(
            "SHA-256 mismatch for '{}': expected {}, got {actual}",
            path.display(),
            file.sha256
        )));
    }
    Ok(DownloadedFile {
        program: program.name.clone(),
        role: file.role.clone(),
        path,
        sha256: actual,
        size_bytes: file.size_bytes,
    })
}

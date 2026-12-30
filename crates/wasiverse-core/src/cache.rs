//! Guarded file-backed `.cwasm` module cache and process-private arbitrary `.wasm` memory LRU.
//!
//! All compiled-module deserialization in the crate passes through the single audited `unsafe`
//! call to `wasmtime::Module::deserialize_open_file` in `deserialize_verified_file`, after OS
//! ownership, permission, link-count, and pinned-digest checks have succeeded.

use crate::KnownModules;
use crate::error::CoreError;
#[cfg(feature = "cranelift")]
use crate::error::not_compiled;
use crate::platform::{
    create_cache_file_if_absent, file_stamp, is_out_of_files, open_verified_cache_file,
    out_of_files, verify_existing_cache_dir, verify_or_create_cache_dir, write_atomic_cache_file,
};
use crate::process::process;
use crate::wasm_limits::{WasmLimits, check_wasm_limits};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError, Weak};
use wasiverse_catalog::{current_host_platform, sha256_hex, verify_bytes_sha256};
use wasmtime::{Engine, Module};

/// Default byte budget for the process-private in-memory arbitrary `.wasm` LRU cache (128 MiB).
pub const DEFAULT_ARBITRARY_LRU_BYTES: usize = 128 * 1024 * 1024;

/// The most modules of the caller's own files that are kept, however small the files. Each takes
/// two of the 65,530 ranges of memory that Linux lets a process have.
const MOST_KEPT_MODULES: usize = 4096;

/// How many caches have kept a module of the caller's own files. Each engine has one cache.
static CACHES_IN_USE: AtomicUsize = AtomicUsize::new(0);

/// The caches of the engines there are. It is never held while one of them is.
static CACHES: Mutex<Vec<Weak<Mutex<LruInner>>>> = Mutex::new(Vec::new());

/// What is being made now, by its key. A caller who wants what another is making waits for it,
/// so many first requests for one program compile it once, and hold the memory of one compile.
struct UnderWay<K: Ord> {
    keys: Mutex<BTreeSet<K>>,
    ended: Condvar,
}

/// The right to make what has this key. The callers who wait for it go on when it is dropped.
struct Making<'a, K: Ord> {
    of: &'a UnderWay<K>,
    key: K,
}

impl<K: Ord> Default for UnderWay<K> {
    fn default() -> Self {
        Self {
            keys: Mutex::new(BTreeSet::new()),
            ended: Condvar::new(),
        }
    }
}

/// Whether this is one of the threads that compiles share, as when the caller asks for its
/// programs from a parallel loop of its own. Were it to wait for a compile, that compile could
/// wait for this thread.
fn is_a_thread_of_compiles() -> bool {
    #[cfg(feature = "cranelift")]
    {
        rayon_core::current_thread_index().is_some()
    }
    #[cfg(not(feature = "cranelift"))]
    {
        false
    }
}

impl<K: Ord + Clone> UnderWay<K> {
    /// The right to make what has `key`. When another caller is making it, wait until that one
    /// ends, well or not, and give nothing. A caller given nothing that still does not find the
    /// thing made makes it at once, so a file that does not compile is not refused to one caller
    /// after the other. A thread that compiles run on waits for none, and makes it beside.
    fn begin(&self, key: K) -> Option<Making<'_, K>> {
        let mut keys = self.keys.lock().unwrap_or_else(PoisonError::into_inner);
        if keys.insert(key.clone()) {
            return Some(Making { of: self, key });
        }
        while !is_a_thread_of_compiles() && keys.contains(&key) {
            keys = self
                .ended
                .wait(keys)
                .unwrap_or_else(PoisonError::into_inner);
        }
        None
    }
}

impl<K: Ord> Drop for Making<'_, K> {
    fn drop(&mut self) {
        self.of
            .keys
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .remove(&self.key);
        self.of.ended.notify_all();
    }
}

#[cfg(feature = "cranelift")]
struct Sha256Hasher(sha2::Sha256);

#[cfg(feature = "cranelift")]
impl std::hash::Hasher for Sha256Hasher {
    fn finish(&self) -> u64 {
        0
    }

    fn write(&mut self, bytes: &[u8]) {
        use sha2::Digest;
        self.0.update(bytes);
    }
}

/// Compute the 16-hex-character engine compatibility tag from Wasmtime's own
/// `precompile_compatibility_hash()` (or a deterministic AOT tag when Cranelift is compiled out).
pub fn engine_compat_hash(engine: &Engine) -> Result<String, CoreError> {
    #[cfg(feature = "cranelift")]
    {
        use sha2::Digest;
        use std::hash::Hash;
        let mut hasher = Sha256Hasher(sha2::Sha256::new());
        engine.precompile_compatibility_hash().hash(&mut hasher);
        let digest = hasher.0.finalize();
        let mut hex = String::with_capacity(16);
        for b in &digest[..8] {
            use std::fmt::Write;
            let _ = write!(&mut hex, "{b:02x}");
        }
        Ok(hex)
    }
    #[cfg(not(feature = "cranelift"))]
    {
        let _ = engine;
        // A patch release can fix the compiler that made a module, so the full version stands
        // here, and code an earlier patch made is never looked for.
        let tag = format!("wasiverse-wasmtime-{}-aot", wasmtime_environ::VERSION);
        Ok(sha256_hex(tag.as_bytes())[..16].to_string())
    }
}

/// Build the canonical `.cwasm` filename for a guest digest, Wasmtime version, host platform,
/// CPU profile (`"native"` or `"portable"`), and engine compatibility hash.
pub fn cwasm_filename(
    program_sha256: &str,
    wasmtime_ver: &str,
    platform: &str,
    cpu_profile: &str,
    engine_hash: &str,
) -> String {
    let short_guest = &program_sha256[..program_sha256.len().min(32)];
    let short_eng = &engine_hash[..engine_hash.len().min(16)];
    format!("{short_guest}-wt{wasmtime_ver}-{platform}-{cpu_profile}-{short_eng}.cwasm")
}

/// Verification token proving a `.cwasm` payload passed its pinned SHA-256 check before entering
/// the guarded module cache. Cannot be constructed outside verified artifact ingestion or local
/// compilation of verified `.wasm` bytes.
pub struct VerifiedCompiledBytes {
    bytes: Vec<u8>,
    program_sha256: String,
    cpu_profile: String,
    has_start_section: bool,
}

impl VerifiedCompiledBytes {
    /// Construct a verified token by checking downloaded `.cwasm` bytes against the exact SHA-256
    /// pinned in the installed catalog manifest. Restricted to crate-internal verified artifact
    /// ingestion so callers outside `wasiverse-core` cannot supply arbitrary hashes.
    pub(crate) fn from_pinned_download(
        cwasm_bytes: Vec<u8>,
        expected_cwasm_sha256: &str,
        program_sha256: String,
        cpu_profile: String,
        asset_name: &str,
        has_start_section: bool,
    ) -> Result<Self, CoreError> {
        verify_bytes_sha256(&cwasm_bytes, expected_cwasm_sha256, asset_name).map_err(|e| {
            CoreError::UnverifiedModule(format!(
                "the downloaded compiled program does not match its SHA-256 pin: {e}"
            ))
        })?;
        Ok(Self {
            bytes: cwasm_bytes,
            program_sha256,
            cpu_profile,
            has_start_section,
        })
    }

    /// Construct a verified token from bytes just compiled locally by our own `Engine`.
    #[cfg(feature = "cranelift")]
    pub(crate) fn from_local_compile(
        bytes: Vec<u8>,
        program_sha256: String,
        cpu_profile: String,
        has_start_section: bool,
    ) -> Self {
        Self {
            bytes,
            program_sha256,
            cpu_profile,
            has_start_section,
        }
    }

    pub fn program_sha256(&self) -> &str {
        &self.program_sha256
    }

    pub fn cpu_profile(&self) -> &str {
        &self.cpu_profile
    }

    pub fn bytes(&self) -> &[u8] {
        &self.bytes
    }

    pub fn has_start_section(&self) -> bool {
        self.has_start_section
    }
}

/// Options governing `.cwasm` caching behavior.
#[derive(Debug, Clone)]
pub struct CacheConfig {
    /// Guarded disk directory, or `None` to keep compiled modules in memory only.
    pub dir: Option<PathBuf>,
    /// Allow loading from a root-owned `0755` system cache directory.
    pub allow_system_cache: bool,
    /// Check each entry's BLAKE3 hash, from the record beside it, before mapping it. Off by
    /// default, since it reads the whole module on the hot path.
    pub verify_blake3_on_load: bool,
    /// Load an entry whose record names another file, as in a cache copied from another folder
    /// or host, when its bytes are the ones its record names, and write the record again so the
    /// next start reads nothing. Off by default: such an entry is not loaded, and the program is
    /// compiled again. A compiled module is native code, and the record that vouches for a copied
    /// entry came with the copy, so whoever made the copy chose what runs.
    pub trust_copied_cache: bool,
}

impl Default for CacheConfig {
    fn default() -> Self {
        Self {
            dir: crate::platform::default_cache_dir(),
            allow_system_cache: false,
            verify_blake3_on_load: false,
            trust_copied_cache: false,
        }
    }
}

/// The error of a compiled program that could not be read from the cache in `dir` for want of an
/// open file. To compile it instead would hold every processor for as long as that takes, and the
/// program needs open files to run too.
fn no_file_free_for(dir: &Path) -> CoreError {
    let what = format!("opening the compile cache at '{}' failed", dir.display());
    CoreError::Io(out_of_files(what))
}

/// Audited single `unsafe` seam loading a Wasmtime compiled module from an already-verified `File`.
///
/// # Safety contract enforced by callers
/// - `file` was opened without symlink/reparse traversal (`O_NOFOLLOW` / `FILE_FLAG_OPEN_REPARSE_POINT`)
///   inside a directory verified to be writable only by this user (or root for system caches), with
///   regular file type, `nlink == 1`, and no unexpected ACLs.
/// - The file contents were either locally compiled by Wasmtime for this exact engine compatibility
///   key or passed pinned SHA-256 verification against the installed catalog manifest before atomic
///   publish into the guarded cache.
#[allow(unsafe_code)]
fn deserialize_verified_file(engine: &Engine, file: File) -> Result<Module, CoreError> {
    // SAFETY: Caller guarantees `file` points to a guarded, verified `.cwasm` artifact written
    // atomically by Wasmtime or verified against a pinned manifest SHA-256.
    unsafe { Module::deserialize_open_file(engine, file) }
        .map_err(|e| CoreError::Wasmtime(format!("failed to load the cached program: {e:#}")))
}

/// The pin of a downloaded precompiled module: its program, its own hash and file name, the
/// hash of the module it was compiled from, the CPU profile it was compiled for, and the engine
/// it was compiled by, when the catalog names one.
#[derive(Debug, Clone, Copy)]
pub struct PinnedPrecompiled<'a> {
    pub program: &'a str,
    pub sha256: &'a str,
    pub asset_name: &'a str,
    pub program_sha256: &'a str,
    pub cpu_profile: &'a str,
    pub engine_compat_hash: Option<&'a str>,
}

/// Refuse a precompiled module's pin that the built-in catalog does not hold.
#[cfg(not(feature = "test-switches"))]
fn built_in_catalog_pins(pin: &PinnedPrecompiled<'_>) -> Result<(), CoreError> {
    let manifest = wasiverse_catalog::CatalogManifest::embedded()?;
    let platform = current_host_platform();
    let held = manifest.programs.iter().any(|program| {
        program
            .primary_guest_file()
            .is_some_and(|guest| guest.sha256 == pin.program_sha256)
            && program
                .precompiled_for(platform, pin.cpu_profile)
                .is_some_and(|cwasm| cwasm.sha256 == pin.sha256)
    });
    if held {
        return Ok(());
    }
    Err(CoreError::UnverifiedModule(format!(
        "the built-in catalog pins no compiled program '{}' with SHA-256 {} for '{}'; \
         only its own are installed",
        pin.asset_name, pin.sha256, pin.program
    )))
}

/// Why an entry is opened: to load it, or only to answer whether a load would use it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Purpose {
    Load,
    Ask,
}

/// Process-local compiled module cache backed by guarded file-backed `.cwasm` mapping.
pub struct ModuleCache {
    engine_hash: String,
    platform: String,
    cpu_profile: String,
    config: CacheConfig,
    in_memory: Mutex<BTreeMap<String, (Module, bool)>>,
    under_way: UnderWay<String>,
}

impl ModuleCache {
    pub fn new(
        engine: &Engine,
        cpu_profile: impl Into<String>,
        config: CacheConfig,
    ) -> Result<Self, CoreError> {
        Ok(Self {
            engine_hash: engine_compat_hash(engine)?,
            platform: current_host_platform().to_string(),
            cpu_profile: cpu_profile.into(),
            config,
            in_memory: Mutex::new(BTreeMap::new()),
            under_way: UnderWay::default(),
        })
    }

    pub fn engine_compat_hash(&self) -> &str {
        &self.engine_hash
    }

    pub fn cache_dir(&self) -> Option<&Path> {
        self.config.dir.as_deref()
    }

    /// The `.cwasm` filename for the program with this engine and CPU profile.
    fn entry_filename(&self, program_sha256: &str) -> String {
        cwasm_filename(
            program_sha256,
            wasmtime_environ::VERSION,
            &self.platform,
            &self.cpu_profile,
            &self.engine_hash,
        )
    }

    /// Whether a module for the program is in memory, or on disk where a load would use it. It
    /// writes nothing. An entry its record's stamp names is not read. One changed in some way
    /// since, if only its owner, is read whole to check it. One the stamp does not name, as in a
    /// copied cache, counts only with `trust_copied_cache`, and is then read whole too. The
    /// record is left as it was for a load to write again.
    pub fn has_cached_for(&self, program_sha256: &str) -> bool {
        if self.in_memory.lock().unwrap().contains_key(program_sha256) {
            return true;
        }
        let Some(dir) = self.config.dir.as_deref() else {
            return false;
        };
        let Ok(resolved_dir) = verify_existing_cache_dir(dir, self.config.allow_system_cache)
        else {
            return false;
        };
        let filename = self.entry_filename(program_sha256);
        self.open_entry(&resolved_dir, &filename, program_sha256, Purpose::Ask)
            .is_ok()
    }

    /// Open the entry `filename` for the program `program_sha256`, only when its record names that
    /// program and the very file written with it. The engine writes a record only for a module
    /// it compiled from the program, or one a download checked against the program's pin, and the
    /// record holds the BLAKE3 digest of the bytes it wrote and a stamp of the file it wrote them
    /// to. A file the stamp names is trusted without a read. A file it does not name, as in a
    /// cache copied from another folder or host, is not run: the record came with the copy, and
    /// whoever made the copy could write any bytes and a record that matches them. Such a file is
    /// not read, since no bytes it holds could make it usable: the program is compiled again, and
    /// the refusal says the record names another file and that a copy is used only when trusted.
    ///
    /// The file the stamp names may have been changed where it is. One with another size or time
    /// of its last write was, so it is not run either, and the refusal says that it was changed.
    /// One that differs in the time of its last change alone may have been given only a new owner
    /// or mode, or been written to and its other times put back. It is read whole. With the
    /// digest its record holds it is used, and its stamp is written again, so the next run reads
    /// nothing. With any other it was changed, and is refused as such. A record written before
    /// the stamp held that time is taken in the same way.
    ///
    /// With `trust_copied_cache`, the caller vouches for its copies: such a file is read whole and
    /// used when its digest is the record's, and its stamp is written into the record, so the next
    /// run reads nothing, or, where the folder may not be written, every run reads it. Even then a
    /// file whose bytes or program differ from its record is compiled again.
    ///
    /// A question, `Purpose::Ask`, writes nothing.
    ///
    /// A writer replaces an entry before it writes the record that names it, and holds the
    /// cache's lock alone from the one write to the other. So an entry its record does not name
    /// is read again once no writer holds the lock, and the second reading decides.
    ///
    /// None of this guards against whoever may write the cache folder: such a writer can write an
    /// entry and a record whose stamp names it. The folder must be its owner's alone, which the
    /// folder's own check holds before any entry is opened.
    fn open_entry(
        &self,
        resolved_dir: &Path,
        filename: &str,
        program_sha256: &str,
        purpose: Purpose,
    ) -> std::io::Result<File> {
        let allow_system = self.config.allow_system_cache;
        let reading = read_entry(resolved_dir, filename, program_sha256, allow_system)?;
        if reading.named == Named::Unchanged {
            return Ok(reading.file);
        }
        // The entry is not held open while a writer is waited for, so the writer may replace it.
        drop(reading);
        let shared = hold_cache_lock(resolved_dir, allow_system, Hold::Shared);
        let mut reading = read_entry(resolved_dir, filename, program_sha256, allow_system)?;
        if shared.is_none() && allow_system && reading.named == Named::Another {
            reading = after_roots_writer(reading, || {
                read_entry(resolved_dir, filename, program_sha256, allow_system)
            })?;
        }
        // The lock is let go before the record may be written below, since a thread that takes
        // the lock while it holds it waits for itself.
        drop(shared);
        let EntryReading {
            mut file,
            record,
            stamp,
            named,
        } = reading;
        const CHANGED: &str = "it was changed after its record was written";
        let trusted = self.config.trust_copied_cache;
        let otherwise = match named {
            Named::Unchanged => return Ok(file),
            // Without the caller's trust no bytes could make these two usable, so neither is read.
            Named::Another if !trusted => {
                return Err(refused(
                    "its record was written for another file, as a copy's is, and a copied cache \
                     is used only when the caller trusts it",
                ));
            }
            Named::Written if !trusted => return Err(refused(CHANGED)),
            Named::Another => "it is not the bytes its record names",
            Named::Written | Named::Changed => CHANGED,
        };
        let digest = record.split_whitespace().next().unwrap_or("");
        if blake3_of_file(&mut file)? != digest {
            return Err(refused(otherwise));
        }
        if purpose == Purpose::Ask {
            return Ok(file);
        }
        // The stamp is written again so the next run trusts the file without a read. A folder
        // that may not be written, such as an image's layer, keeps the old one, and the entry is
        // used all the same.
        let restamped = record
            .split_whitespace()
            .filter(|tok| !tok.starts_with("file="))
            .chain(std::iter::once(format!("file={stamp}").as_str()))
            .collect::<Vec<_>>()
            .join(" ");
        // A writer may have replaced the entry and its record while the file was read. Its record
        // names its own file, so the record is written again only while the entry and the record
        // are still the ones just read, and under the lock, so no writer starts in between.
        let _exclusive = hold_cache_lock(resolved_dir, allow_system, Hold::Exclusive);
        let unchanged = read_entry(resolved_dir, filename, program_sha256, allow_system)
            .is_ok_and(|now| now.stamp == stamp && now.record == record);
        if unchanged {
            let _ = write_atomic_cache_file(
                resolved_dir,
                &format!("{filename}.blake3"),
                format!("{restamped}\n").as_bytes(),
                allow_system,
            );
        }
        Ok(file)
    }

    /// Check a downloaded precompiled module against its pin and against this engine, and
    /// install it. `guest_path` is the program's module in the store, read to learn whether it
    /// has a start section; when it is absent or does not match its pin, the module is treated as
    /// having one, which keeps its fuel bound.
    ///
    /// The engine runs an installed module as native code it did not compile, so the pin must be
    /// one the built-in catalog holds: the same program, and the same module for this platform
    /// and CPU profile. Any other pin is refused, whoever made it. Only a build with the feature
    /// `test-switches`, made for tests, installs the pins of another catalog.
    pub fn install_pinned_precompiled(
        &self,
        pin: &PinnedPrecompiled<'_>,
        guest_path: Option<&Path>,
        cwasm_bytes: Vec<u8>,
    ) -> Result<PathBuf, CoreError> {
        #[cfg(not(feature = "test-switches"))]
        built_in_catalog_pins(pin)?;
        if let Some(expected_compat) = pin.engine_compat_hash
            && !expected_compat.is_empty()
            && expected_compat != self.engine_compat_hash()
        {
            return Err(CoreError::UnverifiedModule(format!(
                "compiled program engine hash mismatch for '{}': the catalog has {}, this engine has {}",
                pin.program,
                expected_compat,
                self.engine_compat_hash()
            )));
        }
        let has_start_section = match guest_path.map(crate::platform::read_file_bytes) {
            Some(Ok(bytes)) if sha256_hex(&bytes) == pin.program_sha256 => {
                crate::imports::wasm_has_start_section(&bytes)
            }
            _ => true,
        };
        let verified = VerifiedCompiledBytes::from_pinned_download(
            cwasm_bytes,
            pin.sha256,
            pin.program_sha256.to_string(),
            pin.cpu_profile.to_string(),
            pin.asset_name,
            has_start_section,
        )?;
        self.install_verified_cwasm(&verified)
    }

    /// Store a pinned, SHA-256-verified `.cwasm` artifact atomically into the guarded cache.
    pub(crate) fn install_verified_cwasm(
        &self,
        verified: &VerifiedCompiledBytes,
    ) -> Result<PathBuf, CoreError> {
        let Some(dir) = self.config.dir.as_deref() else {
            return Err(CoreError::EngineConfig(
                "cannot save a compiled program while the disk cache is off".to_string(),
            ));
        };
        let filename = cwasm_filename(
            verified.program_sha256(),
            wasmtime_environ::VERSION,
            &self.platform,
            verified.cpu_profile(),
            &self.engine_hash,
        );
        let resolved_dir = verify_or_create_cache_dir(dir, self.config.allow_system_cache)?;
        let allow_system = self.config.allow_system_cache;
        let hash = blake3::hash(verified.bytes()).to_hex().to_string();
        let start_flag = if verified.has_start_section() { 1 } else { 0 };
        let source = verified.program_sha256();
        // From the entry's write to its record's, a reader would find the new entry with the old
        // record, or another writer's record. The lock keeps both from it, and is let go on return.
        let _lock = hold_cache_lock(&resolved_dir, allow_system, Hold::Exclusive);
        if !write_atomic_cache_file(&resolved_dir, &filename, verified.bytes(), allow_system)? {
            // The file there may be a copy that a start just refused. A record made for it now
            // would have the next start trust it.
            return Ok(resolved_dir.join(filename));
        }
        process().stats.written.fetch_add(1, Ordering::Relaxed);
        // The record binds the entry to the program it was made from and to the file just
        // written; an entry whose record does not match is never loaded.
        let stamp = file_stamp(&open_verified_cache_file(
            &resolved_dir,
            &filename,
            allow_system,
        )?)?;
        let record = format!("{hash} start={start_flag} source={source} file={stamp}\n");
        write_atomic_cache_file(
            &resolved_dir,
            &format!("{filename}.blake3"),
            record.as_bytes(),
            allow_system,
        )?;
        Ok(resolved_dir.join(filename))
    }

    /// Load a previously installed/compiled `.cwasm` from memory or the guarded disk cache without
    /// falling back to compilation. Returns `Ok(None)` on cache miss.
    pub fn try_load_cached(
        &self,
        engine: &Engine,
        program_sha256: &str,
    ) -> Result<Option<Module>, CoreError> {
        Ok(self
            .try_load_cached_with_start_info(engine, program_sha256)?
            .map(|(m, _)| m))
    }

    /// The module of the program and whether it may have a `start` section, when this process
    /// holds it.
    fn loaded(&self, program_sha256: &str) -> Option<(Module, bool)> {
        self.in_memory.lock().unwrap().get(program_sha256).cloned()
    }

    /// Load a cached module together with its verified `has_start_section` flag (fail-closed `true`
    /// when a legacy or sidecar-less `.cwasm` lacks explicit `start=0` metadata).
    pub(crate) fn try_load_cached_with_start_info(
        &self,
        engine: &Engine,
        program_sha256: &str,
    ) -> Result<Option<(Module, bool)>, CoreError> {
        if let Some(loaded) = self.loaded(program_sha256) {
            return Ok(Some(loaded));
        }
        let Some(dir) = self.config.dir.as_deref() else {
            return Ok(None);
        };
        let resolved_dir = match verify_existing_cache_dir(dir, self.config.allow_system_cache) {
            Ok(d) => d,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) if is_out_of_files(&e) => return Err(no_file_free_for(dir)),
            Err(e) => {
                process().emit_warning(
                    "cache",
                    format!(
                        "ignoring untrusted compile cache at '{}': {e}; compiling in memory",
                        dir.display()
                    ),
                );
                return Ok(None);
            }
        };

        let filename = self.entry_filename(program_sha256);
        match self.open_entry(&resolved_dir, &filename, program_sha256, Purpose::Load) {
            Ok(mut file) => {
                let has_start = if self.config.verify_blake3_on_load {
                    match verify_sidecar_for_file(
                        &resolved_dir,
                        &filename,
                        &mut file,
                        self.config.allow_system_cache,
                    ) {
                        Ok(has_start) => has_start,
                        Err(e) if is_out_of_files(&e) => return Err(no_file_free_for(dir)),
                        Err(reason) => {
                            process().emit_warning("cache", reason.to_string());
                            return Ok(None);
                        }
                    }
                } else {
                    true
                };
                match deserialize_verified_file(engine, file) {
                    Ok(module) => {
                        process().stats.loaded.fetch_add(1, Ordering::Relaxed);
                        self.in_memory
                            .lock()
                            .unwrap()
                            .insert(program_sha256.to_string(), (module.clone(), has_start));
                        return Ok(Some((module, has_start)));
                    }
                    Err(e) => {
                        process().emit_warning(
                            "cache",
                            format!("cached program '{filename}' failed to load: {e}"),
                        );
                    }
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) if is_out_of_files(&e) => return Err(no_file_free_for(dir)),
            Err(e) => {
                process().emit_warning("cache", format!("refusing cache entry '{filename}': {e}"));
            }
        }
        Ok(None)
    }

    /// Load a module from memory/disk cache, or compile from `.wasm` bytes read once and atomically
    /// publish to the guarded disk cache. If `expected_sha256` is given, bytes are held to it.
    pub fn load_or_compile_wasm(
        &self,
        engine: &Engine,
        wasm_bytes: &[u8],
        expected_sha256: Option<&str>,
    ) -> Result<(Module, String), CoreError> {
        let (module, hash, _has_start) =
            self.load_or_compile_bytes(engine, wasm_bytes, expected_sha256, true, || None)?;
        Ok((module, hash))
    }

    /// Load or compile `wasm_bytes`, looking in the cache first only when `look` is set. A caller
    /// that has just looked for the same program passes `false`, so an entry it refused is not
    /// read again and its warning is given once. `limits` is asked only when the bytes are about
    /// to be compiled, and bytes over a limit it gives are refused uncompiled.
    fn load_or_compile_bytes(
        &self,
        engine: &Engine,
        wasm_bytes: &[u8],
        expected_sha256: Option<&str>,
        look: bool,
        limits: impl FnOnce() -> Option<WasmLimits>,
    ) -> Result<(Module, String, bool), CoreError> {
        let actual_sha256 = sha256_hex(wasm_bytes);
        if let Some(expected) = expected_sha256
            && actual_sha256 != expected
        {
            return Err(CoreError::UnverifiedModule(format!(
                "WebAssembly file SHA-256 mismatch: expected {expected}, got {actual_sha256}"
            )));
        }

        let has_start = crate::imports::wasm_has_start_section(wasm_bytes);
        if look && let Some((loaded, _)) = self.loaded(&actual_sha256) {
            return Ok((loaded, actual_sha256, has_start));
        }
        // A caller that has looked already has waited its turn too.
        let _making = look
            .then(|| self.under_way.begin(actual_sha256.clone()))
            .flatten();
        if look
            && let Some((cached, _cached_start)) =
                self.try_load_cached_with_start_info(engine, &actual_sha256)?
        {
            self.in_memory
                .lock()
                .unwrap()
                .insert(actual_sha256.clone(), (cached.clone(), has_start));
            return Ok((cached, actual_sha256, has_start));
        }

        if let Some(limits) = limits() {
            check_wasm_limits(wasm_bytes, &limits).map_err(CoreError::OverCompileLimit)?;
        }

        #[cfg(feature = "cranelift")]
        {
            let module = Module::new(engine, wasm_bytes).map_err(|e| {
                not_compiled("failed to compile the WebAssembly file", wasm_bytes, &e)
            })?;
            process().stats.compiled.fetch_add(1, Ordering::Relaxed);

            if let Some(dir) = self.config.dir.as_deref() {
                match module.serialize() {
                    Ok(serialized) => {
                        let verified = VerifiedCompiledBytes::from_local_compile(
                            serialized,
                            actual_sha256.clone(),
                            self.cpu_profile.clone(),
                            has_start,
                        );
                        if let Err(e) = self.install_verified_cwasm(&verified) {
                            process().emit_warning(
                                "cache",
                                format!(
                                    "not writing the compile cache at '{}': {e}; keeping the compiled program in memory",
                                    dir.display()
                                ),
                            );
                        }
                    }
                    Err(e) => {
                        process().emit_warning(
                            "cache",
                            format!(
                                "failed to serialize the compiled program for the cache: {e:#}"
                            ),
                        );
                    }
                }
            }

            self.in_memory
                .lock()
                .unwrap()
                .insert(actual_sha256.clone(), (module.clone(), has_start));
            Ok((module, actual_sha256, has_start))
        }
        #[cfg(not(feature = "cranelift"))]
        {
            Err(CoreError::EngineConfig(
                "the cranelift feature is off, and the cache holds no compiled program".to_string(),
            ))
        }
    }

    /// Load a module from a `.wasm` file on disk, reading the bytes once and verifying optional hash.
    pub fn load_or_compile_wasm_file(
        &self,
        engine: &Engine,
        wasm_path: &Path,
        expected_sha256: Option<&str>,
    ) -> Result<(Module, String), CoreError> {
        let (module, hash, _has_start) = self.load_or_compile_wasm_file_with_start_info(
            engine,
            wasm_path,
            expected_sha256,
            || None,
        )?;
        Ok((module, hash))
    }

    /// As [`GuardedModuleCache::load_or_compile_wasm_file`], and whether the module has a start
    /// function. A program not compiled yet is first held to the `limits` given, if any.
    pub(crate) fn load_or_compile_wasm_file_with_start_info(
        &self,
        engine: &Engine,
        wasm_path: &Path,
        expected_sha256: Option<&str>,
        limits: impl FnOnce() -> Option<WasmLimits>,
    ) -> Result<(Module, String, bool), CoreError> {
        let loaded = expected_sha256.and_then(|expected| self.loaded(expected));
        if let (Some(expected), Some((module, has_start))) = (expected_sha256, loaded) {
            return Ok((module, expected.to_string(), has_start));
        }
        // Another caller may load or make it while this one waits, so the look comes after.
        let _making =
            expected_sha256.and_then(|expected| self.under_way.begin(expected.to_string()));
        if let Some(expected) = expected_sha256
            && let Some((cached, has_start)) =
                self.try_load_cached_with_start_info(engine, expected)?
        {
            return Ok((cached, expected.to_string(), has_start));
        }
        let bytes =
            crate::platform::read_file_bytes(wasm_path).map_err(|e| match is_out_of_files(&e) {
                true => out_of_files(format!("reading '{}' failed", wasm_path.display())),
                false => e,
            })?;
        // With a hash given, the cache was just asked for it, so it is not asked again.
        let look = expected_sha256.is_none();
        self.load_or_compile_bytes(engine, &bytes, expected_sha256, look, limits)
    }

    /// Verify all `.cwasm` entries in the configured cache directory against their `.blake3`
    /// records and file stamps. An entry whose bytes match its record and whose `source=` is a
    /// valid 64-character lowercase hex digest matching the entry's file name prefix, but whose
    /// `file=` stamp names another file (as in a copied cache folder), is listed in `copied`
    /// rather than counted as verified, matching `open_entry`.
    ///
    /// Because cache verification does not have each program's original `.wasm` SHA-256 digest on
    /// hand, it can check only the 32-character prefix carried in the entry's file name, not the
    /// trailing 32 hex characters of `source=`. A run compares the full 64-character `source=`
    /// digest against the program it is loading.
    pub fn verify_cache_integrity(&self) -> Result<CacheVerifyReport, CoreError> {
        let Some(dir) = self.config.dir.as_deref() else {
            return Ok(CacheVerifyReport::default());
        };
        let allow_system = self.config.allow_system_cache;
        let resolved = match verify_existing_cache_dir(dir, allow_system) {
            Ok(d) => d,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return Ok(CacheVerifyReport::default());
            }
            Err(e) => return Err(CoreError::Io(e)),
        };
        let mut report = CacheVerifyReport::default();
        for entry in std::fs::read_dir(&resolved)? {
            let entry = entry?;
            let name = entry.file_name().to_string_lossy().to_string();
            if !name.ends_with(".cwasm") {
                continue;
            }
            report.total_files += 1;
            let mut f = match open_verified_cache_file(&resolved, &name, allow_system) {
                Ok(f) => f,
                Err(e) => {
                    report
                        .corrupted
                        .push((name, format!("permission/type check failed: {e}")));
                    continue;
                }
            };
            let record = match read_entry_record(&resolved, &name, allow_system) {
                Ok(text) => text,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                    report.missing_sidecar += 1;
                    continue;
                }
                Err(e) => {
                    let msg = format!("failed to read sidecar for '{name}': {e}");
                    report.corrupted.push((name, msg));
                    continue;
                }
            };
            let Some(source) = record_field(&record, "source=").filter(|s| !s.is_empty()) else {
                let msg = format!("record for '{name}' has no source program digest");
                report.corrupted.push((name, msg));
                continue;
            };
            if !is_sha256_hex(source) {
                let msg = format!(
                    "record for '{name}' has invalid source program digest (source={source})"
                );
                report.corrupted.push((name, msg));
                continue;
            }
            let short_source = &source[..32];
            if let Some((prefix, _)) = name.split_once("-wt")
                && prefix != short_source
            {
                let msg = format!("record for '{name}' names another program (source={source})");
                report.corrupted.push((name, msg));
                continue;
            }
            let expected = record.split_whitespace().next().unwrap_or("");
            let actual = match blake3_of_file(&mut f) {
                Ok(digest) => digest,
                Err(e) => {
                    let msg = format!("failed to hash '{name}': {e}");
                    report.corrupted.push((name, msg));
                    continue;
                }
            };
            if actual != expected {
                let msg =
                    format!("BLAKE3 mismatch for '{name}': expected {expected}, got {actual}");
                report.corrupted.push((name, msg));
                continue;
            }
            match check_entry_stamp(&record, &f) {
                // Its bytes were just read and are its record's, so a run uses one that differs
                // in the time of its last change alone.
                Ok((Named::Unchanged | Named::Changed, _)) => report.verified_with_sidecar += 1,
                Ok((Named::Written | Named::Another, _)) => report.copied.push(name),
                Err(e) => {
                    let msg = format!("failed to read file stamp for '{name}': {e}");
                    report.corrupted.push((name, msg));
                }
            }
        }
        report.copied.sort();
        report.corrupted.sort();
        Ok(report)
    }

    /// Clear in-memory cached module references (does not touch disk files).
    pub fn clear_memory(&self) {
        self.in_memory.lock().unwrap().clear();
    }
}

/// Summary returned by `ModuleCache::verify_cache_integrity`.
///
/// Verification checks each entry's `.blake3` digest, file stamp, and that `source=` is 64
/// lowercase hex digits whose 32-character prefix matches the entry's file name; it cannot check
/// the trailing 32 hex digits against a program's full `.wasm` SHA-256 without the program file.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CacheVerifyReport {
    pub total_files: usize,
    pub verified_with_sidecar: usize,
    /// Entries whose bytes match their record's digest but whose `file=` stamp names another file,
    /// or this one before it was last written. A default run compiles these again; they are used
    /// only when the caller trusts copies.
    pub copied: Vec<String>,
    pub missing_sidecar: usize,
    pub corrupted: Vec<(String, String)>,
}

/// Whether `s` is a 64-character lowercase hexadecimal SHA-256 digest.
fn is_sha256_hex(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// A refusal of an entry, which the load reports before it compiles the program again.
fn refused(why: &str) -> std::io::Error {
    std::io::Error::new(
        std::io::ErrorKind::InvalidData,
        format!("{why}; compiling the program afresh"),
    )
}

/// What the stamp in an entry's record says of the entry's file.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Named {
    /// It names the file, and nothing about the file has changed since.
    Unchanged,
    /// It names the file, whose size and time of its last write are the same. The time of its
    /// last change is another, or the stamp was written before it held one.
    Changed,
    /// It names the file, which has another size or time of its last write.
    Written,
    /// It names another file, or none.
    Another,
}

/// One reading of an entry and its record, taken by [`read_entry`].
struct EntryReading {
    file: File,
    record: String,
    /// The stamp of `file`.
    stamp: String,
    /// What the record's stamp says of `file`.
    named: Named,
}

/// Open the entry `filename` and read its record, which must name the program `program_sha256`.
fn read_entry(
    resolved_dir: &Path,
    filename: &str,
    program_sha256: &str,
    allow_system: bool,
) -> std::io::Result<EntryReading> {
    let file = open_verified_cache_file(resolved_dir, filename, allow_system)?;
    // An entry with no record of its program, such as one written before records named it, is
    // a miss: the program is compiled again, which writes both, and nothing is said.
    let unrecorded = || {
        std::io::Error::new(
            std::io::ErrorKind::NotFound,
            "the entry has no record of its program",
        )
    };
    let record = match read_entry_record(resolved_dir, filename, allow_system) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Err(unrecorded()),
        Err(e) => return Err(e),
    };
    let Some(source) = record_field(&record, "source=") else {
        return Err(unrecorded());
    };
    if source != program_sha256 {
        return Err(refused("it was compiled from another program"));
    }
    let (named, stamp) = check_entry_stamp(&record, &file)?;
    Ok(EntryReading {
        file,
        record,
        stamp,
        named,
    })
}

/// How long after a system cache's entry was written its record may still name the one before it.
/// Root's writer leaves them so for two small writes.
const ROOTS_WRITER: std::time::Duration = std::time::Duration::from_secs(1);

/// `reading`, or a later one that `again` takes, once root has written the record of a system
/// cache's entry. The cache's lock is root's alone, so another user's start cannot wait for the
/// writer by it. When the entry it found was written a moment ago, it looks again for a short
/// while instead. An entry written longer ago has no writer to wait for.
fn after_roots_writer(
    mut reading: EntryReading,
    again: impl Fn() -> std::io::Result<EntryReading>,
) -> std::io::Result<EntryReading> {
    let just_written = |file: &File| {
        let written = file.metadata().and_then(|m| m.modified()).ok();
        written
            .and_then(|t| t.elapsed().ok())
            .is_some_and(|age| age < 10 * ROOTS_WRITER)
    };
    let give_up = std::time::Instant::now() + ROOTS_WRITER;
    while reading.named == Named::Another
        && just_written(&reading.file)
        && std::time::Instant::now() < give_up
    {
        // The entry is not held open meanwhile, so the writer may replace it.
        drop(reading);
        std::thread::sleep(std::time::Duration::from_millis(10));
        reading = again()?;
    }
    Ok(reading)
}

/// The name of the cache folder's lock file. No entry or record can have it: an entry's name
/// ends in `.cwasm`, and a record's in `.cwasm.blake3`.
const LOCK_FILE: &str = "wasiverse-cache.lock";

/// How long a holder of the cache's lock is waited for. A writer holds it for two writes, so a
/// holder that keeps it this long is stopped or stuck.
const LOCK_WAIT: std::time::Duration = std::time::Duration::from_secs(30);

/// How the cache folder's lock is held.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Hold {
    /// By a reader, which waits for no other reader.
    Shared,
    /// By a writer, alone.
    Exclusive,
}

/// The cache folder's lock, held until this is dropped. A process forked meanwhile has a copy of
/// the descriptor, and closing this one would leave the lock held for as long as that process
/// lives, so the lock is let go by name, which frees it for every copy.
struct CacheLock(File);

impl Drop for CacheLock {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}

/// Take the lock of the cache folder `resolved_dir`, which is held until the returned lock is
/// dropped. A writer holds it alone from before it replaces an entry until the entry's record
/// names the new file, so a reader that holds it shared never finds one without the other.
///
/// Only a writer makes the lock file, so a reader writes nothing. A writer makes it before the
/// first entry, so a reader that finds an entry but no lock file has no writer to wait for. The
/// file is its owner's alone, in a system cache too, so no other user can hold the lock and keep
/// root's writer waiting.
///
/// `None` when the lock cannot be had, as in a folder that may not be written, in a system cache
/// by any user but root, on a filesystem that keeps no locks, or from a holder that keeps it past
/// `LOCK_WAIT`. The cache then works as it would with no lock, and nothing is said.
///
/// A thread must not take the lock while it holds it: a second open of the file is a second
/// holder, and on Unix one waits for the other.
fn hold_cache_lock(resolved_dir: &Path, allow_system: bool, hold: Hold) -> Option<CacheLock> {
    hold_cache_lock_within(resolved_dir, allow_system, hold, LOCK_WAIT)
}

/// [`hold_cache_lock`], waiting no longer than `wait` for whoever holds the lock.
fn hold_cache_lock_within(
    resolved_dir: &Path,
    allow_system: bool,
    hold: Hold,
    wait: std::time::Duration,
) -> Option<CacheLock> {
    let give_up = std::time::Instant::now() + wait;
    if hold == Hold::Exclusive {
        let _ = create_cache_file_if_absent(resolved_dir, LOCK_FILE, allow_system);
    }
    let file = loop {
        match open_verified_cache_file(resolved_dir, LOCK_FILE, allow_system) {
            Ok(file) => break file,
            // Windows refuses this open while the writer that has just made the file still has
            // it open to write, which is for a moment.
            Err(e) if in_use_on_windows(&e) && std::time::Instant::now() < give_up => {
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            Err(_) => return None,
        }
    };
    #[cfg(unix)]
    if hold == Hold::Exclusive {
        keep_to_its_owner(&file);
    }
    // The lock is asked for again and again, not waited on, so a holder that never lets go
    // cannot hold up a start for ever.
    loop {
        let tried = match hold {
            Hold::Shared => file.try_lock_shared(),
            Hold::Exclusive => file.try_lock(),
        };
        match tried {
            Ok(()) => return Some(CacheLock(file)),
            Err(std::fs::TryLockError::WouldBlock) if std::time::Instant::now() < give_up => {
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            Err(_) => return None,
        }
    }
}

/// Whether an open failed since another process has the file open in a way that shuts this one
/// out, which only Windows does.
fn in_use_on_windows(e: &std::io::Error) -> bool {
    const ERROR_SHARING_VIOLATION: i32 = 32;
    cfg!(windows) && e.raw_os_error() == Some(ERROR_SHARING_VIOLATION)
}

/// Take from every other user the right to open the lock file `file`, which an earlier version
/// made for all to read in a system cache.
#[cfg(unix)]
fn keep_to_its_owner(file: &File) {
    use std::os::unix::fs::PermissionsExt;
    if file
        .metadata()
        .is_ok_and(|m| m.permissions().mode() & 0o077 != 0)
    {
        let _ = file.set_permissions(std::fs::Permissions::from_mode(0o600));
    }
}

/// Read a cache entry's `.blake3` record through the verified-file open, so links, extra hard
/// links, loose permissions, or unexpected ACLs on the record are refused like the entry itself.
fn read_entry_record(
    resolved_dir: &Path,
    filename: &str,
    allow_system: bool,
) -> std::io::Result<String> {
    let mut record = String::new();
    let mut f =
        open_verified_cache_file(resolved_dir, &format!("{filename}.blake3"), allow_system)?;
    f.read_to_string(&mut record)?;
    Ok(record)
}

fn record_field<'a>(record: &'a str, key: &str) -> Option<&'a str> {
    record
        .split_whitespace()
        .find_map(|tok| tok.strip_prefix(key))
}

/// What the `file=` stamp in `record` says of `file` on disk, with the file's stamp now, so a
/// caller that writes the record again computes the stamp once.
fn check_entry_stamp(record: &str, file: &File) -> std::io::Result<(Named, String)> {
    let stamp = file_stamp(file)?;
    let recorded = record_field(record, "file=").unwrap_or("");
    if recorded == stamp {
        return Ok((Named::Unchanged, stamp));
    }
    // A stamp is the file's identity, its size, the time of its last write, and the time of its
    // last change, which a record made by an earlier version does not hold.
    let was: Vec<&str> = recorded.split(':').collect();
    let is: Vec<&str> = stamp.split(':').collect();
    let named = match was.as_slice() {
        [file, ..] if *file != is[0] => Named::Another,
        [_, size, written] | [_, size, written, _] if [*size, *written] == is[1..3] => {
            Named::Changed
        }
        _ => Named::Written,
    };
    Ok((named, stamp))
}

#[cfg(test)]
thread_local! {
    /// The bytes this thread hashed to check a cache entry against its record.
    static HASHED: std::cell::Cell<u64> = const { std::cell::Cell::new(0) };
    /// What another process does once this thread has read an entry to check it.
    static ONCE_READ: std::cell::Cell<Option<Box<dyn FnOnce()>>> = const { std::cell::Cell::new(None) };
}

/// The BLAKE3 digest of `file`, read from its start, which is where the file is left.
fn blake3_of_file(file: &mut File) -> std::io::Result<String> {
    use std::io::{Seek, SeekFrom};
    file.seek(SeekFrom::Start(0))?;
    let mut hasher = blake3::Hasher::new();
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        #[cfg(test)]
        HASHED.with(|h| h.set(h.get() + n as u64));
        hasher.update(&buf[..n]);
    }
    #[cfg(test)]
    if let Some(then) = ONCE_READ.take() {
        then();
    }
    file.seek(SeekFrom::Start(0))?;
    Ok(hasher.finalize().to_hex().to_string())
}

/// Verify `<filename>.blake3` sidecar against `file`, returning `has_start_section`.
/// Fails closed if the record is missing or unreadable, and treats `has_start_section` as `true`
/// unless the verified sidecar explicitly states `start=0`.
fn verify_sidecar_for_file(
    dir: &Path,
    filename: &str,
    file: &mut File,
    allow_system: bool,
) -> std::io::Result<bool> {
    let raw =
        read_entry_record(dir, filename, allow_system).map_err(|e| match is_out_of_files(&e) {
            true => e,
            false => std::io::Error::other(format!("failed to read sidecar for '{filename}': {e}")),
        })?;
    let mut parts = raw.split_whitespace();
    let expected = parts.next().unwrap_or("");
    let has_start_section = !parts.any(|tok| tok == "start=0");
    let actual = blake3_of_file(file)
        .map_err(|e| std::io::Error::other(format!("failed to hash '{filename}': {e}")))?;
    if actual != expected {
        return Err(std::io::Error::other(format!(
            "BLAKE3 mismatch for '{filename}': expected {expected}, got {actual}"
        )));
    }
    Ok(has_start_section)
}

/// Process-private in-memory LRU cache for WebAssembly files of the caller's own, bounded by the
/// bytes of the files and by their number. Such a file is trusted to compile: no limit stops the
/// compile. It is never written to the disk `.cwasm` cache.
pub struct ArbitraryWasmCache {
    #[cfg_attr(not(feature = "cranelift"), allow(dead_code))]
    max_bytes: usize,
    /// No thread holds two of these at once.
    inner: Arc<Mutex<LruInner>>,
    #[cfg_attr(not(feature = "cranelift"), allow(dead_code))]
    under_way: UnderWay<[u8; 32]>,
}

struct LruInner {
    /// What the engine remembers of the modules. It remembers one of these for as long as it is
    /// kept.
    known: Arc<Mutex<KnownModules>>,
    /// Whether this cache is counted among [`CACHES_IN_USE`].
    is_counted: bool,
    total_bytes: usize,
    /// Counts the uses, so the entry used last has the highest number.
    uses: u64,
    entries: HashMap<[u8; 32], KeptModule>,
}

struct KeptModule {
    module: Module,
    may_have_start: bool,
    bytes: usize,
    used: u64,
}

/// A module the [`ArbitraryWasmCache`] gave.
pub struct OwnModule {
    pub module: Module,
    /// False only when the file is proven to have no `start` section.
    pub may_have_start: bool,
}

impl LruInner {
    fn used_now(&mut self, key: &[u8; 32]) -> Option<OwnModule> {
        self.uses += 1;
        let kept = self.entries.get_mut(key)?;
        kept.used = self.uses;
        Some(OwnModule {
            module: kept.module.clone(),
            may_have_start: kept.may_have_start,
        })
    }

    fn known(&self) -> MutexGuard<'_, KnownModules> {
        self.known.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Let go of the module used longest ago. False when there is none.
    fn let_go_of_one(&mut self) -> bool {
        let oldest = self.entries.iter().min_by_key(|(_, kept)| kept.used);
        let Some(oldest) = oldest.map(|(key, _)| *key) else {
            return false;
        };
        if let Some(kept) = self.entries.remove(&oldest) {
            self.total_bytes = self.total_bytes.saturating_sub(kept.bytes);
            self.known().forget(&kept.module);
        }
        true
    }

    /// Keep `module`, and let go of those used longest ago until there is room. `max` is the
    /// bytes this cache may hold, and its share of the modules, asked for once it is counted.
    /// True when this cache is counted now and was not before, so the others' shares are smaller.
    #[cfg_attr(not(feature = "cranelift"), allow(dead_code))]
    fn keep(&mut self, key: [u8; 32], module: KeptModule, max: (usize, fn() -> usize)) -> bool {
        let (max_bytes, share) = max;
        if module.bytes > max_bytes {
            return false;
        }
        let is_new = !std::mem::replace(&mut self.is_counted, true);
        if is_new {
            CACHES_IN_USE.fetch_add(1, Ordering::Relaxed);
        }
        let share = share();
        while self.total_bytes.saturating_add(module.bytes) > max_bytes
            || self.entries.len() >= share
        {
            if !self.let_go_of_one() {
                break;
            }
        }
        self.known().record(&module.module, !module.may_have_start);
        self.uses += 1;
        self.total_bytes += module.bytes;
        let used = self.uses;
        self.entries.insert(key, KeptModule { used, ..module });
        is_new
    }
}

impl Drop for LruInner {
    fn drop(&mut self) {
        if self.is_counted {
            CACHES_IN_USE.fetch_sub(1, Ordering::Relaxed);
        }
    }
}

/// How many modules each cache of this process may keep, an even share. On Linux, a module
/// compiled in memory holds an open file for as long as it is kept, so all of them take about
/// half of the files the process may have open, and leave the rest to the sockets and files of
/// the program around it.
#[cfg_attr(not(feature = "cranelift"), allow(dead_code))]
fn share_of_modules() -> usize {
    let most = crate::platform::most_open_files()
        .and_then(|most| usize::try_from(most / 2).ok())
        .map_or(MOST_KEPT_MODULES, |half| half.min(MOST_KEPT_MODULES));
    (most / CACHES_IN_USE.load(Ordering::Relaxed).max(1)).max(1)
}

/// Hold every cache but `counted` to its share, which `counted` made smaller. Each reads the
/// count as it holds itself, so one that keeps a module meanwhile either sees the new count or is
/// met here after it.
#[cfg_attr(not(feature = "cranelift"), allow(dead_code))]
fn trim_the_others(counted: &Arc<Mutex<LruInner>>) {
    let others: Vec<_> = {
        let mut caches = CACHES.lock().unwrap_or_else(PoisonError::into_inner);
        caches.retain(|cache| cache.strong_count() > 0);
        let others = caches.iter().filter_map(Weak::upgrade);
        others.filter(|c| !Arc::ptr_eq(c, counted)).collect()
    };
    for other in others {
        let mut other = other.lock().unwrap_or_else(PoisonError::into_inner);
        let share = share_of_modules();
        while other.entries.len() > share && other.let_go_of_one() {}
    }
}

impl ArbitraryWasmCache {
    pub(crate) fn new(max_bytes: usize, known: Arc<Mutex<KnownModules>>) -> Self {
        let inner = Arc::new(Mutex::new(LruInner {
            known,
            is_counted: false,
            total_bytes: 0,
            uses: 0,
            entries: HashMap::new(),
        }));
        let mut caches = CACHES.lock().unwrap_or_else(PoisonError::into_inner);
        caches.retain(|cache| cache.strong_count() > 0);
        caches.push(Arc::downgrade(&inner));
        Self {
            max_bytes,
            inner,
            under_way: UnderWay::default(),
        }
    }

    /// The module compiled from `wasm_bytes`, from the cache when these bytes were compiled
    /// before. A miss is checked against `limits` first, when they are given, and a file over one
    /// is refused uncompiled. A hit is not checked: it compiles nothing, and the limits bound
    /// compiling, not running. Callers who want the same bytes at the same time have one of them
    /// compile, and the others wait for it.
    pub fn compile_or_get(
        &self,
        engine: &Engine,
        wasm_bytes: &[u8],
        limits: Option<&WasmLimits>,
    ) -> Result<OwnModule, CoreError> {
        // Every run of such a file hashes it, and this digest takes a fraction of the time of
        // SHA-256. It is as sound a name for the bytes.
        let key = *blake3::hash(wasm_bytes).as_bytes();
        let kept = || self.inner.lock().unwrap().used_now(&key);
        if let Some(kept) = kept() {
            return Ok(kept);
        }

        #[cfg(feature = "cranelift")]
        {
            let _making = self.under_way.begin(key);
            // Another caller may have made it while this one waited, or just before its turn.
            if let Some(kept) = kept() {
                return Ok(kept);
            }
            if let Some(limits) = limits {
                check_wasm_limits(wasm_bytes, limits).map_err(CoreError::OverCompileLimit)?;
            }
            let module = Module::new(engine, wasm_bytes)
                .map_err(|e| not_compiled("failed to compile arbitrary wasm", wasm_bytes, &e))?;
            process().stats.compiled.fetch_add(1, Ordering::Relaxed);

            let may_have_start = crate::imports::wasm_has_start_section(wasm_bytes);
            let kept = KeptModule {
                module: module.clone(),
                may_have_start,
                bytes: wasm_bytes.len().max(1),
                used: 0,
            };
            let is_new = {
                let mut inner = self.inner.lock().unwrap();
                !inner.entries.contains_key(&key)
                    && inner.keep(key, kept, (self.max_bytes, share_of_modules))
            };
            if is_new {
                trim_the_others(&self.inner);
            }
            Ok(OwnModule {
                module,
                may_have_start,
            })
        }
        #[cfg(not(feature = "cranelift"))]
        {
            if let Some(limits) = limits {
                check_wasm_limits(wasm_bytes, limits).map_err(CoreError::OverCompileLimit)?;
            }
            let _ = engine;
            Err(CoreError::EngineConfig(
                "cranelift feature is disabled; arbitrary .wasm compilation is unavailable"
                    .to_string(),
            ))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn copy_folder(from: &Path, to: &Path) {
        std::fs::create_dir(to).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(to, std::fs::Permissions::from_mode(0o700)).unwrap();
        }
        // A copy keeps each file's mode, as `cp -p` and an image's layer do.
        for entry in std::fs::read_dir(from).unwrap() {
            let entry = entry.unwrap();
            std::fs::copy(entry.path(), to.join(entry.file_name())).unwrap();
        }
    }

    /// A cache folder holding one compiled module, its program's hash, and the engine.
    struct Filled {
        tmp: tempfile::TempDir,
        engine: Engine,
        wasm: Vec<u8>,
        sha: String,
    }

    impl Filled {
        fn new() -> Self {
            let tmp = tempfile::TempDir::new().unwrap();
            let engine = Engine::default();
            let wasm = wat::parse_str("(module (func (export \"_start\")))").unwrap();
            let first = tmp.path().join("first");
            let (_, sha) = cache(&engine, &first, false)
                .load_or_compile_wasm(&engine, &wasm, None)
                .unwrap();
            Self {
                tmp,
                engine,
                wasm,
                sha,
            }
        }

        fn first(&self) -> PathBuf {
            self.tmp.path().join("first")
        }

        /// A copy of the first folder, as a cache copied into an image or onto another host.
        fn copy(&self, name: &str) -> PathBuf {
            let to = self.tmp.path().join(name);
            copy_folder(&self.first(), &to);
            to
        }

        fn loads(&self, dir: &Path, trust: bool) -> bool {
            cache(&self.engine, dir, trust)
                .try_load_cached(&self.engine, &self.sha)
                .unwrap()
                .is_some()
        }
    }

    fn cache(engine: &Engine, dir: &Path, trust: bool) -> ModuleCache {
        ModuleCache::new(
            engine,
            "portable",
            CacheConfig {
                dir: Some(dir.to_path_buf()),
                trust_copied_cache: trust,
                ..CacheConfig::default()
            },
        )
        .unwrap()
    }

    fn entry(dir: &Path) -> PathBuf {
        std::fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().path())
            .find(|p| p.extension().is_some_and(|x| x == "cwasm"))
            .unwrap()
    }

    fn record(dir: &Path) -> String {
        let mut name = entry(dir).into_os_string();
        name.push(".blake3");
        std::fs::read_to_string(name).unwrap()
    }

    fn write_record(dir: &Path, text: &str) {
        let mut name = entry(dir).into_os_string();
        name.push(".blake3");
        std::fs::write(name, text).unwrap();
    }

    fn stamp_of(record: &str) -> &str {
        record
            .split_whitespace()
            .find_map(|t| t.strip_prefix("file="))
            .unwrap()
    }

    fn hashed() -> u64 {
        HASHED.with(|h| h.get())
    }

    thread_local! {
        static SAID: std::cell::RefCell<Vec<String>> = const { std::cell::RefCell::new(Vec::new()) };
    }

    /// The warnings this thread has said since it last asked. A warning is kept by the thread
    /// that says it, so tests that run at once do not hear each other's.
    fn said() -> Vec<String> {
        static SINK: std::sync::Once = std::sync::Once::new();
        SINK.call_once(|| {
            crate::process::set_warning_sink(Some(std::sync::Arc::new(
                |w: crate::process::Warning| {
                    SAID.with(|s| s.borrow_mut().push(w.message));
                },
            )));
        });
        SAID.with(|s| s.take())
    }

    fn names(dir: &Path) -> Vec<String> {
        let mut names: Vec<String> = std::fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        names
    }

    /// A start that finds a new entry with the record of the old one, as a writer leaves them
    /// between its two writes, waits for the writer to let go of the cache's lock. It then finds
    /// the record that names the new entry, loads the entry without reading it, and says nothing.
    #[test]
    fn a_start_in_a_writers_window_waits_and_loads_the_new_entry() {
        let filled = Filled::new();
        let dir = filled.first();
        assert!(filled.loads(&dir, false));
        let resolved = verify_existing_cache_dir(&dir, false).unwrap();
        let path = entry(&dir);
        let name = path.file_name().unwrap().to_str().unwrap().to_string();
        let bytes = std::fs::read(&path).unwrap();
        let old = record(&dir);

        let lock = hold_cache_lock(&resolved, false, Hold::Exclusive).expect("the cache's lock");
        write_atomic_cache_file(&resolved, &name, &bytes, false).unwrap();
        let stamp =
            file_stamp(&open_verified_cache_file(&resolved, &name, false).unwrap()).unwrap();
        assert_ne!(stamp, stamp_of(&old), "the entry was not replaced");

        let (started, start) = std::sync::mpsc::channel();
        let engine = filled.engine.clone();
        let sha = filled.sha.clone();
        let at = dir.clone();
        let load = std::thread::spawn(move || {
            said();
            let read = hashed();
            started.send(()).unwrap();
            let loaded = cache(&engine, &at, false)
                .try_load_cached(&engine, &sha)
                .unwrap()
                .is_some();
            (loaded, hashed() - read, said())
        });
        start.recv().unwrap();
        // A start that does not wait is done in far less time than this.
        std::thread::sleep(std::time::Duration::from_millis(500));
        let waited = !load.is_finished();

        let new = old.replace(stamp_of(&old), &stamp);
        let record_name = format!("{name}.blake3");
        write_atomic_cache_file(&resolved, &record_name, new.as_bytes(), false).unwrap();
        drop(lock);
        let (loaded, read, warned) = load.join().unwrap();
        assert!(waited, "the start did not wait for the writer: {warned:?}");
        assert!(loaded, "the start did not load the new entry: {warned:?}");
        assert_eq!(read, 0, "the start read the entry");
        assert!(warned.is_empty(), "the start said {warned:?}");
    }

    /// Windows does not replace a file that another process is reading. A copied entry that stays
    /// for that reason is refused by the next start too, and never recorded as one made here.
    #[cfg(windows)]
    #[test]
    fn a_copied_entry_that_cannot_be_replaced_is_not_recorded_as_our_own() {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_SHARE_READ: u32 = 1;
        let filled = Filled::new();
        let copy = filled.copy("copy");
        let copied = record(&copy);
        let reader = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .open(entry(&copy))
            .unwrap();
        cache(&filled.engine, &copy, false)
            .load_or_compile_wasm(&filled.engine, &filled.wasm, None)
            .unwrap();
        assert_eq!(record(&copy), copied, "the copy was recorded as our own");
        drop(reader);
        assert!(!filled.loads(&copy, false), "the copy was loaded");
    }

    /// A holder that does not let go, such as a stopped process, is waited for only so long.
    /// The cache then goes on as it does where no lock can be had.
    #[test]
    fn a_holder_that_does_not_let_go_is_waited_for_only_so_long() {
        use std::time::Duration;
        let filled = Filled::new();
        let resolved = verify_existing_cache_dir(&filled.first(), false).unwrap();
        let held = hold_cache_lock(&resolved, false, Hold::Exclusive).expect("the cache's lock");
        for hold in [Hold::Shared, Hold::Exclusive] {
            let (done, result) = std::sync::mpsc::channel();
            let at = resolved.clone();
            std::thread::spawn(move || {
                let wait = Duration::from_millis(200);
                let got = hold_cache_lock_within(&at, false, hold, wait).is_some();
                let _ = done.send(got);
            });
            assert_eq!(
                result.recv_timeout(Duration::from_secs(5)),
                Ok(false),
                "{hold:?}: the wait did not end without the lock"
            );
        }
        drop(held);
        let wait = Duration::from_millis(200);
        assert!(hold_cache_lock_within(&resolved, false, Hold::Exclusive, wait).is_some());
    }

    /// Writers that install one program into one folder at once leave an entry and the record
    /// that names it, so a start loads it with no compile and the folder's check counts it sound.
    #[cfg(feature = "cranelift")]
    #[test]
    fn writers_at_once_leave_an_entry_and_the_record_that_names_it() {
        const WRITERS: usize = 4;
        const ROUNDS: usize = 8;
        let tmp = tempfile::TempDir::new().unwrap();
        let dir = tmp.path().join("cache");
        let engine = Engine::default();
        // A large data segment makes a large entry, which a writer takes a while to hash.
        let wat = format!(
            r#"(module (memory 160) (data (i32.const 0) "{}") (func (export "_start")))"#,
            "w".repeat(8 << 20)
        );
        let wasm = wat::parse_str(wat).unwrap();
        let sha = sha256_hex(&wasm);
        let compiled = Module::new(&engine, &wasm).unwrap().serialize().unwrap();
        let install = |writer: &ModuleCache| {
            let verified = VerifiedCompiledBytes::from_local_compile(
                compiled.clone(),
                sha.clone(),
                "portable".to_string(),
                false,
            );
            writer.install_verified_cwasm(&verified).unwrap();
        };
        // The first writer makes the folder and its lock file, so every writer below finds both.
        install(&cache(&engine, &dir, false));
        for round in 0..ROUNDS {
            let gate = std::sync::Barrier::new(WRITERS);
            std::thread::scope(|s| {
                for _ in 0..WRITERS {
                    let (engine, dir, gate, install) = (&engine, &dir, &gate, &install);
                    s.spawn(move || {
                        let writer = cache(engine, dir, false);
                        gate.wait();
                        install(&writer);
                    });
                }
            });
            let report = cache(&engine, &dir, false)
                .verify_cache_integrity()
                .unwrap();
            assert_eq!(
                (report.total_files, report.verified_with_sidecar),
                (1, 1),
                "round {round}: {report:?}"
            );
            let loaded = cache(&engine, &dir, false)
                .try_load_cached(&engine, &sha)
                .unwrap();
            assert!(loaded.is_some(), "round {round}: the entry was not loaded");
        }
    }

    /// The file the record's stamp names is trusted without a read.
    #[test]
    fn an_entry_its_stamp_names_is_loaded_without_a_read() {
        let filled = Filled::new();
        let before = hashed();
        assert!(filled.loads(&filled.first(), false));
        assert!(filled.loads(&filled.first(), true));
        assert_eq!(hashed(), before, "the fast path read the entry");
    }

    /// By default a copied cache is not loaded, as it was before copies could be checked: its
    /// record came with the copy, so it vouches for nothing. The copy is not read, since nothing
    /// it holds would change that. The program is compiled again, and the entry is written anew
    /// with a record that names it.
    #[test]
    fn a_copied_entry_is_compiled_again_by_default() {
        let filled = Filled::new();
        let copied = filled.copy("copied");
        let before = record(&copied);
        let read = hashed();
        assert!(!filled.loads(&copied, false), "a copy was trusted");
        assert_eq!(hashed(), read, "a refused copy was read");
        assert_eq!(
            record(&copied),
            before,
            "a refused copy's record was written"
        );

        let engine = &filled.engine;
        cache(engine, &copied, false)
            .load_or_compile_wasm(engine, &filled.wasm, None)
            .unwrap();
        let file = File::open(entry(&copied)).unwrap();
        assert_eq!(
            stamp_of(&record(&copied)),
            file_stamp(&file).unwrap(),
            "the compile did not write a record of the new entry"
        );
        let read = hashed();
        assert!(filled.loads(&copied, false));
        assert_eq!(hashed(), read, "the new entry was read");
    }

    /// With the caller's trust, a copy is read once and used when its bytes are the ones its
    /// record names, and the record is written again, so the next start reads nothing.
    #[test]
    fn a_copied_entry_is_loaded_when_the_caller_trusts_copies() {
        let filled = Filled::new();
        let copied = filled.copy("copied");
        let size = entry(&copied).metadata().unwrap().len();
        let before = hashed();
        assert!(filled.loads(&copied, true));
        assert_eq!(hashed(), before + size);
        let file = File::open(entry(&copied)).unwrap();
        assert_eq!(stamp_of(&record(&copied)), file_stamp(&file).unwrap());
        assert!(filled.loads(&copied, true));
        assert!(
            filled.loads(&copied, false),
            "the restamped entry is the file"
        );
        assert_eq!(hashed(), before + size, "the stamp was not written again");
    }

    /// A program read from a file, with its hash given, looks in the cache once: a miss is
    /// compiled with no second look, so an entry checked and refused is read and reported once.
    #[test]
    fn a_program_from_a_file_looks_in_the_cache_once() {
        let filled = Filled::new();
        let flipped = filled.copy("flipped");
        let path = entry(&flipped);
        let mut bytes = std::fs::read(&path).unwrap();
        let at = bytes.len() / 2;
        bytes[at] ^= 0x01;
        std::fs::write(&path, &bytes).unwrap();
        let wasm = filled.tmp.path().join("program.wasm");
        std::fs::write(&wasm, &filled.wasm).unwrap();
        let read = hashed();
        cache(&filled.engine, &flipped, true)
            .load_or_compile_wasm_file(&filled.engine, &wasm, Some(&filled.sha))
            .unwrap();
        assert_eq!(
            hashed(),
            read + bytes.len() as u64,
            "the entry was read again"
        );
    }

    /// Flip one byte of `path` where it is, and, with `keep_time`, set back the time of its last
    /// write, as a tool that hides a change does.
    fn change_in_place(path: &Path, keep_time: bool) {
        use std::io::{Seek, SeekFrom, Write};
        // The clock a filesystem stamps files by moves in steps of some milliseconds.
        std::thread::sleep(std::time::Duration::from_millis(50));
        let bytes = std::fs::read(path).unwrap();
        let written = path.metadata().unwrap().modified().unwrap();
        let mut file = std::fs::OpenOptions::new().write(true).open(path).unwrap();
        let at = bytes.len() / 2;
        file.seek(SeekFrom::Start(at as u64)).unwrap();
        file.write_all(&[bytes[at] ^ 0x01]).unwrap();
        if keep_time {
            file.set_modified(written).unwrap();
        }
    }

    /// Set the entry's time of its last write to what it was, which moves only the time of its
    /// last change, as giving the file another owner or mode does.
    fn touch_change_time(path: &Path) {
        std::thread::sleep(std::time::Duration::from_millis(50));
        let written = path.metadata().unwrap().modified().unwrap();
        let file = std::fs::OpenOptions::new().write(true).open(path).unwrap();
        file.set_modified(written).unwrap();
    }

    /// An entry whose bytes were changed where it is, is not loaded, whether or not its size and
    /// time were kept, and the caller's trust in copies changes nothing. The refusal says the file
    /// was changed. It is no copy, and does not say so.
    #[test]
    fn an_entry_changed_in_place_is_refused_as_changed() {
        for (keep_time, trust) in [(true, false), (true, true), (false, false), (false, true)] {
            let filled = Filled::new();
            let dir = filled.first();
            change_in_place(&entry(&dir), keep_time);
            said();
            let loaded = filled.loads(&dir, trust);
            let warned = said().join("; ");
            assert!(
                !loaded,
                "kept time {keep_time}, trust {trust}: it was loaded"
            );
            assert!(
                warned.contains("it was changed after its record was written"),
                "kept time {keep_time}, trust {trust}: {warned}"
            );
            assert!(!warned.contains("cop"), "{warned}");
        }
    }

    /// A file whose time of last change alone moved, as after a new owner, may hold other bytes,
    /// so it is read once. It holds its own, so it is loaded with no trust in copies and no word,
    /// and recorded again, and the next start reads nothing.
    #[test]
    fn an_entry_whose_change_time_alone_moved_is_read_once_and_loaded() {
        let filled = Filled::new();
        let dir = filled.first();
        let size = entry(&dir).metadata().unwrap().len();
        touch_change_time(&entry(&dir));
        said();
        let read = hashed();
        assert!(cache(&filled.engine, &dir, false).has_cached_for(&filled.sha));
        assert_eq!(hashed(), read + size, "asking did not read the entry");
        assert!(filled.loads(&dir, false));
        assert_eq!(
            hashed(),
            read + 2 * size,
            "the start did not read the entry"
        );
        assert!(filled.loads(&dir, false));
        assert_eq!(
            hashed(),
            read + 2 * size,
            "the record was not written again"
        );
        assert_eq!(said(), Vec::<String>::new());
        let report = cache(&filled.engine, &dir, false)
            .verify_cache_integrity()
            .unwrap();
        assert_eq!(report.verified_with_sidecar, 1, "{report:?}");
    }

    /// A record written before the stamp held the time of the last change names the file, but
    /// cannot say it was not changed since. The file is read once, and recorded again.
    #[test]
    fn a_record_with_no_change_time_has_the_entry_read_once() {
        let filled = Filled::new();
        let dir = filled.first();
        let text = record(&dir);
        let stamp = stamp_of(&text).to_string();
        let (older, _) = stamp.rsplit_once(':').unwrap();
        assert_eq!(older.split(':').count(), 3, "{stamp}");
        write_record(&dir, &text.replace(&stamp, older));
        let size = entry(&dir).metadata().unwrap().len();
        let read = hashed();
        assert!(filled.loads(&dir, false));
        assert_eq!(hashed(), read + size);
        assert_eq!(stamp_of(&record(&dir)), stamp);
    }

    /// A process forked while a writer holds the lock has a copy of the writer's descriptor, and
    /// the lock is held until every copy is closed or one lets it go. The writer lets it go.
    #[test]
    fn a_copy_of_the_locks_descriptor_does_not_keep_the_lock() {
        let filled = Filled::new();
        let resolved = verify_existing_cache_dir(&filled.first(), false).unwrap();
        for hold in [Hold::Shared, Hold::Exclusive] {
            let held = hold_cache_lock(&resolved, false, hold).expect("the cache's lock");
            let inherited = held.0.try_clone().unwrap();
            drop(held);
            let wait = std::time::Duration::from_millis(200);
            assert!(
                hold_cache_lock_within(&resolved, false, Hold::Exclusive, wait).is_some(),
                "{hold:?}: the copy kept the lock"
            );
            drop(inherited);
        }
    }

    /// A system cache that root fills, for the checks that only root can make: `None` for any
    /// other user. Every user may pass through the folders above it.
    #[cfg(target_os = "linux")]
    #[allow(unsafe_code)]
    fn system_cache() -> Option<(tempfile::TempDir, PathBuf, Engine, String)> {
        use std::os::unix::fs::PermissionsExt;
        // SAFETY: `geteuid` takes nothing and cannot fail.
        if unsafe { libc::geteuid() } != 0 {
            return None;
        }
        let open_to_all = std::fs::Permissions::from_mode(0o755);
        let tmp = tempfile::TempDir::new().unwrap();
        std::fs::set_permissions(tmp.path(), open_to_all.clone()).unwrap();
        let dir = tmp.path().join("system");
        std::fs::create_dir(&dir).unwrap();
        std::fs::set_permissions(&dir, open_to_all).unwrap();
        let engine = Engine::default();
        let wasm = wat::parse_str("(module (func (export \"_start\")))").unwrap();
        let (_, sha) = in_system(&engine, &dir)
            .load_or_compile_wasm(&engine, &wasm, None)
            .unwrap();
        Some((tmp, dir, engine, sha))
    }

    #[cfg(target_os = "linux")]
    fn in_system(engine: &Engine, dir: &Path) -> ModuleCache {
        let config = CacheConfig {
            dir: Some(dir.to_path_buf()),
            allow_system_cache: true,
            ..CacheConfig::default()
        };
        ModuleCache::new(engine, "portable", config).unwrap()
    }

    /// Run `f` on a thread that is another user, who has none of root's rights.
    #[cfg(target_os = "linux")]
    #[allow(unsafe_code)]
    fn as_another_user<T: Send>(f: impl FnOnce() -> T + Send) -> T {
        const NOBODY: libc::c_long = 65534;
        std::thread::scope(|s| {
            s.spawn(|| {
                // SAFETY: the call made to the kernel itself changes this thread's user alone,
                // where the C library's changes the whole process's. The thread ends with `f`.
                let done = unsafe { libc::syscall(libc::SYS_setresuid, -1, NOBODY, -1) };
                assert_eq!(done, 0, "{}", std::io::Error::last_os_error());
                f()
            })
            .join()
            .unwrap()
        })
    }

    /// Whoever may open a lock file may hold its lock, and a held lock keeps root's writer
    /// waiting. So a system cache's lock file is root's alone, also where an earlier version made
    /// it for all to read, while every user still loads what the cache holds.
    #[cfg(target_os = "linux")]
    #[test]
    fn no_other_user_can_hold_a_system_caches_lock() {
        use std::os::unix::fs::PermissionsExt;
        let Some((_tmp, dir, engine, sha)) = system_cache() else {
            return;
        };
        let lock = dir.join(LOCK_FILE);
        let mode = |path: &Path| path.metadata().unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&entry(&dir)), 0o644);
        assert_eq!(mode(&lock), 0o600);

        let readable = std::fs::Permissions::from_mode(0o644);
        std::fs::set_permissions(&lock, readable).unwrap();
        drop(hold_cache_lock(&dir, true, Hold::Exclusive).expect("root's lock"));
        assert_eq!(mode(&lock), 0o600, "the lock file was left for all to read");

        as_another_user(|| {
            assert!(File::open(&lock).is_err());
            assert!(hold_cache_lock(&dir, true, Hold::Shared).is_none());
            let loaded = in_system(&engine, &dir).try_load_cached(&engine, &sha);
            assert!(loaded.unwrap().is_some());
        });
    }

    /// A start by another user cannot wait for root's writer by the lock, so it looks again for a
    /// moment. It finds the record that names the new entry, and says nothing.
    #[cfg(target_os = "linux")]
    #[test]
    fn another_users_start_in_roots_writers_window_loads_the_new_entry() {
        let Some((_tmp, dir, engine, sha)) = system_cache() else {
            return;
        };
        let path = entry(&dir);
        let name = path.file_name().unwrap().to_str().unwrap().to_string();
        let bytes = std::fs::read(&path).unwrap();
        let old = record(&dir);
        write_atomic_cache_file(&dir, &name, &bytes, true).unwrap();
        let stamp = file_stamp(&open_verified_cache_file(&dir, &name, true).unwrap()).unwrap();
        let new = old.replace(stamp_of(&old), &stamp);
        assert_ne!(new, old, "the entry was not replaced");

        let (started, start) = std::sync::mpsc::channel();
        let (dir, name, new) = (&dir, &name, &new);
        std::thread::scope(|s| {
            s.spawn(move || {
                start.recv().unwrap();
                std::thread::sleep(std::time::Duration::from_millis(200));
                let record_name = format!("{name}.blake3");
                write_atomic_cache_file(dir, &record_name, new.as_bytes(), true).unwrap();
            });
            let (loaded, warned) = as_another_user(move || {
                said();
                started.send(()).unwrap();
                let loaded = in_system(&engine, dir).try_load_cached(&engine, &sha);
                (loaded.unwrap().is_some(), said())
            });
            assert!(loaded, "the start did not load the new entry: {warned:?}");
            assert!(warned.is_empty(), "the start said {warned:?}");
        });
    }

    /// Windows does not open a file to read alone while another process has it open to write, as
    /// a writer has the lock file it is making. A writer that comes at that moment waits for the
    /// file, and gets the lock.
    #[cfg(windows)]
    #[test]
    fn a_writer_gets_the_lock_whose_file_another_is_making() {
        let filled = Filled::new();
        let resolved = verify_existing_cache_dir(&filled.first(), false).unwrap();
        let making = std::fs::OpenOptions::new()
            .write(true)
            .open(resolved.join(LOCK_FILE))
            .unwrap();
        assert!(open_verified_cache_file(&resolved, LOCK_FILE, false).is_err());
        std::thread::scope(|s| {
            s.spawn(|| {
                std::thread::sleep(std::time::Duration::from_millis(200));
                drop(making);
            });
            assert!(hold_cache_lock(&resolved, false, Hold::Exclusive).is_some());
        });
    }

    /// Trust reaches only a copy whose bytes and program are the ones its record names.
    #[test]
    fn a_trusted_copy_whose_bytes_or_program_differ_is_compiled_again() {
        let filled = Filled::new();
        let flipped = filled.copy("flipped");
        let path = entry(&flipped);
        let mut bytes = std::fs::read(&path).unwrap();
        let at = bytes.len() / 2;
        bytes[at] ^= 0x01;
        std::fs::write(&path, bytes).unwrap();
        assert!(!filled.loads(&flipped, true));

        let other = filled.copy("other");
        let text = record(&other);
        let source = text
            .split_whitespace()
            .find(|t| t.starts_with("source="))
            .unwrap();
        write_record(
            &other,
            &text.replace(source, &format!("source={}", "0".repeat(64))),
        );
        assert!(!filled.loads(&other, true));
    }

    /// An entry written to since its record was is not the one the record names, though it is the
    /// same file and holds the same bytes. It is refused unread, and a caller that trusts copies
    /// has it read.
    #[test]
    fn an_entry_written_to_since_its_record_was_is_used_only_by_a_caller_that_trusts_copies() {
        let filled = Filled::new();
        let dir = filled.first();
        let file = std::fs::OpenOptions::new()
            .write(true)
            .open(entry(&dir))
            .unwrap();
        let written = file.metadata().unwrap().modified().unwrap();
        file.set_modified(written + std::time::Duration::from_secs(1))
            .unwrap();
        drop(file);
        let read = hashed();
        assert!(!filled.loads(&dir, false));
        assert_eq!(hashed(), read, "the entry was read");
        assert!(filled.loads(&dir, true));
        assert!(hashed() > read);
    }

    /// While a trusted copy is read, another process fills the entry anew. Its record names its
    /// own file, and the reader's does not take its place.
    #[test]
    fn a_record_written_while_the_entry_was_read_is_left_as_it_is() {
        let filled = Filled::new();
        let copied = filled.copy("copied");
        let (theirs, dir) = (filled.copy("theirs"), copied.clone());
        ONCE_READ.set(Some(Box::new(move || {
            std::fs::rename(entry(&theirs), entry(&dir)).unwrap();
            let now = file_stamp(&File::open(entry(&dir)).unwrap()).unwrap();
            let before = record(&dir);
            write_record(&dir, &before.replace(stamp_of(&before), &now));
        })));
        assert!(filled.loads(&copied, true));
        let read = hashed();
        assert!(filled.loads(&copied, false), "{}", record(&copied));
        assert_eq!(hashed(), read, "the record no longer names the entry");
    }

    /// A trusted copy in a folder that cannot be written, such as an image's layer, is used at
    /// every start and read at every start, and its record is left as it was.
    #[cfg(unix)]
    #[test]
    fn a_trusted_copy_in_a_folder_that_cannot_be_written_is_read_at_every_start() {
        use std::os::unix::fs::PermissionsExt;
        let filled = Filled::new();
        let frozen = filled.copy("frozen");
        // With no lock file, and none to be made, the cache's lock cannot be had.
        std::fs::remove_file(frozen.join(LOCK_FILE)).unwrap();
        let size = entry(&frozen).metadata().unwrap().len();
        let before = record(&frozen);
        std::fs::set_permissions(&frozen, std::fs::Permissions::from_mode(0o500)).unwrap();
        said();
        let read = hashed();
        let first = filled.loads(&frozen, true);
        let second = filled.loads(&frozen, true);
        let warned = said();
        let after = record(&frozen);
        std::fs::set_permissions(&frozen, std::fs::Permissions::from_mode(0o700)).unwrap();
        assert!(first && second);
        assert_eq!(hashed(), read + 2 * size);
        assert_eq!(after, before);
        assert!(warned.is_empty(), "{warned:?}");
    }

    /// Asking whether a program is cached writes nothing, not even the cache's lock file. By
    /// default it reads no copied entry and calls a copy absent; with the caller's trust it reads
    /// the copy and says yes.
    #[test]
    fn asking_whether_a_copy_is_cached_writes_nothing() {
        let filled = Filled::new();
        let copied = filled.copy("copied");
        std::fs::remove_file(copied.join(LOCK_FILE)).unwrap();
        let before = record(&copied);
        let files = names(&copied);
        let read = hashed();
        assert!(!cache(&filled.engine, &copied, false).has_cached_for(&filled.sha));
        assert_eq!(hashed(), read, "a question read the entry");
        assert!(cache(&filled.engine, &copied, true).has_cached_for(&filled.sha));
        assert_eq!(record(&copied), before, "a question wrote the record");
        assert_eq!(names(&copied), files, "a question wrote a file");
        assert!(cache(&filled.engine, &filled.first(), false).has_cached_for(&filled.sha));
    }

    /// A copy that keeps its size and its time, as Windows' own copy does, is still not the
    /// file the record names: the stamp holds the file's own identity on every platform. On
    /// Windows the copy also keeps the time the original was made, as a copying tool can, so
    /// only the volume's serial number and the file's index tell the two apart.
    #[test]
    fn a_copy_that_keeps_its_size_and_time_is_not_the_file_its_record_names() {
        let filled = Filled::new();
        let copied = filled.copy("copied");
        let original = entry(&filled.first()).metadata().unwrap();
        let written = original.modified().unwrap();
        let times = std::fs::FileTimes::new().set_modified(written);
        #[cfg(windows)]
        let times = {
            use std::os::windows::fs::FileTimesExt;
            times.set_created(original.created().unwrap())
        };
        let file = std::fs::OpenOptions::new()
            .write(true)
            .open(entry(&copied))
            .unwrap();
        file.set_times(times).unwrap();
        drop(file);
        let kept = entry(&copied).metadata().unwrap();
        assert_eq!(kept.modified().unwrap(), written);
        #[cfg(windows)]
        assert_eq!(kept.created().unwrap(), original.created().unwrap());
        let file = File::open(entry(&copied)).unwrap();
        assert_ne!(
            file_stamp(&file).unwrap(),
            stamp_of(&record(&copied)),
            "the copy's stamp is the file's"
        );
        drop(file);
        assert!(
            !filled.loads(&copied, false),
            "the copy was taken for the file"
        );
    }

    /// A record written with the stamp Windows used before, the file's size and time alone, is
    /// stale: anyone who makes a copy can match those two, so the entry is compiled again.
    #[cfg(windows)]
    #[test]
    fn a_record_with_the_old_windows_stamp_is_stale() {
        let filled = Filled::new();
        let first = filled.first();
        let meta = entry(&first).metadata().unwrap();
        let written = meta
            .modified()
            .unwrap()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let old = format!("{}:{written}", meta.len());
        let text = record(&first);
        write_record(&first, &text.replace(stamp_of(&text), &old));
        assert!(!filled.loads(&first, false), "the old stamp was trusted");
    }

    #[test]
    fn verify_cache_integrity_lists_copied_entries_separately() {
        let filled = Filled::new();
        let first = filled.first();
        let name = entry(&first)
            .file_name()
            .unwrap()
            .to_string_lossy()
            .into_owned();

        let in_place = cache(&filled.engine, &first, false)
            .verify_cache_integrity()
            .unwrap();
        assert_eq!(in_place.total_files, 1);
        assert_eq!(in_place.verified_with_sidecar, 1);
        assert!(in_place.copied.is_empty());
        assert_eq!(in_place.missing_sidecar, 0);
        assert!(in_place.corrupted.is_empty());

        let copied_dir = filled.copy("copied");
        let copied = cache(&filled.engine, &copied_dir, false)
            .verify_cache_integrity()
            .unwrap();
        assert_eq!(copied.total_files, 1);
        assert_eq!(copied.verified_with_sidecar, 0);
        assert_eq!(copied.copied, vec![name.clone()]);
        assert_eq!(copied.missing_sidecar, 0);
        assert!(copied.corrupted.is_empty());

        // Valid `source=` and digest, but no `file=` stamp: treated as a copy, not verified.
        let no_stamp_dir = filled.copy("no-stamp");
        let stripped_file = record(&no_stamp_dir)
            .split_whitespace()
            .filter(|tok| !tok.starts_with("file="))
            .collect::<Vec<_>>()
            .join(" ");
        write_record(&no_stamp_dir, &format!("{stripped_file}\n"));
        let no_stamp = cache(&filled.engine, &no_stamp_dir, false)
            .verify_cache_integrity()
            .unwrap();
        assert_eq!(no_stamp.verified_with_sidecar, 0);
        assert_eq!(no_stamp.copied, vec![name.clone()]);
        assert!(no_stamp.corrupted.is_empty());

        // Legacy record missing `source=` is refused by `open_entry` even when copies are trusted,
        // so verify reports it as corrupted rather than verified or copied.
        let no_source_dir = filled.copy("no-source");
        let stripped_source = record(&no_source_dir)
            .split_whitespace()
            .filter(|tok| !tok.starts_with("source="))
            .collect::<Vec<_>>()
            .join(" ");
        write_record(&no_source_dir, &format!("{stripped_source}\n"));
        let no_source = cache(&filled.engine, &no_source_dir, false)
            .verify_cache_integrity()
            .unwrap();
        assert_eq!(no_source.verified_with_sidecar, 0);
        assert!(no_source.copied.is_empty());
        assert_eq!(no_source.corrupted.len(), 1);
        assert!(
            no_source.corrupted[0].1.contains("no source"),
            "{:?}",
            no_source.corrupted
        );

        // Record whose `source=` names a different program is corrupted even if its bytes hash.
        let other_source_dir = filled.copy("other-source");
        let wrong_source = record(&other_source_dir)
            .split_whitespace()
            .map(|tok| {
                if tok.starts_with("source=") {
                    "source=0000000000000000000000000000000000000000000000000000000000000000"
                } else {
                    tok
                }
            })
            .collect::<Vec<_>>()
            .join(" ");
        write_record(&other_source_dir, &format!("{wrong_source}\n"));
        let other_source = cache(&filled.engine, &other_source_dir, false)
            .verify_cache_integrity()
            .unwrap();
        assert_eq!(other_source.verified_with_sidecar, 0);
        assert!(other_source.copied.is_empty());
        assert_eq!(other_source.corrupted.len(), 1);
        assert!(
            other_source.corrupted[0].1.contains("another program"),
            "{:?}",
            other_source.corrupted
        );

        // Crafted `source=` values that are not 64 lowercase hex digits — including a multi-byte
        // UTF-8 character across byte 32, a 32-character prefix alone, and uppercase hex — are
        // reported as corrupted without panicking.
        let prefix = name.split_once("-wt").unwrap().0;
        let multibyte = format!("{}é{}", "a".repeat(31), "b".repeat(31));
        let uppercase = format!("{}{}", prefix.to_ascii_uppercase(), "0".repeat(32));
        for (label, bad_source) in [
            ("multibyte-source", multibyte.as_str()),
            ("short-source", prefix),
            ("upper-source", uppercase.as_str()),
        ] {
            let bad_dir = filled.copy(label);
            let replaced = record(&bad_dir)
                .split_whitespace()
                .map(|tok| {
                    if tok.starts_with("source=") {
                        format!("source={bad_source}")
                    } else {
                        tok.to_string()
                    }
                })
                .collect::<Vec<_>>()
                .join(" ");
            write_record(&bad_dir, &format!("{replaced}\n"));
            let got = cache(&filled.engine, &bad_dir, false)
                .verify_cache_integrity()
                .unwrap();
            assert_eq!(got.verified_with_sidecar, 0, "{label}: {got:?}");
            assert!(got.copied.is_empty(), "{label}: {got:?}");
            assert_eq!(got.corrupted.len(), 1, "{label}: {got:?}");
            assert!(
                got.corrupted[0].1.contains("invalid source"),
                "{label}: {:?}",
                got.corrupted
            );
        }

        // Symlinked or loose-mode sidecar is reported as corrupted, not missing or verified.
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;

            let loose_dir = filled.copy("loose-sidecar");
            let mut sidecar = entry(&loose_dir).into_os_string();
            sidecar.push(".blake3");
            std::fs::set_permissions(&sidecar, std::fs::Permissions::from_mode(0o644)).unwrap();
            let loose = cache(&filled.engine, &loose_dir, false)
                .verify_cache_integrity()
                .unwrap();
            assert_eq!(loose.verified_with_sidecar, 0);
            assert!(loose.copied.is_empty());
            assert_eq!(loose.missing_sidecar, 0);
            assert_eq!(loose.corrupted.len(), 1);

            let link_dir = filled.copy("link-sidecar");
            let mut link_sidecar = entry(&link_dir).into_os_string();
            link_sidecar.push(".blake3");
            let outside = filled.tmp.path().join("outside.blake3");
            std::fs::copy(&link_sidecar, &outside).unwrap();
            std::fs::remove_file(&link_sidecar).unwrap();
            std::os::unix::fs::symlink(&outside, &link_sidecar).unwrap();
            let linked = cache(&filled.engine, &link_dir, false)
                .verify_cache_integrity()
                .unwrap();
            assert_eq!(linked.verified_with_sidecar, 0);
            assert!(linked.copied.is_empty());
            assert_eq!(linked.missing_sidecar, 0);
            assert_eq!(linked.corrupted.len(), 1);
        }
    }
}

#[cfg(test)]
mod engine_version_tests {
    use super::*;

    /// Wasmtime's version in the workspace's lock, which is the one this build links.
    fn locked_wasmtime() -> String {
        let lock = concat!(env!("CARGO_MANIFEST_DIR"), "/../../Cargo.lock");
        let lock: toml::Value = toml::from_str(&std::fs::read_to_string(lock).unwrap()).unwrap();
        let packages = lock["package"].as_array().unwrap();
        let wasmtime = packages
            .iter()
            .find(|p| p["name"].as_str() == Some("wasmtime"))
            .unwrap();
        wasmtime["version"].as_str().unwrap().to_string()
    }

    /// A patch release of Wasmtime can fix its compiler, so code an earlier patch compiled is not
    /// looked for under the new one's names.
    #[test]
    fn an_entry_is_named_by_the_full_version_of_wasmtime() {
        let cache = ModuleCache::new(&Engine::default(), "portable", CacheConfig::default());
        let name = cache.unwrap().entry_filename(&"a".repeat(64));
        let version = format!("-wt{}-", locked_wasmtime());
        assert!(name.contains(&version), "{name}");
    }

    /// A build with no compiler cannot ask Wasmtime for its compatibility hash, so this tag alone
    /// sets its code apart from an earlier patch's.
    #[cfg(not(feature = "cranelift"))]
    #[test]
    fn a_build_with_no_compiler_tags_the_full_version_of_wasmtime() {
        let expected = format!("wasiverse-wasmtime-{}-aot", locked_wasmtime());
        assert_eq!(
            engine_compat_hash(&Engine::default()).unwrap(),
            sha256_hex(expected.as_bytes())[..16]
        );
    }
}

#[cfg(all(test, feature = "cranelift"))]
mod under_way_tests {
    use super::*;
    use std::sync::Barrier;

    const CALLERS: usize = 8;

    /// A file that takes long enough to compile for all the callers to ask before it is done.
    fn long_to_compile() -> Vec<u8> {
        let body = "(local.set 0 (i32.mul (i32.add (local.get 0) (i32.const 7)) (local.get 0)))";
        let function = format!("(func (param i32) {})", body.repeat(400));
        wat::parse_str(format!("(module {})", function.repeat(100))).unwrap()
    }

    /// What `call` gives each of the callers, who all ask at the same moment.
    fn at_once<T: Send>(call: impl Fn() -> T + Sync) -> Vec<T> {
        let start = Barrier::new(CALLERS);
        std::thread::scope(|threads| {
            let callers: Vec<_> = (0..CALLERS)
                .map(|_| {
                    threads.spawn(|| {
                        start.wait();
                        call()
                    })
                })
                .collect();
            callers.into_iter().map(|c| c.join().unwrap()).collect()
        })
    }

    #[test]
    fn callers_who_want_one_file_of_their_own_at_once_have_it_compiled_once() {
        let (engine, wasm) = (Engine::default(), long_to_compile());
        let cache = ArbitraryWasmCache::new(DEFAULT_ARBITRARY_LRU_BYTES, Arc::default());
        let got = at_once(|| cache.compile_or_get(&engine, &wasm, None).unwrap().module);
        assert!(got.iter().all(|module| Module::same(module, &got[0])));
    }

    #[test]
    fn callers_who_want_one_program_at_once_have_it_compiled_once() {
        let (engine, wasm) = (Engine::default(), long_to_compile());
        let named = sha256_hex(&wasm);
        let folder = tempfile::TempDir::new().unwrap();
        let path = folder.path().join("program.wasm");
        std::fs::write(&path, &wasm).unwrap();
        let kept = folder.path().join("cache");
        for expected in [None, Some(named.as_str())] {
            // In memory alone, then into a cache's folder, and then from that folder.
            for dir in [None, Some(kept.clone()), Some(kept.clone())] {
                let config = CacheConfig {
                    dir: dir.clone(),
                    ..CacheConfig::default()
                };
                let cache = ModuleCache::new(&engine, "portable", config).unwrap();
                let got = at_once(|| {
                    cache
                        .load_or_compile_wasm_file(&engine, &path, expected)
                        .unwrap()
                        .0
                });
                assert!(
                    got.iter().all(|module| Module::same(module, &got[0])),
                    "{expected:?} {dir:?}"
                );
            }
        }
    }

    #[test]
    fn a_file_that_does_not_compile_is_refused_to_every_caller_who_waited() {
        let engine = Engine::default();
        let mut wasm = long_to_compile();
        wasm.extend([200, 1, 0]);
        let cache = ArbitraryWasmCache::new(DEFAULT_ARBITRARY_LRU_BYTES, Arc::default());
        let got = at_once(|| cache.compile_or_get(&engine, &wasm, None).is_err());
        assert_eq!(got, [true; CALLERS]);
        assert!(cache.under_way.keys.lock().unwrap().is_empty());
    }

    #[test]
    fn the_module_used_longest_ago_is_let_go_of_first() {
        let engine = Engine::default();
        let cache = ArbitraryWasmCache::new(DEFAULT_ARBITRARY_LRU_BYTES, Arc::default());
        let get = |name: &str| {
            let wasm = wat::parse_str(format!(r#"(module (func (export "{name}")))"#)).unwrap();
            cache.compile_or_get(&engine, &wasm, None).unwrap().module
        };
        let (a, b) = (get("a"), get("b"));
        assert!(Module::same(&a, &get("a")));
        let c = Module::new(&engine, b"\0asm\x01\0\0\0").unwrap();
        let kept = |module: &Module| KeptModule {
            module: module.clone(),
            may_have_start: true,
            bytes: 1,
            used: 0,
        };
        let most: (usize, fn() -> usize) = (DEFAULT_ARBITRARY_LRU_BYTES, || 2);
        let mut inner = cache.inner.lock().unwrap();
        // It is remembered for as long as it is kept.
        let are_kept = |inner: &LruInner| {
            [&a, &b, &c].map(|module| {
                let is_kept = (inner.entries.values()).any(|k| Module::same(&k.module, module));
                assert_eq!(is_kept, inner.known().start_of(module).is_some());
                is_kept
            })
        };
        assert_eq!(are_kept(&inner), [true, true, false]);
        assert!(!inner.keep([1; 32], kept(&c), most));
        assert_eq!(are_kept(&inner), [true, false, true]);
        // One too large for the cache is given, not kept, and nothing is let go of for it.
        let large = KeptModule {
            bytes: DEFAULT_ARBITRARY_LRU_BYTES + 1,
            ..kept(&b)
        };
        inner.keep([2; 32], large, most);
        assert_eq!(are_kept(&inner), [true, false, true]);
    }
}

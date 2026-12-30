#![forbid(unsafe_code)]
//! Starting images (`Snapshot`, `SnapshotOrigin`), `.wpsnap` zlib persistence, and reactor
//! `prepare` capture.

use crate::error::CoreError;
use crate::grants::check_snapshot_dir_against_writable_grants;
use crate::platform::{
    is_out_of_files, open_verified_private_file, out_of_files, write_atomic_private_file,
};
use crate::process::process;
use crate::snapshot_memory::SnapshotMemory;
use flate2::Compression;
use flate2::read::ZlibDecoder;
use flate2::write::ZlibEncoder;
use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::Ordering;
use wasiverse_catalog::sha256_hex;

/// The file's first line, which names the file's kind.
pub const SNAPSHOT_MAGIC: &[u8] = b"wasiverse snapshot\n";
/// The first line of the files another product writes, which share the name of this one's
/// format but not its header; such a file is refused by name.
const OTHER_PRODUCTS_MAGIC: &[u8] = b"wasi-python snapshot\n";
/// The header's format. The second named the image's size and its sandbox paths in
/// other words; the third names every field of the origin as the
/// caller reads it (`memory_bytes`, `memory_sha256`, `code`, `made_from`, and so on). A file of
/// an earlier one is refused by its version.
pub const SNAPSHOT_FORMAT_VERSION: u32 = 3;
pub const SNAPSHOT_PAGE_BYTES: usize = 65536;
pub const MAX_SNAPSHOT_HEADER_BYTES: usize = 17 * 1024 * 1024;
pub const MAX_SNAPSHOT_IMAGE_BYTES: usize = 4 * 1024 * 1024 * 1024;

/// Where a starting image came from: the program and the exact files that made it, and what its
/// maker was given. A start from the image is refused unless the program, its binary, and its
/// library are the same. Each field says what it holds for any program.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[non_exhaustive]
pub struct SnapshotOrigin {
    /// The catalog name of the program that made the image.
    pub program: String,
    pub code: String,
    pub code_sha256: String,
    pub code_fuel_used: Option<u64>,
    pub memory_bytes: usize,
    pub memory_sha256: String,
    pub home: String,
    pub sandbox_paths: Vec<String>,
    pub env_names: Vec<String>,
    /// The SHA-256 of the module whose memory the image is.
    pub wasm_sha256: String,
    /// The SHA-256 of the program's library file, or empty for a program that has none.
    pub library_sha256: String,
    /// The version of the engine that made the image.
    pub wasiverse_version: String,
    pub made_at: String,
    pub made_from: String,
    pub parent_memory_sha256: Option<String>,
}

/// What the maker of a starting image knows that the image does not: the program, its files, and
/// the start it was given. [`SnapshotProvenance::checkpoint_origin`] and
/// [`SnapshotProvenance::prelude_origin`] turn it into a [`SnapshotOrigin`].
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct SnapshotProvenance {
    /// The catalog name of the program, or empty for a module that is not a catalog program.
    pub program: String,
    /// The SHA-256 of the module the session runs.
    pub binary_sha256: String,
    /// The SHA-256 of the program's library file, or empty when it has none.
    pub library_sha256: String,
    pub home: String,
    pub sandbox_paths: Vec<String>,
    pub env_names: Vec<String>,
    /// The image the session started from, if it started from one.
    pub parent_memory_sha256: Option<String>,
    pub made_at: String,
}

impl SnapshotProvenance {
    /// The origin of a live session's memory, taken between two turns.
    pub fn checkpoint_origin(self, image: &[u8]) -> SnapshotOrigin {
        self.origin(image, "session", "", None)
    }

    /// The origin of an image made by running `prelude` once in a fresh instance.
    pub fn prelude_origin(self, image: &[u8], prelude: &str, fuel: Option<u64>) -> SnapshotOrigin {
        self.origin(image, "code", prelude, fuel)
    }

    fn origin(
        self,
        image: &[u8],
        made_from: &str,
        prelude: &str,
        fuel: Option<u64>,
    ) -> SnapshotOrigin {
        SnapshotOrigin {
            program: self.program,
            code: prelude.to_string(),
            code_sha256: sha256_hex(prelude.as_bytes()),
            code_fuel_used: fuel,
            memory_bytes: image.len(),
            memory_sha256: sha256_hex(image),
            home: self.home,
            sandbox_paths: self.sandbox_paths,
            env_names: self.env_names,
            wasm_sha256: self.binary_sha256,
            library_sha256: self.library_sha256,
            wasiverse_version: env!("CARGO_PKG_VERSION").to_string(),
            made_at: self.made_at,
            made_from: made_from.to_string(),
            parent_memory_sha256: self.parent_memory_sha256,
        }
    }
}

#[derive(Debug, Serialize, Deserialize)]
struct SnapshotFileHeader {
    format: u32,
    codec: String,
    origin: SnapshotOrigin,
}

/// Immutable captured linear memory image paired with its validated origin metadata. A clone
/// shares both, since the image can be hundreds of megabytes and the origin holds its code.
#[derive(Debug, Clone)]
pub struct Snapshot {
    image: Arc<SnapshotMemory>,
    origin: Arc<SnapshotOrigin>,
}

impl Snapshot {
    /// A snapshot just made from a program's memory, which it copies. Only the code that makes a
    /// snapshot calls this: a session's snapshot between two turns and a snapshot made by running
    /// code once. That code counts it with [`Snapshot::counted`] once the making is over. `origin`
    /// tells where the memory it is given came from. Its digest of that memory is kept, not taken
    /// again, since the digest of a large memory is most of the time a snapshot takes.
    pub(crate) fn made(
        image: &[u8],
        origin: impl FnOnce(&[u8]) -> SnapshotOrigin,
    ) -> Result<Self, CoreError> {
        validate_snapshot_bytes(image)?;
        Ok(Self {
            origin: Arc::new(origin(image)),
            image: Arc::new(SnapshotMemory::of(image)),
        })
    }

    /// This snapshot, counted in the process's `snapshots_made`.
    pub(crate) fn counted(self) -> Self {
        process()
            .stats
            .snapshots_made
            .fetch_add(1, Ordering::Relaxed);
        self
    }

    /// Construct a validated snapshot from raw page-aligned linear memory bytes and its origin.
    /// It counts nothing: a snapshot rebuilt from its parts was made once already.
    pub fn from_raw(image: Vec<u8>, mut origin: SnapshotOrigin) -> Result<Self, CoreError> {
        validate_snapshot_bytes(&image)?;
        let digest = sha256_hex(&image);
        if !origin.memory_sha256.is_empty() && origin.memory_sha256 != digest {
            return Err(CoreError::SnapshotMismatch(format!(
                "snapshot memory digest mismatch: header {}, actual {digest}",
                origin.memory_sha256
            )));
        }
        origin.memory_sha256 = digest;
        origin.memory_bytes = image.len();
        Ok(Self {
            image: Arc::new(SnapshotMemory::of(image)),
            origin: Arc::new(origin),
        })
    }

    /// This snapshot, recorded as made by running `code` once. A program with no start step of
    /// its own runs the code as a session's first turn and keeps the session's memory; the
    /// snapshot is still one made from that code, and says so as any program's does. The fuel
    /// the code used is kept as it was recorded.
    pub fn made_from_code(mut self, code: &str) -> Self {
        let origin = Arc::make_mut(&mut self.origin);
        origin.made_from = "code".to_string();
        origin.code = code.to_string();
        origin.code_sha256 = sha256_hex(code.as_bytes());
        self
    }

    pub fn image(&self) -> &[u8] {
        &self.image
    }

    /// The image itself, for a start to use with no copy of its own.
    pub fn shared_image(&self) -> Arc<SnapshotMemory> {
        Arc::clone(&self.image)
    }

    pub fn origin(&self) -> &SnapshotOrigin {
        &self.origin
    }

    /// Verify that this snapshot was made by `program` (a catalog name), with the binary and the
    /// library whose SHA-256 digests are given, and that it fits the memory cap. Another program's
    /// image is refused by name before any digest is compared.
    pub fn check(
        &self,
        program: &str,
        wasm_sha256: &str,
        library_sha256: &str,
        memory_limit: Option<usize>,
    ) -> Result<(), CoreError> {
        if self.origin.program != program {
            return Err(CoreError::SnapshotMismatch(format!(
                "this snapshot was made by '{}', so '{program}' cannot start from it",
                self.origin.program
            )));
        }
        if self.origin.wasm_sha256 != wasm_sha256 {
            return Err(CoreError::SnapshotMismatch(format!(
                "snapshot was made with WebAssembly file {}, this program's is {wasm_sha256}; make the snapshot again",
                self.origin.wasm_sha256
            )));
        }
        if self.origin.library_sha256 != library_sha256 {
            return Err(CoreError::SnapshotMismatch(format!(
                "snapshot was made with library {}, this program's is {library_sha256}; make the snapshot again",
                self.origin.library_sha256
            )));
        }
        if let Some(limit) = memory_limit
            && self.image.len() > limit
        {
            return Err(CoreError::SnapshotTooLarge(format!(
                "snapshot memory size {} exceeds the memory limit {limit}",
                self.image.len()
            )));
        }
        Ok(())
    }

    /// Save this snapshot atomically to `path` with mode `0600` after verifying its directory does
    /// not overlap any active writable guest grant.
    pub fn save(&self, path: &Path) -> Result<(), CoreError> {
        let parent = path.parent().ok_or_else(|| {
            CoreError::SnapshotMismatch("snapshot save path has no parent folder".to_string())
        })?;
        let _ = path
            .file_name()
            .and_then(|s| s.to_str())
            .ok_or_else(|| CoreError::SnapshotMismatch("invalid snapshot filename".to_string()))?;
        let _guard = check_snapshot_dir_against_writable_grants(parent)?;

        let header = SnapshotFileHeader {
            format: SNAPSHOT_FORMAT_VERSION,
            codec: "zlib".to_string(),
            origin: SnapshotOrigin::clone(&self.origin),
        };
        let header_json = serde_json::to_vec(&header).map_err(|e| {
            CoreError::SnapshotMismatch(format!("failed serializing snapshot header: {e}"))
        })?;
        if header_json.len() > MAX_SNAPSHOT_HEADER_BYTES {
            return Err(CoreError::SnapshotTooLarge(format!(
                "snapshot header {} exceeds max {} bytes",
                header_json.len(),
                MAX_SNAPSHOT_HEADER_BYTES
            )));
        }

        let mut payload =
            Vec::with_capacity(SNAPSHOT_MAGIC.len() + header_json.len() + 1 + self.image.len() / 3);
        payload.extend_from_slice(SNAPSHOT_MAGIC);
        payload.extend_from_slice(&header_json);
        payload.push(b'\n');
        {
            let mut encoder = ZlibEncoder::new(&mut payload, Compression::fast());
            encoder.write_all(self.image())?;
            encoder.finish()?;
        }

        write_atomic_private_file(path, &payload)?;
        Ok(())
    }

    /// Load and verify a saved `.wpsnap` file after enforcing private file permissions (`0600`),
    /// non-overlap with active writable grants, bounded header/image decompression, and SHA-256.
    pub fn load(path: &Path) -> Result<Self, CoreError> {
        Self::load_with_max_bytes(path, None)
    }

    /// Load and verify a saved `.wpsnap` file while rejecting any declared uncompressed image size
    /// exceeding `max_snapshot_bytes` BEFORE inflating the compressed payload.
    pub fn load_with_max_bytes(
        path: &Path,
        max_snapshot_bytes: Option<usize>,
    ) -> Result<Self, CoreError> {
        let parent = path.parent().ok_or_else(|| {
            CoreError::SnapshotMismatch("snapshot load path has no parent folder".to_string())
        })?;
        let _guard = check_snapshot_dir_against_writable_grants(parent)?;
        let file = open_verified_private_file(path).map_err(|e| {
            let shown = path.display();
            match is_out_of_files(&e) {
                true => CoreError::Io(out_of_files(format!("opening '{shown}' failed"))),
                false => {
                    CoreError::SnapshotMismatch(format!("refusing snapshot file '{shown}': {e}"))
                }
            }
        })?;
        let mut reader = BufReader::new(file);

        let mut magic = Vec::new();
        if let Err(e) = read_bounded_line(&mut reader, 64, &mut magic) {
            // A first line longer than any snapshot's is not a snapshot's, whatever its size.
            if !matches!(e, CoreError::SnapshotTooLarge(_)) {
                return Err(e);
            }
            magic.clear();
        }
        if magic == OTHER_PRODUCTS_MAGIC {
            return Err(CoreError::SnapshotMismatch(format!(
                "'{}' is a wasi-python snapshot, not a wasiverse one",
                path.display()
            )));
        }
        if magic != SNAPSHOT_MAGIC {
            return Err(CoreError::SnapshotMismatch(
                "file is not a valid snapshot (bad magic header)".to_string(),
            ));
        }

        let mut header_line = Vec::new();
        read_bounded_line(&mut reader, MAX_SNAPSHOT_HEADER_BYTES + 1, &mut header_line)?;
        if header_line.len() > MAX_SNAPSHOT_HEADER_BYTES {
            return Err(CoreError::SnapshotTooLarge(
                "snapshot header exceeds maximum allowed size".to_string(),
            ));
        }
        let header = read_header(&header_line)?;
        if header.codec != "zlib" {
            return Err(CoreError::SnapshotMismatch(format!(
                "unsupported snapshot codec '{}'",
                header.codec
            )));
        }
        let cap = max_snapshot_bytes
            .unwrap_or(MAX_SNAPSHOT_IMAGE_BYTES)
            .min(MAX_SNAPSHOT_IMAGE_BYTES);
        let declared = header.origin.memory_bytes;
        let words =
            format!("the snapshot declares an invalid memory size of {declared} (limit {cap})");
        if declared > cap {
            return Err(CoreError::SnapshotTooLarge(words));
        }
        if declared == 0 || !declared.is_multiple_of(SNAPSHOT_PAGE_BYTES) {
            return Err(CoreError::SnapshotMismatch(words));
        }

        let max_read = (header.origin.memory_bytes as u64).saturating_add(1);
        let mut decoder = ZlibDecoder::new(reader).take(max_read);
        let mut image = Vec::with_capacity(header.origin.memory_bytes.min(64 * 1024 * 1024));
        decoder.read_to_end(&mut image).map_err(|e| {
            CoreError::SnapshotMismatch(format!("failed decompressing snapshot memory: {e}"))
        })?;
        if image.len() != header.origin.memory_bytes {
            return Err(CoreError::SnapshotMismatch(format!(
                "decompressed snapshot length {} does not match header {}",
                image.len(),
                header.origin.memory_bytes
            )));
        }
        validate_snapshot_bytes(&image)?;
        let actual_sha = sha256_hex(&image);
        if actual_sha != header.origin.memory_sha256 {
            return Err(CoreError::SnapshotMismatch(format!(
                "snapshot memory SHA-256 mismatch: expected {}, got {actual_sha}",
                header.origin.memory_sha256
            )));
        }
        Ok(Self {
            image: Arc::new(SnapshotMemory::of(image)),
            origin: Arc::new(header.origin),
        })
    }
}

/// The header's format alone, read before the rest, since another format's fields may differ.
#[derive(Deserialize)]
struct SnapshotFileFormat {
    format: u32,
}

/// Read a header: its format first, refused by its number when it is not this one, and then the
/// whole header in this format.
fn read_header(line: &[u8]) -> Result<SnapshotFileHeader, CoreError> {
    let corrupt = |e: serde_json::Error| {
        CoreError::SnapshotMismatch(format!("corrupt snapshot header JSON: {e}"))
    };
    let format: SnapshotFileFormat = serde_json::from_slice(line).map_err(corrupt)?;
    if format.format != SNAPSHOT_FORMAT_VERSION {
        return Err(CoreError::SnapshotMismatch(format!(
            "unsupported snapshot format version {}",
            format.format
        )));
    }
    serde_json::from_slice(line).map_err(corrupt)
}

fn validate_snapshot_bytes(image: &[u8]) -> Result<(), CoreError> {
    if image.is_empty()
        || image.len() > MAX_SNAPSHOT_IMAGE_BYTES
        || !image.len().is_multiple_of(SNAPSHOT_PAGE_BYTES)
    {
        return Err(CoreError::SnapshotMismatch(format!(
            "snapshot memory size {} must be non-empty, <= 4 GiB, and a multiple of 64 KiB",
            image.len()
        )));
    }
    Ok(())
}

fn read_bounded_line<R: BufRead>(
    reader: &mut R,
    max_len: usize,
    out: &mut Vec<u8>,
) -> Result<(), CoreError> {
    out.clear();
    loop {
        let buf = reader.fill_buf()?;
        if buf.is_empty() {
            break;
        }
        if let Some(pos) = buf.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if out.len().saturating_add(take) > max_len {
                return Err(CoreError::SnapshotTooLarge(
                    "snapshot header line is over its size limit".to_string(),
                ));
            }
            out.extend_from_slice(&buf[..take]);
            reader.consume(take);
            break;
        }
        let len = buf.len();
        if out.len().saturating_add(len) > max_len {
            return Err(CoreError::SnapshotTooLarge(
                "snapshot header line is over its size limit".to_string(),
            ));
        }
        out.extend_from_slice(buf);
        reader.consume(len);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn provenance(program: &str) -> SnapshotProvenance {
        SnapshotProvenance {
            program: program.to_string(),
            binary_sha256: "aa".repeat(32),
            library_sha256: "bb".repeat(32),
            home: "/tmp/.home".to_string(),
            sandbox_paths: Vec::new(),
            env_names: Vec::new(),
            parent_memory_sha256: None,
            made_at: "2026-12-17T00:00:00Z".to_string(),
        }
    }

    fn image() -> Vec<u8> {
        vec![7u8; SNAPSHOT_PAGE_BYTES]
    }

    #[test]
    fn a_snapshot_names_the_program_that_made_it_and_refuses_another_by_name() {
        let made = provenance("js").checkpoint_origin(&image());
        assert_eq!(made.program, "js");
        let snap = Snapshot::from_raw(image(), made).unwrap();
        let theirs = snap
            .check("python", &"aa".repeat(32), &"bb".repeat(32), None)
            .unwrap_err();
        assert_eq!(
            theirs.to_string(),
            "snapshot mismatch: this snapshot was made by 'js', so 'python' cannot start from it"
        );
        snap.check("js", &"aa".repeat(32), &"bb".repeat(32), None)
            .unwrap();
    }

    #[test]
    fn an_origin_that_names_no_program_is_refused() {
        let origin = provenance("python").checkpoint_origin(&image());
        let mut json = serde_json::to_value(&origin).unwrap();
        json.as_object_mut().unwrap().remove("program");
        let read = serde_json::from_value::<SnapshotOrigin>(json).unwrap_err();
        assert_eq!(read.to_string(), "missing field `program`");
    }

    #[test]
    fn a_checkpoint_and_a_prelude_record_what_the_maker_was_given() {
        let made = provenance("perl").checkpoint_origin(&image());
        assert_eq!(
            (
                made.made_from.as_str(),
                made.wasm_sha256.as_str(),
                made.library_sha256.as_str(),
                made.memory_bytes,
                made.wasiverse_version.as_str(),
            ),
            (
                "session",
                "aa".repeat(32).as_str(),
                "bb".repeat(32).as_str(),
                SNAPSHOT_PAGE_BYTES,
                env!("CARGO_PKG_VERSION"),
            )
        );
        let prelude = provenance("python").prelude_origin(&image(), "x = 1", Some(9));
        assert_eq!(
            (
                prelude.made_from.as_str(),
                prelude.code.as_str(),
                prelude.code_fuel_used
            ),
            ("code", "x = 1", Some(9))
        );
        assert_eq!(prelude.code_sha256, sha256_hex(b"x = 1"));
    }
}

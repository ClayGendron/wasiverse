#![forbid(unsafe_code)]
//! Pinned guest catalog manifest, SHA-256 verification helpers, and platform triple detection.
//!
//! Kept as a leaf crate so updating guest artifact hashes never forces recompilation of the
//! sandbox engine or its Wasmtime dependency graph.
//!
//! This crate is a part of `wasiverse`. It is published only because `wasiverse` depends on it,
//! and it may change in any release. Depend on `wasiverse` instead.

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::io::Read;

/// Raw TOML text of the built-in catalog manifest embedded at compile time.
pub const EMBEDDED_MANIFEST_TOML: &str = include_str!("../artifacts.toml");

/// Errors returned while parsing or querying a catalog manifest.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("failed to parse the catalog's TOML: {0}")]
    Parse(#[from] toml::de::Error),
    #[error("unsupported catalog schema version {0}")]
    UnsupportedSchema(u32),
    #[error("unknown program '{0}'")]
    UnknownProgram(String),
    #[error("catalog {field} '{value}' must be {rule}")]
    UnsafeName {
        field: &'static str,
        value: String,
        rule: &'static str,
    },
    #[error("catalog file '{0}' is packed, so it must name compressed_sha256")]
    PackedWithoutDigest(String),
    #[error("invalid SHA-256 digest '{0}' for asset '{1}'")]
    InvalidDigest(String, String),
    #[error("SHA-256 mismatch for '{asset}': expected {expected}, got {actual}")]
    DigestMismatch {
        asset: String,
        expected: String,
        actual: String,
    },
    #[error("I/O error while hashing '{asset}': {source}")]
    Io {
        asset: String,
        #[source]
        source: std::io::Error,
    },
}

/// Guest execution model.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ExecModel {
    Command,
    Reactor,
}

/// One pinned file belonging to a catalog program.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArtifactFile {
    /// Logical role (`plain`, `snapshot`, `reactor`, `stdlib`, `cwasm`, `notices`).
    pub role: String,
    /// Relative path inside the local artifact store.
    pub local_path: String,
    /// Release asset filename (possibly compressed with `.zst`).
    pub asset_name: String,
    /// Expected lowercase hex SHA-256 of the unpacked file bytes.
    pub sha256: String,
    /// Expected unpacked byte length.
    pub size_bytes: u64,
    /// Optional compressed release asset SHA-256 when shipped as `.zst`.
    #[serde(default)]
    pub compressed_sha256: Option<String>,
    /// Optional compressed byte length.
    #[serde(default)]
    pub compressed_size_bytes: Option<u64>,
    /// Optional platform triple (`linux-x86_64`, `darwin-arm64`, etc.) for precompiled `.cwasm`.
    #[serde(default)]
    pub platform: Option<String>,
    /// Optional CPU profile (`portable` or `native`) for precompiled `.cwasm`.
    #[serde(default)]
    pub cpu_profile: Option<String>,
    /// Optional serialized empty-module engine compatibility tag (16 lowercase hex chars).
    #[serde(default)]
    pub engine_compat_hash: Option<String>,
    /// Optional guest binary role this `.cwasm` corresponds to (`snapshot`, `plain`, `reactor`).
    #[serde(default)]
    pub guest_role: Option<String>,
}

/// One recorded upstream source patch carried for a guest build.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CarriedPatch {
    /// Repository-relative path to the patch file (for example `guests/sed/patches/0001-...patch`).
    pub path: String,
    /// Expected lowercase hex SHA-256 digest of the patch file bytes.
    pub sha256: String,
}

/// One program entry in the catalog manifest.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProgramEntry {
    pub name: String,
    #[serde(default)]
    pub aliases: Vec<String>,
    pub tier: u8,
    pub version: String,
    pub license: String,
    pub exec_model: ExecModel,
    #[serde(default)]
    pub tools: bool,
    #[serde(default)]
    pub sessions: bool,
    #[serde(default)]
    pub snapshots: bool,
    #[serde(default)]
    pub release_tag: Option<String>,
    /// The release that holds the precompiled `.cwasm` files, when it is not `release_tag`. A new
    /// Wasmtime needs new ones of a program that did not change.
    #[serde(default)]
    pub precompiled_tag: Option<String>,
    pub description: String,
    #[serde(default)]
    pub files: Vec<ArtifactFile>,
    #[serde(default)]
    pub patches: Vec<CarriedPatch>,
    /// Map from every name this program answers to (its own and each alias) to its manual's file.
    #[serde(default)]
    pub manuals: BTreeMap<String, String>,
    /// Expected lowercase hex SHA-256 of each manual file this program's `manuals` names.
    #[serde(default)]
    pub manual_sha256: BTreeMap<String, String>,
}

impl ProgramEntry {
    /// Look up the first file entry matching a role (e.g. `"snapshot"` or `"plain"`).
    pub fn file_by_role(&self, role: &str) -> Option<&ArtifactFile> {
        self.files.iter().find(|f| f.role == role)
    }

    /// Look up the primary guest `.wasm` entry for this program.
    ///
    /// Reactor programs prefer `snapshot`, then `reactor`, then `plain`, then `wasm`.
    /// Command programs prefer `snapshot`, then `plain`, then `reactor`, then `wasm`.
    pub fn primary_guest_file(&self) -> Option<&ArtifactFile> {
        match self.exec_model {
            ExecModel::Reactor => self
                .file_by_role("snapshot")
                .or_else(|| self.file_by_role("reactor"))
                .or_else(|| self.file_by_role("plain"))
                .or_else(|| self.file_by_role("wasm")),
            ExecModel::Command => self
                .file_by_role("snapshot")
                .or_else(|| self.file_by_role("plain"))
                .or_else(|| self.file_by_role("reactor"))
                .or_else(|| self.file_by_role("wasm")),
        }
    }

    /// Look up a precompiled `.cwasm` file entry for a host platform key and CPU profile.
    pub fn precompiled_for(&self, platform: &str, cpu_profile: &str) -> Option<&ArtifactFile> {
        let primary_role = self.primary_guest_file().map(|f| f.role.as_str());
        self.precompiled_for_role(platform, cpu_profile, primary_role)
    }

    /// Look up a precompiled `.cwasm` file entry matching `(platform, cpu_profile)` and optional `guest_role`.
    pub fn precompiled_for_role(
        &self,
        platform: &str,
        cpu_profile: &str,
        guest_role: Option<&str>,
    ) -> Option<&ArtifactFile> {
        if let Some(role) = guest_role
            && let Some(exact) = self.files.iter().find(|f| {
                f.role == "cwasm"
                    && f.platform.as_deref() == Some(platform)
                    && f.cpu_profile.as_deref() == Some(cpu_profile)
                    && f.guest_role.as_deref() == Some(role)
            })
        {
            return Some(exact);
        }
        self.files.iter().find(|f| {
            f.role == "cwasm"
                && f.platform.as_deref() == Some(platform)
                && f.cpu_profile.as_deref() == Some(cpu_profile)
                && f.guest_role.is_none()
        })
    }

    /// Sum of all unpacked file sizes recorded for this program.
    pub fn total_unpacked_bytes(&self) -> u64 {
        self.files.iter().map(|f| f.size_bytes).sum()
    }

    /// Sum of compressed wire sizes (falling back to unpacked size when uncompressed).
    pub fn total_download_bytes(&self) -> u64 {
        self.files
            .iter()
            .map(|f| f.compressed_size_bytes.unwrap_or(f.size_bytes))
            .sum()
    }
}

/// Parsed guest catalog manifest.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CatalogManifest {
    pub schema_version: u32,
    pub release_tag: String,
    pub wasmtime_version: String,
    pub base_url: String,
    #[serde(default)]
    pub programs: Vec<ProgramEntry>,
}

impl CatalogManifest {
    /// Parse the compiled-in catalog manifest.
    pub fn embedded() -> Result<Self, Error> {
        Self::from_toml_str(EMBEDDED_MANIFEST_TOML)
    }

    /// Parse and validate a manifest from TOML text.
    pub fn from_toml_str(input: &str) -> Result<Self, Error> {
        let manifest: Self = toml::from_str(input)?;
        if manifest.schema_version != 1 {
            return Err(Error::UnsupportedSchema(manifest.schema_version));
        }
        // These names are joined onto the store's folder, or onto a folder of release files.
        // Each must stay inside the folder it is joined onto.
        plain_name("release_tag", &manifest.release_tag)?;
        for program in &manifest.programs {
            if let Some(tag) = &program.release_tag {
                plain_name("release_tag", tag)?;
            }
            if let Some(tag) = &program.precompiled_tag {
                plain_name("precompiled_tag", tag)?;
            }
            for file in &program.files {
                validate_hex_sha256(&file.sha256, &file.asset_name)?;
                plain_name("asset_name", &file.asset_name)?;
                relative_path("local_path", &file.local_path)?;
                // A packed file is unpacked before its bytes can be checked. Its packed bytes are
                // checked first, so nothing unchecked is ever unpacked.
                if file.asset_name.ends_with(".zst") && file.compressed_sha256.is_none() {
                    return Err(Error::PackedWithoutDigest(file.asset_name.clone()));
                }
                if let Some(ref csha) = file.compressed_sha256 {
                    validate_hex_sha256(csha, &file.asset_name)?;
                }
            }
            for patch in &program.patches {
                validate_hex_sha256(&patch.sha256, &patch.path)?;
            }
            for (file, digest) in &program.manual_sha256 {
                validate_hex_sha256(digest, file)?;
            }
        }
        Ok(manifest)
    }

    /// Look up a program by canonical name or command alias (for example `python3` or `bun`).
    pub fn resolve_program(&self, name_or_alias: &str) -> Option<&ProgramEntry> {
        self.programs
            .iter()
            .find(|p| p.name == name_or_alias || p.aliases.iter().any(|a| a == name_or_alias))
    }

    /// Return all programs sorted by tier ascending, then name ascending.
    pub fn programs_by_tier(&self) -> Vec<&ProgramEntry> {
        let mut list: Vec<&ProgramEntry> = self.programs.iter().collect();
        list.sort_by(|a, b| a.tier.cmp(&b.tier).then_with(|| a.name.cmp(&b.name)));
        list
    }

    /// Build the download URL for a program's release asset.
    pub fn asset_url(
        &self,
        program: &ProgramEntry,
        file: &ArtifactFile,
        base_override: Option<&str>,
    ) -> String {
        let base = base_override
            .unwrap_or(&self.base_url)
            .trim_end_matches('/');
        let precompiled = program.precompiled_tag.as_deref();
        let tag = precompiled
            .filter(|_| file.role == "cwasm")
            .or(program.release_tag.as_deref())
            .unwrap_or(&self.release_tag);
        format!("{base}/{tag}/{}", file.asset_name)
    }

    /// Look up any pinned `.cwasm` entry matching an exact SHA-256 digest.
    pub fn find_pinned_cwasm_by_sha256(
        &self,
        sha256: &str,
    ) -> Option<(&ProgramEntry, &ArtifactFile)> {
        for program in &self.programs {
            for file in &program.files {
                if file.role == "cwasm" && file.sha256.eq_ignore_ascii_case(sha256) {
                    return Some((program, file));
                }
            }
        }
        None
    }

    /// Return the manual text for any name the catalog answers to, or `None` for an unknown name.
    ///
    /// The text is compiled into this crate, so it is readable whether or not the program is
    /// installed. A name maps to a file through its program's `manuals` table.
    pub fn manual(&self, name: &str) -> Option<&'static str> {
        let file = self.programs.iter().find_map(|p| p.manuals.get(name))?;
        manual_text(file)
    }

    /// Build a map of alias -> canonical program name.
    pub fn alias_map(&self) -> BTreeMap<&str, &str> {
        let mut map = BTreeMap::new();
        for p in &self.programs {
            map.insert(p.name.as_str(), p.name.as_str());
            for alias in &p.aliases {
                map.insert(alias.as_str(), p.name.as_str());
            }
        }
        map
    }
}

/// Manual files compiled into the crate: one `(file name, text)` pair per file under `manuals/`.
///
/// A check holds this table equal to the files the embedded manifest's `manuals` tables name.
pub const MANUALS: &[(&str, &str)] = &[
    ("awk.txt", include_str!("../manuals/awk.txt")),
    ("base64.txt", include_str!("../manuals/base64.txt")),
    ("bun.txt", include_str!("../manuals/bun.txt")),
    ("cmp.txt", include_str!("../manuals/cmp.txt")),
    ("column.txt", include_str!("../manuals/column.txt")),
    ("comm.txt", include_str!("../manuals/comm.txt")),
    ("df.txt", include_str!("../manuals/df.txt")),
    ("diff.txt", include_str!("../manuals/diff.txt")),
    ("du.txt", include_str!("../manuals/du.txt")),
    ("jq.txt", include_str!("../manuals/jq.txt")),
    ("js.txt", include_str!("../manuals/js.txt")),
    ("less.txt", include_str!("../manuals/less.txt")),
    ("ln.txt", include_str!("../manuals/ln.txt")),
    ("md5sum.txt", include_str!("../manuals/md5sum.txt")),
    ("node.txt", include_str!("../manuals/node.txt")),
    ("paste.txt", include_str!("../manuals/paste.txt")),
    ("perl.txt", include_str!("../manuals/perl.txt")),
    ("python.txt", include_str!("../manuals/python.txt")),
    ("readlink.txt", include_str!("../manuals/readlink.txt")),
    ("realpath.txt", include_str!("../manuals/realpath.txt")),
    ("rev.txt", include_str!("../manuals/rev.txt")),
    ("rg.txt", include_str!("../manuals/rg.txt")),
    ("sed.txt", include_str!("../manuals/sed.txt")),
    ("sha256sum.txt", include_str!("../manuals/sha256sum.txt")),
    ("sqlite3.txt", include_str!("../manuals/sqlite3.txt")),
    ("utils.txt", include_str!("../manuals/utils.txt")),
    ("yes.txt", include_str!("../manuals/yes.txt")),
];

/// Return the compiled-in text of one manual file (for example `jq.txt`).
pub fn manual_text(file: &str) -> Option<&'static str> {
    MANUALS
        .iter()
        .find(|(name, _)| *name == file)
        .map(|(_, text)| *text)
}

/// One name a folder holds, with no separator and no name a file system reads otherwise.
fn is_plain(part: &str) -> bool {
    is_one_name(part) && !is_name_windows_reads_otherwise(part)
}

/// One name, neither empty nor `.` nor `..`, with no separator and no drive.
fn is_one_name(part: &str) -> bool {
    !part.is_empty() && part != "." && part != ".." && !part.contains(['/', '\\', ':', '\0'])
}

/// The rule a name breaks when it is one name and Windows reads it as a device or trims it.
const WINDOWS_RULE: &str = "free of a name Windows reads as a device, such as CON, NUL, or \
                            COM1, or trims, as it trims a final dot or space";

/// Whether Windows reads one name as something other than a file of that name. A device, such
/// as `CON`, `NUL`, `COM1`, or `CONIN$`, in any case and with or without an extension, opens the
/// device; Windows reads the part before the first dot, without the spaces that end it, as the
/// device's name. A name that ends in a dot or a space names the file without them. This is the
/// one list: a catalog refuses such a name in a path it joins onto a folder, and the file layer
/// refuses it in a mount, on every host, so a program sees one behaviour wherever it runs.
#[doc(hidden)]
pub fn is_name_windows_reads_otherwise(part: &str) -> bool {
    if part.ends_with(['.', ' ']) && part != "." && part != ".." {
        return true;
    }
    let stem = part.split('.').next().unwrap_or(part).trim_end_matches(' ');
    let upper = stem.to_ascii_uppercase();
    if matches!(
        upper.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
    ) {
        return true;
    }
    // COM and LPT take one digit from 0 to 9, or a superscript one, two, or three.
    let numbered = upper
        .strip_prefix("COM")
        .or_else(|| upper.strip_prefix("LPT"));
    matches!(
        numbered,
        Some(
            "0" | "1"
                | "2"
                | "3"
                | "4"
                | "5"
                | "6"
                | "7"
                | "8"
                | "9"
                | "\u{b9}"
                | "\u{b2}"
                | "\u{b3}"
        )
    )
}

fn plain_name(field: &'static str, value: &str) -> Result<(), Error> {
    if is_plain(value) {
        return Ok(());
    }
    Err(Error::UnsafeName {
        field,
        value: value.to_string(),
        rule: if is_one_name(value) {
            WINDOWS_RULE
        } else {
            "one plain name"
        },
    })
}

fn relative_path(field: &'static str, value: &str) -> Result<(), Error> {
    if value.split('/').all(is_plain) {
        return Ok(());
    }
    Err(Error::UnsafeName {
        field,
        value: value.to_string(),
        rule: if value.split('/').all(is_one_name) {
            WINDOWS_RULE
        } else {
            "a relative path of plain names joined by /"
        },
    })
}

/// Validate that a string is a 64-character lowercase hexadecimal SHA-256 digest.
pub fn validate_hex_sha256(digest: &str, asset: &str) -> Result<(), Error> {
    if digest.len() == 64
        && digest
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    {
        Ok(())
    } else {
        Err(Error::InvalidDigest(digest.to_string(), asset.to_string()))
    }
}

/// Compute lowercase hex SHA-256 of an in-memory byte slice.
pub fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    hex_encode(&digest)
}

/// Compute lowercase hex SHA-256 by streaming from a reader.
pub fn sha256_reader<R: Read>(mut reader: R, asset: &str) -> Result<String, Error> {
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = reader.read(&mut buf).map_err(|source| Error::Io {
            asset: asset.to_string(),
            source,
        })?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex_encode(&hasher.finalize()))
}

/// Verify an in-memory buffer matches its expected lowercase hex SHA-256.
pub fn verify_bytes_sha256(bytes: &[u8], expected: &str, asset: &str) -> Result<(), Error> {
    validate_hex_sha256(expected, asset)?;
    let actual = sha256_hex(bytes);
    if actual == expected {
        Ok(())
    } else {
        Err(Error::DigestMismatch {
            asset: asset.to_string(),
            expected: expected.to_string(),
            actual,
        })
    }
}

/// Canonical precompiled platform identifier for the current compilation host.
pub fn current_host_platform() -> &'static str {
    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    {
        "linux-x86_64"
    }
    #[cfg(all(target_os = "linux", target_arch = "aarch64"))]
    {
        "linux-aarch64"
    }
    #[cfg(all(target_os = "macos", target_arch = "x86_64"))]
    {
        "macos-x86_64"
    }
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    {
        "macos-aarch64"
    }
    #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
    {
        "windows-x86_64"
    }
    #[cfg(all(target_os = "windows", target_arch = "aarch64"))]
    {
        "windows-aarch64"
    }
    #[cfg(all(target_os = "android", target_arch = "aarch64"))]
    {
        "android-aarch64"
    }
    #[cfg(all(target_os = "android", target_arch = "x86_64"))]
    {
        "android-x86_64"
    }
    #[cfg(not(any(
        all(target_os = "linux", target_arch = "x86_64"),
        all(target_os = "linux", target_arch = "aarch64"),
        all(target_os = "macos", target_arch = "x86_64"),
        all(target_os = "macos", target_arch = "aarch64"),
        all(target_os = "windows", target_arch = "x86_64"),
        all(target_os = "windows", target_arch = "aarch64"),
        all(target_os = "android", target_arch = "aarch64"),
        all(target_os = "android", target_arch = "x86_64"),
    )))]
    {
        "unknown"
    }
}

fn hex_encode(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn embedded_manifest_parses_and_resolves_catalog() {
        let m = CatalogManifest::embedded().expect("embedded manifest must parse");
        assert_eq!(m.schema_version, 1);
        assert_eq!(m.programs.len(), 9);
        assert_eq!(m.resolve_program("python3").unwrap().name, "python");
        assert_eq!(m.resolve_program("bun").unwrap().name, "js");
        assert_eq!(m.resolve_program("node").unwrap().name, "js");
        assert_eq!(m.resolve_program("jaq").unwrap().name, "jq");
        assert_eq!(m.resolve_program("diff").unwrap().name, "utils");
        assert!(m.resolve_program("nonexistent").is_none());
    }

    #[test]
    fn sha256_verification_catches_mismatch() {
        let digest = sha256_hex(b"hello wasiverse");
        verify_bytes_sha256(b"hello wasiverse", &digest, "test.wasm").unwrap();
        let err = verify_bytes_sha256(b"tampered", &digest, "test.wasm").unwrap_err();
        assert!(matches!(err, Error::DigestMismatch { .. }));
    }

    #[test]
    fn invalid_schema_and_digest_are_rejected() {
        let bad_schema = r#"
schema_version = 99
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"
"#;
        assert!(matches!(
            CatalogManifest::from_toml_str(bad_schema),
            Err(Error::UnsupportedSchema(99))
        ));
        assert!(matches!(
            validate_hex_sha256("not-a-digest", "a.wasm"),
            Err(Error::InvalidDigest(_, _))
        ));
    }

    fn one_file(
        tag: &str,
        program_tag: &str,
        asset: &str,
        local: &str,
        compressed: &str,
    ) -> String {
        format!(
            r#"
schema_version = 1
release_tag = "{tag}"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "p"
version = "1.0"
tier = 1
exec_model = "command"
description = "one file"
license = "MIT"
{program_tag}

[[programs.files]]
role = "plain"
asset_name = "{asset}"
local_path = "{local}"
size_bytes = 10
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
{compressed}
"#
        )
    }

    #[test]
    fn a_name_the_store_joins_onto_a_folder_stays_inside_it() {
        let parse = |tag, program_tag, asset, local| {
            CatalogManifest::from_toml_str(&one_file(tag, program_tag, asset, local, ""))
        };
        assert!(parse("v1", "", "p.wasm", "p/p.wasm").is_ok());
        assert!(parse("v1", "release_tag = \"v2\"", "p.wasm", "p/sub/p.wasm").is_ok());
        let refused = [
            ("v1", "", "p.wasm", "/etc/p.wasm", "local_path"),
            ("v1", "", "p.wasm", "../p.wasm", "local_path"),
            ("v1", "", "p.wasm", "p/../../p.wasm", "local_path"),
            ("v1", "", "p.wasm", "p//p.wasm", "local_path"),
            ("v1", "", "p.wasm", "p/./p.wasm", "local_path"),
            ("v1", "", "p.wasm", "p\\\\p.wasm", "local_path"),
            ("v1", "", "p.wasm", "C:p.wasm", "local_path"),
            ("v1", "", "p.wasm", "", "local_path"),
            ("v1", "", "p.wasm", "p/CON", "local_path"),
            ("v1", "", "p.wasm", "p/com0.wasm", "local_path"),
            ("v1", "", "p.wasm", "Lpt\u{b2}/p.wasm", "local_path"),
            ("v1", "", "p.wasm", "p./p.wasm", "local_path"),
            ("v1", "", "nul.wasm", "p.wasm", "asset_name"),
            ("v1", "", "../p.wasm", "p.wasm", "asset_name"),
            ("v1", "", "sub/p.wasm", "p.wasm", "asset_name"),
            ("..", "", "p.wasm", "p.wasm", "release_tag"),
            ("a/b", "", "p.wasm", "p.wasm", "release_tag"),
            (
                "v1",
                "release_tag = \"..\"",
                "p.wasm",
                "p.wasm",
                "release_tag",
            ),
            (
                "v1",
                "release_tag = \"/tmp\"",
                "p.wasm",
                "p.wasm",
                "release_tag",
            ),
        ];
        for (tag, program_tag, asset, local, field) in refused {
            let err = parse(tag, program_tag, asset, local)
                .unwrap_err()
                .to_string();
            assert!(
                err.contains(field),
                "{tag} {program_tag} {asset} {local}: {err}"
            );
        }
    }

    /// A name Windows reads as a device, or trims, is refused with words that say so, and a
    /// path that is not plain names joined by `/` with words about the separator.
    #[test]
    fn a_device_name_is_refused_as_a_device_and_a_separator_as_a_separator() {
        let refusal = |asset: &str, local: &str| {
            CatalogManifest::from_toml_str(&one_file("v1", "", asset, local, ""))
                .unwrap_err()
                .to_string()
        };
        for (asset, local) in [
            ("p.wasm", "victim/CON"),
            ("p.wasm", "p/com0.wasm"),
            ("p.wasm", "p./p.wasm"),
            ("p.wasm", "p/p.wasm "),
            ("nul.wasm", "p.wasm"),
        ] {
            let said = refusal(asset, local);
            assert!(
                said.contains("a name Windows reads as a device"),
                "{asset} {local}: {said}"
            );
            assert!(!said.contains("joined by /"), "{asset} {local}: {said}");
        }
        for local in ["../p.wasm", "p//p.wasm", "p\\\\p.wasm", "C:p.wasm"] {
            let said = refusal("p.wasm", local);
            assert!(said.contains("plain names joined by /"), "{local}: {said}");
        }
    }

    #[test]
    fn a_packed_file_names_the_digest_of_its_packed_bytes() {
        let packed = |compressed: &str| {
            CatalogManifest::from_toml_str(&one_file("v1", "", "p.wasm.zst", "p.wasm", compressed))
        };
        let digest = format!("compressed_sha256 = \"{}\"", "b".repeat(64));
        assert!(packed(&digest).is_ok());
        let err = packed("").unwrap_err().to_string();
        assert!(err.contains("compressed_sha256"), "{err}");
    }

    #[test]
    fn host_platform_is_known_on_supported_targets() {
        assert_ne!(current_host_platform(), "unknown");
    }

    #[test]
    fn primary_guest_file_prefers_reactor_and_snapshot_over_toml_order() {
        let m = CatalogManifest::embedded().expect("embedded manifest must parse");
        let perl = m.resolve_program("perl").expect("perl entry");
        assert_eq!(perl.exec_model, ExecModel::Reactor);
        assert_eq!(perl.primary_guest_file().unwrap().role, "reactor");

        let python = m.resolve_program("python").expect("python entry");
        assert_eq!(python.primary_guest_file().unwrap().role, "snapshot");

        let custom = r#"
schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "ordered"
version = "1.0"
tier = 1
exec_model = "command"
description = "plain before snapshot"
license = "MIT"
upstream = "ordered 1.0"

[[programs.files]]
role = "plain"
asset_name = "ordered-plain.wasm"
local_path = "ordered-plain.wasm"
size_bytes = 10
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

[[programs.files]]
role = "snapshot"
asset_name = "ordered-snap.wasm"
local_path = "ordered-snap.wasm"
size_bytes = 10
sha256 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
"#;
        let parsed = CatalogManifest::from_toml_str(custom).unwrap();
        let entry = parsed.resolve_program("ordered").unwrap();
        assert_eq!(entry.primary_guest_file().unwrap().role, "snapshot");
    }

    #[test]
    fn manual_table_equals_manifest_map_and_digests_match() {
        let m = CatalogManifest::embedded().expect("embedded manifest must parse");
        let mut mapped = std::collections::BTreeSet::new();
        let mut pinned = std::collections::BTreeSet::new();
        for p in &m.programs {
            mapped.extend(p.manuals.values().cloned());
            for (file, digest) in &p.manual_sha256 {
                assert!(
                    p.manuals.values().any(|f| f == file),
                    "{}: manual_sha256 pins {file}, which its manuals map does not name",
                    p.name
                );
                let text = manual_text(file).unwrap_or_else(|| panic!("{file} is not in MANUALS"));
                assert_eq!(&sha256_hex(text.as_bytes()), digest, "{file} digest");
                pinned.insert(file.clone());
            }
        }
        let table: std::collections::BTreeSet<String> =
            MANUALS.iter().map(|(f, _)| (*f).to_string()).collect();
        assert_eq!(table.len(), MANUALS.len(), "MANUALS names a file twice");
        assert_eq!(
            mapped, table,
            "MANUALS differs from the manifest's manuals map"
        );
        assert_eq!(pinned, table, "every manual must carry a digest");
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("manuals");
        let on_disk: std::collections::BTreeSet<String> = std::fs::read_dir(&dir)
            .expect("manuals folder")
            .flatten()
            .filter(|e| e.path().is_file())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| n.ends_with(".txt"))
            .collect();
        assert_eq!(on_disk, table, "files under manuals/ differ from MANUALS");
    }

    #[test]
    fn every_catalog_name_has_a_manual() {
        let m = CatalogManifest::embedded().expect("embedded manifest must parse");
        let names: Vec<&str> = m.alias_map().keys().copied().collect();
        assert_eq!(names.len(), 31);
        let mut mapped: Vec<&str> = m
            .programs
            .iter()
            .flat_map(|p| p.manuals.keys().map(String::as_str))
            .collect();
        mapped.sort_unstable();
        assert_eq!(
            mapped, names,
            "the manuals maps must name every catalog name once"
        );
        for p in &m.programs {
            for name in p.manuals.keys() {
                assert_eq!(m.resolve_program(name).map(|e| &e.name), Some(&p.name));
            }
        }
        for name in names {
            assert!(m.manual(name).is_some(), "no manual for {name}");
        }
        assert_eq!(m.manual("python"), m.manual("python3"));
        assert_eq!(m.manual("jq"), m.manual("jaq"));
        assert_ne!(m.manual("node"), m.manual("js"));
        assert!(m.manual("nosuch").is_none());
        let files: std::collections::BTreeSet<&str> = MANUALS.iter().map(|(f, _)| *f).collect();
        assert_eq!(files.len(), 27);
    }

    #[test]
    fn workspace_manifest_matches_crate_embedded_manifest() {
        let ws = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..")
            .join("manifests")
            .join("artifacts.toml");
        if ws.is_file() {
            let ws_text =
                std::fs::read_to_string(&ws).expect("read workspace manifests/artifacts.toml");
            assert_eq!(
                ws_text, EMBEDDED_MANIFEST_TOML,
                "crates/wasiverse-catalog/artifacts.toml is out of sync with manifests/artifacts.toml"
            );
        }
    }

    /// A catalog of one program, with `line` among the program's own lines.
    fn one_program_with(line: &str) -> String {
        let zeros = "0".repeat(64);
        format!(
            r#"schema_version = 1
release_tag = "whole"
wasmtime_version = "1.2.3"
base_url = "https://example.com/dl/"

[[programs]]
name = "demo"
tier = 1
version = "1"
license = "MIT"
exec_model = "command"
release_tag = "programs-1"
description = "A demo."
{line}

[[programs.files]]
role = "plain"
local_path = "demo/demo.wasm"
asset_name = "demo.wasm"
sha256 = "{zeros}"
size_bytes = 1

[[programs.files]]
role = "cwasm"
local_path = "demo/demo.cwasm"
asset_name = "demo.cwasm.zst"
sha256 = "{zeros}"
size_bytes = 1
compressed_sha256 = "{zeros}"
platform = "linux-x86_64"
cpu_profile = "portable"
guest_role = "plain"
"#
        )
    }

    #[test]
    fn precompiled_files_can_come_from_a_later_release_than_their_program() {
        for (line, compiled_from) in [
            (r#"precompiled_tag = "engine-2""#, "engine-2"),
            ("", "programs-1"),
        ] {
            let m = CatalogManifest::from_toml_str(&one_program_with(line)).unwrap();
            let demo = m.resolve_program("demo").unwrap();
            let compiled = demo.precompiled_for("linux-x86_64", "portable").unwrap();
            assert_eq!(
                m.asset_url(demo, demo.primary_guest_file().unwrap(), None),
                "https://example.com/dl/programs-1/demo.wasm"
            );
            assert_eq!(
                m.asset_url(demo, compiled, None),
                format!("https://example.com/dl/{compiled_from}/demo.cwasm.zst")
            );
        }
        let climbs = one_program_with(r#"precompiled_tag = "../engine-2""#);
        let err = CatalogManifest::from_toml_str(&climbs).unwrap_err();
        assert!(err.to_string().contains("precompiled_tag"), "{err}");
    }

    #[test]
    fn embedded_manifest_release_tags_and_asset_urls_align() {
        let m = CatalogManifest::embedded().expect("embedded manifest must parse");
        assert_eq!(m.release_tag, "wasiverse-v0.1.0");
        for prog in &m.programs {
            let guest = prog.primary_guest_file().expect("primary guest file");
            let url = m.asset_url(prog, guest, None);
            assert_eq!(
                prog.release_tag.as_deref(),
                Some("wasiverse-v0.1.0"),
                "program {} must align with unified release tag",
                prog.name
            );
            assert!(
                url.contains("/releases/download/wasiverse-v0.1.0/"),
                "unexpected {} asset URL: {url}",
                prog.name
            );
            if prog.name == "python" {
                assert!(prog.file_by_role("manifest").is_some());
                assert!(prog.file_by_role("checksums").is_some());
            }
        }
    }
}

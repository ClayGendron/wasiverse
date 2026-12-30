#![forbid(unsafe_code)]
//! Where a download reads a release's files from, and how one file is streamed to disk: hashed as
//! it is written to a uniquely named temporary file beside its destination, and renamed into place
//! only once its pin matches, so two downloads of one program at once never see a partial file.

use crate::Error;
use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;
use wasiverse_catalog::ArtifactFile;

/// The environment variable that names a mirror for every download.
pub const BASE_URL_ENV: &str = "WASIVERSE_BASE_URL";

/// Where a download reads the release's files from.
#[derive(Debug, Clone, Copy)]
pub enum DownloadSource<'a> {
    /// A base URL: the given one, else `$WASIVERSE_BASE_URL`, else the manifest's. It must be
    /// `https://` or a loopback address.
    Url(Option<&'a str>),
    /// A folder holding the release's files by their asset names. No socket is opened.
    Folder(&'a Path),
}

/// The base URL a download from `explicit` uses: `explicit`, else `$WASIVERSE_BASE_URL` when it is
/// set and not empty, else `manifest_base`; the second value says whether it came from the
/// environment, so a refusal can name the variable.
pub fn effective_base_url(explicit: Option<&str>, manifest_base: &str) -> (String, bool) {
    if let Some(url) = explicit {
        return (url.to_string(), false);
    }
    match std::env::var(BASE_URL_ENV) {
        Ok(url) if !url.trim().is_empty() => (url.trim().to_string(), true),
        _ => (manifest_base.to_string(), false),
    }
}

/// The host (with its port) a base URL names, as a person reads it: no credential, query or
/// fragment of the URL is in it.
pub fn url_host(url: &str) -> String {
    let shown = shown_url(url);
    let rest = shown.split_once("://").map_or(shown.as_str(), |(_, r)| r);
    rest.split('/').next().unwrap_or(rest).to_string()
}

/// A URL as a message may show it: without the credential its authority may carry, and without
/// its query and fragment, where a token may be.
pub fn shown_url(url: &str) -> String {
    let end = url.find(['?', '#']).unwrap_or(url.len());
    let url = &url[..end];
    let (scheme, rest) = url.split_once("://").unwrap_or(("", url));
    let (authority, path) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
    let host = authority
        .rsplit_once('@')
        .map_or(authority, |(_, host)| host);
    if scheme.is_empty() {
        format!("{host}{path}")
    } else {
        format!("{scheme}://{host}{path}")
    }
}

/// Refuse any URL that is neither `https://` nor plain HTTP to a loopback address.
pub fn validate_download_url(url: &str) -> Result<(), Error> {
    if url.starts_with("https://") {
        return Ok(());
    }
    if let Some(rest) = url.strip_prefix("http://") {
        let authority = rest.split('/').next().unwrap_or("");
        let is_loopback = !authority.contains('@')
            && (authority.starts_with("127.0.0.1:")
                || authority == "127.0.0.1"
                || authority.starts_with("localhost:")
                || authority == "localhost"
                || authority.starts_with("[::1]:")
                || authority == "[::1]");
        if is_loopback {
            return Ok(());
        }
    }
    Err(Error::Download(format!(
        "refusing a download URL that is not HTTPS: '{}'",
        shown_url(url)
    )))
}

/// Counts the bytes a download has read off the wire, for a progress display.
pub struct Progress<'a> {
    done: u64,
    total: u64,
    report: &'a mut dyn FnMut(u64, u64),
}

impl<'a> Progress<'a> {
    pub fn new(total: u64, report: &'a mut dyn FnMut(u64, u64)) -> Self {
        Self {
            done: 0,
            total,
            report,
        }
    }

    fn advance(&mut self, n: usize) {
        self.done = self.done.saturating_add(n as u64);
        (self.report)(self.done.min(self.total), self.total);
    }
}

/// A reader that hashes and counts what passes through it.
struct Hashing<'p, 'r, R> {
    inner: R,
    hasher: Sha256,
    len: u64,
    progress: &'p mut Progress<'r>,
}

impl<R: Read> Read for Hashing<'_, '_, R> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let n = self.inner.read(buf)?;
        self.hasher.update(&buf[..n]);
        self.len += n as u64;
        self.progress.advance(n);
        Ok(n)
    }
}

/// A writer that hashes and counts what passes through it, and remembers whether writing failed,
/// so a full disk is told apart from bytes that would not unpack.
struct HashingWriter<W> {
    inner: W,
    hasher: Sha256,
    len: u64,
    failed: bool,
}

impl<W: Write> Write for HashingWriter<W> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        let n = self.inner.write(buf).inspect_err(|_| self.failed = true)?;
        self.hasher.update(&buf[..n]);
        self.len += n as u64;
        Ok(n)
    }

    fn flush(&mut self) -> std::io::Result<()> {
        self.inner.flush().inspect_err(|_| self.failed = true)
    }
}

fn hex(digest: &[u8]) -> String {
    digest.iter().map(|b| format!("{b:02x}")).collect()
}

fn mismatch(asset: &str, expected: &str, actual: &str) -> Error {
    Error::Artifact(format!(
        "SHA-256 mismatch for '{asset}': expected {expected}, got {actual}"
    ))
}

/// How long a download waits to connect.
#[cfg(not(test))]
const CONNECT_WAIT: Duration = Duration::from_secs(30);
#[cfg(test)]
const CONNECT_WAIT: Duration = Duration::from_millis(500);

/// How long a download waits for the server to answer, once connected.
#[cfg(not(test))]
const ANSWER_WAIT: Duration = Duration::from_secs(60);
#[cfg(test)]
const ANSWER_WAIT: Duration = Duration::from_millis(500);

/// The slowest a file's bytes may arrive, on average, before its download gives up. Below
/// this a server that stops sending would hold the download for good.
#[cfg(not(test))]
const SLOWEST_BYTES_PER_SEC: u64 = 64 * 1024;
#[cfg(test)]
const SLOWEST_BYTES_PER_SEC: u64 = 64 * 1024 * 1024;

/// How long a file's bytes may take to arrive, at most `wire_limit` of them.
fn body_wait(wire_limit: u64) -> Duration {
    ANSWER_WAIT + Duration::from_secs(wire_limit / SLOWEST_BYTES_PER_SEC)
}

/// The client that fetches `asset_url`, which may send at most `wire_limit` bytes. A download that
/// begins on HTTPS stays on it, wherever a redirect leads. The waits hold for each server a
/// redirect leads to, and one time holds for the whole of it.
fn client_for(asset_url: &str, wire_limit: u64) -> ureq::Agent {
    ureq::Agent::config_builder()
        .https_only(asset_url.starts_with("https://"))
        .timeout_global(Some(CONNECT_WAIT + ANSWER_WAIT + body_wait(wire_limit)))
        .timeout_connect(Some(CONNECT_WAIT))
        .timeout_recv_response(Some(ANSWER_WAIT))
        .timeout_recv_body(Some(body_wait(wire_limit)))
        .build()
        .new_agent()
}

/// Open one asset at its source, with the most bytes the wire may carry for it.
fn open_asset(
    source_base: &Source<'_>,
    asset_url: &str,
    file: &ArtifactFile,
) -> Result<Box<dyn Read>, Error> {
    let wire_limit = file
        .compressed_size_bytes
        .unwrap_or(file.size_bytes)
        .saturating_add(1024 * 1024);
    match source_base {
        Source::Folder(dir) => {
            let path = dir.join(&file.asset_name);
            let f = crate::store::open_named(&path).map_err(|e| {
                Error::Download(format!(
                    "cannot read '{}' from '{}': {e}",
                    file.asset_name,
                    dir.display()
                ))
            })?;
            Ok(Box::new(f.take(wire_limit)))
        }
        Source::Url => {
            validate_download_url(asset_url)?;
            let resp = client_for(asset_url, wire_limit)
                .get(asset_url)
                .call()
                .map_err(|e| {
                    // The client's own words for an address with no scheme or host repeat the
                    // address whole, with any token in it, so that failure is said in fixed words.
                    // The check above lets no such address through today; this holds if it changes.
                    let why = match &e {
                        ureq::Error::BadUri(_) => {
                            "the address is not a URL it can fetch".to_string()
                        }
                        other => other.to_string(),
                    };
                    Error::Download(format!(
                        "cannot fetch '{}' from '{}': {why}",
                        file.asset_name,
                        shown_url(asset_url)
                    ))
                })?;
            Ok(Box::new(
                resp.into_body()
                    .into_with_config()
                    .limit(wire_limit)
                    .reader(),
            ))
        }
    }
}

/// The resolved source of one program's download.
pub(crate) enum Source<'a> {
    Url,
    Folder(&'a Path),
}

/// How a `.zst` asset's bytes are unpacked: zstd, or a stand-in a check gives.
pub(crate) type Decode<'d> =
    dyn for<'a> Fn(Box<dyn Read + 'a>) -> std::io::Result<Box<dyn Read + 'a>> + 'd;

/// The zstd decoder every download uses.
pub(crate) fn zstd_decode<'a>(r: Box<dyn Read + 'a>) -> std::io::Result<Box<dyn Read + 'a>> {
    Ok(Box::new(zstd::stream::read::Decoder::new(r)?))
}

fn is_packed(file: &ArtifactFile) -> bool {
    file.asset_name.ends_with(".zst")
}

fn read_error(file: &ArtifactFile) -> impl Fn(std::io::Error) -> Error + '_ {
    move |e| Error::Download(format!("failed copying '{}': {e}", file.asset_name))
}

/// Check the bytes read off the wire against the compressed pin, when there is one.
fn check_wire(hasher: &Sha256, file: &ArtifactFile) -> Result<(), Error> {
    if let Some(expected) = file.compressed_sha256.as_deref() {
        let actual = hex(&hasher.clone().finalize());
        if actual != expected {
            return Err(mismatch(&file.asset_name, expected, &actual));
        }
    }
    Ok(())
}

/// Check the unpacked bytes' length and digest against the file's pins.
fn check_unpacked(len: u64, hasher: &Sha256, file: &ArtifactFile) -> Result<(), Error> {
    if len != file.size_bytes {
        return Err(Error::Artifact(format!(
            "size mismatch for '{}': expected {} bytes, got {}",
            file.asset_name, file.size_bytes, len
        )));
    }
    let actual = hex(&hasher.clone().finalize());
    if actual != file.sha256 {
        return Err(mismatch(&file.asset_name, &file.sha256, &actual));
    }
    Ok(())
}

/// Copy the wire into `sink`, hashing it as it passes, and check the compressed pin. Returns the
/// hash of what was copied and its length.
fn copy_wire(
    reader: Box<dyn Read + '_>,
    file: &ArtifactFile,
    sink: &mut dyn Write,
    progress: &mut Progress<'_>,
) -> Result<(Sha256, u64), Error> {
    let mut wire = Hashing {
        inner: reader,
        hasher: Sha256::new(),
        len: 0,
        progress,
    };
    std::io::copy(&mut wire, sink).map_err(read_error(file))?;
    check_wire(&wire.hasher, file)?;
    Ok((wire.hasher, wire.len))
}

/// Unpack checked compressed bytes into `sink`, at most one byte past the pinned size, and check
/// the unpacked pins. Returns the unpacked length.
fn unpack_checked(
    packed: Box<dyn Read + '_>,
    file: &ArtifactFile,
    sink: &mut dyn Write,
    decode: &Decode<'_>,
) -> Result<u64, Error> {
    let mut out = HashingWriter {
        inner: sink,
        hasher: Sha256::new(),
        len: 0,
        failed: false,
    };
    let unpacked = (|| -> std::io::Result<()> {
        let decoder = decode(packed)?;
        std::io::copy(
            &mut decoder.take(file.size_bytes.saturating_add(1)),
            &mut out,
        )?;
        out.flush()
    })();
    unpacked.map_err(|e| {
        if out.failed {
            Error::Download(format!("cannot write '{}' unpacked: {e}", file.asset_name))
        } else {
            Error::Artifact(format!(
                "zstd decompression failed for '{}': {e}",
                file.asset_name
            ))
        }
    })?;
    check_unpacked(out.len, &out.hasher, file)?;
    Ok(out.len)
}

/// Read one asset whole into memory, checked against its pins. The compressed pin is checked on
/// the bytes before any of them is unpacked.
pub(crate) fn fetch_to_vec(
    source: &Source<'_>,
    asset_url: &str,
    file: &ArtifactFile,
    progress: &mut Progress<'_>,
) -> Result<Vec<u8>, Error> {
    let reader = open_asset(source, asset_url, file)?;
    let mut wire = Vec::new();
    let (hasher, len) = copy_wire(reader, file, &mut wire, progress)?;
    if !is_packed(file) {
        check_unpacked(len, &hasher, file)?;
        return Ok(wire);
    }
    let mut buf = Vec::with_capacity(file.size_bytes.min(64 * 1024 * 1024) as usize);
    unpack_checked(Box::new(&wire[..]), file, &mut buf, &zstd_decode)?;
    Ok(buf)
}

/// Stream one asset to `dest`, through uniquely named temporary files in the same folder, renamed
/// into place once its pins match. A compressed asset is first written as it came off the wire
/// and checked against its compressed pin; only then is it unpacked, into a second temporary
/// file checked against the unpacked pins. A failed or refused download leaves no file behind.
pub(crate) fn fetch_to_path(
    source: &Source<'_>,
    asset_url: &str,
    file: &ArtifactFile,
    dest: &Path,
    progress: &mut Progress<'_>,
) -> Result<u64, Error> {
    fetch_to_path_with(source, asset_url, file, dest, progress, &zstd_decode)
}

/// [`fetch_to_path`] with the decoder given.
pub(crate) fn fetch_to_path_with(
    source: &Source<'_>,
    asset_url: &str,
    file: &ArtifactFile,
    dest: &Path,
    progress: &mut Progress<'_>,
    decode: &Decode<'_>,
) -> Result<u64, Error> {
    let reader = open_asset(source, asset_url, file)?;
    // The store's folder failing to take the file is the download's failure too.
    let wrote =
        |e: std::io::Error| Error::Download(format!("cannot write '{}': {e}", dest.display()));
    if let Some(parent) = dest.parent() {
        std::fs::create_dir_all(parent).map_err(wrote)?;
    }
    let wire_tmp = temp_path_beside(dest, TempRole::Wire);
    let out_tmp = temp_path_beside(dest, TempRole::Out);
    let result: Result<u64, Error> = (|| {
        let mut wire_file = create_new(&wire_tmp).map_err(wrote)?;
        let (hasher, len) = copy_wire(reader, file, &mut wire_file, progress)?;
        wire_file.sync_all().map_err(wrote)?;
        drop(wire_file);
        let n = if is_packed(file) {
            let checked = File::open(&wire_tmp).map_err(wrote)?;
            let mut out = create_new(&out_tmp).map_err(wrote)?;
            let n = unpack_checked(
                Box::new(std::io::BufReader::new(checked)),
                file,
                &mut out,
                decode,
            )?;
            out.sync_all().map_err(wrote)?;
            drop(out);
            std::fs::rename(&out_tmp, dest).map_err(wrote)?;
            n
        } else {
            check_unpacked(len, &hasher, file)?;
            std::fs::rename(&wire_tmp, dest).map_err(wrote)?;
            len
        };
        Ok(n)
    })();
    let _ = std::fs::remove_file(&wire_tmp);
    if result.is_err() {
        let _ = std::fs::remove_file(&out_tmp);
    }
    result
}

/// How old a download's leftover temporary file must be before another download removes it. A
/// younger one may belong to a download still running.
pub(crate) const STALE_TEMP_AGE: std::time::Duration = std::time::Duration::from_secs(24 * 60 * 60);

/// Remove `dest`'s own leftover temporary files (from a download that was stopped) older than
/// `max_age`. Failures are ignored: a file another process removed first is gone either way.
pub(crate) fn remove_stale_temps(dest: &Path, max_age: std::time::Duration) {
    let (Some(dir), Some(name)) = (dest.parent(), dest.file_name().and_then(|n| n.to_str())) else {
        return;
    };
    let prefix = format!(".{name}.tmp.");
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    let now = std::time::SystemTime::now();
    for entry in entries.flatten() {
        let file_name = entry.file_name();
        let Some(rest) = file_name.to_str().and_then(|n| n.strip_prefix(&prefix)) else {
            continue;
        };
        let ours = is_temp_suffix(rest);
        let old = entry
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|t| now.duration_since(t).ok())
            .is_some_and(|age| age > max_age);
        if ours && old {
            let _ = std::fs::remove_file(entry.path());
        }
    }
}

fn create_new(path: &Path) -> std::io::Result<File> {
    std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
}

/// Which of a download's two temporary files a name is for: the bytes as they came, or the
/// unpacked file.
#[derive(Clone, Copy)]
enum TempRole {
    Wire,
    Out,
}

/// A name beside `dest` no other download uses: the process, the file's role, and 64 random
/// bits from a freshly keyed hasher, which draws new keys for each one. The file is opened with
/// `create_new`, so a name already taken fails rather than sharing a file.
fn temp_path_beside(dest: &Path, role: TempRole) -> PathBuf {
    use std::hash::BuildHasher;
    let random =
        std::collections::hash_map::RandomState::new().hash_one(std::thread::current().id());
    let name = dest
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("download");
    let role = match role {
        TempRole::Wire => "wire",
        TempRole::Out => "out",
    };
    dest.with_file_name(format!(
        ".{name}.tmp.{}.{role}.{random:016x}",
        std::process::id()
    ))
}

/// Whether `rest`, what follows `.<name>.tmp.`, is a temporary name a download made:
/// `<pid>.<role>.<random>`, or the older `<pid>.<seq>`.
fn is_temp_suffix(rest: &str) -> bool {
    let digits = |t: &str| !t.is_empty() && t.bytes().all(|b| b.is_ascii_digit());
    let hex = |t: &str| t.len() == 16 && t.bytes().all(|b| b.is_ascii_hexdigit());
    let parts: Vec<&str> = rest.split('.').collect();
    match parts.as_slice() {
        [pid, seq] => digits(pid) && digits(seq),
        [pid, role, random] => digits(pid) && matches!(*role, "wire" | "out") && hex(random),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};

    #[test]
    fn the_host_of_a_base_url_keeps_its_port() {
        assert_eq!(url_host("http://127.0.0.1:8080/base"), "127.0.0.1:8080");
        assert_eq!(
            url_host("https://who:secret@example.com:8443/rel?token=t#f"),
            "example.com:8443"
        );
        assert_eq!(url_host("https://example.com?token=t"), "example.com");
        assert_eq!(
            url_host("https://github.com/ClayGendron/wasiverse/releases/download"),
            "github.com"
        );
    }

    fn sha(data: &[u8]) -> String {
        hex(&Sha256::digest(data))
    }

    fn zst_file(content: &[u8], packed: &[u8]) -> ArtifactFile {
        ArtifactFile {
            role: "plain".into(),
            local_path: "demo.wasm".into(),
            asset_name: "demo.wasm.zst".into(),
            sha256: sha(content),
            size_bytes: content.len() as u64,
            compressed_sha256: Some(sha(packed)),
            compressed_size_bytes: Some(packed.len() as u64),
            platform: None,
            cpu_profile: None,
            engine_compat_hash: None,
            guest_role: None,
        }
    }

    /// Fetch `served` from a folder as the asset `file` names, counting the decoder's runs.
    fn fetch_served(file: &ArtifactFile, served: &[u8]) -> (Result<u64, Error>, u32, Vec<String>) {
        let dir = tempfile::tempdir().unwrap();
        let from = dir.path().join("from");
        let store = dir.path().join("store");
        std::fs::create_dir_all(&from).unwrap();
        std::fs::write(from.join(&file.asset_name), served).unwrap();
        let runs = std::cell::Cell::new(0u32);
        let counting: &Decode<'_> = &|r| {
            runs.set(runs.get() + 1);
            zstd_decode(r)
        };
        let mut report = |_: u64, _: u64| {};
        let mut progress = Progress::new(served.len() as u64, &mut report);
        let dest = store.join("demo.wasm");
        let result = fetch_to_path_with(
            &Source::Folder(&from),
            "",
            file,
            &dest,
            &mut progress,
            counting,
        );
        let left = std::fs::read_dir(&store)
            .map(|d| {
                d.map(|e| e.unwrap().file_name().into_string().unwrap())
                    .collect()
            })
            .unwrap_or_default();
        (result, runs.get(), left)
    }

    /// Fetch one plain file from a server on this machine that answers with `reply`, then holds
    /// the connection open for five seconds and sends nothing more.
    fn fetch_from_stalled_server(
        reply: &'static [u8],
    ) -> (Result<Vec<u8>, Error>, std::time::Duration) {
        use std::io::{BufRead, BufReader};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/demo.wasm", listener.local_addr().unwrap());
        let server = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut lines = BufReader::new(stream.try_clone().unwrap());
            let mut line = String::new();
            while lines.read_line(&mut line).unwrap_or(0) > 2 {
                line.clear();
            }
            (&stream).write_all(reply).unwrap();
            std::thread::sleep(std::time::Duration::from_secs(5));
        });
        let content = b"the program's bytes";
        let file = ArtifactFile {
            asset_name: "demo.wasm".into(),
            compressed_sha256: None,
            compressed_size_bytes: None,
            ..zst_file(content, content)
        };
        let mut report = |_: u64, _: u64| {};
        let mut progress = Progress::new(content.len() as u64, &mut report);
        let began = std::time::Instant::now();
        let result = fetch_to_vec(&Source::Url, &url, &file, &mut progress);
        let waited = began.elapsed();
        server.join().unwrap();
        (result, waited)
    }

    /// The client looks at the address of every request it makes, the ones a redirect leads to
    /// among them, so a request to a plain address stands for a redirect to one.
    #[test]
    fn a_download_that_began_on_https_makes_no_plain_request() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let plain = format!("http://{}/demo.wasm", listener.local_addr().unwrap());
        let err = client_for("https://example.com/demo.wasm", 1)
            .get(&plain)
            .call()
            .unwrap_err();
        assert!(matches!(err, ureq::Error::RequireHttpsOnly(_)), "{err}");
        assert!(!client_for(&plain, 1).config().https_only());
    }

    #[test]
    fn a_server_that_stops_sending_ends_the_download_with_an_error() {
        let silent = fetch_from_stalled_server(b"");
        let headers_only =
            fetch_from_stalled_server(b"HTTP/1.1 200 OK\r\nContent-Length: 19\r\n\r\nthe pro");
        for (result, waited) in [silent, headers_only] {
            let err = result.unwrap_err().to_string();
            assert!(
                err.contains("timed out") || err.contains("timeout"),
                "{err}"
            );
            assert!(
                waited < std::time::Duration::from_secs(4),
                "waited {waited:?}"
            );
        }
    }

    /// A server that answers each request in time, and each time with a redirect to itself, would
    /// hold a download for as many waits as the client follows redirects.
    #[test]
    fn a_files_download_has_one_time_for_all_its_redirects() {
        use std::io::{BufRead, BufReader};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/demo.wasm", listener.local_addr().unwrap());
        let (to, stop) = (url.clone(), std::sync::Arc::new(AtomicBool::new(false)));
        let stopped = std::sync::Arc::clone(&stop);
        let server = std::thread::spawn(move || {
            while let Ok((stream, _)) = listener.accept() {
                if stopped.load(Ordering::Relaxed) {
                    return;
                }
                let mut lines = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                while lines.read_line(&mut line).unwrap_or(0) > 2 {
                    line.clear();
                }
                std::thread::sleep(ANSWER_WAIT * 4 / 5);
                let _ = write!(
                    &stream,
                    "HTTP/1.1 302 Found\r\nLocation: {to}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
            }
        });
        let content = b"the program's bytes";
        let file = ArtifactFile {
            asset_name: "demo.wasm".into(),
            compressed_sha256: None,
            compressed_size_bytes: None,
            ..zst_file(content, content)
        };
        let mut report = |_: u64, _: u64| {};
        let mut progress = Progress::new(content.len() as u64, &mut report);
        let began = std::time::Instant::now();
        let err = fetch_to_vec(&Source::Url, &url, &file, &mut progress).unwrap_err();
        let waited = began.elapsed();
        stop.store(true, Ordering::Relaxed);
        drop(std::net::TcpStream::connect(
            url.trim_start_matches("http://")
                .trim_end_matches("/demo.wasm"),
        ));
        server.join().unwrap();
        assert!(err.to_string().contains("timeout"), "{err}");
        assert!(waited < Duration::from_secs(3), "waited {waited:?}");
    }

    #[test]
    fn a_zst_asset_is_unpacked_only_after_its_compressed_pin_matches() {
        let content = b"the program's bytes, as the release pins them".repeat(50);
        let packed = zstd::encode_all(&content[..], 3).unwrap();
        let file = zst_file(&content, &packed);

        let (ok, runs, left) = fetch_served(&file, &packed);
        assert_eq!(ok.unwrap(), content.len() as u64);
        assert_eq!((runs, left), (1, vec!["demo.wasm".to_string()]));

        // Bytes that are no zstd stream at all, and a zstd stream of other content: both are
        // refused by the compressed pin, naming its two digests, and never reach the decoder.
        let other = zstd::encode_all(&b"other content"[..], 3).unwrap();
        for served in [b"not a zstd stream".to_vec(), other] {
            let (err, runs, left) = fetch_served(&file, &served);
            let msg = err.unwrap_err().to_string();
            let want = format!(
                "SHA-256 mismatch for 'demo.wasm.zst': expected {}, got {}",
                sha(&packed),
                sha(&served)
            );
            assert!(msg.contains(&want), "{msg}");
            assert!(!msg.contains("zstd decompression failed"), "{msg}");
            assert_eq!(runs, 0, "the decoder ran on unchecked bytes");
            assert!(left.is_empty(), "left behind: {left:?}");
        }
    }

    #[test]
    fn only_a_files_own_temporary_files_older_than_a_day_are_removed() {
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("demo.wasm");
        let now = std::time::SystemTime::now();
        let aged = |name: &str, age_s: u64| {
            let path = dir.path().join(name);
            let f = File::create(&path).unwrap();
            f.set_modified(now - std::time::Duration::from_secs(age_s))
                .unwrap();
            path
        };
        let day = 24 * 60 * 60;
        let named = |role: TempRole| {
            let path = temp_path_beside(&dest, role);
            path.file_name().unwrap().to_str().unwrap().to_string()
        };
        let old = aged(&named(TempRole::Wire), day + 60);
        let old_out = aged(&named(TempRole::Out), day + 60);
        let young = aged(&named(TempRole::Wire), day - 60);
        let older_shape = aged(".demo.wasm.tmp.41.7", day + 60);
        let other = aged(".other.wasm.tmp.41.9", 3 * day);
        let alike = aged(".demo.wasm.tmpfile", 3 * day);
        remove_stale_temps(&dest, STALE_TEMP_AGE);
        assert!(!old.exists(), "a day-old leftover stays");
        assert!(!old_out.exists(), "a day-old unpacked leftover stays");
        assert!(!older_shape.exists(), "a leftover of the older name stays");
        assert!(young.exists() && other.exists() && alike.exists());
    }

    #[test]
    fn the_two_temporary_names_of_a_download_never_meet() {
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("demo.wasm");
        let mut seen = std::collections::HashSet::new();
        for _ in 0..10_000 {
            let wire = temp_path_beside(&dest, TempRole::Wire);
            let out = temp_path_beside(&dest, TempRole::Out);
            assert_ne!(wire, out);
            assert!(seen.insert(wire), "a wire name came twice");
            assert!(seen.insert(out), "an unpacked name came twice");
        }
    }

    #[test]
    fn a_shown_url_keeps_its_host_and_path_and_drops_any_credential_query_or_fragment() {
        assert_eq!(
            shown_url("https://who:secret@example.com:8443/rel/v1/a.wasm?token=t#f"),
            "https://example.com:8443/rel/v1/a.wasm"
        );
        assert_eq!(
            shown_url("http://127.0.0.1:9/base"),
            "http://127.0.0.1:9/base"
        );
        assert_eq!(shown_url("http://h/p?x=@y"), "http://h/p");
        let refused = validate_download_url("http://who:secret@example.com/x?k=v").unwrap_err();
        assert!(matches!(refused, Error::Download(_)), "{refused}");
        assert!(!refused.to_string().contains("secret"), "{refused}");
        assert!(!refused.to_string().contains("k=v"), "{refused}");
    }

    #[test]
    fn plain_http_is_refused_unless_it_is_loopback() {
        assert!(validate_download_url("http://127.0.0.1:9/x").is_ok());
        assert!(validate_download_url("https://example.com/x").is_ok());
        assert!(validate_download_url("http://example.com/x").is_err());
        assert!(validate_download_url("http://127.0.0.1@example.com/x").is_err());
    }
}

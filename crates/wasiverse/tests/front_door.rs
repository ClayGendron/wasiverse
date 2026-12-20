#![forbid(unsafe_code)]
//! The library's front door on a store made for each check: the catalog's eleven fields, the
//! manuals, an unknown name, a program not downloaded, and two runs that need what a build
//! staged, so they are ignored by default: jq installed from the guests under `build/guests`, and
//! Python from the set under `build/artifacts`. `cargo test -- --ignored` runs them, and fails
//! where their files are absent.

use std::path::{Path, PathBuf};
use tempfile::TempDir;
use wasiverse::{Cache, Catalog, Error, RunOptions, Wasiverse, WasiverseOptions};
use wasiverse_catalog::CatalogManifest;
use wasiverse_store::download::DownloadSource;

fn front_door(store: &Path) -> Wasiverse {
    Wasiverse::with_options(WasiverseOptions {
        store: Some(store.to_path_buf()),
        cache: Cache::Folder(repo_root().join("build").join("wasiverse-test-cache")),
        ..WasiverseOptions::default()
    })
    .unwrap()
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("..")
}

#[test]
fn the_catalog_lists_every_program_by_tier_with_its_fields() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let programs = wv.catalog();
    let manifest = CatalogManifest::embedded().unwrap();
    assert_eq!(programs.len(), manifest.programs.len());
    let tier = |name: &str| {
        manifest
            .programs
            .iter()
            .find(|e| e.name == name)
            .unwrap()
            .tier
    };
    let order: Vec<(u8, String)> = programs
        .iter()
        .map(|p| (tier(&p.name), p.name.clone()))
        .collect();
    let mut sorted = order.clone();
    sorted.sort();
    assert_eq!(order, sorted);
    for p in &programs {
        let entry = manifest.programs.iter().find(|e| e.name == p.name).unwrap();
        let from_entry = (
            &entry.aliases,
            &entry.version,
            &entry.license,
            &entry.description,
            entry.sessions,
            entry.snapshots,
            entry.tools,
            entry.name == "python",
        );
        let listed = (
            &p.aliases,
            &p.version,
            &p.license,
            &p.description,
            p.sessions,
            p.snapshots,
            p.tools,
            p.packages,
        );
        assert_eq!(listed, from_entry, "{}", p.name);
        assert!(!p.downloaded, "{}", p.name);
    }
    let jq = programs.iter().find(|p| p.name == "jq").unwrap();
    assert_eq!(jq.aliases, vec!["jaq".to_string()]);
    assert!(!jq.sessions && !jq.tools && !jq.packages);
    assert!(!jq.downloaded);
    let python = programs.iter().find(|p| p.name == "python").unwrap();
    assert!(python.tools && python.sessions && python.snapshots && python.packages);
}

#[test]
fn a_manual_is_found_by_any_name_the_program_answers_to() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let jq = wv.manual("jq").unwrap();
    assert_eq!(wv.manual("jaq"), Some(jq));
    assert!(jq.starts_with("NAME\n"));
    assert_eq!(wv.manual("nosuch"), None);
}

#[test]
fn an_unknown_name_and_an_empty_download_are_refused_naming_the_catalog() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let err = wv.run("nosuch", &[], RunOptions::default()).unwrap_err();
    let Error::UnknownProgram {
        ref name,
        ref known,
        ..
    } = err
    else {
        panic!("expected an unknown program, got {err}");
    };
    assert_eq!(name, "nosuch");
    assert!(known.contains(&"jq".to_string()));
    assert!(err.to_string().contains("jq"), "{err}");
    let err = wv.download(&[]).unwrap_err();
    assert!(matches!(err, Error::UnknownProgram { ref name, .. } if name.is_empty()));
    assert_eq!(err.code(), "UNKNOWN_PROGRAM");
    let err = wv
        .run_wasm(b"\0asm\x01\0\0\0", &[], RunOptions::default())
        .unwrap_err();
    assert_eq!(err.code(), "RUNTIME", "{err}");
    let ended = Error::SessionEnded {
        reason: "idle".into(),
    };
    assert_eq!(ended.code(), "SESSION_ENDED");
}

/// A download installs a compiled module only where it may keep one: the built-in catalog's
/// with a cache folder, never with the cache off, and another catalog's only when the caller
/// allowed it.
#[test]
#[cfg(feature = "download")]
fn a_download_keeps_compiled_modules_only_in_a_cache_folder() {
    let store = TempDir::new().unwrap();
    let with_folder = front_door(store.path());
    assert!(wasiverse::internal::installs_precompiled(&with_folder));
    let cache_off = Wasiverse::with_options(WasiverseOptions {
        store: Some(store.path().to_path_buf()),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap();
    assert!(!wasiverse::internal::installs_precompiled(&cache_off));
}

#[test]
fn a_program_not_downloaded_is_not_run_and_says_how_to_get_it() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let err = wv
        .run("jaq", &["-n", "1"], RunOptions::default())
        .unwrap_err();
    assert!(matches!(err, Error::NotDownloaded { ref program } if program == "jq"));
    assert!(err.to_string().contains("wasiverse download jq"), "{err}");
    assert_eq!(std::fs::read_dir(store.path()).unwrap().count(), 0);
    // What `fn main() -> Result<(), wasiverse::Error>` prints when it returns this error.
    assert_eq!(
        format!("Error: {err:?}"),
        "Error: jq is not downloaded; run 'wasiverse download jq' first [NotDownloaded]"
    );
}

#[test]
#[ignore = "needs the jq guest under build/guests; run with --ignored where it is built"]
fn jq_installed_from_a_folder_runs_by_name_and_by_alias() {
    let guests = repo_root().join("build").join("guests");
    for file in ["jq.wasm.zst", "jq-notices.zip"] {
        assert!(
            guests.join(file).is_file(),
            "build/guests/{file} is absent: build the jq guest first"
        );
    }
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    wasiverse::internal::store(&wv)
        .download_program_from(
            "jq",
            DownloadSource::Folder(&guests),
            None,
            "portable",
            &mut |_, _| {},
        )
        .unwrap();
    let done = wv
        .run("jq", &["-n", "[1,2]|add"], RunOptions::default())
        .unwrap();
    assert_eq!(
        (done.exit_code, done.stdout.as_slice()),
        (Some(0), &b"3\n"[..])
    );
    let opts = RunOptions {
        stdin: b"{\"a\":1}".to_vec(),
        ..RunOptions::default()
    };
    let done = wv.run("jaq", &[".a"], opts).unwrap();
    assert_eq!(
        (done.exit_code, done.stdout.as_slice()),
        (Some(0), &b"1\n"[..])
    );
    assert!(wv.catalog().iter().any(|p| p.name == "jq" && p.downloaded));
}

/// The name under `build/artifacts` of a Python release file.
fn staged_python_name(asset: &str) -> &str {
    match asset.strip_prefix("python-") {
        Some(rest @ ("MANIFEST" | "SHA256SUMS")) => rest,
        _ => asset,
    }
}

#[test]
#[ignore = "needs the Python set under build/artifacts and compiles it; run with --ignored, in \
            release, where the set is staged"]
fn python_from_the_staged_set_runs_by_name() {
    let staged = repo_root().join("build").join("artifacts");
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let manifest = CatalogManifest::embedded().unwrap();
    let entry = manifest.resolve_program("python").unwrap();
    for file in entry.files.iter().filter(|f| f.role != "cwasm") {
        let from = staged.join(staged_python_name(&file.asset_name));
        assert!(
            from.is_file(),
            "{} is absent: stage the Python set first",
            from.display()
        );
        let to = wasiverse::internal::store(&wv).local_path_for(entry, file);
        std::fs::create_dir_all(to.parent().unwrap()).unwrap();
        // A hard link where the file system allows one, else a copy: no symbolic link.
        if std::fs::hard_link(&from, &to).is_err() {
            std::fs::copy(&from, &to).unwrap();
        }
    }
    let done = wv
        .run("python", &["-c", "print(6 * 7)"], RunOptions::default())
        .unwrap();
    assert_eq!(
        (
            done.exit_code,
            done.stdout.as_slice(),
            done.stderr.as_slice()
        ),
        (Some(0), &b"42\n"[..], &b""[..])
    );
    assert!(
        wv.catalog()
            .iter()
            .any(|p| p.name == "python" && p.downloaded)
    );
}

#[test]
fn a_module_that_imports_the_door_starts_with_no_host_only_when_allowed() {
    let store = TempDir::new().unwrap();
    let wv = front_door(store.path());
    let wasm = wat::parse_file(repo_root().join("conformance/fixtures/host_door.wat")).unwrap();
    let refused = wv
        .run_wasm(&wasm, &["door"], RunOptions::default())
        .unwrap_err();
    assert!(
        refused.to_string().contains("wasiverse_host::call"),
        "{refused}"
    );
    let allowed = RunOptions {
        allow_host_call: true,
        ..RunOptions::default()
    };
    let done = wv.run_wasm(&wasm, &["door"], allowed).unwrap();
    assert_eq!(done.stdout, b"NO_HOST");
    let refused = wv
        .run(
            "jq",
            &["."],
            RunOptions {
                allow_host_call: true,
                ..RunOptions::default()
            },
        )
        .unwrap_err();
    assert!(refused.to_string().contains("allow_host_call"), "{refused}");
}

/// A catalog of one plain program, `quiet`, whose module exits 7, and a folder holding its
/// release file by its asset name.
#[cfg(feature = "download")]
fn quiet_release(dir: &Path) -> Catalog {
    let wasm = wat::parse_str(
        r#"(module
             (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
             (memory (export "memory") 1)
             (func (export "_start") (call $exit (i32.const 7))))"#,
    )
    .unwrap();
    std::fs::write(dir.join("quiet.wasm"), &wasm).unwrap();
    let toml = format!(
        r#"schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "quiet"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "quiet 1.0"

[[programs.files]]
role = "plain"
asset_name = "quiet.wasm"
local_path = "quiet/quiet.wasm"
size_bytes = {}
sha256 = "{}"
"#,
        wasm.len(),
        wasiverse_catalog::sha256_hex(&wasm)
    );
    Catalog::from_toml_str(&toml).unwrap()
}

/// A download from a folder of the release's files checks each against its pin, as a download
/// from the release does, and opens no socket.
#[test]
#[cfg(feature = "download")]
fn a_program_downloads_from_a_folder_of_the_releases_files() {
    let release = TempDir::new().unwrap();
    let store = TempDir::new().unwrap();
    let wv = Wasiverse::with_options(WasiverseOptions {
        store: Some(store.path().to_path_buf()),
        catalog: Some(quiet_release(release.path())),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap();
    let files = wv.download_from(&["quiet"], release.path()).unwrap();
    assert_eq!(files.len(), 1);
    let done = wv.run("quiet", &[], RunOptions::default()).unwrap();
    assert_eq!(done.exit_code, Some(7));
    std::fs::write(release.path().join("quiet.wasm"), b"other bytes").unwrap();
    let other = TempDir::new().unwrap();
    let wv = Wasiverse::with_options(WasiverseOptions {
        store: Some(other.path().to_path_buf()),
        catalog: Some(quiet_release_pins_only(release.path())),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap();
    assert!(wv.download_from(&["quiet"], release.path()).is_err());
    assert!(wv.download_from(&[], release.path()).is_err());
}

/// A download that cannot fetch its file, or cannot put it where it goes, fails as a download:
/// the code says so, the words name the file and why, and no credential or query of the address
/// is shown. A file that arrives and does not match its pin keeps the error of a store whose
/// files are wrong. Nothing here leaves this machine: the sources are a folder and a loopback
/// port nothing listens on.
#[test]
#[cfg(feature = "download")]
fn a_download_that_cannot_fetch_or_keep_its_file_fails_as_a_download() {
    let release = TempDir::new().unwrap();
    let store = TempDir::new().unwrap();
    let wv = Wasiverse::with_options(WasiverseOptions {
        store: Some(store.path().to_path_buf()),
        catalog: Some(quiet_release(release.path())),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap();
    let failed = |from: wasiverse::DownloadFrom<'_>| {
        let err = wv
            .download_with(&["quiet"], from, &mut |_, _, _| {})
            .unwrap_err();
        assert_eq!(err.code(), "DOWNLOAD_FAILED", "{err:?}");
        assert!(
            matches!(err, Error::DownloadFailed { ref program, .. } if program == "quiet"),
            "{err:?}"
        );
        err.to_string()
    };

    let empty = TempDir::new().unwrap();
    let said = failed(wasiverse::DownloadFrom::Folder(empty.path()));
    assert!(said.contains("'quiet.wasm'"), "{said}");

    let port = {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        listener.local_addr().unwrap().port()
    };
    let closed = format!("http://127.0.0.1:{port}/base?token=hidden");
    let said = failed(wasiverse::DownloadFrom::Mirror(&closed));
    assert!(said.contains("'quiet.wasm'"), "{said}");
    assert!(said.contains(&format!("127.0.0.1:{port}")), "{said}");
    assert!(!said.contains("hidden"), "{said}");

    // An address the client cannot read is not repeated whole in its words.
    let said = failed(wasiverse::DownloadFrom::Mirror(
        "https:///base?token=hidden",
    ));
    assert!(said.contains("'quiet.wasm'"), "{said}");
    assert!(!said.contains("hidden"), "{said}");

    let said = failed(wasiverse::DownloadFrom::Mirror(
        "http://someone:hidden@127.0.0.1:9/base",
    ));
    assert!(
        !said.contains("hidden") && !said.contains("someone"),
        "{said}"
    );

    // The program's folder in the store is a file, so the fetched file has nowhere to go.
    std::fs::create_dir_all(store.path().join("v0.1.0")).unwrap();
    std::fs::write(store.path().join("v0.1.0").join("quiet"), b"in the way").unwrap();
    let said = failed(wasiverse::DownloadFrom::Folder(release.path()));
    assert!(said.contains("quiet.wasm"), "{said}");
    std::fs::remove_file(store.path().join("v0.1.0").join("quiet")).unwrap();

    std::fs::write(release.path().join("quiet.wasm"), b"other bytes").unwrap();
    let wrong = wv.download_from(&["quiet"], release.path()).unwrap_err();
    assert!(matches!(wrong, Error::Store(_)), "{wrong:?}");
    assert_eq!(wrong.code(), "NOT_DOWNLOADED");
}

/// The pins of `quiet_release` without writing its file again.
#[cfg(feature = "download")]
fn quiet_release_pins_only(dir: &Path) -> Catalog {
    let kept = std::fs::read(dir.join("quiet.wasm")).unwrap();
    let catalog = quiet_release(dir);
    std::fs::write(dir.join("quiet.wasm"), kept).unwrap();
    catalog
}

/// The counters every library reports, the tool threads among them.
#[test]
fn the_counters_include_the_tool_threads_running() {
    let store = TempDir::new().unwrap();
    let stats = front_door(store.path()).stats();
    assert!(stats.tool_threads_running < u64::MAX);
}

/// A catalog of the caller's own is read from TOML text or a file, and a catalog that cannot
/// be read is a store error that says why, with the reason behind it as its source.
#[test]
fn a_catalog_is_read_from_text_or_a_file_and_says_why_it_cannot_be() {
    use std::error::Error as _;
    let folder = TempDir::new().unwrap();
    let toml = include_str!("../../wasiverse-catalog/artifacts.toml");
    let path = folder.path().join("catalog.toml");
    std::fs::write(&path, toml).unwrap();
    assert_eq!(
        Catalog::from_file(&path).unwrap(),
        Catalog::from_toml_str(toml).unwrap()
    );
    let Err(Error::Store(e)) = Catalog::from_toml_str("schema_version = \"one\"") else {
        panic!("text that is not a catalog must be refused as a store error");
    };
    assert!(e.to_string().contains("schema_version"), "{e}");
    assert!(e.source().is_some(), "{e}");
    assert!(matches!(
        Catalog::from_file(folder.path().join("absent.toml")),
        Err(Error::Io(_))
    ));
}

/// A download names where it reads the release's files, and reports the bytes it has read by
/// program, as the command's meter shows them.
#[test]
#[cfg(feature = "download")]
fn a_download_from_any_source_reports_its_progress_by_program() {
    let release = TempDir::new().unwrap();
    let store = TempDir::new().unwrap();
    let wv = Wasiverse::with_options(WasiverseOptions {
        store: Some(store.path().to_path_buf()),
        catalog: Some(quiet_release(release.path())),
        cache: Cache::Off,
        ..WasiverseOptions::default()
    })
    .unwrap();
    let mut seen = Vec::new();
    let from = wasiverse::DownloadFrom::Folder(release.path());
    let files = wv
        .download_with(&["quiet"], from, &mut |name, done, total| {
            seen.push((name.to_string(), done, total))
        })
        .unwrap();
    assert_eq!(files.len(), 1);
    let last = seen.last().expect("a download reports its progress");
    assert_eq!((last.0.as_str(), last.1), ("quiet", last.2));
    seen.clear();
    wv.download_with(&["quiet"], from, &mut |name, done, total| {
        seen.push((name.to_string(), done, total))
    })
    .unwrap();
    assert!(
        seen.is_empty(),
        "a program in place is not read again: {seen:?}"
    );
    let refused = wv.download_with(
        &["quiet"],
        wasiverse::DownloadFrom::Mirror("http://example.invalid"),
        &mut |_, _, _| {},
    );
    let Err(e @ Error::DownloadFailed { .. }) = refused else {
        panic!("a mirror that is neither https nor loopback must be refused");
    };
    assert_eq!(e.code(), "DOWNLOAD_FAILED");
    assert_eq!(
        e.to_string(),
        "downloading quiet failed: \
         refusing a download URL that is not HTTPS: 'http://example.invalid'"
    );
}

/// The default folders a front door uses are its own to say, for the command and the bindings:
/// the store's follows `$WASIVERSE_STORE`, as every front door's does.
#[test]
fn the_default_store_folder_is_the_front_doors_to_say() {
    let named = std::env::var_os("WASIVERSE_STORE");
    let folder = Wasiverse::default_store_folder();
    match named.filter(|v| !v.is_empty()) {
        Some(v) => assert_eq!(folder.unwrap(), std::path::PathBuf::from(v)),
        None => assert!(
            folder.is_ok(),
            "a machine with a home has a default store folder"
        ),
    }
}

/// The engine's compile cache installs a compiled module only by the built-in catalog's pins.
/// A caller that reaches past the front door, with a catalog of its own whose pin names a module
/// compiled from another program, installs nothing: neither by the cache's own call nor by a
/// download given the cache. The program then runs as itself. Only a build made for tests
/// installs another catalog's pins.
#[test]
#[cfg(all(feature = "download", not(feature = "unattested-test-manifest")))]
fn a_caller_past_the_front_door_installs_no_module_another_catalog_pins() {
    use wasiverse_core::cache::{ModuleCache, PinnedPrecompiled};
    use wasiverse_store::{PrecompiledCache, ProgramEntry};

    let wat = |code: u32| {
        wat::parse_str(format!(
            r#"(module
                 (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
                 (memory (export "memory") 1)
                 (func (export "_start") (call $exit (i32.const {code}))))"#
        ))
        .unwrap()
    };
    let (own, other) = (wat(0), wat(7));
    let work = TempDir::new().unwrap();
    let release = work.path().join("release");
    let cache = work.path().join("cache");
    std::fs::create_dir(&release).unwrap();
    std::fs::create_dir(&cache).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&cache, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    // The other program, compiled for an engine such as the door's.
    let probe = wasiverse::internal::from_parts(
        wasiverse::internal::store_of(work.path().join("probe"), quiet_release(&release)),
        wasiverse::internal::PoolConfig::on_demand(),
        wasiverse::internal::CacheConfig {
            dir: Some(cache.clone()),
            ..wasiverse::internal::CacheConfig::default()
        },
    )
    .unwrap();
    let engine = wasiverse::internal::engine(&probe);
    let triple = wasiverse_core::host_target_triple().unwrap();
    let compiled = wasiverse::internal::SandboxEngine::precompile_for_target(
        engine.pool_config(),
        triple,
        &other,
    )
    .unwrap();
    let compat = engine.module_cache().engine_compat_hash().to_string();
    let platform = wasiverse_catalog::current_host_platform();
    std::fs::write(release.join("demo.wasm"), &own).unwrap();
    std::fs::write(release.join("demo-portable.cwasm"), &compiled).unwrap();
    let toml = format!(
        r#"schema_version = 1
release_tag = "v0.1.0"
wasmtime_version = "51.0"
base_url = "https://example.invalid"

[[programs]]
name = "demo"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"

[[programs.files]]
role = "plain"
asset_name = "demo.wasm"
local_path = "demo/demo.wasm"
size_bytes = {own_len}
sha256 = "{own_sha}"

[[programs.files]]
role = "cwasm"
asset_name = "demo-portable.cwasm"
local_path = "demo/demo-portable.cwasm"
size_bytes = {cwasm_len}
sha256 = "{cwasm_sha}"
platform = "{platform}"
cpu_profile = "portable"
engine_compat_hash = "{compat}"
guest_role = "plain"
"#,
        own_len = own.len(),
        own_sha = wasiverse_catalog::sha256_hex(&own),
        cwasm_len = compiled.len(),
        cwasm_sha = wasiverse_catalog::sha256_hex(&compiled),
    );
    let catalog = Catalog::from_toml_str(&toml).unwrap();
    let wv = wasiverse::internal::from_parts(
        wasiverse::internal::store_of(work.path().join("store"), catalog),
        wasiverse::internal::PoolConfig::on_demand(),
        wasiverse::internal::CacheConfig {
            dir: Some(cache.clone()),
            ..wasiverse::internal::CacheConfig::default()
        },
    )
    .unwrap();
    let modules = || {
        std::fs::read_dir(&cache)
            .unwrap()
            .filter(|e| {
                e.as_ref()
                    .unwrap()
                    .path()
                    .extension()
                    .is_some_and(|x| x == "cwasm")
            })
            .count()
    };
    let program = wasiverse::internal::store(&wv)
        .manifest()
        .resolve_program("demo")
        .unwrap()
        .clone();
    let cwasm = program.precompiled_for(platform, "portable").unwrap();
    let pin = PinnedPrecompiled {
        program: "demo",
        sha256: &cwasm.sha256,
        asset_name: &cwasm.asset_name,
        program_sha256: &program.primary_guest_file().unwrap().sha256,
        cpu_profile: "portable",
        engine_compat_hash: Some(&compat),
    };
    let module_cache = wasiverse::internal::engine(&wv).module_cache();
    let refused = module_cache.install_pinned_precompiled(&pin, None, compiled.clone());
    assert!(
        refused.is_err(),
        "the cache installed another catalog's module"
    );
    assert_eq!(modules(), 0);

    // A download given a cache of the caller's that asks the engine's cache to install.
    struct Callers<'a>(&'a ModuleCache);
    impl PrecompiledCache for Callers<'_> {
        fn has_precompiled(&self, sha: &str) -> bool {
            self.0.has_cached_for(sha)
        }
        fn install_precompiled(
            &self,
            program: &ProgramEntry,
            cpu_profile: &str,
            guest: Option<&Path>,
            bytes: Vec<u8>,
        ) -> Result<PathBuf, String> {
            let cwasm = program
                .precompiled_for(wasiverse_catalog::current_host_platform(), cpu_profile)
                .unwrap();
            let pin = PinnedPrecompiled {
                program: &program.name,
                sha256: &cwasm.sha256,
                asset_name: &cwasm.asset_name,
                program_sha256: &program.primary_guest_file().unwrap().sha256,
                cpu_profile,
                engine_compat_hash: cwasm.engine_compat_hash.as_deref(),
            };
            self.0
                .install_pinned_precompiled(&pin, guest, bytes)
                .map_err(|e| e.to_string())
        }
    }
    let _ = wasiverse::internal::store(&wv).download_program_from(
        "demo",
        DownloadSource::Folder(&release),
        Some(&Callers(module_cache)),
        "portable",
        &mut |_, _| {},
    );
    assert_eq!(modules(), 0);
    wv.download_from(&["demo"], &release).unwrap();
    let done = wv.run("demo", &[], RunOptions::default()).unwrap();
    assert_eq!(done.exit_code, Some(0), "the run ran the other program");
}

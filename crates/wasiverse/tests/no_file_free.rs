//! What a run says when its process has as many files open as it may. This binary lowers a limit
//! of the whole process, so it holds only this test.
#![cfg(target_os = "linux")]

mod common;

use std::fs::File;
use std::io::Write;
use wasiverse::{EngineErrorKind, Error, Grant, Mount, MountSource, Root, RunOptions, Wasiverse};

#[test]
fn a_folder_or_an_archive_is_not_blamed_for_the_files_its_process_has_open() {
    let work = tempfile::TempDir::new().unwrap();
    let archive = work.path().join("a.zip");
    let mut zip = zip::ZipWriter::new(File::create(&archive).unwrap());
    zip.start_file("x.txt", zip::write::SimpleFileOptions::default())
        .unwrap();
    zip.write_all(b"hello").unwrap();
    zip.finish().unwrap();
    let options = |given: &str| {
        let mut options = RunOptions::default();
        match given {
            "zip" => {
                options.mounts = vec![Mount::read_only(MountSource::Zip(archive.clone()), "/z")];
            }
            "grant" => options.grants = vec![Grant::read_only(work.path(), "/g")],
            _ => options.root = Some(Root::Private),
        }
        options
    };
    let wv = Wasiverse::with_options(common::options(&work.path().join("store"))).unwrap();
    let wasm = common::empty_wasm();
    wv.run_wasm(&wasm, &[], options("zip")).unwrap();

    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: the first call writes `limit` alone, and the second reads it.
    unsafe {
        assert_eq!(libc::getrlimit(libc::RLIMIT_NOFILE, &raw mut limit), 0);
        limit.rlim_cur = 64;
        assert_eq!(libc::setrlimit(libc::RLIMIT_NOFILE, &limit), 0);
    }
    let mut held = Vec::new();
    while let Ok(file) = File::open("/dev/null") {
        held.push(file);
    }
    for given in ["zip", "grant", "root"] {
        let refused = wv.run_wasm(&wasm, &[], options(given)).unwrap_err();
        let is_io = match &refused {
            Error::Io(_) => true,
            Error::Engine(e) => e.kind() == EngineErrorKind::Io,
            _ => false,
        };
        assert!(is_io, "{given}: {refused:?}");
    }
    drop(held);
    for given in ["zip", "grant", "root"] {
        wv.run_wasm(&wasm, &[], options(given)).unwrap();
    }
}

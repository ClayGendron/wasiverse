#![forbid(unsafe_code)]
//! `wasiverse download`: fetch catalog programs from the release, a mirror or a folder, check
//! each file against its pinned SHA-256, and put it in the store. A program already in place is
//! checked and left alone, with no request made.

#[cfg(feature = "unattested-test-manifest")]
use crate::args::custom_manifest_allows_cwasm;
use crate::args::{
    load_manifest, next_val, resolve_cache_config, resolve_selected_programs, resolve_store_dir,
    validate_cpu_profile,
};
use crate::catalog::print_catalog_table;
use crate::output::{self, errln, outln};
use serde_json::json;
use std::io::IsTerminal;
use std::path::PathBuf;
use wasiverse::internal::{self, ArtifactStore, PoolConfig};
use wasiverse::{DownloadFrom, DownloadedFile, Error, Wasiverse};

const USAGE: &str = "Usage: wasiverse download <program>... [--all] [--from <folder>] [--base-url <url>] [--store <path>] [--cache-dir <path>] [--system-cache] [--compile] [--cpu-profile portable|native] [--catalog <path>] [--json]

Downloads each program from the release ($WASIVERSE_BASE_URL or --base-url names a mirror), or
reads the release's files from a folder with --from, and checks every file against its pin.";

struct DownloadOpts {
    programs: Vec<String>,
    all: bool,
    dir: Option<PathBuf>,
    cache_dir: Option<PathBuf>,
    system_cache: bool,
    compile: bool,
    cpu_profile: String,
    base_url: Option<String>,
    from: Option<PathBuf>,
    manifest: Option<PathBuf>,
    /// Only a build made for tests knows the switch: a cache entry does not record who put it
    /// there, and the engine loads it as native code.
    #[cfg(feature = "unattested-test-manifest")]
    allow_unattested_test_manifest: bool,
    json: bool,
    help: bool,
}

fn parse_download_args(args: &[String]) -> Result<DownloadOpts, String> {
    let mut opts = DownloadOpts {
        programs: Vec::new(),
        all: false,
        dir: None,
        cache_dir: None,
        system_cache: false,
        compile: false,
        cpu_profile: "portable".to_string(),
        base_url: None,
        from: None,
        manifest: None,
        #[cfg(feature = "unattested-test-manifest")]
        allow_unattested_test_manifest: false,
        json: false,
        help: false,
    };
    let mut idx = 0;
    while idx < args.len() {
        match args[idx].as_str() {
            "-h" | "--help" => opts.help = true,
            "--all" => opts.all = true,
            "--system-cache" => opts.system_cache = true,
            "--compile" => opts.compile = true,
            #[cfg(feature = "unattested-test-manifest")]
            "--allow-unattested-test-manifest" => opts.allow_unattested_test_manifest = true,
            "--json" => opts.json = true,
            "--programs" => {
                let csv = next_val(args, &mut idx, "--programs")?;
                opts.programs.extend(
                    csv.split(',')
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .map(str::to_string),
                );
            }
            "--store" => opts.dir = Some(PathBuf::from(next_val(args, &mut idx, "--store")?)),
            "--cache-dir" => {
                opts.cache_dir = Some(PathBuf::from(next_val(args, &mut idx, "--cache-dir")?))
            }
            "--cpu-profile" => {
                opts.cpu_profile =
                    validate_cpu_profile(&next_val(args, &mut idx, "--cpu-profile")?)?
            }
            "--base-url" => opts.base_url = Some(next_val(args, &mut idx, "--base-url")?),
            "--from" => opts.from = Some(PathBuf::from(next_val(args, &mut idx, "--from")?)),
            "--catalog" => {
                opts.manifest = Some(PathBuf::from(next_val(args, &mut idx, "--catalog")?))
            }
            other if other.starts_with('-') => {
                return Err(format!("unknown option '{other}' for download"));
            }
            name => opts.programs.push(name.to_string()),
        }
        idx += 1;
    }
    if opts.from.is_some() && opts.base_url.is_some() {
        return Err("--from and --base-url cannot be combined".to_string());
    }
    Ok(opts)
}

pub fn cmd_download(args: &[String]) -> u8 {
    let opts = match parse_download_args(args) {
        Ok(o) => o,
        Err(e) => {
            errln!("error: {e}\n{USAGE}");
            return 2;
        }
    };
    if opts.help {
        return output::out_line(USAGE).err().unwrap_or(0);
    }
    let (manifest, is_custom_manifest) = match load_manifest(opts.manifest.as_deref()) {
        Ok(m) => m,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    if opts.programs.is_empty() && !opts.all {
        errln!("Name the programs to download, or --all; the catalog holds:\n");
        let _ = print_catalog_table(&manifest, true);
        return 2;
    }
    run_download(opts, manifest, is_custom_manifest)
}

fn run_download(
    opts: DownloadOpts,
    manifest: wasiverse_catalog::CatalogManifest,
    #[cfg_attr(not(feature = "unattested-test-manifest"), allow(unused_variables))]
    is_custom_manifest: bool,
) -> u8 {
    let csv = opts.programs.join(",");
    let named = (!opts.programs.is_empty()).then_some(csv.as_str());
    let selected = match resolve_selected_programs(&manifest, named, opts.all) {
        Ok(s) => s,
        Err(e) => {
            errln!("error: {e}");
            return 2;
        }
    };
    // A catalog of the caller's own installs no compiled module. In a build made for tests, the
    // switch lets it install into a cache folder of the caller's own.
    #[cfg(feature = "unattested-test-manifest")]
    let allow_cwasm = if is_custom_manifest {
        match custom_manifest_allows_cwasm(
            opts.cache_dir.as_deref(),
            opts.system_cache,
            opts.allow_unattested_test_manifest,
        ) {
            Ok(v) => v,
            Err(e) => {
                errln!("error: {e}");
                return 2;
            }
        }
    } else {
        true
    };
    let store_dir = match resolve_store_dir(opts.dir.as_deref()) {
        Ok(d) => d,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    let cache_cfg = match resolve_cache_config(opts.cache_dir.as_deref(), opts.system_cache) {
        Ok(c) => c,
        Err(e) => {
            errln!("error: {e}");
            return 1;
        }
    };
    let mut pool_cfg = PoolConfig::on_demand();
    pool_cfg.cpu_profile = opts.cpu_profile.clone();
    let store = ArtifactStore::new(store_dir, manifest);
    let wv = match internal::from_parts(store, pool_cfg, cache_cfg) {
        Ok(w) => w,
        Err(e) => {
            errln!("error: engine init failed: {e}");
            return 1;
        }
    };
    // Wasiverse decides whether a download installs compiled modules; a catalog of the
    // caller's own is let in only for a cache folder of its own, as the options checked above.
    #[cfg(feature = "unattested-test-manifest")]
    let wv = {
        let mut wv = wv;
        if is_custom_manifest
            && allow_cwasm
            && let Err(e) = wasiverse::internal::allow_unattested_test_manifest(&mut wv)
        {
            errln!("error: --allow-unattested-test-manifest refused: {e}");
            return 2;
        }
        wv
    };
    execute_downloads(&opts, &selected, &wv)
}

/// Shows how far a download has got, as a percentage on one line, when standard error is a
/// terminal; elsewhere it prints nothing.
pub struct Meter {
    label: String,
    shown: Option<u64>,
    on_terminal: bool,
}

impl Meter {
    pub fn new(label: &str) -> Self {
        Self {
            label: label.to_string(),
            shown: None,
            on_terminal: std::io::stderr().is_terminal(),
        }
    }

    pub fn update(&mut self, done: u64, total: u64) {
        if !self.on_terminal || total == 0 {
            return;
        }
        let pct = done.saturating_mul(100) / total;
        if self.shown != Some(pct) {
            self.shown = Some(pct);
            let _ =
                output::err(format!("\rwasiverse: fetching {} {pct:>3}%", self.label).as_bytes());
        }
    }

    /// Clear the line the meter drew.
    pub fn done(&mut self) {
        if self.shown.take().is_some() {
            let _ = output::err(b"\r\x1b[2K");
        }
    }
}

/// Download one program through wasiverse from `from`, showing a meter on a terminal.
pub fn fetch_program(
    wv: &Wasiverse,
    name: &str,
    from: DownloadFrom<'_>,
) -> Result<Vec<DownloadedFile>, Error> {
    let mut meter = Meter::new(name);
    let result = wv.download_with(&[name], from, &mut |_, done, total| {
        meter.update(done, total)
    });
    meter.done();
    result
}

fn execute_downloads(opts: &DownloadOpts, selected: &[String], wv: &Wasiverse) -> u8 {
    let engine = internal::engine(wv);
    let from = match (opts.from.as_deref(), opts.base_url.as_deref()) {
        (Some(folder), _) => DownloadFrom::Folder(folder),
        (None, Some(url)) => DownloadFrom::Mirror(url),
        (None, None) => DownloadFrom::Release,
    };
    let mut rows = Vec::new();
    for name in selected {
        let verified = match fetch_program(wv, name, from) {
            Ok(v) => v,
            // A failed download names the program in its own words.
            Err(e @ Error::DownloadFailed { .. }) => {
                errln!("error: {e}");
                return 1;
            }
            Err(e) => {
                errln!("error: download '{name}' failed: {e}");
                return 1;
            }
        };
        if opts.compile {
            for vf in &verified {
                if matches!(vf.role.as_str(), "snapshot" | "plain" | "reactor" | "wasm")
                    && let Err(e) = engine.load_or_compile_wasm_file(&vf.path, Some(&vf.sha256))
                {
                    errln!("error: compile '{}' failed: {e}", vf.path.display());
                    return 1;
                }
            }
        }
        if !opts.json
            && let Err(code) = outln!("verified {name}")
        {
            return code;
        }
        rows.push(json!({
            "program": name,
            "files": verified.iter().map(|vf| json!({
                "role": vf.role,
                "path": vf.path,
                "sha256": vf.sha256,
                "size_bytes": vf.size_bytes,
            })).collect::<Vec<_>>(),
        }));
    }
    if opts.json {
        let text = serde_json::to_string_pretty(&json!({ "downloaded": rows })).unwrap_or_default();
        return outln!("{text}").err().unwrap_or(0);
    }
    0
}

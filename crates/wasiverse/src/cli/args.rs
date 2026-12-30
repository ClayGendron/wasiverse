#![forbid(unsafe_code)]
//! Zero-dependency CLI argument helpers, manifest loading, and cache/store resolution.

use std::path::{Path, PathBuf};
use wasiverse::Wasiverse;
use wasiverse::internal::{self, ArtifactStore, CacheConfig, PoolConfig};
use wasiverse_catalog::CatalogManifest;

/// Pop the next argument value for flag `name`, returning an error message if missing.
pub fn next_val(args: &[String], idx: &mut usize, name: &str) -> Result<String, String> {
    *idx += 1;
    args.get(*idx)
        .cloned()
        .ok_or_else(|| format!("missing value for {name}"))
}

/// Validate `--cpu-profile` (`portable` or `native`).
pub fn validate_cpu_profile(val: &str) -> Result<String, String> {
    match val {
        "portable" | "native" => Ok(val.to_string()),
        other => Err(format!(
            "invalid --cpu-profile '{other}' (expected 'portable' or 'native')"
        )),
    }
}

/// Load either the embedded catalog manifest or an explicit local TOML file path.
pub fn load_manifest(path: Option<&Path>) -> Result<(CatalogManifest, bool), String> {
    match path {
        None => CatalogManifest::embedded()
            .map(|m| (m, false))
            .map_err(|e| format!("failed to parse the built-in catalog: {e}")),
        Some(p) => {
            let text = wasiverse_core::platform::read_file_text(p)
                .map_err(|e| format!("cannot read the catalog '{}': {e}", p.display()))?;
            CatalogManifest::from_toml_str(&text)
                .map(|m| (m, true))
                .map_err(|e| format!("invalid catalog '{}': {e}", p.display()))
        }
    }
}

/// Resolve the artifact store directory from `--store`, `$WASIVERSE_STORE`, or OS default.
pub fn resolve_store_dir(explicit: Option<&Path>) -> Result<PathBuf, String> {
    if let Some(p) = explicit {
        return Ok(p.to_path_buf());
    }
    Wasiverse::default_store_folder().map_err(|_| {
        "cannot find the store folder; pass --store or set $WASIVERSE_STORE".to_string()
    })
}

/// Resolve the guarded `CacheConfig` from `--cache-dir` and `--system-cache`.
pub fn resolve_cache_config(
    explicit_cache: Option<&Path>,
    system_cache: bool,
) -> Result<CacheConfig, String> {
    let dir = match (explicit_cache, system_cache) {
        (Some(p), _) => Some(p.to_path_buf()),
        (None, true) => Some(wasiverse::internal::system_cache_folder()),
        (None, false) => Wasiverse::default_cache_folder(),
    };
    Ok(CacheConfig {
        dir,
        allow_system_cache: system_cache,
        ..CacheConfig::default()
    })
}

/// The engine's settings for a command: nothing pooled, compiled for `cpu_profile`.
pub fn pool_config(cpu_profile: &str) -> PoolConfig {
    let mut pool = PoolConfig::on_demand();
    pool.cpu_profile = cpu_profile.to_string();
    pool
}

/// The `Wasiverse` over the store in `store_dir` with the catalog `manifest`.
pub fn open_front_door(
    manifest: CatalogManifest,
    store_dir: PathBuf,
    cache: CacheConfig,
    cpu_profile: &str,
) -> Result<Wasiverse, String> {
    let store = ArtifactStore::new(store_dir, manifest);
    internal::from_parts(store, pool_config(cpu_profile), cache)
        .map_err(|e| format!("engine init failed: {e}"))
}

/// Whether a catalog of the caller's own may put the compiled modules it pins into the cache, by
/// the command's options: only when the switch asks, never into the system cache, and only into a
/// cache folder named outright. The library then checks that folder is none of the defaults.
/// Only a build made for tests has the switch.
#[cfg(feature = "test-switches")]
pub fn custom_manifest_allows_cwasm(
    explicit_cache: Option<&Path>,
    system_cache: bool,
    allow_test_catalog_modules: bool,
) -> Result<bool, String> {
    if !allow_test_catalog_modules {
        return Ok(false);
    }
    if system_cache {
        return Err(
            "--allow-test-catalog-modules cannot be combined with --system-cache".to_string(),
        );
    }
    if explicit_cache.is_none() {
        return Err(
            "--allow-test-catalog-modules requires an explicit non-default --cache-dir".to_string(),
        );
    }
    Ok(true)
}

/// Parse a comma-separated `--programs` list or select all manifest programs when `all` is true.
pub fn resolve_selected_programs(
    manifest: &CatalogManifest,
    programs_csv: Option<&str>,
    all: bool,
) -> Result<Vec<String>, String> {
    if all {
        return Ok(manifest
            .programs_by_tier()
            .into_iter()
            .map(|p| p.name.clone())
            .collect());
    }
    let Some(csv) = programs_csv else {
        return Err("specify --programs <csv> or --all".to_string());
    };
    let mut out = Vec::new();
    for raw in csv.split(',').map(str::trim).filter(|s| !s.is_empty()) {
        let entry = manifest
            .resolve_program(raw)
            .ok_or_else(|| format!("unknown catalog program '{raw}'"))?;
        if !out.contains(&entry.name) {
            out.push(entry.name.clone());
        }
    }
    if out.is_empty() {
        return Err("--programs list must not be empty".to_string());
    }
    Ok(out)
}

/// Format a byte count into a compact human-readable label (e.g. `4.2 MiB`).
pub fn format_bytes(bytes: u64) -> String {
    const KIB: f64 = 1024.0;
    const MIB: f64 = 1024.0 * 1024.0;
    if bytes >= 1024 * 1024 {
        format!("{:.1} MiB", bytes as f64 / MIB)
    } else if bytes >= 1024 {
        format!("{:.1} KiB", bytes as f64 / KIB)
    } else {
        format!("{bytes} B")
    }
}

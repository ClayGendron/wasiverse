#![forbid(unsafe_code)]
//! The store as wasiverse uses it: the default folder, and the engine's compile cache as the
//! place a download puts a program's precompiled module.

use crate::error::Error;
use std::path::{Path, PathBuf};
use wasiverse_core::cache::{ModuleCache, PinnedPrecompiled};
use wasiverse_store::{ArtifactStore, PrecompiledCache, ProgramEntry};

/// The default store: `$WASIVERSE_STORE`, else the platform's folder, with the built-in
/// catalog.
pub fn default_store() -> Result<ArtifactStore, Error> {
    ArtifactStore::embedded_at(default_store_folder()?).map_err(Error::from_store)
}

/// The store's folder when none is named: `$WASIVERSE_STORE`, else the platform's folder.
pub fn default_store_folder() -> Result<PathBuf, Error> {
    wasiverse_core::platform::default_artifacts_dir().ok_or_else(|| {
        Error::from_store(wasiverse_store::Error::Artifact(
            "cannot find the default store folder; set $WASIVERSE_STORE or name a store folder"
                .to_string(),
        ))
    })
}

/// The compiled-module cache's folder when none is named: `$WASIVERSE_CACHE`, else the
/// platform's folder for the user, or `None` where the platform has none.
pub fn default_cache_folder() -> Option<PathBuf> {
    wasiverse_core::platform::default_cache_dir()
}

/// The folder of the cache the machine's users share.
pub fn system_cache_folder() -> PathBuf {
    wasiverse_core::platform::default_system_cache_dir()
}

/// The engine's compile cache, where a download installs a program's precompiled module.
#[cfg_attr(not(feature = "download"), allow(dead_code))]
pub(crate) struct EngineCache<'a>(pub(crate) &'a ModuleCache);

impl PrecompiledCache for EngineCache<'_> {
    fn has_precompiled(&self, wasm_sha256: &str) -> bool {
        self.0.has_cached_for(wasm_sha256)
    }

    fn install_precompiled(
        &self,
        program: &ProgramEntry,
        cpu_profile: &str,
        guest_path: Option<&Path>,
        bytes: Vec<u8>,
    ) -> Result<PathBuf, String> {
        let platform = wasiverse_catalog::current_host_platform();
        let cwasm = program
            .precompiled_for(platform, cpu_profile)
            .ok_or_else(|| {
                format!(
                    "no pinned compiled program for '{}' on '{platform}' ({cpu_profile})",
                    program.name
                )
            })?;
        let guest = program
            .primary_guest_file()
            .ok_or_else(|| format!("the catalog pins no file to run for '{}'", program.name))?;
        let pin = PinnedPrecompiled {
            program: &program.name,
            sha256: &cwasm.sha256,
            asset_name: &cwasm.asset_name,
            program_sha256: &guest.sha256,
            cpu_profile,
            engine_compat_hash: cwasm.engine_compat_hash.as_deref(),
        };
        self.0
            .install_pinned_precompiled(&pin, guest_path, bytes)
            .map_err(|e| e.to_string())
    }
}

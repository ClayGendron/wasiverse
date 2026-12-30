#![deny(unsafe_code)]
//! Zero-Tokio fiber step-machine WebAssembly sandbox engine for wasiverse.
//!
//! It re-exports the `wasmtime` it is built with, for the other parts of wasiverse.
//!
//! This crate is a part of `wasiverse`. It is published only because `wasiverse` depends on it,
//! and it may change in any release. Depend on `wasiverse` instead.

pub use wasiverse_catalog as catalog;
pub use wasiverse_wasi_p1 as wasi_p1;
pub use wasmtime;

pub mod cache;
pub mod config;
pub mod cwd;
pub mod door;
mod ending;
pub mod epoch;
pub mod error;
pub mod expiry;
mod first_writes;
pub mod grants;
pub mod imports;
pub mod limiter;
pub mod platform;
pub mod process;
pub mod session;
pub mod snapshot;
pub mod snapshot_memory;
pub mod step;
// The front door's check of a file before a compile. Public for the front door alone.
#[doc(hidden)]
pub mod wasm_limits;

use crate::cache::{ArbitraryWasmCache, CacheConfig, DEFAULT_ARBITRARY_LRU_BYTES, ModuleCache};
use crate::config::{PoolConfig, RunConfig, SessionConfig};
use crate::door::register_host_door;
use crate::epoch::{EpochTicker, TickerRegistration};
use crate::error::CoreError;
use crate::first_writes::{KnownStart, Writes};
use crate::imports::{validate_imports, wasm_has_start_section};
use crate::process::process;
use crate::session::{SessionMachine, prepare_snapshot};
use crate::snapshot::{Snapshot, SnapshotProvenance};
use crate::step::{HostReply, HostRequest, RunOutput, StepMachine, StoreState, drive_sync};
use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use wasiverse_wasi_p1::register_wasi_p1;
use wasmtime::{Config, Engine, InstancePre, Linker, Module};

#[cfg(feature = "pooling")]
use wasmtime::{Enabled, InstanceAllocationStrategy, PoolingAllocationConfig};

/// The most modules a `SandboxEngine` remembers. One of the caller's own is remembered only while
/// its module is kept, so this is met only by more programs than any catalog has.
const MOST_KNOWN_MODULES: usize = 8192;

/// Shared sandbox engine wrapping one trimmed Wasmtime `Engine`, its `EpochTicker` registration,
/// one shared `Linker` (all 46 WASI preview1 functions + universal Host Door), a guarded
/// file-backed `.cwasm` `ModuleCache`, and a process-private in-memory `ArbitraryWasmCache`.
pub struct SandboxEngine {
    engine: Arc<Engine>,
    ticker_reg: Arc<TickerRegistration>,
    ticker: EpochTicker,
    linker: Arc<Linker<StoreState>>,
    pool_config: PoolConfig,
    module_cache: ModuleCache,
    arbitrary_cache: ArbitraryWasmCache,
    /// Taken alone, or by the cache of the caller's own files while it holds itself.
    known_modules: Arc<Mutex<KnownModules>>,
}

/// A module linked and ready to start, and whether it is proven to have no `start` section. The
/// instance of one so proven costs its program no fuel, so the proof goes with it, and what a
/// program uses does not depend on what the engine still remembers.
pub struct Prelinked {
    pre: InstancePre<StoreState>,
    is_start_free: bool,
}

/// What the engine remembers of the module, if anything, says whether it has a `start` section.
impl From<InstancePre<StoreState>> for Prelinked {
    fn from(pre: InstancePre<StoreState>) -> Self {
        Self {
            pre,
            is_start_free: false,
        }
    }
}

/// A module that was loaded: whether it is proven to have no `start` section, and what its
/// starts write first.
struct KnownModule {
    module: Module,
    /// A number no other module has, or had, in this process.
    number: u64,
    is_start_free: bool,
    writes: Writes,
    used: u64,
}

/// The error of the granted folder `path` that failed at `step` of its opening. A process with as
/// many files open as it may is no fault of the grant's, and passes once some are closed.
fn unopened_grant(step: &str, path: &Path, e: &wasi_p1::FsError) -> CoreError {
    let failed = format!("failed {step} host grant '{}'", path.display());
    match e.errno {
        wasi_p1::Errno::Mfile | wasi_p1::Errno::Nfile => {
            CoreError::Io(platform::out_of_files(failed))
        }
        _ => CoreError::InvalidGrant(format!("{failed}: {e}")),
    }
}

/// The modules that were loaded, by the address of their code, which is a module's own for as
/// long as it is held here.
#[derive(Default)]
struct KnownModules {
    by_address: HashMap<usize, KnownModule>,
    uses: u64,
}

impl KnownModules {
    fn address(module: &Module) -> usize {
        module.image_range().start as usize
    }

    fn record(&mut self, module: &Module, is_start_free: bool) {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        self.uses += 1;
        let used = self.uses;
        if let Some(known) = self.by_address.get_mut(&Self::address(module)) {
            known.is_start_free |= is_start_free;
            known.used = used;
            return;
        }
        if self.by_address.len() >= MOST_KNOWN_MODULES {
            let oldest = self.by_address.iter().min_by_key(|(_, known)| known.used);
            if let Some(oldest) = oldest.map(|(address, _)| *address) {
                self.by_address.remove(&oldest);
            }
        }
        self.by_address.insert(
            Self::address(module),
            KnownModule {
                module: module.clone(),
                number: NEXT.fetch_add(1, Ordering::Relaxed),
                is_start_free,
                writes: Writes::default(),
                used,
            },
        );
    }

    fn start_of(&mut self, module: &Module) -> Option<KnownStart> {
        self.uses += 1;
        let known = self.by_address.get_mut(&Self::address(module))?;
        known.used = self.uses;
        Module::same(&known.module, module).then(|| KnownStart {
            is_start_free: known.is_start_free,
            starts_as: known.is_start_free.then_some(known.number),
            writes: Some(known.writes.clone()),
        })
    }

    fn forget(&mut self, module: &Module) {
        let address = Self::address(module);
        if (self.by_address.get(&address)).is_some_and(|known| Module::same(&known.module, module))
        {
            self.by_address.remove(&address);
        }
    }
}

impl SandboxEngine {
    /// Construct a new `SandboxEngine` with default `EpochTicker` and guarded module cache.
    pub fn new(pool_config: PoolConfig, cache_config: CacheConfig) -> Result<Self, CoreError> {
        Self::with_ticker(pool_config, cache_config, EpochTicker::default())
    }

    /// Construct a `SandboxEngine` attached to an existing shared (or manual test) `EpochTicker`.
    pub fn with_ticker(
        pool_config: PoolConfig,
        cache_config: CacheConfig,
        ticker: EpochTicker,
    ) -> Result<Self, CoreError> {
        process().mark_or_check_engine_pid()?;

        if pool_config.async_stack_size <= pool_config.max_wasm_stack {
            return Err(CoreError::EngineConfig(format!(
                "async_stack_size ({}) must be strictly greater than max_wasm_stack ({})",
                pool_config.async_stack_size, pool_config.max_wasm_stack
            )));
        }
        if pool_config.max_memory_size > config::MAX_MEMORY_BYTES {
            return Err(CoreError::EngineConfig(format!(
                "max_memory_size ({}) is over WebAssembly's 32-bit limit ({})",
                pool_config.max_memory_size,
                config::MAX_MEMORY_BYTES
            )));
        }

        let engine = Arc::new(new_engine(&pool_config)?);
        process().record_trap_handlers();
        let ticker_reg = Arc::new(ticker.register(Arc::clone(&engine)));

        let mut linker = Linker::<StoreState>::new(&engine);
        register_wasi_p1(&mut linker)
            .map_err(|e| CoreError::Wasmtime(format!("failed registering WASI p1: {e:#}")))?;
        register_host_door(&mut linker)
            .map_err(|e| CoreError::Wasmtime(format!("failed registering the host call: {e:#}")))?;

        let module_cache =
            ModuleCache::new(&engine, pool_config.cpu_profile.clone(), cache_config)?;
        let known_modules = Arc::default();
        let arbitrary_cache =
            ArbitraryWasmCache::new(DEFAULT_ARBITRARY_LRU_BYTES, Arc::clone(&known_modules));

        Ok(Self {
            engine,
            ticker_reg,
            ticker,
            linker: Arc::new(linker),
            pool_config,
            module_cache,
            arbitrary_cache,
            known_modules,
        })
    }

    /// Remember `module`. `has_start` is false only when it is proven to have no `start` section.
    fn record_module(&self, module: &Module, has_start: bool) {
        if let Ok(mut known) = self.known_modules.lock() {
            known.record(module, !has_start);
        }
    }

    /// What is known of a module as it starts. One that is neither proven nor remembered may have
    /// a `start` section.
    fn known_start(&self, linked: &Prelinked) -> KnownStart {
        let mut known = self
            .known_modules
            .lock()
            .ok()
            .and_then(|mut known| known.start_of(linked.pre.module()))
            .unwrap_or_default();
        known.is_start_free |= linked.is_start_free;
        known
    }

    pub fn engine(&self) -> &Arc<Engine> {
        &self.engine
    }

    pub fn ticker(&self) -> &EpochTicker {
        &self.ticker
    }

    pub fn pool_config(&self) -> &PoolConfig {
        &self.pool_config
    }

    pub fn module_cache(&self) -> &ModuleCache {
        &self.module_cache
    }

    /// Load a module from the guarded cache or compile from `.wasm` bytes.
    pub fn load_or_compile_wasm(
        &self,
        wasm_bytes: &[u8],
        expected_sha256: Option<&str>,
    ) -> Result<(Module, String), CoreError> {
        process().check_not_forked()?;
        let (module, hash) =
            self.module_cache
                .load_or_compile_wasm(&self.engine, wasm_bytes, expected_sha256)?;
        self.record_module(&module, wasm_has_start_section(wasm_bytes));
        Ok((module, hash))
    }

    /// Load a module from a `.wasm` file on disk using the guarded cache. When the file is about
    /// to be compiled, and only then, `limits` is asked for the limits to hold it to first, by
    /// [`wasm_limits::check_wasm_limits`].
    pub fn load_or_compile_wasm_file(
        &self,
        wasm_path: &Path,
        expected_sha256: Option<&str>,
        limits: impl FnOnce() -> Option<wasm_limits::WasmLimits>,
    ) -> Result<(Module, String), CoreError> {
        process().check_not_forked()?;
        let (module, hash, has_start) = self
            .module_cache
            .load_or_compile_wasm_file_with_start_info(
                &self.engine,
                wasm_path,
                expected_sha256,
                limits,
            )?;
        self.record_module(&module, has_start);
        Ok((module, hash))
    }

    /// Validate imports against the two-channel sandbox wall and eagerly pre-link `module`.
    pub fn prepare_module(
        &self,
        module: &Module,
        allow_host_call: bool,
    ) -> Result<InstancePre<StoreState>, CoreError> {
        process().check_not_forked()?;
        validate_imports(module, allow_host_call)?;
        self.linker
            .instantiate_pre(module)
            .map_err(|e| CoreError::Wasmtime(format!("instantiate_pre failed: {e:#}")))
    }

    /// Start a suspendable `StepMachine` on a pre-linked module.
    pub fn start_step_machine(
        &self,
        pre: impl Into<Prelinked>,
        config: RunConfig,
    ) -> Result<StepMachine, CoreError> {
        process().check_not_forked()?;
        let linked = pre.into();
        let known = self.known_start(&linked);
        StepMachine::start(
            Arc::clone(&self.engine),
            linked.pre,
            self.ticker.clone(),
            Arc::clone(&self.ticker_reg),
            self.pool_config.table_elements as usize,
            known,
            config,
        )
    }

    /// Execute a pre-linked module synchronously on the caller's thread.
    pub fn run_sync<F>(
        &self,
        pre: impl Into<Prelinked>,
        config: RunConfig,
        handler: F,
    ) -> Result<RunOutput, CoreError>
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        let mut machine = self.start_step_machine(pre, config)?;
        drive_sync(&mut machine, handler)
    }

    /// Compile and pre-link a WebAssembly file of the caller's own through the process-private
    /// in-memory LRU cache (never persisted to disk `.cwasm`), enforcing strict import validation.
    /// The file is trusted to compile. Nothing here stops the compile: not a deadline, a memory
    /// limit, or a cancel. A file not compiled yet is first held to `limits`, when they are
    /// given, by [`wasm_limits::check_wasm_limits`]. One compiled before is not checked again.
    pub fn prepare_arbitrary_wasm(
        &self,
        wasm_bytes: &[u8],
        allow_host_call: bool,
        limits: Option<&wasm_limits::WasmLimits>,
    ) -> Result<Prelinked, CoreError> {
        process().check_not_forked()?;
        let own = self
            .arbitrary_cache
            .compile_or_get(&self.engine, wasm_bytes, limits)?;
        Ok(Prelinked {
            pre: self.prepare_module(&own.module, allow_host_call)?,
            is_start_free: !own.may_have_start,
        })
    }

    /// Compile and run a WebAssembly file of the caller's own, as
    /// [`SandboxEngine::prepare_arbitrary_wasm`] compiles it, held to the default
    /// [`wasm_limits::WasmLimits`]: trusted to compile, then run under every limit of `config`.
    pub fn run_wasm<F>(
        &self,
        wasm_bytes: &[u8],
        config: RunConfig,
        handler: F,
    ) -> Result<RunOutput, CoreError>
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        let limits = wasm_limits::WasmLimits::default();
        let pre =
            self.prepare_arbitrary_wasm(wasm_bytes, config.host_door_enabled, Some(&limits))?;
        self.run_sync(pre, config, handler)
    }

    /// Open a persistent `SessionMachine` on a pre-linked reactor module.
    pub fn open_session<F>(
        &self,
        pre: impl Into<Prelinked>,
        config: SessionConfig,
        handler: F,
    ) -> Result<SessionMachine, CoreError>
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        process().check_not_forked()?;
        let linked = pre.into();
        let known = self.known_start(&linked);
        SessionMachine::open(
            Arc::clone(&self.engine),
            linked.pre,
            self.ticker.clone(),
            Arc::clone(&self.ticker_reg),
            self.pool_config.table_elements as usize,
            known,
            config,
            handler,
        )
    }

    /// Run a reactor module's `prepare` export once and return a captured `Snapshot`.
    pub fn prepare_snapshot<F>(
        &self,
        pre: impl Into<Prelinked>,
        config: SessionConfig,
        prelude_code: &str,
        provenance: SnapshotProvenance,
        handler: F,
    ) -> Result<Snapshot, CoreError>
    where
        F: FnMut(u64, HostRequest) -> HostReply,
    {
        process().check_not_forked()?;
        let linked = pre.into();
        let known = self.known_start(&linked);
        prepare_snapshot(
            Arc::clone(&self.engine),
            linked.pre,
            self.ticker.clone(),
            Arc::clone(&self.ticker_reg),
            self.pool_config.table_elements as usize,
            known.is_start_free,
            config,
            prelude_code,
            provenance,
            handler,
        )
    }

    /// Judge host directory grants against all protected directories (including active caches,
    /// artifacts, and snapshot directories), open capability-restricted `HostDirFs` mounts, verify
    /// every opened directory handle matches its judged OS file identity, and return
    /// `(mounts, ActiveGrantGuard)` to attach to a `StepMachine` or `SessionMachine`.
    #[cfg(feature = "os-fs")]
    pub fn prepare_host_grants(
        &self,
        grants: &[config::HostGrant],
        ctx: &grants::GrantJudgeContext,
    ) -> Result<(Vec<wasi_p1::MountSpec>, grants::ActiveGrantGuard), CoreError> {
        let mut effective_ctx = ctx.clone();
        if effective_ctx.explicit_cache_dir.is_none() {
            effective_ctx.explicit_cache_dir = self.module_cache.cache_dir().map(Path::to_path_buf);
        }
        let (guard, judged) = grants::judge_host_grants_with_identities(grants, &effective_ctx)?;
        let mut mounts = Vec::with_capacity(grants.len());
        for (g, judged_grant) in grants.iter().zip(judged.iter()) {
            let mut dir_fs = wasi_p1::HostDirFs::open_ambient(&g.host_path, g.writable)
                .map_err(|e| unopened_grant("opening", &g.host_path, &e))?;
            let (opened_dev, opened_ino) = dir_fs
                .root_identity()
                .map_err(|e| unopened_grant("verifying opened", &g.host_path, &e))?;
            if opened_dev != judged_grant.id.device || opened_ino != judged_grant.id.inode {
                return Err(CoreError::InvalidGrant(format!(
                    "host grant '{}' changed between validation and open",
                    g.host_path.display()
                )));
            }
            if let Some(prefix) = &judged_grant.hides {
                dir_fs = dir_fs.hiding(prefix);
            }
            if g.guest_path == "/" && g.writable {
                use wasi_p1::HandleFs;
                let _ = dir_fs.mkdir("tmp");
            }
            mounts.push(wasi_p1::MountSpec::new(
                g.guest_path.clone(),
                g.writable,
                wasi_p1::MountBackend::Inline(dir_fs.into_arc()),
            ));
        }
        Ok((mounts, guard))
    }

    /// Precompile a `.wasm` module for an explicit Wasmtime target triple (such as
    /// `"x86_64-unknown-linux-gnu"` or `"aarch64-apple-darwin"`) using baseline portable ISA
    /// flags matching `pool_config`. Nothing stops this compile, and the bytes are not held to
    /// any limit here, so a caller with a file it does not trust first checks it with
    /// [`wasm_limits::check_wasm_limits`].
    pub fn precompile_for_target(
        pool_config: &PoolConfig,
        target_triple: &str,
        wasm_bytes: &[u8],
    ) -> Result<Vec<u8>, CoreError> {
        #[cfg(feature = "cranelift")]
        {
            let cfg = build_wasmtime_config(
                pool_config,
                Some(target_triple),
                FEWEST_MEMORIES_FOR_EACH_INSTANCE,
            )?;
            let engine = Engine::new(&cfg).map_err(|e| {
                CoreError::EngineConfig(format!(
                    "Wasmtime Engine::new for target '{target_triple}' failed: {e:#}"
                ))
            })?;
            engine.precompile_module(wasm_bytes).map_err(|e| {
                let what = format!("precompile_module for target '{target_triple}' failed");
                error::not_compiled(&what, wasm_bytes, &e)
            })
        }
        #[cfg(not(feature = "cranelift"))]
        {
            let _ = (pool_config, target_triple, wasm_bytes);
            Err(CoreError::EngineConfig(
                "cranelift feature is disabled; precompilation is unavailable".to_string(),
            ))
        }
    }

    /// Compute the 16-hex-char engine compatibility hash for `pool_config` and `target_triple`.
    pub fn engine_compat_hash_for_target(
        pool_config: &PoolConfig,
        target_triple: &str,
    ) -> Result<String, CoreError> {
        #[cfg(feature = "cranelift")]
        {
            let cfg = build_wasmtime_config(
                pool_config,
                Some(target_triple),
                FEWEST_MEMORIES_FOR_EACH_INSTANCE,
            )?;
            let engine = Engine::new(&cfg).map_err(|e| {
                CoreError::EngineConfig(format!(
                    "Wasmtime Engine::new for target '{target_triple}' failed: {e:#}"
                ))
            })?;
            cache::engine_compat_hash(&engine)
        }
        #[cfg(not(feature = "cranelift"))]
        {
            let _ = (pool_config, target_triple);
            Err(CoreError::EngineConfig(
                "cranelift feature is disabled; precompilation is unavailable".to_string(),
            ))
        }
    }
}

/// Return the canonical Wasmtime target triple for the compiled host architecture/OS.
pub fn host_target_triple() -> Option<&'static str> {
    if cfg!(all(target_os = "linux", target_arch = "x86_64")) {
        Some("x86_64-unknown-linux-gnu")
    } else if cfg!(all(target_os = "linux", target_arch = "aarch64")) {
        Some("aarch64-unknown-linux-gnu")
    } else if cfg!(all(target_os = "macos", target_arch = "x86_64")) {
        Some("x86_64-apple-darwin")
    } else if cfg!(all(target_os = "macos", target_arch = "aarch64")) {
        Some("aarch64-apple-darwin")
    } else if cfg!(all(target_os = "windows", target_arch = "x86_64")) {
        Some("x86_64-pc-windows-msvc")
    } else if cfg!(all(target_os = "windows", target_arch = "aarch64")) {
        Some("aarch64-pc-windows-msvc")
    } else if cfg!(all(target_os = "android", target_arch = "aarch64")) {
        Some("aarch64-linux-android")
    } else if cfg!(all(target_os = "android", target_arch = "x86_64")) {
        Some("x86_64-linux-android")
    } else {
        None
    }
}

/// How many memories a pool has for each instance. A memory that last held the same module is
/// the quickest to start, and one that held another has to be mapped anew, so a pool that runs
/// many small files of the caller's own is faster with more memories than runs. Each may keep
/// `linear_memory_keep_resident` bytes for as long as the pool is there.
const MEMORIES_FOR_EACH_INSTANCE: u32 = 8;

/// The same on a system that has no room for the addresses of so many. A memory takes 4 GiB of
/// them, and some 64-bit Arm systems give a process 512 GiB in all.
const FEWEST_MEMORIES_FOR_EACH_INSTANCE: u32 = 2;

/// How much of each program's stack is cleared by hand after a run, and kept. What a run used
/// below it is given back to the system, for which every processor at work on this process is
/// interrupted.
#[cfg(any(feature = "pooling", target_os = "linux"))]
const STACK_KEPT: usize = 64 * 1024;

/// The engine that runs programs here.
fn new_engine(pool_config: &PoolConfig) -> Result<Engine, CoreError> {
    let failed =
        |e: wasmtime::Error| CoreError::EngineConfig(format!("Wasmtime Engine::new failed: {e:#}"));
    let made = Engine::new(&build_wasmtime_config(
        pool_config,
        None,
        MEMORIES_FOR_EACH_INSTANCE,
    )?);
    if made.is_ok() || !pool_config.enabled {
        return made.map_err(failed);
    }
    let fewer = build_wasmtime_config(pool_config, None, FEWEST_MEMORIES_FOR_EACH_INSTANCE)?;
    Engine::new(&fewer).map_err(failed)
}

fn build_wasmtime_config(
    pool_config: &PoolConfig,
    explicit_target: Option<&str>,
    memories_for_each_instance: u32,
) -> Result<Config, CoreError> {
    let mut cfg = Config::new();
    cfg.consume_fuel(true);
    cfg.epoch_interruption(true);
    cfg.wasm_exceptions(true);
    cfg.wasm_simd(true);
    cfg.wasm_gc(false);
    cfg.macos_use_mach_ports(false);
    cfg.async_stack_zeroing(true);
    cfg.async_stack_size(pool_config.async_stack_size);
    cfg.max_wasm_stack(pool_config.max_wasm_stack);
    cfg.memory_init_cow(true);
    cfg.memory_guaranteed_dense_image_size(pool_config.memory_guaranteed_dense_image_size);
    #[cfg(feature = "cranelift")]
    if pool_config.canonicalize_nans {
        cfg.cranelift_nan_canonicalization(true);
    }

    if let Some(triple) = explicit_target {
        cfg.target(triple).map_err(|e| {
            CoreError::EngineConfig(format!("invalid Wasmtime target '{triple}': {e:#}"))
        })?;
    } else if pool_config.cpu_profile == "portable"
        && let Some(triple) = host_target_triple()
    {
        cfg.target(triple).map_err(|e| {
            CoreError::EngineConfig(format!("failed setting portable target '{triple}': {e:#}"))
        })?;
    }

    // Cross-compilation engines never instantiate locally; skip pooling allocation setup for them.
    #[cfg(feature = "pooling")]
    if explicit_target.is_none() && pool_config.enabled {
        let n = pool_config.total_core_instances.max(1);
        let memories = n.saturating_mul(memories_for_each_instance);
        let mut pool = PoolingAllocationConfig::new();
        pool.total_core_instances(n)
            .total_memories(memories)
            // Each may keep what its last run left, so that the next of the same module is quick.
            .max_unused_warm_slots(memories)
            .total_tables(n)
            .total_gc_heaps(n)
            .total_stacks(n.saturating_mul(2))
            .table_elements(pool_config.table_elements as usize)
            .max_core_instance_size(pool_config.max_core_instance_size)
            .max_memory_size(pool_config.max_memory_size)
            .async_stack_keep_resident(STACK_KEPT)
            .linear_memory_keep_resident(pool_config.linear_memory_keep_resident)
            // Of a table, only the few pages a run wrote are cleared, and none is given back.
            .table_keep_resident(pool_config.table_elements as usize * size_of::<usize>())
            .decommit_batch_size(1)
            .pagemap_scan(Enabled::Auto);
        cfg.allocation_strategy(InstanceAllocationStrategy::Pooling(pool));
    }
    #[cfg(not(feature = "pooling"))]
    let _ = memories_for_each_instance;

    // A pool has its stacks. Without one, a stack is used again once it is cleared.
    #[cfg(target_os = "linux")]
    if let Some(stacks) = platform::used_again_stacks(STACK_KEPT) {
        cfg.with_host_stack(stacks);
    }

    Ok(cfg)
}

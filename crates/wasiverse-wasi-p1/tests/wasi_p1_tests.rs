#![forbid(unsafe_code)]
//! Integration tests executing inline WAT modules against all 46 WASI preview1 syscalls.

use std::collections::BTreeMap;
use std::future::Future;
use std::io::Write;
use std::pin::Pin;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll, Waker};
use wasiverse_wasi_p1::types::{clockid, eventtype, fdflags, oflags, rights, whence};
use wasiverse_wasi_p1::{
    ALL_WASI_P1_FUNCTIONS, AccessMode, ClockMode, Determinism, DirEntry, DirPage, Errno,
    FIXED_REALTIME_START_NS, FdFlags, FileStat, FileType, FsError, FsHandle, FsReply, FsRequest,
    HandleFs, MAX_IOVECS, MemFs, MountBackend, MountSpec, OpenFlags, OpenedHandle, OutputKeep,
    OutputStream, PREAD_CHUNK_BYTES, PathFsAdapter, RandomMode, SimplePathFs, StagedByteBudget,
    WasiConfig, WasiExit, WasiHostAccess, WasiHostReply, WasiHostRequest, WasiState, WriteTarget,
    ZipFs, register_wasi_p1,
};
use wasmtime::{Config, Engine, Linker, Module, Store};
use zip::CompressionMethod;
use zip::write::SimpleFileOptions;

#[cfg(feature = "os-fs")]
use wasiverse_wasi_p1::{HostDirFs, TimeSpec};

struct PendingSlot {
    request: Option<WasiHostRequest>,
    reply: Option<WasiHostReply>,
}

struct YieldFuture {
    slot: Arc<Mutex<PendingSlot>>,
    req: Option<WasiHostRequest>,
}

impl Future for YieldFuture {
    type Output = WasiHostReply;

    fn poll(self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<Self::Output> {
        let this = self.get_mut();
        if let Some(req) = this.req.take() {
            this.slot.lock().unwrap().request = Some(req);
            return Poll::Pending;
        }
        if let Some(reply) = this.slot.lock().unwrap().reply.take() {
            return Poll::Ready(reply);
        }
        Poll::Pending
    }
}

struct TestStoreData {
    wasi: WasiState,
    slot: Arc<Mutex<PendingSlot>>,
    /// The reading of the interrupt that finds the run interrupted, counted from one; zero for
    /// a run nothing interrupts.
    interrupt_at: usize,
    interrupt_readings: AtomicUsize,
}

impl WasiHostAccess for TestStoreData {
    fn wasi(&self) -> &WasiState {
        &self.wasi
    }

    fn wasi_mut(&mut self) -> &mut WasiState {
        &mut self.wasi
    }

    fn yield_host(
        &self,
        req: WasiHostRequest,
    ) -> Pin<Box<dyn Future<Output = WasiHostReply> + Send>> {
        Box::pin(YieldFuture {
            slot: Arc::clone(&self.slot),
            req: Some(req),
        })
    }

    fn check_interrupted(&self) -> wasmtime::Result<()> {
        let reading = self.interrupt_readings.fetch_add(1, Ordering::SeqCst) + 1;
        if self.interrupt_at != 0 && reading >= self.interrupt_at {
            return Err(wasmtime::Error::msg("the run was interrupted"));
        }
        Ok(())
    }
}

fn test_engine() -> Engine {
    Engine::default()
}

fn run_wat_with_host<F>(
    wat_src: &str,
    config: WasiConfig,
    host_handler: F,
) -> (Result<(), wasmtime::Error>, WasiState, Vec<u8>)
where
    F: FnMut(WasiHostRequest) -> WasiHostReply,
{
    run_wat_interrupted(wat_src, config, 0, host_handler)
}

/// Run a module whose run is found interrupted at the reading `interrupt_at`, or never at zero.
fn run_wat_interrupted<F>(
    wat_src: &str,
    config: WasiConfig,
    interrupt_at: usize,
    mut host_handler: F,
) -> (Result<(), wasmtime::Error>, WasiState, Vec<u8>)
where
    F: FnMut(WasiHostRequest) -> WasiHostReply,
{
    let engine = test_engine();
    let wasm = wat::parse_str(wat_src).expect("valid WAT");
    let module = Module::new(&engine, &wasm).expect("valid module");
    let mut linker: Linker<TestStoreData> = Linker::new(&engine);
    register_wasi_p1(&mut linker).expect("register all 46 WASI functions");

    let slot = Arc::new(Mutex::new(PendingSlot {
        request: None,
        reply: None,
    }));
    let wasi = WasiState::new(config).expect("valid WasiConfig");
    let mut store = Store::new(
        &engine,
        TestStoreData {
            wasi,
            slot: Arc::clone(&slot),
            interrupt_at,
            interrupt_readings: AtomicUsize::new(0),
        },
    );

    let waker = Waker::noop();
    let mut cx = Context::from_waker(waker);

    let instance = {
        let mut fut = Box::pin(linker.instantiate_async(&mut store, &module));
        match fut.as_mut().poll(&mut cx) {
            Poll::Ready(Ok(inst)) => inst,
            Poll::Ready(Err(e)) => panic!("instantiate failed: {e}"),
            Poll::Pending => panic!("instantiate unexpectedly yielded"),
        }
    };

    let start = instance
        .get_typed_func::<(), ()>(&mut store, "_start")
        .expect("_start export");

    let run_result = {
        let mut fut = Box::pin(start.call_async(&mut store, ()));
        loop {
            match fut.as_mut().poll(&mut cx) {
                Poll::Ready(res) => break res,
                Poll::Pending => {
                    let req = slot
                        .lock()
                        .unwrap()
                        .request
                        .take()
                        .expect("suspended fiber must leave a WasiHostRequest");
                    let reply = host_handler(req);
                    slot.lock().unwrap().reply = Some(reply);
                }
            }
        }
    };

    let mem_snapshot = instance
        .get_memory(&mut store, "memory")
        .map(|m| m.data(&store).to_vec())
        .unwrap_or_default();

    let data = store.into_data();
    (run_result, data.wasi, mem_snapshot)
}

fn run_wat(wat_src: &str, config: WasiConfig) -> (Result<(), wasmtime::Error>, WasiState, Vec<u8>) {
    run_wat_with_host(wat_src, config, |req| {
        panic!("unexpected host yield: {req:?}")
    })
}

fn read_u32_le(mem: &[u8], off: usize) -> u32 {
    u32::from_le_bytes(mem[off..off + 4].try_into().unwrap())
}

fn read_u64_le(mem: &[u8], off: usize) -> u64 {
    u64::from_le_bytes(mem[off..off + 8].try_into().unwrap())
}

// ---------------------------------------------------------------------------
// 1. All 46 WASI preview1 functions registered with exact signatures
// ---------------------------------------------------------------------------

#[test]
fn all_46_wasi_p1_functions_registered_and_callable() {
    let mut unique = std::collections::BTreeSet::new();
    for name in ALL_WASI_P1_FUNCTIONS {
        assert!(unique.insert(name), "duplicate function name {name}");
    }
    assert_eq!(unique.len(), 46);

    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "args_get" (func $args_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "args_sizes_get" (func $args_sizes_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "clock_res_get" (func $clock_res_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "clock_time_get" (func $clock_time_get (param i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "environ_get" (func $environ_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "environ_sizes_get" (func $environ_sizes_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_advise" (func $fd_advise (param i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_allocate" (func $fd_allocate (param i32 i64 i64) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_datasync" (func $fd_datasync (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_fdstat_get" (func $fd_fdstat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_fdstat_set_flags" (func $fd_fdstat_set_flags (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_fdstat_set_rights" (func $fd_fdstat_set_rights (param i32 i64 i64) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_get" (func $fd_filestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_set_size" (func $fd_filestat_set_size (param i32 i64) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_set_times" (func $fd_filestat_set_times (param i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pread" (func $fd_pread (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_prestat_dir_name" (func $fd_prestat_dir_name (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_prestat_get" (func $fd_prestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pwrite" (func $fd_pwrite (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_readdir" (func $fd_readdir (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_renumber" (func $fd_renumber (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_seek" (func $fd_seek (param i32 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_sync" (func $fd_sync (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_tell" (func $fd_tell (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_create_directory" (func $path_create_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $path_filestat_get (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_set_times" (func $path_filestat_set_times (param i32 i32 i32 i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_link" (func $path_link (param i32 i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_readlink" (func $path_readlink (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_remove_directory" (func $path_remove_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_rename" (func $path_rename (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_symlink" (func $path_symlink (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_unlink_file" (func $path_unlink_file (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "poll_oneoff" (func $poll_oneoff (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
      (import "wasi_snapshot_preview1" "proc_raise" (func $proc_raise (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "random_get" (func $random_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "sched_yield" (func $sched_yield (result i32)))
      (import "wasi_snapshot_preview1" "sock_accept" (func $sock_accept (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "sock_recv" (func $sock_recv (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "sock_send" (func $sock_send (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "sock_shutdown" (func $sock_shutdown (param i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (i32.store (i32.const 0) (call $sched_yield))
        (i32.store (i32.const 4) (call $proc_raise (i32.const 9)))
        (i32.store (i32.const 8) (call $sock_accept (i32.const 0) (i32.const 0) (i32.const 64)))
        (i32.store (i32.const 12) (call $sock_accept (i32.const 99) (i32.const 0) (i32.const 64)))
        (i32.store (i32.const 16) (call $sock_recv (i32.const 0) (i32.const 0) (i32.const 0) (i32.const 0) (i32.const 64) (i32.const 68)))
        (i32.store (i32.const 20) (call $sock_send (i32.const 99) (i32.const 0) (i32.const 0) (i32.const 0) (i32.const 64)))
        (i32.store (i32.const 24) (call $sock_shutdown (i32.const 0) (i32.const 1)))
      )
    )
    "#;

    let (res, _state, mem) = run_wat(wat, WasiConfig::default());
    res.expect("_start succeeds");
    assert_eq!(read_u32_le(&mem, 0), Errno::Success.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 4), Errno::NotSup.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 8), Errno::NotSup.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 12), Errno::Badf.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 16), Errno::NotSup.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 20), Errno::Badf.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 24), Errno::NotSup.as_u16() as u32);
}

// ---------------------------------------------------------------------------
// 2. args and sorted environ
// ---------------------------------------------------------------------------

#[test]
fn args_and_sorted_environ_roundtrip() {
    let mut env = BTreeMap::new();
    env.insert("Z_KEY".to_string(), "last".to_string());
    env.insert("A_KEY".to_string(), "first".to_string());
    env.insert("M_KEY".to_string(), "mid".to_string());

    let cfg = WasiConfig {
        args: vec!["prog".into(), "alpha".into(), "beta".into()],
        env,
        ..WasiConfig::default()
    };

    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "args_sizes_get" (func $args_sizes_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "args_get" (func $args_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "environ_sizes_get" (func $environ_sizes_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "environ_get" (func $environ_get (param i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (drop (call $args_sizes_get (i32.const 0) (i32.const 4)))
        (drop (call $args_get (i32.const 64) (i32.const 128)))
        (drop (call $environ_sizes_get (i32.const 8) (i32.const 12)))
        (drop (call $environ_get (i32.const 256) (i32.const 320)))
      )
    )
    "#;

    let (res, _state, mem) = run_wat(wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 3);
    let argv_buf_size = read_u32_le(&mem, 4) as usize;
    assert_eq!(&mem[128..128 + argv_buf_size], b"prog\0alpha\0beta\0");
    assert_eq!(read_u32_le(&mem, 8), 3);
    let env_buf_size = read_u32_le(&mem, 12) as usize;
    assert_eq!(
        &mem[320..320 + env_buf_size],
        b"A_KEY=first\0M_KEY=mid\0Z_KEY=last\0"
    );
}

// ---------------------------------------------------------------------------
// 3. Clocks and random (Virtual, Seeded, YieldToHost)
// ---------------------------------------------------------------------------

#[test]
fn clocks_and_random_virtual_seeded_and_yield_to_host() {
    let seed = [0x42u8; 32];
    let det_cfg = WasiConfig {
        determinism: Determinism {
            random: RandomMode::Seeded(seed),
            clocks: ClockMode::Virtual {
                realtime_start_ns: 1_000_000,
                monotonic_start_ns: 500,
                tick_per_call_ns: 100,
                advance_on_poll_sleep: true,
            },
            sort_readdir: true,
            normalize_filestat: true,
        },
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "clock_res_get" (func $clock_res_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "clock_time_get" (func $clock_time_get (param i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "random_get" (func $random_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "poll_oneoff" (func $poll_oneoff (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (i32.store (i32.const 0) (call $clock_res_get (i32.const {real}) (i32.const 16)))
        (i32.store (i32.const 4) (call $clock_res_get (i32.const 99) (i32.const 16)))
        (drop (call $clock_time_get (i32.const {real}) (i64.const 0) (i32.const 24)))
        (drop (call $clock_time_get (i32.const {mono}) (i64.const 0) (i32.const 32)))
        ;; Sleep 5000ns relative via poll_oneoff (sub at 128, out at 256, nevents at 320)
        (i64.store (i32.const 128) (i64.const 77))
        (i32.store8 (i32.const 136) (i32.const {ev_clock}))
        (i32.store (i32.const 144) (i32.const {mono}))
        (i64.store (i32.const 152) (i64.const 5000))
        (i64.store (i32.const 160) (i64.const 0))
        (i32.store16 (i32.const 168) (i32.const 0))
        (drop (call $poll_oneoff (i32.const 128) (i32.const 256) (i32.const 1) (i32.const 320)))
        ;; Read monotonic after virtual sleep (500 + 100 + 5000 = 5600)
        (drop (call $clock_time_get (i32.const {mono}) (i64.const 0) (i32.const 40)))
        ;; Random 16 bytes at 64
        (drop (call $random_get (i32.const 64) (i32.const 16)))
      )
    )
    "#,
        real = clockid::REALTIME,
        mono = clockid::MONOTONIC,
        ev_clock = eventtype::CLOCK,
    );

    let (res1, _, mem1) = run_wat(&wat, det_cfg.clone());
    res1.unwrap();
    let (res2, _, mem2) = run_wat(&wat, det_cfg);
    res2.unwrap();

    assert_eq!(read_u32_le(&mem1, 0), 0);
    assert_eq!(read_u32_le(&mem1, 4), Errno::Inval.as_u16() as u32);
    assert_eq!(read_u64_le(&mem1, 24), 1_000_000);
    assert_eq!(read_u64_le(&mem1, 32), 500);
    assert_eq!(read_u64_le(&mem1, 40), 5_600);
    assert_eq!(read_u32_le(&mem1, 320), 1);
    assert_eq!(read_u64_le(&mem1, 256), 77);
    assert_eq!(&mem1[64..80], &mem2[64..80]);
    assert_ne!(&mem1[64..80], &[0u8; 16]);

    // YieldToHost clocks, sleep, and random.
    let yield_cfg = WasiConfig {
        determinism: Determinism {
            random: RandomMode::YieldToHost,
            clocks: ClockMode::YieldToHost,
            sort_readdir: false,
            normalize_filestat: false,
        },
        ..WasiConfig::default()
    };
    let mut seen_clock = 0usize;
    let mut seen_sleep = 0usize;
    let mut seen_rand = 0usize;
    let (res3, _, mem3) = run_wat_with_host(&wat, yield_cfg, |req| match req {
        WasiHostRequest::ClockTimeGet { clock_id, .. } => {
            seen_clock += 1;
            if clock_id == clockid::REALTIME {
                WasiHostReply::ClockTime(Ok(9_999))
            } else {
                WasiHostReply::ClockTime(Ok(1_234 + seen_clock as u64))
            }
        }
        WasiHostRequest::Sleep { duration_ns } => {
            seen_sleep += 1;
            assert_eq!(duration_ns, 5000);
            WasiHostReply::Slept
        }
        WasiHostRequest::RandomGet { len } => {
            seen_rand += 1;
            WasiHostReply::RandomBytes(Ok(vec![0xAB; len]))
        }
        other => panic!("unexpected yield {other:?}"),
    });
    res3.unwrap();
    assert_eq!(seen_clock, 3);
    assert_eq!(seen_sleep, 1);
    assert_eq!(seen_rand, 1);
    assert_eq!(read_u64_le(&mem3, 24), 9_999);
    assert_eq!(&mem3[64..80], &[0xAB; 16]);
}

// ---------------------------------------------------------------------------
// 4. MemFs + readonly host file + staging budget + POSIX semantics
// ---------------------------------------------------------------------------

#[test]
fn mem_fs_full_operations_and_readonly_host_file() {
    let tmp = tempfile::tempdir().unwrap();
    let host_file = tmp.path().join("readonly_blob.bin");
    std::fs::write(&host_file, b"0123456789ABCDEF").unwrap();

    let mem_fs = MemFs::new(true, 64);
    mem_fs.add_dir("sub");
    mem_fs.add_file_bytes("sub/seed.txt", b"hello".to_vec());
    mem_fs
        .add_readonly_host_file("blob.bin", host_file)
        .expect("mount host file");

    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".to_string(),
            writable: true,
            backend: MountBackend::Inline(mem_fs.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pread" (func $fd_pread (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pwrite" (func $fd_pwrite (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_seek" (func $fd_seek (param i32 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_tell" (func $fd_tell (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_symlink" (func $path_symlink (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_readlink" (func $path_readlink (param i32 i32 i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "blob.bin")
      (data (i32.const 1040) "new.txt")
      (data (i32.const 1056) "ABCDE")
      (data (i32.const 1072) "XYZ")
      (data (i32.const 1088) "sym.txt")
      (func (export "_start")
        (local $fd i32)
        ;; Open blob.bin read-only and pread 6 bytes at offset 10 -> "ABCDEF" at 2048
        (i32.store (i32.const 0)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1024) (i32.const 8)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 6))
        (i32.store (i32.const 4)
          (call $fd_pread (local.get $fd) (i32.const 200) (i32.const 1) (i64.const 10) (i32.const 104)))
        (drop (call $fd_close (local.get $fd)))

        ;; Attempt to open blob.bin for write -> EROFS
        (i32.store (i32.const 8)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1024) (i32.const 8)
            (i32.const 0) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))

        ;; O_CREAT | O_EXCL on new.txt -> succeeds first, EEXIST second
        (i32.store (i32.const 12)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1040) (i32.const 7)
            (i32.const {creat_excl}) (i64.const {r_rw}) (i64.const 0) (i32.const {f_append}) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 16)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1040) (i32.const 7)
            (i32.const {creat_excl}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 108)))

        ;; Write "ABCDE" via O_APPEND, seek to 0, write "XYZ" -> must append to tail ("ABCDEXYZ")
        (i32.store (i32.const 200) (i32.const 1056))
        (i32.store (i32.const 204) (i32.const 5))
        (drop (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 112)))
        (drop (call $fd_seek (local.get $fd) (i64.const 0) (i32.const {w_set}) (i32.const 120)))
        (i32.store (i32.const 200) (i32.const 1072))
        (i32.store (i32.const 204) (i32.const 3))
        (drop (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 112)))

        ;; pwrite "1" at offset 1 -> still at offset 1 (does not move offset)
        (i32.store8 (i32.const 1100) (i32.const 49))
        (i32.store (i32.const 200) (i32.const 1100))
        (i32.store (i32.const 204) (i32.const 1))
        ;; Clear append check via fd_tell after seek(0, END)
        (drop (call $fd_seek (local.get $fd) (i64.const 0) (i32.const {w_end}) (i32.const 128)))
        (drop (call $fd_tell (local.get $fd) (i32.const 136)))

        ;; Read whole file back into 2100
        (drop (call $fd_seek (local.get $fd) (i64.const 0) (i32.const {w_set}) (i32.const 120)))
        (i32.store (i32.const 200) (i32.const 2100))
        (i32.store (i32.const 204) (i32.const 32))
        (drop (call $fd_read (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 144)))

        ;; Attempt write of 80 bytes -> exceeds max_staged_bytes (64) -> EFBIG
        (i32.store (i32.const 200) (i32.const 2200))
        (i32.store (i32.const 204) (i32.const 80))
        (i32.store (i32.const 20)
          (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 148)))
        (drop (call $fd_close (local.get $fd)))

        ;; O_TRUNC on new.txt -> size becomes 0
        (drop (call $path_open (i32.const 3) (i32.const 1) (i32.const 1040) (i32.const 7)
          (i32.const {o_trunc}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (drop (call $fd_seek (local.get $fd) (i64.const 0) (i32.const {w_end}) (i32.const 152)))
        (drop (call $fd_close (local.get $fd)))

        ;; Symlink & readlink
        (i32.store (i32.const 24)
          (call $path_symlink (i32.const 1040) (i32.const 7) (i32.const 3) (i32.const 1088) (i32.const 7)))
        (i32.store (i32.const 28)
          (call $path_readlink (i32.const 3) (i32.const 1088) (i32.const 7) (i32.const 2300) (i32.const 32) (i32.const 160)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
        r_rw = rights::FILE_RW,
        creat_excl = oflags::CREAT | oflags::EXCL,
        f_append = fdflags::APPEND,
        w_set = whence::SET,
        w_end = whence::END,
        o_trunc = oflags::TRUNC,
    );

    let (res, state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), 0);
    assert_eq!(read_u32_le(&mem, 104), 6);
    assert_eq!(&mem[2048..2054], b"ABCDEF");
    assert_eq!(read_u32_le(&mem, 8), Errno::Perm.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 12), 0);
    assert_eq!(read_u32_le(&mem, 16), Errno::Exist.as_u16() as u32);
    assert_eq!(read_u64_le(&mem, 128), 8);
    assert_eq!(read_u64_le(&mem, 136), 8);
    assert_eq!(read_u32_le(&mem, 144), 8);
    assert_eq!(&mem[2100..2108], b"ABCDEXYZ");
    assert_eq!(read_u32_le(&mem, 20), Errno::Fbig.as_u16() as u32);
    assert_eq!(read_u64_le(&mem, 152), 0);
    assert_eq!(read_u32_le(&mem, 24), 0);
    assert_eq!(read_u32_le(&mem, 28), 0);
    assert_eq!(read_u32_le(&mem, 160), 7);
    assert_eq!(&mem[2300..2307], b"new.txt");
    assert_eq!(state.open_guest_fds(), 0);
}

// ---------------------------------------------------------------------------
// 5. ZipFs: inner member loading, reads, and hostile zip rejections
// ---------------------------------------------------------------------------

fn build_zip_bytes(entries: &[(&str, &[u8], CompressionMethod)]) -> Vec<u8> {
    let mut cursor = std::io::Cursor::new(Vec::new());
    {
        let mut writer = zip::ZipWriter::new(&mut cursor);
        for &(name, content, method) in entries {
            let opts = SimpleFileOptions::default().compression_method(method);
            writer.start_file(name, opts).unwrap();
            writer.write_all(content).unwrap();
        }
        writer.finish().unwrap();
    }
    cursor.into_inner()
}

#[test]
fn zip_fs_reads_inner_member_and_rejects_malicious_archives() {
    let inner_zip = build_zip_bytes(&[
        ("pkg/mod.py", b"x = 42\n", CompressionMethod::Deflated),
        ("pkg/raw.txt", b"stored-data", CompressionMethod::Stored),
    ]);
    let outer_zip = build_zip_bytes(&[("lib/stdlib.zip", &inner_zip, CompressionMethod::Stored)]);

    let tmp = tempfile::tempdir().unwrap();
    let outer_path = tmp.path().join("bundle.zip");
    std::fs::write(&outer_path, &outer_zip).unwrap();

    let zfs = ZipFs::from_inner_member(&outer_path, "lib/stdlib.zip").expect("load inner zip");
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/lib".to_string(),
            writable: false,
            backend: MountBackend::Inline(zfs.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "pkg/mod.py")
      (data (i32.const 1040) "pkg/raw.txt")
      (func (export "_start")
        (local $fd i32)
        ;; Read deflated pkg/mod.py into 2048
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 10)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 64))
        (drop (call $fd_read (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 104)))
        (drop (call $fd_close (local.get $fd)))

        ;; Read stored pkg/raw.txt into 2128
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1040) (i32.const 11)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 2128))
        (i32.store (i32.const 204) (i32.const 64))
        (drop (call $fd_read (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 108)))
        (drop (call $fd_close (local.get $fd)))

        ;; Attempt create on read-only zip mount -> EROFS
        (i32.store (i32.const 0)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 10)
            (i32.const {creat}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
        r_rw = rights::FILE_RW,
        creat = oflags::CREAT,
    );

    let (res, state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 104), 7);
    assert_eq!(&mem[2048..2055], b"x = 42\n");
    assert_eq!(read_u32_le(&mem, 108), 11);
    assert_eq!(&mem[2128..2139], b"stored-data");
    assert_eq!(read_u32_le(&mem, 0), Errno::Perm.as_u16() as u32);
    assert_eq!(state.file_record().refused_total, 1);

    // Reject path traversal, leading slash, backslash, colon, and case-folded duplicates.
    let bad_traversal = build_zip_bytes(&[("../evil.txt", b"x", CompressionMethod::Stored)]);
    assert!(ZipFs::from_bytes(bad_traversal).is_err());

    let bad_abs = build_zip_bytes(&[("/abs.txt", b"x", CompressionMethod::Stored)]);
    assert!(ZipFs::from_bytes(bad_abs).is_err());

    let bad_backslash = build_zip_bytes(&[("a\\b.txt", b"x", CompressionMethod::Stored)]);
    assert!(ZipFs::from_bytes(bad_backslash).is_err());

    let bad_colon = build_zip_bytes(&[("C:evil.txt", b"x", CompressionMethod::Stored)]);
    assert!(ZipFs::from_bytes(bad_colon).is_err());

    let bad_case_file = build_zip_bytes(&[
        ("Foo.py", b"1", CompressionMethod::Stored),
        ("foo.py", b"2", CompressionMethod::Stored),
    ]);
    assert!(ZipFs::from_bytes(bad_case_file).is_err());

    let bad_case_dir = build_zip_bytes(&[
        ("Pkg/a.py", b"1", CompressionMethod::Stored),
        ("pkg/b.py", b"2", CompressionMethod::Stored),
    ]);
    assert!(ZipFs::from_bytes(bad_case_dir).is_err());
}

// ---------------------------------------------------------------------------
// 6. PathFsAdapter over a SimplePathFs
// ---------------------------------------------------------------------------

struct MapSimpleFs {
    files: Mutex<BTreeMap<String, Vec<u8>>>,
}

impl SimplePathFs for MapSimpleFs {
    fn stat(&self, path: &str) -> Result<wasiverse_wasi_p1::FileStat, FsError> {
        if path.is_empty() {
            return Ok(wasiverse_wasi_p1::FileStat::directory(1, 0));
        }
        let guard = self.files.lock().unwrap();
        let data = guard.get(path).ok_or(Errno::NoEnt)?;
        Ok(wasiverse_wasi_p1::FileStat::regular(
            2,
            data.len() as u64,
            0,
        ))
    }

    fn list(&self, path: &str) -> Result<Vec<(String, wasiverse_wasi_p1::FileType)>, FsError> {
        if !path.is_empty() {
            return Err(FsError::errno(Errno::NotDir));
        }
        let guard = self.files.lock().unwrap();
        Ok(guard
            .keys()
            .map(|k| (k.clone(), wasiverse_wasi_p1::FileType::RegularFile))
            .collect())
    }

    fn read(&self, path: &str) -> Result<Vec<u8>, FsError> {
        let guard = self.files.lock().unwrap();
        guard
            .get(path)
            .cloned()
            .ok_or_else(|| FsError::errno(Errno::NoEnt))
    }

    fn write(&self, path: &str, data: &[u8]) -> Result<(), FsError> {
        self.files
            .lock()
            .unwrap()
            .insert(path.to_string(), data.to_vec());
        Ok(())
    }
}

#[test]
fn path_fs_adapter_commits_on_close() {
    let provider = Arc::new(MapSimpleFs {
        files: Mutex::new(BTreeMap::from([("hello.txt".to_string(), b"hi".to_vec())])),
    });
    struct ArcSimple(Arc<MapSimpleFs>);
    impl SimplePathFs for ArcSimple {
        fn stat(&self, path: &str) -> Result<wasiverse_wasi_p1::FileStat, FsError> {
            self.0.stat(path)
        }
        fn list(&self, path: &str) -> Result<Vec<(String, wasiverse_wasi_p1::FileType)>, FsError> {
            self.0.list(path)
        }
        fn read(&self, path: &str) -> Result<Vec<u8>, FsError> {
            self.0.read(path)
        }
        fn write(&self, path: &str, data: &[u8]) -> Result<(), FsError> {
            self.0.write(path, data)
        }
    }

    let adapter = PathFsAdapter::new(ArcSimple(Arc::clone(&provider)), true, 1024).into_arc();
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/data".into(),
            writable: true,
            backend: MountBackend::Inline(adapter),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "out.txt")
      (data (i32.const 1040) "committed!")
      (func (export "_start")
        (local $fd i32)
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 7)
          (i32.const {creat}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 1040))
        (i32.store (i32.const 204) (i32.const 10))
        (drop (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 104)))
        (drop (call $fd_close (local.get $fd)))
      )
    )
    "#,
        creat = oflags::CREAT,
        r_rw = rights::FILE_RW,
    );

    let (res, _, _) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(
        provider.files.lock().unwrap().get("out.txt").unwrap(),
        b"committed!"
    );
}

// ---------------------------------------------------------------------------
// 7. HostDirFs (feature = "os-fs") including Unix FIFO ENXIO refusal
// ---------------------------------------------------------------------------

#[cfg(feature = "os-fs")]
#[test]
fn host_dir_fs_and_unix_fifo_enxio() {
    let tmp = tempfile::tempdir().unwrap();
    std::fs::write(tmp.path().join("seed.txt"), b"from-disk").unwrap();

    #[cfg(unix)]
    {
        let fifo_path = tmp.path().join("trap.fifo");
        let status = std::process::Command::new("mkfifo")
            .arg(&fifo_path)
            .status()
            .expect("mkfifo command");
        assert!(status.success(), "mkfifo must succeed");
        std::os::unix::fs::symlink("trap.fifo", tmp.path().join("link_to_fifo")).unwrap();
    }

    let host_fs = HostDirFs::open_ambient(tmp.path(), true)
        .expect("open host dir")
        .into_arc();
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/host".into(),
            writable: true,
            backend: MountBackend::Inline(host_fs),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "seed.txt")
      (data (i32.const 1040) "created.txt")
      (data (i32.const 1056) "hello-host")
      (data (i32.const 1072) "trap.fifo")
      (data (i32.const 1088) "link_to_fifo")
      (func (export "_start")
        (local $fd i32)
        ;; Read seed.txt
        (drop (call $path_open (i32.const 3) (i32.const 1) (i32.const 1024) (i32.const 8)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 32))
        (drop (call $fd_read (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 104)))
        (drop (call $fd_close (local.get $fd)))

        ;; Create and write created.txt
        (drop (call $path_open (i32.const 3) (i32.const 1) (i32.const 1040) (i32.const 11)
          (i32.const {creat_excl}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 1056))
        (i32.store (i32.const 204) (i32.const 10))
        (drop (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 108)))
        (drop (call $fd_close (local.get $fd)))

        ;; Open trap.fifo for read and write -> both ENXIO without blocking!
        (i32.store (i32.const 0)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1072) (i32.const 9)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (i32.store (i32.const 4)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1072) (i32.const 9)
            (i32.const 0) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (i32.store (i32.const 8)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1088) (i32.const 12)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
        r_rw = rights::FILE_RW,
        creat_excl = oflags::CREAT | oflags::EXCL,
    );

    let (res, _, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 104), 9);
    assert_eq!(&mem[2048..2057], b"from-disk");
    assert_eq!(
        std::fs::read(tmp.path().join("created.txt")).unwrap(),
        b"hello-host"
    );
    #[cfg(unix)]
    {
        assert_eq!(read_u32_le(&mem, 0), Errno::Nxio.as_u16() as u32);
        assert_eq!(read_u32_le(&mem, 4), Errno::Nxio.as_u16() as u32);
        assert_eq!(read_u32_le(&mem, 8), Errno::Nxio.as_u16() as u32);
    }
}

// ---------------------------------------------------------------------------
// 8. MountBackend::Host yielding FsRequest across fiber suspend/resume
// ---------------------------------------------------------------------------

#[test]
fn host_mount_yields_fs_requests_across_fiber_suspend_resume() {
    let backend = MemFs::new(true, 1024 * 1024);
    let mut yielded_methods = Vec::new();

    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/remote".into(),
            writable: true,
            backend: MountBackend::Host { mount_id: 7 },
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pread" (func $fd_pread (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "a.txt")
      (data (i32.const 1040) "b.txt")
      (data (i32.const 1056) "fiber-ok")
      (func (export "_start")
        (local $fd i32)
        ;; Open a.txt, write, pread, close
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 5)
          (i32.const {creat}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 1056))
        (i32.store (i32.const 204) (i32.const 8))
        (drop (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 104)))
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 8))
        (drop (call $fd_pread (local.get $fd) (i32.const 200) (i32.const 1) (i64.const 0) (i32.const 108)))
        (drop (call $fd_close (local.get $fd)))
        ;; Leave b.txt open to verify open_handles_in_fd_order
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1040) (i32.const 5)
          (i32.const {creat}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 112)))
      )
    )
    "#,
        creat = oflags::CREAT,
        r_rw = rights::FILE_RW,
    );

    let (res, mut state, mem) = run_wat_with_host(&wat, cfg, |req| match req {
        WasiHostRequest::Fs(fs_req) => {
            yielded_methods.push(fs_req.method_name());
            let reply = match fs_req {
                FsRequest::Open {
                    mount_id,
                    path,
                    folder_only,
                    follow_symlinks,
                    open_flags,
                    access,
                    fd_flags,
                } => {
                    assert_eq!(mount_id, 7);
                    backend
                        .open(
                            &path,
                            folder_only,
                            follow_symlinks,
                            open_flags,
                            access,
                            fd_flags,
                        )
                        .map(FsReply::Opened)
                }
                FsRequest::Write {
                    mount_id,
                    handle,
                    target,
                    data,
                } => {
                    assert_eq!(mount_id, 7);
                    backend.write(handle, target, &data).map(FsReply::Written)
                }
                FsRequest::ReadAt {
                    mount_id,
                    handle,
                    offset,
                    max_bytes,
                } => {
                    assert_eq!(mount_id, 7);
                    backend
                        .read_at(handle, offset, max_bytes)
                        .map(FsReply::Bytes)
                }
                FsRequest::Close {
                    mount_id,
                    handle,
                    commit,
                    ..
                } => {
                    assert_eq!(mount_id, 7);
                    backend.close(handle, commit).map(|()| FsReply::Unit)
                }
                other => panic!("unexpected fs req {other:?}"),
            };
            WasiHostReply::Fs(reply)
        }
        other => panic!("unexpected req {other:?}"),
    });

    res.unwrap();
    assert_eq!(
        yielded_methods,
        vec!["open", "write", "read_at", "close", "open"]
    );
    assert_eq!(read_u32_le(&mem, 108), 8);
    assert_eq!(&mem[2048..2056], b"fiber-ok");

    let open = state.open_handles_in_fd_order();
    assert_eq!(open.len(), 1);
    assert_eq!(open[0].mount_id, 7);
    assert!(!open[0].is_inline);
    state.remove_fd_after_host_close(open[0].fd);
    assert_eq!(state.open_guest_fds(), 0);
}

// ---------------------------------------------------------------------------
// 9. fd_renumber (redirecting stdout to a file and closing target first)
// ---------------------------------------------------------------------------

#[test]
fn fd_renumber_stdio_and_files() {
    let mem_fs = MemFs::new(true, 4096);
    mem_fs.add_file_bytes("first.txt", b"FIRST".to_vec());
    let fs_arc = mem_fs.into_arc();

    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(Arc::clone(&fs_arc)),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_renumber" (func $fd_renumber (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "captured.txt")
      (data (i32.const 1040) "redirected!")
      (data (i32.const 1056) "first.txt")
      (func (export "_start")
        (local $fd_a i32)
        (local $fd_b i32)
        ;; Open captured.txt and renumber it onto stdout (fd 1)
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 12)
          (i32.const {creat}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd_a (i32.load (i32.const 100)))
        (i32.store (i32.const 0) (call $fd_renumber (local.get $fd_a) (i32.const 1)))
        ;; Old fd must now be EBADF
        (i32.store (i32.const 4) (call $fd_close (local.get $fd_a)))
        ;; Writing to fd 1 now writes into captured.txt instead of stdout buffer
        (i32.store (i32.const 200) (i32.const 1040))
        (i32.store (i32.const 204) (i32.const 11))
        (drop (call $fd_write (i32.const 1) (i32.const 200) (i32.const 1) (i32.const 104)))
        (drop (call $fd_close (i32.const 1)))

        ;; Open first.txt twice and renumber second onto first (closes target first)
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1056) (i32.const 9)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd_a (i32.load (i32.const 100)))
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1056) (i32.const 9)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 108)))
        (local.set $fd_b (i32.load (i32.const 108)))
        (drop (call $fd_renumber (local.get $fd_b) (local.get $fd_a)))
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 16))
        (drop (call $fd_read (local.get $fd_a) (i32.const 200) (i32.const 1) (i32.const 112)))
        (drop (call $fd_close (local.get $fd_a)))
      )
    )
    "#,
        creat = oflags::CREAT,
        r_rw = rights::FILE_RW,
        r_ro = rights::FILE_RO,
    );

    let (res, state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), Errno::Badf.as_u16() as u32);
    assert!(state.stdout_bytes().is_empty());
    assert_eq!(read_u32_le(&mem, 112), 5);
    assert_eq!(&mem[2048..2053], b"FIRST");

    let opened = fs_arc
        .open(
            "captured.txt",
            false,
            false,
            Default::default(),
            wasiverse_wasi_p1::AccessMode::ReadOnly,
            Default::default(),
        )
        .unwrap();
    let content = fs_arc.read_at(opened.handle, 0, 64).unwrap();
    assert_eq!(content, b"redirected!");
    fs_arc.close(opened.handle, false).unwrap();
}

// ---------------------------------------------------------------------------
// 10. fd_readdir pagination across tiny buffers preserving bufused == buf_len
// ---------------------------------------------------------------------------

#[test]
fn fd_readdir_pagination_across_small_buffers() {
    let mem_fs = MemFs::new(true, 65536);
    for i in 0..20 {
        mem_fs.add_file_bytes(&format!("file_{i:02}.txt"), vec![b'x']);
    }
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/dir".into(),
            writable: false,
            backend: MountBackend::Inline(mem_fs.into_arc()),
            count_calls: true,
        }],
        determinism: Determinism {
            sort_readdir: true,
            ..Determinism::default()
        },
        ..WasiConfig::default()
    };

    // Call fd_readdir repeatedly with a 40-byte buffer (fits only 1 entry + partial next entry!)
    // and collect all complete entry names into stdout separated by '\n'.
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_readdir" (func $fd_readdir (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) ".")
      (data (i32.const 1032) "\n")
      (func (export "_start")
        (local $dfd i32)
        (local $cookie i64)
        (local $used i32)
        (local $pos i32)
        (local $namlen i32)
        (local $pages i32)
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 1)
          (i32.const {o_dir}) (i64.const {r_dir}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $dfd (i32.load (i32.const 100)))
        (local.set $cookie (i64.const 0))
        (block $done
          (loop $next_page
            (local.set $pages (i32.add (local.get $pages) (i32.const 1)))
            (drop (call $fd_readdir (local.get $dfd) (i32.const 2048) (i32.const 40) (local.get $cookie) (i32.const 104)))
            (local.set $used (i32.load (i32.const 104)))
            (local.set $pos (i32.const 0))
            (block $parse_done
              (loop $parse
                ;; Need at least 24-byte dirent header
                (br_if $parse_done (i32.gt_u (i32.add (local.get $pos) (i32.const 24)) (local.get $used)))
                (local.set $namlen (i32.load (i32.add (i32.const 2048) (i32.add (local.get $pos) (i32.const 16)))))
                ;; Need complete name bytes
                (br_if $parse_done
                  (i32.gt_u (i32.add (i32.add (local.get $pos) (i32.const 24)) (local.get $namlen)) (local.get $used)))
                ;; Advance cookie to d_next
                (local.set $cookie (i64.load (i32.add (i32.const 2048) (local.get $pos))))
                ;; Write name + '\n' to stdout
                (i32.store (i32.const 200) (i32.add (i32.const 2048) (i32.add (local.get $pos) (i32.const 24))))
                (i32.store (i32.const 204) (local.get $namlen))
                (i32.store (i32.const 208) (i32.const 1032))
                (i32.store (i32.const 212) (i32.const 1))
                (drop (call $fd_write (i32.const 1) (i32.const 200) (i32.const 2) (i32.const 108)))
                (local.set $pos (i32.add (local.get $pos) (i32.add (i32.const 24) (local.get $namlen))))
                (br $parse)
              )
            )
            ;; wasi-libc EOF rule: stop iff used < buf_len
            (br_if $done (i32.lt_u (local.get $used) (i32.const 40)))
            (br $next_page)
          )
        )
        (i32.store (i32.const 0) (local.get $pages))
        (drop (call $fd_close (local.get $dfd)))
      )
    )
    "#,
        o_dir = oflags::DIRECTORY,
        r_dir = rights::DIR_RO,
    );

    let (res, state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    let pages = read_u32_le(&mem, 0);
    assert!(pages >= 20, "expected many paginated calls, got {pages}");
    let out = String::from_utf8(state.stdout_bytes()).unwrap();
    let names: Vec<&str> = out.lines().collect();
    let mut expected = vec![".".to_string(), "..".to_string()];
    for i in 0..20 {
        expected.push(format!("file_{i:02}.txt"));
    }
    assert_eq!(names, expected);
}

// ---------------------------------------------------------------------------
// 11. Hostile guest bounds, nested mounts, rename guards, limits, traps
// ---------------------------------------------------------------------------

#[test]
fn hostile_paths_rename_guards_and_poll_limit() {
    let root_fs = MemFs::new(true, 1024 * 1024);
    root_fs.add_file_bytes("file.txt", b"x".to_vec());
    root_fs.add_dir("secret");
    // Build a deep directory chain so renaming "deep" to a long name pushes a descendant past 4096B.
    let mut deep_path = "deep".to_string();
    for i in 0..19 {
        deep_path.push('/');
        deep_path.push_str(&format!("{i:02}"));
        deep_path.push_str(&"d".repeat(200));
    }
    root_fs.add_file_bytes(&format!("{deep_path}/leaf.txt"), b"ok".to_vec());

    let secret_fs = MemFs::new(true, 1024);
    let other_fs = MemFs::new(true, 1024);

    let cfg = WasiConfig {
        mounts: vec![
            MountSpec {
                guest_path: "/".into(),
                writable: true,
                backend: MountBackend::Inline(root_fs.into_arc()),
                count_calls: true,
            },
            MountSpec {
                guest_path: "/other".into(),
                writable: true,
                backend: MountBackend::Inline(other_fs.into_arc()),
                count_calls: true,
            },
            MountSpec {
                guest_path: "/secret".into(),
                writable: true,
                backend: MountBackend::Inline(secret_fs.into_arc()),
                count_calls: true,
            },
        ],
        ..WasiConfig::default()
    };

    // Preopens sorted by guest_path: fd 3 = "/", fd 4 = "/other", fd 5 = "/secret".
    let long_seg = "a".repeat(256);
    let long_rename_dst = "r".repeat(250);
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_symlink" (func $path_symlink (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_rename" (func $path_rename (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "poll_oneoff" (func $poll_oneoff (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 2)
      (data (i32.const 1024) "../escape")
      (data (i32.const 1040) "secret/key")
      (data (i32.const 1056) "bad\00nul")
      (data (i32.const 1072) "bad\\slash")
      (data (i32.const 1088) "C:colon")
      (data (i32.const 1104) "file.txt")
      (data (i32.const 1120) "sym")
      (data (i32.const 1136) "sym/")
      (data (i32.const 1152) "dst")
      (data (i32.const 1168) "deep")
      (data (i32.const 1200) "{long_seg}")
      (data (i32.const 1600) "{long_rename_dst}")
      (func (export "_start")
        ;; 0: .. escape -> EPERM
        (i32.store (i32.const 0)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 9)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 512)))
        ;; 4: nested mount crossing -> EPERM
        (i32.store (i32.const 4)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1040) (i32.const 10)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 512)))
        ;; 8, 12, 16: \0, \, : -> EINVAL
        (i32.store (i32.const 8)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1056) (i32.const 7)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 512)))
        (i32.store (i32.const 12)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1072) (i32.const 9)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 512)))
        (i32.store (i32.const 16)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1088) (i32.const 7)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 512)))
        ;; 20: >255 byte segment -> ENAMETOOLONG
        (i32.store (i32.const 20)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1200) (i32.const 256)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 512)))
        ;; 24: cross-mount rename (fd 3 -> fd 4) -> EXDEV
        (i32.store (i32.const 24)
          (call $path_rename (i32.const 3) (i32.const 1104) (i32.const 8)
            (i32.const 4) (i32.const 1152) (i32.const 3)))
        ;; 28: trailing-slash symlink rename -> ENOTDIR
        (drop (call $path_symlink (i32.const 1168) (i32.const 4) (i32.const 3) (i32.const 1120) (i32.const 3)))
        (i32.store (i32.const 28)
          (call $path_rename (i32.const 3) (i32.const 1136) (i32.const 4)
            (i32.const 3) (i32.const 1152) (i32.const 3)))
        ;; 32: pre-rename descendant path > 4096 -> ENAMETOOLONG
        (i32.store (i32.const 32)
          (call $path_rename (i32.const 3) (i32.const 1168) (i32.const 4)
            (i32.const 3) (i32.const 1600) (i32.const 250)))
        ;; 36: poll_oneoff > 4096 subscriptions -> ENOMEM
        (i32.store (i32.const 36)
          (call $poll_oneoff (i32.const 2048) (i32.const 4096) (i32.const 4097) (i32.const 516)))
        ;; 40: out-of-bounds memory pointer -> EFAULT
        (i32.store (i32.const 40)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 999999) (i32.const 8)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 512)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
    );

    let (res, _, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), Errno::Perm.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 4), Errno::Perm.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 8), Errno::Inval.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 12), Errno::Inval.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 16), Errno::NoEnt.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 20), Errno::NameTooLong.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 24), Errno::Xdev.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 28), Errno::NotDir.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 32), Errno::NameTooLong.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 36), Errno::NoMem.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 40), Errno::Fault.as_u16() as u32);
}

#[test]
fn emfile_checked_before_provider_and_max_file_calls_and_proc_exit_and_abi() {
    // 1. EMFILE checked BEFORE contacting provider
    let mut host_opens = 0usize;
    let mem_fs = MemFs::new(true, 1024);
    mem_fs.add_file_bytes("a.txt", b"1".to_vec());

    let emfile_cfg = WasiConfig {
        max_open_files: Some(1),
        mounts: vec![MountSpec {
            guest_path: "/m".into(),
            writable: false,
            backend: MountBackend::Host { mount_id: 1 },
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let emfile_wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "a.txt")
      (func (export "_start")
        (i32.store (i32.const 0)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 5)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (i32.store (i32.const 4)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 5)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 104)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
    );

    let (res, _, mem) = run_wat_with_host(&emfile_wat, emfile_cfg, |req| match req {
        WasiHostRequest::Fs(FsRequest::Open {
            path,
            folder_only,
            follow_symlinks,
            open_flags,
            access,
            fd_flags,
            ..
        }) => {
            host_opens += 1;
            WasiHostReply::Fs(
                mem_fs
                    .open(
                        &path,
                        folder_only,
                        follow_symlinks,
                        open_flags,
                        access,
                        fd_flags,
                    )
                    .map(FsReply::Opened),
            )
        }
        other => panic!("unexpected {other:?}"),
    });
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), Errno::Mfile.as_u16() as u32);
    assert_eq!(host_opens, 1, "provider must NOT be called after EMFILE");

    // 2. max_file_calls -> WasiExit::OutOfFileCalls
    let mem_fs2 = MemFs::new(false, 1024);
    mem_fs2.add_file_bytes("a.txt", b"1".to_vec());
    let calls_cfg = WasiConfig {
        max_file_calls: Some(1),
        mounts: vec![MountSpec {
            guest_path: "/m".into(),
            writable: false,
            backend: MountBackend::Inline(mem_fs2.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let (res, _, _) = run_wat(&emfile_wat, calls_cfg);
    let err = res.expect_err("must trap with OutOfFileCalls");
    assert!(matches!(
        err.downcast_ref::<WasiExit>(),
        Some(WasiExit::OutOfFileCalls)
    ));

    // 3. proc_exit(255) -> ProcExit(255) and proc_exit(258) -> ProcExit(2)
    let exit_255_wat = r#"
    (module
      (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (call $proc_exit (i32.const 255))
      )
    )
    "#;
    let (res, _, _) = run_wat(exit_255_wat, WasiConfig::default());
    let err = res.expect_err("proc_exit traps cleanly");
    assert!(matches!(
        err.downcast_ref::<WasiExit>(),
        Some(WasiExit::ProcExit(255))
    ));

    let exit_258_wat = r#"
    (module
      (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (call $proc_exit (i32.const 258))
      )
    )
    "#;
    let (res, _, _) = run_wat(exit_258_wat, WasiConfig::default());
    let err = res.expect_err("proc_exit traps cleanly");
    assert!(matches!(
        err.downcast_ref::<WasiExit>(),
        Some(WasiExit::ProcExit(2))
    ));

    // 4. Misaligned pointer -> WasiExit::AbiViolation
    let misalign_wat = r#"
    (module
      (import "wasi_snapshot_preview1" "args_sizes_get" (func $args_sizes_get (param i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (drop (call $args_sizes_get (i32.const 1) (i32.const 4)))
      )
    )
    "#;
    let (res, _, _) = run_wat(misalign_wat, WasiConfig::default());
    let err = res.expect_err("misaligned pointer traps with AbiViolation");
    assert!(matches!(
        err.downcast_ref::<WasiExit>(),
        Some(WasiExit::AbiViolation(_))
    ));
}

// ---------------------------------------------------------------------------
// 12. Streaming output, broken pipe, head/tail limits, and poll_oneoff fd readiness
// ---------------------------------------------------------------------------

#[test]
fn streaming_output_and_poll_fd_readiness() {
    let cfg = WasiConfig {
        stdin: b"in-bytes".to_vec(),
        stdout_limit: Some(5),
        stderr_limit: Some(5),
        output_keep: OutputKeep::Tail,
        stream_output: true,
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "poll_oneoff" (func $poll_oneoff (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "abcdefgh")
      (func (export "_start")
        ;; Poll stdin for read readiness
        (i64.store (i32.const 128) (i64.const 11))
        (i32.store8 (i32.const 136) (i32.const {ev_read}))
        (i32.store (i32.const 144) (i32.const 0))
        (drop (call $poll_oneoff (i32.const 128) (i32.const 256) (i32.const 1) (i32.const 320)))

        ;; Write 8 bytes to stdout (streamed, tail retains "defgh")
        (i32.store (i32.const 200) (i32.const 1024))
        (i32.store (i32.const 204) (i32.const 8))
        (i32.store (i32.const 0) (call $fd_write (i32.const 1) (i32.const 200) (i32.const 1) (i32.const 100)))

        ;; Write 8 bytes to stderr -> host replies broken_pipe=true -> EPIPE
        (i32.store (i32.const 4) (call $fd_write (i32.const 2) (i32.const 200) (i32.const 1) (i32.const 104)))
      )
    )
    "#,
        ev_read = eventtype::FD_READ,
    );

    let mut streamed = Vec::new();
    let (res, mut state, mem) = run_wat_with_host(&wat, cfg, |req| match req {
        WasiHostRequest::OutputFlush { stream, bytes } => {
            streamed.push((stream, bytes));
            WasiHostReply::OutputFlushed {
                broken_pipe: stream == OutputStream::Stderr,
            }
        }
        other => panic!("unexpected {other:?}"),
    });
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 320), 1);
    assert_eq!(read_u64_le(&mem, 256), 11);
    assert_eq!(read_u64_le(&mem, 272), 8); // 8 bytes ready on stdin
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), Errno::Pipe.as_u16() as u32);
    assert_eq!(state.stdout_bytes(), b"defgh");
    assert!(state.stdout_truncated());
    assert_eq!(streamed.len(), 2);

    // Reset turn I/O clears buffers cleanly.
    state.reset_turn_io(
        b"next".to_vec(),
        Some(16),
        Some(16),
        OutputKeep::Head,
        false,
    );
    assert!(state.stdout_bytes().is_empty());
    assert!(!state.stdout_truncated());
}

// ---------------------------------------------------------------------------
// 13. Prestat, fdstat rights/flags, pwrite, allocate, set_size, set_times, link, mkdir/rmdir/unlink
// ---------------------------------------------------------------------------

#[test]
fn remaining_fd_and_path_syscalls_and_normalized_filestat() {
    let mem_fs = MemFs::new(true, 65536);
    mem_fs.add_file_bytes("base.txt", b"0123456789".to_vec());

    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(mem_fs.into_arc()),
            count_calls: true,
        }],
        determinism: Determinism {
            normalize_filestat: true,
            ..Determinism::default()
        },
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "fd_prestat_get" (func $fd_prestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_prestat_dir_name" (func $fd_prestat_dir_name (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_fdstat_get" (func $fd_fdstat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_fdstat_set_flags" (func $fd_fdstat_set_flags (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_fdstat_set_rights" (func $fd_fdstat_set_rights (param i32 i64 i64) (result i32)))
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pwrite" (func $fd_pwrite (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_get" (func $fd_filestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_set_size" (func $fd_filestat_set_size (param i32 i64) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_set_times" (func $fd_filestat_set_times (param i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_allocate" (func $fd_allocate (param i32 i64 i64) (result i32)))
      (import "wasi_snapshot_preview1" "fd_advise" (func $fd_advise (param i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_sync" (func $fd_sync (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_datasync" (func $fd_datasync (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_create_directory" (func $path_create_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_remove_directory" (func $path_remove_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_link" (func $path_link (param i32 i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_unlink_file" (func $path_unlink_file (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $path_filestat_get (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_set_times" (func $path_filestat_set_times (param i32 i32 i32 i32 i64 i64 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "base.txt")
      (data (i32.const 1040) "hard.txt")
      (data (i32.const 1056) "mydir")
      (data (i32.const 1072) "ZZ")
      (func (export "_start")
        (local $fd i32)
        ;; Prestat for fd 3 ("/work") and EBADF for fd 4
        (i32.store (i32.const 0) (call $fd_prestat_get (i32.const 3) (i32.const 256)))
        (i32.store (i32.const 4) (call $fd_prestat_dir_name (i32.const 3) (i32.const 272) (i32.const 5)))
        (i32.store (i32.const 8) (call $fd_prestat_get (i32.const 4) (i32.const 256)))

        ;; Open base.txt RW
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 8)
          (i32.const 0) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))

        ;; pwrite "ZZ" at offset 2 without moving offset (stays 0)
        (i32.store (i32.const 200) (i32.const 1072))
        (i32.store (i32.const 204) (i32.const 2))
        (drop (call $fd_pwrite (local.get $fd) (i32.const 200) (i32.const 1) (i64.const 2) (i32.const 104)))

        ;; fd_allocate to 14 bytes, then fd_filestat_set_size to 12 bytes
        (drop (call $fd_allocate (local.get $fd) (i64.const 10) (i64.const 4)))
        (drop (call $fd_filestat_set_size (local.get $fd) (i64.const 12)))
        (drop (call $fd_advise (local.get $fd) (i64.const 0) (i64.const 12) (i32.const 0)))
        (drop (call $fd_sync (local.get $fd)))
        (drop (call $fd_datasync (local.get $fd)))
        (drop (call $fd_filestat_set_times (local.get $fd) (i64.const 100) (i64.const 200) (i32.const 5)))

        ;; Read from offset 0 (still 0 after pwrite) into 2048
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 12))
        (drop (call $fd_read (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 108)))

        ;; Normalized filestat into 512 (dev=0, nlink=1, size=12, timestamps=0)
        (drop (call $fd_filestat_get (local.get $fd) (i32.const 512)))

        ;; Narrow rights to FD_READ only, then attempt to expand -> ENOTCAPABLE
        (i32.store (i32.const 12)
          (call $fd_fdstat_set_rights (local.get $fd) (i64.const {r_read}) (i64.const 0)))
        (i32.store (i32.const 16)
          (call $fd_fdstat_set_rights (local.get $fd) (i64.const {r_rw}) (i64.const 0)))
        (drop (call $fd_fdstat_get (local.get $fd) (i32.const 600)))
        (drop (call $fd_fdstat_set_flags (local.get $fd) (i32.const 0)))
        (drop (call $fd_close (local.get $fd)))

        ;; Hard link base.txt -> hard.txt, set times by path, stat, unlink hard.txt
        (i32.store (i32.const 20)
          (call $path_link (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 8)
            (i32.const 3) (i32.const 1040) (i32.const 8)))
        (i32.store (i32.const 24)
          (call $path_filestat_set_times (i32.const 3) (i32.const 0) (i32.const 1040) (i32.const 8)
            (i64.const 0) (i64.const 0) (i32.const 10)))
        (i32.store (i32.const 28)
          (call $path_filestat_get (i32.const 3) (i32.const 0) (i32.const 1040) (i32.const 8) (i32.const 640)))
        (i32.store (i32.const 32)
          (call $path_unlink_file (i32.const 3) (i32.const 1040) (i32.const 8)))

        ;; mkdir + rmdir
        (i32.store (i32.const 36)
          (call $path_create_directory (i32.const 3) (i32.const 1056) (i32.const 5)))
        (i32.store (i32.const 40)
          (call $path_remove_directory (i32.const 3) (i32.const 1056) (i32.const 5)))
      )
    )
    "#,
        r_rw = rights::FILE_RW,
        r_read = rights::FD_READ,
    );

    let (res, _, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), 0);
    assert_eq!(read_u32_le(&mem, 260), 5);
    assert_eq!(&mem[272..277], b"/work");
    assert_eq!(read_u32_le(&mem, 8), Errno::Badf.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 108), 12);
    assert_eq!(&mem[2048..2060], b"01ZZ456789\0\0");
    // Normalized filestat checks
    assert_eq!(read_u64_le(&mem, 512), 0); // dev normalized to 0
    assert_eq!(read_u64_le(&mem, 512 + 32), 12); // size == 12
    // mtim normalized to the fixed preset's start, the clock here being the host's
    assert_eq!(read_u64_le(&mem, 512 + 48), FIXED_REALTIME_START_NS);
    // Rights narrowing succeeded; expanding failed with ENOTCAPABLE
    assert_eq!(read_u32_le(&mem, 12), 0);
    assert_eq!(read_u32_le(&mem, 16), Errno::NotCapable.as_u16() as u32);
    assert_eq!(read_u64_le(&mem, 608), rights::FD_READ);
    // Hard link, times, stat, unlink, mkdir, rmdir
    assert_eq!(read_u32_le(&mem, 20), 0);
    assert_eq!(read_u32_le(&mem, 24), 0);
    assert_eq!(read_u32_le(&mem, 28), 0);
    assert_eq!(read_u64_le(&mem, 640 + 32), 12);
    assert_eq!(read_u32_le(&mem, 32), 0);
    assert_eq!(read_u32_le(&mem, 36), 0);
    assert_eq!(read_u32_le(&mem, 40), 0);
}

#[cfg(feature = "os-fs")]
#[test]
fn host_dir_fs_mutations_symlinks_and_readdir() {
    let tmp = tempfile::tempdir().unwrap();
    let host_fs = HostDirFs::open_ambient(tmp.path(), true).unwrap();
    host_fs.mkdir("dir_a").unwrap();
    let opened = host_fs
        .open(
            "dir_a/alpha.txt",
            false,
            true,
            wasiverse_wasi_p1::OpenFlags {
                create: true,
                exclusive: true,
                ..Default::default()
            },
            wasiverse_wasi_p1::AccessMode::ReadWrite,
            wasiverse_wasi_p1::FdFlags {
                append: true,
                ..Default::default()
            },
        )
        .unwrap();
    host_fs
        .write(
            opened.handle,
            wasiverse_wasi_p1::WriteTarget::Append,
            b"one",
        )
        .unwrap();
    host_fs
        .write(opened.handle, wasiverse_wasi_p1::WriteTarget::At(0), b"two")
        .unwrap();
    assert_eq!(host_fs.read_at(opened.handle, 0, 16).unwrap(), b"onetwo");
    host_fs.set_size(opened.handle, 3).unwrap();
    assert_eq!(host_fs.stat_handle(opened.handle).unwrap().size, 3);
    host_fs.sync(opened.handle, true).unwrap();
    host_fs.close(opened.handle, true).unwrap();

    host_fs.rename("dir_a/alpha.txt", "dir_a/beta.txt").unwrap();
    host_fs
        .link("dir_a/beta.txt", "dir_a/gamma.txt", true)
        .unwrap();
    host_fs.symlink("beta.txt", "dir_a/sym.txt").unwrap();
    assert_eq!(host_fs.readlink("dir_a/sym.txt").unwrap(), "beta.txt");

    let dir_h = host_fs
        .open(
            "dir_a",
            true,
            true,
            wasiverse_wasi_p1::OpenFlags {
                directory: true,
                ..Default::default()
            },
            wasiverse_wasi_p1::AccessMode::ReadOnly,
            Default::default(),
        )
        .unwrap();
    let page1 = host_fs.readdir_page(dir_h.handle, None, 2).unwrap();
    assert_eq!(page1.entries.len(), 2);
    assert_eq!(page1.entries[0].name, "beta.txt");
    assert_eq!(page1.entries[1].name, "gamma.txt");
    let page2 = host_fs
        .readdir_page(dir_h.handle, page1.next_cursor.as_deref(), 2)
        .unwrap();
    assert_eq!(page2.entries.len(), 1);
    assert_eq!(page2.entries[0].name, "sym.txt");
    assert!(page2.next_cursor.is_none());
    host_fs.close(dir_h.handle, false).unwrap();

    host_fs.unlink("dir_a/sym.txt").unwrap();
    host_fs.unlink("dir_a/gamma.txt").unwrap();
    host_fs.unlink("dir_a/beta.txt").unwrap();
    host_fs.rmdir("dir_a").unwrap();
}

// ---------------------------------------------------------------------------
// 14. Overlapping iovecs cap, MAX_IOVECS rejection, and chunked random_get
// ---------------------------------------------------------------------------

#[test]
fn overlapping_iovecs_capped_invalid_fd_rejected_and_excess_iovecs_refused() {
    let mem_fs = MemFs::new(true, 1024 * 1024);
    let ro_fs = MemFs::new(false, 1024);
    ro_fs.add_file_bytes("ro.txt", b"readonly".to_vec());

    let cfg = WasiConfig {
        stdout_limit: Some(128 * 1024),
        mounts: vec![
            MountSpec {
                guest_path: "/rw".into(),
                writable: true,
                backend: MountBackend::Inline(mem_fs.into_arc()),
                count_calls: true,
            },
            MountSpec {
                guest_path: "/ro".into(),
                writable: false,
                backend: MountBackend::Inline(ro_fs.into_arc()),
                count_calls: true,
            },
        ],
        ..WasiConfig::default()
    };

    // 3 pages = 192 KiB. Page 0 holds results and 1,024 overlapping iovecs at offset 8192
    // pointing to the 64 KiB buffer on page 1 (offset 65536, len 65536 -> 64 MiB logical total).
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pwrite" (func $fd_pwrite (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_get" (func $fd_filestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 3)
      (data (i32.const 1024) "big.bin")
      (data (i32.const 1040) "ro.txt")
      (func (export "_start")
        (local $i i32)
        (local $rw_fd i32)
        (local $ro_fd i32)

        ;; Fill page 1 (65536..131072) with 'A' (65)
        (memory.fill (i32.const 65536) (i32.const 65) (i32.const 65536))

        ;; Build 1,024 overlapping iovecs at offset 8192, each (65536, 65536)
        (local.set $i (i32.const 0))
        (block $done
          (loop $fill
            (br_if $done (i32.ge_u (local.get $i) (i32.const {max_iovs})))
            (i32.store (i32.add (i32.const 8192) (i32.mul (local.get $i) (i32.const 8))) (i32.const 65536))
            (i32.store (i32.add (i32.const 8196) (i32.mul (local.get $i) (i32.const 8))) (i32.const 65536))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $fill)
          )
        )

        ;; Sentinel in nwritten slot for invalid fd test
        (i32.store (i32.const 100) (i32.const 0x12345678))
        ;; 1. Invalid fd with 1,024 overlapping 64 KiB iovecs -> EBADF before copying
        (i32.store (i32.const 0)
          (call $fd_write (i32.const 999) (i32.const 8192) (i32.const {max_iovs}) (i32.const 100)))

        ;; 2. Excess iovs_len (MAX_IOVECS + 1 = 1025) -> EINVAL on write and read
        (i32.store (i32.const 4)
          (call $fd_write (i32.const 1) (i32.const 8192) (i32.const {too_many_iovs}) (i32.const 104)))
        (i32.store (i32.const 8)
          (call $fd_read (i32.const 0) (i32.const 8192) (i32.const {too_many_iovs}) (i32.const 108)))

        ;; 3. Valid stdout with 1,024 overlapping 64 KiB iovecs -> capped to PREAD_CHUNK_BYTES
        (i32.store (i32.const 12)
          (call $fd_write (i32.const 1) (i32.const 8192) (i32.const {max_iovs}) (i32.const 112)))

        ;; 4. Valid writable file on /rw (fd 4, sorted after /ro at fd 3) -> capped write & pwrite
        (drop (call $path_open (i32.const 4) (i32.const 0) (i32.const 1024) (i32.const 7)
          (i32.const {creat}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 116)))
        (local.set $rw_fd (i32.load (i32.const 116)))
        (i32.store (i32.const 16)
          (call $fd_write (local.get $rw_fd) (i32.const 8192) (i32.const {max_iovs}) (i32.const 120)))
        (i32.store (i32.const 20)
          (call $fd_pwrite (local.get $rw_fd) (i32.const 8192) (i32.const {max_iovs}) (i64.const 0) (i32.const 124)))
        (drop (call $fd_filestat_get (local.get $rw_fd) (i32.const 256)))
        (drop (call $fd_close (local.get $rw_fd)))

        ;; 5. Read-only mount file on /ro (fd 3) -> EROFS before copying
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1040) (i32.const 6)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 128)))
        (local.set $ro_fd (i32.load (i32.const 128)))
        (i32.store (i32.const 24)
          (call $fd_write (local.get $ro_fd) (i32.const 8192) (i32.const {max_iovs}) (i32.const 132)))
        (drop (call $fd_close (local.get $ro_fd)))
      )
    )
    "#,
        max_iovs = MAX_IOVECS,
        too_many_iovs = MAX_IOVECS + 1,
        creat = oflags::CREAT,
        r_rw = rights::FILE_RW,
        r_ro = rights::FILE_RO,
    );

    let (res, state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), Errno::Badf.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 100), 0x1234_5678);
    assert_eq!(read_u32_le(&mem, 4), Errno::Inval.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 8), Errno::Inval.as_u16() as u32);
    assert_eq!(read_u32_le(&mem, 12), 0);
    let stdout_nwritten = read_u32_le(&mem, 112) as usize;
    assert_eq!(stdout_nwritten, PREAD_CHUNK_BYTES);
    assert_eq!(state.stdout_total_bytes(), PREAD_CHUNK_BYTES as u64);
    assert_eq!(read_u32_le(&mem, 16), 0);
    assert_eq!(read_u32_le(&mem, 120) as usize, PREAD_CHUNK_BYTES);
    assert_eq!(read_u32_le(&mem, 20), 0);
    assert_eq!(read_u32_le(&mem, 124) as usize, PREAD_CHUNK_BYTES);
    assert_eq!(read_u64_le(&mem, 256 + 32), PREAD_CHUNK_BYTES as u64);
    // Writing through a descriptor opened without FD_WRITE returns EBADF before copying iovecs.
    assert_eq!(read_u32_le(&mem, 24), Errno::Badf.as_u16() as u32);
}

#[test]
fn random_get_chunks_large_requests_within_chunk_cap() {
    let total_req = PREAD_CHUNK_BYTES + 12_345;
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "random_get" (func $random_get (param i32 i32) (result i32)))
      (memory (export "memory") 3)
      (func (export "_start")
        (i32.store (i32.const 0) (call $random_get (i32.const 4096) (i32.const {total_req})))
      )
    )
    "#
    );

    // YieldToHost requests fixed chunks <= PREAD_CHUNK_BYTES rather than one giant allocation.
    let yield_cfg = WasiConfig {
        determinism: Determinism {
            random: RandomMode::YieldToHost,
            ..Determinism::default()
        },
        ..WasiConfig::default()
    };
    let mut chunk_sizes = Vec::new();
    let (res, _, mem) = run_wat_with_host(&wat, yield_cfg, |req| match req {
        WasiHostRequest::RandomGet { len } => {
            assert!(len <= PREAD_CHUNK_BYTES);
            let fill = (chunk_sizes.len() as u8) + 1;
            chunk_sizes.push(len);
            WasiHostReply::RandomBytes(Ok(vec![fill; len]))
        }
        other => panic!("unexpected {other:?}"),
    });
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(chunk_sizes, vec![PREAD_CHUNK_BYTES, 12_345]);
    assert!(mem[4096..4096 + PREAD_CHUNK_BYTES].iter().all(|&b| b == 1));
    assert!(
        mem[4096 + PREAD_CHUNK_BYTES..4096 + total_req]
            .iter()
            .all(|&b| b == 2)
    );

    // Seeded mode produces identical deterministic bytes across two independent runs.
    let seeded_cfg = WasiConfig {
        determinism: Determinism::deterministic([0x5au8; 32]),
        ..WasiConfig::default()
    };
    let (r1, _, m1) = run_wat(&wat, seeded_cfg.clone());
    let (r2, _, m2) = run_wat(&wat, seeded_cfg);
    r1.unwrap();
    r2.unwrap();
    assert_eq!(m1[4096..4096 + total_req], m2[4096..4096 + total_req]);
    assert!(m1[4096..4096 + total_req].iter().any(|&b| b != 0));
}

// ---------------------------------------------------------------------------
// 15. HostDirFs symlink escape rejection (os-fs + unix)
// ---------------------------------------------------------------------------

#[cfg(all(feature = "os-fs", unix))]
#[test]
fn host_dir_fs_rejects_symlink_pointing_outside_granted_root() {
    use std::os::unix::fs::symlink;

    let parent = tempfile::tempdir().unwrap();
    let outside_dir = parent.path().join("outside");
    let granted_dir = parent.path().join("granted");
    std::fs::create_dir(&outside_dir).unwrap();
    std::fs::create_dir(&granted_dir).unwrap();
    let secret_path = outside_dir.join("secret.txt");
    std::fs::write(&secret_path, b"host-secret").unwrap();

    // Plant absolute, relative, and directory escape symlinks inside the granted root.
    symlink(&secret_path, granted_dir.join("abs_escape.txt")).unwrap();
    symlink("../outside/secret.txt", granted_dir.join("rel_escape.txt")).unwrap();
    symlink(&outside_dir, granted_dir.join("dir_escape")).unwrap();

    let host_fs = HostDirFs::open_ambient(&granted_dir, true).unwrap();
    for path in ["abs_escape.txt", "rel_escape.txt", "dir_escape/secret.txt"] {
        assert!(
            host_fs
                .open(
                    path,
                    false,
                    true,
                    wasiverse_wasi_p1::OpenFlags::default(),
                    wasiverse_wasi_p1::AccessMode::ReadOnly,
                    wasiverse_wasi_p1::FdFlags::default(),
                )
                .is_err(),
            "HostDirFs::open must reject escaping symlink {path}"
        );
        assert!(
            host_fs.stat_path(path, true).is_err(),
            "HostDirFs::stat_path must reject escaping symlink {path}"
        );
    }

    // Verify guest path_open with SYMLINK_FOLLOW rejects all three escape paths.
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/grant".into(),
            writable: true,
            backend: MountBackend::Inline(host_fs.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "abs_escape.txt")
      (data (i32.const 1056) "rel_escape.txt")
      (data (i32.const 1088) "dir_escape/secret.txt")
      (func (export "_start")
        (i32.store (i32.const 0)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1024) (i32.const 14)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (i32.store (i32.const 4)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1056) (i32.const 14)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 104)))
        (i32.store (i32.const 8)
          (call $path_open (i32.const 3) (i32.const 1) (i32.const 1088) (i32.const 21)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 108)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
    );
    let (res, state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_ne!(read_u32_le(&mem, 0), 0);
    assert_ne!(read_u32_le(&mem, 4), 0);
    assert_ne!(read_u32_le(&mem, 8), 0);
    assert_eq!(state.open_guest_fds(), 0);
}

// ---------------------------------------------------------------------------
// 16. OutputKeep::Tail cut marker and stdout/stderr dropped_bytes accessors
// ---------------------------------------------------------------------------

#[test]
fn output_keep_tail_emits_cut_marker_and_dropped_bytes() {
    let payload = "0123456789".repeat(10); // 100 bytes
    let err_payload = "abcdefghij".repeat(5); // 50 bytes
    let cfg = WasiConfig {
        stdout_limit: Some(32),
        stderr_limit: Some(24),
        output_keep: OutputKeep::Tail,
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "{payload}")
      (data (i32.const 1280) "{err_payload}")
      (func (export "_start")
        (i32.store (i32.const 200) (i32.const 1024))
        (i32.store (i32.const 204) (i32.const 100))
        (drop (call $fd_write (i32.const 1) (i32.const 200) (i32.const 1) (i32.const 100)))
        (i32.store (i32.const 200) (i32.const 1280))
        (i32.store (i32.const 204) (i32.const 50))
        (drop (call $fd_write (i32.const 2) (i32.const 200) (i32.const 1) (i32.const 104)))
      )
    )
    "#
    );

    let (res, state, _) = run_wat(&wat, cfg);
    res.unwrap();

    let out = state.stdout_bytes();
    let out_marker = b"[68 bytes cut]\n";
    assert_eq!(out.len(), 32);
    assert_eq!(&out[..out_marker.len()], out_marker);
    assert_eq!(
        &out[out_marker.len()..],
        &payload.as_bytes()[68 + out_marker.len()..]
    );
    assert!(state.stdout_truncated());
    assert_eq!(state.stdout_total_bytes(), 100);
    assert_eq!(state.stdout_dropped_bytes(), 68);

    let err = state.stderr_bytes();
    let err_marker = b"[26 bytes cut]\n";
    assert_eq!(err.len(), 24);
    assert_eq!(&err[..err_marker.len()], err_marker);
    assert_eq!(
        &err[err_marker.len()..],
        &err_payload.as_bytes()[26 + err_marker.len()..]
    );
    assert!(state.stderr_truncated());
    assert_eq!(state.stderr_total_bytes(), 50);
    assert_eq!(state.stderr_dropped_bytes(), 26);
}

// ---------------------------------------------------------------------------
// 17. path_rename updates open directory descriptors' rel_path
// ---------------------------------------------------------------------------

#[test]
fn path_rename_updates_open_directory_descriptor_rel_path() {
    let mem_fs = MemFs::new(true, 65536);
    mem_fs.add_file_bytes("dir_a/sub/leaf.txt", b"hello-moved".to_vec());
    mem_fs.add_file_bytes("dir_ab/stay.txt", b"stay".to_vec());

    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(mem_fs.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_rename" (func $path_rename (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "dir_a")
      (data (i32.const 1040) "dir_b")
      (data (i32.const 1056) "dir_a/sub")
      (data (i32.const 1072) "dir_ab")
      (data (i32.const 1088) "sub/leaf.txt")
      (data (i32.const 1104) "leaf.txt")
      (data (i32.const 1120) "stay.txt")
      (func (export "_start")
        (local $dir_a i32)
        (local $sub i32)
        (local $sib i32)
        (local $f i32)

        ;; Open dir_a, dir_a/sub, and sibling dir_ab before rename
        (i32.store (i32.const 16)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 5)
            (i32.const {o_dir}) (i64.const {r_dir}) (i64.const {r_all}) (i32.const 0) (i32.const 100)))
        (local.set $dir_a (i32.load (i32.const 100)))
        (i32.store (i32.const 20)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1056) (i32.const 9)
            (i32.const {o_dir}) (i64.const {r_dir}) (i64.const {r_all}) (i32.const 0) (i32.const 104)))
        (local.set $sub (i32.load (i32.const 104)))
        (i32.store (i32.const 24)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 1072) (i32.const 6)
            (i32.const {o_dir}) (i64.const {r_dir}) (i64.const {r_all}) (i32.const 0) (i32.const 108)))
        (local.set $sib (i32.load (i32.const 108)))

        ;; Rename dir_a -> dir_b while descriptors remain open
        (i32.store (i32.const 0)
          (call $path_rename (i32.const 3) (i32.const 1024) (i32.const 5)
            (i32.const 3) (i32.const 1040) (i32.const 5)))

        ;; Open sub/leaf.txt via the already-open dir_a fd -> must resolve under dir_b
        (i32.store (i32.const 4)
          (call $path_open (local.get $dir_a) (i32.const 0) (i32.const 1088) (i32.const 12)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 112)))
        (local.set $f (i32.load (i32.const 112)))
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 32))
        (drop (call $fd_read (local.get $f) (i32.const 200) (i32.const 1) (i32.const 116)))
        (drop (call $fd_close (local.get $f)))

        ;; Open leaf.txt via the already-open nested dir_a/sub fd -> must resolve under dir_b/sub
        (i32.store (i32.const 8)
          (call $path_open (local.get $sub) (i32.const 0) (i32.const 1104) (i32.const 8)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 120)))
        (local.set $f (i32.load (i32.const 120)))
        (i32.store (i32.const 200) (i32.const 2100))
        (i32.store (i32.const 204) (i32.const 32))
        (drop (call $fd_read (local.get $f) (i32.const 200) (i32.const 1) (i32.const 124)))
        (drop (call $fd_close (local.get $f)))

        ;; Open stay.txt via sibling dir_ab fd -> must remain untouched at dir_ab
        (i32.store (i32.const 12)
          (call $path_open (local.get $sib) (i32.const 0) (i32.const 1120) (i32.const 8)
            (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 128)))
        (local.set $f (i32.load (i32.const 128)))
        (i32.store (i32.const 200) (i32.const 2160))
        (i32.store (i32.const 204) (i32.const 16))
        (drop (call $fd_read (local.get $f) (i32.const 200) (i32.const 1) (i32.const 132)))
        (drop (call $fd_close (local.get $f)))

        (drop (call $fd_close (local.get $dir_a)))
        (drop (call $fd_close (local.get $sub)))
        (drop (call $fd_close (local.get $sib)))
      )
    )
    "#,
        o_dir = oflags::DIRECTORY,
        r_dir = rights::DIR_RW,
        r_all = rights::ALL,
        r_ro = rights::FILE_RO,
    );

    let (res, state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 16), 0);
    assert_eq!(read_u32_le(&mem, 20), 0);
    assert_eq!(read_u32_le(&mem, 24), 0);
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), 0);
    assert_eq!(read_u32_le(&mem, 8), 0);
    assert_eq!(read_u32_le(&mem, 12), 0);
    assert_eq!(read_u32_le(&mem, 116), 11);
    assert_eq!(&mem[2048..2059], b"hello-moved");
    assert_eq!(read_u32_le(&mem, 124), 11);
    assert_eq!(&mem[2100..2111], b"hello-moved");
    assert_eq!(read_u32_le(&mem, 132), 4);
    assert_eq!(&mem[2160..2164], b"stay");
    assert_eq!(state.open_guest_fds(), 0);
}

// ---------------------------------------------------------------------------
// 18. O_APPEND updates fd_tell / FdEntry::File.offset to post-append EOF
// ---------------------------------------------------------------------------

#[test]
fn o_append_write_updates_fd_tell_to_post_append_eof() {
    let mem_fs = MemFs::new(true, 65536);
    mem_fs.add_file_bytes("log.txt", b"0123456789".to_vec());

    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(mem_fs.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };

    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_seek" (func $fd_seek (param i32 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_tell" (func $fd_tell (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "log.txt")
      (data (i32.const 1040) "abc")
      (data (i32.const 1056) "XY")
      (func (export "_start")
        (local $fd i32)
        ;; Open existing 10-byte log.txt with O_APPEND
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 7)
          (i32.const 0) (i64.const {r_rw}) (i64.const 0) (i32.const {f_append}) (i32.const 100)))
        (local.set $fd (i32.load (i32.const 100)))

        ;; Append 3 bytes ("abc") -> fd_tell must advance to 13 (not 3)
        (i32.store (i32.const 200) (i32.const 1040))
        (i32.store (i32.const 204) (i32.const 3))
        (drop (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 104)))
        (drop (call $fd_tell (local.get $fd) (i32.const 128)))

        ;; Seek back to offset 2, then append 2 bytes ("XY") -> fd_tell must advance to 15 (not 4)
        (drop (call $fd_seek (local.get $fd) (i64.const 2) (i32.const {w_set}) (i32.const 136)))
        (i32.store (i32.const 200) (i32.const 1056))
        (i32.store (i32.const 204) (i32.const 2))
        (drop (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 108)))
        (drop (call $fd_tell (local.get $fd) (i32.const 144)))

        ;; Read whole file back from 0
        (drop (call $fd_seek (local.get $fd) (i64.const 0) (i32.const {w_set}) (i32.const 152)))
        (i32.store (i32.const 200) (i32.const 2048))
        (i32.store (i32.const 204) (i32.const 32))
        (drop (call $fd_read (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 112)))
        (drop (call $fd_close (local.get $fd)))
      )
    )
    "#,
        r_rw = rights::FILE_RW,
        f_append = fdflags::APPEND,
        w_set = whence::SET,
    );

    let (res, _, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 104), 3);
    assert_eq!(read_u64_le(&mem, 128), 13);
    assert_eq!(read_u64_le(&mem, 136), 2);
    assert_eq!(read_u32_le(&mem, 108), 2);
    assert_eq!(read_u64_le(&mem, 144), 15);
    assert_eq!(read_u32_le(&mem, 112), 15);
    assert_eq!(&mem[2048..2063], b"0123456789abcXY");
}

// ---------------------------------------------------------------------------
// 19. WasiHostAccess::record_fuel_remaining hook fires before host yields
// ---------------------------------------------------------------------------

#[test]
fn fuel_remaining_hook_records_fuel_before_host_yield() {
    struct FuelTestStore {
        wasi: WasiState,
        slot: Arc<Mutex<PendingSlot>>,
        recorded_fuel: Arc<Mutex<Vec<u64>>>,
    }

    impl WasiHostAccess for FuelTestStore {
        fn wasi(&self) -> &WasiState {
            &self.wasi
        }

        fn wasi_mut(&mut self) -> &mut WasiState {
            &mut self.wasi
        }

        fn record_fuel_remaining(&self, remaining: u64) {
            self.recorded_fuel.lock().unwrap().push(remaining);
        }

        fn yield_host(
            &self,
            req: WasiHostRequest,
        ) -> Pin<Box<dyn Future<Output = WasiHostReply> + Send>> {
            Box::pin(YieldFuture {
                slot: Arc::clone(&self.slot),
                req: Some(req),
            })
        }
    }

    let mut engine_cfg = Config::new();
    engine_cfg.consume_fuel(true);
    let engine = Engine::new(&engine_cfg).unwrap();
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "clock_time_get" (func $clock_time_get (param i32 i64 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (local $i i32)
        (block $done
          (loop $spin
            (br_if $done (i32.ge_u (local.get $i) (i32.const 10)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $spin)
          )
        )
        (drop (call $clock_time_get (i32.const {realtime}) (i64.const 0) (i32.const 0)))
      )
    )
    "#,
        realtime = clockid::REALTIME,
    );
    let wasm = wat::parse_str(&wat).unwrap();
    let module = Module::new(&engine, &wasm).unwrap();
    let mut linker: Linker<FuelTestStore> = Linker::new(&engine);
    register_wasi_p1(&mut linker).unwrap();

    let slot = Arc::new(Mutex::new(PendingSlot {
        request: None,
        reply: None,
    }));
    let recorded_fuel = Arc::new(Mutex::new(Vec::new()));
    let wasi = WasiState::new(WasiConfig {
        determinism: Determinism {
            clocks: ClockMode::YieldToHost,
            ..Determinism::default()
        },
        ..WasiConfig::default()
    })
    .unwrap();
    let mut store = Store::new(
        &engine,
        FuelTestStore {
            wasi,
            slot: Arc::clone(&slot),
            recorded_fuel: Arc::clone(&recorded_fuel),
        },
    );
    store.set_fuel(10_000).unwrap();

    let waker = Waker::noop();
    let mut cx = Context::from_waker(waker);
    let instance = {
        let mut fut = Box::pin(linker.instantiate_async(&mut store, &module));
        match fut.as_mut().poll(&mut cx) {
            Poll::Ready(Ok(inst)) => inst,
            other => panic!("unexpected instantiate result: {other:?}"),
        }
    };
    let start = instance
        .get_typed_func::<(), ()>(&mut store, "_start")
        .unwrap();
    let mut fut = Box::pin(start.call_async(&mut store, ()));
    loop {
        match fut.as_mut().poll(&mut cx) {
            Poll::Ready(res) => {
                res.unwrap();
                break;
            }
            Poll::Pending => {
                let req = slot.lock().unwrap().request.take().unwrap();
                assert!(matches!(req, WasiHostRequest::ClockTimeGet { .. }));
                // Fuel hook must have fired BEFORE the fiber suspended.
                let recorded = recorded_fuel.lock().unwrap();
                assert_eq!(recorded.len(), 1);
                assert!(recorded[0] > 0 && recorded[0] < 10_000);
                slot.lock().unwrap().reply = Some(WasiHostReply::ClockTime(Ok(42_000)));
            }
        }
    }
}

#[test]
fn stdio_fds_report_unknown_filetype_not_tty() {
    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "fd_fdstat_get" (func $fd_fdstat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_get" (func $fd_filestat_get (param i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        ;; Pre-fill buffers with 0xff to ensure zero bytes are actually written.
        (memory.fill (i32.const 0) (i32.const 255) (i32.const 512))
        (i32.store (i32.const 400) (call $fd_fdstat_get (i32.const 0) (i32.const 0)))
        (i32.store (i32.const 404) (call $fd_fdstat_get (i32.const 1) (i32.const 32)))
        (i32.store (i32.const 408) (call $fd_fdstat_get (i32.const 2) (i32.const 64)))
        (i32.store (i32.const 412) (call $fd_filestat_get (i32.const 0) (i32.const 128)))
        (i32.store (i32.const 416) (call $fd_filestat_get (i32.const 1) (i32.const 200)))
        (i32.store (i32.const 420) (call $fd_filestat_get (i32.const 2) (i32.const 272)))
      )
    )
    "#;
    let (res, _wasi, mem) =
        run_wat_with_host(wat, WasiConfig::default(), |_| panic!("no host calls"));
    res.expect("_start should succeed");
    for rc_off in [400usize, 404, 408, 412, 416, 420] {
        let rc = i32::from_le_bytes(mem[rc_off..rc_off + 4].try_into().unwrap());
        assert_eq!(rc, 0, "syscall at {rc_off} must return Success");
    }
    // fd_fdstat_get filetype byte at offset 0 for fds 0, 1, 2 -> FileType::Unknown (0)
    assert_eq!(mem[0], 0);
    assert_eq!(mem[32], 0);
    assert_eq!(mem[64], 0);
    // fd_filestat_get filetype byte at offset +16 for fds 0, 1, 2 -> FileType::Unknown (0)
    assert_eq!(mem[128 + 16], 0);
    assert_eq!(mem[200 + 16], 0);
    assert_eq!(mem[272 + 16], 0);
}

#[test]
fn mem_fs_grow_then_truncate_reclaims_capacity_within_staged_budget() {
    let budget = StagedByteBudget::new(64 * 1024);
    let mem_fs = MemFs::with_budget(true, budget.clone());
    let create_rw = OpenFlags {
        create: true,
        ..OpenFlags::default()
    };

    // Grow 24 files via incremental writes (so Vec::capacity() doubles past logical len), then
    // truncate each to 1 KiB. Under len-only accounting without shrink_to_fit, 24 files retaining
    // 32 KiB+ backing vectors would exceed 768 KiB of live heap; with capacity accounting and
    // reclaim on truncate, live staged bytes stay strictly within the 64 KiB cap.
    let chunk = vec![b'x'; 5 * 1024 + 13];
    let mut handles = Vec::new();
    for i in 0..24 {
        let name = format!("f{i}.bin");
        let h = mem_fs
            .open(
                &name,
                false,
                true,
                create_rw,
                AccessMode::ReadWrite,
                FdFlags::default(),
            )
            .unwrap()
            .handle;
        mem_fs.write(h, WriteTarget::At(0), &chunk).unwrap();
        mem_fs
            .write(h, WriteTarget::At(chunk.len() as u64), &chunk)
            .unwrap();
        mem_fs
            .write(h, WriteTarget::At((chunk.len() * 2) as u64), &chunk)
            .unwrap();
        assert!(budget.used() <= budget.limit());
        assert!(budget.used() >= chunk.len() * 3);

        // Attempting to exceed the 64 KiB cap in another file must fail with EFBIG.
        let h2 = mem_fs
            .open(
                "overflow.bin",
                false,
                true,
                create_rw,
                AccessMode::ReadWrite,
                FdFlags::default(),
            )
            .unwrap()
            .handle;
        assert_eq!(
            mem_fs.set_size(h2, 60 * 1024).unwrap_err().errno,
            Errno::Fbig
        );
        mem_fs.close(h2, true).unwrap();
        mem_fs.unlink("overflow.bin").unwrap();

        // Truncating to 1 KiB must shrink backing capacity so 24 files coexist under 64 KiB.
        mem_fs.set_size(h, 1024).unwrap();
        handles.push(h);
    }
    assert!(
        budget.used() <= 32 * 1024,
        "24 truncated 1 KiB files must hold <= 32 KiB live capacity, got {}",
        budget.used()
    );
    for h in handles {
        mem_fs.set_size(h, 0).unwrap();
        mem_fs.close(h, true).unwrap();
    }
    assert_eq!(budget.used(), 0);
}

#[test]
fn zip_fs_decompressed_buffers_respect_shared_staged_budget() {
    let payload = vec![b'A'; 32 * 1024];
    let archive = build_zip_bytes(&[
        ("a.txt", &payload, CompressionMethod::Deflated),
        ("b.txt", &payload, CompressionMethod::Deflated),
    ]);
    // Budget fits one 32 KiB decompressed file, not two simultaneously.
    let budget = StagedByteBudget::new(40 * 1024);
    let zfs = ZipFs::from_bytes_with_budget(archive, budget.clone()).unwrap();

    let h1 = zfs
        .open(
            "a.txt",
            false,
            true,
            OpenFlags::default(),
            AccessMode::ReadOnly,
            FdFlags::default(),
        )
        .unwrap()
        .handle;
    assert!(budget.used() >= 32 * 1024 && budget.used() <= 40 * 1024);

    // Opening a second deflated file simultaneously must fail with EFBIG.
    let err = zfs
        .open(
            "b.txt",
            false,
            true,
            OpenFlags::default(),
            AccessMode::ReadOnly,
            FdFlags::default(),
        )
        .unwrap_err();
    assert_eq!(err.errno, Errno::Fbig);

    // Closing the first handle releases its buffer so the second file can now open.
    zfs.close(h1, false).unwrap();
    assert_eq!(budget.used(), 0);
    let h2 = zfs
        .open(
            "b.txt",
            false,
            true,
            OpenFlags::default(),
            AccessMode::ReadOnly,
            FdFlags::default(),
        )
        .unwrap()
        .handle;
    assert_eq!(zfs.read_at(h2, 0, 16).unwrap(), vec![b'A'; 16]);
    zfs.close(h2, false).unwrap();
    assert_eq!(budget.used(), 0);
}

#[test]
fn sort_readdir_sorts_across_multiple_pages_from_unsorted_provider() {
    struct UnsortedPagedFs {
        names: Vec<String>,
    }

    impl HandleFs for UnsortedPagedFs {
        fn open(
            &self,
            path: &str,
            _folder_only: bool,
            _follow_symlinks: bool,
            _open_flags: OpenFlags,
            _access: AccessMode,
            _fd_flags: FdFlags,
        ) -> Result<OpenedHandle, FsError> {
            if path.is_empty() {
                Ok(OpenedHandle {
                    handle: 1,
                    stat: FileStat::directory(1, 0),
                })
            } else {
                Err(FsError::errno(Errno::NoEnt))
            }
        }

        fn read_at(&self, _: FsHandle, _: u64, _: usize) -> Result<Vec<u8>, FsError> {
            Err(FsError::errno(Errno::IsDir))
        }
        fn write(&self, _: FsHandle, _: WriteTarget, _: &[u8]) -> Result<u64, FsError> {
            Err(FsError::errno(Errno::Perm))
        }
        fn set_size(&self, _: FsHandle, _: u64) -> Result<(), FsError> {
            Err(FsError::errno(Errno::Perm))
        }
        fn set_flags(&self, _: FsHandle, _: FdFlags) -> Result<(), FsError> {
            Ok(())
        }
        fn stat_handle(&self, _: FsHandle) -> Result<FileStat, FsError> {
            Ok(FileStat::directory(1, 0))
        }
        fn sync(&self, _: FsHandle, _: bool) -> Result<(), FsError> {
            Ok(())
        }
        fn close(&self, _: FsHandle, _: bool) -> Result<(), FsError> {
            Ok(())
        }
        fn readdir_page(
            &self,
            _handle: FsHandle,
            cursor: Option<&str>,
            max_entries: usize,
        ) -> Result<DirPage, FsError> {
            let start = cursor.and_then(|c| c.parse::<usize>().ok()).unwrap_or(0);
            let end = (start + max_entries.min(64)).min(self.names.len());
            let entries = self.names[start..end]
                .iter()
                .enumerate()
                .map(|(i, n)| DirEntry {
                    name: n.clone(),
                    file_type: FileType::RegularFile,
                    ino: (start + i + 10) as u64,
                })
                .collect();
            let next_cursor = if end < self.names.len() {
                Some(end.to_string())
            } else {
                None
            };
            Ok(DirPage {
                entries,
                next_cursor,
            })
        }
        fn stat_path(&self, _: &str, _: bool) -> Result<FileStat, FsError> {
            Ok(FileStat::directory(1, 0))
        }
        fn mkdir(&self, _: &str) -> Result<(), FsError> {
            Err(FsError::errno(Errno::Perm))
        }
        fn unlink(&self, _: &str) -> Result<(), FsError> {
            Err(FsError::errno(Errno::Perm))
        }
        fn rmdir(&self, _: &str) -> Result<(), FsError> {
            Err(FsError::errno(Errno::Perm))
        }
        fn rename(&self, _: &str, _: &str) -> Result<(), FsError> {
            Err(FsError::errno(Errno::Perm))
        }
    }

    // 320 entries in reverse order spanning 5 provider pages (64 entries each).
    let names: Vec<String> = (0..320).rev().map(|i| format!("entry_{i:04}")).collect();
    let provider = Arc::new(UnsortedPagedFs { names });
    let cfg = WasiConfig {
        mounts: vec![MountSpec::new(
            "/dir",
            false,
            MountBackend::Inline(provider),
        )],
        determinism: Determinism {
            sort_readdir: true,
            ..Determinism::default()
        },
        ..WasiConfig::default()
    };

    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "fd_readdir" (func $fd_readdir (param i32 i32 i32 i64 i32) (result i32)))
      (memory (export "memory") 2)
      (func (export "_start")
        (i32.store (i32.const 0) (call $fd_readdir (i32.const 3) (i32.const 1024) (i32.const 65536) (i64.const 0) (i32.const 4)))
      )
    )
    "#;
    let (res, _, mem) = run_wat(wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    let bufused = read_u32_le(&mem, 4) as usize;
    let mut pos = 1024usize;
    let end = 1024 + bufused;
    let mut seen = Vec::new();
    while pos + 24 <= end {
        let name_len = read_u32_le(&mem, pos + 16) as usize;
        pos += 24;
        if pos + name_len > end {
            break;
        }
        let name = String::from_utf8(mem[pos..pos + name_len].to_vec()).unwrap();
        pos += name_len;
        if name != "." && name != ".." {
            seen.push(name);
        }
    }
    assert_eq!(seen.len(), 320);
    let expected: Vec<String> = (0..320).map(|i| format!("entry_{i:04}")).collect();
    assert_eq!(seen, expected);
}

#[test]
fn each_name_a_climb_looks_at_counts_against_the_file_call_limit() {
    // One stat of `a/b/c/../../..` asks the mount for the three names it climbs out of, and
    // then for the folder it names: four file calls.
    for (limit, done) in [(3, false), (4, true)] {
        let fs = MemFs::new(false, 4096);
        fs.add_dir("a/b/c");
        let cfg = WasiConfig {
            max_file_calls: Some(limit),
            mounts: vec![MountSpec::new(
                "/w",
                false,
                MountBackend::Inline(fs.into_arc()),
            )],
            ..WasiConfig::default()
        };
        let rows: &[(&str, &[&str])] = &[("stat", &["a/b/c/../../.."])];
        let (res, state, _) = run_wat(&rows_wat(rows), cfg);
        let calls: u64 = state.file_record().calls.values().sum();
        if done {
            res.unwrap();
            assert_eq!(calls, 4);
        } else {
            let err = res.expect_err("the climb must reach the limit");
            assert!(matches!(
                err.downcast_ref::<WasiExit>(),
                Some(WasiExit::OutOfFileCalls)
            ));
            assert_eq!(calls, 3);
        }
    }
}

#[test]
fn builtin_mounts_do_not_consume_max_file_calls_budget() {
    let stdlib = MemFs::new(false, 4096);
    stdlib.add_file_bytes("mod.py", b"x = 1".to_vec());
    let user = MemFs::new(false, 4096);
    user.add_file_bytes("a.txt", b"hi".to_vec());

    let cfg = WasiConfig {
        max_file_calls: Some(2),
        mounts: vec![
            MountSpec::builtin("/lib", MountBackend::Inline(stdlib.into_arc())),
            MountSpec::new("/work", false, MountBackend::Inline(user.into_arc())),
        ],
        ..WasiConfig::default()
    };

    // Preopens sort alphabetically: fd 3 = /lib (builtin), fd 4 = /work (counted).
    // Pre-fill offsets 0 and 4 with 0xdeadbeef so zero-initialized memory cannot mask an early
    // OutOfFileCalls trap on /lib, and write sentinel 0xcafebabe at offset 16 only after the
    // 2nd /work stat succeeds.
    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $stat (param i32 i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 100) "mod.py")
      (data (i32.const 120) "a.txt")
      (func (export "_start")
        (local $i i32)
        (i32.store (i32.const 0) (i32.const -1))
        (i32.store (i32.const 4) (i32.const -1))
        (loop $l
          (drop (call $stat (i32.const 3) (i32.const 0) (i32.const 100) (i32.const 6) (i32.const 256)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br_if $l (i32.lt_u (local.get $i) (i32.const 5)))
        )
        (i32.store (i32.const 0) (call $stat (i32.const 4) (i32.const 0) (i32.const 120) (i32.const 5) (i32.const 256)))
        (i32.store (i32.const 4) (call $stat (i32.const 4) (i32.const 0) (i32.const 120) (i32.const 5) (i32.const 256)))
        (i32.store (i32.const 16) (i32.const 0xcafebabe))
        (i32.store (i32.const 8) (call $stat (i32.const 4) (i32.const 0) (i32.const 120) (i32.const 5) (i32.const 256)))
      )
    )
    "#;
    let (res, state, mem) = run_wat(wat, cfg);
    let err = res.expect_err("3rd call on counted user mount must hit max_file_calls");
    assert!(matches!(
        err.downcast_ref::<WasiExit>(),
        Some(WasiExit::OutOfFileCalls)
    ));
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), 0);
    assert_eq!(
        read_u32_le(&mem, 16),
        0xcafebabe,
        "must complete 5 built-in /lib stats plus 2 /work stats before hitting max_file_calls"
    );
    let total_calls: u64 = state.file_record().calls.values().sum();
    assert_eq!(total_calls, 2);
}

#[test]
fn readonly_mount_refuses_every_mutating_syscall_with_eperm_and_nested_mount_blocked() {
    let ro = MemFs::new(false, 4096);
    ro.add_file_bytes("keep.txt", b"safe".to_vec());
    ro.add_dir("sub");
    let rw_root = MemFs::new(true, 4096);
    rw_root.add_file_bytes("top.txt", b"ok".to_vec());
    let nested = MemFs::new(true, 4096);
    nested.add_file_bytes("secret.txt", b"hidden".to_vec());

    let cfg = WasiConfig {
        mounts: vec![
            // Sorted: fd 3 = "/", fd 4 = "/ro", fd 5 = "/secret"
            MountSpec::new("/", true, MountBackend::Inline(rw_root.into_arc())),
            MountSpec::new("/ro", false, MountBackend::Inline(ro.into_arc())),
            MountSpec::new("/secret", true, MountBackend::Inline(nested.into_arc())),
        ],
        ..WasiConfig::default()
    };

    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "path_create_directory" (func $mkdir (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_unlink_file" (func $unlink (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_remove_directory" (func $rmdir (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_rename" (func $rename (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_symlink" (func $symlink (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_link" (func $link (param i32 i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_set_times" (func $set_times (param i32 i32 i32 i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $stat (param i32 i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 100) "newdir")
      (data (i32.const 120) "keep.txt")
      (data (i32.const 140) "sub")
      (data (i32.const 160) "moved.txt")
      (data (i32.const 180) "link.txt")
      (data (i32.const 200) "secret/secret.txt")
      (data (i32.const 240) "2026-12-14T10:00.log")
      (func (export "_start")
        ;; Every mutation on /ro (fd 4) must return EPERM (63)
        (i32.store (i32.const 0) (call $mkdir (i32.const 4) (i32.const 100) (i32.const 6)))
        (i32.store (i32.const 4) (call $unlink (i32.const 4) (i32.const 120) (i32.const 8)))
        (i32.store (i32.const 8) (call $rmdir (i32.const 4) (i32.const 140) (i32.const 3)))
        (i32.store (i32.const 12) (call $rename (i32.const 4) (i32.const 120) (i32.const 8) (i32.const 4) (i32.const 160) (i32.const 9)))
        (i32.store (i32.const 16) (call $symlink (i32.const 120) (i32.const 8) (i32.const 4) (i32.const 180) (i32.const 8)))
        (i32.store (i32.const 20) (call $link (i32.const 4) (i32.const 0) (i32.const 120) (i32.const 8) (i32.const 4) (i32.const 180) (i32.const 8)))
        (i32.store (i32.const 24) (call $set_times (i32.const 4) (i32.const 0) (i32.const 120) (i32.const 8) (i64.const 1000) (i64.const 1000) (i32.const 5)))
        ;; Crossing from / (fd 3) into nested mount /secret must return EPERM (63)
        (i32.store (i32.const 28) (call $stat (i32.const 3) (i32.const 0) (i32.const 200) (i32.const 17) (i32.const 512)))
        ;; Creating a directory with a colon in its name on / (fd 3) must succeed
        (i32.store (i32.const 32) (call $mkdir (i32.const 3) (i32.const 240) (i32.const 20)))
      )
    )
    "#;
    let (res, state, mem) = run_wat(wat, cfg);
    res.unwrap();
    let eperm = Errno::Perm.as_u16() as u32;
    for off in [0, 4, 8, 12, 16, 20, 24, 28] {
        assert_eq!(
            read_u32_le(&mem, off),
            eperm,
            "expected EPERM at offset {off}"
        );
    }
    assert_eq!(read_u32_le(&mem, 32), 0);
    assert_eq!(state.file_record().refused_total, 7);
}

#[cfg(feature = "os-fs")]
#[test]
fn host_dir_fs_supports_dir_set_times_link_follow_and_colon_on_unix() {
    let tmp = tempfile::tempdir().unwrap();
    std::fs::create_dir(tmp.path().join("subdir")).unwrap();
    std::fs::write(tmp.path().join("target.txt"), b"hello").unwrap();
    let host = HostDirFs::open_ambient(tmp.path(), true).unwrap();

    // Directory set_times works on both path and open directory handle.
    let target_ns = 1_700_000_000_000_000_000u64;
    host.set_times(
        Some("subdir"),
        None,
        true,
        TimeSpec::TimestampNs(target_ns),
        TimeSpec::TimestampNs(target_ns),
    )
    .unwrap();
    let st = host.stat_path("subdir", true).unwrap();
    assert_eq!(st.mtim_ns / 1_000_000_000, target_ns / 1_000_000_000);

    let dir_h = host
        .open(
            "subdir",
            true,
            true,
            OpenFlags {
                directory: true,
                ..OpenFlags::default()
            },
            AccessMode::ReadOnly,
            FdFlags::default(),
        )
        .unwrap()
        .handle;
    let target_ns2 = 1_710_000_000_000_000_000u64;
    host.set_times(
        None,
        Some(dir_h),
        true,
        TimeSpec::TimestampNs(target_ns2),
        TimeSpec::TimestampNs(target_ns2),
    )
    .unwrap();
    let st2 = host.stat_handle(dir_h).unwrap();
    assert_eq!(st2.mtim_ns / 1_000_000_000, target_ns2 / 1_000_000_000);
    host.close(dir_h, false).unwrap();

    // Absolute symlink target must be refused with EPERM.
    assert_eq!(
        host.symlink("/etc/passwd", "bad_abs").unwrap_err().errno,
        Errno::Perm
    );

    // Relative symlink + hard link with follow_symlinks=true links the target regular file.
    host.symlink("target.txt", "sym_to_target").unwrap();
    host.link("sym_to_target", "hard_to_target", true).unwrap();
    let hard_meta = host.stat_path("hard_to_target", false).unwrap();
    let target_meta = host.stat_path("target.txt", false).unwrap();
    assert_eq!(hard_meta.file_type, FileType::RegularFile);
    assert_eq!(hard_meta.ino, target_meta.ino);

    #[cfg(unix)]
    {
        // Colons are plain filename characters on POSIX host mounts.
        let fh = host
            .open(
                "2026-12-14T10:00.log",
                false,
                true,
                OpenFlags {
                    create: true,
                    ..OpenFlags::default()
                },
                AccessMode::ReadWrite,
                FdFlags::default(),
            )
            .unwrap()
            .handle;
        host.write(fh, WriteTarget::At(0), b"ok").unwrap();
        host.close(fh, true).unwrap();
        assert_eq!(
            std::fs::read(tmp.path().join("2026-12-14T10:00.log")).unwrap(),
            b"ok"
        );
    }
}

#[test]
fn fd_read_and_fd_readdir_rights_enforced_on_memfs_and_host_dir_fs() {
    // 1. On MemFs: open file with FD_WRITE only (no FD_READ) -> fd_read and fd_pread MUST return EBADF.
    //    Also strip FD_READDIR from a directory fd via fd_fdstat_set_rights -> fd_readdir MUST return ENOTCAPABLE.
    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "path_open"
        (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read"
        (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pread"
        (func $fd_pread (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_fdstat_set_rights"
        (func $set_rights (param i32 i64 i64) (result i32)))
      (import "wasi_snapshot_preview1" "fd_readdir"
        (func $fd_readdir (param i32 i32 i32 i64 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 100) "secret.txt")
      (data (i32.const 120) "sub")
      (func (export "_start")
        ;; Open secret.txt with FD_WRITE (64) only -> fd stored at 200.
        (i32.store (i32.const 0)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 100) (i32.const 10)
            (i32.const 0) (i64.const 64) (i64.const 0) (i32.const 0) (i32.const 200)))
        ;; iovec at 300 -> buf at 400, len 16
        (i32.store (i32.const 300) (i32.const 400))
        (i32.store (i32.const 304) (i32.const 16))
        (i32.store (i32.const 4)
          (call $fd_read (i32.load (i32.const 200)) (i32.const 300) (i32.const 1) (i32.const 204)))
        (i32.store (i32.const 8)
          (call $fd_pread (i32.load (i32.const 200)) (i32.const 300) (i32.const 1) (i64.const 0) (i32.const 208)))
        ;; Open directory `sub` with default dir rights (including FD_READDIR = 16384) -> fd at 212.
        (i32.store (i32.const 12)
          (call $path_open (i32.const 3) (i32.const 0) (i32.const 120) (i32.const 3)
            (i32.const 2) (i64.const 16384) (i64.const 0) (i32.const 0) (i32.const 212)))
        ;; First readdir succeeds (errno 0 at offset 16).
        (i32.store (i32.const 16)
          (call $fd_readdir (i32.load (i32.const 212)) (i32.const 512) (i32.const 256) (i64.const 0) (i32.const 216)))
        ;; Strip all rights (0) on directory fd, then readdir MUST return ENOTCAPABLE (76).
        (i32.store (i32.const 20)
          (call $set_rights (i32.load (i32.const 212)) (i64.const 0) (i64.const 0)))
        (i32.store (i32.const 24)
          (call $fd_readdir (i32.load (i32.const 212)) (i32.const 512) (i32.const 256) (i64.const 0) (i32.const 220)))
        ;; Also strip FD_READDIR on the preopen directory fd 3 itself and verify ENOTCAPABLE.
        (i32.store (i32.const 28)
          (call $set_rights (i32.const 3) (i64.const 0) (i64.const 0)))
        (i32.store (i32.const 32)
          (call $fd_readdir (i32.const 3) (i32.const 512) (i32.const 256) (i64.const 0) (i32.const 224)))
      )
    )
    "#;

    let mem_fs = MemFs::new(true, 64 * 1024);
    mem_fs.add_file_bytes("secret.txt", b"top-secret".to_vec());
    mem_fs.add_dir("sub");
    mem_fs.add_file_bytes("sub/inside.txt", b"ok".to_vec());
    let cfg = WasiConfig {
        mounts: vec![MountSpec::new(
            "/work",
            true,
            MountBackend::Inline(mem_fs.into_arc()),
        )],
        ..WasiConfig::default()
    };
    let (res, _state, mem) = run_wat(wat, cfg);
    assert!(res.is_ok(), "MemFs rights test failed: {res:?}");
    assert_eq!(read_u32_le(&mem, 0), 0, "write-only path_open must succeed");
    assert_eq!(
        read_u32_le(&mem, 4),
        Errno::Badf.as_u16() as u32,
        "fd_read without FD_READ right on MemFs must return EBADF"
    );
    assert_eq!(
        read_u32_le(&mem, 8),
        Errno::Badf.as_u16() as u32,
        "fd_pread without FD_READ right on MemFs must return EBADF"
    );
    assert_eq!(read_u32_le(&mem, 12), 0);
    assert_eq!(read_u32_le(&mem, 16), 0);
    assert_eq!(read_u32_le(&mem, 20), 0);
    assert_eq!(
        read_u32_le(&mem, 24),
        Errno::NotCapable.as_u16() as u32,
        "fd_readdir on dir without FD_READDIR right must return ENOTCAPABLE"
    );
    assert_eq!(read_u32_le(&mem, 28), 0);
    assert_eq!(
        read_u32_le(&mem, 32),
        Errno::NotCapable.as_u16() as u32,
        "fd_readdir on preopen without FD_READDIR right must return ENOTCAPABLE"
    );

    #[cfg(feature = "os-fs")]
    {
        let tmp = tempfile::TempDir::new().unwrap();
        std::fs::write(tmp.path().join("secret.txt"), b"top-secret").unwrap();
        std::fs::create_dir(tmp.path().join("sub")).unwrap();
        std::fs::write(tmp.path().join("sub").join("inside.txt"), b"ok").unwrap();
        let host = HostDirFs::open_ambient(tmp.path(), true).unwrap();
        let cfg_host = WasiConfig {
            mounts: vec![MountSpec::new(
                "/work",
                true,
                MountBackend::Inline(Arc::new(host)),
            )],
            ..WasiConfig::default()
        };
        let (res_h, _state_h, mem_h) = run_wat(wat, cfg_host);
        assert!(res_h.is_ok(), "HostDirFs rights test failed: {res_h:?}");
        assert_eq!(read_u32_le(&mem_h, 0), 0);
        assert_eq!(read_u32_le(&mem_h, 4), Errno::Badf.as_u16() as u32);
        assert_eq!(read_u32_le(&mem_h, 8), Errno::Badf.as_u16() as u32);
        assert_eq!(read_u32_le(&mem_h, 24), Errno::NotCapable.as_u16() as u32);
        assert_eq!(read_u32_le(&mem_h, 32), Errno::NotCapable.as_u16() as u32);
    }
}

// ---------------------------------------------------------------------------
// A write stores the whole of its first buffer, however long
// ---------------------------------------------------------------------------

const BIG: usize = 1 << 20;
const BIG_SRC: usize = 0x10_0000;
const BIG_BACK: usize = 0x20_0000;

/// A module that fills 1 MiB with a pattern, leaves `body` to write it, and keeps its results in
/// the first page. `$fd` is the open file `big.bin` under `/work`.
fn big_write_wat(body: &str) -> String {
    format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pwrite" (func $fd_pwrite (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_pread" (func $fd_pread (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_seek" (func $fd_seek (param i32 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_tell" (func $fd_tell (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_get" (func $fd_filestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 80)
      (data (i32.const 1024) "big.bin")
      (func (export "_start")
        (local $i i32)
        (local $fd i32)
        (local $total i32)
        (local $n i32)
        ;; A pattern that repeats nowhere near a piece's length, so a piece stored out of place shows.
        (block $filled
          (loop $fill
            (br_if $filled (i32.ge_u (local.get $i) (i32.const {words})))
            (i32.store
              (i32.add (i32.const {src}) (i32.shl (local.get $i) (i32.const 2)))
              (i32.mul (i32.add (local.get $i) (i32.const 1)) (i32.const 0x9E3779B1)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $fill)
          )
        )
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 7)
          (i32.const {creat}) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 96)))
        (local.set $fd (i32.load (i32.const 96)))
        ;; One buffer, the whole pattern.
        (i32.store (i32.const 200) (i32.const {src}))
        (i32.store (i32.const 204) (i32.const {big}))
        {body}
      )
    )
    "#,
        words = BIG / 4,
        src = BIG_SRC,
        big = BIG,
        creat = oflags::CREAT,
        r_rw = rights::FILE_RW,
    )
}

fn big_pattern() -> Vec<u8> {
    (0..BIG as u32 / 4)
        .flat_map(|i| (i + 1).wrapping_mul(0x9E37_79B1).to_le_bytes())
        .collect()
}

#[test]
fn a_write_stores_the_whole_of_its_first_buffer() {
    let cfg = WasiConfig {
        stdout_limit: Some(8 * BIG),
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(MemFs::new(true, 8 * BIG).into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let body = format!(
        r#"
        (i32.store (i32.const 0) (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 100)))
        (drop (call $fd_tell (local.get $fd) (i32.const 128)))
        ;; The same buffer again, five bytes in, by offset: the descriptor's place stays.
        (i32.store (i32.const 4)
          (call $fd_pwrite (local.get $fd) (i32.const 200) (i32.const 1) (i64.const 5) (i32.const 104)))
        (drop (call $fd_tell (local.get $fd) (i32.const 136)))
        (drop (call $fd_filestat_get (local.get $fd) (i32.const 256)))
        ;; Read the file back, a piece a call.
        (drop (call $fd_seek (local.get $fd) (i64.const 0) (i32.const {w_set}) (i32.const 152)))
        (block $eof
          (loop $more
            (i32.store (i32.const 216) (i32.add (i32.const {back}) (local.get $total)))
            (i32.store (i32.const 220) (i32.const {big}))
            (br_if $eof (call $fd_read (local.get $fd) (i32.const 216) (i32.const 1) (i32.const 160)))
            (local.set $n (i32.load (i32.const 160)))
            (br_if $eof (i32.eqz (local.get $n)))
            (local.set $total (i32.add (local.get $total) (local.get $n)))
            (br $more)
          )
        )
        (i32.store (i32.const 108) (local.get $total))
        (drop (call $fd_close (local.get $fd)))
        ;; Standard output takes the whole buffer as well.
        (i32.store (i32.const 8) (call $fd_write (i32.const 1) (i32.const 200) (i32.const 1) (i32.const 112)))
        ;; Two long buffers: the first is stored whole and the call stops there.
        (i32.store (i32.const 204) (i32.const 100000))
        (i32.store (i32.const 208) (i32.const {src}))
        (i32.store (i32.const 212) (i32.const 100000))
        (i32.store (i32.const 12) (call $fd_write (i32.const 1) (i32.const 200) (i32.const 2) (i32.const 116)))
        ;; A short buffer and a long one: gathered together, up to one piece.
        (i32.store (i32.const 204) (i32.const 10))
        (i32.store (i32.const 16) (call $fd_write (i32.const 1) (i32.const 200) (i32.const 2) (i32.const 120)))
        "#,
        w_set = whence::SET,
        back = BIG_BACK,
        big = BIG,
        src = BIG_SRC,
    );
    let (res, state, mem) = run_wat(&big_write_wat(&body), cfg);
    res.unwrap();
    let pattern = big_pattern();
    assert_eq!(&mem[BIG_SRC..BIG_SRC + BIG], &pattern[..]);

    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(
        read_u32_le(&mem, 100) as usize,
        BIG,
        "fd_write stored less than it was given"
    );
    assert_eq!(read_u64_le(&mem, 128), BIG as u64);
    assert_eq!(read_u32_le(&mem, 4), 0);
    assert_eq!(
        read_u32_le(&mem, 104) as usize,
        BIG,
        "fd_pwrite stored less than it was given"
    );
    assert_eq!(read_u64_le(&mem, 136), BIG as u64);
    assert_eq!(read_u64_le(&mem, 256 + 32), (BIG + 5) as u64);
    assert_eq!(read_u32_le(&mem, 108) as usize, BIG + 5);
    assert_eq!(&mem[BIG_BACK..BIG_BACK + 5], &pattern[..5]);
    assert!(
        mem[BIG_BACK + 5..BIG_BACK + 5 + BIG] == pattern[..],
        "the file is not the buffer"
    );

    assert_eq!(read_u32_le(&mem, 8), 0);
    assert_eq!(read_u32_le(&mem, 112) as usize, BIG);
    assert_eq!(read_u32_le(&mem, 12), 0);
    assert_eq!(read_u32_le(&mem, 116), 100_000);
    assert_eq!(read_u32_le(&mem, 16), 0);
    assert_eq!(read_u32_le(&mem, 120) as usize, PREAD_CHUNK_BYTES);
    let mut expected = pattern.clone();
    expected.extend_from_slice(&pattern[..100_000]);
    expected.extend_from_slice(&pattern[..10]);
    expected.extend_from_slice(&pattern[..PREAD_CHUNK_BYTES - 10]);
    assert!(
        state.stdout_bytes() == expected,
        "standard output is not what was written"
    );
}

/// A file system whose `big.bin` under `/work` already holds the 1 MiB pattern.
fn big_file_config() -> WasiConfig {
    let files = MemFs::new(true, 8 * BIG);
    files.add_file_bytes("big.bin", big_pattern());
    WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(files.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    }
}

const READ_ONE: usize = 0x20_0000;
const READ_AT: usize = 0x30_0000;
const READ_TWO_A: usize = 0x40_0000;
const READ_TWO_B: usize = 0x42_0000;
const READ_SHORT: usize = 0x44_0000;
const READ_LONG: usize = 0x46_0000;

#[test]
fn a_read_fills_the_whole_of_its_first_buffer() {
    let body = format!(
        r#"
        ;; One buffer as long as the file.
        (i32.store (i32.const 216) (i32.const {one}))
        (i32.store (i32.const 220) (i32.const {big}))
        (i32.store (i32.const 0) (call $fd_read (local.get $fd) (i32.const 216) (i32.const 1) (i32.const 100)))
        (drop (call $fd_tell (local.get $fd) (i32.const 128)))
        ;; At the file's end a read gives nothing and is no error.
        (i32.store (i32.const 20) (call $fd_read (local.get $fd) (i32.const 216) (i32.const 1) (i32.const 124)))
        ;; The same length by offset, five bytes in: it stops at the file's end, and the
        ;; descriptor's place stays.
        (i32.store (i32.const 216) (i32.const {at}))
        (i32.store (i32.const 4)
          (call $fd_pread (local.get $fd) (i32.const 216) (i32.const 1) (i64.const 5) (i32.const 104)))
        (drop (call $fd_tell (local.get $fd) (i32.const 136)))
        ;; Two long buffers: the first is filled whole and the call stops there.
        (i32.store (i32.const 216) (i32.const {two_a}))
        (i32.store (i32.const 220) (i32.const 100000))
        (i32.store (i32.const 224) (i32.const {two_b}))
        (i32.store (i32.const 228) (i32.const 100000))
        (i32.store (i32.const 8)
          (call $fd_pread (local.get $fd) (i32.const 216) (i32.const 2) (i64.const 0) (i32.const 108)))
        ;; A short buffer and a long one: filled together, up to one piece.
        (i32.store (i32.const 216) (i32.const {short}))
        (i32.store (i32.const 220) (i32.const 10))
        (i32.store (i32.const 224) (i32.const {long}))
        (i32.store (i32.const 12)
          (call $fd_pread (local.get $fd) (i32.const 216) (i32.const 2) (i64.const 0) (i32.const 112)))
        (drop (call $fd_close (local.get $fd)))
        "#,
        one = READ_ONE,
        at = READ_AT,
        two_a = READ_TWO_A,
        two_b = READ_TWO_B,
        short = READ_SHORT,
        long = READ_LONG,
        big = BIG,
    );
    let (res, _, mem) = run_wat(&big_write_wat(&body), big_file_config());
    res.unwrap();
    let pattern = big_pattern();

    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(
        read_u32_le(&mem, 100) as usize,
        BIG,
        "fd_read gave less than the buffer holds and the file has"
    );
    assert_eq!(read_u64_le(&mem, 128), BIG as u64);
    assert!(
        mem[READ_ONE..READ_ONE + BIG] == pattern[..],
        "the buffer is not the file"
    );
    assert_eq!(read_u32_le(&mem, 20), 0);
    assert_eq!(read_u32_le(&mem, 124), 0);

    assert_eq!(read_u32_le(&mem, 4), 0);
    assert_eq!(
        read_u32_le(&mem, 104) as usize,
        BIG - 5,
        "fd_pread gave less than the file has"
    );
    assert_eq!(read_u64_le(&mem, 136), BIG as u64);
    assert!(
        mem[READ_AT..READ_AT + BIG - 5] == pattern[5..],
        "the buffer is not the file from its fifth byte"
    );
    assert!(
        mem[READ_AT + BIG - 5..READ_AT + BIG]
            .iter()
            .all(|&b| b == 0)
    );

    assert_eq!(read_u32_le(&mem, 8), 0);
    assert_eq!(read_u32_le(&mem, 108), 100_000);
    assert!(mem[READ_TWO_A..READ_TWO_A + 100_000] == pattern[..100_000]);
    assert!(
        mem[READ_TWO_B..READ_TWO_B + 100_000]
            .iter()
            .all(|&b| b == 0),
        "the second buffer was written"
    );

    assert_eq!(read_u32_le(&mem, 12), 0);
    assert_eq!(read_u32_le(&mem, 112) as usize, PREAD_CHUNK_BYTES);
    assert_eq!(&mem[READ_SHORT..READ_SHORT + 10], &pattern[..10]);
    assert!(mem[READ_LONG..READ_LONG + PREAD_CHUNK_BYTES - 10] == pattern[10..PREAD_CHUNK_BYTES]);
    assert!(
        mem[READ_LONG + PREAD_CHUNK_BYTES - 10..READ_LONG + 100_000]
            .iter()
            .all(|&b| b == 0)
    );
}

#[test]
fn a_read_reads_the_interrupt_between_its_pieces() {
    let body = format!(
        r#"
        (i32.store (i32.const 216) (i32.const {one}))
        (i32.store (i32.const 220) (i32.const {big}))
        (drop (call $fd_read (local.get $fd) (i32.const 216) (i32.const 1) (i32.const 100)))
        "#,
        one = READ_ONE,
        big = BIG,
    );
    // The interrupt is read before each piece but the first, so the third reading stops the
    // read with three pieces in the buffer.
    let (res, _, mem) = run_wat_interrupted(&big_write_wat(&body), big_file_config(), 3, |req| {
        panic!("unexpected host yield: {req:?}")
    });
    assert!(res.is_err(), "an interrupted read goes on");
    let pattern = big_pattern();
    let held = 3 * PREAD_CHUNK_BYTES;
    assert!(mem[READ_ONE..READ_ONE + held] == pattern[..held]);
    assert!(mem[READ_ONE + held..READ_ONE + BIG].iter().all(|&b| b == 0));
}

#[test]
fn a_read_asks_the_host_for_one_piece_at_a_time() {
    let backend = MemFs::new(true, 8 * BIG);
    backend.add_file_bytes("big.bin", big_pattern());
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Host { mount_id: 7 },
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let body = format!(
        r#"
        (i32.store (i32.const 216) (i32.const {one}))
        (i32.store (i32.const 220) (i32.const {big}))
        (i32.store (i32.const 0) (call $fd_read (local.get $fd) (i32.const 216) (i32.const 1) (i32.const 100)))
        (drop (call $fd_tell (local.get $fd) (i32.const 128)))
        "#,
        one = READ_ONE,
        big = BIG,
    );
    // The host gives the third piece short, as a file that is being cut may: the read ends
    // there with what it has.
    let mut asked = Vec::new();
    let (res, _, mem) = run_wat_with_host(&big_write_wat(&body), cfg, |req| match req {
        WasiHostRequest::Fs(fs_req) => WasiHostReply::Fs(match fs_req {
            FsRequest::Open {
                path,
                folder_only,
                follow_symlinks,
                open_flags,
                access,
                fd_flags,
                ..
            } => backend
                .open(
                    &path,
                    folder_only,
                    follow_symlinks,
                    open_flags,
                    access,
                    fd_flags,
                )
                .map(FsReply::Opened),
            FsRequest::ReadAt {
                handle,
                offset,
                max_bytes,
                ..
            } => {
                asked.push((offset, max_bytes));
                let give = if asked.len() == 3 { 100 } else { max_bytes };
                backend.read_at(handle, offset, give).map(FsReply::Bytes)
            }
            other => panic!("unexpected fs req {other:?}"),
        }),
        other => panic!("unexpected req {other:?}"),
    });
    res.unwrap();
    let piece = PREAD_CHUNK_BYTES;
    assert_eq!(
        asked,
        vec![(0, piece), (piece as u64, piece), (2 * piece as u64, piece)]
    );
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 100) as usize, 2 * piece + 100);
    assert_eq!(read_u64_le(&mem, 128), (2 * piece + 100) as u64);
    let pattern = big_pattern();
    assert!(mem[READ_ONE..READ_ONE + 2 * piece + 100] == pattern[..2 * piece + 100]);
    assert!(
        mem[READ_ONE + 2 * piece + 100..READ_ONE + BIG]
            .iter()
            .all(|&b| b == 0)
    );
}

#[test]
fn a_read_a_later_piece_fails_reports_what_it_read() {
    let backend = MemFs::new(true, 8 * BIG);
    backend.add_file_bytes("big.bin", big_pattern());
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Host { mount_id: 7 },
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let body = format!(
        r#"
        (i32.store (i32.const 216) (i32.const {one}))
        (i32.store (i32.const 220) (i32.const {big}))
        (i32.store (i32.const 0) (call $fd_read (local.get $fd) (i32.const 216) (i32.const 1) (i32.const 100)))
        (drop (call $fd_tell (local.get $fd) (i32.const 128)))
        ;; The next read meets the refusal itself.
        (i32.store (i32.const 4) (call $fd_read (local.get $fd) (i32.const 216) (i32.const 1) (i32.const 104)))
        (drop (call $fd_tell (local.get $fd) (i32.const 136)))
        "#,
        one = READ_ONE,
        big = BIG,
    );
    // The host refuses the third piece and every one after it: the read that had two pieces
    // reports them and is no error, and the read that has nothing reports the refusal.
    let mut asked = Vec::new();
    let (res, _, mem) = run_wat_with_host(&big_write_wat(&body), cfg, |req| match req {
        WasiHostRequest::Fs(fs_req) => WasiHostReply::Fs(match fs_req {
            FsRequest::Open {
                path,
                folder_only,
                follow_symlinks,
                open_flags,
                access,
                fd_flags,
                ..
            } => backend
                .open(
                    &path,
                    folder_only,
                    follow_symlinks,
                    open_flags,
                    access,
                    fd_flags,
                )
                .map(FsReply::Opened),
            FsRequest::ReadAt {
                handle,
                offset,
                max_bytes,
                ..
            } => {
                asked.push((offset, max_bytes));
                if asked.len() >= 3 {
                    Err(FsError::errno(Errno::Io))
                } else {
                    backend
                        .read_at(handle, offset, max_bytes)
                        .map(FsReply::Bytes)
                }
            }
            other => panic!("unexpected fs req {other:?}"),
        }),
        other => panic!("unexpected req {other:?}"),
    });
    res.unwrap();
    let piece = PREAD_CHUNK_BYTES;
    assert_eq!(
        asked,
        vec![
            (0, piece),
            (piece as u64, piece),
            (2 * piece as u64, piece),
            (2 * piece as u64, piece)
        ]
    );
    assert_eq!(
        read_u32_le(&mem, 0),
        0,
        "a read that got some bytes is no error"
    );
    assert_eq!(read_u32_le(&mem, 100) as usize, 2 * piece);
    assert_eq!(read_u64_le(&mem, 128), 2 * piece as u64);
    assert_eq!(read_u32_le(&mem, 4), Errno::Io.as_u16() as u32);
    assert_eq!(read_u64_le(&mem, 136), 2 * piece as u64);
    let pattern = big_pattern();
    assert!(mem[READ_ONE..READ_ONE + 2 * piece] == pattern[..2 * piece]);
    assert!(
        mem[READ_ONE + 2 * piece..READ_ONE + BIG]
            .iter()
            .all(|&b| b == 0)
    );
}

#[test]
fn a_write_the_file_system_stops_reports_what_it_stored() {
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(MemFs::new(true, 200_000).into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let body = r#"
        (i32.store (i32.const 0) (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 100)))
        (drop (call $fd_tell (local.get $fd) (i32.const 128)))
        (drop (call $fd_filestat_get (local.get $fd) (i32.const 256)))
        ;; The next write meets the refusal itself.
        (i32.store (i32.const 104) (i32.const 0x12345678))
        (i32.store (i32.const 4) (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 104)))
        (drop (call $fd_close (local.get $fd)))
        "#;
    let (res, _, mem) = run_wat(&big_write_wat(body), cfg);
    res.unwrap();
    let stored = read_u32_le(&mem, 100) as usize;
    assert_eq!(
        read_u32_le(&mem, 0),
        0,
        "a write that stored some bytes is no error"
    );
    assert!(stored > 0 && stored < BIG, "stored {stored}");
    assert_eq!(stored % PREAD_CHUNK_BYTES, 0, "stored {stored}");
    assert_eq!(read_u64_le(&mem, 128), stored as u64);
    assert_eq!(read_u64_le(&mem, 256 + 32), stored as u64);
    assert_ne!(
        read_u32_le(&mem, 4),
        0,
        "a write that stored nothing is an error"
    );
}

#[test]
fn a_write_reads_the_interrupt_between_its_pieces() {
    let cfg = WasiConfig {
        stdout_limit: Some(8 * BIG),
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(MemFs::new(true, 8 * BIG).into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let body = r#"
        (drop (call $fd_write (i32.const 1) (i32.const 200) (i32.const 1) (i32.const 100)))
        "#;
    // The interrupt is read before each piece but the first, so the third reading stops the
    // write with three pieces out.
    let (res, state, _) = run_wat_interrupted(&big_write_wat(body), cfg, 3, |req| {
        panic!("unexpected host yield: {req:?}")
    });
    assert!(res.is_err(), "an interrupted write goes on");
    assert_eq!(state.stdout_total_bytes(), 3 * PREAD_CHUNK_BYTES as u64);
}

#[test]
fn a_write_stops_at_a_piece_the_host_stores_short() {
    let backend = MemFs::new(true, 8 * BIG);
    let mut writes = 0;
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Host { mount_id: 7 },
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let body = r#"
        (i32.store (i32.const 0) (call $fd_write (local.get $fd) (i32.const 200) (i32.const 1) (i32.const 100)))
        (drop (call $fd_tell (local.get $fd) (i32.const 128)))
        "#;
    let (res, _, mem) = run_wat_with_host(&big_write_wat(body), cfg, |req| match req {
        WasiHostRequest::Fs(fs_req) => WasiHostReply::Fs(match fs_req {
            FsRequest::Open {
                path,
                folder_only,
                follow_symlinks,
                open_flags,
                access,
                fd_flags,
                ..
            } => backend
                .open(
                    &path,
                    folder_only,
                    follow_symlinks,
                    open_flags,
                    access,
                    fd_flags,
                )
                .map(FsReply::Opened),
            // A host that takes a thousand bytes of whatever it is handed.
            FsRequest::Write {
                handle,
                target,
                data,
                ..
            } => {
                writes += 1;
                backend
                    .write(handle, target, &data[..data.len().min(1000)])
                    .map(FsReply::Written)
            }
            other => panic!("unexpected fs req {other:?}"),
        }),
        other => panic!("unexpected req {other:?}"),
    });
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 100), 1000);
    assert_eq!(read_u64_le(&mem, 128), 1000);
    assert_eq!(writes, 1, "a piece stored short ends the call");
}

// ---------------------------------------------------------------------------
// Normalized file times are the fixed clock's start, and never 1970
// ---------------------------------------------------------------------------

/// The three times `fd_filestat_get` and `path_filestat_get` report for one file under `clocks`
/// with file details normalized.
fn normalized_times(clocks: ClockMode) -> [u64; 6] {
    let mem_fs = MemFs::new(true, 65536);
    mem_fs.add_file_bytes("base.txt", b"0123456789".to_vec());
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(mem_fs.into_arc()),
            count_calls: true,
        }],
        determinism: Determinism {
            clocks,
            normalize_filestat: true,
            ..Determinism::default()
        },
        ..WasiConfig::default()
    };
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_filestat_get" (func $fd_filestat_get (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $path_filestat_get (param i32 i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "base.txt")
      (func (export "_start")
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 8)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 96)))
        (i32.store (i32.const 0) (call $fd_filestat_get (i32.load (i32.const 96)) (i32.const 256)))
        (i32.store (i32.const 4)
          (call $path_filestat_get (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 8) (i32.const 512)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
    );
    let (res, _, mem) = run_wat(&wat, cfg);
    res.unwrap();
    assert_eq!(read_u32_le(&mem, 0), 0);
    assert_eq!(read_u32_le(&mem, 4), 0);
    assert_eq!(read_u64_le(&mem, 256 + 32), 10);
    assert_eq!(read_u64_le(&mem, 512 + 32), 10);
    [256 + 40, 256 + 48, 256 + 56, 512 + 40, 512 + 48, 512 + 56].map(|at| read_u64_le(&mem, at))
}

#[test]
fn normalized_file_times_are_the_fixed_clocks_start_and_never_1970() {
    let year_2000_ns = 946_684_800_000_000_000;
    let virtual_clock = ClockMode::Virtual {
        realtime_start_ns: year_2000_ns,
        monotonic_start_ns: 0,
        tick_per_call_ns: 1_000,
        advance_on_poll_sleep: true,
    };
    assert_eq!(normalized_times(virtual_clock), [year_2000_ns; 6]);

    // With the host's clock the files still share one time, and it is one an archive can hold.
    let year_1980_ns = 315_532_800_000_000_000;
    assert_eq!(
        normalized_times(ClockMode::Host),
        [FIXED_REALTIME_START_NS; 6]
    );
    assert!(FIXED_REALTIME_START_NS > year_1980_ns);
}

/// A path call, its paths, and the errno it must give.
type DotRow = (&'static str, &'static [&'static str], Errno);

/// Each path call on a path whose last part is `.`, in `/w` over a file `f` and an empty folder
/// `d`. A path that ends in `.` names a folder, so after a file it is `ENOTDIR`; a folder it
/// names is there already, so it is never made, removed, or moved.
const DOT_ROWS: &[DotRow] = &[
    ("open", &["f/."], Errno::NotDir),
    ("open", &["f/./"], Errno::NotDir),
    ("open", &["f/././"], Errno::NotDir),
    ("open", &["f//."], Errno::NotDir),
    ("open", &["d/."], Errno::Success),
    ("open", &["d/./"], Errno::Success),
    ("create", &["new/."], Errno::NoEnt),
    ("stat", &["f/."], Errno::NotDir),
    ("stat", &["d/."], Errno::Success),
    ("utime", &["f/."], Errno::NotDir),
    ("utime", &["f/"], Errno::NotDir),
    ("utime", &["d/."], Errno::Success),
    ("readlink", &["f/."], Errno::NotDir),
    ("readlink", &["d/."], Errno::Inval),
    ("mkdir", &["new/."], Errno::NoEnt),
    ("mkdir", &["f/."], Errno::NotDir),
    ("mkdir", &["d/."], Errno::Exist),
    ("unlink", &["f/."], Errno::NotDir),
    ("rmdir", &["d/."], Errno::Inval),
    ("rmdir", &["f/."], Errno::NotDir),
    ("rmdir", &["new/."], Errno::NoEnt),
    ("rename", &["f/.", "g"], Errno::NotDir),
    ("rename", &["d/.", "e"], Errno::Busy),
    ("rename", &["d", "e/."], Errno::NoEnt),
    ("rename", &["d", "f/."], Errno::NotDir),
    ("link", &["f/.", "h"], Errno::NotDir),
    ("symlink", &["f", "s/."], Errno::NoEnt),
];

/// The same over links in `/w`: `ld` to the folder `d` and `lf` to the file `f`. The link is
/// not the path's last part, so it is followed even by a call told not to follow a link, and
/// the path names what it points to. "open" and "stat_nofollow" follow no last link.
const LINK_DOT_ROWS: &[DotRow] = &[
    ("open", &["ld/."], Errno::Success),
    ("open", &["ld/"], Errno::Success),
    ("open", &["ld/./"], Errno::Success),
    ("open", &["lf/."], Errno::NotDir),
    ("stat", &["ld/."], Errno::Success),
    ("stat_nofollow", &["ld/."], Errno::Success),
    ("stat_nofollow", &["lf/."], Errno::NotDir),
    ("utime", &["lf/."], Errno::NotDir),
    ("readlink", &["ld/."], Errno::Inval),
    ("readlink", &["lf/."], Errno::NotDir),
    ("mkdir", &["ld/."], Errno::Exist),
    ("rmdir", &["ld/."], Errno::Inval),
    ("rename", &["ld/.", "e"], Errno::Busy),
];

/// Calls through `out`, a link in `/w` that points out of the mount. Each is refused: a last `.`
/// follows the link, but never out of its mount or grant.
const OUT_ROWS: &[(&str, &[&str])] = &[
    ("open", &["out/."]),
    ("open", &["out/"]),
    ("stat", &["out/."]),
    ("stat_nofollow", &["out/."]),
    ("mkdir", &["out/."]),
];

/// A program that makes each row's call in order and stores its errno at `4 * row`.
fn rows_wat(rows: &[(&str, &[&str])]) -> String {
    let mut data = String::new();
    let mut calls = String::new();
    let mut at = 4096;
    for (row, (call, paths)) in rows.iter().enumerate() {
        let mut args = Vec::new();
        for path in *paths {
            data.push_str(&format!("(data (i32.const {at}) \"{path}\")\n"));
            args.push(format!("(i32.const {at}) (i32.const {})", path.len()));
            at += 64;
        }
        let call = match *call {
            "open" => format!(
                "(call $path_open (i32.const 3) (i32.const 0) {} (i32.const 0) (i64.const {}) \
                 (i64.const 0) (i32.const 0) (i32.const 2048))",
                args[0],
                rights::FILE_RO
            ),
            "create" => format!(
                "(call $path_open (i32.const 3) (i32.const 0) {} (i32.const {}) (i64.const {}) \
                 (i64.const 0) (i32.const 0) (i32.const 2048))",
                args[0],
                oflags::CREAT,
                rights::FILE_RW
            ),
            "stat" => format!(
                "(call $path_filestat_get (i32.const 3) (i32.const 1) {} (i32.const 2048))",
                args[0]
            ),
            "stat_nofollow" => format!(
                "(call $path_filestat_get (i32.const 3) (i32.const 0) {} (i32.const 2048))",
                args[0]
            ),
            // A stat from a descriptor for `d`, which the row opens first at 2040.
            "stat_in_d" => {
                data.push_str(&format!("(data (i32.const {at}) \"d\")\n"));
                at += 64;
                format!(
                    "(call $path_open (i32.const 3) (i32.const 0) (i32.const {}) (i32.const 1) \
                     (i32.const {}) (i64.const {}) (i64.const {}) (i32.const 0) \
                     (i32.const 2040)) (drop) \
                     (call $path_filestat_get (i32.load (i32.const 2040)) (i32.const 1) {} \
                     (i32.const 2048))",
                    at - 64,
                    oflags::DIRECTORY,
                    rights::DIR_RO,
                    rights::DIR_RO,
                    args[0]
                )
            }
            "utime" => format!(
                "(call $path_filestat_set_times (i32.const 3) (i32.const 1) {} (i64.const 0) \
                 (i64.const 0) (i32.const {}))",
                args[0],
                wasiverse_wasi_p1::types::fstflags::ATIM_NOW
            ),
            "readlink" => format!(
                "(call $path_readlink (i32.const 3) {} (i32.const 2048) (i32.const 64) \
                 (i32.const 2112))",
                args[0]
            ),
            "mkdir" => format!("(call $path_create_directory (i32.const 3) {})", args[0]),
            "unlink" => format!("(call $path_unlink_file (i32.const 3) {})", args[0]),
            "rmdir" => format!("(call $path_remove_directory (i32.const 3) {})", args[0]),
            "rename" => format!(
                "(call $path_rename (i32.const 3) {} (i32.const 3) {})",
                args[0], args[1]
            ),
            "link" => format!(
                "(call $path_link (i32.const 3) (i32.const 0) {} (i32.const 3) {})",
                args[0], args[1]
            ),
            "symlink" => format!("(call $path_symlink {} (i32.const 3) {})", args[0], args[1]),
            other => unreachable!("no row calls {other}"),
        };
        calls.push_str(&format!("(i32.store (i32.const {}) {call})\n", row * 4));
    }
    format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $path_filestat_get (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_set_times" (func $path_filestat_set_times (param i32 i32 i32 i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_readlink" (func $path_readlink (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_create_directory" (func $path_create_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_unlink_file" (func $path_unlink_file (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_remove_directory" (func $path_remove_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_rename" (func $path_rename (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_link" (func $path_link (param i32 i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_symlink" (func $path_symlink (param i32 i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      {data}
      (func (export "_start")
        {calls}
      )
    )
    "#
    )
}

/// Each row's call and paths, without what it must give.
fn calls_of(rows: &[DotRow]) -> Vec<(&'static str, &'static [&'static str])> {
    rows.iter().map(|&(call, paths, _)| (call, paths)).collect()
}

/// The errno each row gives with `fs` mounted writable at `/w`, all rows in one program.
fn errnos_on_an_inline_mount(fs: &Arc<dyn HandleFs>, rows: &[(&str, &[&str])]) -> Vec<u32> {
    errnos_on_a_mount_of(fs, rows, true)
}

/// The errno each row gives with `fs` mounted at `/w`, writable or not, all rows in one
/// program.
fn errnos_on_a_mount_of(
    fs: &Arc<dyn HandleFs>,
    rows: &[(&str, &[&str])],
    writable: bool,
) -> Vec<u32> {
    let cfg = WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/w".into(),
            writable,
            backend: MountBackend::Inline(Arc::clone(fs)),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let (res, _, mem) = run_wat(&rows_wat(rows), cfg);
    res.unwrap();
    (0..rows.len())
        .map(|row| read_u32_le(&mem, row * 4))
        .collect()
}

/// The errno each row gives on a mount the caller serves from `fs`, each row a program of its
/// own, with what the caller was asked for it. No row asks for more than one stat per path,
/// to see what its last name is or that the folder holding it is one, and one more for each
/// `..`, to see whether the name it climbs out of is a folder or a link. Each link it reads
/// costs one more stat to climb out of where it leads, and one for each `..` in its target,
/// of which no link here has more than two.
fn errnos_on_a_served_mount(fs: &Arc<dyn HandleFs>, rows: &[(&str, &[&str])]) -> Vec<u32> {
    rows.iter()
        .map(|row| {
            let mut asked = Vec::new();
            let (res, _, mem) =
                run_wat_with_host(&rows_wat(&[*row]), served_mount_config(), |req| {
                    serve_from(fs.as_ref(), &mut asked, req)
                });
            res.unwrap();
            let stats = asked.iter().filter(|&&m| m == "stat_path").count();
            let climbs: usize = row.1.iter().map(|p| p.matches("..").count()).sum();
            let links = asked.iter().filter(|&&m| m == "readlink").count();
            assert!(
                stats <= row.1.len() + climbs + 3 * links,
                "{row:?} asked {asked:?}"
            );
            read_u32_le(&mem, 0)
        })
        .collect()
}

/// Check that each row gave what it must, by its call and paths.
fn assert_rows(rows: &[DotRow], got: Vec<u32>) {
    let got: Vec<_> = rows
        .iter()
        .zip(got)
        .map(|(&(call, paths, _), errno)| (call, paths, errno))
        .collect();
    let want: Vec<_> = rows
        .iter()
        .map(|&(call, paths, errno)| (call, paths, errno.as_u16() as u32))
        .collect();
    assert_eq!(got, want);
}

/// Check that each call through `out` was refused.
fn assert_out_refused(got: Vec<u32>) {
    for (row, errno) in OUT_ROWS.iter().zip(got) {
        assert_ne!(errno, Errno::Success.as_u16() as u32, "{row:?}");
    }
}

/// Check that the rows left `fs` as it was: `f` and `d` there, and nothing they named made.
fn assert_tree_unchanged(fs: &Arc<dyn HandleFs>) {
    assert_eq!(
        fs.stat_path("f", false).unwrap().file_type,
        FileType::RegularFile
    );
    assert_eq!(
        fs.stat_path("d", false).unwrap().file_type,
        FileType::Directory
    );
    for gone in ["new", "g", "e", "h", "s"] {
        let errno = fs.stat_path(gone, false).map(|_| ()).map_err(|e| e.errno);
        assert_eq!(errno, Err(Errno::NoEnt), "{gone}");
    }
}

/// A memory tree with the file `f`, the folder `d`, the folder `p` that holds the folder `q`,
/// the links `ld`, `lf`, and `out`, and `dang`, a link to a name that is not there.
fn memfs_dot_tree() -> Arc<dyn HandleFs> {
    let fs = MemFs::new(true, 1024 * 1024);
    fs.add_file_bytes("f", b"x".to_vec());
    fs.add_dir("d");
    fs.add_dir("p/q");
    let fs = fs.into_arc();
    fs.symlink("d", "ld").unwrap();
    fs.symlink("f", "lf").unwrap();
    fs.symlink("../outside", "out").unwrap();
    fs.symlink("nothere", "dang").unwrap();
    fs
}

#[test]
fn a_path_whose_last_part_is_dot_names_a_folder_on_memfs() {
    let fs = memfs_dot_tree();
    assert_rows(
        DOT_ROWS,
        errnos_on_an_inline_mount(&fs, &calls_of(DOT_ROWS)),
    );
    assert_rows(
        LINK_DOT_ROWS,
        errnos_on_an_inline_mount(&fs, &calls_of(LINK_DOT_ROWS)),
    );
    assert_out_refused(errnos_on_an_inline_mount(&fs, OUT_ROWS));
    assert_tree_unchanged(&fs);
}

#[test]
fn a_path_whose_last_part_is_dot_names_a_folder_on_a_served_mount() {
    let fs = memfs_dot_tree();
    assert_rows(DOT_ROWS, errnos_on_a_served_mount(&fs, &calls_of(DOT_ROWS)));
    assert_rows(
        LINK_DOT_ROWS,
        errnos_on_a_served_mount(&fs, &calls_of(LINK_DOT_ROWS)),
    );
    assert_out_refused(errnos_on_a_served_mount(&fs, OUT_ROWS));
    assert_tree_unchanged(&fs);
}

#[cfg(feature = "os-fs")]
#[test]
fn a_path_whose_last_part_is_dot_names_a_folder_on_a_host_folder() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().join("root");
    std::fs::create_dir(&root).unwrap();
    std::fs::create_dir(tmp.path().join("outside")).unwrap();
    std::fs::write(root.join("f"), b"x").unwrap();
    std::fs::create_dir(root.join("d")).unwrap();
    let fs = HostDirFs::open_ambient(&root, true).unwrap().into_arc();
    assert_rows(
        DOT_ROWS,
        errnos_on_an_inline_mount(&fs, &calls_of(DOT_ROWS)),
    );
    // Links need no privilege on Unix alone.
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink("d", root.join("ld")).unwrap();
        std::os::unix::fs::symlink("f", root.join("lf")).unwrap();
        std::os::unix::fs::symlink("../outside", root.join("out")).unwrap();
        assert_rows(
            LINK_DOT_ROWS,
            errnos_on_an_inline_mount(&fs, &calls_of(LINK_DOT_ROWS)),
        );
        assert_out_refused(errnos_on_an_inline_mount(&fs, OUT_ROWS));
        assert!(
            std::fs::read_dir(tmp.path().join("outside"))
                .unwrap()
                .next()
                .is_none()
        );
    }
    assert_tree_unchanged(&fs);
}

/// Each path call on a last part a Linux host answers by a rule of its own, in `/w` over a file
/// `f`, an empty folder `d`, and a folder `p` that holds the folder `q`, where `new` is not
/// there.
const LAST_PART_ROWS: &[DotRow] = &[
    // Unlink never removes a folder. A last `/` asks for one, so a folder there is EISDIR, any
    // other name ENOTDIR, and a missing name ENOENT. A last `.` first looks through the name as
    // a folder, so a file there is ENOTDIR and a missing name ENOENT.
    ("unlink", &["f/"], Errno::NotDir),
    ("unlink", &["f//"], Errno::NotDir),
    ("unlink", &["d/"], Errno::IsDir),
    ("unlink", &["new/"], Errno::NoEnt),
    ("unlink", &["f/."], Errno::NotDir),
    ("unlink", &["f/./"], Errno::NotDir),
    ("unlink", &["new/."], Errno::NoEnt),
    ("unlink", &["d/."], Errno::IsDir),
    ("unlink", &["."], Errno::IsDir),
    // A new name for link or symlink is never made where the path names a folder. A last `/`
    // alone looks at the name itself: anything there is EEXIST, and a missing name ENOENT. A
    // last `.` looks through the name to a folder: a folder is EEXIST, a file ENOTDIR, and a
    // missing name ENOENT.
    ("link", &["f", "f/"], Errno::Exist),
    ("link", &["f", "d/"], Errno::Exist),
    ("link", &["f", "new/"], Errno::NoEnt),
    ("link", &["f", "f/."], Errno::NotDir),
    ("link", &["f", "d/."], Errno::Exist),
    ("link", &["f", "new/."], Errno::NoEnt),
    ("link", &["f", "."], Errno::Exist),
    ("symlink", &["t", "f/"], Errno::Exist),
    ("symlink", &["t", "f//"], Errno::Exist),
    ("symlink", &["t", "d/"], Errno::Exist),
    ("symlink", &["t", "new/"], Errno::NoEnt),
    ("symlink", &["t", "f/x/"], Errno::NotDir),
    ("symlink", &["t", "f/."], Errno::NotDir),
    ("symlink", &["t", "d/."], Errno::Exist),
    ("symlink", &["t", "new/."], Errno::NoEnt),
    ("symlink", &["t", "."], Errno::Exist),
    // The old name of a link is looked up through a link when its path names a folder. A
    // folder is never linked, so it is EPERM; a file there is ENOTDIR, and a missing name
    // ENOENT.
    ("link", &["f/", "h"], Errno::NotDir),
    ("link", &["f/.", "h"], Errno::NotDir),
    ("link", &["d/", "h"], Errno::Perm),
    ("link", &["d/.", "h"], Errno::Perm),
    ("link", &[".", "h"], Errno::Perm),
    ("link", &["new/", "h"], Errno::NoEnt),
    // Where both names fail, the new name's answer comes first unless the old one is missing
    // or no folder.
    ("link", &["d/", "f/"], Errno::Exist),
    ("link", &["new/", "f/"], Errno::NoEnt),
    // A folder never removes itself through its own `.`, so rmdir is EINVAL, at the mount's
    // own root as anywhere else.
    ("rmdir", &["."], Errno::Inval),
    ("rmdir", &["./"], Errno::Inval),
    ("rmdir", &["./."], Errno::Inval),
    ("rmdir", &["d/./"], Errno::Inval),
    // A create never makes a file where a last `/` asks for a folder. It is EISDIR whatever the
    // name is, a missing one too, and the name itself is never looked up. The folders before
    // it are walked first, so a file among them is ENOTDIR and a missing one ENOENT.
    ("create", &["f/"], Errno::IsDir),
    ("create", &["f//"], Errno::IsDir),
    ("create", &["d/"], Errno::IsDir),
    ("create", &["d//"], Errno::IsDir),
    ("create", &["new/"], Errno::IsDir),
    ("create", &["d/new/"], Errno::IsDir),
    ("create", &["p/q/"], Errno::IsDir),
    ("create", &["f/x/"], Errno::NotDir),
    ("create", &["new/x/"], Errno::NoEnt),
    ("create", &["d/../new/"], Errno::IsDir),
    ("create", &["f/../new/"], Errno::NotDir),
    // A `..` names the parent of a folder only. After a file it is ENOTDIR and after a missing
    // name ENOENT, for every call and wherever it falls in the path, though the path joined
    // without it names something that is there. After a folder it climbs.
    ("open", &["f/.."], Errno::NotDir),
    ("open", &["f/../"], Errno::NotDir),
    ("open", &["new/.."], Errno::NoEnt),
    ("open", &["f/../f"], Errno::NotDir),
    ("open", &["d/../f"], Errno::Success),
    ("create", &["f/../g"], Errno::NotDir),
    ("stat", &["f/.."], Errno::NotDir),
    ("stat", &["new/../f"], Errno::NoEnt),
    ("stat", &["d/new/.."], Errno::NoEnt),
    ("stat", &["d/../d/../f/../f"], Errno::NotDir),
    ("stat_nofollow", &["f/../f"], Errno::NotDir),
    ("utime", &["f/.."], Errno::NotDir),
    ("readlink", &["f/../f"], Errno::NotDir),
    ("mkdir", &["f/.."], Errno::NotDir),
    ("mkdir", &["f/../e"], Errno::NotDir),
    ("unlink", &["f/../f"], Errno::NotDir),
    ("rmdir", &["f/../d"], Errno::NotDir),
    ("rmdir", &["new/../d"], Errno::NoEnt),
    ("rename", &["f/../f", "g"], Errno::NotDir),
    ("rename", &["f", "new/../g"], Errno::NoEnt),
    ("link", &["f/../f", "h"], Errno::NotDir),
    ("link", &["f", "f/../h"], Errno::NotDir),
    ("symlink", &["t", "f/../s"], Errno::NotDir),
    // A last `..` names the folder it climbs to, which is already there, so it is answered as
    // a last `.` is: never made, unlinked, linked, moved, or replaced. Rmdir is ENOTEMPTY, as
    // the folder holds the one the path climbed out of.
    ("open", &["p/q/.."], Errno::Success),
    ("stat", &["p/q/.."], Errno::Success),
    ("create", &["p/q/.."], Errno::IsDir),
    ("readlink", &["p/q/.."], Errno::Inval),
    ("mkdir", &["p/q/.."], Errno::Exist),
    ("unlink", &["p/q/.."], Errno::IsDir),
    ("rmdir", &["p/q/.."], Errno::NotEmpty),
    ("rmdir", &["p/q/../"], Errno::NotEmpty),
    ("rmdir", &["d/.."], Errno::NotEmpty),
    ("rename", &["p/q/..", "g"], Errno::Busy),
    ("rename", &["f", "p/q/.."], Errno::Busy),
    ("rename", &["d", "p/q/.."], Errno::Busy),
    ("link", &["f", "p/q/.."], Errno::Exist),
    ("link", &["f", "d/.."], Errno::Exist),
    ("link", &["p/q/..", "h"], Errno::Perm),
    ("symlink", &["t", "p/q/.."], Errno::Exist),
];

/// The same over the links `ld` to `d`, `lf` to `f`, and `dang` to a name that is not there.
const LINK_LAST_PART_ROWS: &[DotRow] = &[
    // A last `/` alone does not make unlink look through a link: the link is no folder, so it
    // is ENOTDIR wherever it points. A last `.` looks through it.
    ("unlink", &["ld/"], Errno::NotDir),
    ("unlink", &["lf/"], Errno::NotDir),
    ("unlink", &["dang/"], Errno::NotDir),
    ("unlink", &["ld/."], Errno::IsDir),
    ("unlink", &["lf/."], Errno::NotDir),
    ("unlink", &["dang/."], Errno::NoEnt),
    ("link", &["f", "ld/"], Errno::Exist),
    ("link", &["f", "lf/"], Errno::Exist),
    ("link", &["f", "dang/"], Errno::Exist),
    ("link", &["f", "ld/."], Errno::Exist),
    ("link", &["f", "lf/."], Errno::NotDir),
    ("link", &["f", "dang/."], Errno::NoEnt),
    ("symlink", &["t", "ld/"], Errno::Exist),
    ("symlink", &["t", "dang/"], Errno::Exist),
    ("symlink", &["t", "ld/."], Errno::Exist),
    ("symlink", &["t", "lf/."], Errno::NotDir),
    ("symlink", &["t", "dang/."], Errno::NoEnt),
    ("link", &["ld/", "h"], Errno::Perm),
    ("link", &["lf/", "h"], Errno::NotDir),
    ("link", &["dang/", "h"], Errno::NoEnt),
    // A create with a last `/` looks at no name, so what a link points to does not matter. A
    // link among the folders before it is walked through.
    ("create", &["ld/"], Errno::IsDir),
    ("create", &["lf/"], Errno::IsDir),
    ("create", &["dang/"], Errno::IsDir),
    ("create", &["ld/new/"], Errno::IsDir),
    ("create", &["lf/x/"], Errno::NotDir),
    ("create", &["dang/x/"], Errno::NoEnt),
    // A name before a `..` is looked at through a link, as every name before a path's last is.
    ("stat", &["lf/.."], Errno::NotDir),
    ("stat", &["dang/.."], Errno::NoEnt),
    ("open", &["ld/../f"], Errno::Success),
    ("unlink", &["lf/../f"], Errno::NotDir),
];

/// Check that the rows left `p` and `q` as they were, and the tree `assert_tree_unchanged`
/// checks.
fn assert_folders_unchanged(fs: &Arc<dyn HandleFs>) {
    assert_eq!(
        fs.stat_path("p/q", false).unwrap().file_type,
        FileType::Directory
    );
    assert_tree_unchanged(fs);
}

/// Check that the rows left the links and what they point to as they were.
fn assert_links_unchanged(fs: &Arc<dyn HandleFs>) {
    for link in ["ld", "lf", "dang"] {
        let st = fs.stat_path(link, false).unwrap();
        assert_eq!(st.file_type, FileType::SymbolicLink, "{link}");
    }
    let errno = fs
        .stat_path("nothere", false)
        .map(|_| ())
        .map_err(|e| e.errno);
    assert_eq!(errno, Err(Errno::NoEnt));
    assert_folders_unchanged(fs);
}

#[test]
fn a_last_part_is_answered_as_a_linux_host_answers_it_on_memfs() {
    let fs = memfs_dot_tree();
    assert_rows(
        LAST_PART_ROWS,
        errnos_on_an_inline_mount(&fs, &calls_of(LAST_PART_ROWS)),
    );
    assert_rows(
        LINK_LAST_PART_ROWS,
        errnos_on_an_inline_mount(&fs, &calls_of(LINK_LAST_PART_ROWS)),
    );
    assert_links_unchanged(&fs);
}

#[test]
fn a_last_part_is_answered_as_a_linux_host_answers_it_on_a_served_mount() {
    let fs = memfs_dot_tree();
    assert_rows(
        LAST_PART_ROWS,
        errnos_on_a_served_mount(&fs, &calls_of(LAST_PART_ROWS)),
    );
    assert_rows(
        LINK_LAST_PART_ROWS,
        errnos_on_a_served_mount(&fs, &calls_of(LINK_LAST_PART_ROWS)),
    );
    assert_links_unchanged(&fs);
}

#[cfg(feature = "os-fs")]
#[test]
fn a_last_part_is_answered_as_a_linux_host_answers_it_on_a_host_folder() {
    let tmp = tempfile::tempdir().unwrap();
    std::fs::write(tmp.path().join("f"), b"x").unwrap();
    std::fs::create_dir(tmp.path().join("d")).unwrap();
    std::fs::create_dir_all(tmp.path().join("p/q")).unwrap();
    let fs = HostDirFs::open_ambient(tmp.path(), true)
        .unwrap()
        .into_arc();
    assert_rows(
        LAST_PART_ROWS,
        errnos_on_an_inline_mount(&fs, &calls_of(LAST_PART_ROWS)),
    );
    // Links need no privilege on Unix alone.
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink("d", tmp.path().join("ld")).unwrap();
        std::os::unix::fs::symlink("f", tmp.path().join("lf")).unwrap();
        std::os::unix::fs::symlink("nothere", tmp.path().join("dang")).unwrap();
        assert_rows(
            LINK_LAST_PART_ROWS,
            errnos_on_an_inline_mount(&fs, &calls_of(LINK_LAST_PART_ROWS)),
        );
        assert_links_unchanged(&fs);
    }
    assert_folders_unchanged(&fs);
}

#[test]
fn a_create_with_a_last_slash_is_eisdir_on_a_read_only_mount_too() {
    let fs = memfs_dot_tree();
    let rows: &[DotRow] = &[
        ("create", &["f/"], Errno::IsDir),
        ("create", &["new/"], Errno::IsDir),
        ("create", &["d/new/"], Errno::IsDir),
        ("create", &["new/x/"], Errno::NoEnt),
        ("create", &["new"], Errno::Perm),
    ];
    assert_rows(rows, errnos_on_a_mount_of(&fs, &calls_of(rows), false));
    assert_links_unchanged(&fs);
}

/// Each path call where a `..` climbs out of a link, in `/w` over the tree of
/// `memfs_dot_tree` and the links `lq` to `p/q`, `lll` to `lq`, `lupq` to `p/q/../q`, and `loop`
/// to itself. A climb out of a link climbs from where the link leads, as on a Linux host, so
/// `lq/..` is `p`, never the mount's root.
const CLIMB_THROUGH_LINK_ROWS: &[DotRow] = &[
    ("open", &["lq/../q"], Errno::Success),
    ("open", &["lq/../f"], Errno::NoEnt),
    ("open", &["lll/../q"], Errno::Success),
    ("open", &["lupq/../q"], Errno::Success),
    ("open", &["lq/../.."], Errno::Success),
    ("open", &["ld/../f"], Errno::Success),
    ("open", &["lf/../f"], Errno::NotDir),
    ("open", &["dang/../f"], Errno::NoEnt),
    ("open", &["loop/../f"], Errno::Loop),
    ("create", &["lq/../../f"], Errno::Success),
    ("create", &["lf/../g"], Errno::NotDir),
    ("stat", &["lq/.."], Errno::Success),
    ("stat", &["lq/../q"], Errno::Success),
    ("stat", &["lq/../f"], Errno::NoEnt),
    ("stat", &["lq/../../f"], Errno::Success),
    ("stat", &["lll/../../d"], Errno::Success),
    ("stat", &["p/../lq/../q"], Errno::Success),
    ("stat", &["lq/x/.."], Errno::NoEnt),
    ("stat", &["loop/.."], Errno::Loop),
    ("stat_nofollow", &["lq/../q"], Errno::Success),
    ("utime", &["lq/../q"], Errno::Success),
    ("readlink", &["lq/../q"], Errno::Inval),
    ("mkdir", &["lq/../q"], Errno::Exist),
    ("unlink", &["lq/../f"], Errno::NoEnt),
    ("rmdir", &["lq/../d"], Errno::NoEnt),
    ("rmdir", &["lq/.."], Errno::NotEmpty),
    ("rename", &["lq/../f", "g"], Errno::NoEnt),
    ("rename", &["f", "lq/../q"], Errno::IsDir),
    ("link", &["lq/../f", "h"], Errno::NoEnt),
    ("link", &["f", "lq/../q"], Errno::Exist),
    ("symlink", &["t", "lq/../q"], Errno::Exist),
];

/// Spellings of links and `..` that would name something outside the mount, each refused as
/// not permitted: a link that leads out, a link to such a link, a link whose target climbs
/// out, and a climb above the mount's root from where a link leads.
const ESCAPE_THROUGH_LINK_ROWS: &[DotRow] = &[
    ("stat", &["out/.."], Errno::Perm),
    ("open", &["out/../f"], Errno::Perm),
    ("mkdir", &["out/../e"], Errno::Perm),
    ("unlink", &["out/../f"], Errno::Perm),
    ("rename", &["f", "out/../g"], Errno::Perm),
    ("stat", &["lout/.."], Errno::Perm),
    ("stat", &["lupout/.."], Errno::Perm),
    ("stat", &["ld/../.."], Errno::Perm),
    ("stat", &["lq/../../.."], Errno::Perm),
    ("open", &["lll/../../../f"], Errno::Perm),
];

/// Calls from a descriptor for `d`, where `d/le` links to `d/e`. A `..` of the path's own
/// never climbs above the descriptor's folder, through a link or not.
const CLIMB_FROM_A_FOLDER_ROWS: &[DotRow] = &[
    ("stat_in_d", &["le/.."], Errno::Success),
    ("stat_in_d", &["le/../e"], Errno::Success),
    ("stat_in_d", &["le/../.."], Errno::Perm),
    ("stat_in_d", &["e/../../f"], Errno::Perm),
    ("stat_in_d", &["../f"], Errno::Perm),
];

/// The tree of `memfs_dot_tree` with the links a climb through a link is tried on, and `d/e`
/// with `d/le` linking to it.
fn memfs_link_tree() -> Arc<dyn HandleFs> {
    let fs = memfs_dot_tree();
    fs.mkdir("d/e").unwrap();
    for (target, link) in LINKS_CLIMBED_THROUGH {
        fs.symlink(target, link).unwrap();
    }
    fs
}

/// Each link a climb through a link is tried on, as its target and its path.
const LINKS_CLIMBED_THROUGH: &[(&str, &str)] = &[
    ("p/q", "lq"),
    ("lq", "lll"),
    ("p/q/../q", "lupq"),
    ("loop", "loop"),
    ("out", "lout"),
    ("d/../../outside", "lupout"),
    ("e", "d/le"),
];

/// Check that the rows of a climb through a link left the tree as it was.
fn assert_link_tree_unchanged(fs: &Arc<dyn HandleFs>) {
    for (_, link) in LINKS_CLIMBED_THROUGH {
        let st = fs.stat_path(link, false).unwrap();
        assert_eq!(st.file_type, FileType::SymbolicLink, "{link}");
    }
    for gone in ["q", "p/f", "p/g", "p/h", "outside"] {
        let errno = fs.stat_path(gone, false).map(|_| ()).map_err(|e| e.errno);
        assert_eq!(errno, Err(Errno::NoEnt), "{gone}");
    }
    assert_eq!(
        fs.stat_path("d/e", false).unwrap().file_type,
        FileType::Directory
    );
    assert_links_unchanged(fs);
}

/// Check the rows of a climb through a link on `fs`, by `errnos` for each table.
fn assert_climbs_through_links(
    fs: &Arc<dyn HandleFs>,
    errnos: impl Fn(&Arc<dyn HandleFs>, &[(&str, &[&str])]) -> Vec<u32>,
) {
    for rows in [
        CLIMB_THROUGH_LINK_ROWS,
        ESCAPE_THROUGH_LINK_ROWS,
        CLIMB_FROM_A_FOLDER_ROWS,
    ] {
        assert_rows(rows, errnos(fs, &calls_of(rows)));
    }
    assert_link_tree_unchanged(fs);
}

#[test]
fn a_climb_out_of_a_link_climbs_from_where_it_leads_on_memfs() {
    assert_climbs_through_links(&memfs_link_tree(), errnos_on_an_inline_mount);
}

#[test]
fn a_climb_out_of_a_link_climbs_from_where_it_leads_on_a_served_mount() {
    assert_climbs_through_links(&memfs_link_tree(), errnos_on_a_served_mount);
}

#[cfg(all(feature = "os-fs", unix))]
#[test]
fn a_climb_out_of_a_link_climbs_from_where_it_leads_on_a_host_folder() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().join("root");
    std::fs::create_dir_all(root.join("p/q")).unwrap();
    std::fs::create_dir_all(root.join("d/e")).unwrap();
    std::fs::create_dir(tmp.path().join("outside")).unwrap();
    std::fs::write(tmp.path().join("f"), b"outside").unwrap();
    std::fs::write(root.join("f"), b"x").unwrap();
    for (target, link) in [
        ("d", "ld"),
        ("f", "lf"),
        ("nothere", "dang"),
        ("../outside", "out"),
    ]
    .iter()
    .chain(LINKS_CLIMBED_THROUGH)
    {
        std::os::unix::fs::symlink(target, root.join(link)).unwrap();
    }
    let fs = HostDirFs::open_ambient(&root, true).unwrap().into_arc();
    assert_climbs_through_links(&fs, errnos_on_an_inline_mount);
    // A memory tree holds no link to an absolute path, and a host folder's is never followed.
    std::os::unix::fs::symlink(tmp.path(), root.join("labs")).unwrap();
    let rows: &[DotRow] = &[
        ("stat", &["labs/.."], Errno::Perm),
        ("open", &["labs/../f"], Errno::Perm),
    ];
    assert_rows(rows, errnos_on_an_inline_mount(&fs, &calls_of(rows)));
    assert!(
        std::fs::read_dir(tmp.path().join("outside"))
            .unwrap()
            .next()
            .is_none()
    );
    assert_eq!(std::fs::read(tmp.path().join("f")).unwrap(), b"outside");
}

/// Climbs through links in `/w` where a memory mount sits at `/w/n`, over the tree of
/// `nested_mount_tree`. Each path's text stays out of `n`, but where its links lead passes
/// through it, so each is refused as not permitted: a mount is never reached through the
/// folder of the mount that holds it.
const AROUND_A_NESTED_MOUNT_ROWS: &[DotRow] = &[
    ("stat", &["lns/.."], Errno::Perm),
    ("open", &["lns/../shadow.txt"], Errno::Perm),
    ("stat", &["lns/../sub"], Errno::Perm),
    ("stat", &["lup/.."], Errno::Perm),
    ("mkdir", &["lns/../made"], Errno::Perm),
    ("stat", &["n"], Errno::Perm),
    ("stat", &["d/.."], Errno::Success),
    ("stat", &["ld/../d"], Errno::Success),
];

/// A memory tree with the folder `n`, which holds `shadow.txt` and the folder `sub`, the folder
/// `d`, and the links `lns` to `n/sub`, `lup` to `d/../n/sub`, and `ld` to `d`.
fn nested_mount_tree() -> Arc<dyn HandleFs> {
    let fs = MemFs::new(true, 1024 * 1024);
    fs.add_file_bytes("n/shadow.txt", b"shadow".to_vec());
    fs.add_dir("n/sub");
    fs.add_dir("d");
    let fs = fs.into_arc();
    for (target, link) in NESTED_MOUNT_LINKS {
        fs.symlink(target, link).unwrap();
    }
    fs
}

const NESTED_MOUNT_LINKS: &[(&str, &str)] = &[("n/sub", "lns"), ("d/../n/sub", "lup"), ("d", "ld")];

/// The mounts of a climb around a nested mount: `outer` at `/w`, the program's descriptor 3,
/// and an empty memory mount at `/w/n`.
fn around_a_nested_mount(outer: MountBackend) -> WasiConfig {
    WasiConfig {
        mounts: vec![
            MountSpec {
                guest_path: "/w".into(),
                writable: true,
                backend: outer,
                count_calls: true,
            },
            MountSpec {
                guest_path: "/w/n".into(),
                writable: true,
                backend: MountBackend::Inline(MemFs::new(true, 1024).into_arc()),
                count_calls: true,
            },
        ],
        ..WasiConfig::default()
    }
}

/// Check the rows around a nested mount, with `outer` serving `/w` from `fs`, and that no
/// row made anything in `fs`.
fn assert_climbs_around_a_nested_mount(fs: &Arc<dyn HandleFs>, served: bool) {
    let rows = AROUND_A_NESTED_MOUNT_ROWS;
    let wat = rows_wat(&calls_of(rows));
    let (res, _, mem) = if served {
        let mut asked = Vec::new();
        run_wat_with_host(
            &wat,
            around_a_nested_mount(MountBackend::Host { mount_id: 7 }),
            |req| serve_from(fs.as_ref(), &mut asked, req),
        )
    } else {
        run_wat(
            &wat,
            around_a_nested_mount(MountBackend::Inline(Arc::clone(fs))),
        )
    };
    res.unwrap();
    let got = (0..rows.len())
        .map(|row| read_u32_le(&mem, row * 4))
        .collect();
    assert_rows(rows, got);
    for gone in ["made", "n/made"] {
        let errno = fs.stat_path(gone, false).map(|_| ()).map_err(|e| e.errno);
        assert_eq!(errno, Err(Errno::NoEnt), "{gone}");
    }
}

#[test]
fn a_climb_through_a_link_never_reaches_into_a_nested_mount_on_memfs() {
    assert_climbs_around_a_nested_mount(&nested_mount_tree(), false);
}

#[test]
fn a_climb_through_a_link_never_reaches_into_a_nested_mount_on_a_served_mount() {
    assert_climbs_around_a_nested_mount(&nested_mount_tree(), true);
}

#[cfg(all(feature = "os-fs", unix))]
#[test]
fn a_climb_through_a_link_never_reaches_into_a_nested_mount_on_a_host_folder() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    std::fs::create_dir_all(root.join("n/sub")).unwrap();
    std::fs::write(root.join("n/shadow.txt"), b"shadow").unwrap();
    std::fs::create_dir(root.join("d")).unwrap();
    for (target, link) in NESTED_MOUNT_LINKS {
        std::os::unix::fs::symlink(target, root.join(link)).unwrap();
    }
    let fs = HostDirFs::open_ambient(root, true).unwrap().into_arc();
    assert_climbs_around_a_nested_mount(&fs, false);
}

/// Answer a served mount whose every name is a folder but the last names `links` holds, each
/// a link to its target, noting each path the mount is asked for in `asked`.
fn serve_links(
    links: &[(&str, String)],
    asked: &mut Vec<String>,
    req: WasiHostRequest,
) -> WasiHostReply {
    let WasiHostRequest::Fs(fs_req) = req else {
        panic!("unexpected host request {req:?}");
    };
    let link_of = |path: &str| {
        let last = path.rsplit('/').next().unwrap_or("");
        links
            .iter()
            .find(|(name, _)| *name == last)
            .map(|(_, t)| t.clone())
    };
    WasiHostReply::Fs(match fs_req {
        FsRequest::StatPath { path, .. } => {
            asked.push(path.clone());
            Ok(FsReply::Stat(match link_of(&path) {
                Some(target) => FileStat::symlink(2, target.len() as u64, 0),
                None => FileStat::directory(1, 0),
            }))
        }
        FsRequest::Readlink { path, .. } => {
            asked.push(path.clone());
            link_of(&path)
                .map(FsReply::LinkTarget)
                .ok_or_else(|| FsError::errno(Errno::Inval))
        }
        other => panic!("unexpected file request {other:?}"),
    })
}

#[test]
fn a_link_target_or_a_walked_path_past_4096_bytes_is_enametoolong() {
    // A link's target is a path, held to a path's 4,096 bytes, and so is each path a walk
    // passes through, so no lookup is ever asked for a longer one.
    let links = [
        ("ok", format!("{}b", "b/".repeat(999))),
        ("long", "a/".repeat(2500)),
        ("huge", "a/".repeat(20_000)),
        ("l1", format!("{}l2", "b/".repeat(1000))),
        ("l2", format!("{}c", "c/".repeat(1100))),
    ];
    let rows: &[DotRow] = &[
        ("stat", &["ok/.."], Errno::Success),
        ("stat", &["long/.."], Errno::NameTooLong),
        ("stat", &["huge/.."], Errno::NameTooLong),
        ("stat", &["l1/../.."], Errno::NameTooLong),
    ];
    for row in rows {
        let mut asked = Vec::new();
        let (res, _, mem) = run_wat_with_host(
            &rows_wat(&calls_of(std::slice::from_ref(row))),
            served_mount_config(),
            |req| serve_links(&links, &mut asked, req),
        );
        res.unwrap();
        assert_rows(std::slice::from_ref(row), vec![read_u32_le(&mem, 0)]);
        let longest = asked.iter().map(String::len).max().unwrap_or(0);
        assert!(
            longest <= 4096,
            "{row:?} asked for a path of {longest} bytes"
        );
    }
}

#[test]
fn a_long_walk_on_a_served_mount_stops_at_an_interrupt() {
    // Each `..` a walk climbs is a lookup on the served mount, and the run is read for an
    // interrupt before each, so a deadline or a cancel stops a long walk between two of them.
    let links = [("lw", format!("{}d", "d/../".repeat(800)))];
    let rows: &[(&str, &[&str])] = &[("stat", &["lw/.."])];
    let mut asked = Vec::new();
    let (res, _, _) = run_wat_interrupted(&rows_wat(rows), served_mount_config(), 10, |req| {
        serve_links(&links, &mut asked, req)
    });
    let err = res.expect_err("the run must be interrupted");
    assert!(format!("{err:#}").contains("interrupted"), "{err:#}");
    assert!(asked.len() < 10, "asked {} lookups", asked.len());
}

/// A writable mount the caller serves at `/remote`.
fn served_mount_config() -> WasiConfig {
    WasiConfig {
        mounts: vec![MountSpec {
            guest_path: "/remote".into(),
            writable: true,
            backend: MountBackend::Host { mount_id: 7 },
            count_calls: true,
        }],
        ..WasiConfig::default()
    }
}

/// Answer a served mount's request from `backend`, after noting its method in `asked`. A close
/// is noted "close" when it commits and "close uncommitted" when it does not.
fn serve_from(
    backend: &dyn HandleFs,
    asked: &mut Vec<&'static str>,
    req: WasiHostRequest,
) -> WasiHostReply {
    let WasiHostRequest::Fs(fs_req) = req else {
        panic!("unexpected host request {req:?}");
    };
    asked.push(match fs_req {
        FsRequest::Close { commit: false, .. } => "close uncommitted",
        _ => fs_req.method_name(),
    });
    let unit = |r: Result<(), FsError>| r.map(|()| FsReply::Unit);
    WasiHostReply::Fs(match fs_req {
        FsRequest::StatPath {
            path,
            follow_symlinks,
            ..
        } => backend.stat_path(&path, follow_symlinks).map(FsReply::Stat),
        FsRequest::Open {
            path,
            folder_only,
            follow_symlinks,
            open_flags,
            access,
            fd_flags,
            ..
        } => backend
            .open(
                &path,
                folder_only,
                follow_symlinks,
                open_flags,
                access,
                fd_flags,
            )
            .map(FsReply::Opened),
        FsRequest::Close { handle, commit, .. } => unit(backend.close(handle, commit)),
        FsRequest::ReaddirPage {
            handle,
            cursor,
            max_entries,
            ..
        } => backend
            .readdir_page(handle, cursor.as_deref(), max_entries)
            .map(FsReply::DirPage),
        FsRequest::Mkdir { path, .. } => unit(backend.mkdir(&path)),
        FsRequest::Remove { path, .. } => unit(backend.unlink(&path)),
        FsRequest::Rmdir { path, .. } => unit(backend.rmdir(&path)),
        FsRequest::Rename {
            old_path, new_path, ..
        } => unit(backend.rename(&old_path, &new_path)),
        FsRequest::SetTimes {
            path,
            handle,
            follow_symlinks,
            atim,
            mtim,
            ..
        } => unit(backend.set_times(path.as_deref(), handle, follow_symlinks, atim, mtim)),
        FsRequest::Readlink { path, .. } => backend.readlink(&path).map(FsReply::LinkTarget),
        FsRequest::Symlink {
            target, link_path, ..
        } => unit(backend.symlink(&target, &link_path)),
        FsRequest::Link {
            old_path,
            new_path,
            follow_symlinks,
            ..
        } => unit(backend.link(&old_path, &new_path, follow_symlinks)),
        other => panic!("unexpected file request {other:?}"),
    })
}

#[test]
fn a_served_mount_is_not_asked_once_the_run_is_interrupted() {
    let backend = MemFs::new(true, 1024);
    backend.add_file_bytes("x", b"x".to_vec());
    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $path_filestat_get (param i32 i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "x")
      (func (export "_start")
        (drop (call $path_filestat_get (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 1) (i32.const 256)))
      )
    )
    "#;
    // The run is found interrupted at its first reading, as one the caller cancelled while the
    // program ran on since its last call is.
    let mut asked = Vec::new();
    let (res, state, _) = run_wat_interrupted(wat, served_mount_config(), 1, |req| {
        serve_from(&backend, &mut asked, req)
    });
    assert!(res.is_err(), "an interrupted run goes on");
    assert!(asked.is_empty(), "the caller was asked {asked:?}");
    assert_eq!(state.file_record().calls.values().sum::<u64>(), 0);
}

#[test]
fn a_close_on_a_served_mount_leaves_the_file_to_the_ending_once_the_run_is_interrupted() {
    let backend = MemFs::new(true, 1024);
    backend.add_file_bytes("x", b"x".to_vec());
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "x")
      (func (export "_start")
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 1)
          (i32.const 0) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (drop (call $fd_close (i32.load (i32.const 100))))
      )
    )
    "#,
        r_rw = rights::FILE_RW,
    );
    // The open reads the interrupt before and after its call; the close finds it set at the
    // third reading, before it asks the caller anything.
    let mut asked = Vec::new();
    let (res, state, _) = run_wat_interrupted(&wat, served_mount_config(), 3, |req| {
        serve_from(&backend, &mut asked, req)
    });
    assert!(res.is_err(), "an interrupted run goes on");
    assert_eq!(asked, vec!["open"]);
    let open = state.open_handles_in_fd_order();
    assert_eq!(open.len(), 1, "the ending has no file left to close");
    assert_eq!(open[0].mount_id, 7);
}

#[test]
fn a_close_that_has_begun_on_a_served_mount_is_sent_once_whatever_comes_after() {
    let backend = MemFs::new(true, 1024);
    backend.add_file_bytes("x", b"x".to_vec());
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "x")
      (func (export "_start")
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 1)
          (i32.const 0) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (drop (call $fd_close (i32.load (i32.const 100))))
      )
    )
    "#,
        r_rw = rights::FILE_RW,
    );
    // The open reads the interrupt before and after its call, and the close once before the
    // file leaves the table. The run is found interrupted at the fourth reading, after the
    // close has begun: the close is sent, committed, exactly once.
    let mut asked = Vec::new();
    let (res, state, _) = run_wat_interrupted(&wat, served_mount_config(), 4, |req| {
        serve_from(&backend, &mut asked, req)
    });
    assert!(res.is_err(), "an interrupted run goes on");
    assert_eq!(asked, vec!["open", "close"]);
    assert!(state.open_handles_in_fd_order().is_empty());
}

#[test]
fn a_file_a_renumber_displaces_on_a_served_mount_is_closed_once_whatever_comes_after() {
    let backend = MemFs::new(true, 1024);
    backend.add_file_bytes("a", b"a".to_vec());
    backend.add_file_bytes("b", b"b".to_vec());
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_renumber" (func $fd_renumber (param i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "a")
      (data (i32.const 1040) "b")
      (func (export "_start")
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 1)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1040) (i32.const 1)
          (i32.const 0) (i64.const {r_ro}) (i64.const 0) (i32.const 0) (i32.const 104)))
        (drop (call $fd_renumber (i32.load (i32.const 100)) (i32.load (i32.const 104))))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
    );
    // Each open reads the interrupt twice, and the renumber once before `b` leaves the table.
    // The sixth reading, after that, finds the run interrupted: `b` is closed exactly once and
    // `a`, still in the table, is left for the ending.
    let mut asked = Vec::new();
    let (res, state, _) = run_wat_interrupted(&wat, served_mount_config(), 6, |req| {
        serve_from(&backend, &mut asked, req)
    });
    assert!(res.is_err(), "an interrupted run goes on");
    assert_eq!(asked, vec!["open", "open", "close"]);
    assert_eq!(state.open_handles_in_fd_order().len(), 1);
}

#[test]
fn a_preopens_folder_handle_on_a_served_mount_is_closed_once_after_a_stop() {
    let backend = MemFs::new(true, 1024);
    backend.add_file_bytes("x", b"x".to_vec());
    let wat = r#"
    (module
      (import "wasi_snapshot_preview1" "fd_readdir" (func $fd_readdir (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (drop (call $fd_readdir (i32.const 3) (i32.const 1024) (i32.const 256) (i64.const 0) (i32.const 100)))
        (drop (call $fd_close (i32.const 3)))
      )
    )
    "#;
    // The listing opens the preopen's folder handle and reads a page, two readings each. The
    // run's ending never closes a preopen's handle, so the program's close is its only close,
    // and it is sent though the run is found interrupted at the fifth reading.
    let mut asked = Vec::new();
    let (res, _, _) = run_wat_interrupted(wat, served_mount_config(), 5, |req| {
        serve_from(&backend, &mut asked, req)
    });
    assert!(res.is_err(), "an interrupted run goes on");
    assert_eq!(asked, vec!["open", "readdir_page", "close uncommitted"]);
}

#[test]
fn a_close_at_the_file_call_limit_leaves_the_file_to_the_ending() {
    let backend = MemFs::new(true, 1024);
    backend.add_file_bytes("x", b"x".to_vec());
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "x")
      (func (export "_start")
        (drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 1024) (i32.const 1)
          (i32.const 0) (i64.const {r_rw}) (i64.const 0) (i32.const 0) (i32.const 100)))
        (drop (call $fd_close (i32.load (i32.const 100))))
      )
    )
    "#,
        r_rw = rights::FILE_RW,
    );
    // The open spends the only file call, so the close stops the run before the file leaves
    // the table, and the ending closes it.
    let cfg = WasiConfig {
        max_file_calls: Some(1),
        ..served_mount_config()
    };
    let mut asked = Vec::new();
    let (res, state, _) = run_wat_with_host(&wat, cfg, |req| serve_from(&backend, &mut asked, req));
    let err = res.expect_err("the run stops at the limit");
    assert!(
        matches!(
            err.downcast_ref::<WasiExit>(),
            Some(WasiExit::OutOfFileCalls)
        ),
        "{err:#}"
    );
    assert_eq!(asked, vec!["open"]);
    assert_eq!(state.open_handles_in_fd_order().len(), 1);
}

// ---------------------------------------------------------------------------
// A poll answers for what a number names now: after a renumber, a close, or on a mount
// ---------------------------------------------------------------------------

/// One poll of one subscription after `setup`, on a writable mount at `/work` (descriptor 3)
/// that holds `f.txt`, `g.txt`, and the folder `d`, with eight bytes on stdin. `setup` may set
/// `$f` and `$g` with `$open_ro`, `$open_rw`, or `$open_dir` and must leave the number to poll in
/// `$p`. Returns the poll's own errno, the count of events, and the event's errno and byte count.
fn poll_after(setup: &str, event: u8) -> (u32, u32, u16, u64) {
    let mem_fs = MemFs::new(true, 4096);
    mem_fs.add_file_bytes("f.txt", b"f-bytes".to_vec());
    mem_fs.add_file_bytes("g.txt", b"g-bytes".to_vec());
    mem_fs.add_dir("d");
    let cfg = WasiConfig {
        stdin: b"in-bytes".to_vec(),
        mounts: vec![MountSpec {
            guest_path: "/work".into(),
            writable: true,
            backend: MountBackend::Inline(mem_fs.into_arc()),
            count_calls: true,
        }],
        ..WasiConfig::default()
    };
    let wat = format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_renumber" (func $renumber (param i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_close" (func $close (param i32) (result i32)))
      (import "wasi_snapshot_preview1" "poll_oneoff" (func $poll_oneoff (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 1024) "f.txt")
      (data (i32.const 1032) "g.txt")
      (data (i32.const 1040) "d")
      (func $check (param i32) (if (local.get 0) (then unreachable)))
      (func $open (param $path i32) (param $len i32) (param $oflags i32) (param $rights i64) (result i32)
        (call $check (call $path_open (i32.const 3) (i32.const 0) (local.get $path) (local.get $len)
          (local.get $oflags) (local.get $rights) (i64.const 0) (i32.const 0) (i32.const 96)))
        (i32.load (i32.const 96)))
      (func $open_ro (param $path i32) (result i32)
        (call $open (local.get $path) (i32.const 5) (i32.const 0) (i64.const {r_ro})))
      (func $open_rw (param $path i32) (result i32)
        (call $open (local.get $path) (i32.const 5) (i32.const 0) (i64.const {r_rw})))
      (func $open_dir (result i32)
        (call $open (i32.const 1040) (i32.const 1) (i32.const {o_dir}) (i64.const {r_ro})))
      (func (export "_start")
        (local $f i32)
        (local $g i32)
        (local $p i32)
        {setup}
        (i64.store (i32.const 128) (i64.const 7))
        (i32.store8 (i32.const 136) (i32.const {event}))
        (i32.store (i32.const 144) (local.get $p))
        (i32.store (i32.const 0)
          (call $poll_oneoff (i32.const 128) (i32.const 256) (i32.const 1) (i32.const 320)))
      )
    )
    "#,
        r_ro = rights::FILE_RO,
        r_rw = rights::FILE_RW,
        o_dir = oflags::DIRECTORY,
    );
    let (res, _state, mem) = run_wat(&wat, cfg);
    res.unwrap();
    let errno = u16::from_le_bytes(mem[264..266].try_into().unwrap());
    (
        read_u32_le(&mem, 0),
        read_u32_le(&mem, 320),
        errno,
        read_u64_le(&mem, 272),
    )
}

const READ: u8 = eventtype::FD_READ;
const WRITE: u8 = eventtype::FD_WRITE;
const OPEN_F: &str = "(local.set $f (call $open_ro (i32.const 1024)))";
const OPEN_G: &str = "(local.set $g (call $open_ro (i32.const 1032)))";

#[test]
fn a_poll_answers_for_what_each_number_names_after_a_renumber_or_a_close() {
    let ok = Errno::Success.as_u16();
    let badf = Errno::Badf.as_u16();
    let cases: Vec<(&str, String, u8, (u16, u64))> = vec![
        // A file the program opened on a mount is ready to read; stdin reports its bytes left.
        (
            "a mount's file",
            format!("{OPEN_F} (local.set $p (local.get $f))"),
            READ,
            (ok, 1),
        ),
        (
            "stdin",
            "(local.set $p (i32.const 0))".into(),
            READ,
            (ok, 8),
        ),
        (
            "a mount's file opened for writing",
            "(local.set $f (call $open_rw (i32.const 1024))) (local.set $p (local.get $f))".into(),
            WRITE,
            (ok, 65536),
        ),
        (
            "a mount's file opened for reading only, polled for writing",
            format!("{OPEN_F} (local.set $p (local.get $f))"),
            WRITE,
            (badf, 0),
        ),
        // A number the program never held, or closed, is not ready: it answers EBADF.
        (
            "a number never given",
            "(local.set $p (i32.const 99))".into(),
            READ,
            (badf, 0),
        ),
        (
            "a closed file",
            format!(
                "{OPEN_F} (call $check (call $close (local.get $f))) (local.set $p (local.get $f))"
            ),
            READ,
            (badf, 0),
        ),
        // A folder is no stream to read: the mount's preopen and a folder it opened.
        (
            "the mount's preopen",
            "(local.set $p (i32.const 3))".into(),
            READ,
            (badf, 0),
        ),
        (
            "a mount's folder",
            "(local.set $f (call $open_dir)) (local.set $p (local.get $f))".into(),
            READ,
            (badf, 0),
        ),
        // After a renumber, the old number is gone and the new one names the moved file.
        (
            "a file renumbered away, at its old number",
            format!(
                "{OPEN_F} {OPEN_G} (call $check (call $renumber (local.get $f) (local.get $g))) \
                 (local.set $p (local.get $f))"
            ),
            READ,
            (badf, 0),
        ),
        (
            "a file renumbered away, at its new number",
            format!(
                "{OPEN_F} {OPEN_G} (call $check (call $renumber (local.get $f) (local.get $g))) \
                 (local.set $p (local.get $g))"
            ),
            READ,
            (ok, 1),
        ),
        (
            "a file renumbered onto the mount's preopen",
            format!(
                "{OPEN_F} (call $check (call $renumber (local.get $f) (i32.const 3))) (local.set $p (i32.const 3))"
            ),
            READ,
            (ok, 1),
        ),
        // A file renumbered onto stdin answers as the file, not with stdin's bytes left.
        (
            "a file renumbered onto stdin",
            format!(
                "{OPEN_F} (call $check (call $renumber (local.get $f) (i32.const 0))) (local.set $p (i32.const 0))"
            ),
            READ,
            (ok, 1),
        ),
        // A read-only file renumbered onto stdout is readable there and no longer writable.
        (
            "a read-only file renumbered onto stdout, for reading",
            format!(
                "{OPEN_F} (call $check (call $renumber (local.get $f) (i32.const 1))) (local.set $p (i32.const 1))"
            ),
            READ,
            (ok, 1),
        ),
        (
            "a read-only file renumbered onto stdout, for writing",
            format!(
                "{OPEN_F} (call $check (call $renumber (local.get $f) (i32.const 1))) (local.set $p (i32.const 1))"
            ),
            WRITE,
            (badf, 0),
        ),
        // stdout renumbered onto a file's number is stdout there: writable, and not readable.
        (
            "stdout renumbered onto a file's number, for writing",
            format!(
                "{OPEN_F} (call $check (call $renumber (i32.const 1) (local.get $f))) (local.set $p (local.get $f))"
            ),
            WRITE,
            (ok, 65536),
        ),
        (
            "stdout renumbered onto a file's number, for reading",
            format!(
                "{OPEN_F} (call $check (call $renumber (i32.const 1) (local.get $f))) (local.set $p (local.get $f))"
            ),
            READ,
            (badf, 0),
        ),
        (
            "stdout after it was renumbered away",
            format!(
                "{OPEN_F} (call $check (call $renumber (i32.const 1) (local.get $f))) (local.set $p (i32.const 1))"
            ),
            WRITE,
            (badf, 0),
        ),
    ];
    let mut wrong = Vec::new();
    for (name, setup, event, want) in &cases {
        let (poll, nevents, errno, nbytes) = poll_after(setup, *event);
        // An event's errno is the answer for its descriptor; the poll itself succeeds.
        if (poll, nevents, (errno, nbytes)) != (0, 1, *want) {
            wrong.push(format!(
                "{name}: poll {poll}, {nevents} events, errno {errno}, {nbytes} bytes; want {want:?}"
            ));
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}
fn atk_bytes(b: &[u8]) -> String {
    b.iter().map(|c| format!("\\{c:02x}")).collect()
}

/// One call, at fd 3 or at a folder `dir` opened first. Errno at mem[0], a readdir's at mem[4],
/// its bytes used at mem[8].
fn attack_wat(call: &str, paths: &[&[u8]], dir: Option<&str>) -> String {
    let mut data = String::new();
    let mut args = Vec::new();
    for (i, p) in paths.iter().enumerate() {
        let at = 8192 + i * 8192;
        data.push_str(&format!("(data (i32.const {at}) \"{}\")\n", atk_bytes(p)));
        args.push(format!("(i32.const {at}) (i32.const {})", p.len()));
    }
    let mut prelude = String::new();
    let fd = if let Some(d) = dir {
        data.push_str(&format!(
            "(data (i32.const 4096) \"{}\")\n",
            atk_bytes(d.as_bytes())
        ));
        prelude = format!(
            "(drop (call $path_open (i32.const 3) (i32.const 0) (i32.const 4096) (i32.const {}) \
             (i32.const {}) (i64.const {}) (i64.const -1) (i32.const 0) (i32.const 1020)))",
            d.len(),
            oflags::DIRECTORY,
            rights::DIR_RW
        );
        "(i32.load (i32.const 1020))".to_string()
    } else {
        "(i32.const 3)".to_string()
    };
    let open = |dirflags: u32, of: u16, rb: u64| {
        format!(
            "(call $path_open {fd} (i32.const {dirflags}) {} (i32.const {of}) (i64.const {rb}) \
             (i64.const 0) (i32.const 0) (i32.const 2048))",
            args[0]
        )
    };
    let body = match call {
        "open" => open(1, 0, rights::FILE_RO),
        "open_nofollow" => open(0, 0, rights::FILE_RO),
        "create" => open(1, oflags::CREAT, rights::FILE_RW),
        "trunc" => open(1, oflags::TRUNC, rights::FILE_RW),
        "create_trunc" => open(1, oflags::CREAT | oflags::TRUNC, rights::FILE_RW),
        "opendir" => format!(
            "{} (if (i32.eqz (i32.load (i32.const 0))) (then (i32.store (i32.const 4) \
             (call $fd_readdir (i32.load (i32.const 2048)) (i32.const 32768) (i32.const 4096) \
             (i64.const 0) (i32.const 8)))))",
            format_args!(
                "(i32.store (i32.const 0) {})",
                open(1, oflags::DIRECTORY, rights::DIR_RO)
            )
        ),
        "stat" => format!(
            "(call $path_filestat_get {fd} (i32.const 1) {} (i32.const 2048))",
            args[0]
        ),
        "stat_nofollow" => {
            format!(
                "(call $path_filestat_get {fd} (i32.const 0) {} (i32.const 2048))",
                args[0]
            )
        }
        "utime" => format!(
            "(call $path_filestat_set_times {fd} (i32.const 1) {} (i64.const 0) (i64.const 0) \
             (i32.const {}))",
            args[0],
            wasiverse_wasi_p1::types::fstflags::ATIM_NOW
        ),
        "readlink" => format!(
            "(call $path_readlink {fd} {} (i32.const 2048) (i32.const 64) (i32.const 2112))",
            args[0]
        ),
        "mkdir" => format!("(call $path_create_directory {fd} {})", args[0]),
        "unlink" => format!("(call $path_unlink_file {fd} {})", args[0]),
        "rmdir" => format!("(call $path_remove_directory {fd} {})", args[0]),
        "rename" => format!("(call $path_rename {fd} {} {fd} {})", args[0], args[1]),
        "link" => format!(
            "(call $path_link {fd} (i32.const 0) {} {fd} {})",
            args[0], args[1]
        ),
        "link_follow" => {
            format!(
                "(call $path_link {fd} (i32.const 1) {} {fd} {})",
                args[0], args[1]
            )
        }
        "symlink" => format!("(call $path_symlink {} {fd} {})", args[0], args[1]),
        other => unreachable!("{other}"),
    };
    let body = if call == "opendir" {
        body
    } else {
        format!("(i32.store (i32.const 0) {body})")
    };
    format!(
        r#"
    (module
      (import "wasi_snapshot_preview1" "path_open" (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "fd_readdir" (func $fd_readdir (param i32 i32 i32 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_get" (func $path_filestat_get (param i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_filestat_set_times" (func $path_filestat_set_times (param i32 i32 i32 i32 i64 i64 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_readlink" (func $path_readlink (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_create_directory" (func $path_create_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_unlink_file" (func $path_unlink_file (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_remove_directory" (func $path_remove_directory (param i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_rename" (func $path_rename (param i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_link" (func $path_link (param i32 i32 i32 i32 i32 i32 i32) (result i32)))
      (import "wasi_snapshot_preview1" "path_symlink" (func $path_symlink (param i32 i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 2)
      {data}
      (func (export "_start")
        {prelude}
        {body}
      )
    )
    "#
    )
}

fn atk_inline(
    mounts: Vec<MountSpec>,
    call: &str,
    paths: &[&[u8]],
    dir: Option<&str>,
) -> (u32, u32, u32) {
    let cfg = WasiConfig {
        mounts,
        ..WasiConfig::default()
    };
    let (res, _, mem) = run_wat(&attack_wat(call, paths, dir), cfg);
    res.unwrap();
    (
        read_u32_le(&mem, 0),
        read_u32_le(&mem, 4),
        read_u32_le(&mem, 8),
    )
}

fn atk_mount(fs: &Arc<dyn HandleFs>, writable: bool) -> Vec<MountSpec> {
    vec![MountSpec {
        guest_path: "/w".into(),
        writable,
        backend: MountBackend::Inline(Arc::clone(fs)),
        count_calls: true,
    }]
}

/// Run one call on a served mount backed by `fs`, recording each request.
fn atk_served(
    fs: &dyn HandleFs,
    call: &str,
    paths: &[&[u8]],
    dir: Option<&str>,
) -> (u32, Vec<String>) {
    let mut asked = Vec::new();
    let mut log = Vec::new();
    let (res, _, mem) = run_wat_with_host(
        &attack_wat(call, paths, dir),
        WasiConfig {
            max_file_calls: None,
            ..served_mount_config()
        },
        |req| {
            log.push(format!("{req:?}"));
            serve_from(fs, &mut asked, req)
        },
    );
    res.unwrap();
    (read_u32_le(&mem, 0), log)
}

/// Names, joined by `/`, of exactly `len` bytes, each name at most 250 bytes of `fill`.
fn names_of_len(len: usize, fill: &str) -> String {
    let name = |k: usize| {
        let mut s = String::new();
        while s.len() + fill.len() <= k {
            s.push_str(fill);
        }
        while s.len() < k {
            s.push('a');
        }
        s
    };
    let mut out = String::new();
    let mut left = len;
    while left > 251 {
        out.push_str(&name(250));
        out.push('/');
        left -= 251;
    }
    if left == 251 {
        out.push_str(&name(249));
        out.push('/');
        left = 1;
    }
    out.push_str(&name(left));
    assert_eq!(out.len(), len);
    assert!(out.split('/').all(|n| !n.is_empty() && n.len() <= 255));
    out
}

fn bound_memfs() -> Arc<dyn HandleFs> {
    let fs = MemFs::new(true, 1 << 20);
    fs.add_dir("d");
    fs.add_dir("dd");
    fs.add_dir("ddd");
    fs.into_arc()
}

#[test]
fn a_link_target_of_4096_bytes_is_followed_and_one_of_4097_is_too_long() {
    // A target is held to a path's 4,096 bytes, at the byte.
    for (target_len, want) in [(4096usize, Errno::Success), (4097, Errno::NameTooLong)] {
        let tail = if target_len == 4096 { "dd" } else { "ddd" };
        let target = format!("{}{tail}", "./".repeat(2047));
        assert_eq!(target.len(), target_len);
        let fs = bound_memfs();
        fs.symlink(&target, "l").unwrap();
        let (e, _, _) = atk_inline(atk_mount(&fs, true), "stat", &[b"l/.."], None);
        let (s, _) = atk_served(fs.as_ref(), "stat", &[b"l/.."], None);
        assert_eq!((e, s), (want as u32, want as u32), "target {target_len}");
    }
}

#[test]
fn a_walked_path_of_4096_bytes_is_looked_up_and_one_of_4097_is_too_long() {
    // `d/l` links to names that make the walked guest path `/w/d/<names>` exactly `abs` long,
    // then climbs out of the last. A path that passes the bound is looked up and is missing.
    for fill in ["a", "é"] {
        for (abs, want) in [(4096usize, Errno::NoEnt), (4097, Errno::NameTooLong)] {
            let mk = |prefix: &str| {
                let names = names_of_len(abs - prefix.len(), fill);
                let fs = bound_memfs();
                fs.symlink(&format!("{names}/.."), "d/l").unwrap();
                fs
            };
            let fs = mk("/w/d/");
            let (e, _, _) = atk_inline(atk_mount(&fs, true), "stat", &[b"d/l/.."], None);
            let fs = mk("/remote/d/");
            let (s, _) = atk_served(fs.as_ref(), "stat", &[b"d/l/.."], None);
            assert_eq!(
                (e, s),
                (want as u32, want as u32),
                "fill {fill:?} abs {abs}"
            );
        }
    }
}

#[test]
fn a_programs_own_path_of_4096_bytes_with_a_climb_is_looked_up_and_4097_is_too_long() {
    // The program's own path at the raw bound, climbing after its names.
    for (len, want) in [(4096usize, Errno::NoEnt), (4097, Errno::NameTooLong)] {
        let names = names_of_len(len - 3, "a");
        let raw = format!("{names}/..");
        assert_eq!(raw.len(), len);
        let fs = bound_memfs();
        let (e, _, _) = atk_inline(atk_mount(&fs, true), "stat", &[raw.as_bytes()], None);
        assert_eq!(e, want as u32, "own {len}");
    }
}

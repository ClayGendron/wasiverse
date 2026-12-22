//! The store, the linker, and the run loop that the tests of the preview1 layer share. Each test
//! writes the body of its module, and the run gives the module every preview1 import, each under
//! its own name.

#![allow(dead_code)]

use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll, Waker};
use wasiverse_wasi_p1::{
    WasiConfig, WasiHostAccess, WasiHostReply, WasiHostRequest, WasiState, register_wasi_p1,
};
use wasmtime::{Engine, Linker, Module, Store};

/// Each preview1 function with its parameters, `i` for an i32 and `l` for an i64. All but
/// `proc_exit` return an errno.
const SIGNATURES: [(&str, &str); 46] = [
    ("args_get", "ii"),
    ("args_sizes_get", "ii"),
    ("clock_res_get", "ii"),
    ("clock_time_get", "ili"),
    ("environ_get", "ii"),
    ("environ_sizes_get", "ii"),
    ("fd_advise", "illi"),
    ("fd_allocate", "ill"),
    ("fd_close", "i"),
    ("fd_datasync", "i"),
    ("fd_fdstat_get", "ii"),
    ("fd_fdstat_set_flags", "ii"),
    ("fd_fdstat_set_rights", "ill"),
    ("fd_filestat_get", "ii"),
    ("fd_filestat_set_size", "il"),
    ("fd_filestat_set_times", "illi"),
    ("fd_pread", "iiili"),
    ("fd_prestat_dir_name", "iii"),
    ("fd_prestat_get", "ii"),
    ("fd_pwrite", "iiili"),
    ("fd_read", "iiii"),
    ("fd_readdir", "iiili"),
    ("fd_renumber", "ii"),
    ("fd_seek", "ilii"),
    ("fd_sync", "i"),
    ("fd_tell", "ii"),
    ("fd_write", "iiii"),
    ("path_create_directory", "iii"),
    ("path_filestat_get", "iiiii"),
    ("path_filestat_set_times", "iiiilli"),
    ("path_link", "iiiiiii"),
    ("path_open", "iiiiillii"),
    ("path_readlink", "iiiiii"),
    ("path_remove_directory", "iii"),
    ("path_rename", "iiiiii"),
    ("path_symlink", "iiiii"),
    ("path_unlink_file", "iii"),
    ("poll_oneoff", "iiii"),
    ("proc_exit", "i"),
    ("proc_raise", "i"),
    ("random_get", "ii"),
    ("sched_yield", ""),
    ("sock_accept", "iii"),
    ("sock_recv", "iiiiii"),
    ("sock_send", "iiiii"),
    ("sock_shutdown", "ii"),
];

/// `wat` with every preview1 import written at the head of its module.
fn with_imports(wat: &str) -> String {
    let imports: String = SIGNATURES
        .iter()
        .map(|&(name, params)| {
            let params: String = params
                .chars()
                .map(|c| if c == 'l' { " i64" } else { " i32" })
                .collect();
            let result = if name == "proc_exit" {
                ""
            } else {
                " (result i32)"
            };
            format!(
                "\n(import \"wasi_snapshot_preview1\" \"{name}\" \
                 (func ${name} (param{params}){result}))"
            )
        })
        .collect();
    assert!(wat.contains("(module"), "no module to import into");
    wat.replacen("(module", &format!("(module{imports}"), 1)
}

pub struct PendingSlot {
    pub request: Option<WasiHostRequest>,
    pub reply: Option<WasiHostReply>,
}

pub struct YieldFuture {
    pub slot: Arc<Mutex<PendingSlot>>,
    pub req: Option<WasiHostRequest>,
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

pub fn run_wat_with_host<F>(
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
pub fn run_wat_interrupted<F>(
    wat_src: &str,
    config: WasiConfig,
    interrupt_at: usize,
    mut host_handler: F,
) -> (Result<(), wasmtime::Error>, WasiState, Vec<u8>)
where
    F: FnMut(WasiHostRequest) -> WasiHostReply,
{
    let engine = Engine::default();
    let wasm = wat::parse_str(with_imports(wat_src)).expect("valid WAT");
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

pub fn run_wat(
    wat_src: &str,
    config: WasiConfig,
) -> (Result<(), wasmtime::Error>, WasiState, Vec<u8>) {
    run_wat_with_host(wat_src, config, |req| {
        panic!("unexpected host yield: {req:?}")
    })
}

pub fn read_u32_le(mem: &[u8], off: usize) -> u32 {
    u32::from_le_bytes(mem[off..off + 4].try_into().unwrap())
}

pub fn read_u64_le(mem: &[u8], off: usize) -> u64 {
    u64::from_le_bytes(mem[off..off + 8].try_into().unwrap())
}

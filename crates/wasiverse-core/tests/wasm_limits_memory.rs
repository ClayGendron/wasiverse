//! The read that measures a file before it is compiled keeps a little memory whatever the file
//! declares. This binary counts every allocation, so it holds only this test.

use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicUsize, Ordering};
use wasiverse_core::wasm_limits::{WasmLimits, check_wasm_limits};

struct Counting;

static NOW: AtomicUsize = AtomicUsize::new(0);
static PEAK: AtomicUsize = AtomicUsize::new(0);

fn grew(by: usize) {
    let now = NOW.fetch_add(by, Ordering::SeqCst) + by;
    PEAK.fetch_max(now, Ordering::SeqCst);
}

// SAFETY: each call is passed on to the system allocator unchanged; this only counts bytes.
unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        grew(layout.size());
        unsafe { System.alloc(layout) }
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        NOW.fetch_sub(layout.size(), Ordering::SeqCst);
        unsafe { System.dealloc(ptr, layout) }
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        if new_size > layout.size() {
            grew(new_size - layout.size());
        } else {
            NOW.fetch_sub(layout.size() - new_size, Ordering::SeqCst);
        }
        unsafe { System.realloc(ptr, layout, new_size) }
    }
}

#[global_allocator]
static COUNTING: Counting = Counting;

fn leb(mut n: u64, out: &mut Vec<u8>) {
    loop {
        let byte = (n & 0x7f) as u8;
        n >>= 7;
        if n == 0 {
            out.push(byte);
            return;
        }
        out.push(byte | 0x80);
    }
}

/// A module of one section: `count` entries of `entry`.
fn one_section(id: u8, count: u64, entry: &[u8], before: &[u8]) -> Vec<u8> {
    let mut body = Vec::new();
    leb(count, &mut body);
    body.extend(entry.repeat(count as usize));
    let mut m = b"\0asm\x01\0\0\0".to_vec();
    m.extend_from_slice(before);
    m.push(id);
    leb(body.len() as u64, &mut m);
    m.extend(body);
    m
}

/// The most the read held at once while it measured `wasm`, over what was held before.
fn held_by_the_read(wasm: &[u8]) -> usize {
    let before = NOW.load(Ordering::SeqCst);
    PEAK.store(before, Ordering::SeqCst);
    let _ = check_wasm_limits(wasm, &WasmLimits::default());
    PEAK.load(Ordering::SeqCst) - before
}

#[test]
fn the_read_holds_little_memory_whatever_the_file_declares() {
    const BOUND: usize = 16 << 20;
    // 20 million functions, one byte each. The engine allows a million.
    let functions = one_section(3, 20_000_000, b"\x00", b"\x01\x04\x01\x60\x00\x00");
    // 5 million function types, three bytes each. The engine allows a million.
    let types = one_section(1, 5_000_000, b"\x60\x00\x00", b"");
    // One function of 3 million nested blocks, which the limits refuse long before its end.
    let mut code = vec![0u8];
    code.extend(b"\x02\x40".repeat(3_000_000));
    code.extend(b"\x0b".repeat(3_000_001));
    let mut entry = Vec::new();
    leb(code.len() as u64, &mut entry);
    entry.extend(code);
    let nested = one_section(10, 1, &entry, b"\x01\x04\x01\x60\x00\x00\x03\x02\x01\x00");
    for (shape, wasm) in [
        ("functions", functions),
        ("types", types),
        ("nested", nested),
    ] {
        let held = held_by_the_read(&wasm);
        assert!(held < BOUND, "{shape}: the read held {held} bytes");
    }
}

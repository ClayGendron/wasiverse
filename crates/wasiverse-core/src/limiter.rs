#![forbid(unsafe_code)]
//! Memory and table resource limiter tracking cumulative memory and table usage without
//! overriding caught OOM exits.

use wasmtime::ResourceLimiter;

/// Conservative byte size charged per WebAssembly table element (`funcref`/`externref` slot).
const TABLE_ELEMENT_BYTES: usize = 8;
/// Maximum simultaneous memories allowed in a single sandboxed store.
const MAX_MEMORIES_PER_STORE: usize = 16;
/// Maximum simultaneous tables allowed in a single sandboxed store.
const MAX_TABLES_PER_STORE: usize = 64;

/// Per-store resource limiter enforcing cumulative linear memory and table element bounds.
#[derive(Debug, Clone)]
pub struct WasiverseLimiter {
    max_memory_bytes: Option<usize>,
    max_table_elements: usize,
    current_memory_bytes: usize,
    current_table_bytes: usize,
    peak_memory_bytes: usize,
    memory_limit_hit: bool,
    /// Whether the caller's limit refused the growth asked for last.
    refused_last: bool,
}

/// Which growths of a program's memory were refused.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Refused {
    /// One was, by the caller's limit or by the program's own.
    pub any: bool,
    /// The one asked for last was, by the caller's limit.
    pub last: bool,
}

impl WasiverseLimiter {
    pub fn new(max_memory_bytes: Option<usize>, max_table_elements: usize) -> Self {
        Self {
            max_memory_bytes,
            max_table_elements,
            current_memory_bytes: 0,
            current_table_bytes: 0,
            peak_memory_bytes: 0,
            memory_limit_hit: false,
            refused_last: false,
        }
    }

    pub fn peak_memory_bytes(&self) -> usize {
        self.peak_memory_bytes
    }

    /// Whether any `memory.grow` or table growth request was denied due to `max_memory_bytes`.
    /// Callers must only treat this as `MemoryLimitExceeded` when the guest actually trapped or
    /// failed instantiation, never when the guest handled `memory.grow == -1` and exited normally.
    pub fn memory_limit_hit(&self) -> bool {
        self.memory_limit_hit
    }

    /// What was refused since the start of the run or the turn.
    pub fn refused(&self) -> Refused {
        Refused {
            any: self.memory_limit_hit,
            last: self.refused_last,
        }
    }

    pub fn reset_turn_hit(&mut self) {
        self.memory_limit_hit = false;
        self.refused_last = false;
    }

    fn refuse(&mut self) -> wasmtime::Result<bool> {
        self.memory_limit_hit = true;
        self.refused_last = true;
        Ok(false)
    }

    pub fn record_initial_memory(&mut self, bytes: usize) {
        if bytes > self.peak_memory_bytes {
            self.peak_memory_bytes = bytes;
        }
    }
}

impl ResourceLimiter for WasiverseLimiter {
    fn memory_growing(
        &mut self,
        current: usize,
        desired: usize,
        maximum: Option<usize>,
    ) -> wasmtime::Result<bool> {
        if let Some(max) = maximum
            && desired > max
        {
            self.memory_limit_hit = true;
            self.refused_last = false;
            return Ok(false);
        }
        let delta = desired.saturating_sub(current);
        let Some(next_mem) = self.current_memory_bytes.checked_add(delta) else {
            return self.refuse();
        };
        let Some(next_total) = next_mem.checked_add(self.current_table_bytes) else {
            return self.refuse();
        };
        if let Some(limit) = self.max_memory_bytes
            && next_total > limit
        {
            return self.refuse();
        }
        self.refused_last = false;
        self.current_memory_bytes = next_mem;
        if next_total > self.peak_memory_bytes {
            self.peak_memory_bytes = next_total;
        }
        Ok(true)
    }

    fn table_growing(
        &mut self,
        current: usize,
        desired: usize,
        maximum: Option<usize>,
    ) -> wasmtime::Result<bool> {
        if let Some(max) = maximum
            && desired > max
        {
            return Ok(false);
        }
        if desired > self.max_table_elements {
            return Ok(false);
        }
        let delta_elems = desired.saturating_sub(current);
        let Some(delta_bytes) = delta_elems.checked_mul(TABLE_ELEMENT_BYTES) else {
            return self.refuse();
        };
        let Some(next_table) = self.current_table_bytes.checked_add(delta_bytes) else {
            return self.refuse();
        };
        let Some(next_total) = self.current_memory_bytes.checked_add(next_table) else {
            return self.refuse();
        };
        if let Some(limit) = self.max_memory_bytes
            && next_total > limit
        {
            return self.refuse();
        }
        self.refused_last = false;
        self.current_table_bytes = next_table;
        if next_total > self.peak_memory_bytes {
            self.peak_memory_bytes = next_total;
        }
        Ok(true)
    }

    fn memories(&self) -> usize {
        MAX_MEMORIES_PER_STORE
    }

    fn tables(&self) -> usize {
        MAX_TABLES_PER_STORE
    }
}

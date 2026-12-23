//! A snapshot's memory (`SnapshotMemory`), and how a start puts it under a new instance.

use crate::first_writes::{FirstWrites, StartOf};
use crate::platform::{is_out_of_files, lay_file_over, sealed_memory_file};
use std::fs::File;
use std::io;
use std::ops::Deref;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use wasmtime::{Engine, Memory, Store};

/// The most snapshots of one process whose starts share their memory. Each holds an open file, and
/// a process may have few of those, which its own connections need. The starts of a snapshot past
/// the most copy, until another is dropped.
pub const MOST_SHARED_SNAPSHOTS: usize = 64;

/// The smallest snapshot, in bytes, whose starts share its memory. A smaller one is copied in a
/// fraction of a millisecond.
pub const SMALLEST_SHARED_SNAPSHOT: usize = 1 << 20;

/// A snapshot's memory, shared by the snapshot and every start from it.
///
/// The first start copies it. From the second on, on Linux, a start maps it: the pages are the
/// snapshot's own until the program writes one, and only that page is then copied. The mapping
/// needs the memory in a file, which the second start makes and the later ones share. It is a file
/// in memory, with no name in any folder, and it is as large as the snapshot, less its zeros. A
/// snapshot started from once never pays for it.
#[derive(Debug)]
pub struct SnapshotMemory {
    bytes: Vec<u8>,
    file: Mutex<MemoryFile>,
    runs: Arc<FirstWrites>,
    sessions: Arc<FirstWrites>,
}

/// The file the starts of a snapshot map.
#[derive(Debug)]
enum MemoryFile {
    /// No start has come yet.
    Unasked,
    /// A start has come, and it copied. The next one makes the file.
    Wanted,
    /// A start is making the file. One that comes meanwhile copies.
    BeingMade,
    Made(Arc<CountedFile>),
    /// The snapshot is small, or the system would not make its file or map it, so every start
    /// copies.
    Refused,
}

/// A snapshot's file, counted against [`MOST_SHARED_SNAPSHOTS`] for as long as it is open.
#[derive(Debug)]
struct CountedFile {
    file: File,
    _place: Place,
}

/// One of the places [`MOST_SHARED_SNAPSHOTS`] counts, given back when it is dropped.
#[derive(Debug)]
struct Place;

static PLACES_TAKEN: AtomicUsize = AtomicUsize::new(0);

impl Place {
    fn take() -> Option<Self> {
        let next = |taken| (taken < MOST_SHARED_SNAPSHOTS).then_some(taken + 1);
        PLACES_TAKEN
            .try_update(Ordering::Relaxed, Ordering::Relaxed, next)
            .is_ok()
            .then(|| Self)
    }
}

impl Drop for Place {
    fn drop(&mut self) {
        PLACES_TAKEN.fetch_sub(1, Ordering::Relaxed);
    }
}

/// Whether `engine`'s instances take their memory from a pool, which hands the same pages to one
/// after another.
pub(crate) fn pools(engine: &Engine) -> bool {
    #[cfg(feature = "pooling")]
    {
        engine.pooling_allocator_metrics().is_some()
    }
    #[cfg(not(feature = "pooling"))]
    {
        let _ = engine;
        false
    }
}

impl SnapshotMemory {
    pub fn new(bytes: Vec<u8>) -> Self {
        let file = if bytes.len() < SMALLEST_SHARED_SNAPSHOT {
            MemoryFile::Refused
        } else {
            MemoryFile::Unasked
        };
        Self {
            bytes,
            file: Mutex::new(file),
            runs: Arc::default(),
            sessions: Arc::default(),
        }
    }

    /// The pages a start from this memory writes first.
    pub(crate) fn first_writes(&self, start_of: StartOf) -> Arc<FirstWrites> {
        Arc::clone(match start_of {
            StartOf::Run => &self.runs,
            StartOf::Session => &self.sessions,
        })
    }

    fn set(&self, file: MemoryFile) {
        *self.file.lock().unwrap_or_else(PoisonError::into_inner) = file;
    }

    /// The file for a start to map, or `None` for one that copies.
    fn file_for_a_start(&self) -> Option<Arc<CountedFile>> {
        {
            let mut file = self.file.lock().unwrap_or_else(PoisonError::into_inner);
            match &*file {
                MemoryFile::Made(made) => return Some(Arc::clone(made)),
                MemoryFile::BeingMade | MemoryFile::Refused => return None,
                MemoryFile::Unasked => {
                    *file = MemoryFile::Wanted;
                    return None;
                }
                MemoryFile::Wanted => *file = MemoryFile::BeingMade,
            }
        }
        // The lock is not held while the bytes are written, so a start beside this one goes on.
        let made = Place::take().map(|place| {
            sealed_memory_file(&self.bytes).map(|file| {
                Arc::new(CountedFile {
                    file,
                    _place: place,
                })
            })
        });
        match made {
            Some(Ok(made)) => {
                self.set(MemoryFile::Made(Arc::clone(&made)));
                return Some(made);
            }
            // No place, or no open file, is left for now. Asking again costs next to nothing.
            None => self.set(MemoryFile::Wanted),
            Some(Err(e)) if is_out_of_files(&e) => self.set(MemoryFile::Wanted),
            Some(Err(_)) => self.set(MemoryFile::Refused),
        }
        None
    }

    /// Put this memory at the start of `memory`, which is at least as long. An engine with no pool
    /// makes each memory for one instance and gives its pages back to the system, so there they
    /// may be mapped and not copied. A pool hands the same pages to the next instance, and clears
    /// them by what it put there itself, so there they are always copied. The answer is whether
    /// they are mapped.
    ///
    /// After an error the store must not run the instance.
    #[allow(unsafe_code)]
    pub(crate) fn put_under<T>(&self, store: &mut Store<T>, memory: Memory) -> io::Result<bool> {
        let pooled = pools(store.engine());
        let into = &mut memory.data_mut(store)[..self.bytes.len()];
        if !pooled && let Some(made) = self.file_for_a_start() {
            // SAFETY: `into` is the start of an instance's memory that the engine made on demand.
            // Every engine here is made with `memory_init_cow` on, and with that the engine always
            // takes such a memory from the system as a private mapping, never from an allocator.
            // The mapping is of that instance alone, is unmapped whole when the store is dropped,
            // and is readable and writable up to the memory's size. After an error the caller
            // drops the store, and `into` is not touched again here.
            let laid = unsafe { lay_file_over(into, &made.file) };
            if matches!(laid, Ok(true)) {
                return Ok(true);
            }
            self.set(MemoryFile::Refused);
            laid?;
        }
        into.copy_from_slice(&self.bytes);
        Ok(false)
    }
}

impl Deref for SnapshotMemory {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        &self.bytes
    }
}

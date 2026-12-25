//! A snapshot's memory (`SnapshotMemory`), and how a start puts it under a new instance.

use crate::first_writes::Writes;
use crate::platform::{SealedMemory, is_out_of_files, lay_file_over};
use std::borrow::Cow;
use std::io;
use std::ops::{Deref, Range};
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
/// On Linux it is kept in a file, and a start maps it: the pages are the snapshot's own until the
/// program writes one, and only that page is then copied. It is a file in memory, with no name in
/// any folder, and it is as large as the snapshot, less its zeros. A process that forks shares it
/// with its children.
///
/// Elsewhere, and in a pool, a start copies the memory. It leaves out what the program's own
/// starting memory holds already. That is most of a snapshot of a small script.
#[derive(Debug)]
pub struct SnapshotMemory {
    bytes: Bytes,
    file: Mutex<MemoryFile>,
    differs: Mutex<Option<Differs>>,
    writes: Writes,
}

/// Where the bytes of a snapshot's memory are.
#[derive(Debug)]
enum Bytes {
    InFile(Arc<CountedFile>),
    Apart(Vec<u8>),
}

/// Where a snapshot's memory differs from the one its program starts with.
#[derive(Debug)]
struct Differs {
    /// The number of the program's module. The module itself would keep its engine, and the
    /// engine's pool, for as long as the snapshot is kept.
    from: u64,
    at: Arc<[Range<usize>]>,
}

/// The piece of memory that is copied whole or not at all, in bytes.
const PIECE: usize = 4096;

/// The file the starts of a snapshot map.
#[derive(Debug)]
enum MemoryFile {
    /// Too many files were open when it was last to be made. The next start tries again. Once it
    /// is made, the snapshot's own copy stays beside it, since others may be reading that.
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
    memory: SealedMemory,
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

impl MemoryFile {
    /// The file that holds `bytes`, or why there is none.
    fn of(bytes: &[u8]) -> Self {
        // Asking again for a place, or for an open file, costs next to nothing.
        let Some(place) = Place::take() else {
            return Self::Wanted;
        };
        match SealedMemory::of(bytes) {
            Ok(memory) => Self::Made(Arc::new(CountedFile {
                memory,
                _place: place,
            })),
            Err(e) if is_out_of_files(&e) => Self::Wanted,
            Err(_) => Self::Refused,
        }
    }
}

impl SnapshotMemory {
    /// `bytes`, copied into the snapshot's file, or where there is none, kept apart.
    pub fn of<'a>(bytes: impl Into<Cow<'a, [u8]>>) -> Self {
        let bytes = bytes.into();
        let file = match bytes.len() {
            SMALLEST_SHARED_SNAPSHOT.. => MemoryFile::of(&bytes),
            _ => MemoryFile::Refused,
        };
        let bytes = match &file {
            MemoryFile::Made(made) => Bytes::InFile(Arc::clone(made)),
            _ => Bytes::Apart(bytes.into_owned()),
        };
        Self {
            bytes,
            file: Mutex::new(file),
            differs: Mutex::default(),
            writes: Writes::default(),
        }
    }

    /// What is known of the pages that starts from this memory write.
    pub(crate) fn writes(&self) -> Writes {
        self.writes.clone()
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
                MemoryFile::Wanted => *file = MemoryFile::BeingMade,
            }
        }
        // The lock is not held while the bytes are written, so a start beside this one goes on.
        let file = MemoryFile::of(self);
        let made = match &file {
            MemoryFile::Made(made) => Some(Arc::clone(made)),
            _ => None,
        };
        self.set(file);
        made
    }

    /// Put this memory at the start of `memory`, which is at least as long. An engine with no pool
    /// makes each memory for one instance and gives its pages back to the system, so there they
    /// may be mapped and not copied. A pool hands the same pages to the next instance, and clears
    /// them by what it put there itself, so there they are always copied. The answer is whether
    /// they are mapped.
    ///
    /// Nothing has run in `memory` yet. Its first `own` bytes are as the instance was made, and
    /// what it grew by since holds zeros. `starts_as` is the number of the instance's module when
    /// every instance of it is made with the same memory, which one with a `start` section need not be.
    ///
    /// After an error the store must not run the instance.
    #[allow(unsafe_code)]
    pub(crate) fn put_under<T>(
        &self,
        store: &mut Store<T>,
        memory: Memory,
        own: usize,
        starts_as: Option<u64>,
    ) -> io::Result<bool> {
        let pooled = pools(store.engine());
        let into = &mut memory.data_mut(store)[..self.len()];
        if !pooled && let Some(made) = self.file_for_a_start() {
            // SAFETY: `into` is the start of an instance's memory that the engine made on demand.
            // Every engine here is made with `memory_init_cow` on, and with that the engine always
            // takes such a memory from the system as a private mapping, never from an allocator.
            // The mapping is of that instance alone, is unmapped whole when the store is dropped,
            // and is readable and writable up to the memory's size. After an error the caller
            // drops the store, and `into` is not touched again here.
            let laid = unsafe { lay_file_over(into, made.memory.file()) };
            if matches!(laid, Ok(true)) {
                return Ok(true);
            }
            self.set(MemoryFile::Refused);
            laid?;
            // The pages laid before the refusal, or empty ones, may be there now.
            into.copy_from_slice(self);
            return Ok(false);
        }
        match starts_as {
            Some(module) => self.copy_what_differs(into, own, module),
            None => into.copy_from_slice(self),
        }
        Ok(false)
    }

    /// Make `into`, a new memory of the module numbered `module`, this one. The first time each piece is compared,
    /// and those that differ are remembered.
    fn copy_what_differs(&self, into: &mut [u8], own: usize, module: u64) {
        let known = || self.differs.lock().unwrap_or_else(PoisonError::into_inner);
        let at = (known().as_ref())
            .filter(|differs| differs.from == module)
            .map(|differs| Arc::clone(&differs.at));
        if let Some(at) = at {
            for piece in at.iter() {
                into[piece.clone()].copy_from_slice(&self[piece.clone()]);
            }
            return;
        }
        let at = copy_and_list_what_differs(self, into, own);
        *known() = Some(Differs { from: module, at });
    }
}

/// Copy `from` over `into`, but for the pieces that are the same already, and list the ranges that
/// were copied. The bytes of `into` past the first `own` are zeros, and are not read: a page that
/// is read before it is written is made twice.
fn copy_and_list_what_differs(from: &[u8], into: &mut [u8], own: usize) -> Arc<[Range<usize>]> {
    const ZEROS: [u8; PIECE] = [0; PIECE];
    let mut copied: Vec<Range<usize>> = Vec::new();
    for (n, (from, into)) in from.chunks(PIECE).zip(into.chunks_mut(PIECE)).enumerate() {
        let start = n * PIECE;
        let is_same = match start < own {
            true => from == &*into,
            false => *from == ZEROS[..from.len()],
        };
        if is_same {
            continue;
        }
        into.copy_from_slice(from);
        let end = start + from.len();
        match copied.last_mut() {
            Some(last) if last.end == start => last.end = end,
            _ => copied.push(start..end),
        }
    }
    copied.into()
}

impl Deref for SnapshotMemory {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        match &self.bytes {
            Bytes::InFile(made) => &made.memory,
            Bytes::Apart(bytes) => bytes,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_pieces_that_differ_are_copied_and_listed() {
        let own = 6 * PIECE;
        let mut from = vec![0u8; 10 * PIECE];
        from[..own].fill(5);
        let mut into = from.clone();
        // Two neighbours and one alone in the program's own part, and one past it.
        for at in [PIECE, 3 * PIECE - 1, 5 * PIECE + 9, 8 * PIECE + 1] {
            from[at] = 7;
        }
        let listed = copy_and_list_what_differs(&from, &mut into, own);
        assert_eq!(into, from);
        let pieces = |a: usize, b: usize| a * PIECE..b * PIECE;
        assert_eq!(*listed, [pieces(1, 3), pieces(5, 6), pieces(8, 9)]);
        // Zeros in the program's own part are copied where it holds something else.
        from[..PIECE].fill(0);
        let listed = copy_and_list_what_differs(&from, &mut into, own);
        assert_eq!(into, from);
        assert_eq!(listed[0], pieces(0, 1));
    }
}

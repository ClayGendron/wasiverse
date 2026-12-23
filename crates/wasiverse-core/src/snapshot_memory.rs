//! A snapshot's memory (`SnapshotMemory`), and how a start puts it under a new instance.

use crate::platform::{lay_file_over, sealed_memory_file};
use std::fs::File;
use std::io;
use std::ops::Deref;
use std::sync::{Arc, Mutex, PoisonError};
use wasmtime::{Memory, Store};

/// A snapshot's memory, shared by the snapshot and every start from it.
///
/// The first start copies it. From the second on, on Linux, a start maps it: the pages are the
/// snapshot's own until the program writes one, and only that page is then copied. The mapping
/// needs the memory in a file, which the second start makes and the later ones share. It is a file
/// in memory, with no name in any folder, and it is as large as the snapshot. A snapshot started
/// from once never pays for it.
#[derive(Debug)]
pub struct SnapshotMemory {
    bytes: Vec<u8>,
    file: Mutex<MemoryFile>,
}

/// The file the starts of a snapshot map.
#[derive(Debug)]
enum MemoryFile {
    /// No start has come yet.
    Unasked,
    /// One start has come, and it copied.
    AskedOnce,
    /// A start is making the file. One that comes meanwhile copies.
    BeingMade,
    Made(Arc<File>),
    /// The system would not make it or map it, so every start copies.
    Refused,
}

impl SnapshotMemory {
    pub fn new(bytes: Vec<u8>) -> Self {
        Self {
            bytes,
            file: Mutex::new(MemoryFile::Unasked),
        }
    }

    fn set(&self, file: MemoryFile) {
        *self.file.lock().unwrap_or_else(PoisonError::into_inner) = file;
    }

    /// The file for a start to map, or `None` for one that copies.
    fn file_for_a_start(&self) -> Option<Arc<File>> {
        {
            let mut file = self.file.lock().unwrap_or_else(PoisonError::into_inner);
            match &*file {
                MemoryFile::Made(made) => return Some(Arc::clone(made)),
                MemoryFile::BeingMade | MemoryFile::Refused => return None,
                MemoryFile::Unasked => {
                    *file = MemoryFile::AskedOnce;
                    return None;
                }
                MemoryFile::AskedOnce => *file = MemoryFile::BeingMade,
            }
        }
        // The lock is not held while the bytes are written, so a start beside this one goes on.
        match sealed_memory_file(&self.bytes) {
            Ok(made) => {
                let made = Arc::new(made);
                self.set(MemoryFile::Made(Arc::clone(&made)));
                Some(made)
            }
            Err(_) => {
                self.set(MemoryFile::Refused);
                None
            }
        }
    }

    /// Put this memory at the start of `memory`, which is at least as long. `maps` says that the
    /// store's engine makes each memory for one instance and gives its pages back to the system,
    /// so they may be mapped and not copied. A pool does not: it hands the same pages to the next
    /// instance, and clears them by what it put there itself.
    ///
    /// After an error the store must not run the instance.
    #[allow(unsafe_code)]
    pub(crate) fn put_under<T>(
        &self,
        store: &mut Store<T>,
        memory: Memory,
        maps: bool,
    ) -> io::Result<()> {
        let into = &mut memory.data_mut(store)[..self.bytes.len()];
        if maps && let Some(file) = self.file_for_a_start() {
            // SAFETY: `into` is the start of an instance's memory that the engine made on demand:
            // a private mapping of that instance alone, which the engine unmaps whole when the
            // store is dropped. It is readable and writable up to the memory's size. After an
            // error the caller drops the store, and `into` is not touched again here.
            if unsafe { lay_file_over(into, &file) }? {
                return Ok(());
            }
            self.set(MemoryFile::Refused);
        }
        into.copy_from_slice(&self.bytes);
        Ok(())
    }
}

impl Deref for SnapshotMemory {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        &self.bytes
    }
}

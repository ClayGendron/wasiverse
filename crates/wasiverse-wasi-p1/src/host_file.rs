#![forbid(unsafe_code)]
//! A host file that is read by place, in place of being held in memory.

use std::fs::File;
use std::io::{ErrorKind, Read, Result, Seek, SeekFrom};
use std::sync::Arc;

/// A host file open to read. No read moves a place that another handle to the file shares.
pub(crate) struct HostFile {
    file: File,
    size: u64,
}

impl HostFile {
    pub(crate) fn new(file: File) -> Result<Self> {
        let size = file.metadata()?.len();
        Ok(Self { file, size })
    }

    pub(crate) fn size(&self) -> u64 {
        self.size
    }

    /// Fill `buf` with the file's bytes from `offset` on, and give the count. It is less than
    /// `buf` holds only where the file ends.
    pub(crate) fn read_at(&self, offset: u64, buf: &mut [u8]) -> Result<usize> {
        let mut filled = 0;
        while filled < buf.len() {
            let Some(at) = offset.checked_add(filled as u64) else {
                break;
            };
            match self.read_once(at, &mut buf[filled..]) {
                Ok(0) => break,
                Ok(n) => filled += n,
                Err(e) if e.kind() == ErrorKind::Interrupted => {}
                Err(e) => return Err(e),
            }
        }
        Ok(filled)
    }

    #[cfg(unix)]
    fn read_once(&self, at: u64, buf: &mut [u8]) -> Result<usize> {
        std::os::unix::fs::FileExt::read_at(&self.file, buf, at)
    }

    #[cfg(windows)]
    fn read_once(&self, at: u64, buf: &mut [u8]) -> Result<usize> {
        std::os::windows::fs::FileExt::seek_read(&self.file, buf, at)
    }
}

/// The bytes of an archive, in memory or in a host file.
pub(crate) enum ArchiveBytes {
    Memory(Vec<u8>),
    File(HostFile),
}

impl ArchiveBytes {
    pub(crate) fn len(&self) -> u64 {
        match self {
            Self::Memory(bytes) => bytes.len() as u64,
            Self::File(file) => file.size(),
        }
    }

    /// Fill `buf` from `offset` on, as [`HostFile::read_at`] does.
    pub(crate) fn read_at(&self, offset: u64, buf: &mut [u8]) -> Result<usize> {
        match self {
            Self::Memory(bytes) => {
                let start = usize::try_from(offset).map_or(bytes.len(), |at| at.min(bytes.len()));
                let count = buf.len().min(bytes.len() - start);
                buf[..count].copy_from_slice(&bytes[start..start + count]);
                Ok(count)
            }
            Self::File(file) => file.read_at(offset, buf),
        }
    }
}

/// How much of an archive a read of its list or of a file's header takes at once.
const READ_AHEAD: usize = 32 * 1024;

/// A reader of an archive's bytes with a place of its own. It reads some way ahead, since an
/// archive's list is read in many small parts.
pub(crate) struct ArchiveReader {
    bytes: Arc<ArchiveBytes>,
    at: u64,
    /// What was read ahead, and where in the archive it begins.
    ahead: Vec<u8>,
    ahead_from: u64,
}

impl ArchiveReader {
    pub(crate) fn new(bytes: Arc<ArchiveBytes>) -> Self {
        Self {
            bytes,
            at: 0,
            ahead: Vec::new(),
            ahead_from: 0,
        }
    }

    /// What was read ahead from the place of the next read on.
    fn read_already(&self) -> &[u8] {
        self.at
            .checked_sub(self.ahead_from)
            .and_then(|skip| self.ahead.get(usize::try_from(skip).ok()?..))
            .unwrap_or_default()
    }
}

/// A copy reads from the same place, and has read nothing ahead yet.
impl Clone for ArchiveReader {
    fn clone(&self) -> Self {
        Self {
            at: self.at,
            ..Self::new(Arc::clone(&self.bytes))
        }
    }
}

impl Read for ArchiveReader {
    fn read(&mut self, buf: &mut [u8]) -> Result<usize> {
        if self.read_already().is_empty() {
            if buf.len() >= READ_AHEAD {
                let count = self.bytes.read_at(self.at, buf)?;
                self.at += count as u64;
                return Ok(count);
            }
            let mut ahead = std::mem::take(&mut self.ahead);
            ahead.resize(READ_AHEAD, 0);
            let count = self.bytes.read_at(self.at, &mut ahead)?;
            ahead.truncate(count);
            (self.ahead, self.ahead_from) = (ahead, self.at);
        }
        let ahead = self.read_already();
        let count = ahead.len().min(buf.len());
        buf[..count].copy_from_slice(&ahead[..count]);
        self.at += count as u64;
        Ok(count)
    }
}

impl Seek for ArchiveReader {
    fn seek(&mut self, to: SeekFrom) -> Result<u64> {
        let (from, by) = match to {
            SeekFrom::Start(at) => (at, 0),
            SeekFrom::End(by) => (self.bytes.len(), by),
            SeekFrom::Current(by) => (self.at, by),
        };
        self.at = from.checked_add_signed(by).ok_or(ErrorKind::InvalidInput)?;
        Ok(self.at)
    }
}

#![forbid(unsafe_code)]
//! What a run keeps of the files its program reads on a mount served by path (`ReadAhead`).
//!
//! A program reads a file in small pieces, a database in pieces of 4 KiB, and asks for its details
//! between them. Each one a mount of the caller's answers is an event: the program stops, and the
//! caller's code is called on its own thread, or under a lock its other threads want. A library
//! that serves a mount by path holds each open file whole, and nothing but the program's writes to
//! that open file changes its bytes. So a read asks for more than the program did, and the next
//! ones are answered here.

use std::collections::HashMap;
use wasiverse_wasi_p1::{FileStat, FileType, FsError, FsHandle, FsReply, FsRequest, MountId};

/// The bytes the first longer read of a file asks for. One that goes on from it asks for twice as
/// many, up to [`MOST`], and one from elsewhere for this many again. A file of [`MOST`] bytes or
/// fewer is asked for whole.
const FIRST: usize = 64 * 1024;
const MOST: usize = 1 << 20;

/// The most bytes kept of all the open files together. Past it those read longest ago are dropped.
const MOST_KEPT: usize = 8 * MOST;

/// An open file, by its mount and by the number the mount gave it.
type Open = (MountId, FsHandle);

/// What is known of the open files, and the request the caller was handed last.
#[derive(Debug, Default)]
pub(crate) struct ReadAhead {
    files: HashMap<Open, Known>,
    asked: Option<Asked>,
    kept: usize,
    reads: u64,
}

/// What is known of one open file.
#[derive(Debug)]
struct Known {
    stat: Option<FileStat>,
    length: Option<u64>,
    /// Where the last read the mount answered began and ended, and its bytes, if they were kept.
    from: u64,
    to: u64,
    bytes: Vec<u8>,
    /// How many bytes the next longer read asks for.
    next: usize,
    /// The program wrote to the file, so each request reaches the mount.
    written: bool,
    /// The number of the read that used `bytes` last.
    used: u64,
}

impl Default for Known {
    fn default() -> Self {
        Self {
            stat: None,
            length: None,
            from: 0,
            to: 0,
            bytes: Vec::new(),
            next: FIRST,
            written: false,
            used: 0,
        }
    }
}

impl Known {
    fn learn(&mut self, stat: &FileStat) {
        if stat.file_type == FileType::RegularFile {
            self.length = Some(stat.size);
        }
        self.stat = Some(stat.clone());
    }

    /// The bytes from `offset` on, `wanted` of them or as many as the file has, if they are kept.
    fn piece(&self, offset: u64, wanted: usize) -> Option<&[u8]> {
        if self.length.is_some_and(|length| offset >= length) {
            return Some(&[]);
        }
        let start = usize::try_from(offset.checked_sub(self.from)?).ok()?;
        let rest = self.bytes.get(start..)?;
        if rest.len() >= wanted {
            return Some(&rest[..wanted]);
        }
        (!rest.is_empty() && self.length == Some(self.to)).then_some(rest)
    }
}

/// A request the caller was handed, whose answer tells more of a file.
#[derive(Debug)]
enum Asked {
    Open(MountId),
    Stat(Open),
    Read {
        file: Open,
        /// What the program asked for.
        offset: u64,
        wanted: usize,
        /// What the mount is asked for.
        from: u64,
        longer: usize,
    },
}

impl ReadAhead {
    /// The answer to `request` from what is kept, if it holds one.
    pub(crate) fn answer(&mut self, request: &FsRequest) -> Option<FsReply> {
        match *request {
            FsRequest::ReadAt {
                mount_id,
                handle,
                offset,
                max_bytes,
                ..
            } => {
                let known = self.files.get_mut(&(mount_id, handle))?;
                let piece = known.piece(offset, max_bytes)?.to_vec();
                self.reads += 1;
                known.used = self.reads;
                Some(FsReply::Bytes(piece))
            }
            FsRequest::StatHandle {
                mount_id, handle, ..
            } => {
                let known = self.files.get(&(mount_id, handle))?;
                known.stat.clone().map(FsReply::Stat)
            }
            _ => None,
        }
    }

    /// `request` is about to be handed to the caller. A read is made longer here.
    pub(crate) fn ask(&mut self, request: &mut FsRequest) {
        self.asked = match request {
            FsRequest::Open { mount_id, .. } => Some(Asked::Open(*mount_id)),
            FsRequest::StatHandle {
                mount_id, handle, ..
            } => Some(Asked::Stat((*mount_id, *handle))),
            FsRequest::ReadAt {
                mount_id,
                handle,
                offset,
                max_bytes,
                ..
            } => self.longer((*mount_id, *handle), offset, max_bytes),
            FsRequest::Write {
                mount_id, handle, ..
            }
            | FsRequest::SetSize {
                mount_id, handle, ..
            } => {
                let file = (*mount_id, *handle);
                self.forget(file);
                self.files.entry(file).or_default().written = true;
                None
            }
            FsRequest::Close {
                mount_id, handle, ..
            } => {
                self.forget((*mount_id, *handle));
                None
            }
            _ => None,
        };
    }

    /// The caller is handed a request whose answer tells nothing here.
    pub(crate) fn ask_nothing(&mut self) {
        self.asked = None;
    }

    /// Make a read of `file` longer, where that saves a later one.
    fn longer(&mut self, file: Open, offset: &mut u64, max_bytes: &mut usize) -> Option<Asked> {
        let known = self.files.entry(file).or_default();
        if known.written || *max_bytes == 0 {
            return None;
        }
        let (at, wanted) = (*offset, *max_bytes);
        if !(known.from..=known.to).contains(&at) {
            known.next = FIRST;
        }
        let whole = known
            .length
            .and_then(|length| usize::try_from(length).ok())
            .filter(|length| *length <= MOST);
        let (from, longer) = match whole {
            Some(length) => (0, length),
            None => (at, known.next),
        };
        known.next = MOST.min(2 * known.next);
        // A program that reads in large pieces is best given each as it is, copied once less.
        if wanted <= longer / 2 {
            (*offset, *max_bytes) = (from, longer);
        }
        Some(Asked::Read {
            file,
            offset: at,
            wanted,
            from: *offset,
            longer: *max_bytes,
        })
    }

    /// What the program gets for the caller's answer to the request handed out last.
    pub(crate) fn answered(
        &mut self,
        result: Result<FsReply, FsError>,
    ) -> Result<FsReply, FsError> {
        match (self.asked.take(), result) {
            (Some(Asked::Open(mount)), Ok(FsReply::Opened(opened))) => {
                let file = (mount, opened.handle);
                self.forget(file);
                self.files.entry(file).or_default().learn(&opened.stat);
                Ok(FsReply::Opened(opened))
            }
            (Some(Asked::Stat(file)), Ok(FsReply::Stat(stat))) => {
                let known = self.files.entry(file).or_default();
                if !known.written {
                    known.learn(&stat);
                }
                Ok(FsReply::Stat(stat))
            }
            (
                Some(Asked::Read {
                    file,
                    offset,
                    wanted,
                    from,
                    longer,
                }),
                Ok(FsReply::Bytes(mut bytes)),
            ) => {
                bytes.truncate(longer);
                let known = self.files.entry(file).or_default();
                self.kept -= std::mem::take(&mut known.bytes).len();
                (known.from, known.to) = (from, from.saturating_add(bytes.len() as u64));
                if bytes.len() < longer {
                    known.length = Some(known.to);
                }
                if longer == wanted {
                    return Ok(FsReply::Bytes(bytes));
                }
                known.bytes = bytes;
                let piece = known.piece(offset, wanted).unwrap_or_default().to_vec();
                self.reads += 1;
                known.used = self.reads;
                self.kept += known.bytes.len();
                self.drop_the_oldest();
                Ok(FsReply::Bytes(piece))
            }
            (_, result) => result,
        }
    }

    fn forget(&mut self, file: Open) {
        if let Some(known) = self.files.remove(&file) {
            self.kept -= known.bytes.len();
        }
    }

    fn drop_the_oldest(&mut self) {
        while self.kept > MOST_KEPT {
            let holding = self.files.values_mut().filter(|k| !k.bytes.is_empty());
            let Some(oldest) = holding.min_by_key(|known| known.used) else {
                return;
            };
            self.kept -= std::mem::take(&mut oldest.bytes).len();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use wasiverse_wasi_p1::{AccessMode, Errno, FdFlags, OpenFlags, OpenedHandle, WriteTarget};

    /// A mount that holds each open file whole, as the libraries' do, and what it was asked.
    #[derive(Default)]
    struct Whole {
        open: HashMap<FsHandle, Vec<u8>>,
        reads: Vec<(u64, usize)>,
        asked: usize,
    }

    impl Whole {
        fn stat(&self, handle: FsHandle) -> FileStat {
            FileStat::regular(handle, self.open[&handle].len() as u64, 0)
        }

        fn serve(&mut self, request: &FsRequest) -> Result<FsReply, FsError> {
            self.asked += 1;
            Ok(match request {
                FsRequest::StatHandle { handle, .. } => FsReply::Stat(self.stat(*handle)),
                FsRequest::ReadAt {
                    handle,
                    offset,
                    max_bytes,
                    ..
                } => {
                    self.reads.push((*offset, *max_bytes));
                    FsReply::Bytes(part(&self.open[handle], *offset, *max_bytes).to_vec())
                }
                FsRequest::Write {
                    handle,
                    target: WriteTarget::At(at),
                    data,
                    ..
                } => {
                    let bytes = self.open.get_mut(handle).unwrap();
                    let at = usize::try_from(*at).unwrap();
                    bytes.resize(bytes.len().max(at + data.len()), 0);
                    bytes[at..at + data.len()].copy_from_slice(data);
                    FsReply::Written(data.len() as u64)
                }
                FsRequest::SetSize { handle, size, .. } => {
                    let size = usize::try_from(*size).unwrap();
                    self.open.get_mut(handle).unwrap().resize(size, 0);
                    FsReply::Unit
                }
                FsRequest::Close { handle, .. } => {
                    self.open.remove(handle);
                    FsReply::Unit
                }
                _ => return Err(FsError::errno(Errno::NoSys)),
            })
        }
    }

    fn part(bytes: &[u8], offset: u64, most: usize) -> &[u8] {
        let from = bytes.len().min(usize::try_from(offset).unwrap());
        &bytes[from..bytes.len().min(from.saturating_add(most))]
    }

    /// What the program gets for `request`, and whether the mount was asked.
    fn call(
        ahead: &mut ReadAhead,
        mount: &mut Whole,
        mut request: FsRequest,
    ) -> Result<FsReply, FsError> {
        if let Some(kept) = ahead.answer(&request) {
            return Ok(kept);
        }
        ahead.ask(&mut request);
        ahead.answered(mount.serve(&request))
    }

    fn open(ahead: &mut ReadAhead, mount: &mut Whole, handle: FsHandle, bytes: Vec<u8>) {
        mount.open.insert(handle, bytes);
        let mut request = FsRequest::open(
            1,
            "a",
            false,
            true,
            OpenFlags::default(),
            AccessMode::ReadOnly,
            FdFlags::default(),
        );
        assert!(ahead.answer(&request).is_none());
        ahead.ask(&mut request);
        let opened = OpenedHandle::new(handle, mount.stat(handle));
        ahead.answered(Ok(FsReply::Opened(opened))).unwrap();
    }

    fn bytes(len: usize) -> Vec<u8> {
        (0..len).map(|i| (i * 7 + i / 251) as u8).collect()
    }

    fn read(
        ahead: &mut ReadAhead,
        mount: &mut Whole,
        handle: FsHandle,
        at: u64,
        most: usize,
    ) -> Vec<u8> {
        match call(ahead, mount, FsRequest::read_at(1, handle, at, most)) {
            Ok(FsReply::Bytes(bytes)) => bytes,
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_file_of_a_megabyte_or_less_is_asked_for_once() {
        let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
        let file = bytes(300_000);
        open(&mut ahead, &mut mount, 5, file.clone());
        // From its end to its start, and past it.
        for at in (0..=80).rev().map(|n| n * 4096) {
            let got = read(&mut ahead, &mut mount, 5, at, 4096);
            assert_eq!(got, part(&file, at, 4096), "{at}");
        }
        assert_eq!(mount.reads, [(0, 300_000)]);
    }

    #[test]
    fn a_long_file_read_in_order_is_asked_for_in_pieces_that_grow() {
        let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
        let file = bytes(5 * MOST);
        open(&mut ahead, &mut mount, 5, file.clone());
        for at in (0..file.len()).step_by(4096) {
            let got = read(&mut ahead, &mut mount, 5, at as u64, 4096);
            assert!(got == part(&file, at as u64, 4096), "{at}");
        }
        let sizes: Vec<usize> = mount.reads.iter().map(|(_, most)| most / 1024).collect();
        assert_eq!(sizes, [64, 128, 256, 512, 1024, 1024, 1024, 1024, 1024]);
        // One elsewhere starts small again.
        read(&mut ahead, &mut mount, 5, 8192, 4096);
        assert_eq!(mount.reads.last(), Some(&(8192, FIRST)));
    }

    #[test]
    fn a_read_in_large_pieces_is_not_made_longer() {
        let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
        let file = bytes(3 * MOST);
        open(&mut ahead, &mut mount, 5, file.clone());
        for at in 0..3 {
            let got = read(&mut ahead, &mut mount, 5, (at * MOST) as u64, MOST);
            assert!(got == file[at * MOST..][..MOST]);
        }
        let whole = |at: usize| ((at * MOST) as u64, MOST);
        assert_eq!(mount.reads, [whole(0), whole(1), whole(2)]);
        assert_eq!(ahead.kept, 0);
    }

    #[test]
    fn a_file_the_program_wrote_to_is_asked_for_each_time() {
        let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
        open(&mut ahead, &mut mount, 5, bytes(10_000));
        read(&mut ahead, &mut mount, 5, 0, 10);
        let write = FsRequest::write(1, 5, WriteTarget::At(3), *b"new");
        call(&mut ahead, &mut mount, write).unwrap();
        let before = mount.asked;
        for _ in 0..2 {
            assert_eq!(read(&mut ahead, &mut mount, 5, 3, 3), b"new");
        }
        assert_eq!(mount.asked, before + 2);
        assert_eq!(mount.reads[1..], [(3, 3), (3, 3)]);
    }

    /// Every answer is the one the mount alone would give, whatever the program does.
    #[test]
    fn each_answer_is_the_mounts_own() {
        let mut state = 0x2545_f491_4f6c_dd1d_u64;
        let mut upto = |most: usize| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            usize::try_from(state >> 8).unwrap() % most
        };
        for round in 0..40 {
            let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
            let mut next = 0;
            for step in 0..400 {
                if mount.open.len() < 2 {
                    next += 1;
                    let len = [0, 1, 5000, FIRST, MOST, MOST + 1, 2 * MOST + 77][upto(7)];
                    open(&mut ahead, &mut mount, next, bytes(len));
                }
                let handles: Vec<FsHandle> = mount.open.keys().copied().collect();
                let handle = handles[upto(handles.len())];
                let len = mount.open[&handle].len();
                let at = upto(len + 2 * 4096) as u64;
                let most = [0, 1, 4096, 70_000, MOST / 2 + 1, 2 * MOST][upto(6)];
                match upto(40) {
                    0 => {
                        let write = FsRequest::write(1, handle, WriteTarget::At(at), *b"changed");
                        call(&mut ahead, &mut mount, write).unwrap();
                    }
                    1 => {
                        let resize = FsRequest::set_size(1, handle, at);
                        call(&mut ahead, &mut mount, resize).unwrap();
                    }
                    2 => {
                        let close = FsRequest::close(1, handle, true);
                        call(&mut ahead, &mut mount, close).unwrap();
                    }
                    3..=8 => {
                        let stat = FsRequest::stat_handle(1, handle);
                        let got = call(&mut ahead, &mut mount, stat).unwrap();
                        assert_eq!(got, FsReply::Stat(mount.stat(handle)));
                    }
                    _ => {
                        let got = read(&mut ahead, &mut mount, handle, at, most);
                        let own = part(&mount.open[&handle], at, most);
                        assert!(got == own, "round {round}, step {step}");
                    }
                }
                let kept: usize = ahead.files.values().map(|known| known.bytes.len()).sum();
                assert_eq!(ahead.kept, kept);
            }
            for handle in mount.open.keys().copied().collect::<Vec<_>>() {
                call(&mut ahead, &mut mount, FsRequest::close(1, handle, false)).unwrap();
            }
            assert_eq!((ahead.kept, ahead.files.len()), (0, 0));
        }
    }

    #[test]
    fn the_files_read_longest_ago_are_dropped_past_the_bound() {
        let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
        for handle in 1..=10 {
            open(&mut ahead, &mut mount, handle, bytes(MOST));
            read(&mut ahead, &mut mount, handle, 0, 1);
            read(&mut ahead, &mut mount, 1, 0, 1);
            assert!(ahead.kept <= MOST_KEPT);
        }
        // The first was read all along, and the second and the third were dropped for the last.
        let held = |handle: FsHandle| !ahead.files[&(1, handle)].bytes.is_empty();
        let dropped: Vec<FsHandle> = (1..=10).filter(|handle| !held(*handle)).collect();
        assert_eq!(dropped, [2, 3]);
    }

    /// Two mounts may give the same number to two files.
    #[test]
    fn a_file_is_known_by_its_mount_too() {
        let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
        open(&mut ahead, &mut mount, 5, bytes(100));
        read(&mut ahead, &mut mount, 5, 0, 1);
        assert!(ahead.answer(&FsRequest::read_at(1, 5, 1, 1)).is_some());
        assert!(ahead.answer(&FsRequest::read_at(2, 5, 1, 1)).is_none());
    }

    #[test]
    fn a_read_the_mount_refuses_keeps_nothing() {
        let (mut ahead, mut mount) = (ReadAhead::default(), Whole::default());
        open(&mut ahead, &mut mount, 5, bytes(100));
        let mut request = FsRequest::read_at(1, 5, 0, 1);
        ahead.ask(&mut request);
        let refused = ahead.answered(Err(FsError::errno(Errno::Io)));
        assert_eq!(refused.unwrap_err().errno, Errno::Io);
        assert_eq!(read(&mut ahead, &mut mount, 5, 0, 1), bytes(1));
    }
}

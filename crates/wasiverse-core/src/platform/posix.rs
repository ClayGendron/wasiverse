//! POSIX platform implementation (Linux and macOS) for audited file identity, cache security,
//! non-TOCTOU `openat` verification, and atomic private writes.

use crate::platform::{FileIdentity, WalkedPath};
use std::ffi::{CStr, CString, OsString};
use std::fs::{DirBuilder, File, OpenOptions};
use std::io::{self, Write};
use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};

const OVERFLOW_UID: u32 = 65534;
const MAX_SYMLINKS: usize = 40;

#[allow(unsafe_code)]
pub fn current_pid() -> u32 {
    // SAFETY: `getpid` is always safe to call and returns the calling process's PID.
    unsafe { libc::getpid() as u32 }
}

/// The signals Wasmtime catches a program's faults with, as it installs its handler for them:
/// out-of-bounds memory on SIGSEGV, and on SIGBUS on macOS, a trap instruction on SIGILL, and a
/// hardware division fault on SIGFPE on x86-64.
pub fn trap_signals() -> Vec<(libc::c_int, &'static str)> {
    let mut signals = vec![(libc::SIGSEGV, "SIGSEGV"), (libc::SIGILL, "SIGILL")];
    if cfg!(target_arch = "x86_64") {
        signals.push((libc::SIGFPE, "SIGFPE"));
    }
    if cfg!(target_vendor = "apple") {
        signals.push((libc::SIGBUS, "SIGBUS"));
    }
    signals
}

/// The handler the process has now for `signum`, as an address and whether it is handed each
/// fault's details (`SA_SIGINFO`), or `None` if it cannot be read. The engine's handler reads the
/// faulting registers from those details, and where the kernel passes none without the flag, as
/// Linux does on 64-bit Arm, it would read them from nothing. Its other flags do not decide
/// whether a fault is caught. It returns by changing the registers it was handed, so the mask
/// and `SA_NODEFER` matter only to a fault inside it. `SA_ONSTACK` matters only once the stack
/// has run out, where the engine ends the process in any case. `SA_RESETHAND` puts the default
/// action back after a fault, whose address the next check sees.
#[allow(unsafe_code)]
pub fn signal_handler(signum: libc::c_int) -> Option<(usize, bool)> {
    // SAFETY: with no new action, `sigaction` only writes the current one into `current`, a
    // zeroed value of the right type.
    unsafe {
        let mut current: libc::sigaction = std::mem::zeroed();
        (libc::sigaction(signum, std::ptr::null(), &mut current) == 0).then_some((
            current.sa_sigaction,
            current.sa_flags & libc::SA_SIGINFO != 0,
        ))
    }
}

/// The piece of a memory that is left out of its file when it holds only zeros.
#[cfg(target_os = "linux")]
const MEMORY_FILE_PIECE: usize = 65536;

/// Whether this process may make a file of `len` bytes. One past its limit is not only refused: the
/// kernel sends a signal, which ends a process that does not ignore it.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
fn may_make_a_file_of(len: u64) -> bool {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: the call writes the limit into `limit`, a value of the right type.
    let read = unsafe { libc::getrlimit(libc::RLIMIT_FSIZE, &mut limit) } == 0;
    read && (limit.rlim_cur == libc::RLIM_INFINITY || len <= limit.rlim_cur)
}

/// Whether the system hands out no more memory than it has set aside for it. A page left out of a
/// memory file is set aside only when it is first read, and a program that reads one when none is
/// left ends the process.
#[cfg(target_os = "linux")]
fn memory_is_strictly_counted() -> bool {
    std::fs::read_to_string("/proc/sys/vm/overcommit_memory").is_ok_and(|mode| mode.trim() == "2")
}

/// How many files this process may have open, or `None` when it cannot be told.
#[cfg(any(target_os = "linux", target_os = "android"))]
#[allow(unsafe_code)]
pub(super) fn most_open_files() -> Option<u64> {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: the call writes to `limit` alone, which is one `rlimit`.
    let failed = unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) } != 0;
    (!failed).then_some(limit.rlim_cur)
}

/// The most stacks that wait to be used again. Each holds little memory but what is kept of it.
#[cfg(target_os = "linux")]
const MOST_WAITING_STACKS: usize = 64;

/// The stacks that wait to be used again, each cleared. The last one given back is at the end.
#[cfg(target_os = "linux")]
type WaitingStacks = std::sync::Arc<std::sync::Mutex<Vec<StackPages>>>;

/// The pages of one stack, with a page below them that nothing can read or write.
#[cfg(target_os = "linux")]
struct StackPages {
    /// Where the unreadable page starts. The stack is the rest.
    base: *mut u8,
    /// The length of all of them, that page included.
    len: usize,
    page: usize,
}

// SAFETY: the pages are this value's own, and an address means the same on every thread.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
unsafe impl Send for StackPages {}
// SAFETY: as above, and nothing is read or written through a shared `StackPages`.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
unsafe impl Sync for StackPages {}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
impl StackPages {
    fn new(size: usize) -> io::Result<Self> {
        // SAFETY: the call reads a setting of the system.
        let page = usize::try_from(unsafe { libc::sysconf(libc::_SC_PAGESIZE) })
            .ok()
            .filter(|page| page.is_power_of_two())
            .ok_or_else(io::Error::last_os_error)?;
        let len = size
            .max(1)
            .checked_next_multiple_of(page)
            .and_then(|stack| stack.checked_add(page))
            .ok_or(io::ErrorKind::OutOfMemory)?;
        // SAFETY: a new mapping at a place the system picks touches no other memory.
        let base = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                len,
                libc::PROT_NONE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS | libc::MAP_STACK,
                -1,
                0,
            )
        };
        if base == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        let pages = Self {
            base: base.cast(),
            len,
            page,
        };
        // SAFETY: the range is the mapping just made, less its first page.
        let failed = unsafe {
            libc::mprotect(
                pages.stack().cast(),
                len - page,
                libc::PROT_READ | libc::PROT_WRITE,
            )
        } != 0;
        if failed {
            return Err(io::Error::last_os_error());
        }
        Ok(pages)
    }

    /// The lowest address of the stack, above the unreadable page.
    fn stack(&self) -> *mut u8 {
        self.base.wrapping_add(self.page)
    }

    fn size(&self) -> usize {
        self.len - self.page
    }

    /// Make every byte of the stack zero. The top `kept` bytes stay in memory, and the rest is
    /// given back to the system.
    fn clear(&mut self, kept: usize) -> io::Result<()> {
        let kept = kept.min(self.size()).next_multiple_of(self.page);
        let rest = self.size() - kept;
        // SAFETY: both ranges are within the stack, which nothing uses while `self` is held for
        // writing. The system gives a private page with no file as zeros after this advice.
        unsafe {
            if rest > 0 && libc::madvise(self.stack().cast(), rest, libc::MADV_DONTNEED) != 0 {
                return Err(io::Error::last_os_error());
            }
            std::ptr::write_bytes(self.stack().add(rest), 0, kept);
        }
        Ok(())
    }
}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
impl Drop for StackPages {
    fn drop(&mut self) {
        // SAFETY: the mapping is this value's own, and nothing uses it any more.
        unsafe {
            libc::munmap(self.base.cast(), self.len);
        }
    }
}

#[cfg(target_os = "linux")]
struct UsedAgainStacks {
    waiting: WaitingStacks,
    kept: usize,
}

/// A stack a program runs on, which goes back to wait for the next.
#[cfg(target_os = "linux")]
struct LentStack {
    /// `None` only as it is dropped.
    pages: Option<StackPages>,
    waiting: WaitingStacks,
    kept: usize,
}

// SAFETY: every stack is a mapping of its own of at least the size asked for, aligned to a page
// at both ends, with an unreadable page below. One that is given again was cleared, and is held by
// nothing else.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
unsafe impl wasmtime::StackCreator for UsedAgainStacks {
    fn new_stack(
        &self,
        size: usize,
        _zeroed: bool,
    ) -> wasmtime::Result<Box<dyn wasmtime::StackMemory>> {
        // Every stack here has one size, as an engine asks for one.
        let waiting = self
            .waiting
            .lock()
            .ok()
            .and_then(|mut waiting| waiting.pop())
            .filter(|pages| pages.size() >= size);
        let pages = match waiting {
            Some(pages) => pages,
            None => StackPages::new(size)?,
        };
        Ok(Box::new(LentStack {
            pages: Some(pages),
            waiting: self.waiting.clone(),
            kept: self.kept,
        }))
    }
}

// SAFETY: the three describe one mapping, which stays as it is until this value is dropped.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
unsafe impl wasmtime::StackMemory for LentStack {
    fn top(&self) -> *mut u8 {
        self.pages
            .as_ref()
            .map_or(std::ptr::null_mut(), |p| p.stack().wrapping_add(p.size()))
    }

    fn range(&self) -> std::ops::Range<usize> {
        self.pages
            .as_ref()
            .map_or(0..0, |p| p.stack() as usize..p.stack() as usize + p.size())
    }

    fn guard_range(&self) -> std::ops::Range<*mut u8> {
        self.pages
            .as_ref()
            .map_or(std::ptr::null_mut()..std::ptr::null_mut(), |p| {
                p.base..p.stack()
            })
    }
}

#[cfg(target_os = "linux")]
impl Drop for LentStack {
    fn drop(&mut self) {
        let Some(mut pages) = self.pages.take() else {
            return;
        };
        // One that cannot be cleared is not used again.
        if pages.clear(self.kept).is_ok()
            && let Ok(mut waiting) = self.waiting.lock()
            && waiting.len() < MOST_WAITING_STACKS
        {
            waiting.push(pages);
        }
    }
}

#[cfg(target_os = "linux")]
pub(super) fn used_again_stacks(kept: usize) -> Option<std::sync::Arc<dyn wasmtime::StackCreator>> {
    (!memory_is_strictly_counted()).then(|| {
        std::sync::Arc::new(UsedAgainStacks {
            waiting: WaitingStacks::default(),
            kept,
        }) as std::sync::Arc<dyn wasmtime::StackCreator>
    })
}

/// Bytes in a file in memory that nothing can change: it is sealed against a write and against
/// another size, by this process too. It has no name in any folder, a program this process starts
/// does not get it, and it goes once it is closed and nothing maps it. They are read where the
/// file has them, so this process holds them once.
#[cfg(target_os = "linux")]
#[derive(Debug)]
pub(crate) struct SealedMemory {
    file: File,
    at: std::ptr::NonNull<u8>,
    len: usize,
}

// SAFETY: `at` names a mapping of this value's own, and no thread writes to it.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
unsafe impl Send for SealedMemory {}
// SAFETY: as above.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
unsafe impl Sync for SealedMemory {}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
impl SealedMemory {
    /// A copy of `bytes`, which are not empty.
    pub(crate) fn of(bytes: &[u8]) -> io::Result<Self> {
        let (file, len) = (sealed_memory_file(bytes)?, bytes.len());
        // A private mapping of a file nothing writes is the file's own pages. Before Linux 6.7 a
        // shared one of a file sealed against writes is refused, though it could only be read.
        // SAFETY: a new mapping, at an address the system chooses, which can only be read.
        let at = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                len,
                libc::PROT_READ,
                libc::MAP_PRIVATE,
                file.as_raw_fd(),
                0,
            )
        };
        if at == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        let at = std::ptr::NonNull::new(at.cast()).ok_or(io::ErrorKind::OutOfMemory)?;
        Ok(Self { file, at, len })
    }

    pub(crate) fn file(&self) -> &File {
        &self.file
    }
}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
impl std::ops::Deref for SealedMemory {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        // SAFETY: the mapping is `len` bytes that can be read, for as long as this value is there.
        // The file is sealed at that length, so none is past its end and none ever changes.
        unsafe { std::slice::from_raw_parts(self.at.as_ptr(), self.len) }
    }
}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
impl Drop for SealedMemory {
    fn drop(&mut self) {
        // SAFETY: the mapping is this value's own, and nothing uses it any more.
        unsafe {
            libc::munmap(self.at.as_ptr().cast(), self.len);
        }
    }
}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
fn sealed_memory_file(bytes: &[u8]) -> io::Result<File> {
    use std::os::unix::fs::FileExt;
    if !may_make_a_file_of(bytes.len() as u64) || memory_is_strictly_counted() {
        return Err(io::ErrorKind::Unsupported.into());
    }
    // Said by a file that is never run. Some systems refuse one that does not say it, and one
    // older than Linux 6.3 refuses the word.
    const NEVER_RUN: libc::c_uint = 0x0008;
    let flags = libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING;
    let make = |flags| {
        // SAFETY: the name is a string with a final zero, and the call touches nothing else.
        let fd = unsafe { libc::memfd_create(c"wasiverse-snapshot".as_ptr(), flags) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: the call just made `fd`, and nothing else owns it.
        Ok(File::from(unsafe { OwnedFd::from_raw_fd(fd) }))
    };
    let file = make(flags | NEVER_RUN).or_else(|_| make(flags))?;
    file.set_len(bytes.len() as u64)?;
    for (n, piece) in bytes.chunks(MEMORY_FILE_PIECE).enumerate() {
        if piece.iter().any(|b| *b != 0) {
            file.write_all_at(piece, (n * MEMORY_FILE_PIECE) as u64)?;
        }
    }
    let seals = libc::F_SEAL_WRITE | libc::F_SEAL_SHRINK | libc::F_SEAL_GROW | libc::F_SEAL_SEAL;
    // SAFETY: `file` is open, and adding seals takes an integer and touches no memory.
    if unsafe { libc::fcntl(file.as_raw_fd(), libc::F_ADD_SEALS, seals) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(file)
}

/// The size of a page of memory.
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
fn page_size() -> usize {
    // SAFETY: `sysconf` reads a constant of the system.
    usize::try_from(unsafe { libc::sysconf(libc::_SC_PAGESIZE) }).unwrap_or(0)
}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
pub(super) fn copy_pages_ahead(pages: &mut [u8]) -> io::Result<()> {
    let page = page_size();
    let whole_pages = page != 0
        && (pages.as_ptr() as usize).is_multiple_of(page)
        && pages.len().is_multiple_of(page);
    if !whole_pages {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    copy_whole_pages(pages, page)
}

/// Here one instruction reads and writes a byte at once, so the system sees a write to a page it
/// has not mapped yet, and copies it. The other way, below, takes a lock of the whole process for
/// each call, and on a busy server its calls wait for one another.
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[allow(unsafe_code)]
fn copy_whole_pages(pages: &mut [u8], page: usize) -> io::Result<()> {
    for page in pages.chunks_exact_mut(page) {
        // SAFETY: the address is that of the page's first byte, which the caller holds alone. An
        // `or` with zero writes back the byte that was there, and changes the flags alone.
        unsafe {
            std::arch::asm!("lock or byte ptr [{}], 0", in(reg) page.as_mut_ptr(), options(nostack));
        }
    }
    Ok(())
}

/// Elsewhere such an instruction may count as a read first, so the system is asked for the copies,
/// which it makes from Linux 5.14 on.
#[cfg(all(target_os = "linux", not(target_arch = "x86_64")))]
#[allow(unsafe_code)]
fn copy_whole_pages(pages: &mut [u8], _page: usize) -> io::Result<()> {
    // SAFETY: the range is exactly the whole pages of `pages`, which the caller holds alone. The
    // call does to each what a write would, and changes no byte.
    let done = unsafe {
        libc::madvise(
            pages.as_mut_ptr().cast(),
            pages.len(),
            libc::MADV_POPULATE_WRITE,
        )
    };
    if done == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

#[cfg(target_os = "linux")]
pub(super) fn written_pages(memory: &[u8], mut each: impl FnMut(usize)) -> io::Result<usize> {
    use std::os::unix::fs::FileExt;
    // Of the 64 bits the system tells of a page: that it is in memory, and that it is a file's.
    const PRESENT: u64 = 1 << 63;
    const OF_A_FILE: u64 = 1 << 61;
    let page = page_size();
    let at = memory.as_ptr() as usize;
    if page == 0 || !at.is_multiple_of(page) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let told = File::open("/proc/self/pagemap")?;
    let mut piece = [0u8; 8 * 512];
    let pages = memory.len() / page;
    for first in (0..pages).step_by(512) {
        let piece = &mut piece[..8 * (pages - first).min(512)];
        told.read_exact_at(piece, 8 * (at / page + first) as u64)?;
        for (n, bits) in piece.as_chunks::<8>().0.iter().enumerate() {
            if u64::from_ne_bytes(*bits) & (PRESENT | OF_A_FILE) == PRESENT {
                each(first + n);
            }
        }
    }
    Ok(page)
}

/// # Safety
/// As for [`crate::platform::lay_file_over`].
#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
pub(super) unsafe fn lay_file_over(pages: &mut [u8], file: &File) -> io::Result<bool> {
    let page = page_size();
    let whole_pages = page != 0
        && !pages.is_empty()
        && (pages.as_ptr() as usize).is_multiple_of(page)
        && pages.len().is_multiple_of(page);
    // A page of a mapping past the end of its file ends the process when it is read.
    let as_long = file.metadata().is_ok_and(|m| m.len() == pages.len() as u64);
    if !whole_pages || !as_long {
        return Ok(false);
    }
    let mut map = |kind: libc::c_int, fd: libc::c_int| {
        // SAFETY: the range is exactly the whole pages of `pages`, which the caller holds alone,
        // so no other reference sees them change. The caller promises that they can be read and
        // written, as the new ones can, and that their maker does not mind which they are. The
        // file is sealed at this length, so no page of the mapping is past its end and none
        // changes under a reader.
        let at = unsafe {
            libc::mmap(
                pages.as_mut_ptr().cast(),
                pages.len(),
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_FIXED | libc::MAP_PRIVATE | kind,
                fd,
                0,
            )
        };
        if at == libc::MAP_FAILED {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    };
    if map(0, file.as_raw_fd()).is_ok() {
        return Ok(true);
    }
    // The system may have taken the old pages away before it refused the new ones, so empty ones
    // take their place.
    map(libc::MAP_ANONYMOUS, -1).map(|()| false)
}

#[allow(unsafe_code)]
fn current_euid() -> u32 {
    // SAFETY: `geteuid` has no preconditions and never fails.
    unsafe { libc::geteuid() }
}

#[allow(unsafe_code)]
fn current_uid() -> u32 {
    // SAFETY: `getuid` has no preconditions and never fails.
    unsafe { libc::getuid() }
}

fn home_dir_from_env() -> Option<PathBuf> {
    std::env::var_os("HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
}

#[allow(unsafe_code)]
fn passwd_home_for_uid(uid: u32) -> Option<PathBuf> {
    let mut pwd = std::mem::MaybeUninit::<libc::passwd>::uninit();
    let mut buf = vec![0u8; 4096];
    let mut result: *mut libc::passwd = std::ptr::null_mut();
    // SAFETY: `getpwuid_r` writes into our owned `pwd` and `buf` and sets `result`.
    let rc = unsafe {
        libc::getpwuid_r(
            uid,
            pwd.as_mut_ptr(),
            buf.as_mut_ptr().cast::<libc::c_char>(),
            buf.len(),
            &mut result,
        )
    };
    if rc != 0 || result.is_null() {
        return None;
    }
    // SAFETY: `result` is non-null, so `pwd` is initialized and `pw_dir` points into `buf`.
    let dir_ptr = unsafe { (*result).pw_dir };
    if dir_ptr.is_null() {
        return None;
    }
    // SAFETY: `dir_ptr` is a NUL-terminated C string inside `buf`.
    let cstr = unsafe { std::ffi::CStr::from_ptr(dir_ptr) };
    Some(PathBuf::from(std::ffi::OsStr::from_bytes(cstr.to_bytes())))
}

pub fn default_cache_dir() -> Option<PathBuf> {
    #[cfg(target_os = "macos")]
    {
        let home = home_dir_from_env().or_else(|| passwd_home_for_uid(current_euid()))?;
        Some(home.join("Library").join("Caches").join("wasiverse"))
    }
    #[cfg(not(target_os = "macos"))]
    {
        if let Some(xdg) = std::env::var_os("XDG_CACHE_HOME").filter(|v| !v.is_empty()) {
            return Some(PathBuf::from(xdg).join("wasiverse"));
        }
        let home = home_dir_from_env().or_else(|| passwd_home_for_uid(current_euid()))?;
        Some(home.join(".cache").join("wasiverse"))
    }
}

pub fn all_default_cache_dirs() -> Vec<PathBuf> {
    let mut homes = Vec::new();
    if let Some(h) = home_dir_from_env() {
        homes.push(h);
    }
    for uid in [current_euid(), current_uid()] {
        if let Some(h) = passwd_home_for_uid(uid)
            && !homes.contains(&h)
        {
            homes.push(h);
        }
    }
    let mut dirs = Vec::new();
    if let Some(d) = default_cache_dir() {
        dirs.push(d);
    }
    for home in homes {
        #[cfg(target_os = "macos")]
        {
            dirs.push(home.join("Library").join("Caches").join("wasiverse"));
            dirs.push(home.join("Library").join("Caches").join("wasi_python"));
        }
        #[cfg(not(target_os = "macos"))]
        {
            dirs.push(home.join(".cache").join("wasiverse"));
            dirs.push(home.join(".cache").join("wasi_python"));
        }
    }
    if let Some(xdg) = std::env::var_os("XDG_CACHE_HOME").filter(|v| !v.is_empty()) {
        dirs.push(PathBuf::from(&xdg).join("wasiverse"));
        dirs.push(PathBuf::from(&xdg).join("wasi_python"));
    }
    if let Some(legacy) = std::env::var_os("WASI_PYTHON_CACHE").filter(|v| !v.is_empty()) {
        dirs.push(PathBuf::from(legacy));
    }
    dirs
}

pub fn default_artifacts_dir() -> Option<PathBuf> {
    #[cfg(target_os = "macos")]
    {
        let home = home_dir_from_env().or_else(|| passwd_home_for_uid(current_euid()))?;
        Some(
            home.join("Library")
                .join("Application Support")
                .join("wasiverse")
                .join("store"),
        )
    }
    #[cfg(not(target_os = "macos"))]
    {
        if let Some(xdg) = std::env::var_os("XDG_DATA_HOME").filter(|v| !v.is_empty()) {
            return Some(PathBuf::from(xdg).join("wasiverse").join("store"));
        }
        let home = home_dir_from_env().or_else(|| passwd_home_for_uid(current_euid()))?;
        Some(
            home.join(".local")
                .join("share")
                .join("wasiverse")
                .join("store"),
        )
    }
}

pub fn path_identity(path: &Path) -> io::Result<FileIdentity> {
    let meta = std::fs::symlink_metadata(path)?;
    Ok(FileIdentity {
        device: meta.dev(),
        inode: meta.ino(),
    })
}

fn dir_is_user_writable(meta: &std::fs::Metadata) -> bool {
    let euid = current_euid();
    let mode = meta.mode();
    if meta.uid() == euid && (mode & 0o200) != 0 {
        return true;
    }
    (mode & 0o022) != 0
}

pub fn walk_host_path(
    path: &Path,
    refuse_writable_symlinks: bool,
    allow_missing: bool,
) -> io::Result<WalkedPath> {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()?.join(path)
    };

    let mut todo: Vec<String> = Vec::new();
    for comp in abs.components() {
        match comp {
            Component::RootDir | Component::CurDir => {}
            Component::ParentDir => todo.push("..".to_string()),
            Component::Normal(s) => {
                let text = s.to_str().ok_or_else(|| {
                    io::Error::new(io::ErrorKind::InvalidInput, "non-UTF-8 path component")
                })?;
                todo.push(text.to_string());
            }
            Component::Prefix(_) => {}
        }
    }
    todo.reverse();

    let root_meta = std::fs::symlink_metadata("/")?;
    let mut stack: Vec<(PathBuf, FileIdentity, std::fs::Metadata)> = vec![(
        PathBuf::from("/"),
        FileIdentity {
            device: root_meta.dev(),
            inode: root_meta.ino(),
        },
        root_meta,
    )];
    let mut symlinks_followed = 0usize;

    while let Some(seg) = todo.pop() {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            // The kernel steps to a parent only from a folder. A path that steps past a file
            // names nothing, and is refused here as the kernel would refuse it.
            if !stack.last().unwrap().2.is_dir() {
                return Err(io::Error::from_raw_os_error(libc::ENOTDIR));
            }
            if stack.len() > 1 {
                stack.pop();
            }
            continue;
        }
        let parent_path = &stack.last().unwrap().0;
        let parent_meta = &stack.last().unwrap().2;
        let next_path = parent_path.join(&seg);
        let meta = match std::fs::symlink_metadata(&next_path) {
            Ok(m) => m,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                if !allow_missing {
                    return Err(e);
                }
                let mut missing = vec![seg];
                while let Some(rem) = todo.pop() {
                    if rem == ".." {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidInput,
                            "parent traversal inside missing path tail",
                        ));
                    }
                    if !rem.is_empty() && rem != "." {
                        missing.push(rem);
                    }
                }
                let existing_path = stack.last().unwrap().0.clone();
                let chain = stack.iter().rev().map(|(_, id, _)| *id).collect();
                return Ok(WalkedPath {
                    existing_path,
                    chain,
                    missing,
                });
            }
            Err(e) => return Err(e),
        };

        if meta.file_type().is_symlink() {
            if refuse_writable_symlinks && dir_is_user_writable(parent_meta) {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    format!(
                        "symlink '{}' inside the user-writable folder '{}' is refused",
                        seg,
                        parent_path.display()
                    ),
                ));
            }
            symlinks_followed += 1;
            if symlinks_followed > MAX_SYMLINKS {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "too many symbolic links encountered",
                ));
            }
            let target = std::fs::read_link(&next_path)?;
            if target.is_absolute() {
                stack.truncate(1);
            }
            let mut target_parts: Vec<String> = Vec::new();
            for comp in target.components() {
                match comp {
                    Component::RootDir | Component::CurDir => {}
                    Component::ParentDir => target_parts.push("..".to_string()),
                    Component::Normal(s) => {
                        let text = s.to_str().ok_or_else(|| {
                            io::Error::new(io::ErrorKind::InvalidInput, "non-UTF-8 symlink target")
                        })?;
                        target_parts.push(text.to_string());
                    }
                    Component::Prefix(_) => {}
                }
            }
            for p in target_parts.into_iter().rev() {
                todo.push(p);
            }
            continue;
        }

        stack.push((
            next_path,
            FileIdentity {
                device: meta.dev(),
                inode: meta.ino(),
            },
            meta,
        ));
    }

    let existing_path = stack.last().unwrap().0.clone();
    let chain = stack.iter().rev().map(|(_, id, _)| *id).collect();
    Ok(WalkedPath {
        existing_path,
        chain,
        missing: Vec::new(),
    })
}

fn check_ancestor_way(dir: &Path) -> io::Result<()> {
    let euid = current_euid();
    let root_meta = std::fs::symlink_metadata("/")?;
    let root_dev = root_meta.dev();
    let root_uid = root_meta.uid();

    let mut cur = PathBuf::from("/");
    check_one_ancestor(&cur, &root_meta, euid, root_dev, root_uid, true)?;
    for comp in dir.components() {
        if let Component::Normal(part) = comp {
            cur.push(part);
            let meta = std::fs::symlink_metadata(&cur)?;
            if meta.file_type().is_symlink() {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    format!("cache ancestor '{}' is a symlink", cur.display()),
                ));
            }
            check_one_ancestor(&cur, &meta, euid, root_dev, root_uid, false)?;
        }
    }
    Ok(())
}

fn check_one_ancestor(
    path: &Path,
    meta: &std::fs::Metadata,
    euid: u32,
    root_dev: u64,
    root_uid: u32,
    is_root: bool,
) -> io::Result<()> {
    if !meta.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotADirectory,
            format!("cache ancestor '{}' is not a folder", path.display()),
        ));
    }
    let uid = meta.uid();
    let owner_ok = uid == euid
        || uid == 0
        || (is_root && (uid == root_uid || uid == OVERFLOW_UID))
        || (!is_root && meta.dev() == root_dev && uid == root_uid && uid != OVERFLOW_UID);
    if !owner_ok {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "cache ancestor '{}' is owned by untrusted uid {}",
                path.display(),
                uid
            ),
        ));
    }
    let mode = meta.mode();
    let group_or_other_write = (mode & 0o022) != 0;
    let sticky = (mode & 0o1000) != 0;
    if group_or_other_write && !sticky {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "cache ancestor '{}' is writable by group or others (mode {:o})",
                path.display(),
                mode & 0o7777
            ),
        ));
    }
    Ok(())
}

/// Where a cache path leads, found by [`cache_way`].
struct CacheWay {
    /// The last folder on the way that is there, with every link resolved.
    folder: PathBuf,
    /// The names past it that are not there yet.
    missing: Vec<OsString>,
    /// Why the way cannot be trusted, when it cannot.
    refused: Option<io::Error>,
}

/// Follow `path` to the folder it names. Whoever may change a folder or a link on the way may
/// choose the folder at its end, so each folder passed must be one [`check_one_ancestor`] takes,
/// whether `path` names it or a link does, and so must the folders a link leads away from. In a
/// folder every user may add to, such as `/tmp`, a link counts only when this user or root made
/// it. The way is followed to its end even when it is refused, so a cache that is not there is
/// said to be missing.
///
/// A folder's mode answers for its access list too on Linux: the group's bits hold the most the
/// list gives anyone but the owner and the rest.
fn cache_way(path: &Path) -> io::Result<CacheWay> {
    fn names(path: &Path) -> impl DoubleEndedIterator<Item = OsString> + '_ {
        path.components().filter_map(|c| match c {
            Component::Normal(name) => Some(name.to_os_string()),
            Component::ParentDir => Some(OsString::from("..")),
            _ => None,
        })
    }
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()?.join(path)
    };
    let euid = current_euid();
    let root = std::fs::symlink_metadata("/")?;
    let (root_dev, root_uid) = (root.dev(), root.uid());
    let mut refused = check_one_ancestor(Path::new("/"), &root, euid, root_dev, root_uid, true);
    let mut stack = vec![(PathBuf::from("/"), root)];
    // The names still to follow, the next one last.
    let mut todo: Vec<OsString> = names(&abs).rev().collect();
    let mut links = 0;
    while let Some(name) = todo.pop() {
        if name == ".." {
            if stack.len() > 1 {
                stack.pop();
            }
            continue;
        }
        let (parent, parent_meta) = stack.last().expect("the root stays");
        let next = parent.join(&name);
        let meta = match std::fs::symlink_metadata(&next) {
            Ok(meta) => meta,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                todo.push(name);
                todo.reverse();
                if todo.iter().any(|name| name == "..") {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "parent traversal inside missing path tail",
                    ));
                }
                let folder = parent.clone();
                return Ok(CacheWay {
                    folder,
                    missing: todo,
                    refused: refused.err(),
                });
            }
            Err(e) => return Err(e),
        };
        if meta.file_type().is_symlink() {
            let anyone_may_add = parent_meta.mode() & 0o022 != 0;
            let made_by = meta.uid();
            let by_root = made_by == 0 || (made_by == root_uid && made_by != OVERFLOW_UID);
            if anyone_may_add && made_by != euid && !by_root {
                refused = refused.and(Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    format!(
                        "the link '{}' on the way to the cache was made by another user, uid {made_by}",
                        next.display()
                    ),
                )));
            }
            links += 1;
            if links > MAX_SYMLINKS {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "too many symbolic links encountered",
                ));
            }
            let target = std::fs::read_link(&next)?;
            if target.is_absolute() {
                stack.truncate(1);
            }
            todo.extend(names(&target).rev());
            continue;
        }
        refused = refused
            .and_then(|()| check_one_ancestor(&next, &meta, euid, root_dev, root_uid, false));
        stack.push((next, meta));
    }
    let (folder, _) = stack.pop().expect("the root stays");
    Ok(CacheWay {
        folder,
        missing: Vec::new(),
        refused: refused.err(),
    })
}

#[allow(unsafe_code)]
fn fd_has_posix_acl(fd: i32) -> bool {
    #[cfg(target_os = "linux")]
    {
        for name in [c"system.posix_acl_access", c"system.posix_acl_default"] {
            // SAFETY: `fgetxattr` with null buffer and size 0 queries attribute existence safely.
            let len = unsafe { libc::fgetxattr(fd, name.as_ptr(), std::ptr::null_mut(), 0) };
            if len > 0 {
                return true;
            }
        }
        false
    }
    #[cfg(target_os = "macos")]
    {
        const ACL_TYPE_EXTENDED: libc::c_int = 0x0000_0100;
        unsafe extern "C" {
            fn acl_get_fd_np(fd: libc::c_int, typ: libc::c_int) -> *mut libc::c_void;
            fn acl_free(obj: *mut libc::c_void) -> libc::c_int;
        }
        // SAFETY: `fd` is an open file descriptor; any non-null ACL returned is immediately freed.
        let acl = unsafe { acl_get_fd_np(fd, ACL_TYPE_EXTENDED) };
        if !acl.is_null() {
            // SAFETY: `acl` was returned by `acl_get_fd_np`.
            unsafe {
                let _ = acl_free(acl);
            }
            return true;
        }
        // Fail closed when `acl_get_fd_np` fails for any reason other than ENOENT (no extended ACL).
        io::Error::last_os_error().raw_os_error() != Some(libc::ENOENT)
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        let _ = fd;
        false
    }
}

#[allow(unsafe_code)]
fn open_dir_nofollow(path: &Path) -> io::Result<OwnedFd> {
    let cpath = CString::new(path.as_os_str().as_bytes())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "path contains interior NUL"))?;
    let flags = posix_open_flags(PosixOpenKind::DirNoFollow);
    // SAFETY: `cpath` is a valid NUL-terminated string; returned fd is checked for < 0 before wrapping.
    let fd = unsafe { libc::open(cpath.as_ptr(), flags) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `fd` is a newly opened, valid file descriptor owned exclusively by us.
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

#[allow(unsafe_code)]
fn fstat_fd(fd: i32) -> io::Result<libc::stat> {
    let mut st = std::mem::MaybeUninit::<libc::stat>::uninit();
    // SAFETY: `fstat` writes to `st` and returns 0 on success.
    if unsafe { libc::fstat(fd, st.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `fstat` succeeded, so `st` is initialized.
    Ok(unsafe { st.assume_init() })
}

fn verify_existing_cache_dir_fd(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<(PathBuf, OwnedFd)> {
    let way = cache_way(cache_dir)?;
    if !way.missing.is_empty() {
        return Err(io::Error::from_raw_os_error(libc::ENOENT));
    }
    if let Some(refused) = way.refused {
        return Err(refused);
    }
    let resolved = way.folder;

    let dir_fd = open_dir_nofollow(&resolved)?;
    let st = fstat_fd(dir_fd.as_raw_fd())?;
    let euid = current_euid();
    let mode = st.st_mode & 0o7777;
    let private_ok = st.st_uid == euid && (mode & 0o077) == 0;
    let system_ok = allow_system_cache && st.st_uid == 0 && (mode & 0o022) == 0;
    if !private_ok && !system_ok {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "cache folder '{}' must be owned by the current user with mode 0700 (got uid={}, mode={:o})",
                resolved.display(),
                st.st_uid,
                mode
            ),
        ));
    }
    if fd_has_posix_acl(dir_fd.as_raw_fd()) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "cache folder '{}' has an unexpected POSIX ACL",
                resolved.display()
            ),
        ));
    }
    Ok((resolved, dir_fd))
}

pub fn verify_existing_cache_dir(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<PathBuf> {
    let (resolved, _fd) = verify_existing_cache_dir_fd(cache_dir, allow_system_cache)?;
    Ok(resolved)
}

pub fn verify_or_create_cache_dir(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<PathBuf> {
    let way = cache_way(cache_dir)?;
    if !way.missing.is_empty() {
        // The way there is checked BEFORE any missing folder is made, and each is made
        // atomically with restrictive mode 0700.
        if let Some(refused) = way.refused {
            return Err(refused);
        }
        let mut cur = way.folder;
        for seg in &way.missing {
            cur.push(seg);
            match DirBuilder::new().mode(0o700).create(&cur) {
                Ok(()) => {}
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
                Err(e) => return Err(e),
            }
        }
    }
    verify_existing_cache_dir(cache_dir, allow_system_cache)
}

#[allow(unsafe_code)]
fn openat_verified_regular_file(
    dir_fd: &OwnedFd,
    file_name: &str,
    allow_system_cache: bool,
    allow_group_read: bool,
) -> io::Result<File> {
    let cname = CString::new(file_name)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid filename"))?;
    let flags = posix_open_flags(PosixOpenKind::VerifiedRegularRead);
    // SAFETY: `dir_fd` is an open directory fd and `cname` is a valid NUL-terminated string.
    let file_fd = unsafe { libc::openat(dir_fd.as_raw_fd(), cname.as_ptr(), flags) };
    if file_fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `file_fd` is a valid newly opened descriptor; wrap immediately so errors close it.
    let owned = unsafe { OwnedFd::from_raw_fd(file_fd) };
    let st = fstat_fd(owned.as_raw_fd())?;
    let is_reg = (st.st_mode & libc::S_IFMT) == libc::S_IFREG;
    if !is_reg {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "entry is not a regular file",
        ));
    }
    if st.st_nlink != 1 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "entry must have exactly one hard link (got {})",
                st.st_nlink
            ),
        ));
    }
    let euid = current_euid();
    let mode = st.st_mode & 0o7777;
    let private_mask = if allow_group_read { 0o022 } else { 0o077 };
    let private_ok = st.st_uid == euid && (mode & private_mask) == 0;
    let system_ok = allow_system_cache && st.st_uid == 0 && (mode & 0o022) == 0;
    if !private_ok && !system_ok {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "entry must be owned by current user with restrictive permissions (got uid={}, mode={:o})",
                st.st_uid, mode
            ),
        ));
    }
    if fd_has_posix_acl(owned.as_raw_fd()) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "entry has an unexpected POSIX ACL",
        ));
    }
    Ok(File::from(owned))
}

pub fn open_verified_cache_file(
    cache_dir: &Path,
    file_name: &str,
    allow_system_cache: bool,
) -> io::Result<File> {
    if file_name.is_empty() || file_name.contains('/') || file_name.contains('\0') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid cache filename",
        ));
    }
    let (_resolved_dir, dir_fd) = verify_existing_cache_dir_fd(cache_dir, allow_system_cache)?;
    openat_verified_regular_file(&dir_fd, file_name, allow_system_cache, false)
}

pub fn open_verified_private_file(path: &Path) -> io::Result<File> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "file path has no parent"))?;
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "invalid UTF-8 file name"))?;
    if file_name.is_empty() || file_name.contains('/') || file_name.contains('\0') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid filename",
        ));
    }
    let abs_parent = if parent.is_absolute() {
        parent.to_path_buf()
    } else if parent.as_os_str().is_empty() {
        std::env::current_dir()?
    } else {
        std::env::current_dir()?.join(parent)
    };
    let resolved_parent = std::fs::canonicalize(&abs_parent)?;
    check_ancestor_way(&resolved_parent)?;
    let dir_fd = open_dir_nofollow(&resolved_parent)?;
    openat_verified_regular_file(&dir_fd, file_name, false, true)
}

/// The mode a file in the cache folder is made with: `0644` in a system cache written by root,
/// so every user may read it, and `0600` otherwise.
fn cache_file_mode(allow_system_cache: bool) -> u32 {
    if allow_system_cache && current_euid() == 0 {
        0o644
    } else {
        0o600
    }
}

/// Write a cache file whole, and say whether the file there is now this one.
pub fn write_atomic_cache_file(
    cache_dir: &Path,
    file_name: &str,
    bytes: &[u8],
    allow_system_cache: bool,
) -> io::Result<bool> {
    if file_name.is_empty() || file_name.contains('/') || file_name.contains('\0') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid cache filename",
        ));
    }
    let resolved_dir = verify_or_create_cache_dir(cache_dir, allow_system_cache)?;
    let seq = crate::process::process().next_temp_id();
    let tmp_name = format!(".{file_name}.tmp.{}.{seq}", current_pid());
    let tmp_path = resolved_dir.join(&tmp_name);
    let final_path = resolved_dir.join(file_name);
    let mode = cache_file_mode(allow_system_cache);

    let write_res = (|| -> io::Result<()> {
        let mut f = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(mode)
            .custom_flags(posix_open_flags(PosixOpenKind::AtomicCreate))
            .open(&tmp_path)?;
        f.write_all(bytes)?;
        f.sync_all()?;
        drop(f);
        std::fs::rename(&tmp_path, &final_path)?;
        Ok(())
    })();
    if write_res.is_err() {
        let _ = std::fs::remove_file(&tmp_path);
    }
    write_res.map(|()| true)
}

pub fn write_atomic_private_file(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "file path has no parent"))?;
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "invalid UTF-8 file name"))?;
    if file_name.is_empty() || file_name.contains('/') || file_name.contains('\0') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid filename",
        ));
    }
    let abs_parent = if parent.is_absolute() {
        parent.to_path_buf()
    } else if parent.as_os_str().is_empty() {
        std::env::current_dir()?
    } else {
        std::env::current_dir()?.join(parent)
    };
    if !abs_parent.exists() {
        let walked = walk_host_path(&abs_parent, false, true)?;
        let base = std::fs::canonicalize(&walked.existing_path)?;
        check_ancestor_way(&base)?;
        // The folders are for this user alone, whatever mask new files get. A mask that lets a
        // group write them would have them refused as soon as they are made.
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&abs_parent)?;
    }
    let resolved_dir = std::fs::canonicalize(&abs_parent)?;
    check_ancestor_way(&resolved_dir)?;
    let seq = crate::process::process().next_temp_id();
    let tmp_path = resolved_dir.join(format!(".{file_name}.tmp.{}.{seq}", current_pid()));
    let final_path = resolved_dir.join(file_name);
    let write_res = (|| -> io::Result<()> {
        let mut f = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(posix_open_flags(PosixOpenKind::AtomicCreate))
            .open(&tmp_path)?;
        f.write_all(bytes)?;
        f.sync_all()?;
        drop(f);
        std::fs::rename(&tmp_path, &final_path)?;
        Ok(())
    })();
    if write_res.is_err() {
        let _ = std::fs::remove_file(&tmp_path);
    }
    write_res
}

/// Whether `folder` is on a filesystem this kernel keeps itself, on a disk or in memory, whose
/// file locks it keeps for every process. An unknown filesystem is not trusted.
#[cfg(any(target_os = "linux", target_os = "android"))]
#[allow(unsafe_code)]
pub fn keeps_locks(folder: &Path) -> bool {
    let Ok(cpath) = CString::new(folder.as_os_str().as_bytes()) else {
        return false;
    };
    let mut st = std::mem::MaybeUninit::<libc::statfs>::zeroed();
    // SAFETY: `cpath` is NUL-terminated and `st` is a valid out-pointer for one `statfs`.
    if unsafe { libc::statfs(cpath.as_ptr(), st.as_mut_ptr()) } != 0 {
        return false;
    }
    // SAFETY: `statfs` succeeded and filled `st`.
    let st = unsafe { st.assume_init() };
    // A filesystem's magic number is 32 bits, whatever the width of the field that holds it.
    #[allow(clippy::unnecessary_cast)]
    let magic = (st.f_type as u64) & 0xffff_ffff;
    linux_fs_keeps_locks(magic)
}

/// Whether the Linux filesystem with magic number `magic` keeps file locks in this kernel for
/// every process. Each listed here is on a local disk or in memory and leaves `flock` to the
/// kernel's own lock table, so a lock one process holds is seen held by every other process
/// under the same kernel. Overlay is listed because what a program writes lands in its upper
/// layer, which must be a local filesystem, and its locks are kept on the overlay's own files by
/// this kernel. A filesystem that keeps its own locks, such as NFS, SMB, Ceph, 9P, or FUSE, is
/// left out, as is every one not known.
#[cfg(any(test, target_os = "linux", target_os = "android"))]
fn linux_fs_keeps_locks(magic: u64) -> bool {
    const TMPFS: u64 = 0x0102_1994;
    const RAMFS: u64 = 0x8584_58f6;
    const EXT2_3_4: u64 = 0xef53;
    const XFS: u64 = 0x5846_5342;
    const BTRFS: u64 = 0x9123_683e;
    const F2FS: u64 = 0xf2f5_2010;
    const ZFS: u64 = 0x2fc1_2fc1;
    const OVERLAY: u64 = 0x794c_7630;
    matches!(
        magic,
        TMPFS | RAMFS | EXT2_3_4 | XFS | BTRFS | F2FS | ZFS | OVERLAY
    )
}

/// Whether `folder` is on a filesystem this kernel keeps itself, on a disk, whose file locks it
/// keeps for every process. An unknown filesystem is not trusted.
#[cfg(target_vendor = "apple")]
#[allow(unsafe_code)]
pub fn keeps_locks(folder: &Path) -> bool {
    let Ok(cpath) = CString::new(folder.as_os_str().as_bytes()) else {
        return false;
    };
    let mut st = std::mem::MaybeUninit::<libc::statfs>::zeroed();
    // SAFETY: `cpath` is NUL-terminated and `st` is a valid out-pointer for one `statfs`.
    if unsafe { libc::statfs(cpath.as_ptr(), st.as_mut_ptr()) } != 0 {
        return false;
    }
    // SAFETY: `statfs` succeeded and filled `st`.
    let st = unsafe { st.assume_init() };
    let name: Vec<u8> = st
        .f_fstypename
        .iter()
        .take_while(|&&c| c != 0)
        .map(|&c| c as u8)
        .collect();
    let local = st.f_flags & (libc::MNT_LOCAL as u32) != 0;
    apple_fs_keeps_locks(local, &String::from_utf8_lossy(&name))
}

/// Whether a macOS filesystem of type `name`, `local` or not, keeps file locks in this kernel for
/// every process. A local mark alone is not enough, since a filesystem served by a program may
/// claim it, so only APFS and HFS+ are trusted.
#[cfg(any(test, target_vendor = "apple"))]
fn apple_fs_keeps_locks(local: bool, name: &str) -> bool {
    local && matches!(name, "apfs" | "hfs")
}

/// No filesystem is known here to keep its locks, so none is trusted.
#[cfg(not(any(target_os = "linux", target_os = "android", target_vendor = "apple")))]
pub fn keeps_locks(folder: &Path) -> bool {
    let _ = folder;
    false
}

/// This boot of this kernel, which keeps the locks of every process under it.
#[cfg(any(target_os = "linux", target_os = "android"))]
pub fn boot_id() -> io::Result<Option<String>> {
    static ID: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    if let Some(id) = ID.get() {
        return Ok(Some(id.clone()));
    }
    let text = match std::fs::read_to_string("/proc/sys/kernel/random/boot_id") {
        Err(e) if super::is_out_of_files(&e) => return Err(e),
        read => read.unwrap_or_default(),
    };
    let id = text.trim();
    Ok((!id.is_empty()).then(|| ID.get_or_init(|| id.to_string()).clone()))
}

/// This boot of this kernel, which keeps the locks of every process under it.
#[cfg(target_vendor = "apple")]
pub fn boot_id() -> io::Result<Option<String>> {
    Ok(boot_session())
}

#[cfg(target_vendor = "apple")]
#[allow(unsafe_code)]
fn boot_session() -> Option<String> {
    let mut buf = [0u8; 128];
    let mut len = buf.len();
    // SAFETY: the name is NUL-terminated, and `buf` and `len` describe a writable buffer that
    // `sysctlbyname` fills up to `len` bytes and whose filled length it writes back to `len`.
    let rc = unsafe {
        libc::sysctlbyname(
            c"kern.bootsessionuuid".as_ptr(),
            buf.as_mut_ptr().cast(),
            &mut len,
            std::ptr::null_mut(),
            0,
        )
    };
    if rc != 0 {
        return None;
    }
    let text = std::str::from_utf8(buf.get(..len)?).ok()?;
    let id = text.trim_end_matches('\0').trim();
    (!id.is_empty()).then(|| id.to_string())
}

/// No boot of the kernel is known here, so no lock is trusted.
#[cfg(not(any(target_os = "linux", target_os = "android", target_vendor = "apple")))]
pub fn boot_id() -> io::Result<Option<String>> {
    Ok(None)
}

/// Make the folders `missing` names, one inside the next, in the folder `existing`, which must
/// still be the folder `existing_id` names. Each is made and then opened relative to the one
/// before it, never through a link, so what is made is made where the walk saw. An entry already
/// there is taken only if it is a folder of this user's alone, as another call of this user's
/// would have made it: anything else, put there by anyone, is refused. Returns the identity of
/// the last folder.
#[allow(unsafe_code)]
pub fn make_private_dirs(
    existing: &Path,
    existing_id: FileIdentity,
    missing: &[String],
) -> io::Result<FileIdentity> {
    let mut dir = open_dir_nofollow(existing)?;
    let mut id = fd_identity(&fstat_fd(dir.as_raw_fd())?);
    if id != existing_id {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!("'{}' changed after it was checked", existing.display()),
        ));
    }
    for part in missing {
        let name = c_name(part)?;
        // SAFETY: `dir` is an open folder and `name` is NUL-terminated.
        if unsafe { libc::mkdirat(dir.as_raw_fd(), name.as_ptr(), 0o700) } != 0 {
            let e = io::Error::last_os_error();
            if e.kind() != io::ErrorKind::AlreadyExists {
                return Err(e);
            }
        }
        let refused = || {
            io::Error::new(
                io::ErrorKind::PermissionDenied,
                format!("'{part}' is there and is not a folder of this user's alone"),
            )
        };
        let next = open_at(
            dir.as_raw_fd(),
            &name,
            posix_open_flags(PosixOpenKind::DirNoFollow),
        )
        .map_err(|_| refused())?;
        let st = fstat_fd(next.as_raw_fd())?;
        if !is_dir_stat(&st) || st.st_uid != current_euid() || (st.st_mode & 0o077) != 0 {
            return Err(refused());
        }
        id = fd_identity(&st);
        dir = next;
    }
    Ok(id)
}

#[allow(clippy::unnecessary_cast)]
fn fd_identity(st: &libc::stat) -> FileIdentity {
    FileIdentity {
        device: st.st_dev as u64,
        inode: st.st_ino as u64,
    }
}

/// A folder of this user's alone, held open by descriptor from the moment it is checked, so that
/// every step taken in it is taken in the folder that was checked, whatever its path comes to
/// name in the meantime.
pub struct OwnPrivateDir {
    fd: OwnedFd,
}

impl OwnPrivateDir {
    /// Open the folder at `path`, which must be a real folder, not a link, owned by this user,
    /// that no one else may open.
    pub fn open(path: &Path) -> io::Result<Self> {
        let fd = open_dir_nofollow(path)?;
        let st = fstat_fd(fd.as_raw_fd())?;
        let is_dir = (st.st_mode & libc::S_IFMT) == libc::S_IFDIR;
        if !is_dir || st.st_uid != current_euid() || (st.st_mode & 0o777) != 0o700 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "not a folder of this user's alone",
            ));
        }
        Ok(Self { fd })
    }

    /// Open the lock file `name` in the folder to read: a plain file of this user's alone, with
    /// one name, not a link. A FIFO in its place is refused, not waited on.
    pub fn open_lock(&self, name: &str) -> io::Result<File> {
        openat_verified_regular_file(&self.fd, name, false, false)
    }

    /// Remove the file `name` in the folder.
    pub fn remove_file(&self, name: &str) -> io::Result<()> {
        unlink_at(self.fd.as_raw_fd(), &c_name(name)?, 0)
    }

    /// Remove the folder `name` in the folder, and all it holds. A link is removed, never
    /// followed. A filesystem mounted inside is never entered, and the removal stops there. A
    /// folder of this user's that does not let its owner list, enter, or change it is first given
    /// those rights back. Nothing there is in use, so the work is done one folder at a time with
    /// one descriptor open, going back up by `..` and checking each step's identity. An absent
    /// `name` is not an error. On an error what is left stays.
    pub fn remove_tree(&self, name: &str) -> io::Result<()> {
        self.remove_tree_on(name, None)
    }

    /// [`Self::remove_tree`], with the device the held folder is taken to be on given by a test.
    fn remove_tree_on(&self, name: &str, device: Option<u64>) -> io::Result<()> {
        // A folder on another device is a filesystem mounted inside the tree. Its files are not
        // the tree's to remove, so the removal stops there and the tree is left.
        let device = match device {
            Some(device) => device,
            None => stat_id(&fstat_fd(self.fd.as_raw_fd())?).0,
        };
        let on_this_device = |st: &libc::stat| {
            if stat_id(st).0 == device {
                Ok(())
            } else {
                Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "a filesystem is mounted inside the folder",
                ))
            }
        };
        let top = c_name(name)?;
        let st = match stat_at(self.fd.as_raw_fd(), &top) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
            other => other?,
        };
        if !is_dir_stat(&st) {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "not a folder",
            ));
        }
        on_this_device(&st)?;
        /// A folder on the way down: who it is, its name in its parent, and the folders in it
        /// still to remove.
        struct Level {
            id: (u64, u64),
            name: CString,
            folders: Vec<CString>,
        }
        let mut current = open_subdir(self.fd.as_raw_fd(), &top, &st)?;
        let mut stack = vec![Level {
            id: stat_id(&st),
            name: top,
            folders: clear_files(&current)?,
        }];
        loop {
            let level = stack.last_mut().expect("a level");
            if let Some(child) = level.folders.pop() {
                let st = match stat_at(current.as_raw_fd(), &child) {
                    Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                    other => other?,
                };
                if !is_dir_stat(&st) {
                    unlink_at(current.as_raw_fd(), &child, 0)?;
                    continue;
                }
                on_this_device(&st)?;
                let next = open_subdir(current.as_raw_fd(), &child, &st)?;
                let folders = clear_files(&next)?;
                current = next;
                stack.push(Level {
                    id: stat_id(&st),
                    name: child,
                    folders,
                });
                continue;
            }
            let done = stack.pop().expect("a level");
            let parent = match stack.last() {
                Some(up) => {
                    let parent = open_at(
                        current.as_raw_fd(),
                        c"..",
                        posix_open_flags(PosixOpenKind::ParentDir),
                    )?;
                    if stat_id(&fstat_fd(parent.as_raw_fd())?) != up.id {
                        return Err(io::Error::new(
                            io::ErrorKind::PermissionDenied,
                            "a folder was moved while it was being removed",
                        ));
                    }
                    parent
                }
                None => self.fd.try_clone()?,
            };
            unlink_at(parent.as_raw_fd(), &done.name, libc::AT_REMOVEDIR)?;
            if stack.is_empty() {
                return Ok(());
            }
            current = parent;
        }
    }
}

fn c_name(name: &str) -> io::Result<CString> {
    if name.is_empty() || name.contains('/') {
        return Err(io::Error::new(io::ErrorKind::InvalidInput, "not a name"));
    }
    CString::new(name).map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "not a name"))
}

fn is_dir_stat(st: &libc::stat) -> bool {
    (st.st_mode & libc::S_IFMT) == libc::S_IFDIR
}

#[allow(clippy::unnecessary_cast)]
fn stat_id(st: &libc::stat) -> (u64, u64) {
    (st.st_dev as u64, st.st_ino as u64)
}

#[allow(unsafe_code)]
fn stat_at(dir: i32, name: &CStr) -> io::Result<libc::stat> {
    let mut st = std::mem::MaybeUninit::<libc::stat>::uninit();
    // SAFETY: `dir` is an open folder, `name` is NUL-terminated, and `st` is a valid out-pointer.
    if unsafe {
        libc::fstatat(
            dir,
            name.as_ptr(),
            st.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `fstatat` succeeded, so `st` is initialized.
    Ok(unsafe { st.assume_init() })
}

#[allow(unsafe_code)]
fn open_at(dir: i32, name: &CStr, flags: i32) -> io::Result<OwnedFd> {
    // SAFETY: `dir` is an open folder and `name` is NUL-terminated.
    let fd = unsafe { libc::openat(dir, name.as_ptr(), flags) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `fd` is a newly opened descriptor owned by no one else.
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

#[allow(unsafe_code)]
fn unlink_at(dir: i32, name: &CStr, flags: i32) -> io::Result<()> {
    // SAFETY: `dir` is an open folder and `name` is NUL-terminated.
    if unsafe { libc::unlinkat(dir, name.as_ptr(), flags) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Open the folder `name` in `dir`, which `st` describes, without following a link, after giving
/// its owner back the right to list, enter, and change it when this user owns it and lacks one.
/// The folder opened must be the one `st` describes.
fn open_subdir(dir: i32, name: &CStr, st: &libc::stat) -> io::Result<OwnedFd> {
    if st.st_uid == current_euid() && (st.st_mode & 0o700) != 0o700 {
        give_owner_rights(dir, name, st)?;
    }
    let fd = open_at(dir, name, posix_open_flags(PosixOpenKind::DirNoFollow))?;
    if stat_id(&fstat_fd(fd.as_raw_fd())?) != stat_id(st) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "a folder changed while it was being removed",
        ));
    }
    Ok(fd)
}

/// Add the owner's read, write, and search rights to the folder `name` in `dir`, never through a
/// link: macOS changes a link itself when asked not to follow it.
#[cfg(target_vendor = "apple")]
#[allow(unsafe_code)]
fn give_owner_rights(dir: i32, name: &CStr, st: &libc::stat) -> io::Result<()> {
    let mode = (st.st_mode & 0o7777) | 0o700;
    // SAFETY: `dir` is an open folder and `name` is NUL-terminated.
    if unsafe { libc::fchmodat(dir, name.as_ptr(), mode, libc::AT_SYMLINK_NOFOLLOW) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Add the owner's read, write, and search rights to the folder `name` in `dir`, never through a
/// link. Linux will not change a mode through a descriptor opened without following, so the
/// folder is opened as a path alone, checked, and changed through its entry in `/proc`, which
/// names that very folder.
#[cfg(any(target_os = "linux", target_os = "android"))]
fn give_owner_rights(dir: i32, name: &CStr, st: &libc::stat) -> io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let held = open_at(dir, name, posix_open_flags(PosixOpenKind::DirPathNoFollow))?;
    if stat_id(&fstat_fd(held.as_raw_fd())?) != stat_id(st) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "a folder changed while it was being removed",
        ));
    }
    let mode = (st.st_mode & 0o7777) | 0o700;
    std::fs::set_permissions(
        format!("/proc/self/fd/{}", held.as_raw_fd()),
        std::fs::Permissions::from_mode(mode),
    )
}

/// No way is known here to change a mode without following a link, so the folder is left.
#[cfg(not(any(target_os = "linux", target_os = "android", target_vendor = "apple")))]
fn give_owner_rights(dir: i32, name: &CStr, st: &libc::stat) -> io::Result<()> {
    let _ = (dir, name, st);
    Err(io::Error::from(io::ErrorKind::PermissionDenied))
}

/// Remove every entry of the folder `dir` that is not a folder, and return the names of those
/// that are.
#[allow(unsafe_code)]
fn clear_files(dir: &OwnedFd) -> io::Result<Vec<CString>> {
    let listed = dir.try_clone()?;
    let raw = listed.into_raw_fd();
    // SAFETY: `raw` is an open folder descriptor whose ownership passes to the stream.
    let stream = unsafe { libc::fdopendir(raw) };
    if stream.is_null() {
        let e = io::Error::last_os_error();
        // SAFETY: `fdopendir` failed, so `raw` is still ours to close.
        unsafe { libc::close(raw) };
        return Err(e);
    }
    let mut names = Vec::new();
    loop {
        // SAFETY: `stream` is an open directory stream.
        let entry = unsafe { libc::readdir(stream) };
        if entry.is_null() {
            break;
        }
        // SAFETY: `entry` points at a valid entry whose name is NUL-terminated, until the next
        // `readdir` on the stream.
        let name = unsafe { CStr::from_ptr((*entry).d_name.as_ptr()) };
        if name != c"." && name != c".." {
            names.push(name.to_owned());
        }
    }
    // SAFETY: `stream` is open, and closing it closes `raw`.
    unsafe { libc::closedir(stream) };
    let mut folders = Vec::new();
    for name in names {
        let st = match stat_at(dir.as_raw_fd(), &name) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            other => other?,
        };
        if is_dir_stat(&st) {
            folders.push(name);
        } else {
            unlink_at(dir.as_raw_fd(), &name, 0)?;
        }
    }
    Ok(folders)
}

#[cfg(test)]
mod keeps_locks_tests {
    use super::{apple_fs_keeps_locks, linux_fs_keeps_locks};

    #[test]
    fn only_local_filesystems_known_to_keep_locks_are_trusted() {
        for magic in [
            0x0102_1994,
            0x8584_58f6,
            0xef53,
            0x5846_5342,
            0x9123_683e,
            0xf2f5_2010,
            0x2fc1_2fc1,
            0x794c_7630,
        ] {
            assert!(linux_fs_keeps_locks(magic), "{magic:#x}");
        }
        // NFS, SMB, CIFS, SMB2, FUSE, 9P, Ceph, AFS, Lustre, proc, and one never seen.
        for magic in [
            0x6969,
            0x517b,
            0xff53_4d42,
            0xfe53_4d42,
            0x6573_5546,
            0x0102_1997,
            0x00c3_6400,
            0x5346_414f,
            0x0bd0_0bd0,
            0x9fa0,
            0x1234_5678,
        ] {
            assert!(!linux_fs_keeps_locks(magic), "{magic:#x}");
        }
        assert!(apple_fs_keeps_locks(true, "apfs"));
        assert!(apple_fs_keeps_locks(true, "hfs"));
        assert!(!apple_fs_keeps_locks(false, "apfs"));
        for name in [
            "nfs", "smbfs", "macfuse", "osxfuse", "webdav", "msdos", "autofs", "",
        ] {
            assert!(!apple_fs_keeps_locks(true, name), "{name}");
        }
    }
}

#[cfg(test)]
mod own_private_dir_tests {
    use super::OwnPrivateDir;
    use std::os::unix::fs::PermissionsExt;

    #[allow(unsafe_code)]
    fn fifo(path: &std::path::Path) {
        let c = std::ffi::CString::new(path.as_os_str().as_encoded_bytes()).expect("a path");
        // SAFETY: `c` is NUL-terminated.
        assert_eq!(unsafe { libc::mkfifo(c.as_ptr(), 0o600) }, 0);
    }

    #[test]
    fn a_lock_that_is_a_fifo_or_a_link_is_refused_without_waiting_on_it() {
        let base = tempfile::tempdir().expect("a folder");
        let folder = base.path().join("held");
        std::fs::create_dir(&folder).expect("a folder");
        std::fs::set_permissions(&folder, std::fs::Permissions::from_mode(0o700)).expect("set");
        let held = OwnPrivateDir::open(&folder).expect("held");
        fifo(&folder.join("lock"));
        assert!(held.open_lock("lock").is_err());
        std::fs::write(base.path().join("real"), b"mark").expect("a file");
        std::os::unix::fs::symlink(base.path().join("real"), folder.join("link")).expect("a link");
        assert!(held.open_lock("link").is_err());
    }

    #[test]
    fn a_removal_never_enters_a_folder_on_another_device() {
        let base = tempfile::tempdir().expect("a folder");
        let folder = base.path().join("held");
        std::fs::create_dir_all(folder.join("root").join("mounted")).expect("a folder");
        std::fs::set_permissions(&folder, std::fs::Permissions::from_mode(0o700)).expect("set");
        std::fs::write(folder.join("root").join("mounted").join("kept"), b"kept").expect("a file");
        let held = OwnPrivateDir::open(&folder).expect("held");
        // Taking the tree to be on another device makes every folder in it look like a mount.
        assert!(held.remove_tree_on("root", Some(u64::MAX)).is_err());
        let kept = folder.join("root").join("mounted").join("kept");
        assert_eq!(std::fs::read(kept).expect("kept"), b"kept");
        held.remove_tree("root").expect("removed");
        assert!(!folder.join("root").exists());
    }

    #[test]
    fn a_held_folder_keeps_its_identity_when_its_path_is_pointed_elsewhere() {
        let base = tempfile::tempdir().expect("a folder");
        let folder = base.path().join("held");
        let other = base.path().join("other");
        for f in [&folder, &other] {
            std::fs::create_dir_all(f.join("root")).expect("a folder");
            std::fs::set_permissions(f, std::fs::Permissions::from_mode(0o700)).expect("set");
        }
        std::fs::write(other.join("root").join("kept"), b"kept").expect("a file");
        let held = OwnPrivateDir::open(&folder).expect("held");
        // The path is now a link to another folder; the held folder is still the one removed in.
        std::fs::rename(&folder, base.path().join("moved")).expect("moved");
        std::os::unix::fs::symlink(&other, &folder).expect("a link");
        held.remove_tree("root").expect("removed");
        assert!(!base.path().join("moved").join("root").exists());
        assert_eq!(
            std::fs::read(other.join("root").join("kept")).expect("kept"),
            b"kept"
        );
        // A folder that is a link, or open to others, is not held.
        assert!(OwnPrivateDir::open(&folder).is_err());
        std::fs::set_permissions(&other, std::fs::Permissions::from_mode(0o755)).expect("set");
        assert!(OwnPrivateDir::open(&other).is_err());
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PosixOpenKind {
    DirNoFollow,
    ParentDir,
    VerifiedRegularRead,
    AtomicCreate,
    ReadOnlyFile,
    #[cfg(any(target_os = "linux", target_os = "android"))]
    DirPathNoFollow,
}

/// Flags for POSIX opens of host files and folders. Every open sets `O_NOCTTY` and `O_CLOEXEC`
/// so opening a caller-supplied path can never make a terminal device the controlling terminal or
/// leak a descriptor across `exec`.
fn posix_open_flags(kind: PosixOpenKind) -> libc::c_int {
    let base = libc::O_NOCTTY | libc::O_CLOEXEC;
    match kind {
        PosixOpenKind::DirNoFollow => base | libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW,
        PosixOpenKind::ParentDir => base | libc::O_RDONLY | libc::O_DIRECTORY,
        PosixOpenKind::VerifiedRegularRead => {
            base | libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK
        }
        PosixOpenKind::AtomicCreate => base | libc::O_NOFOLLOW,
        PosixOpenKind::ReadOnlyFile => base,
        #[cfg(any(target_os = "linux", target_os = "android"))]
        PosixOpenKind::DirPathNoFollow => {
            base | libc::O_PATH | libc::O_DIRECTORY | libc::O_NOFOLLOW
        }
    }
}

pub(crate) fn create_open_flags() -> libc::c_int {
    posix_open_flags(PosixOpenKind::AtomicCreate)
}

pub fn open_readonly_file(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(posix_open_flags(PosixOpenKind::ReadOnlyFile))
        .open(path)
}

#[cfg(test)]
mod posix_open_flags_tests {
    use super::{PosixOpenKind, create_open_flags, posix_open_flags};

    #[test]
    fn every_posix_open_kind_sets_o_noctty_and_o_cloexec() {
        let base = libc::O_NOCTTY | libc::O_CLOEXEC;
        let dir_nofollow = base | libc::O_DIRECTORY | libc::O_NOFOLLOW;
        assert_eq!(
            posix_open_flags(PosixOpenKind::DirNoFollow) & dir_nofollow,
            dir_nofollow
        );

        let parent_dir = base | libc::O_DIRECTORY;
        assert_eq!(
            posix_open_flags(PosixOpenKind::ParentDir) & parent_dir,
            parent_dir
        );
        assert_eq!(
            posix_open_flags(PosixOpenKind::ParentDir) & libc::O_NOFOLLOW,
            0
        );

        let verified_read = base | libc::O_NOFOLLOW | libc::O_NONBLOCK;
        assert_eq!(
            posix_open_flags(PosixOpenKind::VerifiedRegularRead) & verified_read,
            verified_read
        );

        let atomic_create = base | libc::O_NOFOLLOW;
        assert_eq!(
            posix_open_flags(PosixOpenKind::AtomicCreate) & atomic_create,
            atomic_create
        );
        assert_eq!(create_open_flags() & atomic_create, atomic_create);

        assert_eq!(posix_open_flags(PosixOpenKind::ReadOnlyFile) & base, base);

        #[cfg(any(target_os = "linux", target_os = "android"))]
        {
            let dir_path = base | libc::O_PATH | libc::O_DIRECTORY | libc::O_NOFOLLOW;
            assert_eq!(
                posix_open_flags(PosixOpenKind::DirPathNoFollow) & dir_path,
                dir_path
            );
        }
    }
}

#[cfg(test)]
mod cache_way_tests {
    use super::{verify_existing_cache_dir, verify_or_create_cache_dir};
    use std::ffi::OsStr;
    use std::io::ErrorKind;
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::{PermissionsExt, symlink};
    use std::path::{Path, PathBuf};

    fn folder(path: PathBuf, mode: u32) -> PathBuf {
        std::fs::create_dir(&path).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(mode)).unwrap();
        path
    }

    /// The refusal of `cache`, which must be one, both to read it and to write it.
    fn refusal(cache: &Path) -> String {
        let read = verify_existing_cache_dir(cache, false).unwrap_err();
        let write = verify_or_create_cache_dir(cache, false).unwrap_err();
        assert_eq!(read.kind(), ErrorKind::PermissionDenied, "{read}");
        assert_eq!(read.to_string(), write.to_string());
        read.to_string()
    }

    /// Whoever may change the folder a link is in may point the link at another folder, and so
    /// choose the cache. The way to the link is checked as the way to the cache is.
    #[test]
    fn a_link_others_can_change_does_not_lead_to_a_cache() {
        let base = tempfile::tempdir().unwrap();
        let cache = folder(base.path().join("cache"), 0o700);
        let open = folder(base.path().join("open"), 0o777);
        symlink(&cache, open.join("link")).unwrap();
        let said = refusal(&open.join("link"));
        assert!(
            said.contains("open' is writable by group or others"),
            "{said}"
        );

        // Nor does a link that is safe itself and leads through one that is not.
        symlink(open.join("link"), base.path().join("first")).unwrap();
        let said = refusal(&base.path().join("first"));
        assert!(
            said.contains("open' is writable by group or others"),
            "{said}"
        );

        // Nothing is made past such a link.
        let made = verify_or_create_cache_dir(&open.join("link/new/cache"), false);
        assert_eq!(made.unwrap_err().kind(), ErrorKind::PermissionDenied);
        assert_eq!(std::fs::read_dir(&cache).unwrap().count(), 0);
    }

    #[test]
    fn a_link_only_its_owner_can_change_leads_to_the_cache() {
        let base = tempfile::tempdir().unwrap();
        let real = base.path().canonicalize().unwrap();
        let cache = folder(real.join("cache"), 0o700);
        let mine = folder(real.join("mine"), 0o755);
        symlink("../cache", mine.join("link")).unwrap();
        // Others may add to a folder with the sticky bit, but may not change what is not theirs.
        let shared = folder(real.join("shared"), 0o1777);
        symlink("../mine/link", shared.join("link")).unwrap();
        for way in [
            mine.join("link"),
            shared.join("link"),
            mine.join("../cache"),
        ] {
            assert_eq!(verify_existing_cache_dir(&way, false).unwrap(), cache);
            assert_eq!(verify_or_create_cache_dir(&way, false).unwrap(), cache);
        }
        let new = verify_or_create_cache_dir(&shared.join("link/a/b"), false).unwrap();
        assert_eq!(new, cache.join("a/b"));
    }

    /// In a folder every user may add to, a link another user made is not followed. Only root can
    /// give a link to another user, so only root can check this.
    #[test]
    fn a_link_another_user_made_does_not_lead_to_a_cache() {
        if super::current_euid() != 0 {
            return;
        }
        let base = tempfile::tempdir().unwrap();
        let cache = folder(base.path().join("cache"), 0o700);
        let shared = folder(base.path().join("shared"), 0o1777);
        let link = shared.join("link");
        symlink(&cache, &link).unwrap();
        std::os::unix::fs::lchown(&link, Some(1234), None).unwrap();
        let said = refusal(&link);
        assert!(said.contains("was made by another user"), "{said}");
    }

    #[test]
    fn a_way_that_is_missing_or_goes_round_is_an_error_and_any_name_serves() {
        let base = tempfile::tempdir().unwrap();
        let real = base.path().canonicalize().unwrap();
        let missing = verify_existing_cache_dir(&real.join("none/cache"), false);
        assert_eq!(missing.unwrap_err().kind(), ErrorKind::NotFound);
        symlink("round", real.join("round")).unwrap();
        assert!(verify_existing_cache_dir(&real.join("round"), false).is_err());
        assert!(verify_or_create_cache_dir(&real.join("none/../../cache"), false).is_err());
        // macOS keeps no name that is not UTF-8.
        #[cfg(target_os = "linux")]
        {
            let odd = real.join(OsStr::from_bytes(b"caf\xe9")).join("cache");
            assert_eq!(verify_or_create_cache_dir(&odd, false).unwrap(), odd);
            assert_eq!(verify_existing_cache_dir(&odd, false).unwrap(), odd);
        }
        let _ = OsStr::from_bytes;
    }

    /// An access list that lets another user write a folder shows in the folder's mode: the
    /// group's bits hold the most the list gives anyone but the owner and the rest. So the check
    /// of the mode counts the list, for the folders above the cache too.
    #[cfg(target_os = "linux")]
    #[test]
    #[allow(unsafe_code)]
    fn a_folder_above_the_cache_whose_access_list_lets_another_user_write_is_refused() {
        let base = tempfile::tempdir().unwrap();
        let above = folder(base.path().join("above"), 0o755);
        let cache = folder(above.join("cache"), 0o700);
        verify_existing_cache_dir(&cache, false).unwrap();
        // The owner all, user 1234 all, the group and the rest to read, and no more than all.
        let mut list = 2u32.to_le_bytes().to_vec();
        for (tag, rights, id) in [
            (0x01u16, 7u16, u32::MAX),
            (0x02, 7, 1234),
            (0x04, 5, u32::MAX),
            (0x10, 7, u32::MAX),
            (0x20, 5, u32::MAX),
        ] {
            list.extend(tag.to_le_bytes());
            list.extend(rights.to_le_bytes());
            list.extend(id.to_le_bytes());
        }
        let path = std::ffi::CString::new(above.as_os_str().as_bytes()).unwrap();
        // SAFETY: both names are NUL-terminated, and `list` is readable for the length given.
        let set = unsafe {
            libc::setxattr(
                path.as_ptr(),
                c"system.posix_acl_access".as_ptr(),
                list.as_ptr().cast(),
                list.len(),
                0,
            )
        };
        if set != 0 {
            let e = std::io::Error::last_os_error();
            assert_eq!(e.raw_os_error(), Some(libc::EOPNOTSUPP), "{e}");
            return;
        }
        let said = refusal(&cache);
        assert!(
            said.contains("above' is writable by group or others"),
            "{said}"
        );
    }
}

#[cfg(all(test, target_os = "linux"))]
mod memory_file_tests {
    use super::{SealedMemory, lay_file_over, sealed_memory_file};
    use std::fs::{File, OpenOptions};
    use std::io::Write;
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::{FileExt, MetadataExt};

    /// Whole pages on any system the tests run on.
    const LEN: usize = 4 * 65536;

    /// Call `f` with pages of 9s made for it alone and given back whole.
    #[allow(unsafe_code)]
    fn with_pages(f: impl FnOnce(&mut [u8])) {
        // SAFETY: a new mapping at an address the system chooses, unmapped below once `f` and its
        // borrow of the pages are over.
        unsafe {
            let at = libc::mmap(
                std::ptr::null_mut(),
                LEN,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            assert_ne!(at, libc::MAP_FAILED);
            let pages = std::slice::from_raw_parts_mut(at.cast::<u8>(), LEN);
            pages.fill(9);
            f(pages);
            assert_eq!(libc::munmap(at, LEN), 0);
        }
    }

    #[allow(unsafe_code)]
    fn lay(pages: &mut [u8], file: &File) -> bool {
        // SAFETY: the pages are `with_pages`'s, made for one test and unmapped whole.
        unsafe { lay_file_over(pages, file) }.unwrap()
    }

    fn bytes() -> Vec<u8> {
        let mut bytes = vec![0; LEN];
        bytes[1] = 1;
        bytes[LEN - 1] = 2;
        bytes
    }

    #[test]
    fn a_memory_file_holds_its_bytes_and_takes_no_change() {
        let bytes = bytes();
        let mut file = sealed_memory_file(&bytes).unwrap();
        let mut read = vec![7; LEN];
        file.read_exact_at(&mut read, 0).unwrap();
        assert!(read == bytes);
        assert!(file.write_all(b"x").is_err());
        assert!(file.set_len(0).is_err());
        assert!(file.set_len(2 * LEN as u64).is_err());
    }

    #[test]
    fn sealed_memory_reads_as_its_bytes_and_takes_its_mapping_with_it() {
        let bytes = bytes();
        let sealed = SealedMemory::of(&bytes).unwrap();
        assert!(*sealed == *bytes);
        // The file stays open here, so no other file gets its number.
        let file = sealed.file().try_clone().unwrap();
        let number = format!(" {} ", file.metadata().unwrap().ino());
        let mapped = || {
            let maps = std::fs::read_to_string("/proc/self/maps").unwrap();
            maps.lines().filter(|line| line.contains(&number)).count()
        };
        assert_eq!(mapped(), 1);
        drop(sealed);
        assert_eq!(mapped(), 0);
    }

    #[test]
    #[allow(unsafe_code)]
    fn a_program_started_here_does_not_get_a_memory_file() {
        let file = sealed_memory_file(&bytes()).unwrap();
        // SAFETY: the call reads the flags of a file that is open.
        let flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFD) };
        assert_eq!(flags & libc::FD_CLOEXEC, libc::FD_CLOEXEC);
    }

    /// The system maps whole pages, so a range that starts or ends inside one is copied into.
    #[test]
    fn a_range_that_is_not_whole_pages_is_left_alone() {
        let whole = LEN - 65536;
        let [of_pages, of_more] =
            [whole, whole + 8].map(|n| sealed_memory_file(&bytes()[..n]).unwrap());
        with_pages(|pages| {
            assert!(!lay(&mut pages[8..whole + 8], &of_pages));
            assert!(!lay(&mut pages[..whole + 8], &of_more));
            assert!(pages.iter().all(|b| *b == 9));
        });
    }

    #[test]
    fn a_write_to_a_laid_page_reaches_neither_the_file_nor_another_mapping() {
        let bytes = bytes();
        let file = sealed_memory_file(&bytes).unwrap();
        with_pages(|one| {
            with_pages(|other| {
                assert!(lay(one, &file) && lay(other, &file));
                assert!(*one == bytes && *other == bytes);
                one.fill(8);
                assert!(*other == bytes);
            });
        });
        with_pages(|later| {
            assert!(lay(later, &file));
            assert!(*later == bytes);
        });
    }

    /// A file the system will not map, and one of another length, leave pages that can be used.
    #[test]
    fn a_file_that_cannot_be_laid_leaves_pages_to_copy_into() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("f");
        // A mapping reads its file, and this one is open only to be written.
        let unread = File::create(&path).unwrap();
        unread.set_len(LEN as u64).unwrap();
        let short = sealed_memory_file(&bytes()[..LEN / 2]).unwrap();
        for file in [unread, short] {
            with_pages(|pages| {
                assert!(!lay(pages, &file));
                assert!(pages.iter().all(|b| *b == 9) || pages.iter().all(|b| *b == 0));
                pages.fill(3);
                assert!(pages.iter().all(|b| *b == 3));
            });
        }
        // The same file, open to be read, is laid.
        let read = OpenOptions::new().read(true).open(&path).unwrap();
        with_pages(|pages| assert!(lay(pages, &read)));
    }
}

#[cfg(all(test, target_os = "linux"))]
#[allow(unsafe_code)]
mod stack_tests {
    use super::*;
    use wasmtime::StackCreator;

    const SIZE: usize = 1 << 20;
    const KEPT: usize = 64 << 10;

    fn stacks() -> UsedAgainStacks {
        UsedAgainStacks {
            waiting: WaitingStacks::default(),
            kept: KEPT,
        }
    }

    #[test]
    fn a_stack_is_given_again_with_nothing_the_last_program_left_on_it() {
        let stacks = stacks();
        let first = stacks.new_stack(SIZE, true).unwrap();
        let range = first.range();
        assert!(range.len() >= SIZE);
        assert_eq!(first.top() as usize, range.end);
        assert_eq!(first.guard_range().end as usize, range.start);
        assert!(!first.guard_range().is_empty());
        // SAFETY: the range is a stack that only this test holds.
        unsafe { std::ptr::write_bytes(range.start as *mut u8, 0xa5, range.len()) };
        drop(first);

        let again = stacks.new_stack(SIZE, true).unwrap();
        assert_eq!(again.range(), range, "the stack is not used again");
        // SAFETY: as above, and the system or `clear` has written every byte of it.
        let bytes = unsafe { std::slice::from_raw_parts(range.start as *const u8, range.len()) };
        assert!(bytes.iter().all(|b| *b == 0));
    }

    #[test]
    fn two_programs_at_once_have_two_stacks_and_few_wait_to_be_used_again() {
        let stacks = stacks();
        let lent: Vec<_> = (0..MOST_WAITING_STACKS + 8)
            .map(|_| stacks.new_stack(SIZE, true).unwrap())
            .collect();
        let mut places: Vec<_> = lent.iter().map(|stack| stack.range().start).collect();
        places.sort_unstable();
        places.dedup();
        assert_eq!(places.len(), lent.len());
        drop(lent);
        assert_eq!(stacks.waiting.lock().unwrap().len(), MOST_WAITING_STACKS);
    }
}

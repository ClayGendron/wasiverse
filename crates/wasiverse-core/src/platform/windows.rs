//! Windows platform implementation isolating Win32 FFI for file identity, reparse-point checks,
//! `FILE_SHARE_READ` cache verification, and atomic temp-file publish.

use crate::platform::{FileIdentity, WalkedPath};
use std::ffi::OsString;
use std::fs::{File, OpenOptions};
use std::io::{self, Write};
use std::os::windows::ffi::{OsStrExt, OsStringExt};
use std::os::windows::fs::MetadataExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::{Component, Path, PathBuf};
use windows_sys::Win32::Foundation::{
    CloseHandle, ERROR_SUCCESS, HANDLE, HLOCAL, INVALID_HANDLE_VALUE, LocalFree,
};
use windows_sys::Win32::Security::Authorization::{GetSecurityInfo, SE_FILE_OBJECT};
use windows_sys::Win32::Security::{
    ACCESS_ALLOWED_ACE, ACL, ACL_SIZE_INFORMATION, AclSizeInformation, CreateWellKnownSid,
    DACL_SECURITY_INFORMATION, EqualSid, GetAce, GetAclInformation, GetTokenInformation,
    OWNER_SECURITY_INFORMATION, PSECURITY_DESCRIPTOR, PSID, TOKEN_OWNER, TOKEN_QUERY, TOKEN_USER,
    TokenOwner, TokenUser, WELL_KNOWN_SID_TYPE, WinBuiltinAdministratorsSid,
    WinCreatorOwnerRightsSid, WinLocalSystemSid,
};
use windows_sys::Win32::Storage::FileSystem::{
    BY_HANDLE_FILE_INFORMATION, CreateFileW, DELETE, FILE_APPEND_DATA, FILE_ATTRIBUTE_DIRECTORY,
    FILE_ATTRIBUTE_REPARSE_POINT, FILE_BASIC_INFO, FILE_DELETE_CHILD, FILE_FLAG_BACKUP_SEMANTICS,
    FILE_FLAG_OPEN_REPARSE_POINT, FILE_GENERIC_EXECUTE, FILE_GENERIC_READ, FILE_LIST_DIRECTORY,
    FILE_NAME_NORMALIZED, FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
    FILE_WRITE_ATTRIBUTES, FILE_WRITE_DATA, FILE_WRITE_EA, FileBasicInfo, GetDriveTypeW,
    GetFileInformationByHandle, GetFileInformationByHandleEx, GetFinalPathNameByHandleW,
    GetVolumePathNameW, OPEN_EXISTING, READ_CONTROL, VOLUME_NAME_DOS, WRITE_DAC, WRITE_OWNER,
};
use windows_sys::Win32::System::Threading::{
    GetCurrentProcess, GetCurrentProcessId, OpenProcessToken,
};

const ACCESS_ALLOWED_ACE_TYPE_U8: u8 = 0x00;
const ACCESS_ALLOWED_CALLBACK_ACE_TYPE_U8: u8 = 0x09;
/// The types of an entry that denies: plain, for one kind of object, with a condition, and both.
const DENIED_ACE_TYPES: [u8; 4] = [0x01, 0x06, 0x0a, 0x0c];
const WIN_INHERIT_ONLY_ACE: u8 = 0x08;
const WIN_GENERIC_WRITE: u32 = 0x4000_0000;
const WIN_GENERIC_ALL: u32 = 0x1000_0000;
const WIN_UNTRUSTED_WRITE_MASK: u32 = FILE_WRITE_DATA
    | FILE_APPEND_DATA
    | FILE_WRITE_EA
    | FILE_WRITE_ATTRIBUTES
    | DELETE
    | FILE_DELETE_CHILD
    | WRITE_DAC
    | WRITE_OWNER
    | WIN_GENERIC_WRITE
    | WIN_GENERIC_ALL;

#[allow(unsafe_code)]
pub fn current_pid() -> u32 {
    // SAFETY: `GetCurrentProcessId` takes no parameters and never fails.
    unsafe { GetCurrentProcessId() }
}

pub fn default_cache_dir() -> Option<PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|base| PathBuf::from(base).join("wasiverse").join("cache"))
}

pub fn all_default_cache_dirs() -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    if let Some(base) = std::env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty()) {
        dirs.push(PathBuf::from(&base).join("wasiverse").join("cache"));
        dirs.push(PathBuf::from(&base).join("wasi_python").join("cache"));
    }
    if let Some(legacy) = std::env::var_os("WASI_PYTHON_CACHE").filter(|v| !v.is_empty()) {
        dirs.push(PathBuf::from(legacy));
    }
    dirs
}

pub fn default_artifacts_dir() -> Option<PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(|base| PathBuf::from(base).join("wasiverse").join("store"))
}

fn wide_null(path: &Path) -> Vec<u16> {
    path.as_os_str().encode_wide().chain(Some(0)).collect()
}

struct OwnedWinHandle(HANDLE);

impl Drop for OwnedWinHandle {
    #[allow(unsafe_code)]
    fn drop(&mut self) {
        if !self.0.is_null() && self.0 != INVALID_HANDLE_VALUE {
            // SAFETY: `self.0` is an exclusively owned valid Win32 handle.
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

struct OwnedLocalMem(HLOCAL);

impl Drop for OwnedLocalMem {
    #[allow(unsafe_code)]
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: `self.0` was allocated by `GetSecurityInfo` on the local heap.
            unsafe {
                LocalFree(self.0);
            }
        }
    }
}

#[allow(unsafe_code)]
fn query_token_info(class: i32) -> io::Result<Vec<u8>> {
    let mut token: HANDLE = std::ptr::null_mut();
    // SAFETY: `GetCurrentProcess()` returns a pseudo-handle; `token` receives an owned handle.
    let ok = unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    let token_guard = OwnedWinHandle(token);
    let mut needed: u32 = 0;
    // SAFETY: Querying required buffer size with null output pointer.
    unsafe {
        GetTokenInformation(token_guard.0, class, std::ptr::null_mut(), 0, &mut needed);
    }
    if needed == 0 {
        return Err(io::Error::last_os_error());
    }
    let mut buf = vec![0u8; needed as usize];
    // SAFETY: `buf` has `needed` writable bytes for `GetTokenInformation`.
    let ok2 = unsafe {
        GetTokenInformation(
            token_guard.0,
            class,
            buf.as_mut_ptr().cast(),
            needed,
            &mut needed,
        )
    };
    if ok2 == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(buf)
}

#[allow(unsafe_code)]
fn well_known_sid(kind: WELL_KNOWN_SID_TYPE) -> io::Result<Vec<u8>> {
    let mut size: u32 = 128;
    let mut buf = vec![0u8; size as usize];
    // SAFETY: `buf` holds `size` writable bytes for `CreateWellKnownSid`.
    let ok = unsafe {
        CreateWellKnownSid(
            kind,
            std::ptr::null_mut(),
            buf.as_mut_ptr().cast(),
            &mut size,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    buf.truncate(size as usize);
    Ok(buf)
}

/// Whether an access list's entry of type `ace_type` lets someone untrusted write. `trusted` says
/// whether the user that starts where a plain entry holds its user is a trusted one. An entry
/// that denies grants nothing, and one only to be inherited says nothing of this file. An entry
/// with a condition holds its user where a plain one does, and is taken to grant all it could.
/// Every other type holds something else there, so whom it lets write is not known, and it counts
/// as someone untrusted.
fn ace_lets_untrusted_write(
    ace_type: u8,
    flags: u8,
    mask: u32,
    trusted: impl FnOnce() -> bool,
) -> bool {
    if DENIED_ACE_TYPES.contains(&ace_type)
        || (flags & WIN_INHERIT_ONLY_ACE) != 0
        || (mask & WIN_UNTRUSTED_WRITE_MASK) == 0
    {
        return false;
    }
    let holds_a_user = matches!(
        ace_type,
        ACCESS_ALLOWED_ACE_TYPE_U8 | ACCESS_ALLOWED_CALLBACK_ACE_TYPE_U8
    );
    !(holds_a_user && trusted())
}

#[allow(unsafe_code)]
fn sid_matches_any(candidate: PSID, allowed: &[PSID]) -> bool {
    if candidate.is_null() {
        return false;
    }
    allowed.iter().any(|&sid| {
        !sid.is_null()
            // SAFETY: Both `candidate` and `sid` are valid SID pointers backed by live buffers.
            && unsafe { EqualSid(candidate, sid) } != 0
    })
}

/// Whether the file or folder `handle` names is owned by this process's user, or by the owner
/// its token gives what it makes, as an elevated process's folders are owned by the
/// administrators.
#[allow(unsafe_code)]
fn owned_by_this_user(handle: HANDLE) -> io::Result<bool> {
    let user_buf = query_token_info(TokenUser)?;
    let owner_buf = query_token_info(TokenOwner)?;
    if user_buf.len() < std::mem::size_of::<TOKEN_USER>()
        || owner_buf.len() < std::mem::size_of::<TOKEN_OWNER>()
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "short process token security buffer",
        ));
    }
    // SAFETY: Buffers were populated by `GetTokenInformation` for `TokenUser` / `TokenOwner`.
    let user_sid: PSID = unsafe { (*(user_buf.as_ptr().cast::<TOKEN_USER>())).User.Sid };
    // SAFETY: As above.
    let token_owner_sid: PSID = unsafe { (*(owner_buf.as_ptr().cast::<TOKEN_OWNER>())).Owner };
    let mut owner_sid: PSID = std::ptr::null_mut();
    let mut sd: PSECURITY_DESCRIPTOR = std::ptr::null_mut();
    // SAFETY: `handle` is an open handle with `READ_CONTROL`; `sd` is freed by `OwnedLocalMem`.
    let status = unsafe {
        GetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION,
            &mut owner_sid,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            &mut sd,
        )
    };
    let _sd_guard = OwnedLocalMem(sd);
    if status != ERROR_SUCCESS {
        return Err(io::Error::from_raw_os_error(status as i32));
    }
    Ok(sid_matches_any(owner_sid, &[user_sid, token_owner_sid]))
}

/// Verify an already-opened Win32 handle's owner SID and DACL so no untrusted principal owns
/// or holds write/modify/ACL-change permissions on a cached module or its parent directory.
#[allow(unsafe_code)]
fn verify_handle_security(handle: HANDLE, allow_system_cache: bool) -> io::Result<()> {
    let user_buf = query_token_info(TokenUser)?;
    let owner_buf = query_token_info(TokenOwner)?;
    if user_buf.len() < std::mem::size_of::<TOKEN_USER>()
        || owner_buf.len() < std::mem::size_of::<TOKEN_OWNER>()
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "short process token security buffer",
        ));
    }
    // SAFETY: Buffers were populated by `GetTokenInformation` for `TokenUser` / `TokenOwner`.
    let user_sid: PSID = unsafe { (*(user_buf.as_ptr().cast::<TOKEN_USER>())).User.Sid };
    let token_owner_sid: PSID = unsafe { (*(owner_buf.as_ptr().cast::<TOKEN_OWNER>())).Owner };
    let mut system_sid_buf = well_known_sid(WinLocalSystemSid)?;
    let mut admins_sid_buf = well_known_sid(WinBuiltinAdministratorsSid)?;
    let system_sid: PSID = system_sid_buf.as_mut_ptr().cast();
    let admins_sid: PSID = admins_sid_buf.as_mut_ptr().cast();

    let mut owner_sid: PSID = std::ptr::null_mut();
    let mut dacl: *mut ACL = std::ptr::null_mut();
    let mut sd: PSECURITY_DESCRIPTOR = std::ptr::null_mut();
    // SAFETY: `handle` is an open file/directory handle with `READ_CONTROL`; `sd` is freed by `OwnedLocalMem`.
    let status = unsafe {
        GetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            &mut owner_sid,
            std::ptr::null_mut(),
            &mut dacl,
            std::ptr::null_mut(),
            &mut sd,
        )
    };
    let _sd_guard = OwnedLocalMem(sd);
    if status != ERROR_SUCCESS {
        return Err(io::Error::from_raw_os_error(status as i32));
    }

    let mut allowed_owners = vec![user_sid, token_owner_sid];
    if allow_system_cache {
        allowed_owners.push(system_sid);
        allowed_owners.push(admins_sid);
    }
    if !sid_matches_any(owner_sid, &allowed_owners) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "cache entry owner is not the current user or trusted system administrator",
        ));
    }

    if dacl.is_null() {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "cache entry has a NULL DACL granting unrestricted access",
        ));
    }

    let mut acl_info = std::mem::MaybeUninit::<ACL_SIZE_INFORMATION>::zeroed();
    // SAFETY: `dacl` is a valid non-null ACL inside `sd`; `acl_info` has the exact required size.
    let ok = unsafe {
        GetAclInformation(
            dacl,
            acl_info.as_mut_ptr().cast(),
            std::mem::size_of::<ACL_SIZE_INFORMATION>() as u32,
            AclSizeInformation,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `GetAclInformation` succeeded and initialized `acl_info`.
    let acl_info = unsafe { acl_info.assume_init() };
    // An entry for OWNER RIGHTS speaks of whoever owns the file, and the owner was checked
    // above. Python gives a folder it makes for one user to SYSTEM, the administrators, and
    // OWNER RIGHTS, so a cache in such a folder is its owner's alone.
    let mut owner_rights_sid_buf = well_known_sid(WinCreatorOwnerRightsSid)?;
    let owner_rights_sid: PSID = owner_rights_sid_buf.as_mut_ptr().cast();
    let trusted_writers = [
        user_sid,
        token_owner_sid,
        system_sid,
        admins_sid,
        owner_rights_sid,
    ];

    for idx in 0..acl_info.AceCount {
        let mut ace_ptr: *mut std::ffi::c_void = std::ptr::null_mut();
        // SAFETY: `idx < acl_info.AceCount` within valid `dacl`.
        if unsafe { GetAce(dacl, idx, &mut ace_ptr) } == 0 || ace_ptr.is_null() {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: Every ACE a file's list may hold starts with `ACE_HEADER` and then its mask, and
        // is at least as long as an `ACCESS_ALLOWED_ACE`, whose last field is where a plain
        // entry's SID starts. The SID is read only for the two types that hold one there.
        let ace = unsafe { &*(ace_ptr.cast::<ACCESS_ALLOWED_ACE>()) };
        let trusted = || {
            let ace_sid: PSID = std::ptr::addr_of!(ace.SidStart) as PSID;
            sid_matches_any(ace_sid, &trusted_writers)
        };
        if ace_lets_untrusted_write(ace.Header.AceType, ace.Header.AceFlags, ace.Mask, trusted) {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "cache entry DACL grants write permission to an untrusted principal",
            ));
        }
    }
    Ok(())
}

#[allow(unsafe_code)]
fn query_handle_info(handle: HANDLE) -> io::Result<BY_HANDLE_FILE_INFORMATION> {
    let mut info = std::mem::MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::zeroed();
    // SAFETY: `handle` is an open Win32 file handle and `info` is a valid out-pointer.
    let ok = unsafe { GetFileInformationByHandle(handle, info.as_mut_ptr()) };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `GetFileInformationByHandle` succeeded and initialized `info`.
    Ok(unsafe { info.assume_init() })
}

fn info_identity(info: &BY_HANDLE_FILE_INFORMATION) -> FileIdentity {
    let inode = (u64::from(info.nFileIndexHigh) << 32) | u64::from(info.nFileIndexLow);
    FileIdentity {
        device: u64::from(info.dwVolumeSerialNumber),
        inode,
    }
}

/// The identity of the file `file` is open on: its volume's serial number and its index there.
pub fn handle_identity(file: &File) -> io::Result<FileIdentity> {
    let info = query_handle_info(file.as_raw_handle() as HANDLE)?;
    Ok(info_identity(&info))
}

/// The time of the last change of any kind to the file `file` is open on, in the system's own
/// ticks: a write, or a change of its name, its attributes, its permissions, or its times. No
/// ordinary call sets it, unlike the time of the last write.
#[allow(unsafe_code)]
pub fn change_time(file: &File) -> io::Result<i64> {
    let mut info = std::mem::MaybeUninit::<FILE_BASIC_INFO>::zeroed();
    // SAFETY: `file` is an open handle, and `info` is a writable buffer of the size given, which
    // is the one `FileBasicInfo` fills.
    let ok = unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle() as HANDLE,
            FileBasicInfo,
            info.as_mut_ptr().cast(),
            std::mem::size_of::<FILE_BASIC_INFO>() as u32,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `GetFileInformationByHandleEx` succeeded and initialized `info`.
    Ok(unsafe { info.assume_init() }.ChangeTime)
}

#[allow(unsafe_code)]
pub fn path_identity(path: &Path) -> io::Result<FileIdentity> {
    let wide = wide_null(path);
    // SAFETY: `wide` is NUL-terminated UTF-16; returned handle is validated before wrapping.
    let raw = unsafe {
        CreateFileW(
            wide.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            std::ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if raw == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `raw` is a newly opened valid handle.
    let owned = unsafe { OwnedHandle::from_raw_handle(raw as _) };
    let info = query_handle_info(owned.as_raw_handle() as HANDLE)?;
    Ok(info_identity(&info))
}

fn is_reparse_point(meta: &std::fs::Metadata) -> bool {
    (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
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
    let mut cur = PathBuf::new();
    let mut chain = Vec::new();
    let mut missing = Vec::new();
    let mut hit_missing = false;

    for comp in abs.components() {
        match comp {
            Component::Prefix(p) => cur.push(p.as_os_str()),
            Component::RootDir => {
                cur.push(comp.as_os_str());
                chain.push(path_identity(&cur)?);
            }
            Component::CurDir => {}
            Component::ParentDir => {
                if hit_missing {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "parent traversal inside missing tail",
                    ));
                }
                if cur.pop() && chain.len() > 1 {
                    chain.pop();
                }
            }
            Component::Normal(seg) => {
                if hit_missing {
                    missing.push(seg.to_string_lossy().into_owned());
                    continue;
                }
                let next = cur.join(seg);
                match std::fs::symlink_metadata(&next) {
                    Ok(meta) => {
                        if refuse_writable_symlinks
                            && (is_reparse_point(&meta) || meta.file_type().is_symlink())
                        {
                            return Err(io::Error::new(
                                io::ErrorKind::PermissionDenied,
                                format!("reparse point '{}' refused", next.display()),
                            ));
                        }
                        cur = next;
                        chain.push(path_identity(&cur)?);
                    }
                    Err(e) if e.kind() == io::ErrorKind::NotFound && allow_missing => {
                        hit_missing = true;
                        missing.push(seg.to_string_lossy().into_owned());
                    }
                    Err(e) => return Err(e),
                }
            }
        }
    }
    if chain.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("cannot resolve root identity for '{}'", path.display()),
        ));
    }
    chain.reverse();
    Ok(WalkedPath {
        existing_path: cur,
        chain,
        missing,
    })
}

fn check_no_reparse_ancestors(path: &Path) -> io::Result<()> {
    let walked = walk_host_path(path, true, true)?;
    if walked.existing_path.exists() {
        let meta = std::fs::symlink_metadata(&walked.existing_path)?;
        if is_reparse_point(&meta) || !meta.is_dir() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "each folder above the cache must be a real folder, not a reparse point",
            ));
        }
    }
    Ok(())
}

/// Check the cache folder, and hold it open. The handle asks to list the folder, so Windows
/// applies its sharing to every later open, and it does not share the right to delete. So neither
/// the folder nor one above it can be renamed or replaced while it is held, and the path returned
/// names the folder that was checked for as long as the handle is open.
#[allow(unsafe_code)]
fn hold_cache_dir(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<(PathBuf, OwnedHandle)> {
    let abs = if cache_dir.is_absolute() {
        cache_dir.to_path_buf()
    } else {
        std::env::current_dir()?.join(cache_dir)
    };
    let walked = walk_host_path(&abs, true, false)?;
    let wide = wide_null(&walked.existing_path);
    // SAFETY: `wide` is NUL-terminated UTF-16; returned handle is validated and wrapped in `OwnedHandle`.
    let raw = unsafe {
        CreateFileW(
            wide.as_ptr(),
            FILE_LIST_DIRECTORY | READ_CONTROL,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            std::ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if raw == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `raw` is a newly opened valid directory handle.
    let owned = unsafe { OwnedHandle::from_raw_handle(raw as _) };
    let handle = owned.as_raw_handle() as HANDLE;
    let info = query_handle_info(handle)?;
    if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0
        || (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "the cache folder must be a real folder, not a reparse point",
        ));
    }
    verify_handle_security(handle, allow_system_cache)?;
    let path = PathBuf::from(OsString::from_wide(&final_name(handle)?));
    Ok((path, owned))
}

/// The full path of the open file or folder `handle` names, from the system, as UTF-16 text.
#[allow(unsafe_code)]
fn final_name(handle: HANDLE) -> io::Result<Vec<u16>> {
    let mut buf = vec![0u16; 32_768];
    // SAFETY: `handle` is open, and `buf` is a writable buffer of the length given.
    let len = unsafe {
        GetFinalPathNameByHandleW(
            handle,
            buf.as_mut_ptr(),
            buf.len() as u32,
            FILE_NAME_NORMALIZED | VOLUME_NAME_DOS,
        )
    } as usize;
    if len == 0 {
        return Err(io::Error::last_os_error());
    }
    if len >= buf.len() {
        return Err(io::Error::from(io::ErrorKind::InvalidFilename));
    }
    buf.truncate(len);
    Ok(buf)
}

pub fn verify_existing_cache_dir(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<PathBuf> {
    hold_cache_dir(cache_dir, allow_system_cache).map(|(path, _held)| path)
}

pub fn verify_or_create_cache_dir(
    cache_dir: &Path,
    allow_system_cache: bool,
) -> io::Result<PathBuf> {
    let abs = if cache_dir.is_absolute() {
        cache_dir.to_path_buf()
    } else {
        std::env::current_dir()?.join(cache_dir)
    };
    check_no_reparse_ancestors(&abs)?;
    if !abs.exists() {
        std::fs::create_dir_all(&abs)?;
    }
    verify_existing_cache_dir(&abs, allow_system_cache)
}

#[allow(unsafe_code)]
fn open_verified_file_path(
    full: &Path,
    for_execute: bool,
    allow_system_cache: bool,
) -> io::Result<File> {
    let wide = wide_null(full);
    let access = if for_execute {
        FILE_GENERIC_READ | FILE_GENERIC_EXECUTE | READ_CONTROL
    } else {
        FILE_GENERIC_READ | READ_CONTROL
    };
    // SAFETY: `wide` is NUL-terminated UTF-16; returned handle is validated before wrapping.
    let raw = unsafe {
        CreateFileW(
            wide.as_ptr(),
            access,
            FILE_SHARE_READ,
            std::ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if raw == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `raw` is a newly opened valid handle owned by us.
    let file = unsafe { File::from_raw_handle(raw as _) };
    let handle = file.as_raw_handle() as HANDLE;
    let info = query_handle_info(handle)?;
    if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "file entry is a reparse point",
        ));
    }
    if (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "file entry is a directory",
        ));
    }
    if info.nNumberOfLinks != 1 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "file entry must have exactly one link",
        ));
    }
    verify_handle_security(handle, allow_system_cache)?;
    Ok(file)
}

pub fn open_verified_cache_file(
    cache_dir: &Path,
    file_name: &str,
    allow_system_cache: bool,
) -> io::Result<File> {
    if file_name.is_empty() || file_name.contains('/') || file_name.contains('\\') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid cache filename",
        ));
    }
    // The folder is held until the file is open, so the file is opened in the one checked.
    let (dir, _held) = hold_cache_dir(cache_dir, allow_system_cache)?;
    open_verified_file_path(&dir.join(file_name), true, allow_system_cache)
}

pub fn open_verified_private_file(path: &Path) -> io::Result<File> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "file path has no parent"))?;
    let _ = walk_host_path(parent, true, false)?;
    open_verified_file_path(path, false, false)
}

/// Write a cache file whole, and say whether the file there is now this one. It is not when another
/// process has the file open or has just written it. That is no error, since a program whose entry
/// and record do not match is compiled again.
pub fn write_atomic_cache_file(
    cache_dir: &Path,
    file_name: &str,
    bytes: &[u8],
    allow_system_cache: bool,
) -> io::Result<bool> {
    match write_atomic(cache_dir, file_name, bytes, allow_system_cache) {
        Err(e) if matches!(e.raw_os_error(), Some(32) | Some(183)) => Ok(false),
        done => done.map(|()| true),
    }
}

fn write_atomic(
    cache_dir: &Path,
    file_name: &str,
    bytes: &[u8],
    allow_system_cache: bool,
) -> io::Result<()> {
    let dir = verify_or_create_cache_dir(cache_dir, allow_system_cache)?;
    let seq = crate::process::process().next_temp_id();
    let tmp_path = dir.join(format!(".{file_name}.tmp.{}.{seq}", current_pid()));
    let final_path = dir.join(file_name);
    let write_res = (|| -> io::Result<()> {
        let mut f = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp_path)?;
        f.write_all(bytes)?;
        f.sync_all()?;
        drop(f);
        std::fs::rename(&tmp_path, &final_path)
    })();
    if write_res.is_err() {
        let _ = std::fs::remove_file(&tmp_path);
    }
    write_res
}

pub fn write_atomic_private_file(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "file path has no parent"))?;
    let file_name = path
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "invalid UTF-8 file name"))?;
    write_atomic(parent, file_name, bytes, false)
}

/// Make the folders `missing` names, one inside the next, in `existing`, which must still be the
/// folder `existing_id` names. Windows has no call here that makes a folder relative to another,
/// so each is made by its path and then opened without following a reparse point and checked: a
/// real folder, owned by this user. A junction, a link, a file, or a folder of anyone else's put
/// at a name is refused. Each takes its parent's permissions. Returns the identity of the last.
#[allow(unsafe_code)]
pub fn make_private_dirs(
    existing: &Path,
    existing_id: FileIdentity,
    missing: &[String],
) -> io::Result<FileIdentity> {
    if path_identity(existing)? != existing_id {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!("'{}' changed after it was checked", existing.display()),
        ));
    }
    let mut path = existing.to_path_buf();
    let mut id = existing_id;
    for part in missing {
        path.push(part);
        match std::fs::create_dir(&path) {
            Ok(()) => {}
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(e),
        }
        let refused = || {
            io::Error::new(
                io::ErrorKind::PermissionDenied,
                format!("'{part}' is there and is not a folder of this user's"),
            )
        };
        let wide = wide_null(&path);
        // SAFETY: `wide` is NUL-terminated UTF-16; the returned handle is checked before it is
        // wrapped.
        let raw = unsafe {
            CreateFileW(
                wide.as_ptr(),
                READ_CONTROL,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                std::ptr::null(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                std::ptr::null_mut(),
            )
        };
        if raw == INVALID_HANDLE_VALUE {
            return Err(refused());
        }
        // SAFETY: `raw` is a newly opened valid handle.
        let owned = unsafe { OwnedHandle::from_raw_handle(raw as _) };
        let handle = owned.as_raw_handle() as HANDLE;
        let info = query_handle_info(handle)?;
        if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0
            || (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0
            || !owned_by_this_user(handle)?
        {
            return Err(refused());
        }
        id = info_identity(&info);
    }
    Ok(id)
}

/// Whether `folder` is on a fixed drive of this machine, whose locks this machine keeps. The
/// drive is the one the folder is really on, with every link and junction on the way resolved,
/// since a folder reached through a link may be on a network share. A folder whose real path
/// cannot be read is not judged to be on one.
#[allow(unsafe_code)]
pub fn on_fixed_drive(folder: &Path) -> bool {
    const DRIVE_FIXED: u32 = 3;
    let Some(real) = real_path(folder) else {
        return false;
    };
    let wide = wide_null(&real);
    let mut volume = [0u16; 1024];
    // SAFETY: `wide` is NUL-terminated UTF-16, and `volume` is a writable buffer of the length
    // given.
    let ok = unsafe { GetVolumePathNameW(wide.as_ptr(), volume.as_mut_ptr(), volume.len() as u32) };
    if ok == 0 {
        return false;
    }
    // SAFETY: `GetVolumePathNameW` succeeded and left a NUL-terminated path in `volume`.
    unsafe { GetDriveTypeW(volume.as_ptr()) == DRIVE_FIXED }
}

/// Open the lock file at `path` to read, if it is a plain file and not a link, and the file
/// opened is the one that was checked.
fn open_own_lock_file(path: &Path) -> io::Result<File> {
    use std::os::windows::fs::OpenOptionsExt;
    let refused = || {
        io::Error::new(
            io::ErrorKind::PermissionDenied,
            "not a lock file of this user's",
        )
    };
    let meta = std::fs::symlink_metadata(path)?;
    if !meta.file_type().is_file() || is_reparse_point(&meta) {
        return Err(refused());
    }
    let checked = path_identity(path)?;
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)?;
    let info = query_handle_info(file.as_raw_handle() as HANDLE)?;
    if info_identity(&info) != checked
        || (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0
    {
        return Err(refused());
    }
    Ok(file)
}

/// A folder of this user's alone, held open from the moment it is checked. The handle asks to
/// list the folder, so Windows applies its sharing to every later open, and it does not share
/// the right to delete. So the folder cannot be renamed, moved, or removed while it is held, and
/// its path names the folder that was checked for as long as the handle is open.
pub struct OwnPrivateDir {
    _handle: OwnedHandle,
    path: PathBuf,
}

impl OwnPrivateDir {
    /// Open the folder at `path`, which must be a real folder, not a reparse point, owned by
    /// this user, that no one else may change.
    #[allow(unsafe_code)]
    pub fn open(path: &Path) -> io::Result<Self> {
        let refused = || {
            io::Error::new(
                io::ErrorKind::PermissionDenied,
                "not a folder of this user's alone",
            )
        };
        let wide = wide_null(path);
        // SAFETY: `wide` is NUL-terminated UTF-16; the returned handle is checked before it is
        // wrapped.
        let raw = unsafe {
            CreateFileW(
                wide.as_ptr(),
                // An open that asks only for the security information is left out of sharing,
                // so it would keep no one from renaming the folder.
                FILE_LIST_DIRECTORY | READ_CONTROL,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                std::ptr::null(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                std::ptr::null_mut(),
            )
        };
        if raw == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: `raw` is a newly opened valid handle.
        let owned = unsafe { OwnedHandle::from_raw_handle(raw as _) };
        let handle = owned.as_raw_handle() as HANDLE;
        let info = query_handle_info(handle)?;
        if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0
            || (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0
        {
            return Err(refused());
        }
        verify_handle_security(handle, false).map_err(|_| refused())?;
        Ok(Self {
            _handle: owned,
            path: path.to_path_buf(),
        })
    }

    /// Open the lock file `name` in the folder to read, if it is a plain file and not a link.
    pub fn open_lock(&self, name: &str) -> io::Result<File> {
        open_own_lock_file(&self.path.join(name))
    }

    /// Remove the file `name` in the folder.
    pub fn remove_file(&self, name: &str) -> io::Result<()> {
        std::fs::remove_file(self.path.join(name))
    }

    /// Remove the folder `name` in the folder, and all it holds, never following a link or a
    /// junction. An absent `name` is not an error. A program has no call that sets a file's
    /// attributes, so a read-only file there is one the host made, and the removal of std
    /// takes it as it is.
    pub fn remove_tree(&self, name: &str) -> io::Result<()> {
        let path = self.path.join(name);
        let meta = match std::fs::symlink_metadata(&path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
            other => other?,
        };
        if !meta.file_type().is_dir() || is_reparse_point(&meta) {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "not a folder",
            ));
        }
        std::fs::remove_dir_all(path)
    }
}

/// Remove the empty folder at `path`. Another process's sweep may hold the folder for a moment
/// while it looks at it, and an open that does not share the right to delete makes the removal
/// fail until it is closed, so a failure is tried again for a short while before it is given.
pub fn remove_empty_dir(path: &Path) -> io::Result<()> {
    let mut tries = 0;
    loop {
        match std::fs::remove_dir(path) {
            Err(e)
                if tries < 50
                    && !matches!(
                        e.kind(),
                        io::ErrorKind::NotFound | io::ErrorKind::DirectoryNotEmpty
                    ) =>
            {
                tries += 1;
                std::thread::sleep(std::time::Duration::from_millis(2));
            }
            other => return other,
        }
    }
}

/// The name the last part of `path` has on the disk: the long name, whatever spelling `path`
/// used. `None` when it cannot be read.
#[allow(unsafe_code)]
pub fn real_name(path: &Path) -> Option<String> {
    let wide = wide_null(path);
    // SAFETY: `wide` is NUL-terminated UTF-16; the returned handle is checked before it is
    // wrapped.
    let raw = unsafe {
        CreateFileW(
            wide.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            std::ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if raw == INVALID_HANDLE_VALUE {
        return None;
    }
    // SAFETY: `raw` is a newly opened valid handle.
    let owned = unsafe { OwnedHandle::from_raw_handle(raw as _) };
    let name = final_name(owned.as_raw_handle() as HANDLE).ok()?;
    let full = String::from_utf16(&name).ok()?;
    full.rsplit('\\').next().map(str::to_string)
}

/// `path` with every junction and link on the way resolved, without the `\\?\` prefix that
/// the walk does not take.
pub fn real_path(path: &Path) -> Option<PathBuf> {
    let real = std::fs::canonicalize(path).ok()?;
    let text = real.to_str()?;
    if let Some(unc) = text.strip_prefix(r"\\?\UNC\") {
        return Some(PathBuf::from(format!(r"\\{unc}")));
    }
    Some(PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(text)))
}

#[cfg(test)]
mod atomic_write_tests {
    use super::write_atomic_private_file;
    use std::os::windows::fs::OpenOptionsExt;

    #[test]
    fn a_private_file_that_cannot_be_replaced_is_an_error() {
        let base = tempfile::tempdir().expect("a folder");
        let path = base.path().join("saved");
        write_atomic_private_file(&path, b"one").expect("written");
        // Opened to share nothing, as a virus scanner or a backup may, so no one can replace it.
        let held = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(&path)
            .expect("held");
        assert!(write_atomic_private_file(&path, b"two").is_err());
        drop(held);
        assert_eq!(std::fs::read(&path).expect("read"), b"one");
        write_atomic_private_file(&path, b"two").expect("written once let go");
        assert_eq!(std::fs::read(&path).expect("read"), b"two");
    }
}

#[cfg(test)]
mod access_list_tests {
    use super::{FILE_GENERIC_READ, FILE_WRITE_DATA, WRITE_DAC, ace_lets_untrusted_write};

    /// Every type of entry that may grant a write counts. A user it names is asked about only
    /// where the entry holds one, and a type that holds something else is refused unread.
    #[test]
    fn each_type_of_entry_that_lets_someone_else_write_counts() {
        const INHERIT_ONLY: u8 = 0x08;
        let unread = || panic!("an entry that holds no user where a plain one does was read");
        for mask in [FILE_WRITE_DATA, WRITE_DAC | FILE_GENERIC_READ] {
            for plain in [0x00, 0x09] {
                assert!(
                    ace_lets_untrusted_write(plain, 0, mask, || false),
                    "{plain}"
                );
                assert!(
                    !ace_lets_untrusted_write(plain, 0, mask, || true),
                    "{plain}"
                );
                assert!(!ace_lets_untrusted_write(plain, INHERIT_ONLY, mask, || {
                    false
                }));
            }
            for other in [0x04, 0x05, 0x0b, 0x7f] {
                assert!(ace_lets_untrusted_write(other, 0, mask, unread), "{other}");
            }
            for denies in [0x01, 0x06, 0x0a, 0x0c] {
                assert!(
                    !ace_lets_untrusted_write(denies, 0, mask, unread),
                    "{denies}"
                );
            }
        }
        for reads in [0x00, 0x05, 0x09, 0x0b] {
            assert!(!ace_lets_untrusted_write(
                reads,
                0,
                FILE_GENERIC_READ,
                unread
            ));
        }
    }
}

#[cfg(test)]
mod held_cache_dir_tests {
    use super::{hold_cache_dir, open_verified_cache_file, verify_or_create_cache_dir};

    #[test]
    fn the_cache_folder_and_those_above_it_stay_in_place_while_it_is_held() {
        let base = tempfile::tempdir().expect("a folder");
        let above = base.path().join("above");
        std::fs::create_dir(&above).expect("a folder");
        let cache = verify_or_create_cache_dir(&above.join("cache"), false).expect("made");
        let (path, held) = hold_cache_dir(&cache, false).expect("held");
        assert_eq!(path, std::fs::canonicalize(&cache).expect("its real path"));
        for folder in [above.join("cache"), above.clone()] {
            assert!(
                std::fs::rename(&folder, base.path().join("moved")).is_err(),
                "{} was renamed while the cache was held",
                folder.display()
            );
        }
        // A file in the held folder is made, opened, and removed as before.
        std::fs::write(cache.join("entry"), b"x").expect("written");
        drop(open_verified_cache_file(&cache, "entry", false).expect("opened"));
        std::fs::remove_file(cache.join("entry")).expect("removed");
        drop(held);
        std::fs::rename(&above, base.path().join("moved")).expect("renamed once let go");
    }
}

#[cfg(test)]
mod change_time_tests {
    use super::change_time;

    /// The system sets the time of the last change itself, so it moves when a program puts back
    /// the time of the last write, and stays when the file is only read.
    #[test]
    fn the_time_of_the_last_change_moves_with_a_write_whose_own_time_is_put_back() {
        let base = tempfile::tempdir().expect("a folder");
        let path = base.path().join("file");
        std::fs::write(&path, b"one").expect("written");
        let read = || {
            let file = std::fs::File::open(&path).expect("opened");
            (
                change_time(&file).expect("its change time"),
                file.metadata()
                    .and_then(|m| m.modified())
                    .expect("its time"),
            )
        };
        let (changed, written) = read();
        std::fs::read(&path).expect("read");
        assert_eq!(read(), (changed, written));
        std::thread::sleep(std::time::Duration::from_millis(50));
        std::fs::write(&path, b"two").expect("written");
        let file = std::fs::OpenOptions::new()
            .write(true)
            .open(&path)
            .expect("opened");
        file.set_modified(written).expect("put back");
        drop(file);
        let (later, same) = read();
        assert_eq!(same, written);
        assert!(later > changed);
    }
}

#[cfg(test)]
mod own_private_dir_tests {
    use super::{OwnPrivateDir, on_fixed_drive};

    #[test]
    fn the_temporary_folder_is_on_a_fixed_drive_and_a_missing_one_is_not_judged() {
        let base = tempfile::tempdir().expect("a folder");
        assert!(on_fixed_drive(base.path()));
        assert!(!on_fixed_drive(&base.path().join("missing")));
    }

    #[test]
    fn a_held_folder_cannot_be_renamed_until_it_is_let_go() {
        let base = tempfile::tempdir().expect("a folder");
        let folder = base.path().join("held");
        let moved = base.path().join("moved");
        std::fs::create_dir(&folder).expect("a folder");
        std::fs::create_dir(folder.join("root")).expect("a folder");
        let held = OwnPrivateDir::open(&folder).expect("held");
        assert!(
            std::fs::rename(&folder, &moved).is_err(),
            "a held folder was renamed"
        );
        // What is inside can still be removed while the folder is held.
        held.remove_tree("root").expect("removed");
        assert!(!folder.join("root").exists());
        drop(held);
        std::fs::rename(&folder, &moved).expect("renamed once let go");
    }
}

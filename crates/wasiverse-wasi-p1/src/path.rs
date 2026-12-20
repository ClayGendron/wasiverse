#![forbid(unsafe_code)]
//! Strict guest path validation, normalization, length bounds, and nested-mount crossing guards.

use crate::types::{Errno, MAX_NAME_BYTES, MAX_PATH_BYTES};

/// Validated, normalized mount-relative path and trailing-slash marker.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedPath {
    /// Relative path inside the mount with no leading or trailing `/` (`""` is the mount root).
    pub rel: String,
    /// Absolute guest path (`mount_guest + "/" + rel`), bounded to `MAX_PATH_BYTES`.
    pub guest_abs: String,
    /// True if the caller's raw path ends with `/` or its last part is `.` or `..`: either way
    /// it names a folder, so a target that is not one is `ENOTDIR`.
    pub trailing_slash: bool,
    /// True if the raw path's last part is `.`. It names a folder that is already there, so it
    /// is never one to create, remove, or rename.
    pub last_is_dot: bool,
    /// True if the raw path's last part is `..`. It names the folder it climbs to, which is
    /// already there, so it too is never one to create, remove, or rename.
    pub last_is_dotdot: bool,
    /// The path's own parts from the descriptor's folder, its names and each `..`, kept when a
    /// `..` climbs out of a name. A `..` names the parent of a folder only, and climbs out of a
    /// link from where the link leads, so such a path is walked a part at a time before it
    /// means anything. Until then `rel` and `guest_abs` are only what its text reads.
    pub walk: Vec<String>,
}

impl ResolvedPath {
    /// True if the raw path's last part is `.` or `..`, so it names a folder that is already
    /// there.
    pub fn last_is_dots(&self) -> bool {
        self.last_is_dot || self.last_is_dotdot
    }
}

/// Normalize a guest preopen path such as `"/"`, `"/work/"`, or `"work"` into canonical form.
pub fn normalize_guest_mount_path(raw: &str) -> Result<String, Errno> {
    if raw.is_empty() || raw.contains('\0') {
        return Err(Errno::Inval);
    }
    let mut parts: Vec<&str> = Vec::new();
    for seg in raw.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            return Err(Errno::Perm);
        }
        if seg.len() > MAX_NAME_BYTES {
            return Err(Errno::NameTooLong);
        }
        parts.push(seg);
    }
    let abs = if parts.is_empty() {
        "/".to_string()
    } else {
        format!("/{}", parts.join("/"))
    };
    if abs.len() > MAX_PATH_BYTES {
        return Err(Errno::NameTooLong);
    }
    Ok(abs)
}

/// Resolve a guest-supplied relative path against a directory descriptor's base path inside its mount.
///
/// Enforces:
/// - valid UTF-8 (`EILSEQ`)
/// - pre-normalization bound <= 64 KiB and post-normalization <= `MAX_PATH_BYTES` (`ENAMETOOLONG`)
/// - no `\0` or `\` (`EINVAL`); a colon and the names `check_host_name_parts` refuses are allowed
///   here, and refused for a mount the caller serves and for a host folder on Windows
/// - no leading `/` (`EPERM`)
/// - component length <= `MAX_NAME_BYTES` (`ENAMETOOLONG`)
/// - no `..` climbing past the directory descriptor's root (`EPERM`)
/// - resolved relative and guest-absolute path <= `MAX_PATH_BYTES` (`ENAMETOOLONG`)
/// - no crossing into a nested child mount (`EPERM`)
pub fn resolve_guest_path(
    mount_guest_path: &str,
    dir_rel: &str,
    raw_bytes: &[u8],
    nested_mounts: &[String],
) -> Result<ResolvedPath, Errno> {
    if raw_bytes.len() > 64 * 1024 {
        return Err(Errno::NameTooLong);
    }
    let raw = std::str::from_utf8(raw_bytes).map_err(|_| Errno::Ilseq)?;
    if raw.is_empty() {
        return Err(Errno::NoEnt);
    }
    if raw.contains('\0') || raw.contains('\\') {
        return Err(Errno::Inval);
    }
    if raw.starts_with('/') {
        return Err(Errno::Perm);
    }

    // The parts are joined without the `.`, so the folder it names is kept as a fact here.
    let last_part = raw.trim_end_matches('/').rsplit('/').next();
    let last_is_dot = last_part == Some(".");
    let last_is_dotdot = last_part == Some("..");
    let trailing_slash = raw.ends_with('/') || last_is_dot || last_is_dotdot;
    let mut parts: Vec<&str> = if dir_rel.is_empty() {
        Vec::new()
    } else {
        dir_rel.split('/').filter(|s| !s.is_empty()).collect()
    };
    let base_depth = parts.len();
    // Whether a `..` has climbed out of a name, which may be a link.
    let mut climbed = false;

    for seg in raw.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            if parts.len() <= base_depth {
                // A name climbed out of before may be a link that leads deeper than the text
                // reads, so only the walk can say whether this climb leaves the descriptor's
                // folder. Without one, it does.
                if !climbed {
                    return Err(Errno::Perm);
                }
                continue;
            }
            climbed = true;
            parts.pop();
            continue;
        }
        if seg.len() > MAX_NAME_BYTES {
            return Err(Errno::NameTooLong);
        }
        parts.push(seg);
        // Check intermediate path against nested mounts so climbing out from a nested mount cannot bypass.
        let intermediate = join_guest_abs(mount_guest_path, &parts);
        if crosses_nested_mount(&intermediate, nested_mounts) {
            return Err(Errno::Perm);
        }
    }

    let rel = parts.join("/");
    let guest_abs = join_guest_abs(mount_guest_path, &parts);
    if rel.len() > MAX_PATH_BYTES || guest_abs.len() > MAX_PATH_BYTES {
        return Err(Errno::NameTooLong);
    }
    if crosses_nested_mount(&guest_abs, nested_mounts) {
        return Err(Errno::Perm);
    }

    let walk = if climbed {
        raw.split('/')
            .filter(|seg| !seg.is_empty() && *seg != ".")
            .map(str::to_string)
            .collect()
    } else {
        Vec::new()
    };
    Ok(ResolvedPath {
        rel,
        guest_abs,
        trailing_slash,
        last_is_dot,
        last_is_dotdot,
        walk,
    })
}

/// Refuse a path a Windows folder would read as something other than files of those names, with
/// `EINVAL`. A colon spells a drive or a stream, a backslash parts the path, and a NUL ends it.
/// A name part that is a device, such as `CON`, `NUL`, `COM1`, or `CONIN$`, in any case and with
/// or without an extension, opens the device.
/// A name part that ends in a dot or a space names the file without them. `.` and `..` are not
/// names, so they pass. The rule is the same on every host, so a program sees one behaviour
/// wherever it runs.
#[doc(hidden)]
pub fn check_host_name_parts(path: &str) -> Result<(), Errno> {
    if path.contains([':', '\\', '\0']) {
        return Err(Errno::Inval);
    }
    let refused = path
        .split('/')
        .filter(|part| !part.is_empty() && *part != "." && *part != "..")
        .any(|part| part.ends_with(['.', ' ']) || is_windows_device_name(part));
    if refused {
        return Err(Errno::Inval);
    }
    Ok(())
}

/// Whether Windows opens a device for this name part. It reads the part before the first dot,
/// without the spaces that end it, as the device's name.
fn is_windows_device_name(part: &str) -> bool {
    let stem = part.split('.').next().unwrap_or(part).trim_end_matches(' ');
    let upper = stem.to_ascii_uppercase();
    if matches!(
        upper.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
    ) {
        return true;
    }
    // COM and LPT take one digit from 1 to 9, or a superscript one, two, or three.
    let numbered = upper
        .strip_prefix("COM")
        .or_else(|| upper.strip_prefix("LPT"));
    matches!(
        numbered,
        Some("1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "\u{b9}" | "\u{b2}" | "\u{b3}")
    )
}

/// Check whether renaming a directory `old_rel` to `new_rel` would cause any descendant's
/// resolved path to exceed `MAX_PATH_BYTES`.
pub fn check_rename_descendant_length(
    mount_guest_path: &str,
    new_rel: &str,
    max_descendant_suffix_len: usize,
) -> Result<(), Errno> {
    let base_len = if new_rel.is_empty() {
        mount_guest_path.len()
    } else if mount_guest_path == "/" {
        1 + new_rel.len()
    } else {
        mount_guest_path.len() + 1 + new_rel.len()
    };
    let total = base_len.saturating_add(max_descendant_suffix_len);
    if total > MAX_PATH_BYTES {
        Err(Errno::NameTooLong)
    } else {
        Ok(())
    }
}

/// Compute all other mount paths that sit strictly beneath `mount_guest_path`.
pub fn compute_nested_mounts(mount_guest_path: &str, all_mounts: &[String]) -> Vec<String> {
    all_mounts
        .iter()
        .filter(|other| {
            let other = other.as_str();
            if other == mount_guest_path {
                return false;
            }
            if mount_guest_path == "/" {
                other.starts_with('/') && other.len() > 1
            } else {
                other
                    .strip_prefix(mount_guest_path)
                    .is_some_and(|rest| rest.starts_with('/'))
            }
        })
        .cloned()
        .collect()
}

pub(crate) fn join_guest_abs(mount_guest_path: &str, parts: &[&str]) -> String {
    if parts.is_empty() {
        mount_guest_path.to_string()
    } else if mount_guest_path == "/" {
        format!("/{}", parts.join("/"))
    } else {
        format!("{mount_guest_path}/{}", parts.join("/"))
    }
}

pub(crate) fn crosses_nested_mount(candidate: &str, nested_mounts: &[String]) -> bool {
    nested_mounts.iter().any(|child| {
        candidate == child
            || candidate
                .strip_prefix(child.as_str())
                .is_some_and(|rest| rest.starts_with('/'))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_invalid_chars_escape_and_nested_mounts() {
        let nested = vec!["/work/secret".to_string()];
        assert_eq!(
            resolve_guest_path("/work", "", b"a\0b", &nested),
            Err(Errno::Inval)
        );
        assert_eq!(
            resolve_guest_path("/work", "", b"a\\b", &nested),
            Err(Errno::Inval)
        );
        let with_colon = resolve_guest_path("/work", "", b"2026-12-14T10:00.log", &nested).unwrap();
        assert_eq!(with_colon.rel, "2026-12-14T10:00.log");
        assert_eq!(with_colon.guest_abs, "/work/2026-12-14T10:00.log");
        assert_eq!(
            resolve_guest_path("/work", "", b"/etc/passwd", &nested),
            Err(Errno::Perm)
        );
        assert_eq!(
            resolve_guest_path("/work", "", b"../outside", &nested),
            Err(Errno::Perm)
        );
        assert_eq!(
            resolve_guest_path("/work", "sub", b"../sibling", &nested),
            Err(Errno::Perm)
        );
        let inside_sub = resolve_guest_path("/work", "sub", b"a/../b.txt", &nested).unwrap();
        assert_eq!(inside_sub.rel, "sub/b.txt");
        assert_eq!(
            resolve_guest_path("/work", "", b"secret/key", &nested),
            Err(Errno::Perm)
        );
        assert_eq!(
            resolve_guest_path("/work", "", &[0xff, 0xfe], &nested),
            Err(Errno::Ilseq)
        );
        let long_name = vec![b'a'; MAX_NAME_BYTES + 1];
        assert_eq!(
            resolve_guest_path("/work", "", &long_name, &nested),
            Err(Errno::NameTooLong)
        );
        let ok = resolve_guest_path("/work", "sub", b"file.txt", &nested).unwrap();
        assert_eq!(ok.rel, "sub/file.txt");
        assert_eq!(ok.guest_abs, "/work/sub/file.txt");
        assert!(!ok.trailing_slash);
    }

    #[test]
    fn a_name_windows_reads_as_a_device_or_trims_is_refused() {
        for path in [
            "CON",
            "con",
            "nul.txt",
            "sub/Aux.tar.gz",
            "PRN",
            "com1",
            "LPT9.log",
            "COM\u{b9}",
            "lpt\u{b3}.x",
            "CONIN$",
            "conout$.txt",
            "con .txt",
            "nul ",
            "a.",
            "a ",
            "dir./x",
            "x/..../y",
            "c:x",
            "a/b:stream",
        ] {
            assert_eq!(check_host_name_parts(path), Err(Errno::Inval), "{path}");
        }
        for path in [
            "",
            ".",
            "..",
            "../a",
            "a/./b",
            "CONFIG",
            "con-notes.txt",
            "COM10",
            "COM0",
            "LPT",
            "a.b",
            ".hidden",
            "...x",
            " lead",
            "nul\u{b9}",
        ] {
            assert_eq!(check_host_name_parts(path), Ok(()), "{path}");
        }
    }

    #[test]
    fn a_last_dot_names_a_folder_as_a_last_slash_does() {
        for raw in [
            "a.txt/.",
            "a.txt/./",
            "a.txt/././",
            "a.txt//.",
            "a.txt/.//",
            ".",
        ] {
            let r = resolve_guest_path("/w", "", raw.as_bytes(), &[]).unwrap();
            assert!(r.trailing_slash && r.last_is_dot, "{raw}");
        }
        assert_eq!(
            resolve_guest_path("/w", "", b"a.txt/./", &[]).unwrap().rel,
            "a.txt"
        );
        let slash = resolve_guest_path("/w", "", b"a.txt/", &[]).unwrap();
        assert!(slash.trailing_slash && !slash.last_is_dot);
        // A last `..` climbs, and names the folder it climbs to.
        for raw in ["d/..", "d/x/..", "d/../", "d/./.."] {
            let r = resolve_guest_path("/w", "", raw.as_bytes(), &[]).unwrap();
            assert!(
                r.trailing_slash && !r.last_is_dot && r.last_is_dotdot,
                "{raw}"
            );
        }
        for raw in ["a.txt", "a.txt/...", "a.txt/..x", "d/../a.txt"] {
            let r = resolve_guest_path("/w", "", raw.as_bytes(), &[]).unwrap();
            assert!(
                !r.trailing_slash && !r.last_is_dot && !r.last_is_dotdot,
                "{raw}"
            );
        }
        let back = resolve_guest_path("/w", "", b"a.txt/../d/.", &[]).unwrap();
        assert_eq!((back.rel.as_str(), back.last_is_dot), ("d", true));
    }

    #[test]
    fn a_path_that_climbs_out_of_a_name_is_kept_to_be_walked() {
        let walk = |dir: &str, raw: &str| {
            resolve_guest_path("/w", dir, raw.as_bytes(), &[]).map(|r| r.walk.join(" "))
        };
        assert_eq!(walk("", "a.txt/.."), Ok("a.txt ..".into()));
        assert_eq!(walk("", "a//b/./../../c/"), Ok("a b .. .. c".into()));
        assert_eq!(walk("sub", "x/.."), Ok("x ..".into()));
        assert_eq!(walk("", "a.txt"), Ok(String::new()));
        assert_eq!(walk("", "a/./b/"), Ok(String::new()));
        // A climb above the descriptor's folder with no name climbed out of before it is
        // refused by its text. After one, the walk decides, as the name may be a link.
        assert_eq!(walk("", "../a"), Err(Errno::Perm));
        assert_eq!(walk("sub", "./../a"), Err(Errno::Perm));
        assert_eq!(walk("", "l/../../a"), Ok("l .. .. a".into()));
        assert_eq!(walk("sub", "l/../../a"), Ok("l .. .. a".into()));
    }
}

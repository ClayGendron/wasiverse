#![forbid(unsafe_code)]
//! Host grant judge enforcing OS file-identity overlap refusal across every computable user
//! cache directory, artifact store directory, active snapshot directory, and missing-ancestor
//! protected directory.

use crate::config::HostGrant;
use crate::error::CoreError;
use crate::platform::{
    FileIdentity, WalkedPath, all_computable_cache_dirs, path_identity, real_name, real_path,
    walk_host_path,
};
use crate::process::process;
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

/// Protected host directory entry with its walked identity chain and optional missing suffix.
#[derive(Debug, Clone)]
pub struct ProtectedDir {
    pub label: String,
    pub path: PathBuf,
    pub walked: WalkedPath,
}

/// RAII guard unregistering active writable grant identities from `ProcessState` when a call ends.
pub struct ActiveGrantGuard {
    writable_ids: Vec<FileIdentity>,
}

impl Drop for ActiveGrantGuard {
    fn drop(&mut self) {
        if let Ok(mut reg) = process().live_dirs.lock() {
            for id in &self.writable_ids {
                reg.unregister_writable(*id);
            }
        }
    }
}

/// Context of protected host directories that no writable guest grant may overlap (at, inside,
/// or above — including missing ancestors that a guest could mkdir and populate).
#[derive(Debug, Clone, Default)]
pub struct GrantJudgeContext {
    pub explicit_cache_dir: Option<PathBuf>,
    pub artifacts_dirs: Vec<PathBuf>,
    pub snapshot_dirs: Vec<PathBuf>,
    pub extra_protected_dirs: Vec<(String, PathBuf)>,
    /// Where private roots are made. No grant may reach another run's private root.
    pub private_roots: Option<PrivateRoots>,
}

/// The folder private roots are made in, and how a root there is named.
///
/// No grant may be that folder, and no writable grant a folder above it, because the program would
/// reach every run's private root there. A read-only grant of a folder above it hides each name
/// that marks a root. Nor may a grant be, or be inside, a folder there whose name marks it as a
/// root, save the run's own. Any other folder inside may be granted.
#[derive(Debug, Clone)]
pub struct PrivateRoots {
    pub folder: PathBuf,
    /// The start of every private root's name.
    pub name_prefix: String,
    /// The host folder of this run's own private root, which its root grant names.
    pub own: Option<PathBuf>,
}

/// Collect all protected directories from `ctx` (caches, artifacts, snapshots, extras).
fn collect_protected_dirs(ctx: &GrantJudgeContext) -> Result<Vec<ProtectedDir>, CoreError> {
    let mut protected: Vec<ProtectedDir> = Vec::new();
    let mut push_protected = |label: String, path: PathBuf| -> Result<(), CoreError> {
        match walk_host_path(&path, false, true) {
            Ok(walked) => {
                protected.push(ProtectedDir {
                    label,
                    path,
                    walked,
                });
                Ok(())
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(CoreError::InvalidGrant(format!(
                "cannot verify the protected folder {label}: {e}"
            ))),
        }
    };
    for cache_path in all_computable_cache_dirs(ctx.explicit_cache_dir.as_deref()) {
        let label = format!("the compile cache ({})", cache_path.display());
        push_protected(label, cache_path)?;
    }
    for art in &ctx.artifacts_dirs {
        let label = format!("the store ({})", art.display());
        push_protected(label, art.clone())?;
    }
    for snap in &ctx.snapshot_dirs {
        let label = format!("the snapshot folder ({})", snap.display());
        push_protected(label, snap.clone())?;
    }
    for (label, p) in &ctx.extra_protected_dirs {
        push_protected(label.clone(), p.clone())?;
    }
    Ok(protected)
}

/// `PrivateRoots` with its folder walked. A folder that does not exist yet is walked to the part
/// that does, since a grant above it would still hold the roots made there later. Where the way
/// to the folder passes a link the walk does not resolve, as a junction on Windows, the folder's
/// real path is walked too, so that a grant spelled either way is seen.
struct WalkedPrivateRoots<'a> {
    roots: &'a PrivateRoots,
    walked: Vec<WalkedPath>,
}

fn walk_private_roots(
    ctx: &GrantJudgeContext,
) -> Result<Option<WalkedPrivateRoots<'_>>, CoreError> {
    let Some(roots) = &ctx.private_roots else {
        return Ok(None);
    };
    let cannot = |e: std::io::Error| {
        CoreError::InvalidGrant(format!(
            "cannot verify the folder where private roots are made ({}): {e}",
            roots.folder.display()
        ))
    };
    let mut walked = vec![walk_host_path(&roots.folder, false, true).map_err(cannot)?];
    if let Some(real) = real_path(&roots.folder).filter(|real| *real != roots.folder) {
        walked.push(walk_host_path(&real, false, true).map_err(cannot)?);
    }
    Ok(Some(WalkedPrivateRoots { roots, walked }))
}

/// Refuse a grant that would let the program reach another run's private root:
/// - read-only or writable, the folder private roots are made in, or one that is or is inside
///   a private root there, save the call's own;
/// - writable, a folder above the folder private roots are made in, through which the program
///   could change or remove them.
///
/// A read-only grant of a folder above is allowed, and hides the private roots there.
fn check_reaches_no_private_root(
    grant: &HostGrant,
    walked: &WalkedPath,
    place: Option<&WalkedPrivateRoots<'_>>,
) -> Result<(), CoreError> {
    let Some(place) = place else {
        return Ok(());
    };
    let folder = &place.roots.folder;
    let reaches = |folder_walked: &WalkedPath| {
        if grant.writable {
            at_or_above(walked, folder_walked)
        } else {
            at(walked, folder_walked)
        }
    };
    if place.walked.iter().any(reaches) {
        let how = if grant.writable { "is or holds" } else { "is" };
        return Err(CoreError::InvalidGrant(format!(
            "grant '{}' {how} the folder where private roots are made ({}), so the program \
             could reach other runs' private roots; grant a folder inside it instead",
            grant.host_path.display(),
            folder.display()
        )));
    }
    if place.roots.own.as_ref() == Some(&grant.host_path) {
        return Ok(());
    }
    let prefix = place.roots.name_prefix.to_lowercase();
    if place.walked.iter().any(|folder_walked| {
        name_below(walked, folder_walked)
            .is_some_and(|name| name.to_lowercase().starts_with(&prefix))
    }) {
        return Err(CoreError::InvalidGrant(format!(
            "grant '{}' is or is inside a private root in {}, which is another run's alone",
            grant.host_path.display(),
            folder.display()
        )));
    }
    Ok(())
}

/// Whether `grant` is `folder` itself. Either may end in parts not made yet.
fn at(grant: &WalkedPath, folder: &WalkedPath) -> bool {
    let lower =
        |parts: &[String]| -> Vec<String> { parts.iter().map(|s| s.to_lowercase()).collect() };
    grant.chain.first() == folder.chain.first() && lower(&grant.missing) == lower(&folder.missing)
}

/// Whether `grant` is `folder` or a folder above it. Either may end in parts not made yet.
fn at_or_above(grant: &WalkedPath, folder: &WalkedPath) -> bool {
    let Some(&grant_leaf) = grant.chain.first() else {
        return true;
    };
    if grant.missing.is_empty() {
        return folder.chain.contains(&grant_leaf);
    }
    // A folder not made yet can be above only another that is not made yet, from the same
    // existing folder. Names are compared without case, as a case-blind filesystem would.
    let lower =
        |parts: &[String]| -> Vec<String> { parts.iter().map(|s| s.to_lowercase()).collect() };
    folder.chain.first() == Some(&grant_leaf)
        && lower(&folder.missing).starts_with(&lower(&grant.missing))
}

/// The name of the entry of `folder` that `grant` is or is inside, if `grant` is below `folder`.
/// The entry is found by identity, so a link or another spelling of the way there is no help.
fn name_below(grant: &WalkedPath, folder: &WalkedPath) -> Option<String> {
    if !folder.missing.is_empty() {
        return None;
    }
    let folder_id = *folder.chain.first()?;
    if grant.chain.first() == Some(&folder_id) {
        return grant.missing.first().cloned();
    }
    if !grant.chain.contains(&folder_id) {
        return None;
    }
    // The walk's existing path is the real one, links resolved, so its folders are the chain's.
    // The name is the entry's own, not the spelling the grant used, such as a short name.
    grant.existing_path.ancestors().find_map(|entry| {
        let parent = entry.parent()?;
        (path_identity(parent).ok()? == folder_id)
            .then(|| real_name(entry))
            .flatten()
    })
}

fn check_no_snapshot_in_use(
    grant: &HostGrant,
    walked: &WalkedPath,
    active_snapshot_chains: &[(FileIdentity, Vec<FileIdentity>)],
) -> Result<(), CoreError> {
    let Some(&grant_id) = walked.chain.first() else {
        return Err(CoreError::InvalidGrant(format!(
            "cannot resolve host identity for writable grant '{}'",
            grant.host_path.display()
        )));
    };
    let grant_ancestors: BTreeSet<FileIdentity> = walked.chain.iter().copied().collect();
    let overlaps_snap = if walked.missing.is_empty() {
        active_snapshot_chains
            .iter()
            .any(|(snap_leaf, snap_chain)| {
                grant_ancestors.contains(snap_leaf) || snap_chain.contains(&grant_id)
            })
    } else {
        active_snapshot_chains
            .iter()
            .any(|(snap_leaf, _)| grant_ancestors.contains(snap_leaf))
    };
    if overlaps_snap {
        return Err(CoreError::InvalidGrant(format!(
            "writable grant '{}' overlaps a snapshot folder in use",
            grant.host_path.display()
        )));
    }
    Ok(())
}

fn check_writable_walked(
    grant: &HostGrant,
    walked: &WalkedPath,
    protected: &[ProtectedDir],
    active_snapshot_chains: &[(FileIdentity, Vec<FileIdentity>)],
) -> Result<(), CoreError> {
    check_no_snapshot_in_use(grant, walked, active_snapshot_chains)?;
    for prot in protected {
        if paths_overlap(walked, &prot.walked) {
            return Err(CoreError::InvalidGrant(format!(
                "writable grant '{}' overlaps {}",
                grant.host_path.display(),
                prot.label
            )));
        }
    }
    Ok(())
}

/// Make the folders a walked path lacks, and return the identity of the last. On Unix each is for
/// this user alone: a root holds what a program wrote, so a folder made for one is not left open
/// to the machine's other users, whatever the process's umask would give. On Windows each takes
/// its parent's permissions. Each is made where the walk saw, from the folder the walk ended in,
/// and an entry that appeared there since the walk is taken only if it is this user's own folder.
fn create_missing_folders(walked: &WalkedPath) -> std::io::Result<FileIdentity> {
    let Some(&existing_id) = walked.chain.first() else {
        return Err(std::io::Error::new(
            std::io::ErrorKind::NotFound,
            "the folder the walk ended in has no identity",
        ));
    };
    crate::platform::make_private_dirs(&walked.existing_path, existing_id, &walked.missing)
}

/// Validate host grants and register writable grant identities for the lifetime of the returned guard.
///
/// Even when `ctx.explicit_cache_dir` is `None`, EVERY cache directory computable by this user's
/// processes (`$WASIVERSE_CACHE`, platform defaults, system cache, and passwd-database homes) is
/// judged so a guest given a writable grant cannot plant a `.cwasm` file loaded by a subsequent
/// process. Any missing writable root directory (`guest_path == "/"`) is created ONLY after every
/// grant passes validation, then re-walked and re-checked before registering its identity.
pub fn judge_host_grants(
    grants: &[HostGrant],
    ctx: &GrantJudgeContext,
) -> Result<ActiveGrantGuard, CoreError> {
    let (guard, _) = judge_host_grants_with_identities(grants, ctx)?;
    Ok(guard)
}

/// A grant that was judged: the folder it is, and what it must hide.
pub struct JudgedGrant {
    pub id: FileIdentity,
    /// The start of every private root's name, where the grant holds the folder they are made in.
    pub hides: Option<String>,
}

/// Validate host grants, register active writable grant identities, and return the exact verified
/// OS `FileIdentity` for each grant (in input order) so callers can verify the opened directory
/// handle matches the judged identity without a check-to-open race.
pub fn judge_host_grants_with_identities(
    grants: &[HostGrant],
    ctx: &GrantJudgeContext,
) -> Result<(ActiveGrantGuard, Vec<JudgedGrant>), CoreError> {
    // Only a writable grant is held against the protected folders, and to walk them takes a
    // large part of a short run's time.
    let protected = if grants.iter().any(|g| g.writable) {
        collect_protected_dirs(ctx)?
    } else {
        Vec::new()
    };
    // A call with no grant has nothing to judge, so a folder that cannot be walked stops no such
    // call.
    let private_roots = if grants.is_empty() {
        None
    } else {
        walk_private_roots(ctx)?
    };
    let active_snapshot_chains: Vec<(FileIdentity, Vec<FileIdentity>)> = process()
        .live_dirs
        .lock()
        .map(|reg| reg.active_snapshot_chains())
        .unwrap_or_default();

    let mut walked_entries: Vec<(&HostGrant, WalkedPath)> = Vec::with_capacity(grants.len());
    for grant in grants {
        let allow_missing = grant.guest_path == "/" && grant.writable;
        let walked = walk_host_path(&grant.host_path, true, allow_missing).map_err(|e| {
            CoreError::InvalidGrant(format!(
                "grant '{}' -> '{}': {e}",
                grant.host_path.display(),
                grant.guest_path
            ))
        })?;
        if walked.missing.is_empty() && !walked.existing_path.is_dir() {
            return Err(CoreError::InvalidGrant(format!(
                "grant '{}' is not a folder",
                grant.host_path.display()
            )));
        }
        check_reaches_no_private_root(grant, &walked, private_roots.as_ref())?;
        if grant.writable {
            check_writable_walked(grant, &walked, &protected, &active_snapshot_chains)?;
        }
        walked_entries.push((grant, walked));
    }

    // Create missing writable roots only after every grant passes validation, then re-walk.
    let mut final_entries: Vec<(&HostGrant, WalkedPath)> = Vec::with_capacity(walked_entries.len());
    for (grant, walked) in walked_entries {
        let final_walked = if grant.writable && !walked.missing.is_empty() {
            let made = create_missing_folders(&walked).map_err(|e| {
                CoreError::InvalidGrant(format!(
                    "cannot create the root folder '{}': {e}",
                    grant.host_path.display()
                ))
            })?;
            let created = walk_host_path(&grant.host_path, true, false).map_err(|e| {
                CoreError::InvalidGrant(format!(
                    "grant '{}' -> '{}': {e}",
                    grant.host_path.display(),
                    grant.guest_path
                ))
            })?;
            // The path must still name the folder just made, not one put in its place since.
            if created.chain.first() != Some(&made) {
                return Err(CoreError::InvalidGrant(format!(
                    "the root folder '{}' changed while it was made",
                    grant.host_path.display()
                )));
            }
            check_reaches_no_private_root(grant, &created, private_roots.as_ref())?;
            check_writable_walked(grant, &created, &protected, &active_snapshot_chains)?;
            created
        } else {
            walked
        };
        final_entries.push((grant, final_walked));
    }

    // Refuse any read-only grant whose directory is identical to or sits inside a writable grant,
    // because the guest could mutate the supposedly read-only files through the writable parent.
    for (ro_grant, ro_walked) in &final_entries {
        if ro_grant.writable {
            continue;
        }
        for (rw_grant, rw_walked) in &final_entries {
            if !rw_grant.writable {
                continue;
            }
            if let Some(&rw_id) = rw_walked.chain.first()
                && ro_walked.chain.contains(&rw_id)
            {
                return Err(CoreError::InvalidGrant(format!(
                    "read-only grant '{}' ('{}') is inside writable grant '{}' ('{}'); the program could change it through that grant",
                    ro_grant.guest_path,
                    ro_grant.host_path.display(),
                    rw_grant.guest_path,
                    rw_grant.host_path.display(),
                )));
            }
        }
    }

    let hidden = final_entries
        .iter()
        .map(|(_, walked)| names_to_hide(walked, private_roots.as_ref()));
    let hidden: Vec<Option<String>> = hidden.collect();
    let (guard, ids) = register_judged(&final_entries)?;
    Ok((
        guard,
        ids.into_iter()
            .zip(hidden)
            .map(|(id, hides)| JudgedGrant { id, hides })
            .collect(),
    ))
}

/// The start of every private root's name, when the grant is of a folder that holds the folder
/// they are made in.
fn names_to_hide(grant: &WalkedPath, place: Option<&WalkedPrivateRoots<'_>>) -> Option<String> {
    let place = place?;
    place
        .walked
        .iter()
        .any(|folder| at_or_above(grant, folder))
        .then(|| place.roots.name_prefix.clone())
}

/// Register the writable folders of the grants that were judged, and return every folder's identity.
/// A snapshot may have come into use since they were judged, so each is held against the snapshots
/// again, under the lock that registers it. Whichever of the two comes second sees the first.
fn register_judged(
    entries: &[(&HostGrant, WalkedPath)],
) -> Result<(ActiveGrantGuard, Vec<FileIdentity>), CoreError> {
    let mut writable_ids = Vec::new();
    let mut all_ids = Vec::with_capacity(entries.len());
    let mut reg = process().live_dirs.lock().unwrap();
    let snapshots = reg.active_snapshot_chains();
    for (grant, walked) in entries {
        let Some(&id) = walked.chain.first() else {
            return Err(CoreError::InvalidGrant(format!(
                "cannot resolve host identity for grant '{}'",
                grant.host_path.display()
            )));
        };
        if grant.writable {
            check_no_snapshot_in_use(grant, walked, &snapshots)?;
            writable_ids.push(id);
        }
        all_ids.push(id);
    }
    for id in &writable_ids {
        reg.register_writable(*id);
    }
    drop(reg);
    Ok((ActiveGrantGuard { writable_ids }, all_ids))
}

/// Judge a single snapshot directory against active writable grants and register it while active.
pub fn check_snapshot_dir_against_writable_grants(
    snapshot_dir: &Path,
) -> Result<SnapshotDirGuard, CoreError> {
    let walked = walk_host_path(snapshot_dir, true, true).map_err(|e| {
        CoreError::SnapshotMismatch(format!(
            "cannot verify the snapshot folder '{}': {e}",
            snapshot_dir.display()
        ))
    })?;
    let snap_chain: BTreeSet<FileIdentity> = walked.chain.iter().copied().collect();
    let mut reg = process().live_dirs.lock().unwrap();
    for wid in reg.active_writable_ids() {
        if snap_chain.contains(&wid) {
            return Err(CoreError::InvalidGrant(format!(
                "snapshot folder '{}' overlaps a writable grant in use",
                snapshot_dir.display()
            )));
        }
    }
    let Some(&dir_id) = walked.chain.first() else {
        return Err(CoreError::SnapshotMismatch(format!(
            "cannot resolve the identity of the snapshot folder '{}'",
            snapshot_dir.display()
        )));
    };
    reg.register_snapshot_dir(dir_id, walked.chain);
    Ok(SnapshotDirGuard { dir_id })
}

/// RAII guard unregistering an active snapshot directory on drop.
pub struct SnapshotDirGuard {
    dir_id: FileIdentity,
}

impl Drop for SnapshotDirGuard {
    fn drop(&mut self) {
        if let Ok(mut reg) = process().live_dirs.lock() {
            reg.unregister_snapshot_dir(self.dir_id);
        }
    }
}

/// Check that the cache folder a test lets a catalog other than the built-in one fill is none of
/// the default caches, the user's or the system's, and neither holds nor lies inside one. Only a
/// build with the feature `test-switches`, made for tests, has it.
#[cfg(feature = "test-switches")]
pub fn check_test_catalog_cache_dir(cache_path: &Path) -> Result<(), CoreError> {
    let walked_target = walk_host_path(cache_path, true, true).map_err(|e| {
        CoreError::InvalidGrant(format!(
            "cannot resolve the cache folder '{}' for a test catalog's compiled programs: {e}",
            cache_path.display()
        ))
    })?;
    let mut protected = all_computable_cache_dirs(None);
    protected.push(crate::platform::default_system_cache_dir());
    for prot in protected {
        let walked_prot = match walk_host_path(&prot, false, true) {
            Ok(w) => w,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => {
                return Err(CoreError::InvalidGrant(format!(
                    "cannot verify the protected cache folder '{}': {e}",
                    prot.display()
                )));
            }
        };
        if paths_overlap(&walked_target, &walked_prot) {
            return Err(CoreError::InvalidGrant(format!(
                "a test catalog's compiled programs cannot go into a folder that is or overlaps the default cache folder '{}'",
                prot.display()
            )));
        }
    }
    Ok(())
}

/// Determine whether a host path (`grant`, possibly with a missing tail) overlaps a
/// protected directory (`protected`, possibly with a missing tail).
pub fn paths_overlap(grant: &WalkedPath, protected: &WalkedPath) -> bool {
    let Some(&grant_leaf) = grant.chain.first() else {
        return true;
    };
    let Some(&prot_leaf) = protected.chain.first() else {
        return true;
    };
    match (grant.missing.is_empty(), protected.missing.is_empty()) {
        (true, true) => protected.chain.contains(&grant_leaf) || grant.chain.contains(&prot_leaf),
        (true, false) => {
            if protected.chain.contains(&grant_leaf) {
                return true;
            }
            missing_first_matches_existing_child(grant, protected, prot_leaf)
        }
        (false, true) => grant.chain.contains(&prot_leaf),
        (false, false) => {
            if grant_leaf == prot_leaf {
                let g_low: Vec<String> = grant.missing.iter().map(|s| s.to_lowercase()).collect();
                let p_low: Vec<String> =
                    protected.missing.iter().map(|s| s.to_lowercase()).collect();
                return g_low.starts_with(&p_low) || p_low.starts_with(&g_low);
            }
            missing_first_matches_existing_child(grant, protected, prot_leaf)
        }
    }
}

fn missing_first_matches_existing_child(
    grant: &WalkedPath,
    protected: &WalkedPath,
    prot_leaf: FileIdentity,
) -> bool {
    grant.chain.contains(&prot_leaf)
        && protected.missing.first().is_some_and(|prot_first| {
            grant
                .existing_path
                .strip_prefix(&protected.existing_path)
                .ok()
                .and_then(|rel| rel.components().next())
                .is_some_and(|first_comp| {
                    first_comp.as_os_str().to_string_lossy().to_lowercase()
                        == prot_first.to_lowercase()
                })
        })
}

#[cfg(all(test, unix))]
mod missing_folder_tests {
    use super::create_missing_folders;
    use crate::platform::walk_host_path;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn folders_made_for_a_root_are_for_this_user_alone() {
        let base = tempfile::tempdir().expect("a folder");
        let root = base.path().join("made").join("root");
        let walked = walk_host_path(&root, true, true).expect("the walk");
        assert_eq!(walked.missing, ["made", "root"]);
        let made = create_missing_folders(&walked).expect("the folders are made");
        assert_eq!(
            made,
            crate::platform::path_identity(&root).expect("its identity")
        );
        for folder in [base.path().join("made"), root] {
            let mode = std::fs::metadata(&folder)
                .expect("it is there")
                .permissions()
                .mode();
            assert_eq!(mode & 0o777, 0o700, "{}", folder.display());
        }
        // A folder another run made first is left as it is.
        create_missing_folders(&walked).expect("made twice");
    }

    #[test]
    fn a_link_put_where_a_folder_is_to_be_made_is_refused_and_not_followed() {
        let base = tempfile::tempdir().expect("a folder");
        let elsewhere = base.path().join("elsewhere");
        std::fs::create_dir(&elsewhere).expect("a folder");
        let root = base.path().join("made").join("root");
        let walked = walk_host_path(&root, true, true).expect("the walk");
        // Between the walk and the making, a link appears at the first name to be made.
        std::os::unix::fs::symlink(&elsewhere, base.path().join("made")).expect("a link");
        assert!(create_missing_folders(&walked).is_err());
        assert!(
            !elsewhere.join("root").exists(),
            "a folder was made through the link"
        );
    }

    #[test]
    fn a_folder_put_where_one_is_to_be_made_is_refused_unless_it_is_this_users_alone() {
        let base = tempfile::tempdir().expect("a folder");
        let root = base.path().join("made").join("root");
        let walked = walk_host_path(&root, true, true).expect("the walk");
        // Between the walk and the making, a folder others may change appears at the first name.
        // A folder another user made would be refused the same way: it is not this user's alone.
        let planted = base.path().join("made");
        std::fs::create_dir(&planted).expect("a folder");
        std::fs::set_permissions(&planted, std::fs::Permissions::from_mode(0o777)).expect("set");
        assert!(create_missing_folders(&walked).is_err());
        assert!(
            !root.exists(),
            "a folder was made inside a folder others may change"
        );
        // A file there is refused too.
        std::fs::remove_dir(&planted).expect("removed");
        std::fs::write(&planted, b"x").expect("a file");
        assert!(create_missing_folders(&walked).is_err());
    }

    #[test]
    fn a_parent_step_past_a_file_is_not_a_folder() {
        let base = tempfile::tempdir().expect("a folder");
        std::fs::write(base.path().join("a-file"), b"x").expect("a file");
        std::fs::create_dir(base.path().join("there")).expect("a folder");
        for last in ["missing", "there"] {
            let path = base.path().join("a-file").join("..").join(last);
            let refused = walk_host_path(&path, true, true).expect_err("a file has no parent step");
            assert_eq!(refused.raw_os_error(), Some(libc::ENOTDIR), "{last}");
        }
        assert!(!base.path().join("missing").exists());
    }
}

#[cfg(test)]
mod private_root_tests {
    use super::{GrantJudgeContext, PrivateRoots, judge_host_grants};
    use crate::config::HostGrant;
    use std::path::{Path, PathBuf};

    fn grant(host: &Path, writable: bool) -> HostGrant {
        HostGrant {
            host_path: host.to_path_buf(),
            guest_path: if writable { "/" } else { "/r" }.to_string(),
            writable,
        }
    }

    fn judge(folder: &Path, own: Option<PathBuf>) -> GrantJudgeContext {
        GrantJudgeContext {
            private_roots: Some(PrivateRoots {
                folder: folder.to_path_buf(),
                name_prefix: "wasiverse-root-".to_string(),
                own,
            }),
            ..GrantJudgeContext::default()
        }
    }

    fn refused(g: &HostGrant, ctx: &GrantJudgeContext, words: &str) {
        let e = judge_host_grants(std::slice::from_ref(g), ctx)
            .err()
            .unwrap_or_else(|| panic!("{} was granted", g.host_path.display()));
        assert!(e.to_string().contains(words), "{e}");
    }

    #[test]
    fn no_grant_is_or_holds_the_folder_private_roots_are_made_in_even_one_not_made_yet() {
        let base = tempfile::tempdir().expect("a folder");
        let temp = base.path().join("temp");
        let ctx = judge(&temp.join("roots"), None);
        let words = "the folder where private roots are made";
        // Writable, the folder and every folder above it are refused.
        refused(&grant(base.path(), true), &ctx, words);
        refused(&grant(&temp, true), &ctx, words);
        refused(&grant(&temp.join("roots"), true), &ctx, words);
        // A name not made yet is compared without case on every system, since whether the
        // folder it will be made in ignores case cannot be known from the name alone.
        refused(&grant(&base.path().join("TEMP"), true), &ctx, words);
        assert!(!temp.exists(), "a refused root was made");
        // Read-only, the folder itself is refused, by any spelling.
        std::fs::create_dir_all(temp.join("roots")).expect("the folder");
        refused(&grant(&temp.join("roots"), false), &ctx, words);
        refused(&grant(&temp.join("roots").join("."), false), &ctx, words);
        let other_case = base.path().join("TEMP").join("ROOTS");
        if other_case.exists() {
            // Where the file system ignores case, another case spells the same folder.
            refused(&grant(&other_case, false), &ctx, words);
        } else {
            // Where it heeds case, another case names another folder, which may be granted.
            std::fs::create_dir_all(&other_case).expect("a folder");
            judge_host_grants(&[grant(&other_case, false)], &ctx).expect("another folder");
        }
        // Read-only, a folder above it is a caller's choice to show all it holds.
        judge_host_grants(&[grant(base.path(), false)], &ctx).expect("granted");
        judge_host_grants(&[grant(&temp, false)], &ctx).expect("granted");
        std::fs::remove_dir_all(&temp).expect("removed");
        // A folder inside, or beside, may be granted, and a root there is made.
        for allowed in [
            temp.join("roots").join("inside"),
            base.path().join("beside"),
        ] {
            judge_host_grants(&[grant(&allowed, true)], &ctx).expect("granted");
            assert!(allowed.is_dir());
        }
        std::fs::create_dir(base.path().join("ro")).expect("a folder");
        judge_host_grants(&[grant(&base.path().join("ro"), false)], &ctx).expect("granted");
    }

    #[cfg(unix)]
    #[test]
    fn a_folder_for_roots_that_cannot_be_walked_refuses_grants_alone() {
        use std::os::unix::fs::PermissionsExt;
        let base = tempfile::tempdir().expect("a folder");
        let shut = base.path().join("shut");
        std::fs::create_dir_all(shut.join("temp")).expect("a folder");
        std::fs::create_dir(base.path().join("work")).expect("a folder");
        std::fs::set_permissions(&shut, std::fs::Permissions::from_mode(0o000)).expect("shut");
        let ctx = judge(&shut.join("temp"), None);
        let no_grants = judge_host_grants(&[], &ctx);
        let with_one = judge_host_grants(&[grant(&base.path().join("work"), false)], &ctx);
        std::fs::set_permissions(&shut, std::fs::Permissions::from_mode(0o700)).expect("open");
        no_grants.expect("a call with no grant has nothing to judge");
        let e = with_one
            .err()
            .expect("a grant that cannot be judged is refused");
        assert!(e.to_string().contains("cannot verify the folder"), "{e}");
    }

    #[test]
    fn no_grant_is_or_is_inside_another_runs_private_root_by_any_way_there() {
        let base = tempfile::tempdir().expect("a folder");
        let temp = base.path().join("temp");
        let other = temp.join("wasiverse-root-1-2-0");
        let own = temp.join("wasiverse-root-3-4-0");
        std::fs::create_dir_all(other.join("tmp")).expect("a root");
        std::fs::create_dir_all(&own).expect("a root");
        let ctx = judge(&temp, Some(own.clone()));
        let words = "is or is inside a private root";
        for writable in [false, true] {
            refused(&grant(&other, writable), &ctx, words);
            refused(&grant(&other.join("tmp"), writable), &ctx, words);
        }
        let other_case = temp.join("WASIVERSE-ROOT-1-2-0");
        if !other_case.exists() {
            // Where the file system heeds case, another case names another folder. A name there
            // is still read without case, since a folder that ignores case can sit on a system
            // that heeds it, so a folder so named is refused as a root.
            std::fs::create_dir(&other_case).expect("a folder");
        }
        refused(&grant(&other_case, false), &ctx, words);
        refused(&grant(&other.join("tmp").join(".."), false), &ctx, words);
        refused(&grant(&temp.join("wasiverse-root-new"), true), &ctx, words);
        assert!(
            !temp.join("wasiverse-root-new").exists(),
            "a refused root was made"
        );
        // The run's own root may be its root, and a folder beside the roots may be granted.
        judge_host_grants(&[grant(&own, true)], &ctx).expect("its own root");
        std::fs::create_dir(temp.join("work")).expect("a folder");
        judge_host_grants(&[grant(&temp.join("work"), true)], &ctx).expect("a folder beside");
    }
}

#[cfg(all(test, windows))]
mod missing_folder_tests_windows {
    use super::create_missing_folders;
    use crate::platform::{path_identity, walk_host_path};

    #[test]
    fn folders_are_made_where_the_walk_saw_and_a_file_put_there_is_refused() {
        let base = tempfile::tempdir().expect("a folder");
        let root = base.path().join("made").join("root");
        let walked = walk_host_path(&root, true, true).expect("the walk");
        let made = create_missing_folders(&walked).expect("the folders are made");
        assert_eq!(made, path_identity(&root).expect("its identity"));
        // A folder this user made before is taken as it is.
        assert_eq!(create_missing_folders(&walked).expect("made twice"), made);

        let other = base.path().join("other").join("root");
        let walked = walk_host_path(&other, true, true).expect("the walk");
        // Between the walk and the making, a file appears at the first name to be made.
        std::fs::write(base.path().join("other"), b"x").expect("a file");
        assert!(create_missing_folders(&walked).is_err());
    }
}

#[cfg(test)]
mod snapshot_race_tests {
    use super::*;

    /// A session can start from a snapshot between the moment a grant is judged and the moment it
    /// is registered. One of the two has to see the other.
    #[test]
    fn a_snapshot_opened_while_a_grant_is_judged_still_refuses_it() {
        let folder = tempfile::tempdir().unwrap();
        let snapshot = folder.path().join("snapshot");
        std::fs::create_dir(&snapshot).unwrap();
        let grant = HostGrant {
            host_path: folder.path().to_path_buf(),
            guest_path: "/work".to_string(),
            writable: true,
        };
        let judged = walk_host_path(&grant.host_path, true, false).unwrap();
        let in_use = check_snapshot_dir_against_writable_grants(&snapshot).unwrap();

        let entries = [(&grant, judged)];
        let Err(e) = register_judged(&entries) else {
            panic!("the program could write to a snapshot in use");
        };
        assert!(
            e.to_string().contains("overlaps a snapshot folder in use"),
            "{e}"
        );
        let id = entries[0].1.chain[0];
        assert!(!process().live_dirs.lock().unwrap().is_writable_active(&id));

        drop(in_use);
        let (guard, _) = register_judged(&entries).unwrap();
        assert!(process().live_dirs.lock().unwrap().is_writable_active(&id));
        drop(guard);
    }
}

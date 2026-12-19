#![forbid(unsafe_code)]
//! Host grant judge enforcing OS file-identity overlap refusal across every computable user
//! cache directory, artifact store directory, active snapshot directory, and missing-ancestor
//! protected directory.

use crate::config::HostGrant;
use crate::error::CoreError;
use crate::platform::{FileIdentity, WalkedPath, all_computable_cache_dirs, walk_host_path};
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

fn check_writable_walked(
    grant: &HostGrant,
    walked: &WalkedPath,
    protected: &[ProtectedDir],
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

/// Make the folders a walked path lacks. On Unix each is for this user alone: a root holds what
/// a program wrote, so a folder made for one is not left open to the machine's other users,
/// whatever the process's umask would give. On Windows each takes its parent's permissions.
fn create_missing_folders(walked: &WalkedPath) -> std::io::Result<()> {
    let mut path = walked.existing_path.clone();
    for part in &walked.missing {
        path.push(part);
        match crate::platform::create_private_dir(&path) {
            Ok(()) => {}
            // Another run made it first. The walk after this one judges what is there.
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(e),
        }
    }
    Ok(())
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

/// Validate host grants, register active writable grant identities, and return the exact verified
/// OS `FileIdentity` for each grant (in input order) so callers can verify the opened directory
/// handle matches the judged identity without a check-to-open race.
pub fn judge_host_grants_with_identities(
    grants: &[HostGrant],
    ctx: &GrantJudgeContext,
) -> Result<(ActiveGrantGuard, Vec<FileIdentity>), CoreError> {
    let protected = collect_protected_dirs(ctx)?;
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
        if grant.writable {
            check_writable_walked(grant, &walked, &protected, &active_snapshot_chains)?;
        }
        walked_entries.push((grant, walked));
    }

    // Create missing writable roots only after every grant passes validation, then re-walk.
    let mut final_entries: Vec<(&HostGrant, WalkedPath)> = Vec::with_capacity(walked_entries.len());
    for (grant, walked) in walked_entries {
        let final_walked = if grant.writable && !walked.missing.is_empty() {
            create_missing_folders(&walked).map_err(|e| {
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

    let mut writable_ids = Vec::new();
    let mut all_ids = Vec::with_capacity(final_entries.len());
    for (grant, walked) in &final_entries {
        let Some(&id) = walked.chain.first() else {
            return Err(CoreError::InvalidGrant(format!(
                "cannot resolve host identity for grant '{}'",
                grant.host_path.display()
            )));
        };
        if grant.writable {
            writable_ids.push(id);
        }
        all_ids.push(id);
    }

    if let Ok(mut reg) = process().live_dirs.lock() {
        for id in &writable_ids {
            reg.register_writable(*id);
        }
    }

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

/// Verify that an explicit test cache directory for an unattested custom manifest does not target
/// or overlap any computable default user cache or the default system guarded `.cwasm` cache.
pub fn check_unattested_cache_dir(cache_path: &Path) -> Result<(), CoreError> {
    let walked_target = walk_host_path(cache_path, true, true).map_err(|e| {
        CoreError::InvalidGrant(format!(
            "cannot resolve cache_dir '{}' for an unattested catalog: {e}",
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
                "an unattested catalog cannot use or overlap the protected cache folder '{}'",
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
        create_missing_folders(&walked).expect("the folders are made");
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
}

#![forbid(unsafe_code)]
//! A caller tests its own provider by handing it requests it builds, as the engine would: every
//! kind of request has a constructor, and a request built by one is matched back by its fields.

use std::sync::Mutex;

use wasiverse::{
    AccessMode, FdFlags, FsError, FsReply, FsRequest, HandleFileProvider, OpenFlags, TimeSpec,
    WriteTarget,
};

/// A provider that keeps each request it is served and answers each with nothing.
#[derive(Default)]
struct Kept(Mutex<Vec<FsRequest>>);

impl HandleFileProvider for Kept {
    fn serve(&self, request: FsRequest) -> Result<FsReply, FsError> {
        self.0.lock().unwrap().push(request);
        Ok(FsReply::Unit)
    }
}

/// The one request `provider` was served after `request`.
fn served(provider: &Kept, request: FsRequest) -> FsRequest {
    assert_eq!(provider.serve(request).unwrap(), FsReply::Unit);
    provider.0.lock().unwrap().pop().unwrap()
}

#[test]
fn a_caller_builds_every_kind_of_request_to_test_its_provider() {
    let p = Kept::default();
    let mut open_flags = OpenFlags::default();
    open_flags.create = true;
    let mut fd_flags = FdFlags::default();
    fd_flags.append = true;

    let r = served(
        &p,
        FsRequest::open(
            1,
            "a.txt",
            true,
            false,
            open_flags,
            AccessMode::ReadWrite,
            fd_flags,
        ),
    );
    assert_eq!(r.method_name(), "open");
    let FsRequest::Open {
        mount_id,
        path,
        folder_only,
        follow_symlinks,
        open_flags: flags,
        access,
        fd_flags: fd,
        ..
    } = r
    else {
        panic!("not an open: {r:?}");
    };
    assert_eq!(
        (mount_id, path.as_str(), folder_only, follow_symlinks),
        (1, "a.txt", true, false)
    );
    assert_eq!(
        (flags, access, fd),
        (open_flags, AccessMode::ReadWrite, fd_flags)
    );

    let r = served(&p, FsRequest::read_at(2, 3, 4, 5));
    let FsRequest::ReadAt {
        mount_id,
        handle,
        offset,
        max_bytes,
        ..
    } = r
    else {
        panic!("not a read: {r:?}");
    };
    assert_eq!((mount_id, handle, offset, max_bytes), (2, 3, 4, 5));

    let r = served(&p, FsRequest::write(2, 3, WriteTarget::At(9), b"bytes"));
    let FsRequest::Write {
        mount_id,
        handle,
        target,
        data,
        ..
    } = r
    else {
        panic!("not a write: {r:?}");
    };
    assert_eq!((mount_id, handle, target), (2, 3, WriteTarget::At(9)));
    assert_eq!(data, b"bytes");

    let r = served(&p, FsRequest::set_size(2, 3, 10));
    let FsRequest::SetSize {
        mount_id,
        handle,
        size,
        ..
    } = r
    else {
        panic!("not a set_size: {r:?}");
    };
    assert_eq!((mount_id, handle, size), (2, 3, 10));

    let r = served(&p, FsRequest::set_flags(2, 3, fd_flags));
    let FsRequest::SetFlags {
        mount_id,
        handle,
        fd_flags: fd,
        ..
    } = r
    else {
        panic!("not a set_flags: {r:?}");
    };
    assert_eq!((mount_id, handle, fd), (2, 3, fd_flags));

    let r = served(&p, FsRequest::stat_handle(2, 3));
    let FsRequest::StatHandle {
        mount_id, handle, ..
    } = r
    else {
        panic!("not a stat_handle: {r:?}");
    };
    assert_eq!((mount_id, handle), (2, 3));

    let r = served(&p, FsRequest::sync(2, 3, true));
    let FsRequest::Sync {
        mount_id,
        handle,
        data_only,
        ..
    } = r
    else {
        panic!("not a sync: {r:?}");
    };
    assert_eq!((mount_id, handle, data_only), (2, 3, true));

    let r = served(&p, FsRequest::close(2, 3, true));
    let FsRequest::Close {
        mount_id,
        handle,
        commit,
        ..
    } = r
    else {
        panic!("not a close: {r:?}");
    };
    assert_eq!((mount_id, handle, commit), (2, 3, true));

    let r = served(
        &p,
        FsRequest::readdir_page(2, 3, Some("next".to_string()), 64),
    );
    let FsRequest::ReaddirPage {
        mount_id,
        handle,
        cursor,
        max_entries,
        ..
    } = r
    else {
        panic!("not a readdir_page: {r:?}");
    };
    assert_eq!(
        (mount_id, handle, cursor.as_deref(), max_entries),
        (2, 3, Some("next"), 64)
    );

    let r = served(&p, FsRequest::stat_path(4, "b", true));
    let FsRequest::StatPath {
        mount_id,
        path,
        follow_symlinks,
        ..
    } = r
    else {
        panic!("not a stat_path: {r:?}");
    };
    assert_eq!((mount_id, path.as_str(), follow_symlinks), (4, "b", true));

    let r = served(&p, FsRequest::mkdir(4, "dir"));
    let FsRequest::Mkdir { mount_id, path, .. } = r else {
        panic!("not a mkdir: {r:?}");
    };
    assert_eq!((mount_id, path.as_str()), (4, "dir"));

    let r = served(&p, FsRequest::remove(4, "gone.txt"));
    let FsRequest::Remove { mount_id, path, .. } = r else {
        panic!("not a remove: {r:?}");
    };
    assert_eq!((mount_id, path.as_str()), (4, "gone.txt"));

    let r = served(&p, FsRequest::rmdir(4, "empty"));
    let FsRequest::Rmdir { mount_id, path, .. } = r else {
        panic!("not a rmdir: {r:?}");
    };
    assert_eq!((mount_id, path.as_str()), (4, "empty"));

    let r = served(&p, FsRequest::rename(4, "old", "new"));
    let FsRequest::Rename {
        mount_id,
        old_path,
        new_path,
        ..
    } = r
    else {
        panic!("not a rename: {r:?}");
    };
    assert_eq!(
        (mount_id, old_path.as_str(), new_path.as_str()),
        (4, "old", "new")
    );

    let r = served(
        &p,
        FsRequest::set_times(
            4,
            Some("t".to_string()),
            None,
            false,
            TimeSpec::Now,
            TimeSpec::TimestampNs(7),
        ),
    );
    let FsRequest::SetTimes {
        mount_id,
        path,
        handle,
        follow_symlinks,
        atim,
        mtim,
        ..
    } = r
    else {
        panic!("not a set_times: {r:?}");
    };
    assert_eq!(
        (mount_id, path.as_deref(), handle, follow_symlinks),
        (4, Some("t"), None, false)
    );
    assert_eq!((atim, mtim), (TimeSpec::Now, TimeSpec::TimestampNs(7)));

    let r = served(
        &p,
        FsRequest::set_times(4, None, Some(3), true, TimeSpec::Omit, TimeSpec::Now),
    );
    let FsRequest::SetTimes { path, handle, .. } = r else {
        panic!("not a set_times: {r:?}");
    };
    assert_eq!((path, handle), (None, Some(3)));

    let r = served(&p, FsRequest::readlink(4, "l"));
    let FsRequest::Readlink { mount_id, path, .. } = r else {
        panic!("not a readlink: {r:?}");
    };
    assert_eq!((mount_id, path.as_str()), (4, "l"));

    let r = served(&p, FsRequest::symlink(4, "target", "l"));
    let FsRequest::Symlink {
        mount_id,
        target,
        link_path,
        ..
    } = r
    else {
        panic!("not a symlink: {r:?}");
    };
    assert_eq!(
        (mount_id, target.as_str(), link_path.as_str()),
        (4, "target", "l")
    );

    let r = served(&p, FsRequest::link(4, "a", "b", true));
    let FsRequest::Link {
        mount_id,
        old_path,
        new_path,
        follow_symlinks,
        ..
    } = r
    else {
        panic!("not a link: {r:?}");
    };
    assert_eq!(
        (
            mount_id,
            old_path.as_str(),
            new_path.as_str(),
            follow_symlinks
        ),
        (4, "a", "b", true)
    );
}

#[test]
fn each_constructor_makes_the_kind_its_name_says() {
    let fd = FdFlags::default();
    let requests = [
        FsRequest::open(
            0,
            "a",
            false,
            true,
            OpenFlags::default(),
            AccessMode::ReadOnly,
            fd,
        ),
        FsRequest::read_at(0, 1, 0, 1),
        FsRequest::write(0, 1, WriteTarget::Append, vec![1u8]),
        FsRequest::set_size(0, 1, 0),
        FsRequest::set_flags(0, 1, fd),
        FsRequest::stat_handle(0, 1),
        FsRequest::sync(0, 1, false),
        FsRequest::close(0, 1, false),
        FsRequest::readdir_page(0, 1, None, 1),
        FsRequest::stat_path(0, "a", false),
        FsRequest::mkdir(0, "a"),
        FsRequest::remove(0, "a"),
        FsRequest::rmdir(0, "a"),
        FsRequest::rename(0, "a", "b"),
        FsRequest::set_times(0, None, Some(1), false, TimeSpec::Omit, TimeSpec::Omit),
        FsRequest::readlink(0, "a"),
        FsRequest::symlink(0, "a", "b"),
        FsRequest::link(0, "a", "b", false),
    ];
    let names: Vec<&str> = requests.iter().map(FsRequest::method_name).collect();
    assert_eq!(
        names,
        [
            "open",
            "read_at",
            "write",
            "set_size",
            "set_flags",
            "stat_handle",
            "sync",
            "close",
            "readdir_page",
            "stat_path",
            "mkdir",
            "remove",
            "rmdir",
            "rename",
            "set_times",
            "readlink",
            "symlink",
            "link",
        ]
    );
}

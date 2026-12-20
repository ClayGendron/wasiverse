;; Opens the first preopen's own folder and reads its listing in one `fd_readdir` into a buffer
;; of 1 MiB, so the adapter is asked page after page. Writes the bytes the listing filled to
;; stdout, four bytes, little-endian, and exits with the errno of the read.
(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_readdir"
    (func $readdir (param i32 i32 i32 i64 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write"
    (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
  (memory (export "memory") 32)
  (data (i32.const 16) ".")
  (func (export "_start")
    (local $rc i32)
    ;; `.` as a folder (O_DIRECTORY), with the right to read its listing alone, since the mount
    ;; is read-only, its descriptor at 32.
    (local.set $rc
      (call $path_open (i32.const 3) (i32.const 1) (i32.const 16) (i32.const 1) (i32.const 2)
        (i64.const 16384) (i64.const 0) (i32.const 0) (i32.const 32)))
    (if (local.get $rc) (then (call $exit (local.get $rc))))
    (local.set $rc
      (call $readdir (i32.load (i32.const 32)) (i32.const 65536) (i32.const 1048576)
        (i64.const 0) (i32.const 40)))
    (i32.store (i32.const 0) (i32.const 40))
    (i32.store (i32.const 4) (i32.const 4))
    (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))
    (call $exit (local.get $rc))))

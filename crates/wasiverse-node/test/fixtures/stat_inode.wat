;; Stats `a` on the first preopen, writes its inode number and size to stdout, eight bytes each,
;; little-endian, as the program reads them, and exits with the stat's errno.
(module
  (import "wasi_snapshot_preview1" "path_filestat_get"
    (func $stat (param i32 i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write"
    (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
  (memory (export "memory") 1)
  (data (i32.const 16) "a")
  (func (export "_start")
    (local $rc i32)
    (local.set $rc
      (call $stat (i32.const 3) (i32.const 0) (i32.const 16) (i32.const 1) (i32.const 64)))
    ;; The inode at 72 and, eight bytes on, nlink then size at 96: write 72..80 and 96..104.
    (i64.store (i32.const 80) (i64.load (i32.const 96)))
    (i32.store (i32.const 0) (i32.const 72))
    (i32.store (i32.const 4) (i32.const 16))
    (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))
    (call $exit (local.get $rc))))

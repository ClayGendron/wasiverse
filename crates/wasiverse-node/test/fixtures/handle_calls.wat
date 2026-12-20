;; Opens `f` in the mount at fd 3 to read and write, then reads, writes, stats, and syncs it,
;; and leaves it open for the run's end to close. Writes to stdout the errno of the open and of
;; each call after it, as five 4-byte numbers.
(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_filestat_get" (func $fstat (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_sync" (func $fd_sync (param i32) (result i32)))
  (memory (export "memory") 1)
  (data (i32.const 100) "f")
  (data (i32.const 500) "hi")
  (func (export "_start")
    (local $fd i32)
    ;; The rights to read, write, sync, and stat.
    (i32.store (i32.const 700) (call $path_open (i32.const 3) (i32.const 0) (i32.const 100)
      (i32.const 1) (i32.const 0) (i64.const 2097234) (i64.const 0) (i32.const 0) (i32.const 200)))
    (local.set $fd (i32.load (i32.const 200)))
    (i32.store (i32.const 300) (i32.const 400))
    (i32.store (i32.const 304) (i32.const 8))
    (i32.store (i32.const 704) (call $fd_read (local.get $fd) (i32.const 300) (i32.const 1) (i32.const 308)))
    (i32.store (i32.const 320) (i32.const 500))
    (i32.store (i32.const 324) (i32.const 2))
    (i32.store (i32.const 708) (call $fd_write (local.get $fd) (i32.const 320) (i32.const 1) (i32.const 328)))
    (i32.store (i32.const 712) (call $fstat (local.get $fd) (i32.const 800)))
    (i32.store (i32.const 716) (call $fd_sync (local.get $fd)))
    (i32.store (i32.const 900) (i32.const 700))
    (i32.store (i32.const 904) (i32.const 20))
    (drop (call $fd_write (i32.const 1) (i32.const 900) (i32.const 1) (i32.const 908)))))

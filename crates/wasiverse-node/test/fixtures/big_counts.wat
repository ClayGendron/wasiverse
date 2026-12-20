;; Opens `f` in the mount at fd 3 to read and write, then asks for counts small and past 2^53:
;; times 5 and 2^62 on the open file, times 0 by path, writes, a read, and cuts at offsets just
;; under, at, and past 2^53. Writes to stdout the errno of each call, and the read's count, as
;; eleven 4-byte numbers.
(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_filestat_set_times"
    (func $fd_times (param i32 i64 i64 i32) (result i32)))
  (import "wasi_snapshot_preview1" "path_filestat_set_times"
    (func $path_times (param i32 i32 i32 i32 i64 i64 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_pwrite"
    (func $fd_pwrite (param i32 i32 i32 i64 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_pread"
    (func $fd_pread (param i32 i32 i32 i64 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_filestat_set_size"
    (func $fd_size (param i32 i64) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (data (i32.const 100) "f")
  (data (i32.const 500) "x")
  (func (export "_start")
    (local $fd i32)
    ;; Every right.
    (i32.store (i32.const 700) (call $path_open (i32.const 3) (i32.const 0) (i32.const 100)
      (i32.const 1) (i32.const 0) (i64.const 536870911) (i64.const 0) (i32.const 0) (i32.const 200)))
    (local.set $fd (i32.load (i32.const 200)))
    ;; One byte to write at 320, four to read into at 400.
    (i32.store (i32.const 320) (i32.const 500))
    (i32.store (i32.const 324) (i32.const 1))
    (i32.store (i32.const 300) (i32.const 400))
    (i32.store (i32.const 304) (i32.const 4))
    ;; atim 5 and mtim 2^62, both set (ATIM | MTIM).
    (i32.store (i32.const 704) (call $fd_times (local.get $fd)
      (i64.const 5) (i64.const 4611686018427387904) (i32.const 5)))
    ;; Times 0 by path.
    (i32.store (i32.const 708) (call $path_times (i32.const 3) (i32.const 0) (i32.const 100)
      (i32.const 1) (i64.const 0) (i64.const 0) (i32.const 5)))
    ;; A byte written whose end is 2^53 - 1, then one at 2^53, and one at 2^64 - 1.
    (i32.store (i32.const 712) (call $fd_pwrite (local.get $fd) (i32.const 320) (i32.const 1)
      (i64.const 9007199254740990) (i32.const 328)))
    (i32.store (i32.const 716) (call $fd_pwrite (local.get $fd) (i32.const 320) (i32.const 1)
      (i64.const 9007199254740992) (i32.const 328)))
    (i32.store (i32.const 720) (call $fd_pwrite (local.get $fd) (i32.const 320) (i32.const 1)
      (i64.const -1) (i32.const 328)))
    ;; A read at 2^53, whose count is kept too.
    (i32.store (i32.const 332) (i32.const 77))
    (i32.store (i32.const 724) (call $fd_pread (local.get $fd) (i32.const 300) (i32.const 1)
      (i64.const 9007199254740992) (i32.const 332)))
    (i32.store (i32.const 728) (i32.load (i32.const 332)))
    ;; Cuts to 2^53 - 1 and to 2^53.
    (i32.store (i32.const 732) (call $fd_size (local.get $fd) (i64.const 9007199254740991)))
    (i32.store (i32.const 736) (call $fd_size (local.get $fd) (i64.const 9007199254740992)))
    ;; A read at 0, which a provider is asked.
    (i32.store (i32.const 740) (call $fd_pread (local.get $fd) (i32.const 300) (i32.const 1)
      (i64.const 0) (i32.const 332)))
    (i32.store (i32.const 900) (i32.const 700))
    (i32.store (i32.const 904) (i32.const 44))
    (drop (call $fd_write (i32.const 1) (i32.const 900) (i32.const 1) (i32.const 908)))))

;; Creates `grow.bin` in the mount at fd 3, appends 64 KiB of "x" as many times as its first
;; argument says, in decimal, and closes it. Writes to stdout the count of writes that succeeded
;; and the errno of the first that failed, or 0, as two 4-byte numbers.
(module
  (import "wasi_snapshot_preview1" "args_sizes_get" (func $args_sizes (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "args_get" (func $args_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
  (memory (export "memory") 3)
  (data (i32.const 100) "grow.bin")
  (func (export "_start")
    (local $p i32)
    (local $c i32)
    (local $want i32)
    (local $done i32)
    (local $err i32)
    ;; argv pointers at 1024, their text at 2048; the count is argv[1] in decimal.
    (drop (call $args_sizes (i32.const 200) (i32.const 204)))
    (drop (call $args_get (i32.const 1024) (i32.const 2048)))
    (local.set $p (i32.load (i32.const 1028)))
    (block $end
      (loop $digit
        (local.set $c (i32.load8_u (local.get $p)))
        (br_if $end (i32.lt_u (local.get $c) (i32.const 48)))
        (br_if $end (i32.gt_u (local.get $c) (i32.const 57)))
        (local.set $want
          (i32.add (i32.mul (local.get $want) (i32.const 10)) (i32.sub (local.get $c) (i32.const 48))))
        (local.set $p (i32.add (local.get $p) (i32.const 1)))
        (br $digit)))
    ;; O_CREAT | O_TRUNC, the right to write.
    (local.set $err (call $path_open (i32.const 3) (i32.const 0) (i32.const 100) (i32.const 8)
      (i32.const 9) (i64.const 64) (i64.const 0) (i32.const 0) (i32.const 300)))
    (if (i32.eqz (local.get $err))
      (then
        (memory.fill (i32.const 65536) (i32.const 120) (i32.const 65536))
        (i32.store (i32.const 400) (i32.const 65536))
        (i32.store (i32.const 404) (i32.const 65536))
        (block $stop
          (loop $more
            (br_if $stop (i32.ge_u (local.get $done) (local.get $want)))
            (local.set $err
              (call $fd_write (i32.load (i32.const 300)) (i32.const 400) (i32.const 1) (i32.const 408)))
            (br_if $stop (local.get $err))
            (local.set $done (i32.add (local.get $done) (i32.const 1)))
            (br $more)))
        (drop (call $fd_close (i32.load (i32.const 300))))))
    (i32.store (i32.const 500) (local.get $done))
    (i32.store (i32.const 504) (local.get $err))
    (i32.store (i32.const 600) (i32.const 500))
    (i32.store (i32.const 604) (i32.const 8))
    (drop (call $fd_write (i32.const 1) (i32.const 600) (i32.const 1) (i32.const 608)))))

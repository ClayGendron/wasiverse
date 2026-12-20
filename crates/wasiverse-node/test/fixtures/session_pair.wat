;; A session program whose every turn opens `a.txt` in its folder `/one` and writes "A" to it,
;; then opens `r.txt` in its folder `/two` and reads a byte of it. A read that fails leaves the
;; program spinning until it is stopped. One that does not returns, with both files still open.
(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_get" (func $prestat_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_dir_name"
    (func $prestat_name (param i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (global $heap (mut i32) (i32.const 4096))
  (data (i32.const 64) "a.txt")
  (data (i32.const 72) "r.txt")
  (data (i32.const 80) "A")
  (func (export "_initialize"))
  (func (export "host_alloc") (param $len i32) (result i32)
    (local $ptr i32)
    (local.set $ptr (global.get $heap))
    (global.set $heap (i32.add (local.get $ptr) (local.get $len)))
    (local.get $ptr))
  (func (export "checkpoint") (param $mode i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) (i32.const 0))
  ;; The descriptor of the preopened folder whose four-byte name is `$name`.
  (func $dir (param $name i32) (result i32)
    (local $fd i32)
    (local.set $fd (i32.const 3))
    (block $found
      (loop $next
        (if (i32.eqz (call $prestat_get (local.get $fd) (i32.const 200)))
          (then
            (if (i32.eq (i32.load (i32.const 204)) (i32.const 4))
              (then
                (drop (call $prestat_name (local.get $fd) (i32.const 220) (i32.const 4)))
                (br_if $found (i32.eq (i32.load (i32.const 220)) (local.get $name)))))))
        (local.set $fd (i32.add (local.get $fd) (i32.const 1)))
        (br_if $next (i32.lt_u (local.get $fd) (i32.const 32)))
        (unreachable)))
    (local.get $fd))
  (func $open (param $dir i32) (param $name i32) (param $oflags i32) (param $rights i64)
    (result i32)
    (drop (call $path_open (local.get $dir) (i32.const 0) (local.get $name) (i32.const 5)
      (local.get $oflags) (local.get $rights) (i64.const 0) (i32.const 0) (i32.const 24)))
    (i32.load (i32.const 24)))
  (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
    (local $a i32)
    (local $r i32)
    ;; "/one" and "/two", as four bytes read little-endian.
    (local.set $a (call $open (call $dir (i32.const 0x656e6f2f)) (i32.const 64) (i32.const 9)
      (i64.const 66)))
    (i32.store (i32.const 0) (i32.const 80))
    (i32.store (i32.const 4) (i32.const 1))
    (drop (call $fd_write (local.get $a) (i32.const 0) (i32.const 1) (i32.const 16)))
    (local.set $r (call $open (call $dir (i32.const 0x6f77742f)) (i32.const 72) (i32.const 0)
      (i64.const 2)))
    (i32.store (i32.const 0) (i32.const 300))
    (i32.store (i32.const 4) (i32.const 1))
    (if (call $fd_read (local.get $r) (i32.const 0) (i32.const 1) (i32.const 16))
      (then (loop $spin (br $spin))))
    (i32.const 0)))

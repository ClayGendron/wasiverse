;; A session program whose every turn opens `a.txt`, `b.txt`, and `c.txt` in its folder `/work`,
;; writes "A", "B", and "C" to them, and returns with all three still open. A turn whose first
;; byte is `q` quits instead.
(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_get" (func $prestat_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_dir_name"
    (func $prestat_name (param i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (global $heap (mut i32) (i32.const 4096))
  (data (i32.const 64) "a.txt")
  (data (i32.const 72) "b.txt")
  (data (i32.const 80) "A")
  (data (i32.const 88) "B")
  (data (i32.const 96) "c.txt")
  (data (i32.const 104) "C")
  (func (export "_initialize"))
  (func (export "host_alloc") (param $len i32) (result i32)
    (local $ptr i32)
    (local.set $ptr (global.get $heap))
    (global.set $heap (i32.add (local.get $ptr) (local.get $len)))
    (local.get $ptr))
  (func (export "checkpoint") (param $mode i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) (i32.const 0))
  (func $work (result i32)
    (local $fd i32)
    (local.set $fd (i32.const 3))
    (block $found
      (loop $next
        (if (i32.eqz (call $prestat_get (local.get $fd) (i32.const 200)))
          (then
            (if (i32.eq (i32.load (i32.const 204)) (i32.const 5))
              (then
                (drop (call $prestat_name (local.get $fd) (i32.const 220) (i32.const 5)))
                (br_if $found
                  (i32.and
                    (i32.eq (i32.load (i32.const 220)) (i32.const 0x726f772f))
                    (i32.eq (i32.load8_u (i32.const 224)) (i32.const 107))))))))
        (local.set $fd (i32.add (local.get $fd) (i32.const 1)))
        (br_if $next (i32.lt_u (local.get $fd) (i32.const 32)))
        (unreachable)))
    (local.get $fd))
  (func $put (param $name i32) (param $data i32)
    (local $fd i32)
    (drop (call $path_open (call $work) (i32.const 0) (local.get $name) (i32.const 5)
      (i32.const 9) (i64.const 66) (i64.const 0) (i32.const 0) (i32.const 24)))
    (local.set $fd (i32.load (i32.const 24)))
    (i32.store (i32.const 0) (local.get $data))
    (i32.store (i32.const 4) (i32.const 1))
    (drop (call $fd_write (local.get $fd) (i32.const 0) (i32.const 1) (i32.const 16))))
  (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
    (call $put (i32.const 64) (i32.const 80))
    (call $put (i32.const 72) (i32.const 88))
    (call $put (i32.const 96) (i32.const 104))
    (if (i32.eq (i32.load8_u (local.get $ptr)) (i32.const 113)) (then (return (i32.const 263))))
    (i32.const 0)))

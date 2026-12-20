;; A session program whose every turn opens `out.txt` in its folder `/work` to write, writes
;; "saved", and then ends as the turn's first byte says. `n` returns, `x` calls `proc_exit(3)`,
;; `q` quits, `s` quits with a shutdown that calls `proc_exit(0)`, `t` traps, and any other byte
;; spins until a limit stops it.
(module
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_get" (func $prestat_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_dir_name"
    (func $prestat_name (param i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
  (memory (export "memory") 1)
  (global $heap (mut i32) (i32.const 4096))
  (global $exit_at_shutdown (mut i32) (i32.const 0))
  (data (i32.const 64) "out.txt")
  (data (i32.const 80) "saved")
  (func (export "_initialize"))
  (func (export "host_alloc") (param $len i32) (result i32)
    (local $ptr i32)
    (local.set $ptr (global.get $heap))
    (global.set $heap (i32.add (local.get $ptr) (local.get $len)))
    (local.get $ptr))
  (func (export "checkpoint") (param $mode i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32)
    (if (global.get $exit_at_shutdown) (then (call $proc_exit (i32.const 0))))
    (i32.const 0))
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
  (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
    (local $ch i32)
    (local $fd i32)
    (local.set $ch (i32.load8_u (local.get $ptr)))
    (drop (call $path_open (call $work) (i32.const 0) (i32.const 64) (i32.const 7)
      (i32.const 9) (i64.const 66) (i64.const 0) (i32.const 0) (i32.const 24)))
    (local.set $fd (i32.load (i32.const 24)))
    (i32.store (i32.const 0) (i32.const 80))
    (i32.store (i32.const 4) (i32.const 5))
    (drop (call $fd_write (local.get $fd) (i32.const 0) (i32.const 1) (i32.const 16)))
    (if (i32.eq (local.get $ch) (i32.const 110)) (then (return (i32.const 0))))
    (if (i32.eq (local.get $ch) (i32.const 120)) (then (call $proc_exit (i32.const 3))))
    (if (i32.eq (local.get $ch) (i32.const 113)) (then (return (i32.const 263))))
    (if (i32.eq (local.get $ch) (i32.const 115))
      (then
        (global.set $exit_at_shutdown (i32.const 1))
        (return (i32.const 263))))
    (if (i32.eq (local.get $ch) (i32.const 116)) (then (unreachable)))
    (loop $spin (br $spin))
    (i32.const 0)))

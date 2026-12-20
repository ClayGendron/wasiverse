;; A program that sets the sizes of files in its folder `/m`, from a script of byte pairs: a
;; file's one-letter name, then a digit, for a size of a hundred bytes each. `a6b0` makes `a`
;; 600 bytes long and `b` empty. For each pair it writes one byte to stdout, the errno of the
;; change, 0 when it held. A run takes the script as its first argument, and a session's turn
;; as its code, so Python, Node, and Rust drive it alike.
(module
  (import "wasi_snapshot_preview1" "args_sizes_get"
    (func $args_sizes_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "args_get" (func $args_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_filestat_set_size"
    (func $set_size (param i32 i64) (result i32)))
  (import "wasi_snapshot_preview1" "fd_close" (func $fd_close (param i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_get" (func $prestat_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_dir_name"
    (func $prestat_name (param i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (global $heap (mut i32) (i32.const 8192))
  (func (export "_initialize"))
  (func (export "host_alloc") (param $len i32) (result i32)
    (local $ptr i32)
    (local.set $ptr (global.get $heap))
    (global.set $heap (i32.add (local.get $ptr) (local.get $len)))
    (local.get $ptr))
  (func (export "checkpoint") (param $mode i32) (result i32) (i32.const 0))
  (func (export "shutdown") (result i32) (i32.const 0))
  ;; The descriptor of the preopened folder `/m`.
  (func $dir (result i32)
    (local $fd i32)
    (local.set $fd (i32.const 3))
    (block $found
      (loop $next
        (if (i32.eqz (call $prestat_get (local.get $fd) (i32.const 200)))
          (then
            (if (i32.eq (i32.load (i32.const 204)) (i32.const 2))
              (then
                (drop (call $prestat_name (local.get $fd) (i32.const 220) (i32.const 2)))
                (br_if $found (i32.eq (i32.load16_u (i32.const 220)) (i32.const 0x6d2f)))))))
        (local.set $fd (i32.add (local.get $fd) (i32.const 1)))
        (br_if $next (i32.lt_u (local.get $fd) (i32.const 32)))
        (unreachable)))
    (local.get $fd))
  ;; Open the file `name`, made if it is missing, and set its size; the errno of the first
  ;; step that failed, or 0.
  (func $step (param $name i32) (param $digit i32) (result i32)
    (local $err i32)
    (i32.store8 (i32.const 32) (local.get $name))
    (local.set $err
      (call $path_open (call $dir) (i32.const 0) (i32.const 32) (i32.const 1)
        (i32.const 1) (i64.const 4194368) (i64.const 0) (i32.const 0) (i32.const 24)))
    (if (local.get $err) (then (return (local.get $err))))
    (local.set $err
      (call $set_size (i32.load (i32.const 24))
        (i64.extend_i32_u
          (i32.mul (i32.sub (local.get $digit) (i32.const 48)) (i32.const 100)))))
    (drop (call $fd_close (i32.load (i32.const 24))))
    (local.get $err))
  (func $script (param $ptr i32) (param $len i32)
    (local $i i32)
    (block $done
      (loop $next
        (br_if $done (i32.ge_u (i32.add (local.get $i) (i32.const 1)) (local.get $len)))
        (i32.store8 (i32.const 40)
          (call $step
            (i32.load8_u (i32.add (local.get $ptr) (local.get $i)))
            (i32.load8_u (i32.add (local.get $ptr) (i32.add (local.get $i) (i32.const 1))))))
        (i32.store (i32.const 0) (i32.const 40))
        (i32.store (i32.const 4) (i32.const 1))
        (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))
        (local.set $i (i32.add (local.get $i) (i32.const 2)))
        (br $next))))
  (func (export "turn") (param $ptr i32) (param $len i32) (result i32)
    (call $script (local.get $ptr) (local.get $len))
    (i32.const 0))
  (func (export "_start")
    (local $arg i32)
    (local $len i32)
    (drop (call $args_sizes_get (i32.const 1024) (i32.const 1028)))
    (if (i32.lt_u (i32.load (i32.const 1024)) (i32.const 2)) (then (return)))
    (drop (call $args_get (i32.const 1100) (i32.const 2048)))
    (local.set $arg (i32.load (i32.const 1104)))
    (block $end
      (loop $count
        (br_if $end (i32.eqz (i32.load8_u (i32.add (local.get $arg) (local.get $len)))))
        (local.set $len (i32.add (local.get $len) (i32.const 1)))
        (br $count)))
    (call $script (local.get $arg) (local.get $len))))

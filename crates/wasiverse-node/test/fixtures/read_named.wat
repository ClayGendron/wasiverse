;; A program that opens the file its first argument names within its folder `/m` and writes the
;; file's bytes to stdout. A file it cannot open or read ends it with the errno as its exit
;; status, as WASI numbers it. Python, Node, and Rust run it alike, to show which names a program
;; can reach.
(module
  (import "wasi_snapshot_preview1" "args_sizes_get"
    (func $args_sizes_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "args_get" (func $args_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "path_open"
    (func $path_open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_get" (func $prestat_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_prestat_dir_name"
    (func $prestat_name (param i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
  (memory (export "memory") 1)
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
  (func $check (param $err i32)
    (if (local.get $err) (then (call $proc_exit (local.get $err)))))
  (func (export "_start")
    (local $arg i32)
    (local $len i32)
    (local $fd i32)
    (local $n i32)
    (drop (call $args_sizes_get (i32.const 1024) (i32.const 1028)))
    (if (i32.lt_u (i32.load (i32.const 1024)) (i32.const 2)) (then (return)))
    ;; The arguments' pointers at 1100, and their text from 8192: room for a path of 16 KiB.
    (drop (call $args_get (i32.const 1100) (i32.const 8192)))
    (local.set $arg (i32.load (i32.const 1104)))
    (block $end
      (loop $count
        (br_if $end (i32.eqz (i32.load8_u (i32.add (local.get $arg) (local.get $len)))))
        (local.set $len (i32.add (local.get $len) (i32.const 1)))
        (br $count)))
    ;; Open to read, following links, with the right to read alone.
    (call $check
      (call $path_open (call $dir) (i32.const 1) (local.get $arg) (local.get $len)
        (i32.const 0) (i64.const 2) (i64.const 0) (i32.const 0) (i32.const 24)))
    (local.set $fd (i32.load (i32.const 24)))
    (block $done
      (loop $more
        (i32.store (i32.const 0) (i32.const 32768))
        (i32.store (i32.const 4) (i32.const 32768))
        (call $check (call $fd_read (local.get $fd) (i32.const 0) (i32.const 1) (i32.const 16)))
        (local.set $n (i32.load (i32.const 16)))
        (br_if $done (i32.eqz (local.get $n)))
        (i32.store (i32.const 4) (local.get $n))
        (call $check (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 16)))
        (br $more)))))

"""The reactor's argument handling: the module `_reactor`.

recipes/reactor_main.c calls `run(argv, environ)` once per instance, or
`turn(source, environ, stdin)` once per turn of a session, and
`prepare(source, environ)` once in an instance whose memory the host makes a starting image of.
Step 60 compiles this file with the pinned host Python (the guest's own version) and links the
marshalled code into the reactor, so no start compiles it (scripts/freeze_bootstrap.py). Its
frames are named `<reactor>`, which `_report` strips from tracebacks.

Every program and every session runs in a fresh `__main__` made at run time: the snapshot's own
was made before `gc.freeze()`, and a file left open beside a function defined in it was never
finalized.
A script and `-m` run in that `__main__` itself, as CPython's own entry points run them, not in
runpy's temporary module, which lost such a file on both binaries.

A call from a starting image runs in the image's own `__main__`, the module the host's code ran
in, so a call means what one program of the code and the call's means.

Every call ends through `_end`, without Python's teardown of every module the interpreter holds,
since the instance is discarded at once. The exit handlers run, and then the finalizer of every
object the call made, wherever it is held (recipes/finalizers.c). The call's `__main__`, or its own
names in an image's, are dropped last.

A start from a checkpoint, a live session's memory after its turns, is a starting image's call
too: its first run or turn calls `_resume`, which takes the session's `__main__` as the image's
and puts the import path back, and its first turn sets up as a session's first turn does.

Results. A host that asks for a cell's value and displays puts `-Xhost-results`, or
`-Xhost-results=figures`, first after the program's name. `run` and a session's setup read it
and take it out before the program sees its arguments, and set the mode both ways, so a start
from a checkpoint has its own: `display` bound into builtins or unbound, matplotlib's backend
set to `host.figures` or put back. In the mode, a turn's or a `-c` program's last expression goes
to the host as its value, not printed, and in figures mode the figures a cell leaves open are
sent at its end.

Imports from the program's own folder. A host that lets a program import the files beside it puts
`-Xhost-local-imports` among the flags it places first after the program's name; `run` and a
session's setup take every leading host flag, in any order. Such a start appends the program's
folder to the end of the import path: a script's own folder, or the working directory for `-c`,
`-m`, standard input and a session, never "/". It also places a path hook ahead of the stock ones
that serves every directory from `.py` source alone, so no bytecode file planted beside a program
runs in place of the source a reader sees. The entries on the path when the start begins (the
standard library and the host's import path) and the paths under them stand aside for the stock
finders, bytecode included. A start without the flag removes the hook and its finders, so an image
or a checkpoint never hands them on.
"""

import os
import sys

VERSION = (
    f"Python {sys.version.split()[0]} (wasm32-wasip1: numpy's default integer is "
    "32-bit; no threads; no ctypes, mmap, sockets, ssl or scipy.odr; "
    "compute about 1.3 to 2.3 times slower than native)"
)
IGNORED = {"-I", "-E", "-s", "-B"}
# The names the interpreter gave its own __main__ (Python/pylifecycle.c, add_main_module, and the
# module type): captured once, before any program, so a nested run cannot
# carry a program's names into the next __main__.
_MAIN_NAMES = dict(sys.modules["__main__"].__dict__)
_BASE_PATH = tuple(sys.path)  # the stdlib zip alone: a start from a checkpoint imports from it
_prepared = False  # the host's code ran here through prepare: this instance is a starting image
_NOTHING = object()
_image_underscore = _NOTHING  # builtins._ as the image holds it
_image_main = None  # the __main__ the host's code ran in
_own_main = None  # the __main__ a call that starts from no image made for itself
_MODES = {"-Xhost-results": "results", "-Xhost-results=figures": "figures"}
# What this start step takes from the host, as the build names it on MANIFEST's x-host-features
# line, read from this tuple: a host refuses a feature the set it found does not name. A plain
# literal, so the build reads it without running this file.
HOST_FEATURES = ("cwd", "local-imports", "results")
_LOCAL = "-Xhost-local-imports"  # the host's flag for imports from the program's own folder
_hook = None  # the source-only path hook, made at its first use
_stock = ()  # the entries on the path when the start began: served by the stock finders
_folder = None  # a session's folder, recorded at its opening when the flag is given
_FIGURES = "module://host.figures"  # matplotlib's backend in figures mode
_mode = None  # this start's results mode: None, "results" or "figures"
_shown = None  # host.display, once results mode imported it
_depth = 0  # the host's run, turn or prepare in progress: a run its code starts takes no step


def _taken(name):
    """A builtin module the end of a call uses, taken before any program can replace its
    functions, and left out of `sys.modules` where the start of an interpreter leaves it out."""
    here = name in sys.modules
    module = __import__(name)
    if not here:
        del sys.modules[name]
    return module


_run_exit_handlers = _taken("atexit")._run_exitfuncs
_collect = _taken("gc").collect
_set_trace, _set_profile, _monitoring = sys.settrace, sys.setprofile, sys.monitoring


def _enter_start_dir():
    """Enter the working directory the call names, as every guest built here does at its start:
    PWD when it is an absolute path. "/" is put back with no file call; any other directory costs
    the one stat of os.chdir. A directory that cannot be entered gets one line on stderr and the
    status 125, never a fall back to "/". Returns that status, or None to go on."""
    pwd = os.environ.get("PWD")
    if not pwd or not pwd.startswith("/"):
        return None
    if pwd == "/":
        _forget_cwd()  # noqa: F821 -- reactor_main.c adds it to this module
        return None
    try:
        os.chdir(pwd)
    except OSError as exc:
        line = f"wasiverse: cannot enter working directory {pwd}: {exc.strerror}\n"
        os.write(2, line.encode("utf-8", "surrogateescape"))
        return 125
    return None


def _fresh_main():
    # A __main__ made after the snapshot's freeze, so the collector frees it at the call's end;
    # the frozen one is dropped. A run that a program starts itself has its own, and the end
    # knows the outermost one.
    global _own_main
    main = type(sys)("__main__")
    main.__dict__.update(_MAIN_NAMES)
    sys.modules["__main__"] = main
    if _depth <= 1:
        _own_main = main
    return main


def _run_file(target, main):
    # A script file as CPython's _PyRun_SimpleFile runs it (Python/pythonrun.c): __file__ and a
    # file loader set in __main__ (SourcelessFileLoader for a .pyc, as set_main_loader), the code
    # run there, and __file__ removed again on every path. The code is read
    # as runpy.run_path reads it, so an OSError still rises from runpy's frame (_only_runpy).
    # The loaders come from _frozen_importlib_external, where CPython's set_main_loader takes them
    # (_PyImport_GetImportlibExternalLoader): `from importlib.machinery import ...` would run that
    # module's __getattr__, which imports warnings into every script run.
    import _frozen_importlib_external as external
    import runpy

    code = runpy._get_code_from_file(target, "__main__")
    pyc = target.endswith(".pyc")
    loader = external.SourcelessFileLoader if pyc else external.SourceFileLoader
    g = main.__dict__
    g["__file__"] = target
    g["__loader__"] = loader("__main__", target)
    try:
        exec(code, g)
    finally:
        g.pop("__file__", None)


def _refresh(unbuffered):
    # Per call: what a snapshot froze at build time becomes what a fresh interpreter would see.
    rnd = sys.modules.get("random")
    if rnd is not None:
        rnd.seed()
    nprand = sys.modules.get("numpy.random")
    if nprand is not None:
        nprand.seed()
    # A starting image may hold more generators seeded at import: each is seeded afresh, as a
    # fresh import would seed it, and the next temporary name comes from a new sequence.
    tf = sys.modules.get("tempfile")
    if tf is not None:
        tf._name_sequence = None
    sympy_random = sys.modules.get("sympy.core.random")
    if sympy_random is not None:
        sympy_random.seed()  # its two module-level generators
    fake = sys.modules.get("faker.generator")
    if fake is not None:
        fake.random.seed()  # the generator every Faker() not seeded by its own draws from
    recipes = sys.modules.get("more_itertools.recipes")
    if recipes is not None:
        recipes._private_randrange.__self__.seed()  # is_prime's private generator
    grower = sys.modules.get("sklearn.ensemble._hist_gradient_boosting.grower")
    if grower is not None:
        for default in grower.TreeGrower.__init__.__defaults__ or ():
            bits = getattr(default, "bit_generator", None)
            if bits is not None:  # the generator a grower made without one uses
                bits.state = type(bits)().state
    lg = sys.modules.get("logging")
    if lg is not None:
        import time

        lg._startTime = time.time_ns()
    zi = sys.modules.get("zoneinfo")
    if zi is not None and "PYTHONTZPATH" in os.environ:
        zi.reset_tzpath()
    if unbuffered:
        # As CPython's -u: text written straight through to the raw file, no buffer between.
        import io

        for name, fd in (("stdout", 1), ("stderr", 2)):
            old = getattr(sys, name)
            old.flush()
            new = io.TextIOWrapper(
                io.FileIO(fd, "w", closefd=False),
                encoding=old.encoding,
                errors=old.errors,
                write_through=True,
            )
            setattr(sys, name, new)
            setattr(sys, f"__{name}__", new)
    elif not sys.stdout.line_buffering and sys.stdout.isatty():
        sys.stdout.reconfigure(line_buffering=True)


def _forget_tools():
    # A snapshot holds the tools of the session it was made in. A start's tools are its own
    # caller's, so the list is dropped at the start and asked for again when the program
    # reaches for it. A run the program starts itself has the same caller and keeps its list.
    tools = sys.modules.get("host.tools")
    if tools is not None:
        tools._forget()


def _exit_code(exc):
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code & 0xFF
    print(code, file=sys.stderr)
    return 1


def _report(exc, script):
    # As CPython's own entry points do: the user's frames only, through sys.excepthook.
    strip = {"<reactor>"}
    runpy = sys.modules.get("runpy")
    if script and runpy is not None:
        strip.add(runpy.run_path.__code__.co_filename)
    tb = exc.__traceback__
    while tb is not None and tb.tb_frame.f_code.co_filename in strip:
        tb = tb.tb_next
    exc.__traceback__ = tb  # the default hook prints the exception's own traceback
    try:
        sys.excepthook(type(exc), exc, tb)
    except BaseException as hook_exc:
        print("Error in sys.excepthook:", file=sys.stderr)
        sys.__excepthook__(type(hook_exc), hook_exc, hook_exc.__traceback__)
        print("\nOriginal exception was:", file=sys.stderr)
        sys.__excepthook__(type(exc), exc, tb)


def _only_runpy(tb):
    # The script could not be opened: every frame below the reactor's is runpy's own.
    runpy = sys.modules.get("runpy")
    name = runpy.run_path.__code__.co_filename if runpy is not None else None
    while tb is not None and tb.tb_frame.f_code.co_filename == "<reactor>":
        tb = tb.tb_next  # run's own helpers (_run_file reads the script)
    while tb is not None:
        if tb.tb_frame.f_code.co_filename != name:
            return False
        tb = tb.tb_next
    return True


def _take_flags(argv):
    """(results mode, local imports, argv without them): the host's flags, every one it put
    first after the program's name, in any order; the first item that is not one ends them."""
    mode, local, i = None, False, 1
    while i < len(argv) and (argv[i] in _MODES or argv[i] == _LOCAL):
        if argv[i] == _LOCAL:
            local = True
        else:
            mode = _MODES[argv[i]]
        i += 1
    return mode, local, [*argv[:1], *argv[i:]]


def _under(path, entries):
    """Whether `path` is one of `entries` or lies under one, by whole path components."""
    for entry in entries:
        if path == entry or path.startswith(entry if entry.endswith("/") else entry + "/"):
            return True
    return False


def _source_hook():
    """The path hook for imports from source alone, made once: a directory's finder whose one
    loader takes `.py` files and compiles the source it has just read, never a bytecode file.
    A path in `_stock`, or under one, and any path that is not a directory, it leaves to the
    hooks after it (a zip archive to zipimport, as CPython reads one)."""
    global _hook
    if _hook is not None:
        return _hook
    import _frozen_importlib_external as external

    class SourceOnlyLoader(external.SourceFileLoader):
        def get_code(self, fullname):
            path = self.get_filename(fullname)
            return self.source_to_code(self.get_data(path), path)

    class SourceOnlyFinder(external.FileFinder):
        pass

    make = SourceOnlyFinder.path_hook((SourceOnlyLoader, [".py"]))

    def source_only(path):
        full = os.path.normpath(path if path.startswith("/") else os.path.join(os.getcwd(), path))
        if _under(full, _stock):
            raise ImportError("served by the stock finders", path=path)
        return make(path)

    source_only.finder = SourceOnlyFinder
    _hook = source_only
    return _hook


def _local_imports(on):
    """Set this start's hook both ways. Off: the source-only hook and every finder it made are
    removed. On: the entries on the path now are recorded as the stock finders' and the hook is
    placed first, and the finders made for other paths before it are dropped from the cache."""
    global _stock
    hooks = sys.path_hooks
    cache = sys.path_importer_cache
    if _hook is not None:
        while _hook in hooks:
            hooks.remove(_hook)
        for key in [k for k, f in cache.items() if isinstance(f, _hook.finder)]:
            del cache[key]
    if not on:
        return
    _stock = tuple(os.path.normpath(p) for p in sys.path if isinstance(p, str) and p)
    hooks.insert(0, _source_hook())
    for key in [k for k in cache if not (isinstance(k, str) and _under(k, _stock))]:
        del cache[key]


def _add_folder(folder):
    """The program's folder, last on the import path: never "/", and never twice."""
    folder = os.path.normpath(folder)
    if folder != "/" and folder not in sys.path:
        sys.path.append(folder)


def _set_mode(mode):
    """This start's results mode, set both ways over whatever the instance held before:
    `display` bound into builtins or unbound, and matplotlib's backend set to `host.figures`,
    unless the environment names one, or put back to Agg."""
    global _mode, _shown
    import builtins

    _mode = mode
    if mode is not None and _shown is None:
        import host.display

        _shown = host.display
    if _shown is not None:
        _shown._on = mode is not None
        if mode is not None:
            builtins.display = _shown.display
        elif builtins.__dict__.get("display") is _shown.display:
            del builtins.display
    if mode == "figures" and "MPLBACKEND" not in os.environ:
        os.environ["MPLBACKEND"] = _FIGURES
    mpl = sys.modules.get("matplotlib")
    if mpl is not None:  # imported before this start: its backend is already chosen
        want = os.environ.get("MPLBACKEND") or "agg"
        if (mpl.rcParams._get_backend_or_none() == _FIGURES) != (want == _FIGURES):
            mpl.use(want)


def _cell_begin():
    if _mode is not None:
        _shown._begin()


def _show(value):
    """A cell's last expression: printed by `sys.displayhook`, or in results mode sent to the
    host as the cell's value and `builtins._` bound, as the hook binds it. A program that
    replaced the hook has it called, as the interactive interpreter does."""
    if _mode is None or sys.displayhook is not sys.__displayhook__:
        sys.displayhook(value)
        return
    if value is None:
        return
    import builtins

    builtins._ = None
    _shown._value(value, repr(value))  # taken here, as the hook takes it: no helper's frame
    builtins._ = value


def _cell_end():
    """In figures mode, the figures a cell left open, sent at its end, after an exception too,
    only if it imported pyplot; an exception sending them is reported."""
    if _mode != "figures" or "matplotlib.pyplot" not in sys.modules:
        return
    try:
        import host.figures

        host.figures._send_open()
    except Exception as exc:
        _report(exc, False)


def _parse_args(args):
    """The program's options: (mode, target, rest, unbuffered), or the exit status of a run that
    ends here (-V, or an option it cannot take). It returns before the program runs, so the
    program sees no frame of it."""
    mode, target, rest, unbuffered = "stdin", None, [], False
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-c", "-m"):
            if i + 1 >= len(args):
                print(f"Argument expected for the {a} option", file=sys.stderr)
                return 2
            mode, target, rest = a, args[i + 1], args[i + 2 :]
            break
        if a in ("-V", "--version"):
            print(VERSION)
            return 0
        if a == "-X":
            i += 2
            continue
        if a.startswith("-X") or a in IGNORED:
            i += 1
            continue
        if a == "-u":
            unbuffered = True
            i += 1
            continue
        if a == "-":
            mode, target, rest = "stdin", "-", args[i + 1 :]
            break
        if a.startswith("-"):
            print(f"unknown option {a}", file=sys.stderr)
            return 2
        mode, target, rest = "script", a, args[i + 1 :]
        break
    return mode, target, rest, unbuffered


def run(argv, environ):
    # One function, not a wrapper around the run, so a program sees no extra frame: the depth
    # is counted here and restored on every way out.
    global _depth
    _depth += 1
    outermost = _depth == 1
    try:
        results, local, argv = _take_flags(argv)
        sys.orig_argv = list(argv)
        os.environ.clear()
        os.environ.update(environ)
        if outermost:
            failed = _enter_start_dir()
            if failed is not None:
                return failed
        parsed = _parse_args(argv[1:])
        if isinstance(parsed, int):
            return parsed
        mode, target, rest, unbuffered = parsed
        _refresh(unbuffered)
        if outermost:
            _forget_tools()
        try:
            _set_mode(results)
            _local_imports(local)
            if local and mode != "script":
                _add_folder(os.getcwd())
            _cell_begin()
            main = _image_main if _prepared else _fresh_main()
            if mode == "-c" and results is not None:
                sys.argv = ["-c", *rest]
                _run_turn(target, "<string>")  # its last expression is the value
            elif mode == "-c":
                sys.argv = ["-c", *rest]
                code = compile(target, "<string>", "exec")
                import linecache  # as CPython's -c: tracebacks show the source line

                linecache._register_code(code, target, "<string>")
                exec(code, main.__dict__)
            elif mode == "-m":
                import runpy

                sys.argv = [target, *rest]
                runpy._run_module_as_main(target)  # CPython's own -m
            elif mode == "script":
                import pkgutil

                sys.argv = [target, *rest]
                if pkgutil.get_importer(target) is None:  # a file, as runpy.run_path tells it
                    if local:
                        _add_folder(os.path.dirname(os.path.join(os.getcwd(), target)))
                    _run_file(target, main)
                else:  # a directory or a zip, as CPython runs one (Modules/main.c)
                    import runpy

                    sys.path.insert(0, target)
                    runpy._run_module_as_main("__main__", alter_argv=False)
            else:
                sys.argv = [target or "", *rest]
                exec(compile(sys.stdin.read(), "<stdin>", "exec"), main.__dict__)
            return 0
        except SystemExit as exc:
            return _exit_code(exc)
        except OSError as exc:
            if mode == "script" and _only_runpy(exc.__traceback__.tb_next):
                print(
                    f"{argv[0] if argv else 'python'}: can't open file {target!r}: "
                    f"[Errno {exc.errno}] {exc.strerror}",
                    file=sys.stderr,
                )
                return 2
            _report(exc, mode == "script")
            return 1
        except BaseException as exc:
            _report(exc, mode == "script")
            return 1
        finally:
            _cell_end()
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except Exception:
                    pass
    finally:
        _depth -= 1


# Sessions: one interpreter across turns.
_turns = 0  # the turns run in this instance: each one's code is named <turn N>
_quit = False  # set by the session's exit() and quit(), as ipykernel's exiter sets exit_now


def _setup(environ):
    """The first turn's setup, once and unnumbered: the environment, the import path from argv,
    argv as the interactive interpreter has it, exit() and quit() rebound, the reseed, and the
    results mode. Returns whether the host asked for imports from the session's folder."""
    argv, env = environ
    if env is not None:
        os.environ.clear()
        os.environ.update(env)
    mode, local, argv = _take_flags(list(argv or []))
    for entry in argv[1:]:
        if entry.startswith("/"):  # absolute, read-only folders only; anything else is skipped
            sys.path.append(entry)
    sys.argv = [""]
    sys.orig_argv = argv[:1]
    import _sitebuiltins
    import builtins

    class _SessionQuitter(_sitebuiltins.Quitter):
        # As site's Quitter, but it asks for the session to end and leaves stdin open.
        def __call__(self, code=None):
            global _quit
            _quit = True
            raise SystemExit(code)

    for name in ("exit", "quit"):
        old = getattr(builtins, name, None)
        eof = getattr(old, "eof", "Ctrl-D (i.e. EOF)")
        setattr(builtins, name, _SessionQuitter(name, eof))
    _refresh(False)
    _forget_tools()
    _set_mode(mode)
    return local


def _session_folder(local):
    """A session's folder, after its directory is entered: the working directory at its opening,
    recorded, or the one a checkpoint recorded, kept whatever directory a turn moved to. Without
    the flag the session has neither the folder nor the hook, and the record is dropped."""
    global _folder
    _local_imports(local)
    if not local:
        _folder = None
        return
    if _folder is None:
        _folder = os.getcwd()
    _add_folder(_folder)


def _run_turn(text, name):
    """Run a turn's source in __main__, echoing a final expression as the interactive
    interpreter does, or in results mode sending it as the value."""
    import linecache

    try:
        code, last = _compiled(text, name)
    except MemoryError:
        # The heap is full: let the session's reserve go (the reactor keeps it back, and takes
        # it again at the next turn) and try once more.
        if not _let_go():
            raise
        code, last = _compiled(text, name)
    linecache._register_code(code, text, name)
    main = sys.modules["__main__"].__dict__
    exec(code, main)
    if last is not None:
        expr = compile(last, name, "eval")
        linecache._register_code(expr, text, name)
        _show(eval(expr, main))


def _compiled(text, name):
    """A turn's code object, and its final expression's, if any, to echo."""
    import ast

    tree = ast.parse(text, name, "exec")
    last = None
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = ast.Expression(tree.body.pop().value)
    return compile(tree, name, "exec"), last


def _turn_reader(data, old):
    """A text reader over a turn's stdin bytes, with the replaced reader's encoding and errors,
    split at "\\n" as the interpreter's own stdin is on this platform."""
    import io

    return io.TextIOWrapper(
        io.BytesIO(data),
        encoding=getattr(old, "encoding", None) or "utf-8",
        errors=getattr(old, "errors", None) or "strict",
        newline="\n",
    )


def _start(environ):
    """A session's start, before its first turn's code, or before its shutdown when it ends with
    no turn: the setup, its working directory entered, and its folder. Returns None, or the status
    a working directory that cannot be entered ends the session with."""
    if not _prepared:
        _fresh_main()
    local = _setup(environ)
    failed = _enter_start_dir()
    if failed is not None:
        return failed
    _session_folder(local)
    return None


def turn(source, environ, stdin=None):
    """One turn: (status, quit). `source` is the code's bytes, or None when the host had no
    memory for them; `environ` is (argv, env) on the first turn, None after. `stdin` is the
    turn's stdin bytes, None when the host gave none (`sys.stdin` is left as it is), or False
    when it had no memory for them. A given stdin is `sys.stdin` for the turn, and the old reader
    comes back at its end unless the turn replaced it."""
    global _turns, _depth
    status = 0
    old = given = None
    _depth += 1
    try:
        if environ is not None:
            failed = _start(environ)
            if failed is not None:  # the session ends before its first turn's code runs
                return (failed, True)
        _turns += 1
        if source is None:
            raise MemoryError("no memory for this turn's code")
        if stdin is False:
            raise MemoryError("no memory for this turn's stdin")
        if stdin is not None:
            old = sys.stdin
            given = sys.stdin = _turn_reader(stdin, old)
        _cell_begin()
        _run_turn(source.decode("utf-8"), f"<turn {_turns}>")
    except SystemExit as exc:
        status = _exit_code(exc)
    except BaseException as exc:
        if isinstance(exc, MemoryError):
            _let_go()  # room to report it
        _report(exc, False)  # strips the <reactor> frames from exc.__traceback__
        sys.last_exc = exc
        sys.last_type, sys.last_value, sys.last_traceback = type(exc), exc, exc.__traceback__
        status = 1
    finally:
        _depth -= 1
        if given is not None and sys.stdin is given:
            sys.stdin = old
        _cell_end()
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
    return (status, _quit)


# Starting images: the host's code run once, the instance then imaged by the host.


def prepare(source, environ):
    """Run the host's code in __main__ as the start of a starting image: its exit status. The
    making call's environment and import path serve the code alone: `sys.path` and the importer
    cache are restored after it on every path, so a call from the image imports from its own."""
    global _MAIN_NAMES, _prepared, _image_underscore, _image_main, _depth
    argv, env = environ
    path = list(sys.path)
    status = 0
    _depth += 1
    try:
        os.environ.clear()
        os.environ.update(env)
        for entry in argv[1:]:
            if entry.startswith("/"):  # absolute, read-only folders only, as a session's
                sys.path.append(entry)
        sys.argv = [""]
        sys.orig_argv = list(argv[:1])
        if source is None:
            raise MemoryError("no memory for the code")
        import linecache

        text = source.decode("utf-8")
        code = compile(text, "<snapshot>", "exec")
        linecache._register_code(code, text, "<snapshot>")
        _image_main = sys.modules["__main__"]
        exec(code, _image_main.__dict__)
    except SystemExit as exc:
        status = _exit_code(exc)
    except BaseException as exc:
        _report(exc, False)
        status = 1
    finally:
        _depth -= 1
        sys.path = path
        for key in [k for k in sys.path_importer_cache if k not in path]:
            del sys.path_importer_cache[key]
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
    if status == 0:
        import builtins

        # Every name the code left, double-underscore names too: the end of a call drops
        # exactly what the call bound.
        _MAIN_NAMES = dict(_image_main.__dict__)
        _image_underscore = builtins.__dict__.get("_", _NOTHING)
        _prepared = True
    return status


# What most small programs do, for the rehearsal: text, a search, JSON, and an error of its own.
_REHEARSAL = """\
import json, re
row = json.loads(json.dumps({"name": "a", "sizes": [1, 2.5, None, True]}))
found = re.search(r"[a-z]+", row["name"])
print(f"{row['name']}: {len(row['sizes'])}", found.group(0))
raise ValueError(row["name"])
"""

# And what a program does that calls its caller's tools, with the caller's side of it.
_TOOL_REHEARSAL = """\
from host import tools
for n in range(3):
    row = tools.find("a", limit=n)
print(tools.__all__, row)
"""
_TOOLS = [
    {
        "name": "find",
        "description": "Find a row.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "outputSchema": {"type": "array", "items": {"type": "object"}},
    },
    {"name": "names", "inputSchema": {"type": "object", "properties": {}}},
]


def _answer(frame):
    import json

    asked = json.loads(frame)
    answer = {"v": 1, "id": asked["id"], "ok": True}
    if asked["op"] == "list":
        answer["tools"] = _TOOLS
    else:
        answer["value"] = [{"name": "a", "limit": asked["args"]["limit"]}]
    return json.dumps(answer).encode()


def _rehearse_tools():
    """The program above, with the host door's one function stood in for, since the build has no
    host behind it."""
    import host

    import _host

    door, _host.call = _host.call, _answer
    try:
        run(["python", "-c", _TOOL_REHEARSAL], {"PWD": "/", "HOME": "/"})
    finally:
        _host.call = door
        sys.modules.pop("host.tools", None)
        vars(host).pop("tools", None)
        host._calls._next_id[0] = 0


def _rehearse():
    """Run a few small programs as the build makes the starting image, and leave no trace of them.
    CPython fits a function's code to what it meets there the first times it runs, and remembers
    where it found each attribute. With that done in the image, no run does it again, and the
    pages it is written on stay shared."""
    global _own_main
    import builtins
    import io
    import linecache
    import re

    main = sys.modules["__main__"]
    kept = sys.argv, sys.orig_argv, sys.stdout, sys.stderr
    environ = dict(os.environ)
    sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
    try:
        for _ in range(4):
            run(["python", "-c", "pass"], {"PWD": "/", "HOME": "/"})
            run(["python", "-c", _REHEARSAL], {"PWD": "/", "HOME": "/"})
            _run_turn("row = [1]\nrow\n", "<turn 1>")
            _rehearse_tools()
        said = sys.stdout.getvalue(), sys.stderr.getvalue().splitlines()[-1:]
    finally:
        sys.argv, sys.orig_argv, sys.stdout, sys.stderr = kept
    lines = "a: 4 a\n[1]\n['find', 'names'] [{'name': 'a', 'limit': 2}]\n"
    if said != (lines * 4, ["ValueError: a"]):
        raise RuntimeError(f"the rehearsal went wrong: {said}")
    os.environ.clear()
    os.environ.update(environ)
    sys.modules["__main__"] = main
    _own_main = None
    del builtins._
    re.purge()
    linecache.clearcache()
    linecache._interactive_cache.clear()


def _resume():
    """The start of an instance a checkpoint's image was copied into, before its first run or
    turn: the import path the bootstrap began with, and the importer cache without the session's
    other entries, so the start imports only from its own path; the session's `__main__` taken
    as the image's, with every name it holds, so a call's end drops only what the call bound; and
    the session's heap frozen out of the collector's way, as a starting image's is."""
    global _MAIN_NAMES, _prepared, _image_underscore, _image_main, _own_main
    import builtins
    import gc

    _own_main = None
    sys.path = list(_BASE_PATH)
    for key in [k for k in sys.path_importer_cache if k not in _BASE_PATH]:
        del sys.path_importer_cache[key]
    _image_main = sys.modules["__main__"]
    _MAIN_NAMES = dict(_image_main.__dict__)
    _image_underscore = builtins.__dict__.get("_", _NOTHING)
    _prepared = True
    gc.freeze()


def _end():
    """The end of a call: True, or False when a standard stream could not be flushed. What
    CPython does at its own end happens here in its order: the exit handlers, a flush of the
    standard streams, and the finalizers, those of what `__main__` held first. A file's finalizer
    writes what the file still holds. The heap an image froze is left as it is."""
    import builtins

    global _own_main
    _shut_threading()
    _run_exit_handlers()
    ok = _flush_standard(False)  # noqa: F821 -- reactor_main.c adds it to this module
    try:
        for name in ("stdin", "stdout", "stderr"):  # as finalize_modules puts them back
            setattr(sys, name, getattr(sys, f"__{name}__", None))
        for name in ("last_exc", "last_type", "last_value", "last_traceback"):
            if hasattr(sys, name):
                delattr(sys, name)
        if builtins.__dict__.get("_", _NOTHING) is not _image_underscore:
            builtins.__dict__.pop("_", None)  # a session's last echoed value
        _stop_watching()
        made = {}
        if _prepared:
            main = _image_main.__dict__
            made = {n: main[n] for n in main if main[n] is not _MAIN_NAMES.get(n, _NOTHING)}
        elif _own_main is not None:
            made = _own_main.__dict__
        _finalize(made)  # noqa: F821
        # Then the names go. An object that no collector tracks is finalized here, and a weak
        # reference to what is gone calls its callback.
        if _prepared:
            for name in made:
                main.pop(name, None)
        else:
            sys.modules.pop("__main__", None)
            _own_main = None
        del made
        _collect()
        _finalize({})  # noqa: F821
    finally:
        ok = _flush_standard(True) and ok  # noqa: F821
    return ok


def _shut_threading():
    """Tell `threading` that the program is over, as CPython does before the exit handlers."""
    threading = sys.modules.get("threading")
    if threading is not None:
        try:
            threading._shutdown()
        except BaseException as exc:
            _report(exc, False)


def _stop_watching():
    """Take away the program's trace and profile functions and its monitoring tools: their own
    names are about to go, and each would then raise in the code that ends the call."""
    _set_trace(None)
    _set_profile(None)
    for tool in range(6):
        if _monitoring.get_tool(tool) is not None:
            _monitoring.set_events(tool, 0)

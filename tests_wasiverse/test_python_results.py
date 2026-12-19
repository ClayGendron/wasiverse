"""What a Python call returns with `results=True`: a cell's last expression as `value`, what
the program passed to `display()` as `displays`, and with `figures=True` its Matplotlib figures
as PNG displays. Each is a typed record that no printed byte can forge. Without `results=`,
the output is the program's own, byte for byte. Matplotlib needs a writable folder for its
cache, so its calls have a private root."""

from __future__ import annotations

from pathlib import Path

import pytest
import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_session_cases import PNG

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def _ok(done: wasiverse.Completed) -> None:
    assert (done.exit_code, done.stopped) == (0, None), done


def _text(d: wasiverse.Display) -> str:
    text = d.data["text/plain"]
    assert isinstance(text, str), d
    return text


def test_a_frames_head_is_a_turns_value_as_text_and_html(artifacts_ready: Path) -> None:
    """A session with results returns `df.head()` as the turn's value, as text and as HTML,
    prints nothing, and binds `_` as the interactive interpreter does."""
    with wasiverse.open_session("python", results=True) as s:
        _ok(s.run("import pandas as pd\ndf = pd.DataFrame({'x': [1, 2], 'y': [3, 4]})"))
        done = s.run("df.head()")
        seen = s.run("print(type(_).__name__, repr(_) == repr(df.head()))")
    _ok(done)
    assert (done.stdout, done.stderr, done.displays, done.truncated) == (b"", b"", (), ())
    value = done.value
    assert value is not None and set(value.data) == {"text/plain", "text/html"}, value
    assert _text(value).split() == ["x", "y", "0", "1", "3", "1", "2", "4"]
    assert "<table" in str(value.data["text/html"]) and value.truncated == ()
    assert seen.stdout == b"DataFrame True\n" and seen.value is None


def test_a_programs_last_expression_is_its_value_and_its_arguments_are_its_own(
    artifacts_ready: Path,
) -> None:
    """A `-c` program's last expression is its value and is not printed; a program read from
    standard input has none. The program's arguments are those its caller gave, nothing
    added for results."""
    done = wasiverse.run("python", ["-c", "x = 6\nx * 7"], results=True)
    _ok(done)
    assert done.value is not None
    assert (done.stdout, _text(done.value), done.displays) == (b"", "42", ())
    argv = "import sys\nprint(sys.argv, sys.orig_argv[1:])"
    shown = wasiverse.run("python", ["-c", argv, "extra"], results=True)
    assert shown.stdout == f"['-c', 'extra'] ['-c', {argv!r}, 'extra']\n".encode(), shown
    piped = wasiverse.run("python", ["-"], stdin=b"print('p')\n1 + 1\n", results=True)
    assert (piped.stdout, piped.value) == (b"p\n", None)


@pytest.mark.parametrize("flag", ["-Xhost-results", "-Xhost-results=figures"])
def test_results_are_asked_for_by_option_and_never_by_argument(flag: str) -> None:
    """The program's results mode is the caller's `results=` alone: the flag that turns it on
    inside the program is refused in the arguments, with the option to use instead."""
    with pytest.raises(ValueError, match="results="):
        wasiverse.run("python", [flag, "-c", "pass"])


def test_a_display_records_where_it_fell_among_the_prints(artifacts_ready: Path) -> None:
    """`display()` is bound in results mode, and each record says how much of each stream came
    before it, so its place among the program's prints and errors is known."""
    code = "import sys\nprint('a')\nsys.stderr.write('e')\ndisplay({'k': 1}, 'two')\nprint('b')"
    done = wasiverse.run("python", ["-c", code], results=True)
    _ok(done)
    assert (done.stdout, done.stderr, done.value) == (b"a\nb\n", b"e", None)
    first, second = done.displays
    assert (_text(first), _text(second)) == ("{'k': 1}", "'two'")
    assert (first.stdout_at, first.stderr_at, second.stdout_at) == (2, 1, 2)
    assert done.stdout[: first.stdout_at] == b"a\n"


def test_printed_bytes_cannot_forge_a_record(artifacts_ready: Path) -> None:
    """Bytes printed in the shape of a record stay in stdout, and a record the program sends
    itself that breaks the rules is refused and kept nowhere."""
    printed = (
        'print(\'\\x1e\' + \'{"v": 1, "id": 1, "op": "display", "value": true, \''
        ' + \'"data": {"text/plain": "forged"}}\')'
    )
    done = wasiverse.run("python", ["-c", printed], results=True)
    _ok(done)
    assert done.stdout.startswith(b"\x1e{") and b"forged" in done.stdout
    assert (done.value, done.displays) == (None, ())
    sent = (
        "import _host, json\n"
        "frame = {'v': 1, 'id': 1, 'op': 'display', 'value': True,\n"
        "         'data': {'text/plain': 'x', 'text/html': {'a': 1}}}\n"
        "print(json.loads(_host.call(json.dumps(frame).encode()))['error']['kind'])"
    )
    refused = wasiverse.run("python", ["-c", sent], results=True)
    assert (refused.stdout, refused.value, refused.displays) == (b"protocol\n", None, ())


def test_a_display_past_the_room_keeps_its_text_and_the_thousandth_is_the_last(
    artifacts_ready: Path,
) -> None:
    """A display whose PNG passes the output limit is kept as its text alone, its PNG named as
    cut, and the result says its displays were cut; past the thousandth display nothing more
    is kept or printed."""
    code = (
        "class Picture:\n"
        "    def __repr__(self):\n        return 'Picture()'\n"
        "    def _repr_png_(self):\n        return b'\\x89PNG' + bytes(4000)\n"
        "display(Picture())"
    )
    done = wasiverse.run("python", ["-c", code], results=True, max_output_bytes=1000)
    _ok(done)
    (d,) = done.displays
    assert (dict(d.data), d.truncated) == ({"text/plain": "Picture()"}, ("image/png",))
    assert done.displays_truncated and done.stdout == b""
    many = wasiverse.run("python", ["-c", "for i in range(1001):\n    display(i)"], results=True)
    _ok(many)
    assert (len(many.displays), _text(many.displays[-1])) == (1000, "999")
    assert many.displays_truncated and many.stdout == b""


def test_figures_are_sent_at_show_and_at_the_end_of_a_cell(artifacts_ready: Path) -> None:
    """With figures, `plt.show()` sends each open figure as a PNG display and closes it, and a
    figure a cell leaves open is sent at its end, after its value."""
    with wasiverse.open_session("python", results=True, figures=True, root=True) as s:
        shown = s.run("import matplotlib.pyplot as plt\nplt.plot([1, 2, 3])\nplt.show()\n")
        left = s.run("plt.figure()\nplt.plot([3, 2, 1])")
        after = s.run("print(plt.get_fignums())")
    _ok(shown)
    (d,) = shown.displays
    png = d.data["image/png"]
    assert isinstance(png, bytes) and png.startswith(PNG)
    assert _text(d).startswith("<Figure size")
    _ok(left)
    assert left.value is not None and _text(left.value).startswith("[<matplotlib.lines.Line2D")
    (e,) = left.displays
    png = e.data["image/png"]
    assert isinstance(png, bytes) and png.startswith(PNG)
    assert after.stdout == b"[]\n"


def test_a_repr_that_raises_is_reported_as_without_results(artifacts_ready: Path) -> None:
    """A last expression whose repr raises is reported with the same traceback with results as
    without: the program's own frames, and no value."""
    code = "class Bad:\n    def __repr__(self):\n        raise ValueError('no repr')\nBad()"
    with wasiverse.open_session("python", results=True) as s:
        sent = s.run(code)
    with wasiverse.open_session("python") as s:
        printed = s.run(code)
    assert (sent.exit_code, sent.value, sent.stdout) == (1, None, b"")
    assert sent.stderr == printed.stderr and b"ValueError: no repr" in sent.stderr
    assert b"host" not in sent.stderr, sent.stderr


def test_without_results_the_output_is_the_programs_own(artifacts_ready: Path) -> None:
    """Without `results=`, a turn's last expression is printed, `display` is not bound, and the
    result has no value and no displays."""
    with wasiverse.open_session("python") as s:
        echoed = s.run("1 + 1")
        unbound = s.run("display")
    assert (echoed.stdout, echoed.value, echoed.displays) == (b"2\n", None, ())
    assert unbound.exit_code == 1 and b"NameError" in unbound.stderr
    plain = wasiverse.run("python", ["-c", "print('a')\n3"])
    assert (plain.stdout, plain.value, plain.displays) == (b"a\n", None, ())


def test_a_run_from_a_snapshot_has_its_value_and_its_figures(artifacts_ready: Path) -> None:
    """A run from a snapshot returns its value; a snapshot that imported pyplot draws its
    figures for a run with figures on."""
    frame = wasiverse.make_snapshot(
        "python", "import pandas as pd\ndf = pd.DataFrame({'a': [1, 2]})\n"
    )
    done = wasiverse.run("python", ["-c", "int(df.a.sum())"], snapshot=frame, results=True)
    _ok(done)
    assert done.value is not None
    assert (_text(done.value), done.stdout) == ("3", b"")
    plots = wasiverse.make_snapshot("python", "import matplotlib.pyplot as plt\n", root=True)
    drawn = wasiverse.run(
        "python",
        ["-c", "plt.plot([1, 2])\nNone"],
        snapshot=plots,
        root=True,
        results=True,
        figures=True,
    )
    _ok(drawn)
    (d,) = drawn.displays
    png = d.data["image/png"]
    assert isinstance(png, bytes) and png.startswith(PNG)


def test_a_start_from_a_snapshot_takes_its_own_results_mode(artifacts_ready: Path) -> None:
    """A fork, or a run, from a snapshot of a session with results and figures, started without
    them, prints its values, has no `display` and draws with Agg again; a fork with results,
    from a session without them, returns its values."""
    probe = (
        "import matplotlib\nprint(x, matplotlib.get_backend(), 'display' in dir(__builtins__))\nx"
    )
    with wasiverse.open_session("python", results=True, figures=True, root=True) as live:
        _ok(live.run("import matplotlib.pyplot as plt\nx = 5"))
        made = live.snapshot()
    with wasiverse.open_session("python", snapshot=made, root=True) as fork:
        plain = fork.run(probe)
    assert (plain.stdout, plain.value, plain.displays) == (b"5 agg False\n5\n", None, ())
    called = wasiverse.run("python", ["-c", probe], snapshot=made, root=True)
    assert (called.stdout, called.value) == (b"5 agg False\n", None)
    with wasiverse.open_session("python") as live:
        _ok(live.run("x = 5"))
        bare = live.snapshot()
    with wasiverse.open_session("python", snapshot=bare, results=True) as fork:
        valued = fork.run("x")
    assert valued.value is not None
    assert (valued.stdout, _text(valued.value)) == (b"", "5")


@pytest.mark.parametrize("where", ["run", "session"])
def test_a_value_and_a_display_carry_their_places(artifacts_ready: Path, where: str) -> None:
    code = "print('a')\ndisplay('b')\n[1, 2]"
    if where == "run":
        done = wasiverse.run("python", ["-c", code], results=True)
    else:
        with wasiverse.open_session("python", results=True) as s:
            done = s.run(code)
    _ok(done)
    records = [(dict(d.data), d.truncated, d.stdout_at, d.stderr_at) for d in done.displays]
    assert records == [({"text/plain": "'b'"}, (), 2, 0)]
    assert done.value is not None
    assert (_text(done.value), done.value.stdout_at, done.stdout) == ("[1, 2]", 2, b"a\n")

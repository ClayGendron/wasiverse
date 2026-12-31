"""A Perl program run through `wasiverse.run` behaves as it does under Perl on a host: the folder it
stands in, the names it opens, its file creation mask, and the time it has used. The JSON module it
comes with leaves the program's own data whole."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, find_built_guests, require_built_guest

__all__ = ["_wasiverse_test_env"]


@pytest.fixture(autouse=True)
def built(monkeypatch: pytest.MonkeyPatch) -> None:
    require_built_guest("perl", ("perl.wasm", "perl-reactor.wasm", "perl-lib.zip"))
    find_built_guests(monkeypatch)


def _said(code: str, **options: Any) -> str:
    """What `perl -e code` prints, for a program that ends well."""
    done = wasiverse.run("perl", ["-e", code], **options)
    assert (done.exit_code, done.stderr) == (0, b""), done
    return done.stdout.decode()


def test_the_folder_above_has_a_plain_name(tmp_path: Path) -> None:
    """`chdir ".."` leaves a name with no ".." in it, so the folder left behind can be removed and
    the program still knows where it stands. Past a link, ".." is the folder above its target."""
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "far" / "in").mkdir(parents=True)
    (tmp_path / "far" / "mark").touch()
    (tmp_path / "link").symlink_to("far/in")
    code = (
        "use Cwd; chdir '/a/b' or die; chdir '..' or die; print getcwd, qq{\\n};"
        "rmdir 'b' or die $!; print getcwd, qq{\\n}; chdir './/../a/../a/.' or die;"
        "print getcwd, qq{\\n}; chdir '..' or die; print getcwd, qq{\\n};"
        "chdir '/link' or die; chdir '..' or die; print -e 'mark' ? 'far' : 'lost', qq{\\n};"
    )
    assert _said(code, root=tmp_path) == "/a\n/a\n/a\n/\nfar\n"


def test_a_tree_is_removed_by_entering_each_folder(tmp_path: Path) -> None:
    deep = tmp_path / "tree" / "one" / "two"
    deep.mkdir(parents=True)
    for folder in (deep, deep.parent, deep.parent.parent):
        (folder / "file").write_text("x", encoding="utf-8")
    code = (
        "sub gone { my $d = shift; chdir $d or die qq{$d: $!}; opendir my $h, '.' or die $!;"
        " for (grep { !/^\\.\\.?$/ } readdir $h) { -d $_ ? gone($_) : unlink $_ }"
        " closedir $h; chdir '..' or die $!; rmdir $d or die qq{$d: $!} }"
        "gone('tree'); print -e 'tree' ? 'left' : 'gone';"
    )
    assert _said(code, root=tmp_path) == "gone"
    assert not (tmp_path / "tree").exists()


def test_an_empty_name_names_nothing(tmp_path: Path) -> None:
    code = (
        "use Errno; for my $f (sub { open my $h, '<', '' }, sub { stat '' },"
        " sub { opendir my $h, '' }, sub { chdir '' })"
        " { print $f->() ? 'found' : $!{ENOENT} ? 'ENOENT' : qq{$!}, qq{\\n} }"
    )
    assert _said(code, root=tmp_path).split() == ["ENOENT"] * 4


def test_the_current_folders_name_has_no_slash_too_many(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    code = "use Cwd; for ('/a/', '/a//b', '../', '/') { chdir $_ or die; print getcwd, qq{\\n} }"
    assert _said(code, root=tmp_path) == "/a\n/a/b\n/a\n/\n"


def test_a_die_after_a_failed_call_ends_with_linuxs_number_for_it() -> None:
    code = "open my $h, '<', '/nope' or die 'no file'"
    assert wasiverse.run("perl", ["-e", code]).exit_code == 2
    with wasiverse.open_session("perl") as session:
        assert session.run(code).exit_code == 2


def test_umask_gives_back_the_mask_that_was_set() -> None:
    assert _said("printf '%o ', umask; printf '%o ', umask 0777; printf '%o', umask") == "22 22 777"


def test_the_time_a_program_used_never_falls_below_zero() -> None:
    """The count passes 32 bits a little over 2 seconds into a run, and goes on."""
    clock = wasiverse.Determinism(monotonic_start_ns=0, tick_per_call_ns=3_000_000_000)
    said = _said("use POSIX (); print join ' ', map { POSIX::clock() } 1 .. 4", determinism=clock)
    counts = [int(n) for n in said.split()]
    assert counts == sorted(counts) and counts[0] >= 0, counts
    assert counts[-1] - counts[0] >= 9_000_000_000, counts


def test_a_copy_of_the_json_text_so_far_keeps_its_bytes() -> None:
    """`incr_text` is the text a parser still holds. A copy of it shares its memory until one of the
    two is written, and later input was written into it and gave it back while the copy read it.
    Twenty parsers stand side by side, so none can grow where it is."""
    code = (
        "use Cpanel::JSON::XS; my $start = '[\"' . 'a' x 100; my (@parsers, @copies);"
        "push @parsers, Cpanel::JSON::XS->new for 1 .. 20; $_->incr_parse($start) for @parsers;"
        "push @copies, $_->incr_text for @parsers;"
        "for my $parser (@parsers) { $parser->incr_parse('b') for 1 .. 400 }"
        "print scalar(grep { $_ ne $start } @copies), ' ';"
        "my $value = $parsers[0]->incr_parse('\"]'); print length $value->[0];"
    )
    assert _said(code) == "0 500"


def test_a_method_may_clear_the_data_that_is_being_encoded() -> None:
    """A `TO_JSON` that empties the outer array freed the inner one while it was being read."""
    code = (
        "use Cpanel::JSON::XS; our $data = [[bless([], 'Clears'), 1, 2]];"
        "sub Clears::TO_JSON { @$data = (); 'x' }"
        "print Cpanel::JSON::XS->new->convert_blessed->encode($data);"
    )
    assert _said(code) == '[["x",1,2]]'


def test_only_new_makes_a_json_object() -> None:
    """Anything else blessed into the class was read, and written, as the module's own record."""
    code = (
        "use Cpanel::JSON::XS; my $made = bless {}, 'Cpanel::JSON::XS';"
        "print eval { $made->utf8; 1 } ? 'taken' : $@ =~ /not created by new/ ? 'refused' : $@;"
    )
    assert _said(code) == "refused"


def test_a_byte_order_mark_holds_for_its_own_text_alone() -> None:
    """A text with a mark that failed left the object reading UTF-8 bytes from then on, so the next
    text of characters was refused."""
    code = (
        "use Cpanel::JSON::XS; my $json = Cpanel::JSON::XS->new;"
        "eval { $json->decode(qq{\\x{feff}[1,}); 1 } and die 'no error';"
        "print $json->get_utf8 ? 'bytes' : 'characters', ' ';"
        "printf '%x', ord $json->decode(qq{[\"\\x{263a}\"]})->[0];"
    )
    assert _said(code) == "characters 263a"

"""A Perl program run through `wasiverse.run` behaves as it does under Perl on a host: the folder it
stands in, the names it opens, its file creation mask, and the time it has used."""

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


@pytest.mark.parametrize(
    ("code", "said"),
    [
        pytest.param(
            r"""my $d = decode_json('{"role":"user","role\u0030":"1\u0030"}');"""
            "print join ' ', map { ($_, $d->{$_}) } sort keys %$d;",
            "role user role0 10",
            id="an-escaped-0-is-kept",
        ),
        pytest.param(
            "my $json = JSON::PP->new;print join ' ', map { $json->incr_parse($_) } 1, qq{2\\n};",
            "12",
            id="a-number-in-two-parts-is-one",
        ),
        pytest.param(
            "my $json = JSON::PP->new; eval { my @got = $json->incr_parse(qq{[1,\\0}) };"
            "print $@ =~ /NUL/ ? 'refused' : 'waits'",
            "refused",
            id="a-nul-is-refused",
        ),
        pytest.param(
            "my $json = JSON::PP->new->allow_tags->max_depth(8); eval { $json->decode('(' x 20) };"
            "print $@ =~ /nesting level/ ? 'too deep' : $@",
            "too deep",
            id="tags-count-as-depth",
        ),
        pytest.param(
            "my $json = JSON::PP->new->allow_bignum;print $json->encode($json->decode('[1e5000]'))",
            "[1e+5000]",
            id="a-large-exponent-stays-short",
        ),
        pytest.param(
            """sub Tagged::FREEZE { '0],"role":["admin"' }"""
            "print JSON::PP->new->allow_tags->encode([bless [], 'Tagged'])",
            r"""[("Tagged")["0],\"role\":[\"admin\""]]""",
            id="what-freeze-gives-is-encoded",
        ),
    ],
)
def test_json_pp_reads_and_writes_what_the_data_says(code: str, said: str) -> None:
    assert _said(f"use JSON::PP; {code}") == said


def test_json_pp_reads_text_that_is_not_ascii_in_time_with_its_size() -> None:
    """Each such character copied the rest of the text, which took this 2 MB far past the limit."""
    code = (
        "use JSON::PP; my $text = '[\"' . qq{\\xc3\\xa9} x 1e6 . '\"]';"
        "print length decode_json($text)->[0]"
    )
    assert _said(code, timeout_s=20) == "1000000"


def test_a_strange_year_changes_no_later_date() -> None:
    """Time::Local kept the days before a month under 16 bits of its year, so 67560 stood for 2024
    until the program ended."""
    code = "use Time::Local; print join ' ', map { timegm(0, 0, 0, 1, 0, $_) } 67560, 2024"
    assert _said(code) == "2069820432000 1704067200"


def test_umask_gives_back_the_mask_that_was_set() -> None:
    assert _said("printf '%o ', umask; printf '%o ', umask 0777; printf '%o', umask") == "22 22 777"


def test_the_time_a_program_used_never_falls_below_zero() -> None:
    """The count passes 32 bits a little over 2 seconds into a run, and goes on."""
    clock = wasiverse.Determinism(monotonic_start_ns=0, tick_per_call_ns=3_000_000_000)
    said = _said("use POSIX (); print join ' ', map { POSIX::clock() } 1 .. 4", determinism=clock)
    counts = [int(n) for n in said.split()]
    assert counts == sorted(counts) and counts[0] >= 0, counts
    assert counts[-1] - counts[0] >= 9_000_000_000, counts

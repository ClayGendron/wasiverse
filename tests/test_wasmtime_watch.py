"""Choosing the Wasmtime to move to from what crates.io lists."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "release"))

import wasmtime_watch  # noqa: E402


def _index(*versions: str, yanked: tuple[str, ...] = ()) -> str:
    return "\n".join(json.dumps({"vers": v, "yanked": v in yanked}) for v in versions)


@pytest.mark.parametrize(
    ("listed", "yanked", "chosen"),
    [
        (["50.0.9", "51.0.1", "51.0.2"], (), None),
        (["51.0.2", "51.0.10", "51.0.9"], (), "51.0.10"),
        # A fix to the release in use is taken before the next release, which can change more.
        (["51.0.2", "51.0.3", "52.0.0"], (), "51.0.3"),
        (["51.0.2", "52.0.0", "53.0.1"], (), "53.0.1"),
        (["51.0.2", "51.0.3"], ("51.0.3",), None),
        (["51.0.2", "52.0.0-rc.1"], (), None),
    ],
)
def test_the_newest_fix_is_chosen_and_then_the_newest_release(
    listed: list[str], yanked: tuple[str, ...], chosen: str | None
) -> None:
    assert wasmtime_watch.newer(_index(*listed, yanked=yanked), "51.0.2") == chosen

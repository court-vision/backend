"""Every module of services/ is in a folder. Which may import which is in .importlinter, and CI checks it."""

from pathlib import Path

import pytest


@pytest.mark.unit
def test_nothing_sits_beside_the_folders():
    beside = Path(__file__).parents[2].glob("services/*.py")
    assert [file.name for file in beside] == ["__init__.py"], "a new module goes into the folder that says what it is"

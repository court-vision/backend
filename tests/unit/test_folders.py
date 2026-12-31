"""Every module of services/ is in a folder of the order, and the check reads them all. Which may import which is in .importlinter."""

import configparser
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
ORDER = configparser.ConfigParser()
ORDER.read(ROOT / ".importlinter")


@pytest.mark.unit
def test_nothing_sits_beside_the_folders():
    beside = (ROOT / "services").glob("*.py")
    assert [file.name for file in beside] == ["__init__.py"], "a new module goes into the folder that says what it is"


@pytest.mark.unit
def test_every_folder_has_its_place_in_the_order():
    folders = {file.relative_to(ROOT / "services").parts[0] for file in (ROOT / "services").glob("*/**/*.py")}
    layers = ORDER["importlinter:contract:order"]["layers"].split()
    placed = {layer.removeprefix("services.") for layer in layers if layer.startswith("services.")}
    assert folders == placed, "a folder that isn't among the layers of .importlinter may import anything"


@pytest.mark.unit
def test_the_check_reads_every_folder():
    tops = [ROOT / name for name in ORDER["importlinter"]["root_packages"].split()]
    folders = {folder for top in tops for file in top.rglob("*.py") for folder in file.parents if top in folder.parents}
    unread = sorted(str(folder.relative_to(ROOT)) for folder in folders if not (folder / "__init__.py").exists())
    assert unread == [], "lint-imports passes over a folder without an __init__.py"

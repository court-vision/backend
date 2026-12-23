"""The type checker's list (`pyrightconfig.json`) covers every module that reads the features
service's contract: one left off would build a request, or read an answer, with nothing holding it to
the generated types."""

import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def test_every_module_that_reads_the_contract_is_checked():
    config = re.sub(r"^\s*//.*$", "", (ROOT / "pyrightconfig.json").read_text(), flags=re.M)
    checked = json.loads(re.sub(r",(\s*[\]}])", r"\1", config))["include"]
    assert all((ROOT / path).exists() for path in checked)

    readers = [path.relative_to(ROOT) for folder in ("api", "core", "schemas", "services")
               for path in (ROOT / folder).rglob("*.py")
               if re.search(r"^\s*from typestry import", path.read_text(), flags=re.M)]
    assert readers
    off_the_list = [str(path) for path in readers if not any(path.is_relative_to(entry) for entry in checked)]
    assert off_the_list == [], "add them to pyrightconfig.json"

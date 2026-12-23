"""Every model against the database the migrations make: the shared ones (cv_core.db.models) and this
service's own. The pinned cv-core may not run ahead of the migrations here, since peewee selects every
column a model names, nor leave out a column that an insert has to give."""

import importlib
import pkgutil

import pytest
from cv_core.db import BaseModel
from cv_core.db import models as shared

import db.models as own
from db.base import db


def _every_model() -> list[type[BaseModel]]:
    for package in (shared, own):
        for module in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
            importlib.import_module(module.name)
    ours = (f"{shared.__name__}.", f"{own.__name__}.")
    tables = (m for m in BaseModel.__subclasses__() if m.__module__.startswith(ours) and not m.__name__.startswith("_"))
    return sorted(tables, key=lambda m: m.__name__)   # `_RankingsRow` is what nba.rankings, a view, answers with


@pytest.fixture(scope="module")
def columns(integration_db):
    """{(schema, table): {column: whether an insert has to give it}}"""
    found: dict[tuple[str, str], dict[str, bool]] = {}
    for schema, table, column, needed in db.execute_sql("""
        SELECT table_schema, table_name, column_name,
               is_nullable = 'NO' AND column_default IS NULL AND is_identity = 'NO' AND is_generated = 'NEVER'
        FROM information_schema.columns
    """).fetchall():
        found.setdefault((schema, table), {})[column] = needed
    return found


@pytest.mark.integration
@pytest.mark.parametrize("model", _every_model(), ids=lambda m: m.__name__)
def test_the_table_has_what_the_model_names_and_asks_for_nothing_else(columns, model):
    table = columns.get((model._meta.schema or "public", model._meta.table_name))
    assert table is not None, "no migration makes this table"
    named = set(model._meta.columns)
    assert named - set(table) == set(), "columns no migration makes"
    assert {column for column, needed in table.items() if needed} - named == set(), "columns an insert must give"

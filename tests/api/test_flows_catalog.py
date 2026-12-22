"""
The backend's side of the durable flows' contract: the steps cv-core's catalog says the backend
serves (cv_core.catalog, which the flows service is generated from too) are exactly the routes under
/v1/internal/flows, and each takes and answers the catalog's messages.
"""

import re

import pytest
from cv_core.catalog.messages import STEPS, Step
from fastapi.routing import iter_route_contexts

from schemas.common import BaseResponse

PREFIX = "/v1/internal/flows/"
BACKEND_STEPS = [step for step in STEPS if step.service == "backend"]


def _shape(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{key}", path)


@pytest.fixture(scope="module")
def routes() -> dict:
    from main import app
    found = [r for r in iter_route_contexts(app.routes) if (r.path or "").startswith(PREFIX)]
    by_shape = {_shape(r.path): r for r in found}
    assert len(by_shape) == len(found), f"two routes at one path: {sorted(r.path for r in found)}"
    return by_shape


@pytest.mark.api
def test_the_routes_are_the_catalogs_steps(routes):
    assert sorted(routes) == sorted(step.path for step in BACKEND_STEPS)
    assert BACKEND_STEPS and all(r.methods == {"POST"} for r in routes.values())


@pytest.mark.api
@pytest.mark.parametrize("step", BACKEND_STEPS, ids=lambda step: f"{step.object}.{step.name}")
def test_a_route_takes_and_answers_its_steps_messages(routes, step: Step):
    route = routes[step.path]
    body = route.body_field.field_info.annotation if route.body_field is not None else None
    assert body is step.takes
    assert issubclass(route.response_model, BaseResponse)
    assert route.response_model.model_fields["data"].annotation == step.answers | None

"""
The backend's contracts: what it serves other services and what it sends them, each an OpenAPI 3.1
document written from the routes and models themselves.

    backend         gofer's: the durable flows' steps (paths), and the commands the backend sends them
                    (webhooks, named {object}/{handler} as Restate addresses them). Restate journals these
    backend-jobs    the data platform's: a team's lineup and daily actions, the analyst's reads and the AI
                    spend. Asked and answered at once, which is why they are a document of their own

The type registry keeps the documents and generates the types the other services use from them, so nothing
here is typed again elsewhere. `scripts/export_contract.py` prints one and CI publishes them
(.github/workflows/contract.yml). The app's own API is a separate document (/openapi.json).
"""

from typing import Any

from fastapi import APIRouter, FastAPI

from api.v1.internal import flows, jobs
from cv_core.flows import Command
from schemas.flows import COMMANDS

# What gofer's event bus calls beside the data platform's routes until the durable flows have taken it over. They
# go with the bus (Backboard row `restate-flows`), so nothing is generated from them; this set goes then too.
THE_BUS = {"run_checkins", "redact_questions", "dime_events", "late_scratch_events"}


def _send(app: FastAPI, command: Command) -> None:
    async def sent(message: command.takes): ...   # type: ignore[valid-type]

    app.webhooks.add_api_route(f"{command.object}/{command.handler}", sent, methods=["POST"],
                               operation_id=f"{command.object}_{command.handler}".lower(),
                               summary=f"{command.object}.{command.handler}", description=command.says,
                               response_model=command.answers)


def _app(title: str, says: str, *, always_there: bool) -> FastAPI:
    return FastAPI(
        title=title,
        version="1",
        description=says,
        # An operation is named after its function: the reader's names come from it (write_pickup).
        generate_unique_id_function=lambda route: route.name,
        # A field with a default is always in what the backend answers, and may be left out of what it is asked. A
        # message that goes both ways is then two types, so the flows' contract, which has some, has it left out of both.
        separate_input_output_schemas=always_there,
    )


def contract() -> dict[str, Any]:
    app = _app("Court Vision backend", "What the backend serves other services, and the commands it sends the durable flows.",
               always_there=False)
    app.include_router(flows.router, prefix="/v1/internal")
    for command in COMMANDS:
        _send(app, command)
    return app.openapi()


def jobs_contract() -> dict[str, Any]:
    app = _app("Court Vision backend's jobs", "What the data platform asks the backend: a team's lineup and daily actions, "
                                              "an analyst's read, and what AI has spent and may.", always_there=True)
    asked = APIRouter(routes=[route for route in jobs.router.routes if route.name not in THE_BUS])
    app.include_router(asked, prefix="/v1/internal")
    return app.openapi()


CONTRACTS = {"backend": contract, "backend-jobs": jobs_contract}

"""
The backend's contract: what it serves other services and what it sends them, as one OpenAPI 3.1
document written from the routes and models themselves.

    paths       the routes another service calls (the durable flows' steps)
    webhooks    the commands the backend sends, named {object}/{handler} as Restate addresses them

The type registry keeps the document and generates the types the other services use from it, so nothing
here is typed again elsewhere. `scripts/export_contract.py` prints it and CI publishes it
(.github/workflows/contract.yml). The app's own API is a separate document (/openapi.json).
"""

from typing import Any

from fastapi import FastAPI

from api.v1.internal import flows
from cv_core.flows import Command
from schemas.flows import COMMANDS


def _send(app: FastAPI, command: Command) -> None:
    async def sent(message: command.takes): ...   # type: ignore[valid-type]

    app.webhooks.add_api_route(f"{command.object}/{command.handler}", sent, methods=["POST"],
                               operation_id=f"{command.object}_{command.handler}".lower(),
                               summary=f"{command.object}.{command.handler}", description=command.says,
                               response_model=command.answers)


def contract() -> dict[str, Any]:
    app = FastAPI(
        title="Court Vision backend",
        version="1",
        description="What the backend serves other services, and the commands it sends the durable flows.",
        # An operation is named after its function: the reader's names come from it (write_pickup).
        generate_unique_id_function=lambda route: route.name,
        # One name is one type, whichever way it travels.
        separate_input_output_schemas=False,
    )
    app.include_router(flows.router, prefix="/v1/internal")
    for command in COMMANDS:
        _send(app, command)
    return app.openapi()

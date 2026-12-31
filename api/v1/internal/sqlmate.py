"""Authenticated SQLMate operations for a user's saved tables. The messages are SQLMate's own (typestry), passed on."""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request
from typestry import sqlmate

from api.sqlmate_proxy import passthrough
from core.clerk_auth import get_current_user
from schemas.handed_on import HandedOn
from services.clients import sqlmate_client

router = APIRouter(
    prefix="/sqlmate",
    tags=["SQLMate"],
    dependencies=[Depends(get_current_user)],
)


def _authorization(request: Request) -> str:
    # The router dependency has already verified this bearer token.
    return request.headers["Authorization"]


@router.post("/users/save_table", response_model=Annotated[sqlmate.SaveTableResponse, HandedOn()],
             summary="Save a query as a user table")
async def save_table(request: Request, payload: Annotated[sqlmate.SaveTableRequest, HandedOn(), Body()]):
    return passthrough(await sqlmate_client.proxy_request(
        "POST", "/users/save_table", json=payload, authorization=_authorization(request)
    ))


@router.get("/users/get_tables", response_model=Annotated[sqlmate.GetTablesResponse, HandedOn()],
            summary="List the caller's saved tables")
async def get_tables(request: Request):
    return passthrough(await sqlmate_client.proxy_request(
        "GET", "/users/get_tables", authorization=_authorization(request)
    ))


@router.get("/users/get_table_data", response_model=Annotated[sqlmate.GetTableDataResponse, HandedOn()],
            summary="Get one saved table")
async def get_table_data(request: Request, table_name: str = Query(...)):
    return passthrough(await sqlmate_client.proxy_request(
        "GET",
        "/users/get_table_data",
        params={"table_name": table_name},
        authorization=_authorization(request),
    ))


@router.post("/users/delete_table", response_model=Annotated[sqlmate.DeleteTableResponse, HandedOn()],
             summary="Delete saved user tables")
async def delete_table(request: Request, payload: Annotated[sqlmate.DeleteTableRequest, HandedOn(), Body()]):
    return passthrough(await sqlmate_client.proxy_request(
        "POST", "/users/delete_table", json=payload, authorization=_authorization(request)
    ))

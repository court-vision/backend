"""Public SQLMate reads and anonymous visual-query execution. The messages are SQLMate's own (typestry), passed on."""

from typing import Annotated

from fastapi import APIRouter, Body, Request
from typestry import sqlmate

from api.sqlmate_proxy import passthrough
from core.rate_limit import PUBLIC_RATE_LIMIT, SQLMATE_QUERY_RATE_LIMIT, limiter
from schemas.handed_on import HandedOn
from services.clients import sqlmate_client

router = APIRouter(prefix="/sqlmate", tags=["SQLMate"])


@router.get("/schema", response_model=list[Annotated[sqlmate.SchemaTable, HandedOn()]],
            summary="Get the query-builder schema")
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_schema(request: Request):
    upstream = await sqlmate_client.proxy_request(
        "GET",
        "/schema",
        authorization=request.headers.get("Authorization"),
    )
    return passthrough(upstream)


@router.post("/query", response_model=Annotated[sqlmate.QueryResponse, HandedOn()], summary="Run a visual query")
@limiter.limit(SQLMATE_QUERY_RATE_LIMIT)
async def run_query(request: Request, payload: Annotated[sqlmate.QueryRequest, HandedOn(), Body()]):
    upstream = await sqlmate_client.proxy_request(
        "POST",
        "/query",
        json=payload,
        authorization=request.headers.get("Authorization"),
    )
    return passthrough(upstream)

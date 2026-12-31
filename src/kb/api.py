"""The HTTP API. The user always comes from a signed token."""

import logging
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opensearchpy import OpenSearch
from opensearchpy.exceptions import OpenSearchException
from pydantic import BaseModel, ConfigDict, Field

from kb.db import connect
from kb.paths import ConfigError
from kb.search import InvalidQuery, UnknownUser, search
from kb.settings import Settings
from kb.tokens import InvalidToken, verify

log = logging.getLogger("kb.api")

TIMEOUT = 3  # seconds to connect to, or wait for, a service; an outage must be reported quickly


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str
    limit: Annotated[int, Field(strict=True)] = 10


def create_app(settings: Settings) -> FastAPI:
    # The opensearch library logs whole request bodies, which hold queries, at DEBUG and INFO.
    for name in ("opensearch", "opensearchpy"):  # its loggers have both names
        logging.getLogger(name).setLevel(logging.ERROR)
    os_client = OpenSearch(
        hosts=[settings.opensearch_url], timeout=TIMEOUT, max_retries=0, retry_on_timeout=False
    )
    # The interactive docs pages load scripts from an outside server.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def user_id(authorization: Annotated[str | None, Header()] = None) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        try:
            if scheme.lower() != "bearer":
                raise InvalidToken("invalid token")
            return verify(settings.token_secret, token.strip())
        except InvalidToken:
            raise HTTPException(401, "unauthorized", {"WWW-Authenticate": "Bearer"}) from None

    def open_db() -> psycopg.Connection:
        return connect(settings, connect_timeout=TIMEOUT)

    @app.middleware("http")
    async def hide_unexpected_errors(request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as e:  # noqa: BLE001  # the message may quote private data
            log.error("unexpected_error %s", type(e).__name__)
            return JSONResponse({"detail": "internal_error"}, status_code=500)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return JSONResponse({"detail": "invalid_request"}, status_code=422)  # never echo values

    @app.post("/search")
    def post_search(body: SearchRequest, user: Annotated[str, Depends(user_id)]):
        try:
            conn = open_db()
            try:
                results = search(conn, os_client, settings.index_name, user, body.query, body.limit)
            finally:
                conn.close()
        except UnknownUser:
            raise HTTPException(401, "unauthorized", {"WWW-Authenticate": "Bearer"}) from None
        except InvalidQuery as e:
            raise HTTPException(422, str(e)) from None
        except Exception as e:
            if not _is_outage(e):
                raise
            log.warning("search_unavailable %s", type(e).__name__)
            raise HTTPException(503, "search_unavailable") from None
        return {"results": [vars(r) for r in results]}

    @app.get("/connections")
    def get_connections(user: Annotated[str, Depends(user_id)]):
        try:
            conn = open_db()
            try:
                if not conn.execute("select 1 from users where id = %s", (user,)).fetchone():
                    raise HTTPException(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
                rows = conn.execute(
                    "select name, status, detail, last_success_at from connections order by name"
                ).fetchall()
            finally:
                conn.close()
        except psycopg.Error as e:
            log.warning("connections_unavailable %s", type(e).__name__)
            raise HTTPException(503, "unavailable") from None
        for row in rows:
            at = row["last_success_at"]
            row["last_success_at"] = at.isoformat() if at else None
        return {"connections": rows}

    @app.get("/health")
    def get_health():
        health = {"postgres": _postgres_up(open_db), "opensearch": _opensearch_up(os_client)}
        return JSONResponse(health, status_code=200 if all(health.values()) else 503)

    return app


def _is_outage(e: Exception) -> bool:
    """Whether a failed search is a service problem; the messages can quote the query."""
    return isinstance(e, OSError | psycopg.Error | ConfigError | OpenSearchException)


def _postgres_up(open_db) -> bool:
    try:
        conn = open_db()
        try:
            conn.execute("select 1")
        finally:
            conn.close()
    except Exception:  # noqa: BLE001  # any failure means the service is down
        return False
    return True


def _opensearch_up(os_client: OpenSearch) -> bool:
    try:
        return bool(os_client.ping())
    except Exception:  # noqa: BLE001  # any failure means the service is down
        return False

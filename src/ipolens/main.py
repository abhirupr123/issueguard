"""FastAPI application factory."""

import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ipolens import __version__
from ipolens.api import router
from ipolens.api_outputs import router as outputs_router
from ipolens.api_workflow import router as workflow_router
from ipolens.bootstrap import prepare_database
from ipolens.config import get_settings
from ipolens.errors import IPOLensError
from ipolens.logging_config import reset_request_id, set_request_id, setup_logging
from ipolens.storage import build_store

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = get_settings()
    setup_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if os.environ.get("IPOLENS_SKIP_MIGRATIONS") == "1":
            setup_logging(app.state.settings)
        else:
            prepare_database(app.state.settings)
        logger.info(
            "api started",
            extra={
                "env": app.state.settings.env,
                "storage_backend": app.state.settings.storage_backend,
                "llm_provider": app.state.settings.llm_provider,
            },
        )
        yield

    app = FastAPI(
        title="IPOLens",
        version=__version__,
        summary="Evidence-backed IPO working and IC-note support.",
        description=(
            "Decision support for an investment committee. Humans approve every "
            "output. This service never makes or executes an investment decision."
        ),
        lifespan=lifespan,
        # FastAPI 0.165 enables OpenTelemetry by default. The API it calls does
        # not match the OpenTelemetry package pip resolves today, and it crashes
        # the first request. Our logs are the JSON lines configured below.
        # Turn this back on when those two packages agree.
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
    app.state.settings = settings
    app.state.store = build_store(settings)
    app.include_router(router)
    app.include_router(workflow_router)
    app.include_router(outputs_router)

    @app.middleware("http")
    async def access_log(request: Request, call_next):  # type: ignore[no-untyped-def]
        incoming = request.headers.get("x-request-id") or uuid4().hex
        request_id = incoming[:64]
        request.state.request_id = request_id
        token = set_request_id(request_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            reset_request_id(token)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        )
        return response

    @app.exception_handler(IPOLensError)
    async def ipolens_error(_request: Request, exc: IPOLensError) -> JSONResponse:
        retry_after = getattr(exc, "retry_after", None)
        headers = None if retry_after is None else {"Retry-After": str(int(retry_after))}
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        details: list[dict[str, Any]] = [
            {"loc": list(item.get("loc", [])), "msg": item.get("msg", ""), "type": item.get("type", "")}
            for item in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "request validation failed",
                    "details": details,
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error")
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal", "message": "internal error"}},
        )

    @app.get("/", include_in_schema=False)
    def root() -> dict[str, str]:
        return {"service": "ipolens", "version": __version__, "docs": "/docs", "health": "/health"}

    return app


app = create_app()

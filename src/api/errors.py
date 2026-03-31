from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from core.exceptions import ServiceError


def install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ServiceError)
    async def _handle_service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_problem_details(),
            media_type="application/problem+json",
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Avoid leaking internals; callers get a generic ProblemDetails.
        err = ServiceError("Internal server error", status_code=500, code="internal_error")
        return JSONResponse(
            status_code=err.status_code,
            content=err.to_problem_details(),
            media_type="application/problem+json",
        )

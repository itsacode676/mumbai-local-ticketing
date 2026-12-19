"""One error format for every service: {"code", "message", "correlationId"}.

MASTER COPY: services/_shared/errors.py (synced into each service by scripts/sync_shared.py).
Every business error is also stamped on the active span (app.error_code) and logged, so
a 409/422/503 is searchable in Tempo and Loki, not only visible to the caller.
"""
import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from . import telemetry
from .logging_setup import correlation_id_var


class AppError(Exception):
    """Raise this from business code, e.g. AppError(409, "SEAT_UNAVAILABLE", "Seat already taken")."""

    def __init__(self, status_code: int, code: str, message: str):
        self.status_code = status_code
        self.code = code
        self.message = message


def _log() -> logging.Logger:
    return logging.getLogger(telemetry._state.get("service") or "app")


def error_body(code: str, message: str) -> dict:
    return {"code": code, "message": message, "correlationId": correlation_id_var.get()}


async def app_error_handler(request: Request, exc: AppError):
    telemetry.annotate_error(exc.code, exc.status_code, exc.message)
    level = logging.ERROR if exc.status_code >= 500 else logging.WARNING
    _log().log(level, "request failed: %s %s", exc.status_code, exc.code,
               extra={"error_code": exc.code, "http_status": exc.status_code})
    return JSONResponse(status_code=exc.status_code, content=error_body(exc.code, exc.message))


async def validation_error_handler(request: Request, exc):
    telemetry.annotate_error("VALIDATION_ERROR", 400)
    return JSONResponse(status_code=400, content=error_body("VALIDATION_ERROR", "Request is not valid"))


async def unhandled_error_handler(request: Request, exc: Exception):
    telemetry.annotate_error("INTERNAL_ERROR", 500, type(exc).__name__)
    _log().error("unhandled error: %s", type(exc).__name__, exc_info=exc,
                 extra={"error_code": "INTERNAL_ERROR", "http_status": 500})
    return JSONResponse(status_code=500, content=error_body("INTERNAL_ERROR", "Something went wrong"))

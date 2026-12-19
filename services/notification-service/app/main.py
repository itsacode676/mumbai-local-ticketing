"""Notification Service - entry point.

Run:  uvicorn app.main:app --port 8004 --reload
Docs: http://localhost:8004/docs
"""
import asyncio
import os
import random
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from fastapi.exceptions import RequestValidationError
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from .logging_setup import install_correlation_middleware, setup_logging

SERVICE_NAME = "notification-service"
log = setup_logging(SERVICE_NAME)          # also initialises OpenTelemetry

from . import config, db, telemetry  # noqa: E402
from .api import NOTIFICATIONS, router as notifications_router  # noqa: E402
from .errors import (AppError, app_error_handler, validation_error_handler,  # noqa: E402
                     unhandled_error_handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    log.info("notification_db tables ensured")
    yield


app = FastAPI(title="Notification Service", version="1.0.0", lifespan=lifespan)
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(Exception, unhandled_error_handler)




# --- Pre-planted degradation hook (hackathon fault injection) ---------------
# Notifications are best-effort for the booking flow, so slowing or failing this
# service does NOT break bookings; it only shows up as latency / warnings when
# attendees trace booking -> seat -> payment -> notification.
degradation = {
    "delay_seconds": float(os.getenv("NOTIFICATION_DELAY_SECONDS", "0")),
    "failure_rate": float(os.getenv("NOTIFICATION_FAILURE_RATE", "0")),
}


class Degradation(BaseModel):
    delay_seconds: float = 0
    failure_rate: float = 0


@app.middleware("http")
async def degradation_middleware(request: Request, call_next):
    if request.url.path.startswith("/api/v1/notifications") and request.method == "POST":
        span = trace.get_current_span()
        if degradation["delay_seconds"] > 0:
            span.add_event("provider.slow", {"delay_s": degradation["delay_seconds"]})
            await asyncio.sleep(degradation["delay_seconds"])
        if random.random() < degradation["failure_rate"]:
            span.set_attribute("app.error_code", "NOTIFICATION_UNAVAILABLE")
            span.set_status(Status(StatusCode.ERROR, "notification provider unavailable"))
            NOTIFICATIONS.add(1, {"type": "unknown", "result": "dropped"})
            log.warning("notification dropped: provider unavailable",
                        extra={"error_code": "NOTIFICATION_UNAVAILABLE"})
            return JSONResponse(
                status_code=503,
                content={"code": "NOTIFICATION_UNAVAILABLE",
                         "message": "Notification provider temporarily unavailable",
                         "correlationId": request.headers.get("X-Correlation-Id", "-")},
            )
    return await call_next(request)


@app.post("/admin/degrade", tags=["admin"])
def set_degradation(body: Degradation):
    """Toggle notification delay / 503s at runtime, e.g.
    curl -X POST localhost:8004/admin/degrade -H 'Content-Type: application/json' -d '{"delay_seconds":3,"failure_rate":0.3}'
    """
    degradation["delay_seconds"] = max(0.0, body.delay_seconds)
    degradation["failure_rate"] = min(1.0, max(0.0, body.failure_rate))
    log.warning("ADMIN fault injection: notification degradation set", extra=dict(degradation))
    return degradation


@app.get("/health", tags=["health"])
def health():
    return {"status": "UP", "service": SERVICE_NAME}


app.include_router(notifications_router)
# correlation middleware AFTER the degradation middleware => it wraps it (sees the 503s too)
install_correlation_middleware(app, log)
telemetry.instrument_engine(db.engine)     # MySQL spans
telemetry.instrument_app(app)              # outermost middleware: server span per request

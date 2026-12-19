"""Booking Service - entry point.

Run:  uvicorn app.main:app --port 8001 --reload
Docs: http://localhost:8001/docs
"""
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from . import config, telemetry
from .errors import (AppError, app_error_handler, validation_error_handler,
                     unhandled_error_handler)
from .logging_setup import install_correlation_middleware, setup_logging

SERVICE_NAME = "booking-service"
log = setup_logging(SERVICE_NAME)          # also initialises OpenTelemetry

app = FastAPI(title="Booking Service", version="1.0.0")
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(Exception, unhandled_error_handler)
install_correlation_middleware(app, log)


@app.get("/health", tags=["health"])
def health():
    return {"status": "UP", "service": SERVICE_NAME}


# Owner: booking routes live in app/api/bookings.py, rules in app/rules.py,
# the cross-service flow in app/booking_flow.py and SQL in app/db.py.
from .api.bookings import router as bookings_router  # noqa: E402
from . import business_metrics  # noqa: E402,F401  (registers the DB-backed gauges)

app.include_router(bookings_router)
telemetry.instrument_app(app)              # outermost middleware: server span per request

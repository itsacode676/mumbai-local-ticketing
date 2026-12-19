"""Seat Service - entry point.

Run:  uvicorn app.main:app --port 8002 --reload
Docs: http://localhost:8002/docs
"""
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from . import config, telemetry
from .errors import (AppError, app_error_handler, validation_error_handler,
                     unhandled_error_handler)
from .logging_setup import install_correlation_middleware, setup_logging

SERVICE_NAME = "seat-service"
log = setup_logging(SERVICE_NAME)          # also initialises OpenTelemetry

app = FastAPI(title="Seat Service", version="1.0.0")
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(Exception, unhandled_error_handler)


install_correlation_middleware(app, log)


@app.get("/health", tags=["health"])
def health():
    return {"status": "UP", "service": SERVICE_NAME}


from .api.seats import router as seats_router  # noqa: E402

from . import db  # noqa: E402

app.include_router(seats_router)
telemetry.instrument_engine(db.engine)     # MySQL spans
telemetry.instrument_app(app)              # outermost middleware: server span per request

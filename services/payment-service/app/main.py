"""Payment Service - entry point.

Run:  uvicorn app.main:app --port 8003 --reload
Docs: http://localhost:8003/docs
"""
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from .logging_setup import install_correlation_middleware, setup_logging

SERVICE_NAME = "payment-service"
log = setup_logging(SERVICE_NAME)          # also initialises OpenTelemetry (before db/rules import)

from . import config, db, telemetry  # noqa: E402
from .api.payments import router as payments_router  # noqa: E402
from .errors import (AppError, app_error_handler, validation_error_handler,  # noqa: E402
                     unhandled_error_handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Creates payment_db tables from schema.sql if missing. Safe to run every
    # startup (CREATE TABLE IF NOT EXISTS) - a fresh clone needs no manual
    # `mysql ... < schema.sql` step, matching seat-service and
    # notification-service.
    db.init_db()
    log.info("payment_db tables ensured")
    yield


app = FastAPI(title="Payment Service", version="1.0.0", lifespan=lifespan)
app.include_router(payments_router)
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(Exception, unhandled_error_handler)


install_correlation_middleware(app, log)


@app.get("/health", tags=["health"])
def health():
    return {"status": "UP", "service": SERVICE_NAME}


telemetry.instrument_engine(db.engine)     # MySQL spans
telemetry.instrument_app(app)              # outermost middleware: server span per request
